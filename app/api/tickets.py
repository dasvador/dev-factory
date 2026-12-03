import math
import re
from typing import List, Optional
from datetime import datetime, timedelta
import logging
import json
import os
import asyncio
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select, func, or_, and_
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import acceptance_criteria
from app.models import get_db, Ticket, TicketStatus, TicketCategory
from .schemas import (AcceptanceCriteriaUpdate, TicketCreate, TicketUpdate, TicketResponse,
                      TicketAutoCreateRequest, PaginatedTicketResponse)
from app.core.config import settings
from app.services.claude_service import claude_service
from app.services.ticket_executor import ticket_executor
from app.services.attachment_text_service import (
    build_attachment_context,
    enrich_free_text,
    load_attachment_texts,
)

# Error keywords for validating error log content
_ERROR_KEYWORDS = re.compile(
    r'ERROR|EXCEPTION|FAILED|FATAL|Traceback|예외|오류',
    re.IGNORECASE
)

router = APIRouter(prefix="/api/tickets", tags=["tickets"])
logger = logging.getLogger(__name__)

# Auto-register progress tracking
_auto_register_status = {
    "active": False,
    "project_id": None,
    "project_name": None,
    "started_time": None,
    "status_message": ""
}


@router.get("/", response_model=PaginatedTicketResponse)
async def get_tickets(
    status: TicketStatus = None,
    category: TicketCategory = None,
    project_id: int = None,
    search: Optional[str] = Query(None, description="Search by title or ticket ID"),
    page: int = 1,
    page_size: int = 30,
    db: AsyncSession = Depends(get_db)
):
    from app.models import Project

    # Build filter conditions (shared between count and data queries)
    filters = []
    if status:
        filters.append(Ticket.status == status)
    if category:
        filters.append(Ticket.category == category)
    if project_id:
        filters.append(Ticket.project_id == project_id)
    if search:
        search_term = f"%{search}%"
        try:
            search_id = int(search)
            filters.append(or_(Ticket.title.ilike(search_term), Ticket.id == search_id))
        except ValueError:
            filters.append(Ticket.title.ilike(search_term))

    # Count total matching tickets (excluding inactive projects)
    count_query = (
        select(func.count(Ticket.id))
        .join(Project, Ticket.project_id == Project.id)
        .where(Project.is_active == True)
    )
    for f in filters:
        count_query = count_query.where(f)

    count_result = await db.execute(count_query)
    total = count_result.scalar() or 0

    # Fetch paginated tickets
    data_query = (
        select(Ticket)
        .options(selectinload(Ticket.project))
        .join(Project, Ticket.project_id == Project.id)
        .where(Project.is_active == True)
        .order_by(Ticket.created_time.desc())
    )
    for f in filters:
        data_query = data_query.where(f)

    offset = (page - 1) * page_size
    data_query = data_query.limit(page_size).offset(offset)

    result = await db.execute(data_query)
    tickets = result.scalars().all()

    # Clean up orphan tickets (project loaded but somehow None)
    deleted_ticket_ids = []
    valid_tickets = []

    for ticket in tickets:
        if not ticket.project:
            deleted_ticket_ids.append(ticket.id)
            _delete_ai_output_files(ticket.id)
            await db.delete(ticket)
        else:
            valid_tickets.append(ticket)

    if deleted_ticket_ids:
        await db.commit()
        logger.info(f"Deleted {len(deleted_ticket_ids)} orphan tickets with completely deleted projects: {deleted_ticket_ids}")
        total -= len(deleted_ticket_ids)

    # Build response tickets
    response_tickets = []
    for ticket in valid_tickets:
        project_type = ticket.project.project_type
        ticket_dict = {
            "id": ticket.id,
            "title": ticket.title,
            "description": ticket.description,
            "request_text": ticket.request_text,
            "request_source": ticket.request_source,
            "acceptance_criteria": ticket.acceptance_criteria,
            "acceptance_verdict": ticket.acceptance_verdict,
            "type": project_type,
            "project_id": ticket.project_id,
            "project_name": ticket.project.name,
            "project_type": project_type,
            "category": ticket.category,
            "status": ticket.status,
            "commit_hash": ticket.commit_hash,
            "commit_url": ticket.commit_url,
            "solution": ticket.solution,
            "failure_reason": ticket.failure_reason,
            "recommended_model": ticket.recommended_model,
            "api_catalogs": ticket.api_catalogs,
            "blocked_by_ticket_id": ticket.blocked_by_ticket_id,
            "required_inputs": ticket.required_inputs,
            "created_time": ticket.created_time,
            "updated_time": ticket.updated_time
        }
        response_tickets.append(TicketResponse(**ticket_dict))

    total_pages = math.ceil(total / page_size) if total > 0 else 1

    return PaginatedTicketResponse(
        items=response_tickets,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages
    )


@router.get("/{ticket_id}/deployment")
async def get_ticket_deployment(ticket_id: int, db: AsyncSession = Depends(get_db)):
    """The ticket's latest deploy record (`deployments.ticket_id`), read-only.

    The CI request's status says nothing about the deploy — it is decided by test/build alone
    (ci_worker_service), so a failed deploy still reads COMPLETED there. This is the record the
    deploy step itself writes: QUEUED/RUNNING → SUCCEEDED/FAILED. 404 = no deploy for it (yet)."""
    from app.models import Deployment
    dep = (await db.execute(
        select(Deployment).where(Deployment.ticket_id == ticket_id)
        .order_by(Deployment.id.desc()).limit(1)
    )).scalar_one_or_none()
    if not dep:
        raise HTTPException(status_code=404, detail="No deployment for this ticket")
    payload = dep.payload if isinstance(dep.payload, dict) else {}
    iso = lambda t: t.isoformat() if t else None  # noqa: E731
    return {
        "id": dep.id,
        "ticket_id": dep.ticket_id,
        "project_id": dep.project_id,
        "commit_hash": dep.commit_hash,
        "status": dep.status,
        "deploy_url": dep.deploy_url,
        "error_message": dep.error_message,
        "type": payload.get("type"),
        "started_at": iso(dep.started_at),
        "finished_at": iso(dep.finished_at),
    }


