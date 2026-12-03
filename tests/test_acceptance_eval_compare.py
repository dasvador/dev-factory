"""The no-person checks (quoted code in the diff, two judges side by side) and the one person task
left: picking between two explanations where the judges split on not_met. No model calls."""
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
DIFF = ("diff --git a/src/app/page.tsx b/src/app/page.tsx\n@@ -1,2 +1,3 @@\n a\n+<SearchBox onSearch={handleSearch} />\n b\n"
        "diff --git a/src/components/SearchBox.tsx b/src/components/SearchBox.tsx\n@@ -0,0 +1 @@\n+export function SearchBox() {}\n")
CRIT = ["검색창이 보인다", "결과가 보인다", "기존 목록이 그대로 열린다"]


def _case(cid="normal:1:a", **kw):
    return {"case_id": cid, "kind": "normal", "ticket_id": 1, "project": 1, "request_text": "검색 기능",
            "criteria": CRIT, "labels": [None] * 3, "label_source": None, "solution": "",
            "diff": {"files": ["src/app/page.tsx", "src/components/SearchBox.tsx"], "diff": DIFF, "truncated": False}, **kw}


def _answer(*verdicts):
    return json.dumps({"verdicts": [{"index": i + 1, "status": s, "evidence": e} for i, (s, e) in enumerate(verdicts)]},
                      ensure_ascii=False)


def _judge(case, model, *verdicts):
    return {audit.cache_key(audit.case_prompt(case), model): {"answer": _answer(*verdicts)}}


# ------------------------------------------------------------------ quoted code ----

def test_quoted_code_is_checked_against_the_diff():
    assert audit.code_tokens("`handleSearch` 가 page.tsx 에서 SearchBox 의 onSearch 로 간다") == \
        ["SearchBox", "handleSearch", "onSearch"]                       # PascalCase components count too
    assert audit.code_tokens("검색창이 보인다") == []
    # a Korean particle glued on does not hide the name; an elided / phrase backtick is a paraphrase
    assert audit.code_tokens("userId를 넘기고 handleToggleOption이 호출된다") == ["handleToggleOption", "userId"]
    assert audit.code_tokens("`<List serviceType={1} ... />` 로 그린다") == ["serviceType"]
    assert audit.code_tokens("iPhone 에서도 YouTube 처럼") == []


def test_a_name_only_in_a_removed_line_or_the_commit_subject_is_missing():
    diff = ("abc [Ticket #1] legacyFlag 정리\n"
            "diff --git a/x.ts b/x.ts\n@@ -1,2 +1,2 @@\n-const oldName = 1\n+const newName = 1\n keepMe()\n")
    assert audit.quote_check("newName 과 keepMe 가 있다", diff)["missing"] == []
    assert audit.quote_check("oldName 이 남아 있다", diff)["missing"] == ["oldName"]       # deleted
    assert audit.quote_check("legacyFlag 를 쓴다", diff)["missing"] == ["legacyFlag"]     # only in the subject
    assert audit.quote_check("`handleSearch` 와 `searchQuery_state`", DIFF) == \
        {"tokens": 2, "missing": ["searchQuery_state"]}
    c = _case()
    cache = _judge(c, "sonnet", ("met", "`handleSearch` 로 검색"), ("met", "renderResults 가 그린다"), ("not_met", "noSuchThing 없음"))
    q = audit.quote_metrics([c], "sonnet", cache)
    # only mets: the not_met's missing name is its point, not a slip
    assert q == {"met_with_quotes": 2, "all_found": 1, "share": 0.5, "suspects": [("normal:1:a", 1)]}


# ------------------------------------------------------------------ two judges ----

