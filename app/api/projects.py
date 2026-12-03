from typing import List, Optional
import logging
from fastapi import APIRouter, Depends, HTTPException, File, UploadFile, Form
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
import httpx

from app.models import get_db, async_session_maker, Project, ProjectType, Ticket
from app.models.ticket import TicketCategory, TicketStatus
from .schemas import ProjectCreate, ProjectUpdate, ProjectResponse
from app.services.isolated_git_service import isolated_git_service
from app.services.github_service import github_service
from app.services.project_intake_service import spawn_intake
from app.services import ticket_branch

router = APIRouter(prefix="/api/projects", tags=["projects"])
logger = logging.getLogger(__name__)


GUIDE_MODES = ("factory", "repo")


def _valid_guide_mode(value: Optional[str]) -> Optional[str]:
    """`projects.guide_mode`: None/"" → None (factory guides, today's behaviour), else one of
    GUIDE_MODES — an unknown value is a 400, not a silent fallback."""
    v = value.strip().lower() if isinstance(value, str) else ""
    if not v:
        return None
    if v not in GUIDE_MODES:
        raise HTTPException(status_code=400, detail=f"guide_mode must be one of {GUIDE_MODES}")
    return v


@router.get("/", response_model=List[ProjectResponse])
async def get_projects(
    is_active: Optional[bool] = None,
    project_type: Optional[ProjectType] = None,
    db: AsyncSession = Depends(get_db)
):
    """Get all projects, optionally filtered by is_active and project_type"""
    query = select(Project).order_by(Project.id)

    if is_active is not None:
        query = query.where(Project.is_active == is_active)

    if project_type:
        query = query.where(Project.project_type == project_type)

    result = await db.execute(query)
    return result.scalars().all()


def _is_backend(project) -> bool:
    """A project a mobile app can connect to: type api, or the TypeScript SPA + API stack."""
    from app.core import stacks
    return project.project_type == ProjectType.api or getattr(project, "stack", None) == stacks.TS_SPA_API


@router.get("/template-info")
async def get_template_info(stack: Optional[str] = None):
    """Get template repository information for auto-generation (per stack — app/core/stacks.py)"""
    return github_service.get_template_info(stack)


@router.get("/{project_id}", response_model=ProjectResponse)
async def get_project(project_id: int, db: AsyncSession = Depends(get_db)):
    """Get a specific project by ID"""
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


async def _validate_db_source(
    db: AsyncSession,
    db_source_project_id: Optional[int],
    self_id: Optional[int] = None,
) -> Optional[int]:
    """어드민의 'DB 참조 대상' 검증. 0/None → None.
    대상 존재 / 자기참조 금지 / 대상이 또 어드민이면 거부(체인 방지)."""
    if not db_source_project_id:  # None 또는 0 → 해제
        return None
    if self_id is not None and db_source_project_id == self_id:
        raise HTTPException(status_code=400, detail="DB 참조 대상은 자기 자신일 수 없습니다")
    # 체인 방지(양방향): 이 프로젝트가 이미 다른 어드민의 참조 대상이면 어드민으로 만들 수 없다.
    if self_id is not None:
        dependents = await db.execute(
            select(Project.id).where(Project.db_source_project_id == self_id)
        )
        if dependents.first() is not None:
            raise HTTPException(
                status_code=400,
                detail="이 프로젝트는 다른 어드민의 DB 참조 대상이라 어드민으로 만들 수 없습니다 (참조 체인 불가)",
            )
    result = await db.execute(select(Project).where(Project.id == db_source_project_id))
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="DB 참조 대상 프로젝트를 찾을 수 없습니다")
    if target.db_source_project_id:
        raise HTTPException(status_code=400, detail="DB 참조 대상이 이미 어드민 프로젝트입니다 (참조 체인 불가)")
    return db_source_project_id


