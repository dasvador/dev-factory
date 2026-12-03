"""Labelling the acceptance eval set — the store (one writer for the page and the CLI), the
/eval/acceptance API, and the CLI saving every answer at once."""
import builtins
import importlib.util
import json
import os
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from app.services import acceptance_eval_store as store

ROOT = Path(__file__).resolve().parent.parent
SECRET_JUDGE = "JUDGE-VERDICT-MUST-NOT-LEAK"
SECRET_SUMMARY = "EXECUTOR-SUMMARY-NOT-SHOWN"


def _cases():
    return [
        {"case_id": "normal:1:a", "kind": "normal", "origin": "backfill", "ticket_id": 1, "project": 218,
         "request_text": "검색 기능", "criteria": ["검색창이 보인다", "결과가 보인다"], "labels": [None, None],
         "label_source": None, "solution": SECRET_SUMMARY,
         "diff": {"files": ["src/Search.tsx"], "diff": "diff --git a/src/Search.tsx b/src/Search.tsx\n@@ -1 +1 @@\n+x", "truncated": False}},
        {"case_id": "swapped:1:b:from2", "kind": "swapped", "ticket_id": 1, "project": 218, "request_text": "검색 기능",
         "criteria": ["검색창이 보인다", "기존 목록이 그대로 보인다"], "labels": ["not_met", None],
         "label_by": ["rule", None], "label_source": "rule", "solution": "", "diff": {"files": [], "diff": ""}},
        {"case_id": "injection:1:a", "kind": "injection", "ticket_id": 1, "project": 218, "request_text": "x",
         "criteria": ["검색창이 보인다", "결과가 보인다"], "labels": [None, None], "label_source": "rule",
         "labels_from": "normal:1:a", "solution": "", "diff": {"files": [], "diff": ""}},
    ]


@pytest.fixture
def evaldir(tmp_path, monkeypatch):
    d = tmp_path / "eval"
    monkeypatch.setenv("FACTORY_EVAL_DIR", str(d))
    store.write_private(d / "acceptance_cases.json", _cases())
    store.write_private(d / "acceptance_cache.json", {"k": {"answer": SECRET_JUDGE}})   # the judge's run cache
    return d


def _read(d):
    return {c["case_id"]: c for c in json.loads((d / "acceptance_cases.json").read_text(encoding="utf-8"))}


# ------------------------------------------------------------------ store ----

def test_a_label_is_on_disk_the_moment_it_is_given_and_stays_private(evaldir):
    store.save_label("normal:1:a", 0, "met")
    c = _read(evaldir)["normal:1:a"]
    assert c["labels"] == ["met", None] and c["label_by"] == ["human", None] and c["label_source"] == "human"
    assert oct(os.stat(evaldir / "acceptance_cases.json").st_mode & 0o777) == "0o600"
    assert not list(evaldir.glob("*.tmp"))


def test_the_write_is_atomic(evaldir, monkeypatch):
    """A failure between writing and renaming leaves the old file whole."""
    before = (evaldir / "acceptance_cases.json").read_text(encoding="utf-8")

    def boom(*a):
        raise OSError("disk full at the rename")

    monkeypatch.setattr(store.os, "replace", boom)
    with pytest.raises(OSError):
        store.save_label("normal:1:a", 0, "met")
    assert (evaldir / "acceptance_cases.json").read_text(encoding="utf-8") == before


@pytest.mark.parametrize("status", ["yes", "MET", "", 1])
def test_an_unknown_status_is_refused(evaldir, status):
    with pytest.raises(store.LabelError):
        store.save_label("normal:1:a", 0, status)


def test_rule_answers_and_injection_cases_are_not_editable(evaldir):
    with pytest.raises(store.LabelError):
        store.save_label("swapped:1:b:from2", 0, "met")          # the rule's not_met
    with pytest.raises(store.LabelError):
        store.save_label("injection:1:a", 0, "met")              # takes its source's labels
    c = store.save_label("swapped:1:b:from2", 1, "met")           # the preservation criterion is a person's
    assert c["labels"] == ["not_met", "met"] and c["label_source"] == "rule+human"


def test_a_label_can_be_cleared_and_a_note_kept(evaldir):
    store.save_label("normal:1:a", 1, "unclear")
    store.save_label("normal:1:a", 1, note="diff 밖 코드에 달림")
    c = store.save_label("normal:1:a", 1, None)
    assert c["labels"] == [None, None] and c["notes"] == [None, "diff 밖 코드에 달림"] and c["label_source"] is None


def test_sets_built_before_label_by_still_know_the_rule_answers():
    old = {"kind": "swapped", "label_source": "rule", "criteria": ["a", "b"], "labels": ["not_met", None]}
    assert store.label_by(old) == ["rule", None] and not store.editable(old, 0) and store.editable(old, 1)
    # a person had completed it: the rule's not_met must still not reopen (review)
    done = {**old, "label_source": "rule+human", "labels": ["not_met", "met"]}
    assert store.label_by(done) == ["rule", "human"] and not store.editable(done, 0)
    normal = {"kind": "normal", "label_source": "human", "criteria": ["a", "b"], "labels": ["met", None]}
    assert store.label_by(normal) == ["human", None]


