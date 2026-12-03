"""TicketExecutor._record_ticket_knowledge 배선 테스트.

배선 지점의 분기(성공/실패 기록, db_operation 제외)만 검증한다. 기록처는 교훈 저장소
(`lesson_service.schedule`) — 예전 JSON 사례는 은퇴했다.
전체 실행 루프는 대상이 아님 — 헬퍼는 self를 쓰지 않으므로 언바운드로 호출한다.
"""

from types import SimpleNamespace
from unittest.mock import patch

from app.models import TicketCategory
from app.services.ticket_executor import TicketExecutor


def _ticket(category, **kw):
    base = dict(
        id=101,
        title="Login timeout",
        description="login page hangs",
        failure_reason=None,
        solution="raised pool timeout",
        category=category,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_records_outcome_for_code_ticket():
    ticket = _ticket(TicketCategory.BUG)
    with patch("app.services.lesson_service.schedule") as rec:
        TicketExecutor._record_ticket_knowledge(None, ticket, success=True)
    rec.assert_called_once_with(ticket, True)


def test_skips_db_operation_ticket():
    ticket = _ticket(TicketCategory.DB_OPERATION)
    with patch("app.services.lesson_service.schedule") as rec:
        TicketExecutor._record_ticket_knowledge(None, ticket, success=True)
    rec.assert_not_called()


def test_record_failure_never_raises():
    """기록이 터져도 헬퍼는 삼켜서 티켓 처리를 막지 않는다."""
    ticket = _ticket(TicketCategory.BUG, failure_reason="boom", solution=None)
    with patch("app.services.lesson_service.schedule", side_effect=RuntimeError("disk full")):
        # 예외가 밖으로 새지 않아야 함
        TicketExecutor._record_ticket_knowledge(None, ticket, success=False)
