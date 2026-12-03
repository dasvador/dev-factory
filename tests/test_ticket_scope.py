"""티켓 처리 중의 보조 단계(최근 티켓·가이드·문서 요약, 문서 갱신)가 그 티켓 번호를 갖는다.

예전엔 이 단계들이 ticket_id 없이 돌아 세션 기록이 `ticket_none/` 으로, 원장 행은 티켓 없이
쌓였다 — 진행 상황 패널이 첫 1분 동안 비어 있었고 그 비용은 어느 티켓 것도 아니었다.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.services import claude_service as cs_mod
from app.services.claude_service import ClaudeService, current_ticket_id, ticket_scope


def _capture_requests():
    seen = []

    class FakeSession:
        def __init__(self, request):
            seen.append(request)

        async def run(self):
            return SimpleNamespace(status="success", output_text="ok", failure_reason=None, raw_output_text="ok",
                                   cli_result=None)

    return seen, FakeSession


def _run_helper(svc, **kw):
    return svc._run_phase_via_pty(phase_name="summarize_recent_tickets_context", prompt="p", model="sonnet",
                                  cwd="/tmp", session_key="k", **kw)


def test_a_helper_inside_the_scope_carries_the_ticket():
    seen, Fake = _capture_requests()
    svc = ClaudeService()

    async def go():
        with ticket_scope(42):
            await _run_helper(svc)
        await _run_helper(svc)                               # outside: none, as before

    with patch.object(cs_mod, "PTYPhaseSession", Fake):
        asyncio.run(go())
    assert [r.ticket_id for r in seen] == [42, None]


def test_an_explicit_ticket_id_wins():
    seen, Fake = _capture_requests()
    svc = ClaudeService()

    async def go():
        with ticket_scope(42):
            await _run_helper(svc, ticket_id=7)

    with patch.object(cs_mod, "PTYPhaseSession", Fake):
        asyncio.run(go())
    assert seen[0].ticket_id == 7


def test_concurrent_tickets_never_see_each_others_id():
    seen_ids = {}

    async def one(tid):
        with ticket_scope(tid):
            await asyncio.sleep(0.01)
            inner = await asyncio.gather(*(asyncio.sleep(0, result=current_ticket_id()) for _ in range(3)))
            await asyncio.sleep(0.01)
            seen_ids[tid] = (current_ticket_id(), inner)

    async def go():
        await asyncio.gather(one(1), one(2), one(3))
        return current_ticket_id()

    assert asyncio.run(go()) is None
    assert seen_ids == {t: (t, [t, t, t]) for t in (1, 2, 3)}


def test_the_scope_is_reset_even_when_the_body_fails():
    with pytest.raises(RuntimeError):
        with ticket_scope(5):
            raise RuntimeError("x")
    assert current_ticket_id() is None


def test_the_executor_processes_every_ticket_inside_its_scope():
    from app.services.ticket_executor import TicketExecutor

    seen = []

    async def body(self, db, ticket):
        seen.append(current_ticket_id())

    with patch.object(TicketExecutor, "_process_ticket_in_scope", body):
        asyncio.run(TicketExecutor._process_ticket(TicketExecutor.__new__(TicketExecutor), None,
                                                   SimpleNamespace(id=99)))
    assert seen == [99] and current_ticket_id() is None