@router.post("/", response_model=ProjectResponse, status_code=201)
async def create_project(
    name: str = Form(...),
    project_type: ProjectType = Form(...),
    repository_url: str = Form(...),
    repository_branch: Optional[str] = Form(None),
    is_active: bool = Form(True),
    display_order: int = Form(0),
    auto_generate: bool = Form(False),
    db_source_project_id: Optional[int] = Form(None),
    documents: List[UploadFile] = File(None),
    # 새로 만들 때(auto_generate)만: nextjs(웹앱) / ts_spa_api(SPA + API). web_screens=false 면
    # SPA + API 에서 웹 화면을 뺀 API 전용(ts_api, type api) — app/core/stacks.py
    stack: Optional[str] = Form(None),
    web_screens: bool = Form(True),
    # 기존 저장소를 그 스택 그대로 등록(docs/architecture/branch-flow.md): 티켓은 `ticket/{id}`
    # 브랜치 + PR 로 끝나고, 등록 인테이크(스택 감지·빌드·이관 티켓)는 돌지 않는다.
    branch_flow: bool = Form(False),
    guide_mode: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db)
):
    """Create a new project with optional document files"""
    # Check for duplicate name
    result = await db.execute(select(Project).where(Project.name == name))
    if result.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Project with this name already exists")

    # admin: DB 참조 대상 검증 (값 있으면 어드민 프로젝트)
    db_source_project_id = await _validate_db_source(db, db_source_project_id)

    # branch_flow registers an EXISTING repository; auto_generate makes a new one from the
    # factory template — together they would silently drop branch_flow, so refuse the mix
    branch_flow = branch_flow is True   # a direct call passes the Form(...) default object
    if branch_flow and auto_generate:
        raise HTTPException(status_code=400,
                            detail="branch_flow 는 기존 저장소 등록용입니다(auto_generate 와 함께 쓸 수 없음)")
    guide_mode = _valid_guide_mode(guide_mode)

    # Handle auto-generation
    if auto_generate:
        from app.core import stacks
        try:
            type_value, stack = stacks.resolve_creation(project_type, stack, web_screens)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        project_type = ProjectType(type_value)
        # First, create the project to get an ID
        template_info = github_service.get_template_info(stack)
        project = Project(
            name=name,
            project_type=project_type,
            stack=stack,
            repository_url=template_info["repository_url"],
            repository_branch="",  # Will be set after branch creation
            is_active=is_active,
            display_order=display_order,
            db_source_project_id=db_source_project_id
        )
        db.add(project)
        await db.commit()
        await db.refresh(project)

        # Create branch with project ID
        new_branch_name = f"project_{project.id}"
        from app.services.github_service import strip_web_screens
        success, branch_name, error_message = github_service.create_branch_from_template(
            new_branch_name, template_url=template_info["repository_url"],
            prepare=strip_web_screens if stack == stacks.TS_API else None)

        if not success:
            # Rollback: delete the project
            await db.delete(project)
            await db.commit()
            raise HTTPException(status_code=400, detail=f"Branch creation failed: {error_message}")

        # Verify branch was actually created in remote repository
        logger.info(f"Verifying branch {branch_name} exists in remote repository...")
        branch_exists = github_service.verify_branch_exists(
            branch_name=branch_name,
            repository_url=template_info["repository_url"]
        )

        if not branch_exists:
            # Rollback: delete the project
            await db.delete(project)
            await db.commit()
            raise HTTPException(
                status_code=400,
                detail=f"Branch creation verification failed: branch {branch_name} does not exist in the remote repository. Please check GitHub authentication."
            )

        logger.info(f"Branch {branch_name} verified successfully")

        # Update project with the new branch name
        project.repository_branch = branch_name
        await db.commit()
        await db.refresh(project)

        # Add documents to the branch if provided
        if documents and len(documents) > 0:
            logger.info(f"Adding {len(documents)} documents to branch {branch_name}")

            # Prepare documents as (filename, content_bytes) tuples
            document_files = []
            expected_filenames = []
            for doc in documents:
                content = await doc.read()
                document_files.append((doc.filename, content))
                expected_filenames.append(doc.filename)

            # Add documents to branch
            success, error_message = github_service.add_documents_to_branch(
                branch_name=branch_name,
                documents=document_files,
                repository_url=template_info["repository_url"]
            )

            if not success:
                logger.error(f"Failed to add documents to branch: {error_message}")
                # Rollback: delete the project
                await db.delete(project)
                await db.commit()
                raise HTTPException(
                    status_code=400,
                    detail=f"Document upload failed: {error_message}"
                )

            logger.info(f"Successfully added {len(documents)} documents to branch {branch_name}")

            # Verify documents were actually uploaded
            logger.info(f"Verifying {len(expected_filenames)} documents in branch {branch_name}...")
            verify_success, verify_error = github_service.verify_documents_uploaded(
                branch_name=branch_name,
                expected_filenames=expected_filenames,
                repository_url=template_info["repository_url"]
            )

            if not verify_success:
                logger.error(f"Document verification failed: {verify_error}")
                # Rollback: delete the project
                await db.delete(project)
                await db.commit()
                raise HTTPException(
                    status_code=400,
                    detail=f"Document upload verification failed: {verify_error}"
                )

            logger.info(f"All documents verified successfully in branch {branch_name}")

            # Create auto-ticket after documents are verified
            try:
                logger.info(f"Creating auto-ticket for project {project.id} (model: opus)")
                async with httpx.AsyncClient() as client:
                    ticket_response = await client.post(
                        "http://localhost:8888/api/tickets/auto-register",
                        json={
                            "project_id": project.id,
                            "free_text": "documents 디렉토리의 개발 문서(API 명세, ERD, 스펙문서, 와이어프레임)를 참고해서 모든 기능을 구현해줘"
                            + (" — 이 프로젝트는 화면이 없는 API 전용이다. 와이어프레임·디자인은 API 가 "
                               "제공해야 할 데이터를 파악하는 참고로만 쓰고 화면은 만들지 말 것."
                               if stack in stacks.API_ONLY else ""),
                            "recommended_model": "opus",  # Document-based project setup always uses opus
                            # this free_text is ours, not the person's — the requirement is the documents
                            "request_source": "system",
                        },
                        timeout=10.0
                    )

                if ticket_response.status_code == 200:
                    logger.info(f"Auto-ticket created successfully for project {project.id}")
                else:
                    logger.error(f"Failed to create auto-ticket: {ticket_response.text}")

            except Exception as e:
                logger.error(f"Error creating auto-ticket: {str(e)}")
                # Don't fail project creation if ticket creation fails

        logger.info(f"Created project with auto-generated branch: {project.name} (ID: {project.id}, Branch: {branch_name})")
        return project

    # Normal project creation (manual input)
    # Validate branch if provided
    if repository_branch:
        is_valid, message = isolated_git_service.validate_branch(
            repository_url,
            repository_branch
        )
        if not is_valid:
            raise HTTPException(status_code=400, detail=message)

    # Create project
    project = Project(
        name=name,
        project_type=project_type,
        repository_url=repository_url,
        repository_branch=repository_branch,
        is_active=is_active,
        display_order=display_order,
        db_source_project_id=db_source_project_id,
        branch_flow=branch_flow,
        # an existing repository registered as is follows its own rules unless told otherwise
        guide_mode=guide_mode or ("repo" if branch_flow else None),
    )
    db.add(project)
    await db.commit()
    await db.refresh(project)

    logger.info(f"Created project: {project.name} (ID: {project.id})")

    # Manual project creation: run registration intake in background
    # (스택 감지 → Next.js면 빌드 검사 후 dev 자동 배포, 아니면 사유 기록)
    # 브랜치 흐름 프로젝트는 제외 — 저장소가 자기 CI·배포를 갖고 있고, 이관 티켓을 만들면 안 된다.
    if project.project_type.value == "web" and project.repository_branch and not project.branch_flow:
        spawn_intake(project.id, project.repository_url, project.repository_branch)

    return project


