"""
Stage 2 (어드민 데이터 소유권): 부모(소스) 테이블 자동 요청.

어드민 티켓이 '부모가 소유해야 하는 새 테이블이 필요하다'고 판단하면, 어드민은 자기 DB에
그 테이블을 만들 수 없으므로(소스 DB는 부모 소유) AI가 작업 결과에 다음 블록을 출력한다:

    ```needs-source-table
    {"table":"legal_commerce_documents",
     "ddl":"CREATE TABLE IF NOT EXISTS legal_commerce_documents (...)",
     "seed":"<선택: 초기 시드 SQL/설명>", "render":true, "reason":"<왜 필요한지>"}
    ```

이 서비스가 그 블록을 파싱해 **부모(소스) 프로젝트에 `[Source Schema]` 티켓을 자동 생성**한다.
부모가 스키마 소유자이므로 실제 CREATE TABLE 은 부모 프로젝트 티켓이 수행한다.
(배경: #2521 — 特商法 콘텐츠가 어드민 DB에 잘못 생성돼 부모 홈페이지가 못 읽음)

원칙(기존 [Admin Sync] 패턴의 거울):
- 비차단(best-effort): 실패해도 어드민 티켓 처리에 영향 없음(호출부 try/except).
- 체인 방지: 부모/[Source Schema]/[Admin Sync] 티켓 자신은 트리거하지 않는다.
- 중복 방지: 부모에 같은 테이블로 열린 [Source Schema]가 있으면 스킵.
"""
import json
import logging
import re

logger = logging.getLogger(__name__)

# ```needs-source-table {json}``` 블록 (여러 개 가능).
_BLOCK_RE = re.compile(r"```needs-source-table\s*(\{.*?\})\s*```", re.DOTALL)


def parse_needs_source_table(text: str) -> list:
    """AI 출력에서 ```needs-source-table {json}``` 블록들을 파싱한다.

    - 각 블록은 최소 'table' 키가 있어야 유효(없거나 JSON 파싱 실패면 건너뜀).
    - 같은 table 이 여러 번 나오면 첫 등장만 취한다(중복 방지).
    반환: [{table, ddl, seed, render, reason, columns}, ...]
    """
    if not text:
        return []
    out = {}
    for m in _BLOCK_RE.finditer(text):
        try:
            obj = json.loads(m.group(1))
        except Exception:  # noqa: BLE001 — 깨진 블록은 조용히 스킵
            continue
        if not isinstance(obj, dict):
            continue
        table = str(obj.get("table") or "").strip()
        if not table:
            continue
        out.setdefault(table, {
            "table": table,
            "ddl": str(obj.get("ddl") or "").strip(),
            "seed": str(obj.get("seed") or "").strip(),
            "render": bool(obj.get("render", False)),
            "reason": str(obj.get("reason") or "").strip(),
            "columns": obj.get("columns"),
        })
    return list(out.values())


