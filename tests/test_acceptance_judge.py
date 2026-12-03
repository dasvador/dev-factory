"""acceptance_judge — step 3: per-criterion verdicts on the work commit, report-only."""
import asyncio
import json
import subprocess
from types import SimpleNamespace

import pytest

from app.services import acceptance_judge as aj

CRITERIA = ["메모를 검색할 수 있다", "검색 결과에 제목이 보인다", "기존 메모가 그대로 열린다"]


def test_off_unless_turned_on():
    assert not aj.enabled({})
    assert not aj.enabled({"FACTORY_ACCEPTANCE_JUDGE": "off"})
    assert aj.enabled({"FACTORY_ACCEPTANCE_JUDGE": "on"})


def test_the_prompt_names_the_diff_as_the_only_evidence_and_numbers_the_criteria():
    p = aj.build_prompt("검색 기능 추가해줘", CRITERIA,
                        {"files": ["src/app/search.tsx"], "diff": "+export function Search()", "truncated": True},
                        "검색을 추가했습니다")
    assert "1. 메모를 검색할 수 있다" in p and "3. 기존 메모가 그대로 열린다" in p
    assert "src/app/search.tsx" in p and "+export function Search()" in p
    assert "근거가 아니다" in p          # the summary is a claim, not evidence
    assert "잘렸다" in p                 # a truncated diff is said so


def test_parse_gives_exactly_one_verdict_per_criterion():
    answer = "결과:\n" + json.dumps({"verdicts": [
        {"index": 1, "status": "met", "evidence": "search.tsx:12 검색 입력"},
        {"index": 1, "status": "not_met", "evidence": "중복 — 무시"},
        {"index": 2, "status": "MAYBE", "evidence": "?"},
        {"index": 9, "status": "met", "evidence": "없는 번호"},
    ]}, ensure_ascii=False)
    items = aj.parse(answer, CRITERIA)
    assert [i["status"] for i in items] == ["met", "unclear", "unclear"]
    assert items[0]["criterion"] == CRITERIA[0] and items[0]["evidence"].startswith("search.tsx")
    assert items[2]["evidence"] == "판정 없음"


def test_parse_refuses_an_answer_with_nothing_usable():
    for answer in (None, "", "모르겠다", "{not json}", '{"verdicts": "x"}', '{"verdicts": [{"index": 0}]}'):
        assert aj.parse(answer, CRITERIA) is None


def test_record_counts_and_summary_line():
    items = [{"criterion": c, "status": s, "evidence": ""} for c, s in zip(CRITERIA, ["met", "not_met", "unclear"])]
    rec = aj.record(items, commit="abc", criteria_source="auto", diff_truncated=False)
    assert (rec["met"], rec["not_met"], rec["unclear"], rec["total"]) == (1, 1, 1, 3)
    assert aj.summary_line(rec) == "Acceptance: 1/3 met (미충족 1, 불명 1)"


def test_aggregate_rates_count_unclear_apart_from_misses():
    a = {"met": 3, "not_met": 0, "unclear": 0, "total": 3}
    b = {"met": 1, "not_met": 1, "unclear": 2, "total": 4}
    s = aj.aggregate([a, b, None, {"total": 0}])
    assert s["tickets_judged"] == 2 and s["tickets_all_met"] == 1 and s["tickets_with_not_met"] == 1
    assert s["items"] == {"met": 4, "not_met": 1, "unclear": 2, "total": 7}
    assert s["met_rate"] == 0.8 and s["unclear_rate"] == round(2 / 7, 3)
    assert aj.aggregate([])["met_rate"] is None


def test_judge_skips_a_ticket_without_criteria(monkeypatch):
    async def ask(*a):  # pragma: no cover — must not be called
        raise AssertionError("no criteria, no call")
    t = SimpleNamespace(id=1, project_id=1, acceptance_criteria=None, request_text="x", solution="")
    assert asyncio.run(aj.judge(t, "/nowhere", "abc", ask=ask)) is None


# ------------------------------------------------------------------ judge() on a real commit ----

class _FakeSession:
    def __init__(self, sink):
        self.sink = sink

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, stmt, params=None):
        self.sink.append((str(stmt), params))

    async def commit(self):
        pass


def _repo(tmp_path):
    def run(*a):
        return subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True, text=True).stdout
    run("init", "-q")
    run("config", "user.email", "t@t")
    run("config", "user.name", "t")
    (tmp_path / "search.tsx").write_text("export function Search() { return <input placeholder='검색' /> }\n")
    (tmp_path / "project_structure.md").write_text("# noise\n")
    run("add", ".")
    run("commit", "-qm", "검색 추가")
    return run("rev-parse", "HEAD").strip()


def test_judge_sends_the_work_diff_and_stores_one_verdict_per_criterion(tmp_path, monkeypatch):
    import app.models as models
    sha = _repo(tmp_path)
    writes = []
    monkeypatch.setattr(models, "async_session_maker", lambda: _FakeSession(writes))
    seen = {}

    async def ask(prompt, ticket_id, project_id):
        seen["prompt"] = prompt
        return json.dumps({"verdicts": [{"index": 1, "status": "met", "evidence": "search.tsx:1"},
                                        {"index": 2, "status": "not_met", "evidence": "제목 표시 없음"}]})

    t = SimpleNamespace(id=7, project_id=3, request_text="검색 기능", solution="검색과 제목 표시를 추가했습니다",
                        acceptance_criteria={"items": CRITERIA, "source": "user"})
    rec = asyncio.run(aj.judge(t, str(tmp_path), sha, ask=ask))
    assert "export function Search()" in seen["prompt"]
    assert "project_structure.md" not in seen["prompt"].split("<files>")[1]     # noise dropped
    assert [i["status"] for i in rec["items"]] == ["met", "not_met", "unclear"]
    assert rec["commit"] == sha and rec["criteria_source"] == "user"
    (sql, params), = writes
    assert "acceptance_verdict" in sql and params["id"] == 7
    assert json.loads(params["v"])["not_met"] == 1


