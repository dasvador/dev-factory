import logging
import asyncio
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from app.api import (
    tickets_router, admin_router, integrations_router, projects_router,
    attachments_router, questions_router, project_spec_router, spec_gen_router, design_router,
    ci_router, deploy_router, builds_router, api_catalog_router,
    health_router, project_settings_router, auth_router, conversations_router,
    rag_router, db_migration_router, docs_router, eval_acceptance_router,
)
from app.core import workspace_paths
from app.models import init_db
from app.services.scheduler import setup_scheduler, start_scheduler, stop_scheduler, get_scheduler_status, update_executor_interval, apply_initial_lock_state
from app.services.settings_service import settings_service
from app.services.ticket_executor import ticket_executor
from app.services.isolated_git_service import isolated_git_service
from app.services.file_storage_service import file_storage_service
from app.services.claude_service import claude_service
from app.services.ci_worker_service import ci_worker
from app.core.config import settings
from app.core.logging import setup_logging

# Logger will be initialized in lifespan
logger = logging.getLogger(__name__)

# Server start time (set during lifespan startup)
_server_start_time: float = 0.0


def get_server_start_time() -> float:
    return _server_start_time


def _role_name() -> str:
    from app.services.instance_role import instance_role
    return instance_role()


async def _recover_host_wide_state():
    """Startup recovery for state shared by every process on this host / in this DB that
    no claim protects: fire-and-forget rows, every leftover clone, browser processes.
    Only the host owner (scheduler / all role) runs it — a `worker`, now launched and
    retired routinely by the autoscaler, would otherwise pkill the scheduler's Playwright,
    fail questions/specs/RAG the scheduler is serving and sweep its siblings' clones."""
    # Questions run as fire-and-forget tasks with no executor loop, so a restart
    # leaves stuck PROCESSING rows that can never recover — fail them on startup.
    from app.api.questions import recover_stuck_questions
    await recover_stuck_questions()
    # Project spec generation is fire-and-forget too — fail rows stranded in
    # GENERATING by a restart so they don't hang forever.
    from app.services.project_spec_service import recover_stuck_specs
    await recover_stuck_specs()
    # RAG ingest is fire-and-forget too — a restart mid-ingest leaves sources stuck
    # at 'pending' forever. Mark orphaned pending/processing sources as failed.
    from app.services import rag_ingest_service
    await rag_ingest_service.recover_stuck_sources()
    # RAG 검색 인덱스(Chroma)를 백그라운드로 맞춰 둔다 — 첫 사용자 검색이 적재를 떠안지 않게.
    from app.services import rag_vector_index
    rag_vector_index.start_warm_up()
    # Design generation is a fire-and-forget background task tracked by a file
    # marker (.design_requesting), not the DB — a restart mid-generation orphans
    # the marker and the UI shows "생성 중" forever. Convert orphaned markers to failed.
    from app.api.spec_gen import recover_stuck_designs
    recovered_designs = recover_stuck_designs()
    if recovered_designs:
        logger.info(f"Recovered {recovered_designs} orphaned design generation(s)")
    # Clean up any leftover isolated workspaces from previous run — EXCEPT any ticket a
    # live claim says somebody is working in. On one machine that set is empty (we just
    # started); with a sibling instance on the same host it is the difference between
    # "sweep leftovers" and "delete a running ticket's clone" (app/services/ticket_claim.py).
    from app.services import ticket_claim as _claim
    from app.models import async_session_maker as _session_maker
    async with _session_maker() as _db:
        _live = await _claim.live_claimed_ticket_ids(_db)
    if _live:
        logger.info("Startup workspace sweep skips %d ticket(s) with a live claim: %s",
                    len(_live), sorted(_live))
    cleaned = isolated_git_service.cleanup_all_workspaces(skip_ticket_ids=_live)
    if cleaned > 0:
        logger.info(f"Cleaned up {cleaned} leftover isolated workspaces")
    # ...and anything a pre-move process left inside the repo itself.
    isolated_git_service.cleanup_legacy_workspaces()
    # Local deployment rows whose process is gone (crash, reboot, kill).
    try:
        from app.services.local_deploy_service import local_deploy_service
        await local_deploy_service.reconcile()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Local deployment reconcile skipped: {e}")
    # Promoted stack lessons (lessons 3c): mirror app/lessons_promoted/stack_lessons.json into the
    # lessons table — this is where a merged promotion PR (or its revert) takes effect. One writer.
    from app.services.lesson_promote import sync_on_startup
    await sync_on_startup()
    # Browser test: cleanup orphans and reset interrupted tests
    from app.services.browser_test_service import browser_test_service
    browser_test_service.cleanup_orphan_processes()
    # ...and the Playwright artifacts a pre-move process dropped in the repo root.
    browser_test_service.cleanup_legacy_artifacts()
    # ...and this-run artifact dirs whose `finally` never ran because a restart
    # landed mid-test. They live in the temp root (tmpfs on alpha), so nothing
    # else collects them.
    browser_test_service.cleanup_orphan_artifact_dirs()
    # 보존해 둔 실패·버그신고 판의 산출물은 TTL/개수로만 줄어든다. 보존이 한동안
    # 없으면 그 정리도 안 돌므로(정리는 보존 직후에 붙어 있다) 기동 때 한 번 돈다.
    browser_test_service.prune_retained_artifacts()
    await browser_test_service.reset_interrupted_tests()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    global _server_start_time
    _server_start_time = time.time()
    setup_logging()
    logger.info("Starting Dev Factory...")
    # Working clones live outside the repo so the Claude CLI doesn't load the factory's
    # own CLAUDE.md as ancestor memory into every phase (app/core/workspace_paths.py).
    # Logged at startup because a misconfigured FACTORY_WORKSPACES_ROOT is otherwise
    # invisible until a ticket mysteriously overflows its context window.
    workspace_paths.ensure_workspace_dirs()
    logger.info(f"Workspaces root: {workspace_paths.WORKSPACES_ROOT}")
    # who pays for model calls — the subscription (default) or an API key (app/core/claude_auth.py)
    from app.core import claude_auth
    logger.info("Model auth: %s", claude_auth.auth_mode())
    for _problem in claude_auth.problems():
        logger.warning("Model auth: %s", _problem)
    _ancestor_memory = workspace_paths.ancestor_memory_files()
    if _ancestor_memory:
        logger.warning(
            "Workspaces root %s sits under %s — every CLI phase will load it as memory "
            "(measured: ~27K extra tokens per call). Set FACTORY_WORKSPACES_ROOT outside it.",
            workspace_paths.WORKSPACES_ROOT, ", ".join(str(p) for p in _ancestor_memory),
        )
    # 파이프라인 자식 프로세스의 임시물 스윕. 일일 크론(03:15 KST)이 본체이고 이건
    # 그 크론이 **한 번도 안 도는 경우**를 메운다 — 그 시각 근처에서 재시작이 반복되면
    # 크론만으로는 영영 발화하지 않는다. 형제 정리(`cleanup_all_workspaces`)가
    # startup·shutdown 양쪽에 붙어 있는 것과 같은 이유다.
    _tmp_swept = workspace_paths.cleanup_stale_subprocess_tmp()
    if _tmp_swept:
        logger.info(f"[Cleanup] Removed {_tmp_swept} stale subprocess temp entries at startup")
    # Host-wide recovery belongs to the instance that owns the singleton jobs (see
    # _recover_host_wide_state).
    from app.services.instance_role import runs_singleton_jobs as _owns_host
    _host_owner = _owns_host()
    # The prompt-only cwd is shared by every prompt-in/text-out phase and is only useful
    # empty — anything left there becomes ambient context for all of them. Other processes
    # use it too, so only the host owner empties it.
    _swept = workspace_paths.reset_prompt_only_dir() if _host_owner else 0
    if _swept:
        logger.warning(
            "Removed %d leftover entr%s from %s — a prompt-only phase is writing files "
            "into its cwd; find out which",
            _swept, "y" if _swept == 1 else "ies", workspace_paths.PROMPT_ONLY_CWD,
        )
    await init_db()
    # Local mode: the "dev" DB is the factory's own MySQL, reached as a least-privilege app
    # user — before anything reads CDClient.ENV_CONFIG["dev"] (app/services/local_app_db.py).
    try:
        from app.services import local_app_db
        await local_app_db.setup()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Local app DB setup failed: {e}")
    # Auto-migrate: sync model definitions to DB (adds missing columns/tables safely)
    try:
        from app.services.evolution_guardian import evolution_guardian
        ok, msg = await evolution_guardian.run_auto_migration()
        if ok:
            logger.info(f"Auto-migration: {msg}")
        else:
            logger.warning(f"Auto-migration failed: {msg}")
    except Exception as e:
        logger.warning(f"Auto-migration skipped: {e}")
    # Initialize file-based storage (ensures data directory and default files exist)
    file_storage_service.load_settings()
    file_storage_service.load_locks()
    logger.info("File-based storage initialized")
    # Load settings from file and apply to runtime
    await settings_service.load_settings_from_db()
    await ticket_executor.recover_stuck_tickets()
    # Sandbox containers a killed docker client left behind (FACTORY_SANDBOX_MODE=docker only).
    # Scoped to THIS worker's label, so every role does its own.
    from app.services import sandbox_runner
    reaped = await sandbox_runner.reap_all()
    if reaped:
        logger.info(f"Reaped {reaped} leftover sandbox container(s)")
    # CI containers a dead factory process left running — every role, before `ci_worker.start()`
    # hands this instance's own TESTING rows back to PENDING without waiting for the lease: a
    # worker restarted under the same FACTORY_WORKER_ID would otherwise re-run the commit next to
    # its old container (review). Only a DEAD owner's are removed (ci_sandbox.sweep_orphans).
    from app.services import ci_sandbox, host_ci_steps
    await ci_sandbox.sweep_orphans()
    # likewise the host CI steps (Flutter) of a dead factory process, and its throw-away caches
    await host_ci_steps.sweep_orphans()
    # likewise the SDK tool containers (`sleep infinity`) of a run whose process was killed
    from app.services import sdk_phase
    await sdk_phase.sweep_orphan_tool_containers()
    # and the ledger rows a killed process left `running` (they counted as in flight for 35 min)
    from app.services import llm_gateway
    await llm_gateway.release_dead_owners()
    if _host_owner:
        await _recover_host_wide_state()
    else:
        logger.info("Host-wide startup recovery skipped: this %s instance does not own the host "
                    "(questions/specs/RAG/designs/workspaces/browser are the scheduler's)", _role_name())
    # Join the fleet registry before the jobs start — the heartbeat updates this row.
    try:
        from app.services import worker_registry
        await worker_registry.register(_role_name())
    except Exception as e:  # noqa: BLE001 — the registry is for the autoscaler, not for serving
        logger.warning(f"Fleet registry join failed: {e}")
    setup_scheduler()
    start_scheduler()
    apply_initial_lock_state()  # Apply lock state after scheduler starts
    from app.services.instance_role import (describe as _role_describe, runs_queue_jobs,
                                             runs_singleton_jobs)
    logger.info("Instance role: %s", _role_describe())
    if runs_queue_jobs():
        # `ci_worker.start()` resets CI requests stuck in TESTING back to PENDING — now
        # scoped to this instance's own (or expired) claims, so a sibling's in-flight
        # pipeline is left alone (app/services/ci_claim.py).
        await ci_worker.start()
    else:
        logger.info("CI worker not started: role does not run the shared queues")
    if runs_singleton_jobs():
        # dev 배치 자동 스케줄 등록 (enabled=1인 dev 잡을 cron으로 — prod는 EventBridge)
        try:
            from app.services.batch_scheduler_service import batch_scheduler_service
            await batch_scheduler_service.sync_dev_schedules()
        except Exception as e:  # noqa: BLE001
            logger.warning("dev 배치 스케줄 동기화 실패(기동): %s", e)
    else:
        logger.info("dev batch sync skipped: another instance owns it")
    # A SIGTERM ends streaming chat turns first (saved, retryable) — otherwise uvicorn waits on
    # their connections until stop.sh's SIGKILL and the partial answers are lost.
    from app.services import conversation_service
    conversation_service.install_shutdown_hook(asyncio.get_running_loop())
    logger.info("Dev Factory started successfully")
    yield
    # Shutdown
    logger.info("Shutting down Dev Factory...")
    if runs_queue_jobs():
        await ci_worker.stop()
    stop_scheduler()
    try:
        from app.services import worker_registry
        await worker_registry.unregister()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Fleet registry leave failed: {e}")
    # In-flight lesson extractions (background haiku calls): up to 10 s, then cancel — a
    # cancelled one kills its CLI (oneshot_text), so none outlives the factory
    try:
        from app.services import lesson_service
        await lesson_service.drain(timeout=10)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Lesson drain failed: {e}")
    # likewise the acceptance-criteria writers (background sonnet calls after ticket creation)
    try:
        from app.services import acceptance_criteria
        await acceptance_criteria.drain(timeout=10)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Acceptance-criteria drain failed: {e}")
    # Kill all active Claude CLI processes
    await claude_service.shutdown()
    # Kill all active browser test processes. ⚠️ Imported HERE: the startup import moved into
    # _recover_host_wide_state (#24), and a bare name left this line a NameError that aborted
    # every shutdown before the deploy stop, workspace sweep and sandbox reap below.
    from app.services.browser_test_service import browser_test_service
    await browser_test_service.shutdown()
    # Local deployments are NOT stopped here, by any instance: they are host services in their
    # own session (local_deploy_service.py) and outlive a factory restart — a merged factory PR
    # restarts the factory by itself (factory_apply.py) and must not take the apps down with it.
    # The startup `reconcile()` drops rows whose app did not survive; "stop all" is an explicit
    # action (POST /api/deploy/local/stop-all).
    # Clean up any remaining isolated workspaces, EXCEPT those of tickets still
    # executing — their subprocesses (git, npm install) are still writing there and
    # racing them leaves half-deleted trees behind (ticket #2688). Whatever we skip
    # here is swept by the startup cleanup above on the next boot.
    # ⚠️ Only the host owner sweeps, and it skips every LIVE claim in the fleet, not just
    # its own: a drained worker leaving (routine under the autoscaler) would otherwise
    # rmtree the clones of tickets its siblings on the same host are still running.
    from app.services.instance_role import runs_singleton_jobs as _owns_host
    if _owns_host():
        in_flight = set(getattr(ticket_executor, "_processing_ticket_ids", set()))
        try:
            from app.services import ticket_claim as _claim
            from app.models import async_session_maker as _session_maker
            async with _session_maker() as _db:
                in_flight |= await _claim.live_claimed_ticket_ids(_db)
            isolated_git_service.cleanup_all_workspaces(skip_ticket_ids=in_flight)
        except Exception as e:  # noqa: BLE001 — unknown claims: sweeping nothing is the safe side
            logger.warning(f"Shutdown workspace sweep skipped: live claims unreadable ({e})")
    from app.services import sandbox_runner
    await sandbox_runner.reap_all()
    logger.info("Dev Factory stopped")


