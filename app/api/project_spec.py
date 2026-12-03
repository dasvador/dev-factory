"""Project Spec (사양서) API.

Generates and serves a per-project specification document built from that
project's completed ticket history (see `project_spec_service`). Each generation
is a new *version* row; the UI shows the latest spec + the ticket-based change
log, with a version history dropdown.
"""

import asyncio
import json
import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select, desc
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import get_db, Project, async_session_maker
from app.models.project_spec import ProjectSpec, ProjectSpecStatus
from app.services import project_spec_service

from .schemas import (
    ProjectSpecGenerateRequest,
    ProjectSpecSummary,
    ProjectSpecResponse,
    ChangelogPage,
)

router = APIRouter(prefix="/api/project-specs", tags=["project-specs"])
logger = logging.getLogger(__name__)

_ACTIVE = {ProjectSpecStatus.PENDING.value, ProjectSpecStatus.GENERATING.value}


def _to_response(spec: ProjectSpec, project_name: Optional[str] = None) -> ProjectSpecResponse:
    kind = getattr(spec, "kind", None) or "ticket"
    # v2(화면 단위)는 코드 원문을 그대로 렌더한다 — v1 전용 dev 부록 제거(strip_appendix)를
    # 태우지 않는다(화면 문구가 잘릴 수 있고 v2엔 애초에 부록이 없다).
    body = spec.spec_markdown or ""
    if kind != "screen":
        body = project_spec_service.strip_appendix(body)
    return ProjectSpecResponse(
        id=spec.id,
        project_id=spec.project_id,
        project_name=project_name,
        version=spec.version,
        status=spec.status,
        kind=kind,
        spec_markdown=body or None,
        change_log_total=len(spec.change_log or []),  # entries fetched via /changelog
        ticket_count=spec.ticket_count,
        model=spec.model,
        failure_reason=spec.failure_reason,
        created_time=spec.created_time,
        updated_time=spec.updated_time,
    )


CHANGELOG_MAX_LIMIT = 200
_VALID_CATEGORIES = {"SPEC", "BUG", "DB_OPERATION"}


@router.get("/", response_model=List[ProjectSpecSummary])
async def list_specs(
    project_id: int = Query(...),
    db: AsyncSession = Depends(get_db),
):
    """List a project's spec versions (metadata only), newest first."""
    result = await db.execute(
        select(ProjectSpec)
        .where(ProjectSpec.project_id == project_id)
        .order_by(desc(ProjectSpec.version))
    )
    return [ProjectSpecSummary.model_validate(s) for s in result.scalars().all()]


@router.get("/latest", response_model=Optional[ProjectSpecResponse])
async def latest_spec(
    project_id: int = Query(...),
    db: AsyncSession = Depends(get_db),
):
    """Most recent spec version for a project (any status), or null if none yet."""
    result = await db.execute(
        select(ProjectSpec)
        .where(ProjectSpec.project_id == project_id)
        .order_by(desc(ProjectSpec.version))
        .limit(1)
    )
    spec = result.scalar_one_or_none()
    if not spec:
        return None
    proj = (await db.execute(select(Project).where(Project.id == project_id))).scalar_one_or_none()
    return _to_response(spec, proj.name if proj else None)


@router.post("/import", status_code=201)
async def import_spec(
    project_id: int = Form(...),
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
):
    """Import a spec (from another project) into `project_id` as a new completed version.

    Accepts a `.json` export (uses its `spec_markdown`) or a plain `.md` (whole file
    is the spec). The 변경 이력 and base tracking are rebuilt from THIS project's own
    tickets so the imported spec becomes the living base (see create_imported_spec).
    """
    project = (await db.execute(select(Project).where(Project.id == project_id))).scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not project.is_active:
        raise HTTPException(status_code=400, detail="Project is inactive")

    raw = (await file.read()).decode("utf-8", errors="replace")
    spec_md = None
    kind = "ticket"
    source_data = None
    last_surveyed_commit = None
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict) and isinstance(obj.get("spec_markdown"), str):
            spec_md = obj["spec_markdown"]
            # schema>=2: 증분 기준을 그대로 복원해 전체 재조사 없이 증분이 돌게 한다.
            if obj.get("kind") == "screen" and isinstance(obj.get("source_data"), dict):
                kind = "screen"
                source_data = obj["source_data"]
                lsc = obj.get("last_surveyed_commit")
                last_surveyed_commit = lsc if isinstance(lsc, str) and lsc else None
    except (ValueError, TypeError):
        pass
    if spec_md is None:
        spec_md = raw  # treat the whole file as markdown
    if not (spec_md or "").strip():
        raise HTTPException(status_code=400, detail="빈 사양서 파일입니다.")

    new_id = await project_spec_service.create_imported_spec(
        project_id, spec_md, kind=kind, source_data=source_data,
        last_surveyed_commit=last_surveyed_commit,
    )
    if not new_id:
        raise HTTPException(status_code=500, detail="사양서 가져오기에 실패했습니다.")
    logger.info("[ProjectSpec] Imported spec into project %s (new id=%s)", project_id, new_id)
    return {"id": new_id, "status": "completed"}


