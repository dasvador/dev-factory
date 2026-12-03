"""execute_ticket → sdk_executor.run_task bridge (app/services/sdk_phase.py).

No docker, no SDK, no model: `run_task` is replaced by fakes. What is verified is
the contract the factory relies on — the bridge returns a PTYPhaseResult whose
status/output/raw text/timeout/cancel fields mean what the CLI path's mean, the
session log dir has the same three files, and ClaudeService dispatches by mode
without the callers knowing.
"""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import claude_pty_runtime, sdk_phase
from app.services.claude_pty_runtime import PTYPhaseResult
from app.services.claude_service import ClaudeService


def _exec_result(**over):
    base = dict(success=True, summary="did the thing", subtype="success", num_turns=4, total_cost_usd=0.03,
                duration_ms=1200, session_id="sdk-sess", stop_reason="end_turn", tool_calls=[1, 2, 3],
                errors=[], stderr_tail=["warn: x"], container_name="factory-sdk-sandbox-t7-abc")
    base.update(over)
    return SimpleNamespace(**base)


@pytest.fixture
def log_root(tmp_path, monkeypatch):
    root = tmp_path / "pty_sessions"
    monkeypatch.setattr(claude_pty_runtime, "SESSION_LOG_DIR", root)
    return root


# ------------------------------------------------------------------ config ----

def test_executor_mode_defaults_to_sdk_and_rejects_unknown():
    """The default flipped to sdk once the SDK path stopped needing Docker (the tool backend
    degrades to the host instead). An unknown value still falls back to cli — conservative
    on a typo, not on the default."""
    assert sdk_phase.executor_mode({}) == "sdk"
    assert sdk_phase.executor_mode({"FACTORY_EXECUTOR_MODE": "SDK"}) == "sdk"
    assert sdk_phase.executor_mode({"FACTORY_EXECUTOR_MODE": "CLI"}) == "cli"
    assert sdk_phase.executor_mode({"FACTORY_EXECUTOR_MODE": "podman"}) == "cli"
    assert sdk_phase.sdk_max_turns({}) == sdk_phase.DEFAULT_MAX_TURNS
    assert sdk_phase.sdk_max_turns({"FACTORY_SDK_MAX_TURNS": "12"}) == 12
    assert sdk_phase.sdk_max_budget_usd({}) is None
    assert sdk_phase.sdk_max_budget_usd({"FACTORY_SDK_MAX_BUDGET_USD": "2.5"}) == 2.5


# ------------------------------------------------------------------ bridge ----

def _run(coro):
    return asyncio.run(coro)


def test_success_maps_to_a_success_phase_result_with_logs(log_root, tmp_path):
    seen = {}

    async def fake_run_task(prompt, workspace, **kw):
        seen.update(kw, prompt=prompt, workspace=workspace)
        kw["on_event"]("tool_use", {"name": "mcp__sandbox__run", "input": {"command": "ls"}})
        return _exec_result()

    ws = tmp_path / "ws"
    ws.mkdir()
    result = _run(sdk_phase.run_sdk_execute_phase(
        phase_name="execute_ticket", prompt="fix it", model="claude-sonnet-5", cwd=str(ws), ticket_id=7,
        timeout_seconds=30, metadata={"project_id": 1}, run_task=fake_run_task,
    ))
    assert isinstance(result, PTYPhaseResult)
    assert result.status == "success" and result.exit_code == 0 and not result.timed_out and not result.canceled
    assert result.output_text == "did the thing"
    assert "warn: x" in result.raw_output_text
    assert result.cli_result["num_turns"] == 4 and result.cli_result["total_cost_usd"] == 0.03 and result.cli_result["tool_calls"] == 3
    assert result.phase_name == "execute_ticket" and result.marker_found is False

    # what run_task was asked to do
    assert seen["prompt"] == "fix it" and seen["workspace"] == str(ws)
    assert seen["model"] == "claude-sonnet-5" and seen["task_id"] == "t7" and seen["mount_root"] == str(ws.resolve())
    assert seen["max_turns"] == sdk_phase.DEFAULT_MAX_TURNS

    # same log layout as the PTY path
    log_dir = Path(result.log_dir)
    assert log_dir.parent == log_root / "ticket_7" and log_dir.name.startswith("execute_ticket_")
    assert (log_dir / "prompt.txt").read_text() == "fix it"
    events = [json.loads(l) for l in (log_dir / "events.jsonl").read_text().splitlines()]
    assert [e["event"] for e in events] == ["session_started", "tool_use", "session_finished"]
    assert events[0]["data"]["mode"] == "sdk" and events[0]["data"]["project_id"] == 1
    assert events[-1]["data"]["status"] == "success"
    assert "did the thing" in (log_dir / "raw.log").read_text()


def _gateway_store(monkeypatch):
    from app.services import llm_gateway
    store = llm_gateway.MemoryGatewayStore()
    monkeypatch.setenv("FACTORY_LLM_GATEWAY", "on")
    monkeypatch.setattr(llm_gateway, "default_store", lambda: store)
    return store