app = FastAPI(
    title="Renaissance Factory",
    description="Automated ticket processing system",
    version="1.0.0",
    lifespan=lifespan
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Session (signed cookie) — required by the Google OAuth login flow.
# https_only=True in prod (served over https://dev.jan2s.ai); set SESSION_HTTPS_ONLY=false for local http.
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret or "dev-insecure-session-secret-change-me",
    https_only=settings.session_https_only,
    same_site="lax",
)

# Static files and templates
app.mount("/static", StaticFiles(directory="app/static"), name="static")
# context_processor injects `user` (from the session) into every template so the
# navbar / chat page can show login state without touching each route.
templates = Jinja2Templates(
    directory="app/templates",
    context_processors=[lambda request: {"user": request.session.get("user")}],
)

# Attachments static files (for serving uploaded files)
import os
attachments_dir = "attachments"
if not os.path.exists(attachments_dir):
    os.makedirs(attachments_dir)
app.mount("/attachments", StaticFiles(directory=attachments_dir), name="attachments")

# Build artifacts directory
builds_dir = "builds"
if not os.path.exists(builds_dir):
    os.makedirs(builds_dir)

# API Routers
app.include_router(projects_router)
from app.api.board import router as board_router
app.include_router(board_router)
app.include_router(tickets_router)
app.include_router(admin_router)
app.include_router(integrations_router)
app.include_router(attachments_router)
app.include_router(questions_router)
app.include_router(project_spec_router)
app.include_router(spec_gen_router)
app.include_router(design_router)
app.include_router(ci_router)
app.include_router(deploy_router)
app.include_router(builds_router)
app.include_router(api_catalog_router)
app.include_router(health_router)
app.include_router(project_settings_router)
app.include_router(auth_router)
app.include_router(conversations_router)
app.include_router(rag_router)
app.include_router(db_migration_router)
app.include_router(docs_router)
app.include_router(eval_acceptance_router)   # /eval/acceptance — local-only labelling of the judge eval set
from app.api.otel_receiver import router as otel_receiver_router  # noqa: E402 — CLI spans (llm_trace)