def _build_source_ticket_description(admin_project, admin_ticket, req: dict) -> str:
    """부모(소스)에 생성할 [Source Schema] 티켓 본문."""
    table = req["table"]
    ddl = req.get("ddl") or ""
    seed = req.get("seed") or ""
    reason = req.get("reason") or ""
    render = req.get("render")

    parts = [
        f"## 어드민 #{admin_project.id}({admin_project.name})가 요청한 부모-소유 테이블 추가",
        (f"어드민 티켓 #{admin_ticket.id}('{admin_ticket.title}') 처리 중, 부모(이 프로젝트)가 소유·소비해야 하는 "
         f"테이블 `{table}` 이 필요하다고 판단되었습니다. 이 테이블의 **소유자는 이 프로젝트**이므로 여기서 생성합니다 "
         f"(어드민은 SOURCE_DB로 DML만 수행)."),
    ]
    if reason:
        parts.append(f"**필요 사유**: {reason}")
    parts.append(
        "## 작업\n"
        f"1. 아래 DDL을 `lib/db.ts` 의 `ensureSchema()`(또는 스키마 생성 구간)에 **멱등**(`CREATE TABLE IF NOT EXISTS`) "
        "으로 추가하라. 기존 테이블 생성부와 같은 위치·스타일을 따를 것."
    )
    if ddl:
        parts.append(f"```sql\n{ddl}\n```")
    else:
        parts.append(f"> ⚠️ 어드민이 DDL을 제공하지 않았습니다. `{table}` 테이블의 스키마를 요청 맥락에 맞게 설계하라.")
    if seed:
        parts.append(f"2. 초기 데이터 시드(행이 없을 때만, 멱등):\n```\n{seed}\n```")
    if render:
        parts.append(
            "> 참고: 이 데이터의 **사용자 노출(홈페이지 렌더링)은 별도 티켓**으로 진행합니다. "
            "이 티켓은 **테이블 생성(+시드)만** 담당하세요 — 화면/렌더링은 범위 밖."
        )
    parts.append(
        "## 구현 규율\n"
        "- 이 티켓의 범위는 **DB 테이블 생성(+시드)까지**다. 사용자 화면/노출은 만들지 마라(별도 티켓).\n"
        "- 같은 개념의 평행 테이블을 새로 만들지 말 것(한 개념 = 한 테이블). 기존에 유사 테이블이 있으면 재사용/ALTER.\n"
        "- 기존 동작 보존. 불명확하면 실제 코드를 확인한 뒤 진행하라."
    )
    return "\n\n".join(parts)


async def create_source_table_tickets(admin_ticket, admin_project, ai_output: str) -> list:
    """어드민 티켓 출력에서 needs-source-table 블록을 읽어 부모(소스)에 `[Source Schema]`
    티켓을 자동 생성한다. 반환: 생성된 부모 티켓 id 리스트. 비차단(예외는 호출부에서 처리)."""
    # 체인 방지 (DB 접근 전 빠른 종료)
    title = getattr(admin_ticket, "title", "") or ""
    if "[Source Schema]" in title or "[Admin Sync]" in title:
        return []
    source_id = getattr(admin_project, "db_source_project_id", None)
    if not source_id:  # 어드민 프로젝트가 아니면 대상 없음
        return []

    reqs = parse_needs_source_table(ai_output)
    if not reqs:
        return []

    from sqlalchemy import select, func
    from app.models.database import async_session_maker
    from app.models.ticket import Ticket, TicketStatus, TicketCategory
    from app.models.project import Project

    created = []
    async with async_session_maker() as db:
        r = await db.execute(select(Project).where(Project.id == source_id))
        source_project = r.scalar_one_or_none()
        if not source_project:
            logger.warning("[Source Schema] 부모 프로젝트 #%s 없음 → 스킵", source_id)
            return []

        for req in reqs:
            table = req["table"]
            # 중복 방지: 부모에 같은 테이블로 열린 [Source Schema] 티켓이 있으면 스킵
            dup = await db.execute(
                select(func.count(Ticket.id))
                .where(Ticket.project_id == source_id)
                .where(Ticket.title.like(f"[Source Schema]%{table}%"))
                .where(Ticket.status.in_([TicketStatus.REGISTERED, TicketStatus.PROCESSING]))
            )
            if dup.scalar() > 0:
                logger.info("[Source Schema] 부모 #%s에 '%s' 열린 티켓 존재 → 스킵", source_id, table)
                continue

            t = Ticket(
                title=f"[Source Schema] `{table}` 테이블 추가 (어드민 #{admin_project.id} 요청)",
                description=_build_source_ticket_description(admin_project, admin_ticket, req),
                project_id=source_id,
                category=TicketCategory.SPEC,
                status=TicketStatus.REGISTERED,
                recommended_model="sonnet",
            )
            db.add(t)
            await db.flush()
            created.append(t.id)
            logger.info(
                "[Source Schema] 부모 #%s 티켓 #%s 생성 (table=%s, 요청 어드민 #%s/티켓 #%s)",
                source_id, t.id, table, admin_project.id, getattr(admin_ticket, "id", "?"),
            )

        if created:
            await db.commit()
    return created