@router.post("/{spec_id}/flows", status_code=202)
async def add_screen_flows(spec_id: int, db: AsyncSession = Depends(get_db)):
    """사양서의 복잡한 섹션들에 **화면 흐름**(mermaid 다이어그램 + 진입/저장 후/예외)을 채워 넣는다.

    QA·기획자에게 기준 문서였던 Figma의 자리를 메우는 블록이다. 코드를 읽어 만들고, 인용된 화면
    문구가 전부 실제 소스에 존재해야만 채택한다(spec_flow_service). 목차·섹션 구성은 안 바뀐다.
    이미 흐름이 있는 섹션은 건너뛴다. 백그라운드로 돌고, 끝나면 그 자리에 저장된다.
    """
    spec = (await db.execute(select(ProjectSpec).where(ProjectSpec.id == spec_id))).scalar_one_or_none()
    if not spec or spec.status != ProjectSpecStatus.COMPLETED.value or not spec.spec_markdown:
        raise HTTPException(status_code=404, detail="완료된 사양서를 찾을 수 없습니다.")
    project = (await db.execute(select(Project).where(Project.id == spec.project_id))).scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    asyncio.create_task(project_spec_service.add_screen_flows(project.id, spec_id))
    logger.info("[ProjectSpec#%s] 화면 흐름 보강 시작 (project %s)", spec_id, project.id)
    return {"id": spec_id, "status": "running"}


@router.get("/{spec_id}/export")
async def export_spec(spec_id: int, format: str = Query("md"), db: AsyncSession = Depends(get_db)):
    """Download a spec version as `.md` (spec body only) or `.json` (full: markdown +
    change log + metadata, for migrating into another project)."""
    spec = (await db.execute(select(ProjectSpec).where(ProjectSpec.id == spec_id))).scalar_one_or_none()
    if not spec:
        raise HTTPException(status_code=404, detail="Spec not found")

    base = f"spec-p{spec.project_id}-v{spec.version}"  # ASCII-safe filename
    # Readers are QA/기획자 — the legacy dev appendix is noise, so it never leaves in an export.
    spec_md = project_spec_service.strip_appendix(spec.spec_markdown or "")
    if format == "json":
        proj = (await db.execute(select(Project).where(Project.id == spec.project_id))).scalar_one_or_none()
        payload = {
            "format": "factory-project-spec",
            "schema": 2,  # 2: 증분 기준(kind/source_data/last_surveyed_commit) 동봉
            "source_project_id": spec.project_id,
            "source_project_name": proj.name if proj else None,
            "spec_version": spec.version,
            "ticket_count": spec.ticket_count,
            "model": spec.model,
            "spec_markdown": spec_md,
            "change_log": spec.change_log or [],
            # 증분 업데이트 기준 — 이걸 담아야 import 한 프로젝트가 전체 재조사 없이
            # last_surveyed_commit..HEAD 만 조사한다(v2 screen). v1(ticket)은 kind='ticket',
            # source_data=None 이라 종전과 동일하게 동작한다.
            "kind": spec.kind,
            "last_surveyed_commit": spec.last_surveyed_commit,
            "source_data": spec.source_data,
        }
        content = json.dumps(payload, ensure_ascii=False, indent=2)
        return Response(
            content=content,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{base}.json"'},
        )
    # default: markdown (spec body only)
    return Response(
        content=spec_md,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{base}.md"'},
    )