app.include_router(otel_receiver_router)


# Template routes
@app.get("/")
async def dashboard(request: Request):
    response = templates.TemplateResponse("dashboard.html", {"request": request})
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@app.get("/board")
async def board_page(request: Request):
    # kanban: 접수 → 개발 → 검토 → staging → prod (docs/architecture/branch-flow.md step 6)
    return templates.TemplateResponse("board.html", {"request": request, "active_page": "board"})


@app.get("/tickets")
async def tickets_page(request: Request):
    return templates.TemplateResponse("tickets.html", {"request": request})


@app.get("/admin")
async def admin_page(request: Request):
    # Redirect to settings page (admin section moved to settings)
    return RedirectResponse(url="/settings", status_code=302)


@app.get("/llm")
async def llm_calls_page(request: Request):
    # the LLM gateway's ledger (llm_calls) as a screen — /api/admin/llm-calls/*
    return templates.TemplateResponse("llm_calls.html", {"request": request, "active_page": "llm"})


@app.get("/questions")
async def questions_page(request: Request):
    return templates.TemplateResponse("questions.html", {"request": request})


@app.get("/spec")
async def spec_page(request: Request):
    response = templates.TemplateResponse(
        "project_spec.html", {"request": request, "active_page": "spec"}
    )
    # Always revalidate the HTML so a bumped ?v= on the JS is picked up (avoids a
    # stale page loading old JS after a deploy).
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@app.get("/planner")
async def planner_page(request: Request):
    return templates.TemplateResponse("planner.html", {"request": request})