def _git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.parametrize("kind", ["merge", "noise-only"])
def test_a_commit_that_cannot_show_the_work_is_skipped_not_judged_absent(tmp_path, monkeypatch, kind):
    """review [high]: `commit_hash` can be the merge commit `pull --no-rebase` made — `git show`
    lists no files, and rule 3 turned every implemented criterion into not_met."""
    import app.models as models
    _repo(tmp_path)
    if kind == "merge":
        _git(tmp_path, "checkout", "-qb", "side")
        (tmp_path / "other.txt").write_text("x\n")
        _git(tmp_path, "add", ".")
        _git(tmp_path, "commit", "-qm", "side")
        _git(tmp_path, "checkout", "-q", "-")
        (tmp_path / "search.tsx").write_text("export function Search() { return null }\n")
        _git(tmp_path, "commit", "-qam", "main")
        _git(tmp_path, "merge", "-q", "--no-edit", "side")
    else:
        (tmp_path / "project_structure.md").write_text("# changed\n")
        _git(tmp_path, "commit", "-qam", "structure only")
    sha = _git(tmp_path, "rev-parse", "HEAD")
    writes = []
    monkeypatch.setattr(models, "async_session_maker", lambda: _FakeSession(writes))

    async def ask(*a):  # pragma: no cover — must not be called
        raise AssertionError("an empty diff must not reach the model")

    t = SimpleNamespace(id=7, project_id=3, request_text="x", solution="",
                        acceptance_criteria={"items": CRITERIA, "source": "auto"})
    # the reason, not just the skip: a merge must be caught as a merge — a conflict-resolved one
    # DOES list files (only the conflicted ones), so the empty-diff check alone would judge it
    with pytest.raises(aj.Skip, match="merge" if kind == "merge" else "no reviewable"):
        asyncio.run(aj.judge(t, str(tmp_path), sha, ask=ask))
    assert writes == []


def test_parse_finds_the_json_among_prose_braces():
    answer = '판정: {기준 1} 은 충족.\n{"verdicts": [{"index": 1, "status": "met", "evidence": "a"}]}\n끝 {메모}'
    assert [i["status"] for i in aj.parse(answer, CRITERIA)] == ["met", "unclear", "unclear"]


def test_judge_stores_nothing_when_the_model_gives_nothing_usable(tmp_path, monkeypatch):
    import app.models as models
    sha = _repo(tmp_path)
    writes = []
    monkeypatch.setattr(models, "async_session_maker", lambda: _FakeSession(writes))

    async def ask(*a):
        return None

    t = SimpleNamespace(id=7, project_id=3, request_text="x", solution="",
                        acceptance_criteria={"items": CRITERIA, "source": "auto"})
    assert asyncio.run(aj.judge(t, str(tmp_path), sha, ask=ask)) is None
    assert writes == []


# ------------------------------------------------------------------ the pipeline step ----

def _step(ticket, commit="abc1234"):
    from app.services.post_commit_pipeline import post_commit_pipeline
    return asyncio.new_event_loop().run_until_complete(
        post_commit_pipeline._run_acceptance_judge(ticket, "/tmp/ws", commit))


TICKET = SimpleNamespace(id=42, acceptance_criteria={"items": CRITERIA, "source": "auto"})


def test_the_step_is_skipped_when_off_or_without_criteria_or_commit(monkeypatch):
    called = []

    async def judge(*a, **k):
        called.append(1)

    monkeypatch.setattr(aj, "judge", judge)
    monkeypatch.delenv("FACTORY_ACCEPTANCE_JUDGE", raising=False)
    assert "FACTORY_ACCEPTANCE_JUDGE" in _step(TICKET).output
    monkeypatch.setenv("FACTORY_ACCEPTANCE_JUDGE", "on")
    assert "no criteria" in _step(SimpleNamespace(id=1, acceptance_criteria=None)).output
    assert "no commit" in _step(TICKET, commit="").output
    assert called == []


def test_the_step_reports_and_never_fails(monkeypatch):
    from app.services import post_commit_pipeline as pcp
    monkeypatch.setenv("FACTORY_ACCEPTANCE_JUDGE", "on")

    async def quiet(*a, **k):
        pass

    monkeypatch.setattr(pcp.execution_logger, "log_ticket_info", quiet)
    monkeypatch.setattr(pcp.execution_logger, "log_ticket_warning", quiet)
    items = [{"criterion": c, "status": "met", "evidence": ""} for c in CRITERIA]

    async def ok(*a, **k):
        return aj.record(items, commit="abc", criteria_source="auto", diff_truncated=False)

    monkeypatch.setattr(aj, "judge", ok)
    res = _step(TICKET)
    assert res.success and not res.skipped and res.output == "Acceptance: 3/3 met (미충족 0)"

    async def boom(*a, **k):
        raise RuntimeError("git show failed")

    monkeypatch.setattr(aj, "judge", boom)
    res = _step(TICKET)
    assert res.success and res.skipped and "git show failed" in res.output


def test_the_summary_shows_the_judge_line_only_when_it_ran():
    from app.services.post_commit_pipeline import PipelineResult, StepResult
    r = PipelineResult(acceptance_result=StepResult(success=True, output="Acceptance: 2/3 met (미충족 1)"))
    assert "- Acceptance: 2/3 met (미충족 1)" in r.summary
    r = PipelineResult(acceptance_result=StepResult(success=True, skipped=True, output="Acceptance: SKIP (x)"))
    assert "Acceptance" not in r.summary