@router.get("/{ticket_id}", response_model=TicketResponse)
async def get_ticket(ticket_id: int, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Ticket).options(selectinload(Ticket.project)).where(Ticket.id == ticket_id)
    )
    ticket = result.scalar_one_or_none()
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    # Case 1: Project completely deleted from DB → Delete ticket
    if not ticket.project:
        logger.info(f"Deleting orphan ticket {ticket_id} with completely deleted project")
        _delete_ai_output_files(ticket_id)
        await db.delete(ticket)
        await db.commit()
        raise HTTPException(status_code=404, detail="Ticket not found (project deleted)")

    # Case 2: Project is inactive → Return 404 but don't delete
    if not ticket.project.is_active:
        logger.info(f"Ticket {ticket_id} belongs to inactive project {ticket.project.name}")
        raise HTTPException(status_code=404, detail="Ticket belongs to inactive project")

    # Case 3: Valid active project → Return ticket details
    project_type = ticket.project.project_type
    ticket_dict = {
        "id": ticket.id,
        "title": ticket.title,
        "description": ticket.description,
        "request_text": ticket.request_text,
        "request_source": ticket.request_source,
        "acceptance_criteria": ticket.acceptance_criteria,
        "acceptance_verdict": ticket.acceptance_verdict,
        "type": project_type,  # Derived from project
        "project_id": ticket.project_id,
        "project_name": ticket.project.name,
        "project_type": project_type,
        "category": ticket.category,
        "status": ticket.status,
        "commit_hash": ticket.commit_hash,
        "commit_url": ticket.commit_url,
        "solution": ticket.solution,
        "failure_reason": ticket.failure_reason,
        "recommended_model": ticket.recommended_model,
        "api_catalogs": ticket.api_catalogs,
        "blocked_by_ticket_id": ticket.blocked_by_ticket_id,
        "required_inputs": ticket.required_inputs,
        "created_time": ticket.created_time,
        "updated_time": ticket.updated_time
    }
    return TicketResponse(**ticket_dict)


def _find_ai_output_file(ticket_id: int) -> str:
    """Find AI execution output file for a ticket. Tries provider-specific files first, then legacy format."""
    ai_outputs_dir = "ai_outputs"

    # Try provider-specific files (claude)
    for provider in ["claude"]:
        path = os.path.join(ai_outputs_dir, f"ticket_{ticket_id}_{provider}.log")
        if os.path.exists(path):
            return path

    # Fallback to legacy format
    legacy_path = os.path.join(ai_outputs_dir, f"ticket_{ticket_id}.log")
    if os.path.exists(legacy_path):
        return legacy_path

    return None


def _write_ai_output_file(ticket_id: int, content: str):
    os.makedirs("ai_outputs", exist_ok=True)
    path = os.path.join("ai_outputs", f"ticket_{ticket_id}.log")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def _delete_ai_output_files(ticket_id: int):
    """Delete all AI output files for a ticket."""
    ai_outputs_dir = "ai_outputs"
    if not os.path.exists(ai_outputs_dir):
        return

    # Delete provider-specific execution files
    for provider in ["claude"]:
        path = os.path.join(ai_outputs_dir, f"ticket_{ticket_id}_{provider}.log")
        if os.path.exists(path):
            try:
                os.remove(path)
                logger.info(f"Deleted AI output file: {path}")
            except Exception as e:
                logger.warning(f"Failed to delete AI output file {path}: {e}")

    # Delete legacy format file
    legacy_path = os.path.join(ai_outputs_dir, f"ticket_{ticket_id}.log")
    if os.path.exists(legacy_path):
        try:
            os.remove(legacy_path)
            logger.info(f"Deleted AI output file: {legacy_path}")
        except Exception as e:
            logger.warning(f"Failed to delete AI output file {legacy_path}: {e}")


@router.get("/{ticket_id}/progress")
async def get_ticket_progress(ticket_id: int, limit: int = 200, db: AsyncSession = Depends(get_db)):
    """Live progress: the phases this ticket ran and what the model did in them (commands, tool
    results, its notes) — from the executors' session logs (app/services/ticket_progress.py)."""
    from app.services.ticket_progress import ticket_progress

    result = await db.execute(select(Ticket).where(Ticket.id == ticket_id))
    ticket = result.scalar_one_or_none()
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")
    data = ticket_progress(ticket_id, limit=max(1, min(int(limit), 1000)))
    status = ticket.status.value if hasattr(ticket.status, "value") else str(ticket.status)
    return {**data, "status": status.lower()}


@router.get("/{ticket_id}/ai-output")
async def get_ai_output(ticket_id: int, tail: int = 0):
    """Get AI execution output for a ticket. Set tail=0 (default) to get full file, or tail=N to get last N lines."""
    path = _find_ai_output_file(ticket_id)
    if not path:
        raise HTTPException(status_code=404, detail="AI output not found for this ticket")

    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
            if tail > 0:
                lines = content.splitlines(keepends=True)
                content = "".join(lines[-tail:])

        filename = os.path.basename(path)
        return {
            "ticket_id": ticket_id,
            "content": content,
            "filename": filename
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/", response_model=TicketResponse)
async def create_ticket(ticket_data: TicketCreate, db: AsyncSession = Depends(get_db)):
    from app.models import Project

    # Validate project exists
    if ticket_data.project_id:
        result = await db.execute(select(Project).where(Project.id == ticket_data.project_id))
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=400, detail=f"Project with id {ticket_data.project_id} not found")

    ticket = Ticket(**ticket_data.model_dump())
    # a person typed this title/description — it IS the request (request_text never changes)
    ticket.request_text = f"{ticket_data.title}\n\n{ticket_data.description or ''}".strip()
    ticket.request_source = "user"
    db.add(ticket)
    await db.commit()
    await db.refresh(ticket)

    # Reset auto-test state when new ticket is registered
    ticket_executor.reset_auto_test_state()
    acceptance_criteria.schedule([ticket.id])

    # Ticket executor will pick up this ticket in next scheduled run
    logger.info(f"Created ticket {ticket.id}, will be picked up by scheduler")

    return ticket