@router.post("/{project_id}/intake")
async def rerun_intake(project_id: int, db: AsyncSession = Depends(get_db)):
    """등록 인테이크 재실행 (수동 재검사).

    등록 시 인테이크는 clone/설치/빌드가 실패하면 사유만 남기고 끝난다. 저장소를
    고친 뒤 다시 돌릴 수단이 없으면 티켓을 만들지 않는 한 배포로 갈 길이 없으므로
    수동 트리거를 둔다.
    """
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if project.project_type.value != "web":
        raise HTTPException(status_code=400, detail="web 프로젝트만 인테이크 대상입니다")
    if not project.repository_branch:
        raise HTTPException(status_code=400, detail="브랜치가 지정되지 않았습니다")

    spawn_intake(project.id, project.repository_url, project.repository_branch)
    return {"started": True, "project_id": project.id}


@router.post("/{project_id}/migration-ticket")
async def create_migration_ticket_manually(project_id: int, db: AsyncSession = Depends(get_db)):
    """Next.js 이관 티켓 수동 생성.

    자동 생성은 검증된 스택(현재 python)에만 걸린다. java/php 등 아직 자동화하지 않은 스택,
    또는 규모 가드에 걸린 저장소를 사람이 판단해 진행시키는 탈출구다. 중복 방지는 유지된다.

    저장소를 얕게 clone해 스택을 다시 감지한다 — 인테이크 때와 저장소가 달라졌을 수 있고,
    티켓 설명에 넣을 파일 인벤토리도 실제 내용에서 뽑아야 하기 때문이다.
    """
    import shutil
    import tempfile

    from app.services import stack_detector
    from app.services.migration_ticket_service import create_migration_ticket
    from app.services.project_intake_service import CLONE_TIMEOUT, _run

    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not project.repository_branch:
        raise HTTPException(status_code=400, detail="브랜치가 지정되지 않았습니다")

    temp_dir = tempfile.mkdtemp(prefix=f"migrate_p{project_id}_")
    try:
        rc, out = await _run(
            ["git", "clone", "--depth", "1", "-b", project.repository_branch,
             project.repository_url, temp_dir],
            cwd=None, timeout=CLONE_TIMEOUT,
        )
        if rc != 0:
            raise HTTPException(status_code=400, detail=f"저장소 clone 실패: {out.strip()[-300:]}")

        stack = stack_detector.detect_stack(temp_dir)
        if stack == stack_detector.STACK_NEXTJS:
            raise HTTPException(status_code=400, detail="이미 Next.js 프로젝트입니다 (이관 불필요)")

        ticket_id, why = await create_migration_ticket(project_id, temp_dir, stack, force=True)
        return {"created": ticket_id is not None, "ticket_id": ticket_id,
                "stack": stack, "message": why}
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@router.put("/{project_id}", response_model=ProjectResponse)
async def update_project(
    project_id: int,
    project_data: ProjectUpdate,
    db: AsyncSession = Depends(get_db)
):
    """Update an existing project"""
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    # Check for duplicate name (excluding current project)
    if project_data.name and project_data.name != project.name:
        result = await db.execute(
            select(Project).where(Project.name == project_data.name, Project.id != project_id)
        )
        if result.scalar_one_or_none():
            raise HTTPException(status_code=409, detail="Project with this name already exists")

    # Validate branch if changed
    if project_data.repository_branch and project_data.repository_branch != project.repository_branch:
        repo_url = project_data.repository_url if project_data.repository_url else project.repository_url
        is_valid, message = isolated_git_service.validate_branch(repo_url, project_data.repository_branch)
        if not is_valid:
            raise HTTPException(status_code=400, detail=message)

    # Validate connected_project_id
    if project_data.connected_project_id is not None:
        # backend projects (api, or a TypeScript SPA + API) cannot modify their connected_project_id
        if _is_backend(project):
            raise HTTPException(
                status_code=400,
                detail="API projects cannot directly modify their connected project. Please connect from the mobile project."
            )

        # If connecting to a project, validate it exists and is an API project
        if project_data.connected_project_id > 0:
            connected_result = await db.execute(
                select(Project).where(Project.id == project_data.connected_project_id)
            )
            connected_project = connected_result.scalar_one_or_none()
            if not connected_project:
                raise HTTPException(status_code=404, detail="Connected project not found")

            # Validate: mobile connects to a backend — an API project, or a TypeScript SPA + API
            # whose api/ serves the app too (app/core/stacks.py); a backend connects to mobile
            if project.project_type == ProjectType.mobile and not _is_backend(connected_project):
                raise HTTPException(status_code=400,
                                    detail="Mobile projects can only connect to API (or SPA + API) projects")

    # Update fields
    if project_data.name is not None:
        project.name = project_data.name
    if project_data.project_type is not None:
        project.project_type = project_data.project_type
    if project_data.repository_url is not None:
        project.repository_url = project_data.repository_url
    if project_data.repository_branch is not None:
        project.repository_branch = project_data.repository_branch
    if project_data.connected_project_id is not None:
        old_connected_id = project.connected_project_id
        project.connected_project_id = project_data.connected_project_id if project_data.connected_project_id > 0 else None

        # Update bidirectional relationship
        if old_connected_id:
            # Remove old connection
            old_connected_result = await db.execute(
                select(Project).where(Project.id == old_connected_id)
            )
            old_connected_project = old_connected_result.scalar_one_or_none()
            if old_connected_project and old_connected_project.connected_project_id == project_id:
                old_connected_project.connected_project_id = None

        if project.connected_project_id:
            # Set new connection (bidirectional)
            new_connected_result = await db.execute(
                select(Project).where(Project.id == project.connected_project_id)
            )
            new_connected_project = new_connected_result.scalar_one_or_none()
            if new_connected_project:
                new_connected_project.connected_project_id = project_id

    # admin: DB 참조 대상 (단방향 — connected와 달리 양방향 링크 없음)
    source_changed = False
    if project_data.db_source_project_id is not None:
        old_source = project.db_source_project_id
        project.db_source_project_id = await _validate_db_source(
            db, project_data.db_source_project_id, self_id=project_id
        )
        source_changed = (old_source or None) != (project.db_source_project_id or None)

    if project_data.is_active is not None:
        project.is_active = project_data.is_active
    if project_data.display_order is not None:
        project.display_order = project_data.display_order
    if project_data.spec_autoupdate_enabled is not None:
        project.spec_autoupdate_enabled = project_data.spec_autoupdate_enabled
    if project_data.prod_health_alert_enabled is not None:
        project.prod_health_alert_enabled = project_data.prod_health_alert_enabled
    if project_data.pr_rules is not None:
        try:
            project.pr_rules = ticket_branch.validate_pr_rules(project_data.pr_rules)   # {} clears it
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    if project_data.guide_mode is not None:
        project.guide_mode = _valid_guide_mode(project_data.guide_mode)   # "" clears it
    if project_data.merge_policy is not None:
        mp = project_data.merge_policy.strip().lower()
        if mp not in ("", "factory", "external"):
            raise HTTPException(status_code=400, detail="merge_policy must be factory, external or empty")
        project.merge_policy = mp or None
    if project_data.codex_routing is not None:
        cr = project_data.codex_routing.strip().lower()
        if cr not in ("", "off", "heavy", "all"):
            raise HTTPException(status_code=400, detail="codex_routing must be off, heavy, all or empty")
        project.codex_routing = cr or None
    if project_data.prod_workflow is not None:
        project.prod_workflow = project_data.prod_workflow.strip() or None
    if project_data.deploy_workflows is not None:
        project.deploy_workflows = [w.strip() for w in project_data.deploy_workflows if w.strip()] or None
    if project_data.required_checks is not None:
        project.required_checks = [c.strip() for c in project_data.required_checks if c.strip()] or None
    if project_data.branch_flow is not None:
        # turning it on behaves like creating with it: the repository's rules, unless a mode was
        # given or is already set
        if project_data.branch_flow and not project.branch_flow and project_data.guide_mode is None \
                and not project.guide_mode:
            project.guide_mode = "repo"
        project.branch_flow = project_data.branch_flow

    await db.commit()
    await db.refresh(project)

    if source_changed:
        # 로컬 모드: 대화하기 읽기 계정이 옛 부모 DB 의 SELECT 를 다음 사용 때까지 쥐고 있지 않게
        # 지금 지운다(다음 사용 때 새 부모 권한으로 다시 만들어진다).
        from app.services import local_app_db
        await local_app_db.drop_project_reader(project_id, forget_password=False)

    logger.info(f"Updated project: {project.name} (ID: {project.id})")
    return project


