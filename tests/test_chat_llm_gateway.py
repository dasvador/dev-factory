"""대화하기가 LLM 게이트웨이를 지나는가 — 원장 · 함대 쿨다운 · 거절 안내.

대화 턴은 PTYPhaseSession 을 쓸 수 없다(출력을 다 모은 뒤에야 돌려준다 — 스트리밍이
안 된다). 그래서 `stream_turn` 이 자기 CLI 프로세스를 `llm_gateway.call()` 로 감싸고,
요약·RAG 판정 같은 일회성 호출은 `llm_gateway.oneshot_text()` 를 지난다.
"""
import asyncio
import json
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services import conversation_service as cs
from app.services import llm_gateway as gw


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_GATEWAY", "on")
    monkeypatch.delenv("FACTORY_LLM_MAX_INFLIGHT", raising=False)
    st = gw.MemoryGatewayStore()
    monkeypatch.setattr(gw, "_default_store", st)
    monkeypatch.setattr("app.services.ticket_claim.worker_id", lambda environ=None: "test-worker")
    return st


def _proc(lines, stderr=b"", returncode=0):
    lines = list(lines)

    class _Stdout:
        async def readline(self):
            return lines.pop(0) if lines else b""

    class _Stderr:
        async def read(self):
            return stderr

    proc = SimpleNamespace(stdout=_Stdout(), stderr=_Stderr(), returncode=returncode)
    proc.stdin = SimpleNamespace(write=lambda b: None, drain=AsyncMock(), close=lambda: None)
    proc.wait = AsyncMock(return_value=returncode)
    proc.kill = lambda: None
    return proc


def _text(t):
    return json.dumps({"type": "stream_event", "event": {
        "type": "content_block_delta", "delta": {"type": "text_delta", "text": t}}}).encode()


def _result(text, *, is_error=False, cost=0.0123):
    return json.dumps({"type": "result", "subtype": "success", "is_error": is_error, "result": text,
                       "total_cost_usd": cost, "num_turns": 1,
                       "usage": {"input_tokens": 11, "output_tokens": 22,
                                 "cache_read_input_tokens": 33, "cache_creation_input_tokens": 44}}).encode()


async def _turn(proc, *, code_mode=False):
    spawn = AsyncMock(return_value=proc)
    events = []
    with patch.object(cs, "_referenced_tickets_section", AsyncMock(return_value="")), \
         patch.object(cs, "_build_system_context", AsyncMock(return_value="SYS")), \
         patch("app.services.rag_retrieval_service.retrieve_for_context", AsyncMock(return_value=("", []))), \
         patch.object(asyncio, "create_subprocess_exec", spawn):
        async for ev in cs.stream_turn(project_id=7, history=[], user_text="q", image_rel_paths=[],
                                       cwd=".", code_mode=code_mode):
            events.append(ev)
    return events, spawn


# ------------------------------------------------------------------ the streaming turn ----

@pytest.mark.asyncio
async def test_a_chat_turn_writes_one_ledger_row_with_cost_and_tokens(store):
    events, _ = await _turn(_proc([_text("안녕하세요"), _result("안녕하세요")]))
    assert events[-1] == {"type": "done", "content": "안녕하세요"}
    [row] = store.calls
    assert (row["channel"], row["phase_name"], row["project_id"], row["status"]) == ("cli", "chat_turn", 7, "success")
    assert row["cost_usd"] == pytest.approx(0.0123)
    assert (row["input_tokens"], row["output_tokens"], row["cache_read_tokens"]) == (11, 22, 33)
    assert row["duration_ms"] is not None


@pytest.mark.asyncio
async def test_during_a_fleet_cooldown_the_cli_is_never_started(store):
    until = datetime.now() + timedelta(hours=1)
    store.cooldown = (until, "You've hit your usage limit")
    events, spawn = await _turn(_proc([_text("x")]))
    spawn.assert_not_called()
    [err] = [e for e in events if e["type"] == "error"]
    assert "사용량 한도" in err["message"] and until.strftime("%H:%M") in err["message"]
    assert not any(e["type"] == "done" for e in events)
    assert store.calls[0]["status"] == "refused"


@pytest.mark.asyncio
async def test_a_limit_hit_in_chat_cools_the_whole_fleet(store):
    notice = "You've hit your usage limit · resets 9pm (Asia/Seoul)"
    await _turn(_proc([_text(notice), _result(notice, is_error=True)]))
    assert store.calls[0]["status"] == "rate_limited"
    assert store.cooldown is not None          # the ticket executor now stops claiming too