@app.get("/ci")
async def ci_page(request: Request):
    return templates.TemplateResponse("ci_results.html", {"request": request})


@app.get("/settings")
async def settings_page(request: Request):
    response = templates.TemplateResponse("settings.html", {"request": request})
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@app.get("/chat")
async def chat_page(request: Request):
    """Login-gated 대화하기 (Conversational AI) page.

    Always renders: logged out -> a "Google로 로그인" button (the template's
    else-branch); logged in -> the profile. We deliberately do NOT auto-redirect
    to Google when logged out — otherwise a just-logged-out user would be
    silently re-logged-in via Google's still-active SSO session and never see
    the logged-out state.
    """
    return templates.TemplateResponse(
        "chat.html",
        {
            "request": request,
            "active_page": "chat",
            "error": request.query_params.get("error"),
        },
    )


@app.get("/auth-test")
async def auth_test_page_redirect(request: Request):
    """Backward-compat redirect: the page moved from /auth-test to /chat."""
    return RedirectResponse("/chat", status_code=301)


@app.get("/project/settings/{name}")
async def project_settings_page(request: Request, name: str):
    """프로젝트 결제/인증 설정 페이지 (5탭 셸). name = projects.name.

    Phase 1: 진입 셸 + project 해석만. 각 탭의 실제 동작은 Phase 2에서 채운다.
    """
    from sqlalchemy import select
    from app.models import Project, async_session_maker

    async with async_session_maker() as db:
        result = await db.execute(select(Project).where(Project.name == name))
        project = result.scalars().first()

    if project is None:
        return templates.TemplateResponse(
            "project_settings.html",
            {"request": request, "project": None, "name": name},
            status_code=404,
        )

    response = templates.TemplateResponse(
        "project_settings.html",
        {
            "request": request,
            "name": name,
            "project": {
                "id": project.id,
                "name": project.name,
                "project_type": project.project_type.value if project.project_type else None,
                "repository_url": project.repository_url,
            },
        },
    )
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