# Rows a deleted project's delete takes with it besides tickets / CI / deployments (see step 5c)
PROJECT_OWNED_CONFIG_TABLES = (
    "project_api_keys",
    "ps_project_settings", "ps_mail_accounts", "ps_oauth_clients", "ps_payment_accounts",
    "ps_storage_accounts", "ps_products", "ps_batch_runs", "ps_batch_jobs",
)


# (sql, what) — identifiers of external resources a project's platform rows point at (no secrets)
_EXTERNAL_RESOURCE_QUERIES = (
    ("SELECT environment, provider, bucket, region, iam_user FROM ps_storage_accounts "
     "WHERE project_id = :project_id AND (bucket IS NOT NULL OR iam_user IS NOT NULL)",
     "storage bucket / IAM user (environment, provider, bucket, region, iam_user)"),
    ("SELECT environment, job, schedule_name FROM ps_batch_jobs "
     "WHERE project_id = :project_id AND schedule_name IS NOT NULL",
     "batch schedule (environment, job, schedule_name)"),
)


@router.delete("/{project_id}", status_code=204)
async def delete_project(project_id: int, db: AsyncSession = Depends(get_db)):
    """
    Hard-delete a project and all related data:
    1. Related tickets from database
    2. Related ticket relationships
    """
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    project_name = project.name

    # admin: 이 프로젝트를 DB 참조 대상으로 삼는 어드민이 있으면 dangling(어드민이 사라진
    # 스키마를 가리킴) 방지 위해 삭제를 차단한다. 먼저 해당 어드민의 참조를 해제해야 함.
    dep_result = await db.execute(
        select(Project.id).where(Project.db_source_project_id == project_id)
    )
    dependent_ids = [row[0] for row in dep_result.all()]
    if dependent_ids:
        raise HTTPException(
            status_code=409,
            detail=f"이 프로젝트를 DB 참조 대상으로 삼는 어드민 프로젝트가 있어 삭제할 수 없습니다: {dependent_ids}. 먼저 해당 어드민의 'DB 참조 대상'을 해제하세요.",
        )

    # The same lock a deploy holds (local_deploy_service.project_lifecycle_lock): without it a
    # deploy that began right after step 0's check brought the app — and its DB — back for a
    # project that no longer exists (review). Never waits.
    from app.services.local_deploy_service import project_lifecycle_lock
    async with project_lifecycle_lock(project_id) as held:
        if not held:
            raise HTTPException(
                status_code=409,
                detail="이 프로젝트의 배포가 진행 중이라 삭제하지 않았습니다. 배포가 끝난 뒤 다시 시도하세요.")
        return await _delete_project_locked(project, project_id, project_name, db)


