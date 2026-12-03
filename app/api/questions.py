import asyncio
import logging
import math
import os
import re
from datetime import timedelta
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import get_db, Project, async_session_maker
from app.models.project_question import (
    ProjectQuestion,
    ProjectQuestionStatus,
    get_kst_now,
)
from app.models.ticket import Ticket
from app.services.claude_service import claude_service
from app.services import rag_retrieval_service
from app.services.isolated_git_service import isolated_git_service
from app.services.question_attachment_storage import (
    MAX_FILES_PER_QUESTION,
    capture_output_files,
    copy_attachments_to_workspace,
    delete_attachments,
    delete_outputs,
    save_upload,
)

# Max tickets to inject as context into a single question
MAX_REFERENCED_TICKETS = 5

# Patterns that likely indicate a ticket reference in the question text.
# Kept permissive because false positives are cheap (we filter by project and cap count)
# while missed references lead to hallucinated answers (the whole bug we are fixing).
_TICKET_REF_PATTERNS = [
    re.compile(r'#\s*(\d+)'),                               # #1661
    re.compile(r'티켓\s*#?\s*(\d+)'),                        # 티켓 1661, 티켓#1661
    re.compile(r'(\d+)\s*번\s*티켓'),                        # 1661번 티켓
    re.compile(r'(\d+)\s*번'),                               # 1661번
    re.compile(r'ticket\s*#?\s*(\d+)', re.IGNORECASE),      # ticket 1661
]

# Catches Korean shorthand like "1661, 1662번" where only the trailing number
# carries the "번" suffix but all numbers in the list are ticket IDs.
_TICKET_REF_LIST_PATTERN = re.compile(r'\d+(?:\s*[,、]\s*\d+)+\s*번')
_TICKET_REF_LIST_NUM = re.compile(r'\d+')


def _extract_ticket_ids(text: str) -> List[int]:
    """Extract ticket IDs referenced in free-form question text.

    Order-preserving, de-duplicated. Used to decide which ticket records to
    attach as context when answering a Q&A question.
    """
    if not text:
        return []
    seen: List[int] = []
    # Expand comma-separated lists first (e.g. "1661, 1662번") so each ID is captured.
    for match in _TICKET_REF_LIST_PATTERN.finditer(text):
        for num in _TICKET_REF_LIST_NUM.findall(match.group(0)):
            try:
                tid = int(num)
            except ValueError:
                continue
            if tid > 0 and tid not in seen:
                seen.append(tid)
    for pattern in _TICKET_REF_PATTERNS:
        for match in pattern.finditer(text):
            try:
                tid = int(match.group(1))
            except (ValueError, IndexError):
                continue
            if tid > 0 and tid not in seen:
                seen.append(tid)
    return seen
from .schemas import (
    ProjectQuestionResponse,
    PaginatedProjectQuestionResponse,
)

router = APIRouter(prefix="/api/questions", tags=["questions"])
logger = logging.getLogger(__name__)

# Strong references to fire-and-forget background tasks. `asyncio.create_task` only
# keeps a *weak* reference in the event loop, so without holding the task here a GC
# cycle can destroy a question mid-flight ("Task was destroyed but it is pending"),
# leaving the row stuck in PROCESSING forever (Question #400). We keep the reference
# until the task finishes, then drop it via the done callback.
_background_tasks: set[asyncio.Task] = set()