# API routes
@app.get("/api/scheduler/status")
async def scheduler_status():
    return get_scheduler_status()


@app.post("/api/scheduler/interval/{executor_type}")
async def set_scheduler_interval(executor_type: str, data: dict):
    try:
        interval = data.get("interval")
        if interval is None:
            return {"error": "interval is required"}
        update_executor_interval(executor_type, int(interval))
        return {"message": f"Interval updated to {interval} seconds"}
    except ValueError as e:
        return {"error": str(e)}


@app.post("/api/scheduler/max-executors")
async def set_max_concurrent_executors(data: dict):
    try:
        max_executors = data.get("max_executors")
        if max_executors is None:
            return {"error": "max_executors is required"}
        max_executors = int(max_executors)
        if max_executors < 1:
            return {"error": "max_executors must be at least 1"}
        settings.max_concurrent_executors = max_executors
        await settings_service.save_setting("max_concurrent_executors", str(max_executors))
        return {"message": f"Max concurrent executors updated to {max_executors}"}
    except ValueError as e:
        return {"error": str(e)}


@app.get("/api/scheduler/ai-timeout")
async def get_ai_timeout():
    return {"timeout": settings.ai_timeout}


@app.post("/api/scheduler/ai-timeout")
async def set_ai_timeout(data: dict):
    try:
        if "timeout" in data:
            timeout = int(data["timeout"])
            if timeout < 60:
                return {"error": "AI timeout must be at least 60 seconds"}
            settings.ai_timeout = timeout
            await settings_service.save_setting("ai_timeout", str(timeout))

        return {
            "message": "AI timeout updated",
            "timeout": settings.ai_timeout
        }
    except ValueError as e:
        return {"error": str(e)}


