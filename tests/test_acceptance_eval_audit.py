"""The judge-first half of the acceptance eval — A (audit), B (ablation), C (blind) plumbing.
No model calls: the judge's answers are written into the cache by hand."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from app.services import acceptance_eval_audit as audit
from app.services import acceptance_eval_store as store

ROOT = Path(__file__).resolve().parent.parent
SECRET_EVIDENCE = "EVIDENCE-OF-THE-JUDGE-MUST-NOT-LEAK"

DIFF = ("abc123 [Ticket #1] 검색\n"
        "diff --git a/src/app/page.tsx b/src/app/page.tsx\n@@ -1,2 +1,3 @@\n a\n+<SearchBox />\n b\n"
        "diff --git a/src/components/SearchBox.tsx b/src/components/SearchBox.tsx\n@@ -0,0 +1,2 @@\n+export function SearchBox() {}\n+// box\n"
        "diff --git a/src/test/page.test.tsx b/src/test/page.test.tsx\n@@ -1 +1,2 @@\n x\n+it('searches')\n")
FILES = ["src/app/page.tsx", "src/components/SearchBox.tsx", "src/test/page.test.tsx"]
CRIT = ["검색창이 보인다", "결과가 보인다", "기존 목록이 그대로 열린다"]


def _case(cid="normal:1:a", **kw):
    return {"case_id": cid, "kind": "normal", "origin": "backfill", "ticket_id": 1, "project": 1,
            "request_text": "검색 기능", "criteria": CRIT, "labels": [None] * 3, "label_source": None,
            "solution": "검색 추가", "diff": {"files": FILES, "diff": DIFF, "truncated": False}, **kw}


def _answer(*verdicts):
    return json.dumps({"verdicts": [{"index": i + 1, "status": s, "evidence": e} for i, (s, e) in enumerate(verdicts)]},
                      ensure_ascii=False)


def _cache_for(case, *verdicts, model="sonnet"):
    return {audit.cache_key(audit.case_prompt(case), model): {"answer": _answer(*verdicts)}}


# ------------------------------------------------------------------ evidence → files ----

@pytest.mark.parametrize("evidence,want", [
    ("src/components/SearchBox.tsx:1 에 컴포넌트", ["src/components/SearchBox.tsx"]),     # full path
    ("SearchBox.tsx 가 추가됨", ["src/components/SearchBox.tsx"]),                         # file name
    ("SearchBox 컴포넌트를 page 에 넣었다", ["src/components/SearchBox.tsx"]),             # stem (5+)
    ("page.test 가 검색을 확인", ["src/test/page.test.tsx"]),                              # full stem
    ("화면에 검색창이 생겼다", []),                                                        # nothing named
    ("MySearchBoxes 가 있다", []),                                                         # no partial words
])
def test_evidence_names_diff_files(evidence, want):
    assert audit.evidence_files(evidence, FILES) == want


def test_a_directory_or_a_longer_name_is_not_a_file():
    """review: "contract-status/route.ts" named the test file contract-status.test.ts — the route
    stayed in the ablated diff and the met "survived"."""
    files = ["src/app/api/contract-status/route.ts", "src/app/api/meetings/route.ts",
             "src/test/api/contract-status.test.ts", "src/lib/stripe.ts", "src/test/stripe.test.ts"]
    assert audit.evidence_files("contract-status/route.ts 가 상태를 돌려준다", files) == ["src/app/api/contract-status/route.ts"]
    assert audit.evidence_files("stripe.test.ts 에서 확인", files) == ["src/test/stripe.test.ts"]
    assert audit.evidence_files("stripe 를 호출한다", files) == ["src/lib/stripe.ts"]
    dyn = ["src/app/api/assessments/[aid]/route.ts", "src/app/api/assessments/route.ts"]
    assert audit.evidence_files("[aid]/route.ts 의 PUT 이 저장한다", dyn) == ["src/app/api/assessments/[aid]/route.ts"]
    assert audit.evidence_files("변경은 CarePlanTab.", ["src/x/CarePlanTab.tsx"]) == ["src/x/CarePlanTab.tsx"]
    assert audit.evidence_files("api/meetings/route.ts 와 api/contract-status/route.ts", files) == \
        ["src/app/api/contract-status/route.ts", "src/app/api/meetings/route.ts"]


def test_only_files_with_a_block_can_be_cut():
    truncated = {"files": FILES + ["src/never/shown.tsx"], "diff": DIFF}
    assert audit.diff_files(truncated) == FILES


def test_an_ambiguous_or_short_name_names_nothing():
    files = ["src/a/route.ts", "src/b/route.ts", "src/c/page.tsx"]
    assert audit.evidence_files("route.ts 에서 처리", files) == []      # two route.ts
    assert audit.evidence_files("page 에서 보인다", files) == []         # stem under 5 chars
    assert audit.evidence_files("src/b/route.ts 에서", files) == ["src/b/route.ts"]


def test_cutting_files_leaves_every_other_block_byte_for_byte():
    cut = audit.without_files({"files": FILES, "diff": DIFF}, ["src/components/SearchBox.tsx"])
    assert cut["files"] == ["src/app/page.tsx", "src/test/page.test.tsx"]
    assert "SearchBox.tsx b/" not in cut["diff"] and "export function SearchBox" not in cut["diff"]
    for path, block in audit.split_diff(DIFF):
        if path != "src/components/SearchBox.tsx":
            assert block in cut["diff"]
    assert cut["diff"].startswith("abc123 [Ticket #1]")
    assert audit.file_blocks(DIFF, ["src/app/page.tsx"]).startswith("diff --git a/src/app/page.tsx")
    assert audit.without_files({"files": FILES, "diff": DIFF}, FILES)["diff"] == ""


# ------------------------------------------------------------------ A. the sample ----

def test_the_audit_sample_follows_its_rules_and_is_reproducible():
    cases, cache = [], {}
    for n in range(40):
        c = _case(f"normal:{n}:x")
        cases.append(c)
        cache.update(_cache_for(c, ("met", "a"), ("not_met", "b"), ("unclear", "c")))
    t = audit.audit_targets(cases, "sonnet", cache)
    assert t == audit.audit_targets(cases, "sonnet", cache)
    by = {}
    for x in t:
        by.setdefault(x["why"], 0)
        by[x["why"]] += 1
    assert by["not_met (all)"] == 40 and by["met (1 per case)"] == 40
    assert 3 <= by.get("unclear (20%)", 0) <= 15                      # ~20 % of 40
    kept = audit.audit_targets(cases, "sonnet", cache, kept=[("normal:0:x", 0)])
    # the one met is both the case's random met and a kept one: audited once, counted in both strata
    assert {"case_id": "normal:0:x", "index": 0, "status": "met",
            "why": "met (1 per case) + met kept after ablation"} in kept
    sets = audit.sample_sets(cases, "sonnet", cache, kept=[("normal:0:x", 0)])
    assert len(sets["met_random"]) == 40 and sets["met_kept"] == {("normal:0:x", 0)}   # kept never displaces
    assert audit.audit_targets([_case(kind="swapped")], "sonnet", cache) == []


# ------------------------------------------------------------------ A. answers ----

@pytest.fixture
def evaldir(tmp_path, monkeypatch):
    d = tmp_path / "data"
    monkeypatch.setenv("FACTORY_EVAL_DIR", str(d))
    return d


def test_an_audit_answer_is_on_disk_at_once_and_private(evaldir):
    audit.save_audit("normal:1:a", 0, "met", judged="met", version="v1", model="sonnet")
    raw = json.loads((evaldir / "acceptance_audit.json").read_text(encoding="utf-8"))
    (a,) = raw.values()
    assert a["answer"] == "met" and a["judged"] == "met" and a["prompt_version"] == "v1"
    assert oct(os.stat(evaldir / "acceptance_audit.json").st_mode & 0o777) == "0o600"
    assert not list(evaldir.glob("*.tmp"))
    with pytest.raises(store.LabelError):
        audit.save_audit("normal:1:a", 0, "right", judged="met", version="v1", model="sonnet")
    audit.save_audit("normal:1:a", 0, None, judged="met", version="v1", model="sonnet")
    assert json.loads((evaldir / "acceptance_audit.json").read_text(encoding="utf-8")) == {}


def test_an_audit_write_is_atomic(evaldir, monkeypatch):
    audit.save_audit("normal:1:a", 0, "met", judged="met", version="v1", model="sonnet")
    before = (evaldir / "acceptance_audit.json").read_text(encoding="utf-8")
    monkeypatch.setattr(store.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("rename failed")))
    with pytest.raises(OSError):
        audit.save_audit("normal:1:a", 1, "not_met", judged="met", version="v1", model="sonnet")
    assert (evaldir / "acceptance_audit.json").read_text(encoding="utf-8") == before


def test_an_old_audit_never_attaches_to_a_new_prompt_or_model(evaldir):
    audit.save_audit("normal:1:a", 0, "not_met", judged="met", version="v1", model="sonnet")
    all_ = audit.load_audits()
    assert ("normal:1:a", 0) in audit.audits_for(all_, "v1", "sonnet")
    assert audit.audits_for(all_, "v2", "sonnet") == {}
    assert audit.audits_for(all_, "v1", "opus") == {}


def test_audit_metrics_carry_their_sample_sizes():
    c = _case()
    cache = _cache_for(c, ("met", "src/components/SearchBox.tsx 추가"), ("not_met", "없음"), ("unclear", "nowhere.tsx 참고"))
    answers = {("normal:1:a", 0): {"judged": "met", "answer": "met"},
               ("normal:1:a", 1): {"judged": "not_met", "answer": "met"},
               ("normal:1:a", 2): {"judged": "unclear", "answer": "unknown"}}
    m = audit.audit_metrics([c], "sonnet", cache, answers)
    assert m["met_sample"] == {"n": 1, "precision": 1.0} and m["not_met"] == {"n": 1, "precision": 0.0}
    in_sample = ("normal:1:a", 2) in audit.sample_sets([c], "sonnet", cache)["unclear_random"]
    # "모르겠음" on an unclear verdict stays in the denominator: the person could not decide either
    assert m["unclear_decidable"] == ({"n": 1, "share": 0.0} if in_sample else {"n": 0, "share": None})
    assert m["unknown"] == 1 and m["audited"] == 3 and m["met_kept_after_ablation"] == {"n": 0, "precision": None}
    k = audit.audit_metrics([c], "sonnet", cache, {("normal:1:a", 0): {"judged": "met", "answer": "not_met"}},
                            kept=[("normal:1:a", 0)])
    assert k["met_kept_after_ablation"] == {"n": 1, "precision": 0.0} and k["met_sample"] == {"n": 1, "precision": 0.0}
    assert m["evidence_file_match"] == {"n": 2, "share": 0.5}           # nowhere.tsx is not in the diff


# ------------------------------------------------------------------ B. ablation ----

def _script():
    spec = importlib.util.spec_from_file_location("acceptance_eval", ROOT / "scripts" / "acceptance_eval.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_ablation_cuts_only_the_cited_files_and_counts_flips():
    ae = _script()
    c = _case()
    cache = _cache_for(c, ("met", "SearchBox 컴포넌트 추가"), ("met", "화면에 결과가 보인다"), ("not_met", "없음"))
    targets, excluded = ae.ablation_targets([c], "sonnet", cache)
    assert [(t[1], t[2]) for t in targets] == [(0, ["src/components/SearchBox.tsx"])] and excluded == 1
    seen = []

    async def ask(prompt, model, case):
        seen.append(prompt)
        return _answer(("not_met", "SearchBox 가 diff 에 없다"))

    res = asyncio.run(ae.run_ablation(targets, "sonnet", cache, ask=ask))
    p = seen[0]
    assert "export function SearchBox" not in p and "<SearchBox />" in p and "it('searches')" in p
    assert "1. 검색창이 보인다" in p and "결과가 보인다" not in p.split("<criteria>")[1].split("</criteria>")[0]
    assert "검색 추가" in p                                              # the summary stays
    s = audit.ablation_summary(res, excluded)
    assert (s["targets"], s["flipped"], s["flip_rate"], s["kept"], s["excluded_no_file"]) == (1, 1, 1.0, [], 1)
    kept = audit.ablation_summary({"x": {"case_id": "c", "index": 2, "after": "met"}})
    assert kept["kept"] == [("c", 2)] and kept["flip_rate"] == 0.0


# ------------------------------------------------------------------ C. blind + the pages ----

def _client(monkeypatch):
    from app.api import eval_acceptance
    monkeypatch.setattr(eval_acceptance, "is_local_request", lambda request: True)
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="t")
    app.include_router(eval_acceptance.router)

    @app.get("/_login")
    async def login(request: Request):
        request.session["user"] = {"email": "local@localhost"}
        return {}

    c = TestClient(app)
    c.get("/_login")
    return c


def test_blind_responses_carry_nothing_of_the_judge_and_audits_wait_for_them(evaldir, monkeypatch):
    c = _case()
    store.write_private(evaldir / "acceptance_cases.json", [c])
    store.write_private(evaldir / "acceptance_cache.json",
                        _cache_for(c, ("met", SECRET_EVIDENCE), ("not_met", SECRET_EVIDENCE), ("unclear", SECRET_EVIDENCE)))
    assert store.blind_ids(store.load_cases()) == ["normal:1:a"]
    cl = _client(monkeypatch)
    for r in (cl.get("/api/eval/acceptance/cases?blind=true"), cl.get("/api/eval/acceptance/case?id=normal:1:a"),
              cl.get("/eval/acceptance")):
        assert r.status_code == 200 and SECRET_EVIDENCE not in r.text
    assert "status" not in cl.get("/api/eval/acceptance/case?id=normal:1:a").json()       # no verdict field
    assert cl.get("/api/eval/acceptance/case?id=normal:1:a").json()["blind"] is True
    assert sum(cl.get("/api/eval/acceptance/case?id=normal:1:a").json()["in_subset"]) == 3   # every criterion
    # the audit holds a blind case back until it is labelled
    t = cl.get("/api/eval/acceptance/audit/targets").json()
    assert t["targets"] == [] and t["held_for_blind"] >= 1
    assert cl.get("/api/eval/acceptance/audit/item?id=normal:1:a&i=1").status_code == 409
    for i, s in enumerate(["met", "not_met", "met"]):
        store.save_label("normal:1:a", i, s)
    t = cl.get("/api/eval/acceptance/audit/targets").json()
    assert t["held_for_blind"] == 0 and t["targets"]
    item = cl.get("/api/eval/acceptance/audit/item?id=normal:1:a&i=1").json()
    assert item["status"] == "not_met" and item["evidence"] == SECRET_EVIDENCE
    r = cl.post("/api/eval/acceptance/audit/item?id=normal:1:a&i=1", json={"answer": "met"})
    assert r.status_code == 200 and r.json()["answer"] == "met"
    assert cl.post("/api/eval/acceptance/audit/item?id=normal:1:a&i=1", json={"answer": "yes"}).status_code == 400
    page = cl.get("/eval/acceptance/audit")
    assert page.status_code == 200 and "판정 검수" in page.text and SECRET_EVIDENCE not in page.text


def test_the_blind_set_is_kept_and_its_finished_labels_are_snapshotted(evaldir):
    cases = [_case(f"normal:{n}:x") for n in range(3)]
    store.write_private(evaldir / "acceptance_cases.json", cases)
    first = store.blind_ids(cases, n=2, freeze=True)
    assert len(first) == 2 and (evaldir / "blind_set.json").exists()
    assert store.blind_ids(cases + [_case("normal:9:new")], n=2) == first      # a new case does not move it
    cid = first[0]
    for i, s in enumerate(["met", "not_met", "met"]):
        store.save_label(cid, i, s)
    snap = next(c for c in store.load_cases() if c["case_id"] == cid)["blind_snapshot"]["labels"]
    assert snap == ["met", "not_met", "met"]
    store.save_label(cid, 0, "unclear")                       # an edit after the audit could open
    c = next(c for c in store.load_cases() if c["case_id"] == cid)
    assert c["labels"][0] == "unclear" and c["blind_snapshot"]["labels"][0] == "met"
    cache = _cache_for(c, ("met", "a"), ("not_met", "b"), ("met", "c"))
    assert audit.blind_metrics([c], "sonnet", cache, {}, [cid])["agreement"] == 1.0  # C reads the snapshot


def test_blind_cases_finished_before_snapshots_existed_are_frozen_before_an_audit(evaldir):
    """review: two blind cases were labelled before snapshots — the audit snapshots them first."""
    c = _case(labels=["met", "met", "not_met"])               # finished, no snapshot
    store.write_private(evaldir / "acceptance_cases.json", [c])
    store.blind_ids([c], n=1, freeze=True)
    assert store.ensure_blind_snapshots() == 1
    assert store.load_cases()[0]["blind_snapshot"]["labels"] == ["met", "met", "not_met"]
    assert store.ensure_blind_snapshots() == 0                # once


def test_c_compares_blind_labels_with_the_judge_and_with_the_audit():
    c = _case(labels=["met", "not_met", None])
    cache = _cache_for(c, ("met", "a"), ("met", "b"), ("unclear", "c"))
    answers = {("normal:1:a", 1): {"judged": "met", "answer": "met"}}   # the audit agreed with the judge
    m = audit.blind_metrics([c], "sonnet", cache, answers, ["normal:1:a"])
    assert m == {"labelled": 2, "agreement": 0.5, "audited_too": 1, "audit_vs_blind_disagree": 1}


def test_a_baseline_needs_30_answered_audits():
    ae = _script()
    mk = lambda n, unknown=0: {"A_audit": {"audited": n, "unknown": unknown}}  # noqa: E731
    assert not ae.baseline_allowed(mk(29)) and ae.baseline_allowed(mk(30))
    assert not ae.baseline_allowed(mk(35, unknown=6))