def _build_data_ownership_directive(ownership: str, source_id: int) -> str:
    """어드민 프로젝트 티켓용: 기획자가 티켓 등록 화면에서 지정한 '데이터 저장 위치'를
    실행 프롬프트(=티켓 설명)에 못박는 지시문을 만든다. AI 추론에 맡기지 않고 사람이
    명시함으로써, 부모(소스)가 소비하는 테이블이 어드민 자기 DB에 잘못 생성되는 것을 막는다.
    (배경: #2521 — 特商法 콘텐츠가 어드민 DB에 생성돼 부모 홈페이지가 못 읽음)

    반환: 설명 앞에 붙일 마크다운 지시문. 알 수 없는 값이면 ''(주입 안 함)."""
    if ownership == "parent":
        return (
            "## ⚠️ 데이터 저장 위치 (기획자 지정: 부모 앱에서도 사용)\n"
            f"이 티켓이 새 DB 테이블/데이터를 추가한다면, 그 데이터의 소유자는 **부모 프로젝트(#{source_id})** 다.\n"
            "- **당신(어드민)은 어드민 관리 화면만 구현한다.** 부모 앱(사용자 홈페이지)의 화면·렌더링은 "
            "당신 repo가 아니므로 **절대 만들지 마라** — 사용자 노출은 부모 프로젝트가 별도 티켓으로 담당한다.\n"
            "- **어드민 자기 DB에 새 테이블을 CREATE 하지 말 것.** 어드민은 `getSourcePool()`(SOURCE_DB)로 "
            "DML(조회/삽입/수정/삭제)만 수행한다 (기존 notices/faq/terms 패턴과 동일).\n"
            f"- 부모 DB(SOURCE_DB)에 해당 테이블이 아직 없으면, 직접 만들지 말고 **작업 결과 끝에 아래 블록을 "
            "출력**하라. 팩토리가 이 블록을 읽어 **부모 프로젝트에 테이블 추가 티켓을 자동 생성**한다. "
            "어드민 코드는 그동안 방어적 쿼리로 degrade(테이블 없으면 빈 목록).\n"
            "  ```needs-source-table\n"
            "  {\"table\":\"<테이블명>\",\"ddl\":\"CREATE TABLE IF NOT EXISTS <테이블명> (...정확한 컬럼...)\","
            "\"seed\":\"<선택: 초기 시드 SQL/설명>\",\"render\":false,\"reason\":\"<왜 필요한지>\"}\n"
            "  ```\n"
            "- SOURCE_DB에는 CREATE/ALTER/DROP 등 DDL 금지."
        )
    if ownership == "admin_only":
        return (
            "## 데이터 저장 위치 (기획자 지정: 어드민 전용)\n"
            "이 티켓이 추가하는 데이터는 **어드민 전용**이다(관리자 계정·감사·내부 관리 화면). "
            "어드민 자기 DB(`getPool()` / `DB_*`)에 저장하라. 부모(SOURCE_DB)에는 저장하지 말 것."
        )
    return ""