async def _delete_project_locked(project, project_id: int, project_name: str, db: AsyncSession):
    # 0. Local mode: its running app goes first — it holds the port and talks to the DB dropped
    #    below. Any instance on this host can stop it by its row (local_deploy_service.py).
    #    🔴 If it has one and it will not stop (a deploy still running, another host's, a docker
    #    error), the delete is REFUSED: going on would drop the DB under a live app and leave its
    #    port-holding row behind — and the startup sweep only takes rows whose app is dead (review).
    from app.services.deploy_mode import coolify_enabled, disabled_reason
    if not coolify_enabled():
        from app.services.local_deploy_service import local_deploy_service
        if await local_deploy_service._get_row(project_id) and not await local_deploy_service.stop(project_id):
            raise HTTPException(
                status_code=409,
                detail="이 프로젝트의 로컬 배포를 내리지 못해 삭제하지 않았습니다(배포 진행 중이거나 다른 호스트의 배포). "
                       "배포가 끝난 뒤 다시 시도하세요.")

    # 1. Cleanup Coolify dev app + dev DB schema
    try:
        if not coolify_enabled():
            # No dev app exists on the Coolify side in local mode; the except below
            # already treats cleanup failures as non-fatal, so surface it the same way.
            raise LookupError(disabled_reason())
        from app.services.coolify_service import coolify_service
        from app.services.cd_client_service import CDClient, _deploying_dev_projects

        _deploying_dev_projects.discard(project_id)
        dev_app = await coolify_service.find_dev_app_by_project_id(project_id)
        if dev_app:
            await coolify_service.delete_application(dev_app["uuid"])
            logger.info(f"Deleted dev Coolify app for project {project_id}")

        # Drop dev DB schema
        dev_config = CDClient.ENV_CONFIG["dev"]
        try:
            import aiomysql
            conn = await aiomysql.connect(
                host=dev_config["DB_HOST"],
                port=int(dev_config["DB_PORT"]),
                user=dev_config["DB_USER"],
                password=dev_config["DB_PASSWORD"],
            )
            async with conn.cursor() as cur:
                await cur.execute(f"DROP DATABASE IF EXISTS `p{project_id}_db`")
            conn.close()
            logger.info(f"Dropped dev DB schema p{project_id}_db")
        except Exception as e:
            logger.warning(f"Dev DB drop failed for project {project_id}: {e}")
    except Exception as e:
        logger.warning(f"Dev cleanup failed for project {project_id}: {e}")

    # 2. Cleanup Coolify prod app + Lightsail instance + DNS
    try:
        from app.services.coolify_service import coolify_service
        from app.services.lightsail_service import lightsail_service
        from app.services.cd_client_service import _deploying_prod_projects

        _deploying_prod_projects.discard(project_id)
        prod_app = await coolify_service.find_app_by_project_id(project_id)
        if prod_app:
            await coolify_service.delete_application(prod_app["uuid"])
            logger.info(f"Deleted prod Coolify app for project {project_id}")

            # Delete Coolify server
            import asyncio as aio
            await aio.sleep(5)
            servers = await coolify_service.list_servers()
            server_name = f"jang2su-app-p{project_id}"
            for s in servers:
                if isinstance(s, dict) and s.get("name") == server_name:
                    try:
                        await coolify_service._request("DELETE", f"/servers/{s['uuid']}")
                        logger.info(f"Deleted Coolify server {server_name}")
                    except Exception:
                        pass
                    break

            # Delete Lightsail instance
            await lightsail_service.delete_instance(project_id)

            # Delete DNS record
            from app.services.spec_gen_service import korean_to_english_name
            subdomain = korean_to_english_name(project_name).replace("_", "-")
            await lightsail_service.delete_dns_record(subdomain)
    except Exception as e:
        logger.warning(f"Prod cleanup failed for project {project_id}: {e}")

    # 3. Find all tickets for this project and delete them
    tickets_result = await db.execute(select(Ticket).where(Ticket.project_id == project_id))
    tickets = tickets_result.scalars().all()
    for ticket in tickets:
        await db.delete(ticket)

    # 4. Delete proxy_subdomain_mapping entry if exists
    await db.execute(
        text("DELETE FROM proxy_subdomain_mapping WHERE project_id = :project_id"),
        {"project_id": project_id}
    )

    # 5. Delete deploy cache
    from app.models.coolify_deploy_cache import CoolifyDeployCache
    from sqlalchemy import delete as sa_delete
    await db.execute(
        sa_delete(CoolifyDeployCache).where(CoolifyDeployCache.project_id == project_id)
    )

    # 5b. Its CI requests (a PENDING one would be picked up for a project that no longer exists),
    #     their results, and its deployment records — measured 2026-10-09: all left behind
    await db.execute(
        text("DELETE FROM ci_test_results WHERE request_id IN "
             "(SELECT id FROM ci_test_request WHERE project_id = :project_id)"),
        {"project_id": project_id})
    await db.execute(text("DELETE FROM ci_test_request WHERE project_id = :project_id"), {"project_id": project_id})
    await db.execute(text("DELETE FROM deployments WHERE project_id = :project_id"), {"project_id": project_id})

    # 5c. Its credentials and platform-service config: external API keys (project_api_keys) and the
    #     platform services' settings / accounts / OAuth clients / payment & storage accounts /
    #     products / batch jobs and runs — secrets that otherwise outlived the project (measured
    #     2026-10-09: 25 settings rows and an API key of deleted projects). ps_audit_logs stays:
    #     an audit trail, like the llm_calls ledger.
    #     External resources those rows describe (an S3 bucket + IAM user, an EventBridge schedule)
    #     are NOT torn down here — no deprovisioning runs on delete — so their identifiers are
    #     logged first: the rows were the last record a person could clean them up from (review).
    #     Identifiers only, never keys or secrets.
    for sql, what in _EXTERNAL_RESOURCE_QUERIES:
        try:
            rows = (await db.execute(text(sql), {"project_id": project_id})).all()
        except Exception as e:  # noqa: BLE001 — a log line must not block the delete
            logger.warning(f"Project {project_id}: could not list its {what} before deleting: {e}")
            continue
        for row in rows:
            logger.warning(f"Project {project_id} deleted — its {what} may still exist and needs manual cleanup: "
                           f"{tuple(row)}")
    for table in PROJECT_OWNED_CONFIG_TABLES:
        await db.execute(text(f"DELETE FROM {table} WHERE project_id = :project_id"), {"project_id": project_id})

    # 6. Delete project
    await db.delete(project)
    await db.commit()

    # 7. Local mode: the project's read-only chat DB user and its dev schema go too (no-op in
    #    Coolify mode — step 1 dropped the schema on the dev RDS there)
    from app.services import local_app_db
    await local_app_db.drop_project_reader(project_id)
    await local_app_db.drop_project_db(project_id)
    # its Flutter CI caches (per-project host dirs — flutter_host_ci.cache_dirs) — not from under a
    # running build: unlike `docker volume rm`, rmtree does not refuse a dir in use (review)
    from app.services import flutter_host_ci
    async with flutter_host_ci.flutter_cache_lock(project_id) as held:
        if held:
            await flutter_host_ci.remove_flutter_caches(project_id)
        else:
            logger.warning(f"Project {project_id}: Flutter CI caches left in place — a CI run is using them "
                           f"({flutter_host_ci.CACHE_ROOT / f'p{project_id}'})")

    logger.info(f"Deleted project: {project_name} (ID: {project_id}) with {len(tickets)} tickets and all deploy resources")
    return None