def _execute(tmp_path, exec_result):
    async def fake_run_task(prompt, workspace, **kw):
        return exec_result

    ws = tmp_path / "ws"
    ws.mkdir()
    return _run(sdk_phase.run_sdk_execute_phase(
        phase_name="execute_ticket", prompt="fix it", model="claude-sonnet-5", cwd=str(ws), ticket_id=7,
        timeout_seconds=30, metadata={"project_id": 1}, run_task=fake_run_task,
    ))


def test_the_sdk_usage_reaches_the_gateway_ledger(log_root, tmp_path, monkeypatch):
    """The ledger kept tokens for CLI phases only: the SDK path passed cost and turns but dropped
    ResultMessage.usage (local ledger, 7 days: execute_ticket 21 rows, 0 with tokens)."""
    store = _gateway_store(monkeypatch)
    usage = {"input_tokens": 1200, "output_tokens": 340, "cache_read_input_tokens": 80000,
             "cache_creation_input_tokens": 9000}
    result = _execute(tmp_path, _exec_result(usage=usage))
    assert result.status == "success" and result.cli_result["usage"] == usage
    row = store.calls[0]
    assert row["channel"] == "sdk" and row["cost_usd"] == 0.03 and row["num_turns"] == 4
    assert (row["input_tokens"], row["output_tokens"], row["cache_read_tokens"], row["cache_write_tokens"]) == (
        1200, 340, 80000, 9000)


def test_an_executor_result_without_usage_still_records(log_root, tmp_path, monkeypatch):
    """A result object with no `usage` attribute (older fakes): tokens stay empty, nothing breaks."""
    store = _gateway_store(monkeypatch)
    _execute(tmp_path, _exec_result())
    row = store.calls[0]
    assert row["cost_usd"] == 0.03 and row["input_tokens"] is None


def test_failure_subtype_and_errors_reach_raw_text(log_root, tmp_path):
    async def fake_run_task(prompt, workspace, **kw):
        return _exec_result(success=False, subtype="error_during_execution", summary="",
                            errors=["API Error: 429 rate limit exceeded"])

    result = _run(sdk_phase.run_sdk_execute_phase(
        phase_name="execute_ticket", prompt="p", model=None, cwd=str(tmp_path), ticket_id=8,
        timeout_seconds=30, run_task=fake_run_task,
    ))
    assert result.status == "failed" and result.exit_code == 1
    assert "429 rate limit" in result.raw_output_text          # what _detect_persistent_error reads
    assert "error_during_execution" in result.failure_reason


def test_exception_from_run_task_is_a_failed_result_not_a_crash(log_root, tmp_path):
    async def fake_run_task(prompt, workspace, **kw):
        raise RuntimeError("docker create failed (1): no such image")

    result = _run(sdk_phase.run_sdk_execute_phase(
        phase_name="execute_ticket", prompt="p", model=None, cwd=str(tmp_path), ticket_id=9,
        timeout_seconds=30, run_task=fake_run_task,
    ))
    assert result.status == "failed" and "RuntimeError" in result.failure_reason and "no such image" in result.raw_output_text


def test_timeout_cancels_the_run_and_reports_timed_out(log_root, tmp_path):
    state = {"cancelled": False}

    async def fake_run_task(prompt, workspace, **kw):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            state["cancelled"] = True      # this is where `async with SandboxContainer` would rm -f
            raise

    result = _run(sdk_phase.run_sdk_execute_phase(
        phase_name="execute_ticket", prompt="p", model=None, cwd=str(tmp_path), ticket_id=10,
        timeout_seconds=1, run_task=fake_run_task,
    ))
    assert result.status == "timeout" and result.timed_out is True and "timed out after 1s" in result.failure_reason
    assert state["cancelled"] is True


def test_cancel_through_the_handle_reports_canceled(log_root, tmp_path):
    handles = []

    async def fake_run_task(prompt, workspace, **kw):
        await asyncio.sleep(10)

    async def scenario():
        phase = asyncio.ensure_future(sdk_phase.run_sdk_execute_phase(
            phase_name="execute_ticket", prompt="p", model=None, cwd=str(tmp_path), ticket_id=11,
            timeout_seconds=30, run_task=fake_run_task, on_handle=handles.append,
        ))
        await asyncio.sleep(0.05)
        assert handles and isinstance(handles[0], sdk_phase.SdkPhaseHandle)
        await handles[0].cancel(reason="ticket_canceled")
        return await phase

    result = _run(scenario())
    assert result.status == "canceled" and result.canceled is True and result.failure_reason == "ticket_canceled"