@router.get("/{spec_id}/changelog", response_model=ChangelogPage)
async def get_changelog(
    spec_id: int,
    offset: int = Query(0, ge=0),
    limit: int = Query(30, ge=1, le=CHANGELOG_MAX_LIMIT),
    category: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """A page of a spec's change log, filtered server-side (from the stored JSON).

    The change log is stored inline on the spec row (already newest-first), so
    this slices/filters in memory — no extra DB scan. Keeps the main spec payload
    small and lets the UI show recent entries + "더 보기" + category/search.
    """
    spec = (await db.execute(select(ProjectSpec).where(ProjectSpec.id == spec_id))).scalar_one_or_none()
    if not spec:
        raise HTTPException(status_code=404, detail="Spec not found")

    log = spec.change_log or []
    # change_log stores category as the lowercase enum *value* (spec/bug/db_operation),
    # while the UI sends uppercase names — compare case-insensitively.
    if category:
        cat_u = category.strip().upper()
        if cat_u in _VALID_CATEGORIES:
            log = [e for e in log if (e.get("category") or "").upper() == cat_u]
    if search:
        s = search.strip().lower()
        if s:
            log = [
                e for e in log
                if s in (e.get("title") or "").lower() or s == str(e.get("id"))
            ]
    total = len(log)
    items = log[offset:offset + limit]
    return ChangelogPage(items=items, total=total, offset=offset, limit=limit)


@router.get("/{spec_id}", response_model=ProjectSpecResponse)
async def get_spec(spec_id: int, db: AsyncSession = Depends(get_db)):
    """Fetch a single spec version (full markdown + change log)."""
    spec = (await db.execute(select(ProjectSpec).where(ProjectSpec.id == spec_id))).scalar_one_or_none()
    if not spec:
        raise HTTPException(status_code=404, detail="Spec not found")
    proj = (await db.execute(select(Project).where(Project.id == spec.project_id))).scalar_one_or_none()
    return _to_response(spec, proj.name if proj else None)


@router.post("/generate", status_code=202)
async def generate_spec(
    payload: ProjectSpecGenerateRequest,
    db: AsyncSession = Depends(get_db),
):
    """Kick off a new spec generation for a project (fire-and-forget background task).

    If a generation is already in flight for this project, returns that row
    instead of starting a second one.
    """
    project = (await db.execute(select(Project).where(Project.id == payload.project_id))).scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not project.is_active:
        raise HTTPException(status_code=400, detail="Project is inactive")

    # Don't start a second generation while one is active.
    existing = (await db.execute(
        select(ProjectSpec)
        .where(ProjectSpec.project_id == payload.project_id)
        .where(ProjectSpec.status.in_(_ACTIVE))
        .order_by(desc(ProjectSpec.version))
        .limit(1)
    )).scalar_one_or_none()
    if existing:
        return JSONResponse(status_code=202, content={"id": existing.id, "status": existing.status, "already_running": True})

    version = await project_spec_service.next_version(payload.project_id)
    spec = ProjectSpec(
        project_id=payload.project_id,
        version=version,
        status=ProjectSpecStatus.GENERATING.value,
    )
    db.add(spec)
    await db.commit()
    await db.refresh(spec)
    spec_id = spec.id

    logger.info("[ProjectSpec#%s] Generation requested for project %s (v%s)", spec_id, payload.project_id, version)
    asyncio.create_task(project_spec_service.generate_spec(spec_id, project))

    return JSONResponse(status_code=202, content={"id": spec_id, "status": "generating", "version": version})


@router.post("/generate-screens", status_code=202)
async def generate_screen_spec_endpoint(
    payload: ProjectSpecGenerateRequest,
    db: AsyncSession = Depends(get_db),
):
    """spec v2(화면 단위·코드 기반) 사양서를 **수동** 생성한다(fire-and-forget 백그라운드).

    기존 `/generate`(v1 티켓 기반)와 같은 트리거 모델 — 자동 훅·배치 없이 이 호출로만 돈다.
    같은 프로젝트의 v2 생성이 이미 진행 중이면 그 행을 돌려준다(중복 실행 방지).

    ⚠️ 첫 전체 실행은 화면 인벤토리 + 화면별 조사라 opus 콜이 많고(수십 분~시간), Claude CLI
    레이트리밋을 티켓 실행과 공유한다. 이후 재생성은 직전 결과를 캐시로 재사용해 싸다.
    """
    project = (await db.execute(select(Project).where(Project.id == payload.project_id))).scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not project.is_active:
        raise HTTPException(status_code=400, detail="Project is inactive")

    # 같은 프로젝트의 v2 생성이 이미 도는 중이면 그 행 반환(v1과 별개 — kind로 구분).
    existing = (await db.execute(
        select(ProjectSpec)
        .where(ProjectSpec.project_id == payload.project_id)
        .where(ProjectSpec.kind == "screen")
        .where(ProjectSpec.status.in_(_ACTIVE))
        .order_by(desc(ProjectSpec.version))
        .limit(1)
    )).scalar_one_or_none()
    if existing:
        return JSONResponse(status_code=202, content={"id": existing.id, "status": existing.status, "already_running": True})

    version = await project_spec_service.next_version(payload.project_id)
    spec = ProjectSpec(
        project_id=payload.project_id,
        version=version,
        status=ProjectSpecStatus.GENERATING.value,
        kind="screen",
    )
    db.add(spec)
    await db.commit()
    await db.refresh(spec)
    spec_id = spec.id

    from app.services import spec_screen_service
    logger.info("[SpecScreen#%s] v2 generation requested for project %s "
                "(v%s, force_full=%s, force_artifacts=%s, resume=%s)",
                spec_id, payload.project_id, version, payload.force_full,
                payload.force_artifacts, payload.resume)
    asyncio.create_task(spec_screen_service.generate_screen_spec(
        spec_id, project, force_full=payload.force_full,
        force_artifacts=payload.force_artifacts, resume=payload.resume))

    return JSONResponse(status_code=202, content={"id": spec_id, "status": "generating", "version": version, "kind": "screen"})


@router.delete("/{spec_id}")
async def delete_spec(spec_id: int, db: AsyncSession = Depends(get_db)):
    """Delete a spec version."""
    spec = (await db.execute(select(ProjectSpec).where(ProjectSpec.id == spec_id))).scalar_one_or_none()
    if not spec:
        raise HTTPException(status_code=404, detail="Spec not found")
    if spec.status == ProjectSpecStatus.GENERATING.value:
        raise HTTPException(status_code=400, detail="Cannot delete a spec that is still generating")
    await db.delete(spec)
    await db.commit()
    logger.info("[ProjectSpec#%s] Deleted", spec_id)
    return {"message": "Spec deleted"}
