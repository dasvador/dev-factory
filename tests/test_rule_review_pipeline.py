"""규칙 대조 리뷰를 파이프라인 단계로 — 기본 off, 보고 전용.

PR #11 이 만든 리뷰어는 스크립트로만 돌았다. 계측은 그 스크립트로 세 번(run 1~3) 했고, 그 결론이
가이드 승격(#12)과 픽스처 수정(#17)을 낳았다. 이제 같은 판정을 파이프라인에서도 한다.

이 파일이 지키는 것 셋:

1. **판정이 한 곳에만 있다.** 계측 스크립트와 파이프라인 단계가 `app/services/rule_review.py` 를
   공유한다 — 갈리면 docs 의 숫자가 돌아가는 시스템을 설명하지 못하게 된다.
2. **기본 off.** 티켓당 모델 호출 한 번(실측 $0.3~0.4)이므로 켜는 것이 결정이어야 한다.
3. **보고 전용.** 실패해도 파이프라인을 깨지 않고, 배포를 미루지 않고, 티켓을 만들지 않는다.
   리뷰어가 틀릴 수 있다는 것을 #11 에서 실측했고(테스트만 바뀐 diff 를 위반으로 신고), 틀린 차단
   게이트는 놓친 지적보다 비싸다.
"""
import asyncio
from types import SimpleNamespace

import pytest

from app.services import rule_review
from app.services.post_commit_pipeline import PipelineResult, StepResult, post_commit_pipeline


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


TICKET = SimpleNamespace(id=42, title="메모 카드 정리")


# ------------------------------------------------------------------ the switch ----

def test_the_review_is_off_by_default():
    """모델 호출 한 번이 상시로 붙는 것은 결정이어야 한다."""
    assert rule_review.rule_review_enabled({}) is False


@pytest.mark.parametrize("value", ["on", "1", "true", "yes", "ON"])
def test_the_switch_turns_it_on(value):
    assert rule_review.rule_review_enabled({"FACTORY_RULE_REVIEW": value}) is True


@pytest.mark.parametrize("value", ["off", "0", "no", "", "maybe"])
def test_anything_else_leaves_it_off(value):
    assert rule_review.rule_review_enabled({"FACTORY_RULE_REVIEW": value}) is False


def test_the_model_is_configurable_but_defaults_to_the_measured_one():
    assert rule_review.rule_review_model({}) == rule_review.DEFAULT_MODEL
    assert rule_review.rule_review_model({"FACTORY_RULE_REVIEW_MODEL": "opus"}) == "opus"


# ------------------------------------------------------------------ the step ----

def test_skipped_when_the_switch_is_off(monkeypatch):
    monkeypatch.delenv("FACTORY_RULE_REVIEW", raising=False)
    called = []
    monkeypatch.setattr(rule_review, "review_ticket", lambda *a, **k: called.append(1))
    res = _run(post_commit_pipeline._run_rule_review(TICKET, "/tmp/ws", "abc1234"))
    assert res.skipped and res.success and "FACTORY_RULE_REVIEW" in res.output
    assert not called, "off must not spend a model call"


def test_skipped_without_a_commit(monkeypatch):
    monkeypatch.setenv("FACTORY_RULE_REVIEW", "on")
    res = _run(post_commit_pipeline._run_rule_review(TICKET, "/tmp/ws", ""))
    assert res.skipped and "no commit" in res.output


def test_a_clean_review_reports_one_line(monkeypatch, tmp_path):
    monkeypatch.setenv("FACTORY_RULE_REVIEW", "on")
    record = {"ticket": 42, "commit": "abc", "violations": 0, "ok": 5, "na": 3, "parsed": True,
              "verdicts": [], "reviewer_cost_usd": 0.31}

    async def fake_review(ticket, repo, *, model):
        assert ticket["id"] == 42 and ticket["commit_hash"] == "abc1234"
        return record

    monkeypatch.setattr(rule_review, "review_ticket", fake_review)
    monkeypatch.setattr(rule_review, "save_review", lambda rec, out_dir=tmp_path: tmp_path / "x.json")
    res = _run(post_commit_pipeline._run_rule_review(TICKET, "/tmp/ws", "abc1234"))
    assert res.success and not res.skipped
    assert res.output.startswith("Rule Review: clean")


