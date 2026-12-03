"""실패 티켓이 프로젝트를 막아야 하는가 — 판정 한 곳.

이 규칙은 새로 만든 것이 아니다. PR #118(`ci_worker_service._blocking_failure`,
2026-07-14)이 이미 정확히 정의해 두었다:

    A deploy is held ONLY when a FAILED ticket is NEWER than the latest completed
    ticket — i.e. the project's most recent state is a failure. An older/unrelated
    failure that the latest completion supersedes must NOT block.

그 커밋 메시지는 사고 시나리오까지 적어 두었다 — *"a loop-dismissed bug ticket held
back an unrelated fix that had already completed & pushed."* 문제는 이 규칙이
**CI 배포 한 곳에만** 적용됐다는 것이다. 같은 "FAILED 면 무조건 차단" 로직이
브라우저 테스트 대상 선정, 코드 리뷰 대상 선정, 대시보드 상태 계산에 그대로 남아
있어서, 오래된 실패 한 건이 검수·리뷰를 영구히 멈추고 `is_verified` 를 못 켜게 해
**prod 배포 게이트를 닫아 놓는다**. 실측(2026-07-05~08-04): 그렇게 생긴 실패 12건은
전부 사람이 손으로 취소해서 풀어야 했다.

그래서 규칙을 여기로 옮기고 네 곳이 같은 함수를 쓰게 한다.

**단 하나의 예외 — `fix_unverified`(park)는 무조건 차단한다.** 이건 "고치다 실패했다"가
아니라 브라우저 테스트가 **사람을 호출한 것**이다(같은 버그가 수정·배포 후에도 3회
재발). 이걸 나이 규칙으로 풀어 주면 그 다음 사이클에 프로젝트가 검수완료로 찍히고,
사람이 봐야 할 신호가 사라진다. 호출은 사람이 응답할 때까지 살아 있어야 한다.
"""

from __future__ import annotations

import logging
from typing import Any, Optional, Sequence

logger = logging.getLogger(__name__)

# 나이 규칙을 적용하지 않고 **항상** 프로젝트를 막는 실패 종류.
# 사람에게 넘긴 신호라, 최신 완료 티켓이 덮었다고 해서 사라지면 안 된다.
ALWAYS_BLOCKING_FAILURE_KINDS = frozenset({"fix_unverified"})


def blocking_failure(latest_completed: Any, failed_tickets: Sequence[Any]) -> Optional[Any]:
    """프로젝트를 막아야 하는 FAILED 티켓을 돌려준다. 없으면 None.

    PR #118 의 판정을 그대로 옮긴 것 — 동작을 바꾸지 않는다.

    Args:
        latest_completed: 가장 최근 COMPLETED 티켓 (없으면 None)
        failed_tickets: FAILED 티켓들 (최신순 기대)
    """
    # 사람 호출(park)은 완료 티켓 유무·시각과 무관하게 먼저 본다.
    for ft in failed_tickets or ():
        if getattr(ft, "failure_kind", None) in ALWAYS_BLOCKING_FAILURE_KINDS:
            return ft

    lc_time = getattr(latest_completed, "updated_time", None)
    if lc_time is None:
        # 완료 티켓이 없으면 비교 기준이 없다. #118 의 원래 동작(차단 안 함)을 유지한다 —
        # 첫 티켓이 실패한 신규 프로젝트를 영구히 잠그지 않기 위함이다.
        return None

    for ft in failed_tickets or ():
        ft_time = getattr(ft, "updated_time", None)
        if ft_time is not None and ft_time > lc_time:
            return ft
    return None


async def get_blocking_failure(db, project_id: int) -> Optional[Any]:
    """DB에서 직접 판정한다 — 대상 선정 코드가 쓰는 진입점.

    실패해도 예외를 던지지 않는다. 판정이 깨지면 "막지 않음"이 아니라 **막음**으로
    떨어진다(fail-closed): 알 수 없는 상태에서 검수완료를 찍어 prod 게이트를 여는 것이
    그 반대보다 훨씬 위험하다.
    """
    from app.models import Ticket
    from app.models.ticket import TicketStatus
    from sqlalchemy import select

    try:
        # ⚠️ 컬럼을 한정해서 읽는다. `select(Ticket)` 로 ORM 행을 통째로 가져오면
        # description/solution/failure_reason 같은 TEXT 까지 딸려 온다. 이 판정은
        # 대시보드 렌더마다 × 프로젝트 수, 브라우저 테스트 10분마다, 코드 리뷰 20분마다
        # 돈다. 정작 규칙이 보는 값은 updated_time 과 failure_kind 둘뿐이다.
        latest_completed = (await db.execute(
            select(Ticket.id, Ticket.updated_time, Ticket.failure_kind)
            .where(Ticket.project_id == project_id, Ticket.status == TicketStatus.COMPLETED)
            .order_by(Ticket.updated_time.desc())
            .limit(1)
        )).first()

        failed = (await db.execute(
            select(Ticket.id, Ticket.updated_time, Ticket.failure_kind)
            .where(Ticket.project_id == project_id, Ticket.status == TicketStatus.FAILED)
            .order_by(Ticket.updated_time.desc())
        )).all()

        return blocking_failure(latest_completed, failed)
    except Exception as exc:
        logger.error("[FailureGate] project #%s 판정 실패 — 막음으로 처리: %s", project_id, exc)
        return _UNKNOWN_BLOCKER


class _UnknownBlocker:
    """판정 자체가 실패했을 때 쓰는 표식 — 호출부는 '막힌 것'으로 다룬다."""

    id = None
    failure_kind = "gate_error"

    def __repr__(self) -> str:  # pragma: no cover - 디버깅 편의
        return "<UnknownBlocker>"


_UNKNOWN_BLOCKER = _UnknownBlocker()


async def has_blocking_failure(db, project_id: int) -> bool:
    """프로젝트가 실패 때문에 막혀 있는가."""
    return await get_blocking_failure(db, project_id) is not None
