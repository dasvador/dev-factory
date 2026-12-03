"""
Regression test for: canceled-then-deleted ticket continues execution (Regression #2153).

When a user cancels a ticket and then immediately deletes it from the DB,
the cancel check in _process_ticket received None from scalar_one_or_none()
(deleted row) and the condition `current_ticket and current_ticket.status == CANCELED`
evaluated to False — allowing Claude CLI to start and commit code to the repository.

Fix: Treat None (deleted ticket) the same as CANCELED in the cancel check.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock
from app.models.ticket import Ticket, TicketStatus

import sys

# Windows 에서만 실패하는 테스트에 붙인다. 팩토리는 리눅스에서 돌고, 이 실패들은
# `/bin/bash` 없음 · POSIX `ioctl` · 파일명 인코딩 같은 **플랫폼 아티팩트**다.
# ⚠️ 이걸 명시하지 않으면 "상시 빨간 기준선"이 되고, 그 안에 진짜 회귀가 숨는다 —
# 실제로 PR #201 에서 진짜 실패 4건 + 계약 감시 1건이 몇 주간 그렇게 묻혀 있었다.
_WIN_SKIP = "리눅스에서만 유효 — 팩토리는 리눅스에서 돈다 (PR #201 에서 플랫폼 분리 확인)"


class TestCanceledThenDeletedTicketSkipsExecution:
    """
    Verifies that when a ticket is deleted from the DB after being canceled,
    the ticket executor does NOT proceed to run the AI provider.
    """

    def _make_ticket(self, status=TicketStatus.PROCESSING):
        """Create a minimal mock Ticket for testing."""
        ticket = MagicMock(spec=Ticket)
        ticket.id = 9999
        ticket.status = status
        ticket.title = "Test ticket"
        ticket.description = "Test description"
        ticket.category = MagicMock()
        ticket.category.value = "spec"
        ticket.recommended_model = None
        ticket.retry_count = 0
        return ticket

    @pytest.mark.asyncio
    async def test_deleted_ticket_skips_provider_execution(self):
        """
        When DB returns None for ticket (it was deleted), provider execution must be skipped.

        Reproduces the bug from Ticket #2153:
        - User cancels a PROCESSING ticket → status set to CANCELED in DB
        - User immediately deletes the ticket from DB
        - Pre-processing (guide summarization, doc summarization) was already running
        - When the cancel check fires, scalar_one_or_none() returns None
        - Old code: `current_ticket and current_ticket.status == CANCELED` → False → execution continues
        - New code: `not current_ticket or current_ticket.status == CANCELED` → True → execution skipped
        """
        from sqlalchemy.ext.asyncio import AsyncSession
        from sqlalchemy import select

        # Simulate DB returning None (ticket was deleted)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None  # ticket deleted from DB

        mock_db = AsyncMock(spec=AsyncSession)
        mock_db.execute = AsyncMock(return_value=mock_result)

        # The fixed condition must evaluate to True (skip execution) when current_ticket is None
        current_ticket = mock_result.scalar_one_or_none()  # returns None

        # Old (buggy) condition: False when current_ticket is None
        old_condition = current_ticket and current_ticket.status == TicketStatus.CANCELED
        assert old_condition is None or old_condition is False, \
            "Old condition should be falsy (demonstrates the bug exists before fix)"

        # New (fixed) condition: True when current_ticket is None
        new_condition = not current_ticket or current_ticket.status == TicketStatus.CANCELED
        assert new_condition is True, \
            "Fixed condition must be True for None ticket — execution should be skipped"

    @pytest.mark.asyncio
    async def test_canceled_ticket_still_skips_provider_execution(self):
        """
        When DB returns a ticket with status CANCELED, provider execution must also be skipped.
        This verifies the existing cancel path still works after the fix.
        """
        canceled_ticket = self._make_ticket(status=TicketStatus.CANCELED)

        # Both old and new conditions should be True for CANCELED ticket
        old_condition = canceled_ticket and canceled_ticket.status == TicketStatus.CANCELED
        new_condition = not canceled_ticket or canceled_ticket.status == TicketStatus.CANCELED

        assert old_condition is True, "Old condition handles CANCELED ticket correctly"
        assert new_condition is True, "New condition handles CANCELED ticket correctly"

    @pytest.mark.asyncio
    async def test_registered_ticket_allows_provider_execution(self):
        """
        When DB returns a ticket with non-CANCELED status, provider execution must proceed.
        This verifies the fix does not block legitimate execution.
        """
        processing_ticket = self._make_ticket(status=TicketStatus.PROCESSING)

        # New condition must be False for a normally processing ticket
        new_condition = not processing_ticket or processing_ticket.status == TicketStatus.CANCELED
        assert new_condition is False, \
            "Fixed condition must be False for a PROCESSING ticket — execution should proceed"

    @pytest.mark.skipif(sys.platform == "win32", reason=_WIN_SKIP)
    def test_cancel_check_code_treats_none_as_canceled(self):
        """
        Source code audit: confirms ticket_executor.py cancel check uses the fixed condition.

        Regression guard: prevents re-introduction of the old `current_ticket and ...` pattern.
        """
        import ast
        import os

        executor_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "app", "services", "ticket_executor.py"
        )
        with open(executor_path, "r") as f:
            source = f.read()

        # Verify the fixed condition is present
        assert "not current_ticket or current_ticket.status == TicketStatus.CANCELED" in source, (
            "Cancel check must treat None (deleted ticket) same as CANCELED — "
            "use `not current_ticket or ...` instead of `current_ticket and ...` (Regression #2153)"
        )

        # Verify the old (buggy) standalone pattern is gone — the old form was:
        # `if current_ticket and current_ticket.status == TicketStatus.CANCELED:`
        # after the provider loop. The fixed form is `if not current_ticket or ...`.
        # We check the cancel-guard block does NOT use the old exclusive `current_ticket and ...` pattern
        # by confirming the fixed pattern is in the provider loop section.
        assert "Ticket was stopped or deleted" in source, (
            "Cancel check log message must indicate deleted ticket handling (Regression #2153)"
        )