async def recover_stuck_questions() -> int:
    """Mark stuck PROCESSING questions as FAILED on startup.

    Question processing runs as a fire-and-forget asyncio task (see `ask_question`),
    so a server restart while a question is mid-flight kills the task with no way to
    resume it — the row stays in PROCESSING forever (and can't even be deleted via the
    UI). Unlike tickets, questions can't simply be re-run on startup (Claude CLI output
    isn't idempotent and there's no executor loop polling for them), so we fail them
    instead and let the user re-ask.
    """
    async with async_session_maker() as db:
        result = await db.execute(
            select(ProjectQuestion).where(
                ProjectQuestion.status == ProjectQuestionStatus.PROCESSING.value
            )
        )
        stuck = result.scalars().all()
        for q in stuck:
            q.status = ProjectQuestionStatus.FAILED.value
            q.failure_reason = "처리 중 서버 재시작으로 백그라운드 작업이 중단되었습니다. 질문을 다시 등록해 주세요."
            logger.warning(
                f"[Question#{q.id}] Reset from PROCESSING to FAILED due to server restart"
            )
        if stuck:
            await db.commit()
            logger.info(f"Recovered {len(stuck)} stuck question(s) on startup")
        return len(stuck)


async def fail_stale_processing_questions(max_age_minutes: int = 60) -> int:
    """Watchdog: fail questions stuck in PROCESSING far beyond any legitimate runtime.

    `recover_stuck_questions` only runs at startup, so it can't catch a background task
    that dies while the server keeps running — e.g. a GC-destroyed task (Question #400),
    which leaves the row PROCESSING forever with no watchdog or timeout to clear it.
    This periodic sweep (scheduled every 15 min) closes that gap: the Claude answer phase
    is hard-capped at 2400s (see the `answer_project_question` watchdog), so a question
    still PROCESSING after `max_age_minutes` (default 60 — comfortably above that cap plus
    clone/RAG overhead) can only be a dead task, and we fail it so the user can re-ask.
    """
    cutoff = get_kst_now() - timedelta(minutes=max_age_minutes)
    async with async_session_maker() as db:
        result = await db.execute(
            select(ProjectQuestion).where(
                ProjectQuestion.status == ProjectQuestionStatus.PROCESSING.value,
                ProjectQuestion.created_time < cutoff,
            )
        )
        stale = result.scalars().all()
        for q in stale:
            q.status = ProjectQuestionStatus.FAILED.value
            q.failure_reason = (
                "처리 중 백그라운드 작업이 중단되었습니다. 질문을 다시 등록해 주세요."
            )
            logger.warning(
                f"[Question#{q.id}] Failed by watchdog — stuck in PROCESSING "
                f">{max_age_minutes}min (background task presumed dead)"
            )
        if stale:
            await db.commit()
            logger.info(
                f"[QuestionWatchdog] Failed {len(stale)} stale processing question(s)"
            )
        return len(stale)


def _to_response(q: ProjectQuestion) -> ProjectQuestionResponse:
    """Convert a ProjectQuestion ORM object to a response schema."""
    return ProjectQuestionResponse(
        id=q.id,
        project_id=q.project_id,
        project_name=q.project.name if q.project else None,
        question_text=q.question_text,
        answer_text=q.answer_text,
        status=q.status,
        failure_reason=q.failure_reason,
        attachments=q.attachments or None,
        output_files=q.output_files or None,
        rag_sources=q.rag_sources or None,
        created_time=q.created_time,
        updated_time=q.updated_time,
    )