def test_cross_models_counts_the_matrix_and_the_not_met_splits():
    c = _case()
    cache = {**_judge(c, "sonnet", ("not_met", "a"), ("met", "b"), ("not_met", "c")),
             **_judge(c, "opus", ("met", "a"), ("not_met", "b"), ("not_met", "c"))}
    x = audit.cross_models([c, _case("normal:2:b", request_text="다른 요청")], cache)   # case 2: judged by neither
    assert x["cases"] == 1 and x["criteria"] == 3 and x["agreement"] == round(1 / 3, 3)
    assert x["matrix"]["not_met"]["met"] == 1 and x["matrix"]["met"]["not_met"] == 1 and x["matrix"]["not_met"]["not_met"] == 1
    assert [(d["index"], d["kind"]) for d in x["not_met_disagreements"]] == [(0, "sonnet not_met"), (1, "opus not_met")]


def test_sides_are_a_fixed_coin_that_lands_both_ways():
    got = {audit.sides(f"normal:{n}:x", 0, "sonnet", "opus")["A"] for n in range(30)}
    assert got == {"sonnet", "opus"}
    assert audit.sides("normal:3:x", 1, "sonnet", "opus") == audit.sides("normal:3:x", 1, "sonnet", "opus")


@pytest.fixture
def evaldir(tmp_path, monkeypatch):
    d = tmp_path / "data"
    monkeypatch.setenv("FACTORY_EVAL_DIR", str(d))
    return d


def test_a_pick_is_stored_as_the_model_it_names_at_once_and_private(evaldir):
    side = audit.sides("normal:1:a", 0, "sonnet", "opus")
    r = audit.save_compare("normal:1:a", 0, "A", version="v1", a="sonnet", b="opus",
                           statuses={"sonnet": "not_met", "opus": "met"})
    assert r["winner"] == side["A"]
    assert oct(os.stat(evaldir / "acceptance_compare.json").st_mode & 0o777) == "0o600"
    with pytest.raises(store.LabelError):
        audit.save_compare("normal:1:a", 0, "sonnet", version="v1", a="sonnet", b="opus", statuses={})
    assert ("normal:1:a", 0) in audit.compare_answers("v1", "sonnet", "opus")
    assert audit.compare_answers("v2", "sonnet", "opus") == {}               # another prompt: a fresh comparison
    # a note alone keeps the pick (review: it wiped it)
    r = audit.save_compare("normal:1:a", 0, version="v1", a="sonnet", b="opus", statuses={}, note="메모")
    assert r["winner"] == side["A"] and r["note"] == "메모"
    audit.save_compare("normal:1:a", 0, None, version="v1", a="sonnet", b="opus", statuses={}, note=None)
    assert audit.compare_answers("v1", "sonnet", "opus") == {}


def test_the_not_met_precision_estimate_waits_for_every_split_and_counts_misses():
    c = _case()
    cache = {**_judge(c, "sonnet", ("not_met", "a"), ("met", "b"), ("not_met", "c")),
             **_judge(c, "opus", ("met", "a"), ("not_met", "b"), ("not_met", "c"))}
    x = audit.cross_models([c], cache)
    m = audit.compare_metrics(x, {})
    assert m["both_not_met"] == 1 and m["sonnet_not_met_split"]["n"] == 1 and m["sonnet_not_met_precision_est"] is None
    answers = {("normal:1:a", 0): {"winner": "sonnet"}, ("normal:1:a", 1): {"winner": "opus"}}
    m = audit.compare_metrics(x, answers)
    assert m["sonnet_not_met_precision_est"] == 1.0                           # (1 both + 1 confirmed) / 2
    assert m["sonnet_missed_not_met"] == 1
    m = audit.compare_metrics(x, {("normal:1:a", 0): {"winner": "opus"}})
    assert m["sonnet_not_met_precision_est"] == 0.5
    # "모르겠다" is not an answer: no estimate until it is decided (the first audit died of this)
    m = audit.compare_metrics(x, {("normal:1:a", 0): {"winner": "unknown"}})
    assert m["sonnet_not_met_split"]["answered"] == 0 and m["sonnet_not_met_precision_est"] is None
    m = audit.compare_metrics(x, {("normal:1:a", 0): {"winner": "neither"}})
    assert m["sonnet_not_met_precision_est"] == 0.5                          # both wrong: sonnet's not_met too


