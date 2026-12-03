"""Server shutdown ends streaming chat turns first — saved, retryable — instead of holding
uvicorn's connection wait until stop.sh's SIGKILL (25 s) and losing the partial answer."""
import asyncio
import json
import os
import signal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.services import conversation_service as cs
from app.services import llm_gateway as gw


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_GATEWAY", "on")
    monkeypatch.delenv("FACTORY_LLM_MAX_INFLIGHT", raising=False)
    monkeypatch.setattr(gw, "_default_store", gw.MemoryGatewayStore())
    monkeypatch.setattr("app.services.ticket_claim.worker_id", lambda environ=None: "test-worker")
    monkeypatch.setattr(cs, "_shutting_down", False)
    monkeypatch.setattr(cs, "_live_turn_procs", {})
    monkeypatch.setattr(cs, "_shutdown_killed", set())


def _text(t):
    return json.dumps({"type": "stream_event", "event": {
        "type": "content_block_delta", "delta": {"type": "text_delta", "text": t}}}).encode()


def _streaming_proc(first_lines):
    """A CLI that streams `first_lines` and then keeps going until it is killed."""
    lines = list(first_lines)
    killed = asyncio.Event()

    class _Stdout:
        async def readline(self):
            if lines:
                return lines.pop(0)
            await killed.wait()
            return b""

    class _Stderr:
        async def read(self):
            return b""

    proc = SimpleNamespace(stdout=_Stdout(), stderr=_Stderr(), returncode=None)
    proc.stdin = SimpleNamespace(write=lambda b: None, drain=AsyncMock(), close=lambda: None)

    def kill():
        proc.returncode = -9
        killed.set()

    proc.kill = kill
    proc.wait = AsyncMock(return_value=-9)
    return proc


async def _turn(proc, *, on_event=None):
    spawn = AsyncMock(return_value=proc)
    events = []
    with patch.object(cs, "_referenced_tickets_section", AsyncMock(return_value="")), \
         patch.object(cs, "_build_system_context", AsyncMock(return_value="SYS")), \
         patch("app.services.rag_retrieval_service.retrieve_for_context", AsyncMock(return_value=("", []))), \
         patch.object(asyncio, "create_subprocess_exec", spawn):
        async for ev in cs.stream_turn(project_id=7, history=[], user_text="q", image_rel_paths=[], cwd="."):
            events.append(ev)
            if on_event:
                on_event(ev)
    return events, spawn


@pytest.mark.asyncio
async def test_a_streaming_turn_ends_saved_and_retryable_when_the_server_stops():
    def stop_after_first_delta(ev):
        if ev["type"] == "delta":
            assert cs.begin_shutdown() == 1          # the one live CLI

    events, _ = await asyncio.wait_for(_turn(_streaming_proc([_text("첫 문단")]),
                                             on_event=stop_after_first_delta), timeout=10)
    [err] = [e for e in events if e["type"] == "error"]
    assert err == {"type": "error", "retryable": True, "message": cs.SHUTDOWN_MESSAGE}
    done = events[-1]
    assert done["type"] == "done" and done["content"].startswith("첫 문단")
    assert done["content"].endswith(cs.SHUTDOWN_NOTE)       # what a reload and the next turn see
    assert not cs._live_turn_procs and not cs._shutdown_killed


@pytest.mark.asyncio
async def test_a_turn_that_has_not_started_its_cli_is_refused_during_shutdown():
    cs.begin_shutdown()
    events, spawn = await _turn(_streaming_proc([]))
    spawn.assert_not_called()
    assert events[-1] == {"type": "error", "retryable": True, "message": cs.SHUTDOWN_REFUSAL}
    assert not [e for e in events if e["type"] == "done"]


@pytest.mark.asyncio
async def test_a_signal_between_the_check_and_the_spawn_still_ends_the_turn():
    """The refusal check runs before the spawn; a SIGTERM landing in between must not leave a
    CLI that nobody kills (it would hold the shutdown until the SIGKILL)."""
    proc = _streaming_proc([])
    spawn = AsyncMock(side_effect=lambda *a, **k: (cs.begin_shutdown(), proc)[1])
    events = []
    with patch.object(cs, "_referenced_tickets_section", AsyncMock(return_value="")), \
         patch.object(cs, "_build_system_context", AsyncMock(return_value="SYS")), \
         patch("app.services.rag_retrieval_service.retrieve_for_context", AsyncMock(return_value=("", []))), \
         patch.object(asyncio, "create_subprocess_exec", spawn):
        async def run():
            async for ev in cs.stream_turn(project_id=7, history=[], user_text="q", image_rel_paths=[], cwd="."):
                events.append(ev)
        await asyncio.wait_for(run(), timeout=10)
    assert {"type": "error", "retryable": True, "message": cs.SHUTDOWN_MESSAGE} in events
    assert events[-1]["type"] == "done" and events[-1]["content"].endswith(cs.SHUTDOWN_NOTE)


@pytest.mark.asyncio
async def test_a_ticket_action_cut_by_the_shutdown_is_not_registered():
    action = '```ticket-action\n{"title": "T", "description": "D", "category": "spec"}\n```'
    create = AsyncMock(return_value=[{"id": 1, "title": "T"}])

    def stop(ev):
        if ev["type"] == "delta":
            cs.begin_shutdown()

    with patch.object(cs, "_create_ticket", create):
        events, _ = await asyncio.wait_for(_turn(_streaming_proc([_text(action)]), on_event=stop), timeout=10)
    create.assert_not_called()
    assert any(e["type"] == "notice" and "티켓은 등록하지 않았습니다" in e["message"] for e in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
async def test_the_hook_runs_before_the_servers_own_handler_and_keeps_it(sig):
    seen = []
    old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        for s in old:
            signal.signal(s, lambda n, f: seen.append(n))     # stands in for uvicorn's handle_exit
        assert cs.install_shutdown_hook(asyncio.get_running_loop()) is True
        os.kill(os.getpid(), sig)
        await asyncio.sleep(0.05)
        assert seen == [sig] and cs.shutting_down() is True
    finally:
        for s, h in old.items():
            signal.signal(s, h)


def test_a_closed_loop_never_swallows_the_signal():
    seen = []
    loop = asyncio.new_event_loop()
    loop.close()
    old = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGTERM, lambda n, f: seen.append(n))
        cs.install_shutdown_hook(loop)
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        assert seen == [signal.SIGTERM]
    finally:
        signal.signal(signal.SIGTERM, old)


def test_the_app_installs_the_hook_at_startup():
    """The e2e measurement ran its own lifespan; this pins the real one."""
    import inspect

    from app import main
    src = inspect.getsource(main.lifespan)
    assert "install_shutdown_hook(asyncio.get_running_loop())" in src
    assert src.index("install_shutdown_hook") < src.index("yield")