@pytest.mark.asyncio
async def test_an_answer_that_merely_talks_about_limits_does_not(store):
    # A user asks about Claude plans; the answer quotes the limit words. That is not a limit.
    answer = ("Max 플랜은 5-hour limit 단위로 사용량을 셉니다. 'usage limit reached' 가 뜨면 리셋까지 기다려야 하고, "
              "팩토리는 그 문구를 감지해 함대 쿨다운을 겁니다. ") * 5
    await _turn(_proc([_text(answer), _result(answer)]))
    assert store.calls[0]["status"] == "success"
    assert store.cooldown is None


@pytest.mark.asyncio
async def test_a_turn_without_a_result_line_is_recorded_as_failed(store):
    await _turn(_proc([_text("부분 답")], stderr=b"boom", returncode=1))
    row = store.calls[0]
    assert row["status"] == "failed" and "boom" in row["failure_reason"]


@pytest.mark.asyncio
async def test_code_mode_turns_have_their_own_phase(store):
    with patch.object(cs, "_list_untracked", lambda *a, **kw: set()), \
         patch.object(cs, "_revert_tracked_changes", lambda cwd: []):
        await _turn(_proc([_text("ok"), _result("ok")]), code_mode=True)
    assert store.calls[0]["phase_name"] == "chat_turn_code"


@pytest.mark.asyncio
async def test_a_chat_turn_waits_only_briefly_for_an_inflight_slot(store, monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_MAX_INFLIGHT", "1")
    store.calls.append({"status": "running", "id": 1})            # the one slot is taken
    monkeypatch.setattr(cs, "_CHAT_ADMIT_TIMEOUT", 0)
    started = time.monotonic()
    events, spawn = await _turn(_proc([_text("x")]))
    assert time.monotonic() - started < 5                          # not FACTORY_LLM_ADMIT_TIMEOUT (600s)
    spawn.assert_not_called()
    assert any(e["type"] == "error" and "몰려" in e["message"] for e in events)


@pytest.mark.asyncio
async def test_a_short_answer_quoting_the_limit_notice_is_not_a_limit(store):
    # "한도 걸리면 뭐라고 떠?" — answered by quoting the notice. Success = not evidence.
    answer = "이렇게 뜹니다: You've hit your usage limit · resets 9pm (Asia/Seoul)"
    await _turn(_proc([_text(answer), _result(answer)]))
    assert store.calls[0]["status"] == "success" and store.cooldown is None


@pytest.mark.asyncio
async def test_an_assistant_error_line_fails_the_turn_even_without_is_error(store):
    notice = "You've hit your usage limit · resets 9pm (Asia/Seoul)"
    err = json.dumps({"type": "assistant", "error": "rate_limit",
                      "message": {"content": [{"type": "text", "text": notice}]}}).encode()
    await _turn(_proc([err, _result(notice)]))
    assert store.calls[0]["status"] == "rate_limited" and store.cooldown is not None


@pytest.mark.asyncio
async def test_a_turn_cut_at_a_user_marker_is_still_a_delivered_answer(store):
    await _turn(_proc([_text("확인할까요?\n[사용자] 응"), _result("x")]))
    assert store.calls[0]["status"] == "success"


@pytest.mark.asyncio
async def test_a_disconnect_under_anyio_closes_the_row_and_stops_the_cli(store):
    """Starlette cancels through an anyio cancel scope, which re-cancels every await until the
    scope exits — the unshielded ledger write never ran and the row stayed `running`."""
    import anyio

    real_end = store.end

    async def suspending_end(call_id, fields):   # a real store awaits I/O here
        await asyncio.sleep(0.01)
        await real_end(call_id, fields)

    store.end = suspending_end
    killed = []

    class _Slow:
        n = 0

        async def readline(self):
            self.n += 1
            if self.n == 1:
                return _text("부분")
            await asyncio.sleep(30)

    proc = _proc([])
    proc.stdout = _Slow()
    proc.kill = lambda: killed.append(True)
    got = []
    with patch.object(cs, "_referenced_tickets_section", AsyncMock(return_value="")), \
         patch.object(cs, "_build_system_context", AsyncMock(return_value="SYS")), \
         patch("app.services.rag_retrieval_service.retrieve_for_context", AsyncMock(return_value=("", []))), \
         patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)):
        with anyio.CancelScope() as scope:
            async for ev in cs.stream_turn(project_id=7, history=[], user_text="q", image_rel_paths=[], cwd="."):
                got.append(ev)
                if ev["type"] == "delta":
                    scope.cancel()
    await asyncio.sleep(0.1)                     # the shielded close finishes on its own
    assert killed, "the CLI kept running after the client left"
    assert store.calls[0]["status"] == "failed"
    assert store.calls[0]["failure_kind"] == "client_disconnected"


def test_the_result_line_parser():
    assert cs.cli_result_from_line(_result("hi"))["result"] == "hi"
    assert cs.cli_result_from_line(_text('"result"')) is None
    assert cs.cli_result_from_line(b"not json") is None


# ------------------------------------------------------------------ one-shot helpers ----

