"""DB Migration API — 프로젝트 DB 테이블 단위 마이그레이션.

프로젝트 설정 화면의 "마이그레이션" 탭에서 사용:
- GET  /api/db-migration/tables/{project_id}           : dev/prod 양쪽 테이블 목록 + row 수
- GET  /api/db-migration/sibling-projects/{project_id}  : 같은 repo를 공유하는 다른 프로젝트 목록
- POST /api/db-migration/migrate                        : 테이블 1개를 UPSERT 복사

두 방향 지원(서비스 계층에서 가드):
  1) 같은 프로젝트 dev → prod (기존)
  2) 다른 프로젝트 dev → dev (같은 repository_url 공유 시에만; 여기서 재검증)
"""
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlalchemy import select

from app.models import async_session_maker, Project
from app.services.db_migration_service import db_migration_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/db-migration", tags=["db-migration"])


class MigrateRequest(BaseModel):
    project_id: int          # 현재 프로젝트(설정 화면). dev→prod의 기본 대상.
    table: str
    # dev→dev(다른 프로젝트) 전용. 미지정 시 project_id의 dev→prod.
    source_project_id: Optional[int] = None
    dest_project_id: Optional[int] = None
    source_env: str = "dev"
    dest_env: str = "prod"


@router.get("/tables/{project_id}")
async def list_tables(project_id: int):
    """dev / prod 양쪽 `p{id}_db`의 BASE TABLE 목록 + row 수.

    DB/스키마가 없는 환경은 빈 목록으로 반환(에러 아님).
    """
    try:
        dev = await db_migration_service.list_tables(project_id, "dev")
        prod = await db_migration_service.list_tables(project_id, "prod")
        return {"project_id": project_id, "dev": dev, "prod": prod}
    except Exception as e:  # noqa: BLE001
        logger.exception("[db-migration] list_tables 실패 p%s", project_id)
        raise HTTPException(status_code=500, detail=f"테이블 목록 조회 실패: {e}")


@router.get("/sibling-projects/{project_id}")
async def sibling_projects(project_id: int):
    """현재 프로젝트와 **같은 repository_url**을 공유하는 active 프로젝트 목록(self 제외).

    dev→dev 마이그레이션의 출처 후보. 같은 repo = 스키마 동일 보장.
    """
    try:
        async with async_session_maker() as db:
            cur = await db.execute(select(Project).where(Project.id == project_id))
            me = cur.scalar_one_or_none()
            if not me:
                raise HTTPException(status_code=404, detail="프로젝트를 찾을 수 없습니다.")
            cur = await db.execute(
                select(Project).where(
                    Project.repository_url == me.repository_url,
                    Project.id != project_id,
                    Project.is_active == True,  # noqa: E712
                ).order_by(Project.id)
            )
            siblings = [{"id": p.id, "name": p.name} for p in cur.scalars().all()]
        return {"project_id": project_id, "repository_url": me.repository_url,
                "siblings": siblings}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception("[db-migration] sibling-projects 실패 p%s", project_id)
        raise HTTPException(status_code=500, detail=f"형제 프로젝트 조회 실패: {e}")


async def _assert_same_repo(pid_a: int, pid_b: int) -> None:
    """두 프로젝트가 같은 repository_url을 공유하는지 재검증(UI 필터만 믿지 않음)."""
    async with async_session_maker() as db:
        cur = await db.execute(
            select(Project).where(Project.id.in_([pid_a, pid_b]))
        )
        rows = {p.id: p for p in cur.scalars().all()}
    if pid_a not in rows or pid_b not in rows:
        raise HTTPException(status_code=404, detail="프로젝트를 찾을 수 없습니다.")
    if rows[pid_a].repository_url != rows[pid_b].repository_url:
        raise HTTPException(
            status_code=400,
            detail="dev→dev 마이그레이션은 같은 repository를 공유하는 프로젝트끼리만 가능합니다.",
        )


@router.post("/migrate")
async def migrate(req: MigrateRequest):
    """테이블 1개를 source → dest 로 UPSERT 복사.

    - 기본(source/dest project 미지정): project_id의 dev → prod.
    - dev→dev: source_project_id/dest_project_id 지정 + 같은 repo 재검증.
    """
    src_pid = req.source_project_id if req.source_project_id is not None else req.project_id
    dst_pid = req.dest_project_id if req.dest_project_id is not None else req.project_id
    try:
        # dev→dev(다른 프로젝트)인 경우 repo 동일성 서버측 재검증
        if src_pid != dst_pid:
            await _assert_same_repo(src_pid, dst_pid)
        result = await db_migration_service.migrate_table(
            req.project_id, req.table,
            source_env=req.source_env, dest_env=req.dest_env,
            source_project_id=req.source_project_id,
            dest_project_id=req.dest_project_id,
        )
        return {"ok": True, "result": result}
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        logger.exception(
            "[db-migration] migrate 실패 p%s→p%s.%s", src_pid, dst_pid, req.table
        )
        raise HTTPException(status_code=500, detail=f"마이그레이션 실패: {e}")