async def _process_auto_register_background(
    free_text: str,
    project_id: int,
    attachment_ids: List[int] = None,
    use_ai_analysis: bool = True,
    recommended_model_override: str = None,
    api_catalogs: list = None,
    category: str = None,
    data_ownership: str = None,
    request_source: str = "user",
):
    """Background task to process auto-register ticket creation"""
    # what to store as the tickets' request_text: the person's words, or nothing when the caller
    # generated free_text itself (request_source="system", e.g. project creation from documents)
    human_request = free_text if request_source != "system" else None
    human_source = "user" if human_request is not None else None
    from app.models import async_session_maker, Project
    from app.api.attachments import assign_attachments_to_ticket
    from datetime import datetime

    # Update status to active
    _auto_register_status["active"] = True
    _auto_register_status["project_id"] = project_id
    _auto_register_status["started_time"] = datetime.utcnow().isoformat()
    _auto_register_status["status_message"] = "Starting automatic ticket creation..."
    logger.info(f"[Auto-Register] Started for project_id={project_id}, free_text='{free_text[:100]}...'")

    try:
        async with async_session_maker() as db:
            # Build provider order based on priority settings
            _auto_register_status["status_message"] = "Checking AI provider settings..."
            logger.info("[Auto-Register] Checking AI provider settings")

            providers = []
            primary = settings.ai_primary_provider.lower() if settings.ai_primary_provider else ""
            fallback = settings.ai_fallback_provider.lower() if settings.ai_fallback_provider else ""

            if primary == "claude":
                providers.append(primary)
            if fallback == "claude" and fallback not in providers:
                providers.append(fallback)

            if not providers:
                logger.error("[Auto-Register] No AI provider enabled")
                _auto_register_status["status_message"] = "No AI provider configured"
                return

            logger.info(f"[Auto-Register] Using providers: {providers}")
            services = {
                "claude": claude_service,
            }

            # Load project info if project_id is provided
            _auto_register_status["status_message"] = "Loading project information..."
            logger.info(f"[Auto-Register] Loading project info for project_id={project_id}")

            project = None
            project_info = None
            if project_id:
                from app.services.isolated_git_service import isolated_git_service

                result = await db.execute(select(Project).where(Project.id == project_id))
                project = result.scalar_one_or_none()
                if project:
                    _auto_register_status["project_name"] = project.name
                    logger.info(f"[Auto-Register] Loaded project: {project.name} (type={project.project_type.value})")
                    project_info = {
                        "project_id": project.id,
                        "project_name": project.name,
                        "project_type": project.project_type.value
                    }

                    # Note: Project structure is loaded during ticket execution, not here

                    # Load connected project if exists
                    if project.connected_project_id:
                        logger.info(f"[Auto-Register] Loading connected project (ID: {project.connected_project_id})")
                        conn_result = await db.execute(
                            select(Project).where(Project.id == project.connected_project_id)
                        )
                        connected_project = conn_result.scalar_one_or_none()
                        if connected_project:
                            logger.info(f"[Auto-Register] Loaded connected project: {connected_project.name} (type={connected_project.project_type.value})")
                            project_info["connected_project"] = {
                                "id": connected_project.id,
                                "name": connected_project.name,
                                "project_type": connected_project.project_type.value
                            }

                            # Note: Connected project structure is loaded during ticket execution

            # === DB operation tickets: manual, no AI/autopilot ===
            # The free_text is used verbatim (must contain a ```sql block); the SQL is
            # executed system-side against the dev DB by the executor (see DbOpsService).
            if category == "db_operation":
                # Keep the FULL request in the description (it carries the intent and/or
                # the ```sql block the executor needs); title is just a short label.
                first = (free_text.split('\n', 1)[0]).strip()
                title = "DB 작업" if (not first or first.startswith("```")) else first[:100]
                description = free_text.strip()
                db_ticket = Ticket(
                    title=title,
                    description=description,
                    request_text=human_request,
                    request_source=human_source,
                    project_id=project_id,
                    category=TicketCategory.DB_OPERATION,
                    status=TicketStatus.REGISTERED,
                    recommended_model="sonnet",
                    api_catalogs=api_catalogs,
                )
                db.add(db_ticket)
                await db.commit()
                await db.refresh(db_ticket)
                # Attach any uploaded data files (e.g. CSV) so the executor can bulk-insert them
                if attachment_ids:
                    await assign_attachments_to_ticket(attachment_ids, db_ticket.id, db)
                    logger.info(f"[Auto-Register] Assigned {len(attachment_ids)} attachment(s) to DB-op ticket #{db_ticket.id}")
                logger.info(f"[Auto-Register] DB operation ticket created: #{db_ticket.id} (project_id={project_id})")
                _auto_register_status["status_message"] = f"DB 작업 티켓 #{db_ticket.id} 생성 완료"
                _auto_register_status["active"] = False
                return

            # === Autopilot: Capability Check + Auto-Routing ===
            _factory_prereq_ticket_id = None
            _skip_project_ticket = False  # system_only면 프로젝트 티켓 생성 안 함
            if use_ai_analysis:
                try:
                    _auto_register_status["status_message"] = "시스템 역량 확인 중..."
                    intent = await claude_service.classify_evolution_intent(free_text, project_info)
                    is_evo = intent.get("is_evolution", False) and intent.get("confidence", 0) >= 0.7
                    evo_type = intent.get("evolution_type", "none")
                    missing = intent.get("missing_capability", "")
                    logger.info(
                        f"[Auto-Register] Capability check: evolution={is_evo}, type={evo_type}, "
                        f"confidence={intent.get('confidence')}, missing={missing[:80]}, "
                        f"reasoning={intent.get('reasoning', '')[:100]}"
                    )

                    # The project that IS the factory (app/core/identity.py). It used to be
                    # "a project whose name contains 'jang2su'", else the user's own project —
                    # which put factory-modification tickets on unrelated projects.
                    from app.core.identity import (DISPLAY_NAME, LEGACY_SYSTEM_TICKET_TAGS,
                                                   SYSTEM_TICKET_TAG, factory_project_id)

                    _factory_project_id = factory_project_id()
                    if _factory_project_id is not None:
                        _fp = await db.execute(select(Project).where(
                            Project.id == _factory_project_id, Project.is_active == True))
                        if _fp.scalar_one_or_none() is None:
                            logger.warning(f"[Auto-Register] FACTORY_PROJECT_ID={_factory_project_id} "
                                           f"is not an active project — no system ticket")
                            _factory_project_id = None

                    if is_evo and evo_type == "system_only" and _factory_project_id is None:
                        # a request to change the factory itself, and no project to file it on:
                        # say so — never file it on the user's project
                        logger.info("[Auto-Register] system_only request, FACTORY_PROJECT_ID unset — not filed")
                        _auto_register_status["status_message"] = (
                            f"{DISPLAY_NAME} 자체를 고치는 요청으로 판단했지만, 팩토리 프로젝트"
                            f"(FACTORY_PROJECT_ID)가 설정돼 있지 않아 티켓을 만들지 않았습니다.")
                        _auto_register_status["active"] = False
                        return
                    if is_evo and evo_type == "system_only":
                        # 팩토리 직접 수정 요청 — 시스템 티켓 1개만 생성
                        _auto_register_status["status_message"] = f"{DISPLAY_NAME} 수정 티켓 생성 중..."
                        _skip_project_ticket = True
                        prereq = Ticket(
                            request_text=human_request,
                            request_source=human_source,
                            title=f"{SYSTEM_TICKET_TAG} {free_text[:80]}",
                            description=(
                                f"## {DISPLAY_NAME} 직접 수정\n\n"
                                f"사용자 요청: {free_text}\n\n"
                                f"{DISPLAY_NAME} 자체를 수정합니다.\n\n"
                                f"AI 분석: {intent.get('reasoning', '')}"
                            ),
                            project_id=_factory_project_id,
                            category=TicketCategory.SPEC,
                            status=TicketStatus.REGISTERED,
                            recommended_model="opus",
                            api_catalogs=api_catalogs
                        )
                        db.add(prereq)
                        await db.commit()
                        await db.refresh(prereq)
                        logger.info(f"[Auto-Register] System-only ticket created: #{prereq.id}")
                        acceptance_criteria.schedule([prereq.id], attachment_ids or ())
                        _auto_register_status["status_message"] = f"{DISPLAY_NAME} 수정 티켓 #{prereq.id} 생성 완료"
                        _auto_register_status["active"] = False
                        return  # 프로젝트 티켓 불필요, 여기서 종료

                    elif is_evo and evo_type == "infrastructure_needed" and _factory_project_id is None:
                        # no factory project: the project ticket goes ahead without a prerequisite
                        logger.info(f"[Auto-Register] infrastructure_needed ({missing[:50]}), "
                                    f"FACTORY_PROJECT_ID unset — no prerequisite ticket")
                    elif is_evo and evo_type == "infrastructure_needed":
                        # 인프라 부족 — 시스템 수정 선행 + 프로젝트 티켓 후행
                        # 기존 open 시스템 티켓 재사용 (dedup; 옛 [Jang2su] 태그 포함)
                        from sqlalchemy import or_

                        existing_prereq = await db.execute(
                            select(Ticket).where(
                                Ticket.status.in_([TicketStatus.REGISTERED, TicketStatus.PROCESSING]),
                                or_(*[Ticket.title.like(f"%{tag}%")
                                      for tag in (SYSTEM_TICKET_TAG, *LEGACY_SYSTEM_TICKET_TAGS)])
                            ).order_by(Ticket.created_time.desc()).limit(1)
                        )
                        existing = existing_prereq.scalar_one_or_none()

                        if existing:
                            _factory_prereq_ticket_id = existing.id
                            logger.info(f"[Auto-Register] Reusing existing prereq ticket #{existing.id}")
                        else:
                            _auto_register_status["status_message"] = f"{DISPLAY_NAME}에 {missing[:30]} 인프라 추가 필요. 선행 티켓 생성 중..."
                            prereq = Ticket(
                                title=f"{SYSTEM_TICKET_TAG} {missing[:80] or free_text[:80]}",
                                description=(
                                    f"## {DISPLAY_NAME} 인프라 추가\n\n"
                                    f"사용자 요청: {free_text}\n\n"
                                    f"부족한 인프라: {missing}\n\n"
                                    f"이 인프라를 {DISPLAY_NAME}에 추가한 후, 프로젝트 티켓이 자동 실행됩니다.\n\n"
                                    f"AI 분석: {intent.get('reasoning', '')}"
                                ),
                                project_id=_factory_project_id,
                                category=TicketCategory.SPEC,
                                status=TicketStatus.REGISTERED,
                                recommended_model="opus",
                                api_catalogs=api_catalogs
                            )
                            db.add(prereq)
                            await db.commit()
                            await db.refresh(prereq)
                            _factory_prereq_ticket_id = prereq.id
                            logger.info(f"[Auto-Register] Infra prereq ticket created: #{prereq.id} (missing: {missing[:50]})")

                except Exception as e:
                    logger.debug(f"[Auto-Register] Capability check skipped: {e}")

            generated_tickets = []
            used_provider = None

            # Check if AI analysis is disabled - use free_text as-is
            if not use_ai_analysis:
                logger.info("[Auto-Register] AI analysis disabled, using free_text as-is for title/description")
                _auto_register_status["status_message"] = "Creating ticket (skipping AI analysis)..."

                # Split by first newline: first line = title, rest = description
                lines = free_text.split('\n', 1)
                title = lines[0].strip() if lines else ""
                description = lines[1].strip() if len(lines) > 1 else ""

                # If title is empty, use default or first part of description
                if not title:
                    if description:
                        title = description[:100]
                        description = ""  # Don't duplicate in description
                    else:
                        title = "새 티켓"

                # Limit title to 100 characters
                if len(title) > 100:
                    title = title[:97] + "..."

                generated_tickets = [{
                    "title": title,
                    "description": description,
                    "category": TicketCategory.BUG,  # use_ai_analysis=false always creates bug tickets
                    "recommended_model": "sonnet"  # Direct bug tickets always use sonnet
                }]
                used_provider = "manual"  # Mark as manual entry (no AI used)
            else:
                # 첨부 지시서를 생성기 입력에 실어 준다. 이것이 없으면 생성기는 입력창 문구만
                # 보고 모델·범위를 정한다 — 8글자로 opus/sonnet 이 갈린 실측이 있다.
                # 자세한 배경은 attachment_text_service 모듈 docstring.
                # ⚠️ 여기서만 쓴다. classify_evolution_intent 와 아래 폴백은 원문 free_text 를
                #    그대로 쓴다(오라우팅·설명 오염 방지).
                generation_input = free_text
                try:
                    _att_texts = await load_attachment_texts(attachment_ids or [], db)
                    _att_context = build_attachment_context(_att_texts)
                    generation_input = enrich_free_text(free_text, _att_context)
                    if _att_context:
                        logger.info(
                            f"[Auto-Register] Attachment text injected into generator input: "
                            f"{len(_att_texts)} file(s), {len(_att_context)} chars "
                            f"(free_text was {len(free_text or '')} chars)"
                        )
                    elif _att_texts:
                        # 텍스트는 읽혔는데 조립 결과가 비었다(전부 공백 문서). 첨부가 아예
                        # 안 읽힌 경우는 load_attachment_texts 가 같은 태그로 남긴다.
                        logger.warning(
                            f"[Auto-Register] ATTACHMENT_TEXT_EMPTY: "
                            f"{len(_att_texts)} text file(s) read but all blank — "
                            f"generator sees only the {len(free_text or '')}-char request."
                        )
                except Exception as e:
                    # 부가 기능이므로 어떤 실패도 등록을 막지 않는다.
                    logger.warning(f"[Auto-Register] Attachment text injection skipped: {e}")

                # Original AI analysis flow
                for provider in providers:
                    service = services.get(provider)
                    if not service:
                        continue
                    try:
                        _auto_register_status["status_message"] = f"Analyzing ticket with AI ({provider})..."
                        logger.info(f"[Auto-Register] Attempting ticket generation with provider: {provider}")

                        # Try to generate multiple tickets with project info
                        if hasattr(service, 'generate_tickets_from_prompt'):
                            results = await service.generate_tickets_from_prompt(
                                generation_input,
                                project_id=project_id,
                                project_info=project_info
                            )
                        else:
                            # Fallback to single ticket generation
                            single_result = await service.generate_ticket_from_prompt(generation_input)
                            results = [single_result]

                        logger.info(f"[Auto-Register] AI returned {len(results)} ticket(s)")

                        for result in results:
                            title = result.get("title")
                            description = result.get("description", "")
                            tcategory = result.get("category", "spec")
                            ticket_project_id = result.get("project_id")  # project_id specified by AI
                            ai_recommended_model = result.get("recommended_model", "sonnet")

                            # Validate and normalize category (db_operation = AI-classified
                            # one-off data op; its description carries a ```sql block that
                            # the executor runs system-side against the dev DB)
                            if isinstance(tcategory, str):
                                tcategory = tcategory.lower()
                            if tcategory not in ["spec", "bug", "db_operation"]:
                                tcategory = "spec"

                            # Validate recommended_model
                            if ai_recommended_model not in ["sonnet", "opus"]:
                                ai_recommended_model = "sonnet"

                            # Request-level override takes priority over AI recommendation
                            effective_model = recommended_model_override or ai_recommended_model

                            if title:
                                ticket_data = {
                                    "title": title,
                                    "description": description,
                                    "category": TicketCategory(tcategory),
                                    "recommended_model": effective_model
                                }
                                # Validate AI-specified project_id
                                # Only trust AI project_id if it matches the connected_project_id
                                if ticket_project_id and project and project.connected_project_id == ticket_project_id:
                                    # AI correctly identified a connected project (e.g., API project for mobile ticket)
                                    ticket_data["project_id"] = ticket_project_id
                                    logger.info(f"Using AI-specified project_id {ticket_project_id} (connected project)")
                                elif ticket_project_id and ticket_project_id != project_id:
                                    # AI returned unexpected project_id, log warning and use parameter project_id
                                    logger.warning(f"AI returned unexpected project_id {ticket_project_id}, using parameter project_id {project_id}")
                                # else: Use parameter project_id (set later in validation section)
                                generated_tickets.append(ticket_data)

                        if generated_tickets:
                            used_provider = provider
                            logger.info(f"[Auto-Register] Successfully generated {len(generated_tickets)} ticket(s) via {provider}")
                            break

                    except Exception as e:
                        logger.error(f"[Auto-Register] Error with provider {provider}: {e}")
                        _auto_register_status["status_message"] = f"AI generation failed ({provider}), trying next provider..."
                        continue

                # Fallback: create single ticket from raw text (only if AI analysis enabled but failed)
                if not generated_tickets:
                    logger.warning("[Auto-Register] All AI providers failed, using raw text fallback")
                    _auto_register_status["status_message"] = "AI generation failed, creating default ticket..."
                    generated_tickets = [{
                        "title": free_text[:60] or "AI 생성 티켓",
                        "description": free_text,
                        # type removed - derived from project
                        "category": TicketCategory.SPEC,
                        "recommended_model": recommended_model_override or "sonnet"
                    }]

            # 어드민 프로젝트: 기획자가 티켓 등록 화면에서 지정한 '데이터 저장 위치'를 각 티켓
            # 설명 앞에 못박는다. 어드민(db_source_project_id 있음)이 아니면 이 필드는 무시.
            # (부모-소비 테이블이 어드민 DB에 잘못 생성되는 것 방지 — #2521)
            _source_id = getattr(project, "db_source_project_id", None) if project else None
            if _source_id and data_ownership in ("parent", "admin_only"):
                _directive = _build_data_ownership_directive(data_ownership, _source_id)
                if _directive:
                    for _td in generated_tickets:
                        _base = (_td.get("description") or "").strip()
                        _td["description"] = f"{_directive}\n\n{_base}" if _base else _directive
                        # 태그: 어드민 데이터소유권 흐름의 티켓은 제목에 [Admin] 프리픽스
                        _t = (_td.get("title") or "").strip()
                        if _t and not _t.startswith("[Admin]"):
                            _td["title"] = f"[Admin] {_t}"
                    logger.info(
                        f"[Auto-Register] Injected data-ownership directive "
                        f"('{data_ownership}') for admin project #{project.id} → source #{_source_id}"
                    )

            # Create all tickets in database
            _auto_register_status["status_message"] = f"Saving tickets to DB ({len(generated_tickets)})..."
            logger.info(f"[Auto-Register] Creating {len(generated_tickets)} tickets in database")

            created_tickets = []
            for ticket_data in generated_tickets:
                # Set project_id if not already set by AI
                if "project_id" not in ticket_data or not ticket_data["project_id"]:
                    if project:
                        ticket_data["project_id"] = project.id
                    else:
                        logger.warning(f"Skipping ticket without project_id: {ticket_data.get('title')}")
                        continue

                # Validate that the project exists
                ticket_proj_id = ticket_data["project_id"]
                validate_result = await db.execute(select(Project).where(Project.id == ticket_proj_id))
                ticket_project = validate_result.scalar_one_or_none()
                if not ticket_project:
                    logger.error(f"Project with id {ticket_proj_id} not found, skipping ticket: {ticket_data.get('title')}")
                    continue

                # Attach API catalog info to ticket
                if api_catalogs:
                    ticket_data["api_catalogs"] = api_catalogs

                # If Factory prereq exists, this ticket waits for it
                if _factory_prereq_ticket_id:
                    ticket_data["blocked_by_ticket_id"] = _factory_prereq_ticket_id
                    ticket_data["status"] = TicketStatus.WAITING.value

                # every ticket split from one request keeps the WHOLE request — judging one
                # ticket against it must know the rest was someone else's job (step 3)
                ticket_data["request_text"] = human_request
                ticket_data["request_source"] = human_source
                ticket = Ticket(**ticket_data)
                db.add(ticket)
                await db.commit()
                await db.refresh(ticket)

                # Save AI output
                ai_output_content = json.dumps({
                    "provider": used_provider or "fallback",
                    "output": ticket_data
                }, ensure_ascii=False, default=str)
                _write_ai_output_file(ticket.id, ai_output_content)

                created_tickets.append(ticket)
                if _factory_prereq_ticket_id:
                    logger.info(f"Ticket auto-registered: id={ticket.id}, title={ticket.title}, "
                                f"project={ticket_project.name} (WAITING, blocked_by=#{_factory_prereq_ticket_id})")
                else:
                    logger.info(f"Ticket auto-registered: id={ticket.id}, title={ticket.title}, project={ticket_project.name} (ID: {ticket_proj_id})")

            # the request's checkable conditions, per ticket, in the background (step 2 of the judge).
            # Before the attachment assignment: its failure must not leave the tickets without
            # criteria (the attachments go by id, assigned or not)
            acceptance_criteria.schedule([t.id for t in created_tickets], attachment_ids or ())

            # Assign attachments to first created ticket (if any)
            if attachment_ids and created_tickets:
                first_ticket = created_tickets[0]
                await assign_attachments_to_ticket(attachment_ids, first_ticket.id, db)
                logger.info(f"Assigned {len(attachment_ids)} attachment(s) to ticket {first_ticket.id}")

            # Reset auto-test state when new tickets are registered
            ticket_executor.reset_auto_test_state()

            # Tickets will be picked up by scheduler in next run
            logger.info(f"[Auto-Register] Successfully created {len(created_tickets)} ticket(s), will be picked up by scheduler")
            _auto_register_status["status_message"] = f"Complete! {len(created_tickets)} ticket(s) created"
            _auto_register_status["active"] = False

    except Exception as e:
        logger.error(f"[Auto-Register] Background task failed: {e}", exc_info=True)
        _auto_register_status["status_message"] = f"Error occurred: {str(e)}"
        _auto_register_status["active"] = False