# ------------------------------------------------------------------ the page ----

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

    cl = TestClient(app)
    cl.get("/_login")
    return cl


def test_the_compare_page_never_names_the_models_and_waits_for_blind_labels(evaldir, monkeypatch):
    c = _case()
    store.write_private(evaldir / "acceptance_cases.json", [c])
    store.write_private(evaldir / "acceptance_cache.json",
                        {**_judge(c, "sonnet", ("not_met", "없음"), ("met", "b"), ("met", "c")),
                         **_judge(c, "opus", ("met", "`handleSearch` 가 한다"), ("met", "b"), ("met", "c"))})
    cl = _client(monkeypatch)
    t = cl.get("/api/eval/acceptance/compare/targets").json()
    assert t["total"] == 0 and t["held_for_blind"] == 1                        # the only case is blind, unlabelled
    assert cl.get("/api/eval/acceptance/compare/item?id=normal:1:a&i=0").status_code == 409
    for i, s in enumerate(["met", "met", "met"]):
        store.save_label("normal:1:a", i, s)
    tr = cl.get("/api/eval/acceptance/compare/targets")
    t = tr.json()
    assert t["total"] == 1 and t["targets"][0]["index"] == 0
    assert "sonnet" not in tr.text and "opus" not in tr.text                 # no per-model counts either
    assert cl.get("/api/eval/acceptance/compare/item?id=normal:1:a&i=1").status_code == 404   # not a split
    item = cl.get("/api/eval/acceptance/compare/item?id=normal:1:a&i=0")
    assert item.status_code == 200 and "sonnet" not in item.text and "opus" not in item.text
    assert {v["status"] for v in item.json()["sides"].values()} == {"not_met", "met"}
    r = cl.post("/api/eval/acceptance/compare/item?id=normal:1:a&i=0", json={"pick": "B"})
    assert r.status_code == 200 and r.json()["pick"] == "B" and "sonnet" not in r.text and "opus" not in r.text
    stored = json.loads((evaldir / "acceptance_compare.json").read_text(encoding="utf-8"))
    (row,) = stored.values()
    assert row["winner"] == audit.sides("normal:1:a", 0, "sonnet", "opus")["B"]
    assert cl.post("/api/eval/acceptance/compare/item?id=normal:1:a&i=0", json={"pick": "C"}).status_code == 400
    r = cl.post("/api/eval/acceptance/compare/item?id=normal:1:a&i=0", json={"note": "근거가 맞다"})
    assert r.json()["pick"] == "B"                                            # the note kept the pick
    cl.post("/api/eval/acceptance/compare/item?id=normal:1:a&i=0", json={"pick": "unknown"})
    assert cl.get("/api/eval/acceptance/compare/targets").json()["done"] == 0  # 모르겠다 is not done
    page = cl.get("/eval/acceptance/compare")
    assert page.status_code == 200 and "판정 비교" in page.text


def test_a_finished_comparison_allows_a_baseline():
    spec = importlib.util.spec_from_file_location("acceptance_eval", ROOT / "scripts" / "acceptance_eval.py")
    ae = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ae)
    abc = {"A_audit": {"audited": 0, "unknown": 0},
           "cross": {"models": ["sonnet", "opus"], "sonnet_not_met_split": {"n": 3, "answered": 3},
                     "opus_not_met_split": {"n": 2, "answered": 2}}}
    assert ae.baseline_allowed(abc)
    abc["cross"]["opus_not_met_split"]["answered"] = 1      # one left at 모르겠다
    assert not ae.baseline_allowed(abc)
    assert not ae.baseline_allowed({"A_audit": {"audited": 0, "unknown": 0}})