def _oneshot_proc(stdout: bytes, returncode=0):
    proc = MagicMock()
    proc.communicate = AsyncMock(return_value=(stdout, b""))
    proc.returncode = returncode
    return proc


@pytest.mark.asyncio
async def test_oneshot_reads_the_json_envelope_and_records_it(store):
    out = json.dumps({"type": "result", "is_error": False, "result": "요약", "total_cost_usd": 0.001,
                      "usage": {"input_tokens": 5, "output_tokens": 6}}).encode()
    spawn = AsyncMock(return_value=_oneshot_proc(out))
    with patch.object(asyncio, "create_subprocess_exec", spawn):
        text = await gw.oneshot_text("p", phase_name="chat_summary", project_id=3)
    assert text == "요약"
    args, kwargs = spawn.call_args
    assert args[:6] == ("claude", "--print", "--model", "haiku", "--output-format", "json")
    from app.core.workspace_paths import prompt_only_cwd
    assert kwargs["cwd"] == prompt_only_cwd()              # not the repo root (CLAUDE.md tax)
    [row] = store.calls
    assert (row["phase_name"], row["project_id"], row["status"], row["cost_usd"]) == ("chat_summary", 3, "success", 0.001)


@pytest.mark.asyncio
async def test_oneshot_is_refused_without_spawning_during_a_cooldown(store):
    store.cooldown = (datetime.now() + timedelta(minutes=10), "limit")
    spawn = AsyncMock()
    with patch.object(asyncio, "create_subprocess_exec", spawn):
        assert await gw.oneshot_text("p", phase_name="rag_judge") is None
    spawn.assert_not_called()


@pytest.mark.asyncio
async def test_oneshot_error_results_are_none(store):
    out = json.dumps({"type": "result", "is_error": True, "result": "API Error"}).encode()
    with patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=_oneshot_proc(out, 1))):
        assert await gw.oneshot_text("p", phase_name="rag_judge") is None
    assert store.calls[0]["status"] == "failed"


@pytest.mark.asyncio
async def test_a_summary_that_quotes_limit_words_does_not_cool_the_fleet(store):
    out = json.dumps({"type": "result", "is_error": False,
                      "result": "- 사용자가 'You've hit your usage limit · resets 9pm' 문구의 의미를 물음"}).encode()
    with patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=_oneshot_proc(out))):
        assert (await gw.oneshot_text("p", phase_name="chat_summary")).startswith("- 사용자가")
    assert store.calls[0]["status"] == "success" and store.cooldown is None


@pytest.mark.asyncio
async def test_oneshot_passes_extra_args_after_the_fixed_ones(store):
    out = json.dumps({"type": "result", "is_error": False, "result": "ok"}).encode()
    spawn = AsyncMock(return_value=_oneshot_proc(out))
    with patch.object(asyncio, "create_subprocess_exec", spawn):
        await gw.oneshot_text("p", phase_name="lesson_extract", extra_args=["--tools", ""])
    assert spawn.call_args.args == ("claude", "--print", "--model", "haiku", "--output-format", "json",
                                    "--tools", "")


@pytest.mark.asyncio
async def test_a_cancelled_oneshot_kills_its_cli(store):
    """A cancelled caller (shutdown drain) must not leave `claude` running as an orphan."""
    killed = []
    proc = MagicMock()

    async def never(_input):
        await asyncio.sleep(30)

    proc.communicate = never
    proc.kill = lambda: killed.append(True)
    with patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)):
        task = asyncio.ensure_future(gw.oneshot_text("p", phase_name="lesson_extract"))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert killed == [True]


@pytest.mark.asyncio
async def test_oneshot_without_a_cli_is_none(store):
    with patch.object(asyncio, "create_subprocess_exec", AsyncMock(side_effect=FileNotFoundError("claude"))):
        assert await gw.oneshot_text("p", phase_name="rag_judge") is None
    assert store.calls[0]["status"] == "failed"


@pytest.mark.asyncio
async def test_the_summary_keeps_the_old_one_when_refused(store):
    store.cooldown = (datetime.now() + timedelta(minutes=10), "limit")
    assert await cs._summarize("기존 요약", "새 대화") == "기존 요약"


@pytest.mark.asyncio
async def test_the_rag_judge_fails_open_when_refused(store):
    from app.services import rag_retrieval_service as rr

    store.cooldown = (datetime.now() + timedelta(minutes=10), "limit")
    by_source = {1: {"origin": "a.pdf", "chunks": ["x"]}, 2: {"origin": "b.pdf", "chunks": ["y"]}}
    assert await rr._judge_relevant("q", by_source, [1, 2], project_id=9) == {1, 2}
    assert store.calls[0]["project_id"] == 9