def test_violations_are_reported_but_do_not_fail_the_step(monkeypatch, tmp_path):
    """보고 전용 — 위반이 있어도 success 다. 이게 깨지면 배포가 리뷰어 판정에 묶인다."""
    monkeypatch.setenv("FACTORY_RULE_REVIEW", "on")
    record = {"ticket": 42, "commit": "abc", "violations": 2, "ok": 1, "na": 0, "parsed": True,
              "verdicts": [{"rule": "Font Size = Design Token", "status": "violated", "evidence": "x"},
                           {"rule": "Responsive Design", "status": "violated", "evidence": "y"}],
              "reviewer_cost_usd": 0.4}

    async def fake_review(ticket, repo, *, model):
        return record

    monkeypatch.setattr(rule_review, "review_ticket", fake_review)
    monkeypatch.setattr(rule_review, "save_review", lambda rec, out_dir=tmp_path: tmp_path / "x.json")
    res = _run(post_commit_pipeline._run_rule_review(TICKET, "/tmp/ws", "abc1234"))
    assert res.success is True and res.skipped is False
    assert "2 violation(s)" in res.output and "Font Size" in res.output


def test_a_broken_reviewer_never_touches_the_ticket(monkeypatch):
    """SDK 미설치·모델 오류·타임아웃 — 무엇이든 티켓을 깨지 않고 SKIP 이 된다."""
    monkeypatch.setenv("FACTORY_RULE_REVIEW", "on")

    async def boom(ticket, repo, *, model):
        raise RuntimeError("No module named 'claude_agent_sdk'")

    monkeypatch.setattr(rule_review, "review_ticket", boom)
    res = _run(post_commit_pipeline._run_rule_review(TICKET, "/tmp/ws", "abc1234"))
    assert res.success and res.skipped and "claude_agent_sdk" in res.output


# ------------------------------------------------------------------ the summary line ----

def test_the_summary_line_names_the_rules_that_broke():
    rec = {"parsed": True, "violations": 4, "ok": 2,
           "verdicts": [{"rule": f"Rule {i}", "status": "violated"} for i in range(4)]}
    line = rule_review.summarise_record(rec)
    assert line.startswith("Rule Review: 4 violation(s)")
    assert "Rule 0" in line and "+1 more" in line


def test_an_unparseable_answer_says_so_rather_than_claiming_clean():
    assert "unparseable" in rule_review.summarise_record({"parsed": False, "violations": 0})


def test_the_pipeline_summary_shows_the_finding():
    result = PipelineResult()
    result.rule_review_result = StepResult(success=True, output="Rule Review: 1 violation(s) — Font Size")
    assert "- Rule Review: 1 violation(s) — Font Size" in result.summary


def test_a_skipped_review_is_absent_from_the_summary():
    """끈 상태에서 요약이 지저분해지지 않아야 한다 — Code Hygiene 과 같은 규칙."""
    result = PipelineResult()
    result.rule_review_result = StepResult(success=True, skipped=True, output="Rule Review: SKIP (…)")
    assert "Rule Review" not in result.summary


# ------------------------------------------------------------------ one judgement ----

def test_the_script_and_the_pipeline_share_the_judgement():
    """스크립트가 자기 복사본을 들고 있으면 계측 숫자가 파이프라인을 설명하지 못한다."""
    import importlib.util
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("sdk_ticket_review", root / "scripts" / "sdk_ticket_review.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for name in ("ticket_diff", "build_review_prompt", "parse_verdicts", "review_record",
                 "review_ticket", "run_reviewer", "REVIEW_SYSTEM"):
        assert getattr(mod, name) is getattr(rule_review, name), f"{name} is a copy, not the shared one"


def test_the_reviewer_tokens_reach_the_gateway_ledger(monkeypatch):
    """rule_review runs on the SDK: its ResultMessage.usage must land in the ledger's token columns
    like the CLI phases' (it passed only cost and turns)."""
    import claude_agent_sdk
    from claude_agent_sdk import ResultMessage
    from app.services import llm_gateway, sdk_memory_tools
    store = llm_gateway.MemoryGatewayStore()
    monkeypatch.setenv("FACTORY_LLM_GATEWAY", "on")
    monkeypatch.setattr(llm_gateway, "default_store", lambda: store)
    monkeypatch.setattr(sdk_memory_tools, "build_memory_tools", lambda project_id: [])
    usage = {"input_tokens": 11, "output_tokens": 22, "cache_read_input_tokens": 33, "cache_creation_input_tokens": 44}

    async def fake_query(prompt, options):
        yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=3,
                            session_id="s", total_cost_usd=0.5, usage=usage, result="ok")
    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)
    out = asyncio.run(rule_review.run_reviewer("p", model="haiku", ticket_id=1, project_id=None))
    row = store.calls[0]
    assert out["usage"] == usage and row["channel"] == "sdk" and row["cost_usd"] == 0.5 and row["num_turns"] == 3
    assert (row["input_tokens"], row["output_tokens"], row["cache_read_tokens"], row["cache_write_tokens"]) == (11, 22, 33, 44)