@router.get("/", response_model=PaginatedProjectQuestionResponse)
async def list_questions(
    project_id: Optional[int] = Query(None),
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    page: int = 1,
    page_size: int = 20,
    db: AsyncSession = Depends(get_db),
):
    """List project questions with pagination and filters."""
    filters = []
    if project_id:
        filters.append(ProjectQuestion.project_id == project_id)
    if status:
        filters.append(ProjectQuestion.status == status)
    if search:
        search_term = f"%{search}%"
        filters.append(
            or_(
                ProjectQuestion.question_text.ilike(search_term),
                ProjectQuestion.answer_text.ilike(search_term),
            )
        )

    # Count
    count_query = select(func.count(ProjectQuestion.id))
    for f in filters:
        count_query = count_query.where(f)
    total = (await db.execute(count_query)).scalar() or 0

    # Fetch paginated
    data_query = select(ProjectQuestion).order_by(ProjectQuestion.created_time.desc())
    for f in filters:
        data_query = data_query.where(f)
    offset = (page - 1) * page_size
    data_query = data_query.limit(page_size).offset(offset)

    result = await db.execute(data_query)
    questions = result.scalars().all()

    # Eager-load project names
    project_ids = {q.project_id for q in questions}
    project_map = {}
    if project_ids:
        proj_result = await db.execute(
            select(Project).where(Project.id.in_(project_ids))
        )
        for p in proj_result.scalars().all():
            project_map[p.id] = p.name

    total_pages = math.ceil(total / page_size) if total > 0 else 1

    items = []
    for q in questions:
        resp = ProjectQuestionResponse(
            id=q.id,
            project_id=q.project_id,
            project_name=project_map.get(q.project_id),
            question_text=q.question_text,
            answer_text=q.answer_text,
            status=q.status,
            failure_reason=q.failure_reason,
            attachments=q.attachments or None,
        output_files=q.output_files or None,
            created_time=q.created_time,
            updated_time=q.updated_time,
        )
        items.append(resp)

    return PaginatedProjectQuestionResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


@router.get("/{question_id}", response_model=ProjectQuestionResponse)
async def get_question(question_id: int, db: AsyncSession = Depends(get_db)):
    """Get a single question with answer."""
    result = await db.execute(
        select(ProjectQuestion).where(ProjectQuestion.id == question_id)
    )
    q = result.scalar_one_or_none()
    if not q:
        raise HTTPException(status_code=404, detail="Question not found")

    # Load project name
    project_name = None
    if q.project_id:
        proj = await db.execute(select(Project).where(Project.id == q.project_id))
        p = proj.scalar_one_or_none()
        if p:
            project_name = p.name

    return ProjectQuestionResponse(
        id=q.id,
        project_id=q.project_id,
        project_name=project_name,
        question_text=q.question_text,
        answer_text=q.answer_text,
        status=q.status,
        failure_reason=q.failure_reason,
        attachments=q.attachments or None,
        output_files=q.output_files or None,
        rag_sources=q.rag_sources or None,
        created_time=q.created_time,
        updated_time=q.updated_time,
    )


@router.post("/ask", status_code=202)
async def ask_question(
    project_id: int = Form(...),
    question_text: str = Form(...),
    files: List[UploadFile] = File(default=[]),
    db: AsyncSession = Depends(get_db),
):
    """Submit a question with optional image attachments.

    Accepts multipart/form-data so image files can be uploaded alongside
    the question text. Up to MAX_FILES_PER_QUESTION images per request.
    Each image is saved under question_attachments/{question_id}/ and its
    metadata stored on ProjectQuestion.attachments.
    """
    logger.info(
        f"[Question] Received question for project_id={project_id}: "
        f"{question_text[:80]}... (files={len(files or [])})"
    )

    # Validate project exists
    proj_result = await db.execute(
        select(Project).where(Project.id == project_id)
    )
    project = proj_result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not project.is_active:
        raise HTTPException(status_code=400, detail="Project is inactive")

    # Reject obviously over-limit uploads before touching the DB
    non_empty_files = [f for f in (files or []) if f and f.filename]
    if len(non_empty_files) > MAX_FILES_PER_QUESTION:
        raise HTTPException(
            status_code=400,
            detail=f"Too many files (max {MAX_FILES_PER_QUESTION})",
        )

    # Create question record (status=processing immediately)
    question = ProjectQuestion(
        project_id=project_id,
        question_text=question_text,
        status=ProjectQuestionStatus.PROCESSING.value,
    )
    db.add(question)
    await db.commit()
    await db.refresh(question)
    question_id = question.id

    # Save uploaded files (if any) and update the row with metadata
    attachments_meta = []
    for upload in non_empty_files:
        try:
            data = await upload.read()
            meta = save_upload(
                question_id=question_id,
                filename=upload.filename or "upload",
                data=data,
                content_type=upload.content_type,
            )
            attachments_meta.append(meta)
        except ValueError as e:
            # Clean up the question on validation failure so the caller can retry
            await db.delete(question)
            await db.commit()
            delete_attachments(question_id)
            raise HTTPException(status_code=400, detail=str(e))

    if attachments_meta:
        question.attachments = attachments_meta
        await db.commit()
        await db.refresh(question)

    logger.info(
        f"[Question#{question_id}] Created with {len(attachments_meta)} attachment(s), "
        f"starting background processing"
    )

    # Fire background task. Keep a strong reference until it completes so the event
    # loop's weak bookkeeping can't let a GC cycle destroy it mid-flight (Question #400).
    task = asyncio.create_task(_process_question(question_id, project))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)

    return JSONResponse(
        status_code=202,
        content={
            "id": question_id,
            "status": "processing",
            "attachments": attachments_meta,
        },
    )