@router.get("/auto-register/status")
async def get_auto_register_status():
    """Get current auto-register progress status"""
    return _auto_register_status


@router.post("/auto-register")
async def auto_register_ticket(
    payload: TicketAutoCreateRequest,
    db: AsyncSession = Depends(get_db)
):
    """Create tickets by analyzing free text with available AI provider (async).
    Returns immediately and processes in background."""

    # Validate project_id is provided
    if not payload.project_id:
        logger.warning("[Auto-Register] Rejected: project_id is missing")
        raise HTTPException(status_code=400, detail="project_id is required for auto-register")

    # Validate project exists and is active
    from app.models import Project
    result = await db.execute(select(Project).where(Project.id == payload.project_id))
    project = result.scalar_one_or_none()
    if not project:
        logger.warning(f"[Auto-Register] Rejected: project_id={payload.project_id} not found")
        raise HTTPException(status_code=404, detail=f"Project with id {payload.project_id} not found")
    if not project.is_active:
        logger.warning(f"[Auto-Register] Rejected: project '{project.name}' (id={project.id}) is inactive")
        raise HTTPException(status_code=400, detail=f"Project '{project.name}' is inactive")

    # Validation for direct error log tickets (use_ai_analysis=False)
    if not payload.use_ai_analysis:
        # 1. Error keyword validation
        if not _ERROR_KEYWORDS.search(payload.free_text):
            logger.warning(f"[Auto-Register] Rejected: free_text에 에러 키워드 없음 (project_id={payload.project_id})")
            raise HTTPException(
                status_code=400,
                detail="에러 키워드(ERROR, EXCEPTION, FAILED, FATAL, Traceback, 예외, 오류)가 포함되어 있지 않습니다. 정상 로그로는 에러 티켓을 생성할 수 없습니다."
            )

        # 2. 24-hour duplicate prevention
        # Extract title pattern: first line of free_text (same logic as _process_auto_register_background)
        first_line = payload.free_text.split('\n', 1)[0].strip()
        title_pattern = first_line[:100] if first_line else ""
        if title_pattern:
            from zoneinfo import ZoneInfo
            cutoff_time = datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None) - timedelta(hours=24)
            dup_query = select(Ticket.id).where(
                and_(
                    Ticket.project_id == payload.project_id,
                    Ticket.title == title_pattern,
                    Ticket.category == TicketCategory.BUG,
                    Ticket.created_time >= cutoff_time,
                )
            ).limit(1)
            dup_result = await db.execute(dup_query)
            existing = dup_result.scalar_one_or_none()
            if existing:
                logger.warning(
                    f"[Auto-Register] Rejected: 24시간 내 중복 티켓 존재 "
                    f"(project_id={payload.project_id}, title='{title_pattern[:50]}', existing_id={existing})"
                )
                raise HTTPException(
                    status_code=409,
                    detail=f"동일한 에러 티켓이 24시간 내에 이미 존재합니다 (Ticket #{existing}). 중복 생성이 방지되었습니다."
                )

    # Start background task
    asyncio.create_task(_process_auto_register_background(
        payload.free_text,
        payload.project_id,
        payload.attachment_ids,
        payload.use_ai_analysis,
        payload.recommended_model,
        payload.api_catalogs,
        payload.category,
        payload.data_ownership,
        "system" if payload.request_source == "system" else "user",
    ))

    return {"message": "Ticket registration request accepted. AI is analyzing.", "status": "processing"}


