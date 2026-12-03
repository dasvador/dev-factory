"""
첫 티켓 한정 빌드 게이트.

**문제** (프로젝트 88 / 티켓 #2647): 일반 티켓 경로의 자기검증 의무는
`base_ticket_execution.md`상 TS/Next.js에 대해 **`npx tsc --noEmit`뿐**이다. `tsc`는 webpack을
타지 않으므로 **빌드 시점에만 드러나는 실패**(예: Edge 번들로 끌려 들어간 Node 전용 패키지)를
원리적으로 볼 수 없다. 그래서 첫 티켓이 "타입 0 에러"로 정상 종료된 뒤 CI 빌드에서 처음 깨지고,
`[Auto-Bug]` 티켓이 연쇄로 생기며 dev 자동 배포가 멈췄다.

**해법**: 이미 한 번에 성공하고 있는 경로를 그대로 베낀다 — 이관 티켓
(`nextjs_migration_guide.md`)은 「`npm run build`가 통과하는지 확인한다. 통과하지 못하면 이관이
끝난 것이 아니다」를 **완료 판정 조건**으로 못박고 있고, 실제로 티켓 1건으로 빌드·배포까지 간다.
같은 조건을 **web 프로젝트의 첫 티켓에만** 부여한다.

**범위를 첫 티켓으로 가둔 이유**: 프로젝트가 처음 세워질 때(스캐폴딩)만 빌드 설정 자체가
미확정이다. 둘째 티켓부터는 빌드가 이미 통과한 상태이므로 종전대로 `tsc --noEmit`만 하고
빌드는 CI가 맡는다 — 매 티켓에 `npm install`+빌드를 얹으면 실행 시간만 늘어난다.
기획서(문서 업로드) 경로의 첫 티켓도 이 조건을 받지만, 그쪽 opus 티켓은 **이미 실제로
`next build`를 돌리고 있어서** 행동이 달라지지 않는다(지침이 명시화될 뿐).

실패는 절대 티켓 실행을 막지 않는다(빈 문자열 반환).
"""
import logging
from typing import Optional

logger = logging.getLogger(__name__)

# 이 게이트를 적용할 프로젝트 타입. 빌드가 배포의 선행 조건인 web만 해당한다.
GATE_PROJECT_TYPES = {"web"}

_SECTION = """
## 🔴 이 티켓의 완료 조건: 빌드 통과 (프로젝트 첫 티켓)

이 프로젝트는 아직 완료된 티켓이 없다 — 즉 **빌드가 한 번도 통과한 적 없는 상태**다.
스캐폴드에는 빌드 설정(`tsconfig.json`, `next.config.*` 등)이 아직 확정되지 않은 부분이 있을 수
있고, 그런 문제는 **타입 체크로는 드러나지 않고 빌드에서만 드러난다**.

- 작업을 마치기 전에 `npm install` 후 **`npm run build`가 통과해야 한다.**
  **통과하지 못하면 이 티켓은 끝난 것이 아니다.** 실패하면 원인을 고치고 통과할 때까지 반복한다.
- `npx tsc --noEmit`만으로는 부족하다. 타입 체커는 번들링(webpack·vite)을 수행하지 않으므로
  모듈 해석·런타임 타깃(Edge/Node) 관련 빌드 실패를 볼 수 없다.
- **빌드가 깨진 상태로 작업을 마치지 말 것.**

⚠️ `npm run build`는 **서버를 띄우지 않는다.** 다른 지침의 "Server/Application Execution
Prohibited"는 `npm run dev` / `npm start` 처럼 **서버를 상주시키는 명령**을 금지하는 것이며,
이 티켓에서 `npm run build`는 **허용이자 필수**다. 단 빌드 후 `npm start`로 서버를 띄우지는 말 것.

`npm` 이 PATH 에 없으면 `source ~/.nvm/nvm.sh && nvm use` 후 다시 시도한다
(경로를 하드코딩하지 말 것 — 환경마다 다르다).
"""


async def _is_ts_stack(project_id: int) -> bool:
    """The TypeScript stacks (app/core/stacks.py) build with `npm run build` too — including an
    API-only one, which is type api."""
    try:
        from sqlalchemy import select
        from app.core.stacks import TS_STACKS
        from app.models import Project
        from app.models.database import async_session_maker
        async with async_session_maker() as db:
            stack = (await db.execute(select(Project.stack).where(Project.id == project_id))).scalar()
        return stack in TS_STACKS
    except Exception as e:  # noqa: BLE001 — undecidable: keep the old behaviour (no gate)
        logger.debug("[FirstTicketBuildGate] stack lookup failed (ignored): %s", e)
        return False


async def build_first_ticket_build_gate_section(
    project_id: Optional[int],
    ticket_id: Optional[int],
    project_type: Optional[str],
) -> str:
    """web 프로젝트의 **첫 티켓**이면 빌드 통과 완료 조건 섹션을, 아니면 빈 문자열을 반환한다.

    '첫 티켓' 판정은 `post_commit_pipeline`의 `is_first_ticket`과 동일하게
    **자기 자신을 제외한 COMPLETED 티켓 수 == 0** 으로 본다(같은 정의를 두 곳에서 쓰기 위함).
    """
    if not project_id:
        return ""
    ptype = (project_type or "").lower()
    # an api project may be the TypeScript API-only stack — the one non-web type that builds with
    # `npm run build`; anything else is not looked up at all
    if ptype not in GATE_PROJECT_TYPES and not (ptype == "api" and await _is_ts_stack(project_id)):
        return ""

    try:
        from sqlalchemy import select, func
        from app.models.database import async_session_maker
        from app.models.ticket import Ticket, TicketStatus

        async with async_session_maker() as db:
            conditions = [
                Ticket.project_id == project_id,
                Ticket.status == TicketStatus.COMPLETED,
            ]
            if ticket_id:
                conditions.append(Ticket.id != ticket_id)
            result = await db.execute(
                select(func.count(Ticket.id)).where(*conditions)
            )
            prior_completed = result.scalar() or 0
    except Exception as e:  # noqa: BLE001
        # 판정 실패 시 주입하지 않는다 — 종전 동작 유지가 안전하다.
        logger.debug("[FirstTicketBuildGate] 첫 티켓 판정 실패(무시): %s", e)
        return ""

    if prior_completed > 0:
        return ""

    logger.info(
        "[FirstTicketBuildGate] project=%s ticket=%s — 첫 티켓, 빌드 통과 조건 주입",
        project_id, ticket_id,
    )
    return _SECTION