@router.get("/{question_id}/attachments/{filename}")
async def get_attachment(question_id: int, filename: str):
    """Serve an image attachment for a question (for UI preview/display)."""
    from app.services.question_attachment_storage import ATTACHMENT_ROOT
    safe = os.path.basename(filename)  # prevent path traversal
    path = ATTACHMENT_ROOT / str(question_id) / safe
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="Attachment not found")
    return FileResponse(str(path))


@router.get("/{question_id}/outputs/{filename}")
async def get_output_file(question_id: int, filename: str):
    """Serve an AI-generated output file for download (browser download)."""
    from app.services.question_attachment_storage import OUTPUT_ROOT
    safe = os.path.basename(filename)  # prevent path traversal
    path = OUTPUT_ROOT / str(question_id) / safe
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="Output file not found")
    return FileResponse(
        str(path),
        filename=safe,  # Content-Disposition: attachment → 브라우저 다운로드
        media_type="application/octet-stream",
    )


@router.delete("/{question_id}")
async def delete_question(question_id: int, db: AsyncSession = Depends(get_db)):
    """Delete a question."""
    result = await db.execute(
        select(ProjectQuestion).where(ProjectQuestion.id == question_id)
    )
    q = result.scalar_one_or_none()
    if not q:
        raise HTTPException(status_code=404, detail="Question not found")
    if q.status == ProjectQuestionStatus.PROCESSING.value:
        raise HTTPException(status_code=400, detail="Cannot delete a question that is still processing")

    await db.delete(q)
    await db.commit()
    # Remove attachment + output files after DB row is gone
    delete_attachments(question_id)
    delete_outputs(question_id)
    logger.info(f"[Question#{question_id}] Deleted")
    return {"message": "Question deleted"}


async def _load_referenced_tickets(question_text: str, project: Project) -> List[dict]:
    """Fetch ticket records referenced in the question text.

    Scope: the asked project and its connected project (mobile↔api pair).
    Capped at MAX_REFERENCED_TICKETS. Unknown IDs are silently dropped.
    """
    ticket_ids = _extract_ticket_ids(question_text)
    if not ticket_ids:
        return []
    ticket_ids = ticket_ids[:MAX_REFERENCED_TICKETS]

    allowed_project_ids = {project.id}
    if project.connected_project_id:
        allowed_project_ids.add(project.connected_project_id)

    try:
        async with async_session_maker() as db:
            result = await db.execute(
                select(Ticket).where(
                    Ticket.id.in_(ticket_ids),
                    Ticket.project_id.in_(allowed_project_ids),
                )
            )
            rows = result.scalars().all()
    except Exception as e:
        logger.warning(f"[Question] Failed to load referenced tickets: {e}")
        return []

    by_id = {t.id: t for t in rows}
    ordered = []
    for tid in ticket_ids:
        t = by_id.get(tid)
        if not t:
            continue
        ordered.append({
            "id": t.id,
            "title": t.title,
            "description": t.description,
            "status": t.status.value if t.status else None,
            "category": t.category.value if t.category else None,
            "commit_hash": t.commit_hash,
            "commit_url": t.commit_url,
            "solution": t.solution,
            "failure_reason": t.failure_reason,
            "retry_count": t.retry_count,
            "project_id": t.project_id,
            "created_time": t.created_time.isoformat() if t.created_time else None,
            "updated_time": t.updated_time.isoformat() if t.updated_time else None,
        })
    return ordered