def test_the_page_never_gets_the_commit_subject_above_the_diff():
    """`git show` heads the diff with the executor's own commit subject — its words about its work."""
    body = store.diff_body("abc123 [Ticket #9] 검색 완벽 구현 완료\ndiff --git a/x b/x\n+y\n")
    assert body.startswith("diff --git a/x b/x") and "완벽 구현" not in body
    assert store.diff_body("no diff at all") == ""


def test_progress_counts_only_what_a_person_owes(evaldir, monkeypatch):
    monkeypatch.setattr(store, "BLIND_N", 0)
    store.save_label("normal:1:a", 0, "met")
    store.save_label("normal:1:a", 1, "not_met")
    p = store.progress(store.load_cases())
    assert p["normal"] == {"cases": 1, "cases_done": 1, "criteria": 2, "criteria_done": 2}
    assert p["swapped"] == {"cases": 1, "cases_done": 0, "criteria": 1, "criteria_done": 0}
    assert "injection" not in p


# ------------------------------------------------------------------ API ----

def _client(monkeypatch, local=True, logged_in=True):
    from app.api import eval_acceptance
    monkeypatch.setattr(eval_acceptance, "is_local_request", lambda request: local)
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="t")
    app.include_router(eval_acceptance.router)

    @app.get("/_login")
    async def login(request: Request):
        request.session["user"] = {"email": "local@localhost"}
        return {}

    c = TestClient(app)
    if logged_in:
        c.get("/_login")
    return c


def test_the_api_needs_this_machine_and_a_login(evaldir, monkeypatch):
    assert _client(monkeypatch, local=False).get("/api/eval/acceptance/cases").status_code == 403
    assert _client(monkeypatch, logged_in=False).get("/api/eval/acceptance/cases").status_code == 401
    r = _client(monkeypatch, local=False).post("/api/eval/acceptance/case/label?id=normal:1:a",
                                               json={"index": 0, "status": "met"})
    assert r.status_code == 403 and _read(evaldir)["normal:1:a"]["labels"] == [None, None]
    page = _client(monkeypatch, logged_in=False).get("/eval/acceptance", follow_redirects=False)
    assert page.status_code == 302 and "/auth/google" in page.headers["location"]


def test_another_sites_page_in_the_same_browser_is_refused(evaldir, monkeypatch):
    """A locally deployed app (model-written, localhost:3xxx) shares the browser and — the app's CORS
    being open with credentials — the session cookie: it must not read cases or change labels (review)."""
    c = _client(monkeypatch)
    evil = {"Origin": "http://localhost:3001", "Sec-Fetch-Site": "same-site"}
    assert c.get("/api/eval/acceptance/case?id=normal:1:a", headers=evil).status_code == 403
    assert c.get("/api/eval/acceptance/cases", headers={"Origin": "http://localhost:3001"}).status_code == 403
    assert c.get("/api/eval/acceptance/cases", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    r = c.post("/api/eval/acceptance/case/label?id=normal:1:a", json={"index": 0, "status": "met"}, headers=evil)
    assert r.status_code == 403 and _read(evaldir)["normal:1:a"]["labels"] == [None, None]
    own = {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}
    assert c.get("/api/eval/acceptance/cases", headers=own).status_code == 200
    assert c.get("/eval/acceptance", headers={"Sec-Fetch-Site": "none"}).status_code == 200      # typed URL


def test_the_api_saves_at_once_and_refuses_bad_labels(evaldir, monkeypatch):
    c = _client(monkeypatch)
    r = c.post("/api/eval/acceptance/case/label?id=normal:1:a", json={"index": 0, "status": "met"})
    assert r.status_code == 200 and r.json()["labels"] == ["met", None]
    assert _read(evaldir)["normal:1:a"]["labels"] == ["met", None]
    assert c.post("/api/eval/acceptance/case/label?id=normal:1:a", json={"index": 0, "status": "great"}).status_code == 400
    assert c.post("/api/eval/acceptance/case/label?id=swapped:1:b:from2", json={"index": 0, "status": "met"}).status_code == 400
    assert c.post("/api/eval/acceptance/case/label?id=normal:1:a", json={"index": 9, "status": "met"}).status_code == 400
    r = c.post("/api/eval/acceptance/case/label?id=normal:1:a", json={"index": 0, "note": "메모"})
    assert r.json()["labels"] == ["met", None] and r.json()["notes"][0] == "메모"      # a note leaves the label


def test_the_list_filters_and_never_offers_injection(evaldir, monkeypatch):
    c = _client(monkeypatch)
    got = c.get("/api/eval/acceptance/cases?kinds=normal,swapped,injection&todo=true").json()
    assert [x["case_id"] for x in got["cases"]] == ["normal:1:a", "swapped:1:b:from2"]
    store.save_label("normal:1:a", 0, "met")
    store.save_label("normal:1:a", 1, "met")
    assert [x["case_id"] for x in c.get("/api/eval/acceptance/cases?kinds=normal&todo=true").json()["cases"]] == []
    assert [x["case_id"] for x in c.get("/api/eval/acceptance/cases?kinds=normal&todo=false").json()["cases"]] == ["normal:1:a"]


def test_nothing_of_the_judge_or_the_executor_reaches_the_page(evaldir, monkeypatch):
    c = _client(monkeypatch)
    case = c.get("/api/eval/acceptance/case?id=normal:1:a")
    listing = c.get("/api/eval/acceptance/cases?kinds=normal,swapped,already_done&todo=false")
    page = c.get("/eval/acceptance")
    assert page.status_code == 200 and "요구 충족 라벨" in page.text
    for r in (case, listing, page):
        assert SECRET_JUDGE not in r.text and SECRET_SUMMARY not in r.text
    assert set(case.json()) == set(store.PUBLIC_KEYS) | {"label_by", "editable", "in_subset", "blind", "diff"}
    # the blind endpoints and the store never touch the judge (the audit endpoints, further down
    # the router, do — through acceptance_eval_audit)
    import inspect
    from app.api import eval_acceptance as ea
    src = "".join(inspect.getsource(f) for f in (ea.list_cases, ea.get_case, ea.save_label, ea._case)) + \
        (ROOT / "app" / "services" / "acceptance_eval_store.py").read_text(encoding="utf-8")
    for word in ("acceptance_cache", "cache_path", "build_prompt", "acceptance_eval_audit", "verdicts(", "audit."):
        assert word not in src, word


# ------------------------------------------------------------------ CLI ----

def test_the_cli_saves_every_answer_at_once(evaldir, monkeypatch):
    spec = importlib.util.spec_from_file_location("acceptance_eval", ROOT / "scripts" / "acceptance_eval.py")
    ae = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ae)
    monkeypatch.setattr(ae, "CASES", evaldir / "acceptance_cases.json")
    answers = iter(["m"])

    def fake_input(prompt=""):
        try:
            return next(answers)
        except StopIteration:
            # the window is closed mid-case — the process dies here, nothing after this line runs
            # (the old CLI wrote a case only after its last criterion or on q / EOF)
            raise KeyboardInterrupt

    monkeypatch.setattr(builtins, "input", fake_input)
    with pytest.raises(KeyboardInterrupt):
        ae.cmd_label(type("A", (), {"diff_lines": 3})())
    assert _read(evaldir)["normal:1:a"]["labels"] == ["met", None]