# ------------------------------------------------------------------ a failure after the 200 ----
# The stream opened with a 200; a model failure after that (529 past the CLI's own retries, a
# limit, a 5xx) can only reach the user in-band. It used to end in a plain `done`, and the
# cut-off text was saved as a finished answer (and fed into the next turn's history).

def _retry(attempt, error="overloaded", status=529):
    return json.dumps({"type": "system", "subtype": "api_retry", "attempt": attempt, "max_retries": 10,
                       "retry_delay_ms": 500 * attempt, "error_status": status, "error": error,
                       "uuid": "u", "session_id": "s"}).encode()


@pytest.mark.asyncio
async def test_a_turn_the_cli_fails_mid_answer_ends_in_an_error_and_is_marked_unfinished(store):
    events, _ = await _turn(_proc([_text("첫 문단은 여기까지"),
                                   _result("API Error: 529 Overloaded", is_error=True)]))
    [err] = [e for e in events if e["type"] == "error"]
    assert err["retryable"] is True and "중간에 끊겼습니다" in err["message"]
    done = events[-1]
    assert done["type"] == "done" and done["content"].startswith("첫 문단은 여기까지")
    assert done["content"].endswith(cs.INTERRUPTED_NOTE)        # what a reload and the next turn see
    assert events.index(err) < events.index(done)
    assert store.calls[0]["status"] == "failed"


@pytest.mark.asyncio
async def test_a_turn_that_fails_before_any_text_says_no_answer_came(store):
    events, _ = await _turn(_proc([], stderr=b"boom", returncode=1))      # no result line at all
    [err] = [e for e in events if e["type"] == "error"]
    assert "응답을 받지 못했습니다" in err["message"]
    assert events[-1] == {"type": "done", "content": cs.NO_ANSWER_NOTE}


@pytest.mark.asyncio
async def test_the_clis_own_retries_show_as_status_and_name_the_overload(store):
    events, _ = await _turn(_proc([_retry(1), _retry(2),
                                   _result("API Error: Repeated 529 Overloaded errors", is_error=True)]))
    statuses = [e["message"] for e in events if e["type"] == "status"]
    assert statuses == ["모델 서버가 혼잡해 다시 시도하는 중 (1/10)…", "모델 서버가 혼잡해 다시 시도하는 중 (2/10)…"]
    [err] = [e for e in events if e["type"] == "error"]
    assert "혼잡" in err["message"] and "자동 재시도 후에도" in err["message"]


@pytest.mark.asyncio
async def test_a_retry_that_then_succeeds_is_an_ordinary_answer(store):
    events, _ = await _turn(_proc([_retry(1), _text("답"), _result("답")]))
    assert not [e for e in events if e["type"] == "error"]
    assert events[-1] == {"type": "done", "content": "답"}


@pytest.mark.asyncio
async def test_a_failed_turn_does_not_register_the_ticket_it_wrote(store):
    """review [medium]: a complete ticket-action followed by a CLI failure used to both register
    the ticket and say "끊겼으니 다시 보내 주세요" — a resend then registers it twice."""
    action = '등록할게요.\n```ticket-action\n{"title": "T", "description": "D", "category": "spec"}\n```'
    create = AsyncMock(return_value=[{"id": 99, "title": "T"}])
    with patch.object(cs, "_create_ticket", create):
        events, _ = await _turn(_proc([_text(action), _result("API Error: 529", is_error=True)]))
    create.assert_not_called()
    assert not [e for e in events if e["type"] == "ticket"]
    assert any(e["type"] == "notice" and "티켓은 등록하지 않았습니다" in e["message"] for e in events)
    assert [e for e in events if e["type"] == "error"][0]["retryable"] is True


@pytest.mark.asyncio
async def test_our_silence_timeout_is_retryable_and_says_it_was_the_wait(store):
    """review [low]: the watchdog cut is ours, not the model's — its note says so, and it gets
    the same resend button."""
    proc = _proc([])

    class _Hangs:
        async def readline(self):
            await asyncio.sleep(10)
    proc.stdout = _Hangs()
    with patch.object(cs, "_HEARTBEAT_INTERVAL", 0.05), patch.object(cs, "_SILENCE_TIMEOUT", 0.1):
        events, _ = await _turn(proc)
    errors = [e for e in events if e["type"] == "error"]
    assert len(errors) == 1 and errors[0]["retryable"] is True and "지연" in errors[0]["message"]
    assert events[-1] == {"type": "done", "content": cs.TIMEOUT_NOTE}


@pytest.mark.asyncio
async def test_a_limit_hit_mid_turn_tells_the_user_it_was_the_limit(store):
    notice = "You've hit your usage limit · resets 9pm (Asia/Seoul)"
    events, _ = await _turn(_proc([_text("부분"), _result(notice, is_error=True)]))
    [err] = [e for e in events if e["type"] == "error"]
    assert "사용량 한도" in err["message"]