def test_outer_cancellation_propagates_and_takes_the_run_down(log_root, tmp_path):
    state = {"cancelled": False}

    async def fake_run_task(prompt, workspace, **kw):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    async def scenario():
        phase = asyncio.ensure_future(sdk_phase.run_sdk_execute_phase(
            phase_name="execute_ticket", prompt="p", model=None, cwd=str(tmp_path), ticket_id=12,
            timeout_seconds=30, run_task=fake_run_task,
        ))
        await asyncio.sleep(0.05)
        phase.cancel()
        with pytest.raises(asyncio.CancelledError):
            await phase
        await asyncio.sleep(0.05)

    _run(scenario())
    assert state["cancelled"] is True


# ------------------------------------------------------------------ dispatch ----

def _phase_result(**over):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    base = dict(session_id="s", phase_name="execute_ticket", status="success", exit_code=0, output_text="ok",
                raw_output_text="", marker_payload=None, started_at=now, ended_at=now, duration_seconds=0.1,
                log_dir="", raw_log_path="", event_log_path="")
    base.update(over)
    return PTYPhaseResult(**base)


def test_dispatch_uses_the_cli_path_when_asked(monkeypatch):
    """`FACTORY_EXECUTOR_MODE=cli` still routes to the CLI transport (it is no longer the default)."""
    monkeypatch.setenv("FACTORY_EXECUTOR_MODE", "cli")
    svc = ClaudeService()
    calls = {"pty": 0, "sdk": 0}

    async def fake_pty(**kw):
        calls["pty"] += 1
        return _phase_result()

    async def fake_sdk(**kw):
        calls["sdk"] += 1
        return _phase_result()

    monkeypatch.setattr(svc, "_run_phase_via_pty", fake_pty)
    monkeypatch.setattr(sdk_phase, "run_sdk_execute_phase", fake_sdk)
    out = _run(svc._run_execute_phase(phase_name="execute_ticket", prompt="p", model="sonnet", cwd="/w", session_key=1, ticket_id=1))
    assert out.status == "success" and calls == {"pty": 1, "sdk": 0}


def test_dispatch_uses_the_sdk_path_by_default(monkeypatch):
    """No env at all → the SDK path. (The SUITE pins cli in conftest; the PRODUCT default is sdk.)"""
    monkeypatch.delenv("FACTORY_EXECUTOR_MODE", raising=False)
    svc = ClaudeService()
    calls = {"pty": 0, "sdk": 0}

    async def fake_pty(**kw):
        calls["pty"] += 1
        return _phase_result()

    async def fake_sdk(**kw):
        calls["sdk"] += 1
        return _phase_result()

    monkeypatch.setattr(svc, "_run_phase_via_pty", fake_pty)
    monkeypatch.setattr(sdk_phase, "run_sdk_execute_phase", fake_sdk)
    out = _run(svc._run_execute_phase(phase_name="execute_ticket", prompt="p", model="sonnet", cwd="/w", session_key=1, ticket_id=1))
    assert out.status == "success" and calls == {"pty": 0, "sdk": 1}


def test_dispatch_uses_the_sdk_path_when_enabled_and_registers_a_cancellable_handle(monkeypatch):
    monkeypatch.setenv("FACTORY_EXECUTOR_MODE", "sdk")
    svc = ClaudeService()
    seen = {}

    async def fake_pty(**kw):
        raise AssertionError("CLI path must not run in sdk mode")

    async def fake_sdk(**kw):
        seen.update(kw)
        handle = sdk_phase.SdkPhaseHandle("sid", asyncio.ensure_future(asyncio.sleep(0)))
        kw["on_handle"](handle)
        assert svc._active_sessions[kw_session_key] is handle       # registered while running
        return _phase_result(session_id="sid")

    kw_session_key = 42
    monkeypatch.setattr(svc, "_run_phase_via_pty", fake_pty)
    monkeypatch.setattr(sdk_phase, "run_sdk_execute_phase", fake_sdk)
    out = _run(svc._run_execute_phase(phase_name="execute_ticket", prompt="p", model="sonnet", cwd="/w",
                                      session_key=kw_session_key, ticket_id=42, metadata={"k": "v"}))
    assert out.session_id == "sid"
    assert seen["phase_name"] == "execute_ticket" and seen["cwd"] == "/w" and seen["ticket_id"] == 42
    assert seen["model"] != "sonnet" and seen["model"]                # alias resolved like _get_model_args
    assert seen["timeout_seconds"] == svc._get_phase_watchdog("execute_ticket").timeout_seconds
    assert kw_session_key not in svc._active_sessions                # removed afterwards


def test_both_ticket_phases_go_through_the_dispatcher():
    src = (Path(__file__).resolve().parent.parent / "app" / "services" / "claude_service.py").read_text(encoding="utf-8")
    assert src.count('phase_name="execute_ticket",') >= 1 and src.count('phase_name="execute_ticket_with_constraints",') >= 1
    for phase in ("execute_ticket", "execute_ticket_with_constraints"):
        i = src.index(f'phase_name="{phase}",')
        call = src[src.rfind("await self.", 0, i):i]
        assert "_run_execute_phase(" in call, f"{phase} bypasses the dispatcher"