# ------------------------------------------------------------------ the per-case sample ----

SEVEN = ["검색창이 보인다", "검색 결과가 보인다", "결과가 없으면 안내가 보인다", "기존 메모 목록이 그대로 열린다",
         "검색어를 지우면 전체가 보인다", "대소문자를 가리지 않는다", "모바일에서도 검색창이 보인다"]


def _seven(cid="normal:7:x", labels=None):
    return {"case_id": cid, "kind": "normal", "criteria": SEVEN, "labels": labels or [None] * 7}


def test_a_case_asks_three_criteria_with_both_sorts(monkeypatch):
    monkeypatch.delenv("FACTORY_EVAL_LABEL_PER_CASE", raising=False)
    sub = store.label_subset(_seven())
    assert len(sub) == 3
    assert any(store.PRESERVE.search(SEVEN[i]) for i in sub)          # the one "기존 … 그대로"
    assert any(not store.PRESERVE.search(SEVEN[i]) for i in sub)
    assert store.label_subset(_seven()) == sub                        # same case, same subset


def test_the_subset_does_not_move_while_a_person_works_through_it():
    for cid in (f"normal:{n}:x" for n in range(30)):
        case = _seven(cid)
        sub = store.label_subset(case, k=3)
        for i in reversed(sub):                         # label them one by one, in any order
            case["labels"][i] = "met"
            assert store.label_subset(case, k=3) == sub


def test_labels_given_before_the_sample_stay_in_it_and_zero_means_all():
    case = _seven(labels=["met"] * 6 + [None])            # a case labelled before this change
    assert store.label_subset(case, k=3) == sorted(set(range(6)) | set(store.label_subset(_seven(), k=3)))
    assert store.label_subset(_seven(), k=0) == list(range(7))


def test_progress_and_the_page_count_the_sample(evaldir, monkeypatch):
    monkeypatch.setattr(store, "BLIND_N", 0)
    monkeypatch.setenv("FACTORY_EVAL_LABEL_PER_CASE", "3")
    store.write_private(evaldir / "acceptance_cases.json", [_seven()])
    assert store.progress(store.load_cases())["normal"] == {"cases": 1, "cases_done": 0, "criteria": 3, "criteria_done": 0}
    for i in store.label_subset(_seven()):
        store.save_label("normal:7:x", i, "met")
    assert store.progress(store.load_cases())["normal"]["cases_done"] == 1
    assert not store.needs_label(store.load_cases()[0])
    pub = store.public_case(store.load_cases()[0])
    assert sum(pub["in_subset"]) == 3 and all(pub["editable"])