def _build_deployed_db_info(project: Project) -> Optional[dict]:
    """Build read-only connection info for a project's deployed dev database.

    Reuses the dev DB credentials from CDClient.ENV_CONFIG and the per-project
    schema convention (``p{id}_db``). Only returned for web projects that have a
    dev Coolify app provisioned — otherwise the schema may not exist and we fall
    back to source-only analysis.

    NOTE (fast version): these credentials have write access. Claude is
    instructed (in the Q&A prompt) to run SELECT-only queries, but a dedicated
    read-only DB account would be the safer long-term fix.
    """
    if getattr(project, "project_type", None) != "web":
        return None
    if not getattr(project, "dev_coolify_app_uuid", None):
        return None

    from app.services.cd_client_service import CDClient

    dev = CDClient.ENV_CONFIG.get("dev", {})
    host = dev.get("DB_HOST")
    if not host:
        return None
    return {
        "host": host,
        "port": dev.get("DB_PORT", "3306"),
        "user": dev.get("DB_USER", ""),
        "password": dev.get("DB_PASSWORD", ""),
        "database": f"p{project.id}_db",
    }


async def _resolve_deployed_db_info(project: Project) -> Optional[dict]:
    """The deployed-DB info for this mode: Coolify → the dev app's DB (above); local mode → the
    project's local schema through the read-only account (local_app_db.chat_db_access)."""
    from app.services.deploy_mode import coolify_enabled

    from app.services.llm_trace import register_secret

    if coolify_enabled():
        info = _build_deployed_db_info(project)
    else:
        from app.services import local_app_db

        info = await local_app_db.chat_db_access(project)
    if info:
        register_secret(info.get("password"))     # the model may echo it into its answer → trace
    return info