@router.put("/{ticket_id}", response_model=TicketResponse)
async def update_ticket(
    ticket_id: int,
    ticket_data: TicketUpdate,
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(Ticket)
        .options(selectinload(Ticket.project))  # Load project relationship
        .where(Ticket.id == ticket_id)
    )
    ticket = result.scalar_one_or_none()
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    update_data = ticket_data.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(ticket, key, value)

    await db.commit()
    await db.refresh(ticket)
    return ticket


@router.put("/{ticket_id}/acceptance-criteria")
async def update_acceptance_criteria(ticket_id: int, body: AcceptanceCriteriaUpdate,
                                     db: AsyncSession = Depends(get_db)):
    """A person's edit of the ticket's acceptance criteria — kept as `source="user"`, which the
    background writer never overwrites. An empty list clears them (regenerate writes new ones)."""
    ticket = await db.get(Ticket, ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")
    items = acceptance_criteria.clean(body.items, limit=10_000)
    if len(items) > acceptance_criteria.MAX_USER_ITEMS:
        raise HTTPException(status_code=400,
                            detail=f"수용 기준은 {acceptance_criteria.MAX_USER_ITEMS}개까지입니다")
    ticket.acceptance_criteria = acceptance_criteria.payload(items, "user") if items else None
    await db.commit()
    return {"acceptance_criteria": ticket.acceptance_criteria}


@router.post("/{ticket_id}/acceptance-criteria/regenerate")
async def regenerate_acceptance_criteria(ticket_id: int, db: AsyncSession = Depends(get_db)):
    """Write the criteria again from the request (in the background). Refused when a person
    edited them — clear them first (PUT with an empty list) to start over on purpose."""
    ticket = await db.get(Ticket, ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")
    if not ticket.request_text:
        raise HTTPException(status_code=400, detail="원래 요청이 없는 티켓입니다 (시스템이 만든 티켓)")
    if (ticket.acceptance_criteria or {}).get("source") == "user":
        raise HTTPException(status_code=409, detail="직접 수정한 수용 기준이 있습니다 — 비운 뒤 다시 생성하세요")
    if acceptance_criteria.in_flight(ticket_id):
        raise HTTPException(status_code=409, detail="수용 기준을 작성하는 중입니다 — 잠시 뒤 새로고침하세요")
    from app.models import TicketAttachment

    ticket.acceptance_criteria = None
    await db.commit()
    # the ticket's own attachments (a request's attachments sit on the first ticket split from it)
    attachment_ids = [a.id for a in (await db.execute(
        select(TicketAttachment).where(TicketAttachment.ticket_id == ticket_id))).scalars().all()]
    scheduled = acceptance_criteria.schedule([ticket_id], attachment_ids)
    return {"scheduled": bool(scheduled)}


@router.get("/acceptance/summary")
async def acceptance_summary(project_id: Optional[int] = None, days: int = Query(30, ge=1, le=365),
                             db: AsyncSession = Depends(get_db)):
    """요구 충족률 — the acceptance judge's verdicts over the tickets judged in the last `days`
    (acceptance_judge.aggregate). `met_rate` is over decided items: "unclear" is the judge saying
    it cannot tell from the diff, not a miss — it is reported apart (`unclear_rate`)."""
    from app.services import acceptance_judge

    stmt = select(Ticket.acceptance_verdict).where(Ticket.acceptance_verdict.isnot(None))
    if project_id:
        stmt = stmt.where(Ticket.project_id == project_id)
    since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    verdicts = [v for v in (await db.execute(stmt)).scalars().all()
                if isinstance(v, dict) and str(v.get("judged_at") or "") >= since]
    return {"project_id": project_id, "days": days, **acceptance_judge.aggregate(verdicts)}


@router.post("/{ticket_id}/re-register", response_model=TicketResponse)
async def re_register_ticket(ticket_id: int, db: AsyncSession = Depends(get_db)):
    """Re-register a failed or canceled ticket by changing its status back to registered."""
    result = await db.execute(
        select(Ticket)
        .options(selectinload(Ticket.project))  # Load project relationship
        .where(Ticket.id == ticket_id)
    )
    ticket = result.scalar_one_or_none()
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    # Only allow re-registration of failed or canceled tickets
    if ticket.status not in [TicketStatus.FAILED, TicketStatus.CANCELED]:
        raise HTTPException(status_code=400, detail="Re-registration is only available for failed or canceled tickets")

    # Change status to registered and reset retry count (manual re-registration)
    ticket.status = TicketStatus.REGISTERED
    ticket.retry_count = 0  # Reset retry count for manual re-registration
    ticket.failure_reason = None  # Clear failure reason
    ticket.failure_kind = None  # Clear structured failure marker (e.g. no_code_change)
    ticket.fix_verify_attempts = 0  # Human intervention resets the auto fix-verify budget
    await db.commit()
    await db.refresh(ticket)

    # Reset auto-test state when ticket is re-registered
    ticket_executor.reset_auto_test_state()

    # Ticket will be picked up by scheduler in next run
    logger.info(f"Re-registered ticket {ticket.id}, will be picked up by scheduler")

    return ticket


@router.post("/{ticket_id}/stop", response_model=TicketResponse)
async def stop_ticket(ticket_id: int, db: AsyncSession = Depends(get_db)):
    """Stop a processing ticket by killing its AI CLI process."""
    result = await db.execute(
        select(Ticket)
        .options(selectinload(Ticket.project))  # Load project relationship
        .where(Ticket.id == ticket_id)
    )
    ticket = result.scalar_one_or_none()
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    # Only allow stopping processing tickets
    if ticket.status != TicketStatus.PROCESSING:
        raise HTTPException(status_code=400, detail="Only processing tickets can be stopped")

    # Stop the ticket execution
    stopped = await ticket_executor.stop_ticket(ticket_id)

    if not stopped:
        raise HTTPException(status_code=500, detail="Failed to stop the ticket")

    # Refresh ticket to get updated status
    await db.refresh(ticket)
    return ticket


@router.delete("/{ticket_id}")
async def delete_ticket(ticket_id: int, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Ticket).where(Ticket.id == ticket_id))
    ticket = result.scalar_one_or_none()
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    # Prevent deletion of completed or processing tickets
    if ticket.status == TicketStatus.COMPLETED:
        raise HTTPException(status_code=400, detail="Completed tickets cannot be deleted (already pushed)")
    if ticket.status == TicketStatus.PROCESSING:
        raise HTTPException(status_code=400, detail="Processing tickets cannot be deleted. Please stop the ticket first.")

    # Delete AI output files first
    _delete_ai_output_files(ticket_id)

    await db.delete(ticket)
    await db.commit()
    return {"message": "Ticket deleted successfully"}