@app.get("/api/scheduler/claude-model")
async def get_claude_model():
    return {"model": settings.claude_model}


@app.post("/api/scheduler/claude-model")
async def set_claude_model(data: dict):
    try:
        model = data.get("model", "default")
        if model not in ["default", "sonnet"]:
            return {"error": "Invalid model. Must be 'default' or 'sonnet'"}

        settings.claude_model = model
        # Save to database
        await settings_service.save_setting("claude_model", model)

        return {
            "message": f"Claude model changed to '{model}'",
            "model": settings.claude_model
        }
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/settings")
async def get_settings():
    return {
        "ai_primary_provider": settings.ai_primary_provider,
        "ai_fallback_provider": settings.ai_fallback_provider,
    }


@app.put("/api/settings")
async def update_settings(data: dict):
    try:
        # Save settings (only AI provider settings now)
        await settings_service.save_settings(data)
        return {"success": True, "message": "Settings updated successfully"}
    except Exception as e:
        logger.error(f"Error updating settings: {e}")
        return {"success": False, "errors": [f"Error saving settings: {str(e)}"]}



@app.post("/api/scheduler/trigger/{executor_type}")
async def trigger_executor(executor_type: str):
    """Manually trigger an executor"""
    if executor_type == "ticket":
        # Ticket executor is now only triggered by scheduler
        # Manual triggering is disabled to ensure AdminLock control
        return {
            "success": False,
            "message": "Manual trigger is disabled. The scheduler processes tickets automatically.",
            "active_count": ticket_executor.get_active_executor_count()
        }
    else:
        return {
            "success": False,
            "message": f"Unknown executor type: {executor_type}"
        }