async def _process_question(question_id: int, project: Project):
    """Background task: clone repo, ask Claude, save answer."""
    workspace = None
    try:
        logger.info(f"[Question#{question_id}] Creating isolated workspace for project {project.id} ({project.name})")

        # 1. Create isolated workspace
        workspace = await isolated_git_service.create_isolated_workspace(
            ticket_id=question_id,
            project=project,
        )
        if not workspace or not workspace.working_dir:
            raise RuntimeError("Failed to create isolated workspace")

        working_dir = str(workspace.working_dir)
        logger.info(f"[Question#{question_id}] Workspace created at {working_dir}")

        # 2. Load project structure
        project_structure = isolated_git_service.get_project_structure(working_dir)
        if project_structure:
            logger.info(f"[Question#{question_id}] Loaded project structure ({len(project_structure)} chars)")
        else:
            logger.info(f"[Question#{question_id}] No cached project structure found")

        # 3. Get question text + attachments from DB (fresh read)
        async with async_session_maker() as db:
            result = await db.execute(
                select(ProjectQuestion).where(ProjectQuestion.id == question_id)
            )
            q = result.scalar_one_or_none()
            if not q:
                logger.error(f"[Question#{question_id}] Question record not found in DB")
                return
            question_text = q.question_text
            attachments = q.attachments or []

        # 3b. Copy attachments into the workspace so Claude CLI's Read tool
        # can access them via relative paths
        image_paths = copy_attachments_to_workspace(attachments, working_dir)
        if image_paths:
            logger.info(
                f"[Question#{question_id}] Copied {len(image_paths)} image(s) to workspace: {image_paths}"
            )

        # 3c. Load referenced tickets from the question text.
        # Restricted to the same project (or its connected project) and capped to
        # MAX_REFERENCED_TICKETS. Prevents Claude from guessing why a ticket had
        # a given outcome when we have the actual ticket record in the DB.
        referenced_tickets = await _load_referenced_tickets(question_text, project)
        if referenced_tickets:
            logger.info(
                f"[Question#{question_id}] Loaded {len(referenced_tickets)} referenced "
                f"ticket(s): {[t['id'] for t in referenced_tickets]}"
            )

        # 3d. Build live deployed-DB connection info (dev) so questions about
        # actual runtime data are answered against the real DB instead of the
        # source clone (which has no DB and led to wrong-DB answers).
        deployed_db = await _resolve_deployed_db_info(project)
        if deployed_db:
            logger.info(
                f"[Question#{question_id}] Live dev DB available: "
                f"{deployed_db['host']}/{deployed_db['database']} (read-only)"
            )

        # 3e. RAG 리트리벌 (KB 활성 프로젝트만). 질문과 관련된 지식베이스 자료를 검색해
        # 답변 컨텍스트로 주입하고, 출처는 카드로 영속 표시한다. 비활성/실패 시 ("", []).
        rag_context, rag_sources = await rag_retrieval_service.retrieve_for_context(
            project.id, question_text
        )
        if rag_sources:
            logger.info(
                f"[Question#{question_id}] RAG: {len(rag_sources)}개 출처 주입 "
                f"({[s['origin'] for s in rag_sources]})"
            )

        # 4. Call Claude
        logger.info(f"[Question#{question_id}] Calling Claude CLI...")
        answer_result = await claude_service.answer_project_question(
            question_text=question_text,
            working_directory=working_dir,
            project_structure=project_structure,
            image_paths=image_paths,
            referenced_tickets=referenced_tickets,
            deployed_db=deployed_db,
            rag_context=rag_context,
        )

        # 5. Save result
        async with async_session_maker() as db:
            result = await db.execute(
                select(ProjectQuestion).where(ProjectQuestion.id == question_id)
            )
            q = result.scalar_one_or_none()
            if not q:
                logger.error(f"[Question#{question_id}] Question record disappeared")
                return

            if answer_result.get("success") and answer_result.get("output"):
                q.answer_text = answer_result["output"]
                q.status = ProjectQuestionStatus.COMPLETED.value
                q.rag_sources = rag_sources or None
                # Capture any downloadable files Claude generated in the clone
                # (e.g. a schema export) before the workspace is cleaned up.
                try:
                    outputs = capture_output_files(question_id, working_dir)
                    if outputs:
                        q.output_files = outputs
                except Exception as cap_err:  # noqa: BLE001 — capture failure never blocks the answer
                    logger.warning(f"[Question#{question_id}] output capture failed: {cap_err}")
                logger.info(f"[Question#{question_id}] Completed, answer length={len(q.answer_text)}")
            else:
                error_msg = answer_result.get("error", "Empty response from AI")
                q.status = ProjectQuestionStatus.FAILED.value
                q.failure_reason = error_msg
                logger.error(f"[Question#{question_id}] Failed: {error_msg}")

            await db.commit()

    except Exception as e:
        logger.error(f"[Question#{question_id}] Exception during processing: {e}")
        try:
            async with async_session_maker() as db:
                result = await db.execute(
                    select(ProjectQuestion).where(ProjectQuestion.id == question_id)
                )
                q = result.scalar_one_or_none()
                if q:
                    q.status = ProjectQuestionStatus.FAILED.value
                    q.failure_reason = str(e)
                    await db.commit()
        except Exception as db_err:
            logger.error(f"[Question#{question_id}] Failed to update status after error: {db_err}")
    finally:
        # 6. Cleanup workspace
        if workspace:
            isolated_git_service.cleanup_workspace(workspace)
            logger.info(f"[Question#{question_id}] Workspace cleaned up")