@router.post("/{project_id}/ci-cache/reset")
async def reset_ci_cache(project_id: int):
    """Empty the project's Flutter CI caches (pub + Gradle dirs on the host, flutter_host_ci.cache_dirs):
    a build killed mid-write can leave a corrupt Gradle cache, and a model-written build can plant
    files there that outlive its commit — every later build then fails or runs them (review).
    Refused while a CI run of the project holds the cache."""
    from app.services import flutter_host_ci
    async with flutter_host_ci.flutter_cache_lock(project_id) as held:
        if not held:
            raise HTTPException(status_code=409, detail="이 프로젝트의 CI 가 캐시를 쓰는 중입니다. 끝난 뒤 다시 시도하세요.")
        if not await flutter_host_ci.remove_flutter_caches(project_id):
            raise HTTPException(status_code=500, detail="캐시를 지우지 못했습니다(로그 참고).")
    return {"reset": True, "dirs": [str(d) for d in flutter_host_ci.cache_dirs(project_id).values()]}


@router.post("/validate-branch")
async def validate_branch(repo_url: str, branch: str):
    """Validate if a branch exists in a repository"""
    is_valid, message = isolated_git_service.validate_branch(repo_url, branch)
    return {"is_valid": is_valid, "message": message}


@router.post("/list-branches")
async def list_branches(request: dict):
    """List all branches in a repository"""
    repo_url = request.get("repo_url")
    if not repo_url:
        raise HTTPException(status_code=400, detail="repo_url is required")

    success, branches, error_message = isolated_git_service.list_branches(repo_url)
    if success:
        return {"success": True, "branches": branches}
    else:
        raise HTTPException(status_code=400, detail=error_message)
