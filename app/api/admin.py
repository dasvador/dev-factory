import os
import sys
import shutil
import stat
import json
import base64
import asyncio
from typing import List, Optional
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, func, delete, text
from sqlalchemy.ext.asyncio import AsyncSession

import logging
from app.core import workspace_paths
from app.models import get_db, async_session_maker, Ticket, TicketStatus, Project, CITestRequest, Deployment, NotificationEmail
from app.services.file_storage_service import file_storage_service
from .schemas import AdminLockUpdate, AdminLockResponse, DashboardStats, ProjectDashboardItem, ServerUptimeResponse

logger = logging.getLogger(__name__)

AI_OUTPUTS_DIR = "ai_outputs"
STRUCTURE_CACHE_DIR = str(workspace_paths.ISOLATED_WORKSPACES_DIR / ".structure_cache")
DB_CONFIG_FILE = Path(__file__).parent.parent.parent / "db_config.json"


class ResetDataRequest(BaseModel):
    reset_tickets: bool = False  # Also deletes logs and ai_outputs
    reset_settings: bool = False


class DbConfigResponse(BaseModel):
    host: str
    port: int
    username: str
    password_masked: str
    database: str


class DbConfigUpdate(BaseModel):
    host: Optional[str] = None
    port: Optional[int] = None
    username: Optional[str] = None
    password: Optional[str] = None
    database: Optional[str] = None

router = APIRouter(prefix="/api/admin", tags=["admin"])


def handle_remove_readonly(func, path, exc_info):
    """
    Error handler for shutil.rmtree to handle readonly files.
    This is especially useful for .git directories that contain readonly files.
    """
    if not os.access(path, os.W_OK):
        # Change the file to be writable and retry
        os.chmod(path, stat.S_IWUSR | stat.S_IREAD)
        func(path)
    else:
        raise


@router.get("/locks", response_model=List[AdminLockResponse])
async def get_all_locks():
    """Get all executor locks from file storage."""
    locks = file_storage_service.get_all_locks_as_list()
    return locks


@router.get("/locks/{executor_type}", response_model=AdminLockResponse)
async def get_lock(executor_type: str):
    """Get lock status for a specific executor from file storage."""
    lock_data = file_storage_service.get_lock(executor_type)
    return {
        "executor_type": executor_type,
        "is_locked": lock_data.get("is_locked", False),
        "locked_reason": lock_data.get("locked_reason")
    }


@router.put("/locks", response_model=AdminLockResponse)
async def update_lock(lock_data: AdminLockUpdate):
    """Update lock status for an executor in file storage."""
    updated_lock = file_storage_service.set_lock(
        executor_type=lock_data.executor_type,
        is_locked=lock_data.is_locked,
        reason=lock_data.locked_reason
    )

    # Pause or resume scheduler job for ticket_executor
    if lock_data.executor_type == "ticket_executor":
        from app.services.scheduler import pause_ticket_executor, resume_ticket_executor
        try:
            if lock_data.is_locked:
                pause_ticket_executor()
            else:
                resume_ticket_executor()
        except Exception as e:
            # Log error but don't fail the request (lock state is still updated)
            import logging
            logger = logging.getLogger(__name__)
            logger.error(f"Failed to pause/resume scheduler job: {e}")

    return {
        "executor_type": lock_data.executor_type,
        "is_locked": updated_lock.get("is_locked", False),
        "locked_reason": updated_lock.get("locked_reason")
    }


@router.get("/stats", response_model=DashboardStats)
async def get_dashboard_stats(project_id: int = None, db: AsyncSession = Depends(get_db)):
    # Build base query with optional project filter
    def build_query(status=None):
        query = select(func.count(Ticket.id))
        if project_id:
            query = query.where(Ticket.project_id == project_id)
        if status:
            query = query.where(Ticket.status == status)
        return query

    # Ticket stats
    total_tickets = await db.execute(build_query())
    pending_tickets = await db.execute(build_query(TicketStatus.REGISTERED))
    waiting_tickets = await db.execute(build_query(TicketStatus.WAITING))
    processing_tickets = await db.execute(build_query(TicketStatus.PROCESSING))
    completed_tickets = await db.execute(build_query(TicketStatus.COMPLETED))
    failed_tickets = await db.execute(build_query(TicketStatus.FAILED))
    canceled_tickets = await db.execute(build_query(TicketStatus.CANCELED))

    return DashboardStats(
        total_tickets=total_tickets.scalar() or 0,
        pending_tickets=pending_tickets.scalar() or 0,
        waiting_tickets=waiting_tickets.scalar() or 0,
        processing_tickets=processing_tickets.scalar() or 0,
        completed_tickets=completed_tickets.scalar() or 0,
        failed_tickets=failed_tickets.scalar() or 0,
        canceled_tickets=canceled_tickets.scalar() or 0,
    )


@router.get("/uptime", response_model=ServerUptimeResponse)
async def get_server_uptime():
    import time
    from datetime import datetime, timezone, timedelta
    from app.main import get_server_start_time

    start_time = get_server_start_time()
    uptime_seconds = time.time() - start_time if start_time > 0 else 0

    # Format uptime as human-readable string
    total_seconds = int(uptime_seconds)
    days = total_seconds // 86400
    hours = (total_seconds % 86400) // 3600
    minutes = (total_seconds % 3600) // 60
    seconds = total_seconds % 60

    parts = []
    if days > 0:
        parts.append(f"{days}일")
    if hours > 0:
        parts.append(f"{hours}시간")
    if minutes > 0:
        parts.append(f"{minutes}분")
    parts.append(f"{seconds}초")
    uptime_formatted = " ".join(parts)

    # Convert start time to KST datetime string
    kst = timezone(timedelta(hours=9))
    started_at = datetime.fromtimestamp(start_time, tz=kst).isoformat() if start_time > 0 else None

    return ServerUptimeResponse(
        uptime_seconds=uptime_seconds,
        uptime_formatted=uptime_formatted,
        started_at=started_at,
    )


@router.get("/project-dashboard", response_model=List[ProjectDashboardItem])
async def get_project_dashboard(db: AsyncSession = Depends(get_db)):
    """Get project dashboard with status and deploy URL for active projects."""
    # Get all active projects
    result = await db.execute(
        select(Project).where(Project.is_active == True).order_by(Project.id)
    )
    projects = result.scalars().all()

    # Use DB cache for deploy status (avoids Coolify API calls on every refresh)
    from app.services.coolify_service import CoolifyService
    from app.services.file_storage_service import FileStorageService
    from app.services.cd_client_service import _deploying_dev_projects, _deploying_prod_projects, _deploying_rc_projects
    from app.services.failure_gate import get_blocking_failure
    from app.services.project_intake_service import deploy_gates
    from app.services.stack_detector import stack_label
    from app.models.coolify_deploy_cache import CoolifyDeployCache

    dev_ip = FileStorageService().get_setting("dev_server_ip") or ""

    # Load all caches at once
    cache_result = await db.execute(select(CoolifyDeployCache))
    all_caches = cache_result.scalars().all()
    # Build lookup: (project_id, env) -> cache row
    cache_lookup = {(c.project_id, c.environment): c for c in all_caches}

    dashboard_items = []
    for project in projects:
        # Determine project status based on priority
        status = "준비 중"  # Default status
        deploy_url = None

        # 티켓 총 개수 — 상태 판정(Priority 3)과 배포 게이트 양쪽에서 쓴다.
        total_tickets = (await db.execute(
            select(func.count(Ticket.id)).where(Ticket.project_id == project.id)
        )).scalar() or 0

        # Priority 0 (Highest): Development Failed.
        # 예전에는 FAILED 티켓이 **하나라도** 있으면 "개발실패"였다. 그래서 최신 완료
        # 티켓이 이미 덮은 오래된 실패 하나가 프로젝트를 영구히 실패 상태로 보이게 했다.
        # PR #118 이 CI 배포에 대해 정한 규칙(최신 완료보다 새로운 실패만 유효)을 여기에도
        # 적용한다 — app/services/failure_gate.py 가 단일 판정처다.
        if await get_blocking_failure(db, project.id) is not None:
            status = "개발실패"
        else:
            # Priority 1: In Development - tickets with REGISTERED or PROCESSING status
            ticket_result = await db.execute(
                select(func.count(Ticket.id))
                .where(Ticket.project_id == project.id)
                .where(Ticket.status.in_([TicketStatus.REGISTERED, TicketStatus.PROCESSING]))
            )
            if ticket_result.scalar() > 0:
                status = "개발 중"
            else:
                # Priority 2: Testing - check ci_test_request for all project types
                try:
                    ci_test_result = await db.execute(
                        select(func.count(CITestRequest.id))
                        .where(CITestRequest.project_id == project.id)
                        .where(CITestRequest.status.in_(["PENDING", "TESTING"]))
                    )
                    if ci_test_result.scalar() > 0:
                        status = "테스트 중"
                except Exception as e:
                    logger.warning(f"Failed to query ci_test_requests for project {project.id}: {e}")

                if status != "테스트 중":
                    # Priority 3: Development Complete or Preparing
                    status = "개발완료" if total_tickets > 0 else "준비 중"

        # ---- 배포 게이트 (서버 계산) ----
        # 기본 규칙은 종전과 같다: 티켓이 하나라도 있어 개발완료/개발실패 상태여야 배포.
        # 예외: **티켓 0개라도** 등록 인테이크가 Next.js를 확인하고 로컬 빌드까지
        # 통과시킨 프로젝트(intake_status=deployed)는 dev/rc 배포를 허용한다.
        # git에서 직접 등록한 Next.js 저장소가 티켓 없이도 배포되게 하기 위함.
        gates = deploy_gates(
            status=status,
            project_type=project.project_type.value,
            ticket_count=total_tickets,
            intake_status=project.intake_status,
            is_verified=bool(project.is_verified),
            is_admin=bool(project.db_source_project_id),
        )

        # Get deploy URL and last deploy time based on project type
        deploy_url = None
        last_deploy_time = None

        if project.project_type.value == "mobile":
            # Mobile: Use deployments table (only APK-type deployments)
            latest_succeeded_result = await db.execute(
                select(Deployment.deploy_url, Deployment.created_at, Deployment.payload)
                .where(Deployment.project_id == project.id)
                .where(Deployment.status == "SUCCEEDED")
                .order_by(Deployment.created_at.desc())
                .limit(1)
            )
            deployment_row = latest_succeeded_result.first()
            if deployment_row:
                payload = deployment_row[2] if deployment_row[2] else {}
                if isinstance(payload, dict) and payload.get("type") == "apk":
                    deploy_url = deployment_row[0]
                    last_deploy_time = deployment_row[1]
        else:
            # Web/API: Get dev deploy URL from cache or UUID
            dev_cache = cache_lookup.get((project.id, "dev"))
            if dev_cache and dev_cache.deploy_url:
                deploy_url = dev_cache.deploy_url
            elif project.dev_coolify_app_uuid and dev_ip:
                port = CoolifyService.dev_port(project.id)
                deploy_url = f"http://{dev_ip}:{port}"

        # Get proxy URL for web/api projects from proxy_subdomain_mapping
        proxy_url = None
        if project.project_type.value in ["web", "api"]:
            try:
                proxy_subdomain_result = await db.execute(
                    text("""
                        SELECT sub_domain FROM proxy_subdomain_mapping
                        WHERE project_id = :project_id
                        LIMIT 1
                    """),
                    {"project_id": project.id}
                )
                sub_domain = proxy_subdomain_result.scalar_one_or_none()
                if sub_domain:
                    proxy_url = f"https://{sub_domain}.jan2s.ai"
            except Exception as e:
                logger.warning(f"Failed to query proxy_subdomain_mapping for project {project.id}: {e}")

        # Get today's/yesterday's request count from proxy_request_stats
        today_request_count = None
        yesterday_request_count = None
        try:
            today_request_result = await db.execute(
                text("""
                    SELECT request_count FROM proxy_request_stats
                    WHERE project_id = :project_id
                    AND request_date = CURDATE()
                    LIMIT 1
                """),
                {"project_id": project.id}
            )
            today_request_count = today_request_result.scalar_one_or_none()

            yesterday_request_result = await db.execute(
                text("""
                    SELECT request_count FROM proxy_request_stats
                    WHERE project_id = :project_id
                    AND request_date = CURDATE() - INTERVAL 1 DAY
                    LIMIT 1
                """),
                {"project_id": project.id}
            )
            yesterday_request_count = yesterday_request_result.scalar_one_or_none()
        except Exception as e:
            logger.warning(f"Failed to query proxy_request_stats for project {project.id}: {e}")

        # Build dev/rc/prod status from DB cache (no Coolify API call)
        dev_cache = cache_lookup.get((project.id, "dev"))
        rc_cache = cache_lookup.get((project.id, "rc"))
        prod_cache = cache_lookup.get((project.id, "prod"))

        if dev_cache:
            dev_app_status = dev_cache.app_status or ""
            dev_status_val = "running" if dev_app_status.startswith("running") else \
                             "building" if dev_cache.deploy_status == "in_progress" else \
                             "failed" if dev_cache.deploy_status == "failed" else "not_deployed"
            dev_url_val = dev_cache.deploy_url
        elif project.id in _deploying_dev_projects:
            dev_status_val = "building"
            dev_url_val = None
        elif project.dev_coolify_app_uuid:
            # UUID exists but no cache yet — show as deployed (cache will be populated on first toggle)
            dev_status_val = "running"
            dev_url_val = f"http://{dev_ip}:{CoolifyService.dev_port(project.id)}" if dev_ip else None
        else:
            dev_status_val = "not_deployed"
            dev_url_val = None

        # Dev custom HTTPS domain takes precedence for the dashboard "open" link.
        # Browser Test keeps using the direct IP:port path (separate code path).
        if project.dev_domain and dev_status_val != "not_deployed":
            dev_url_val = f"https://{project.dev_domain}"

        # RC: 동일 패턴, FQDN 우선 + 포트 fallback
        if rc_cache:
            rc_app_status = rc_cache.app_status or ""
            rc_status_val = "running" if rc_app_status.startswith("running") else \
                            "building" if rc_cache.deploy_status == "in_progress" else \
                            "failed" if rc_cache.deploy_status == "failed" else "not_deployed"
            rc_url_val = rc_cache.deploy_url
        elif project.id in _deploying_rc_projects:
            rc_status_val = "building"
            rc_url_val = None
        elif project.rc_coolify_app_uuid:
            rc_status_val = "running"
            rc_url_val = f"https://{project.rc_domain}" if project.rc_domain \
                else (f"http://{dev_ip}:{CoolifyService.rc_port(project.id)}" if dev_ip else None)
        else:
            rc_status_val = "not_deployed"
            rc_url_val = None

        # RC 도메인이 설정돼있으면 대시보드 "열기" 링크는 https 도메인 우선
        if project.rc_domain and rc_status_val != "not_deployed":
            rc_url_val = f"https://{project.rc_domain}"

        if prod_cache:
            prod_app_status = prod_cache.app_status or ""
            prod_status_val = "running" if prod_app_status.startswith("running") else \
                              "building" if prod_cache.deploy_status == "in_progress" else \
                              "failed" if prod_cache.deploy_status == "failed" else "not_deployed"
            prod_url_val = prod_cache.deploy_url
        elif project.id in _deploying_prod_projects:
            prod_status_val = "building"
            prod_url_val = None
        elif project.prod_coolify_app_uuid:
            # UUID exists but no cache yet — show as deployed (cache will be populated on first toggle)
            prod_status_val = "running"
            prod_url_val = None
        else:
            prod_status_val = "not_deployed"
            prod_url_val = None

        dashboard_items.append(ProjectDashboardItem(
            project_id=project.id,
            project_name=project.name,
            project_type=project.project_type.value,
            status=status,
            deploy_url=deploy_url,
            last_deploy_time=last_deploy_time,
            proxy_url=proxy_url,
            today_request_count=today_request_count,
            yesterday_request_count=yesterday_request_count,
            db_source_project_id=project.db_source_project_id,
            dev_status=dev_status_val,
            dev_url=dev_url_val,
            dev_domain=project.dev_domain or None,
            dev_app_uuid=dev_cache.app_uuid if dev_cache else (project.dev_coolify_app_uuid or None),
            rc_status=rc_status_val,
            rc_url=rc_url_val,
            rc_domain=project.rc_domain or None,
            rc_app_uuid=rc_cache.app_uuid if rc_cache else (project.rc_coolify_app_uuid or None),
            prod_status=prod_status_val,
            prod_url=prod_url_val,
            prod_app_uuid=prod_cache.app_uuid if prod_cache else (project.prod_coolify_app_uuid or None),
            is_verified=project.is_verified or False,
            **gates,
            ticket_count=total_tickets,
            detected_stack=project.detected_stack or None,
            detected_stack_label=stack_label(project.detected_stack) if project.detected_stack else None,
            intake_status=project.intake_status or None,
            intake_message=project.intake_message or None,
        ))

    return dashboard_items


@router.get("/project-analytics")
async def get_project_analytics():
    """Get GA4 pageview analytics for all active projects by hostname."""
    GA4_KEY_PATH = os.environ.get("GA4_KEY_PATH", os.path.expanduser("~/ga4-credentials.json"))
    GA4_PROPERTY_ID = os.environ.get("GA4_PROPERTY_ID", "530016350")

    if not os.path.exists(GA4_KEY_PATH):
        return {}

    try:
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = GA4_KEY_PATH

        def _fetch_ga4():
            from google.analytics.data_v1beta import BetaAnalyticsDataClient
            from google.analytics.data_v1beta.types import RunReportRequest, Dimension, Metric, DateRange

            client = BetaAnalyticsDataClient()
            result = {}
            for label, start, end in [("24h", "yesterday", "today"), ("7d", "7daysAgo", "today")]:
                req = RunReportRequest(
                    property=f"properties/{GA4_PROPERTY_ID}",
                    dimensions=[Dimension(name="hostName")],
                    metrics=[Metric(name="screenPageViews")],
                    date_ranges=[DateRange(start_date=start, end_date=end)],
                )
                resp = client.run_report(req)
                for row in resp.rows:
                    host = row.dimension_values[0].value
                    pv = int(row.metric_values[0].value)
                    if host not in result:
                        result[host] = {}
                    result[host][f"pv_{label}"] = pv
            return result

        ga4_data = await asyncio.get_event_loop().run_in_executor(None, _fetch_ga4)

        # Map hostnames to project IDs using prod URLs from deploy cache
        from app.models.coolify_deploy_cache import CoolifyDeployCache
        async with async_session_maker() as db:
            caches = await db.execute(
                select(CoolifyDeployCache.project_id, CoolifyDeployCache.deploy_url).where(
                    CoolifyDeployCache.environment == "prod",
                    CoolifyDeployCache.deploy_url.isnot(None),
                )
            )
            prod_urls = [(row[0], row[1]) for row in caches.all()]

        analytics = {}
        for pid, url in prod_urls:
            # Extract hostname from URL (https://xxx.apps.jan2s.ai → xxx.apps.jan2s.ai)
            host = url.replace("https://", "").replace("http://", "").split("/")[0].split(",")[0].strip()
            # Check both with and without www
            for h in [host, f"www.{host}", host.replace("www.", "")]:
                if h in ga4_data:
                    analytics[pid] = ga4_data[h]
                    break

        return analytics
    except Exception as e:
        logger.warning(f"Failed to fetch GA4 analytics: {e}")
        return {}


@router.post("/projects/{project_id}/verify")
async def verify_project(project_id: int, db: AsyncSession = Depends(get_db)):
    """Mark project as verified (browser test passed)."""
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    project.is_verified = True
    await db.commit()
    return {"success": True}


@router.post("/projects/{project_id}/unverify")
async def unverify_project(project_id: int, db: AsyncSession = Depends(get_db)):
    """Mark project as unverified (reset verification)."""
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    project.is_verified = False
    await db.commit()
    return {"success": True}


@router.post("/projects/{project_id}/run-full-browser-test")
async def run_full_browser_test(project_id: int, db: AsyncSession = Depends(get_db)):
    """Manually trigger a FULL-scan browser test for a project.

    This runs the classic 'test every element' prompt, ignoring the diff-focused
    mode used by automatic cycles. Intended for pre-prod audits, periodic sweeps,
    or hunting unrelated bugs.

    Returns 409 if the project is already being tested.
    """
    from app.services.browser_test_service import browser_test_service
    from app.services.cd_client_service import dev_app_origin
    from app.services.coolify_service import CoolifyService
    from app.services.file_storage_service import FileStorageService

    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    if project_id in browser_test_service._testing_project_ids:
        raise HTTPException(status_code=409, detail="Browser test already running for this project")

    from app.services.deploy_mode import browser_test_target
    target = browser_test_target()
    if target is None:
        raise HTTPException(status_code=400, detail="브라우저 검수 대상이 없습니다 (Coolify 비활성)")
    if target == "local":
        # 로컬 모드: 이 호스트에 떠 있는 로컬 배포가 대상이다(스케줄러 경로와 같은 함수).
        from app.services.local_deploy_service import local_deploy_service
        app = (await local_deploy_service.serving_apps()).get(project_id)
        if not app:
            raise HTTPException(status_code=409, detail="이 프로젝트의 로컬 배포가 떠 있지 않습니다 — 먼저 배포하세요")
        return _start_full_browser_test(browser_test_service, project, app["url"])

    dev_ip = FileStorageService().get_setting("dev_server_ip") or ""
    if not dev_ip:
        raise HTTPException(status_code=400, detail="dev_server_ip setting is not configured")

    # ⚠️ `_test_project` 진입점은 둘이다(스케줄러의 `_get_eligible_projects`, 그리고 여기).
    # origin 규칙이 한쪽에만 있으면 나머지 한쪽에서 로그인 403 실패 모드가 그대로 살아난다 —
    # 그래서 조립하지 않고 **같은 함수**(`dev_app_origin`)를 부른다. 전체 모드는 자동 diff
    # 모드보다 훨씬 비싸므로 여기서 새면 대가도 더 크다.
    port = CoolifyService.dev_port(project_id)
    dev_url = dev_app_origin(project.dev_domain, dev_ip, port)

    # 도메인이 있는데 닿지 않으면 **시작하지 않는다**. 자동 경로는 조용히 사이클을 건너뛰지만
    # (10분 뒤 재시도), 여기는 사람이 누른 버튼이므로 doomed 한 전체 스캔을 30분 돌리는 대신
    # 이유를 바로 돌려주는 편이 낫다.
    if (project.dev_domain or "").strip() and not await browser_test_service._is_dev_url_serving(
        project_id, dev_url
    ):
        raise HTTPException(
            status_code=503,
            detail=f"dev 도메인에 접속할 수 없습니다: {dev_url} (DNS/Traefik/인증서 확인 필요)",
        )

    return _start_full_browser_test(browser_test_service, project, dev_url)


def _start_full_browser_test(browser_test_service, project, dev_url: str) -> dict:
    # Fire-and-forget: run the full test in the background.
    # Note: Browser Test always targets the DEV environment — `dev_url` is the dev
    # app's own origin (custom domain, else `dev_server_ip` + `CoolifyService.dev_port`;
    # a local deployment's `http://localhost:<port>` in local mode), so prod
    # infrastructure is never touched regardless of mode.
    import asyncio
    asyncio.create_task(
        browser_test_service._test_project(
            project_id=project.id,
            project_name=project.name,
            dev_url=dev_url,
            description=project.name,
            mode="full",
            repo_url=project.repository_url or "",
            repo_branch=project.repository_branch or "",
            last_tested_commit=project.last_tested_commit,
        )
    )
    return {"started": True, "mode": "full", "environment": "dev", "dev_url": dev_url}


@router.post("/question-attachments/cleanup")
async def manual_question_attachment_cleanup(older_than_days: int = 30):
    """Manually trigger the question-attachment cleanup job.

    Runs the same routine the daily scheduler runs: deletes attachment files
    for questions older than `older_than_days` days and clears the DB
    `attachments` field, preserving the Q&A row itself.
    """
    from app.services.question_attachment_storage import cleanup_old_attachments
    if older_than_days < 1:
        raise HTTPException(status_code=400, detail="older_than_days must be >= 1")
    summary = await cleanup_old_attachments(older_than_days=older_than_days)
    return summary


@router.post("/chat-attachments/cleanup")
async def manual_chat_attachment_cleanup(older_than_days: int = 30):
    """Manually trigger the chat (대화하기) attachment cleanup job.

    Runs the same routine the daily scheduler runs: deletes persisted chat
    attachment files older than `older_than_days` days (by file mtime),
    preserving the conversation/message rows themselves.
    """
    from app.services import conversation_service
    if older_than_days < 1:
        raise HTTPException(status_code=400, detail="older_than_days must be >= 1")
    summary = await conversation_service.cleanup_old_attachments(older_than_days=older_than_days)
    return summary


@router.post("/init-locks")
async def initialize_locks():
    """Initialize all executor locks with default values (file-based)."""
    # File storage service automatically initializes with defaults
    # Just ensure the file exists by loading and saving
    file_storage_service.reset_locks()
    return {"message": "Locks initialized successfully"}


@router.post("/reset-data")
async def reset_data(request: ResetDataRequest, db: AsyncSession = Depends(get_db)):
    """Reset selected data from the database"""
    from app.core.config import settings

    deleted = {}

    if request.reset_tickets:
        result = await db.execute(delete(Ticket))
        deleted["tickets"] = result.rowcount

        # Also delete ai_outputs files
        if os.path.exists(AI_OUTPUTS_DIR):
            file_count = len([f for f in os.listdir(AI_OUTPUTS_DIR) if os.path.isfile(os.path.join(AI_OUTPUTS_DIR, f))])
            shutil.rmtree(AI_OUTPUTS_DIR, onerror=handle_remove_readonly)
            os.makedirs(AI_OUTPUTS_DIR, exist_ok=True)
            deleted["ai_outputs"] = file_count

    if request.reset_settings:
        # Reset settings using file storage service
        from app.services.settings_service import settings_service
        settings_service.reset_settings()
        deleted["settings"] = "reset"

        # Reset in-memory settings to default (None)
        settings.ai_primary_provider = "claude"
        settings.ai_fallback_provider = "codex"

        # Also delete project structure cache
        if os.path.exists(STRUCTURE_CACHE_DIR):
            cache_count = len([f for f in os.listdir(STRUCTURE_CACHE_DIR) if os.path.isfile(os.path.join(STRUCTURE_CACHE_DIR, f))])
            shutil.rmtree(STRUCTURE_CACHE_DIR, onerror=handle_remove_readonly)
            os.makedirs(STRUCTURE_CACHE_DIR, exist_ok=True)
            deleted["structure_cache"] = cache_count

    await db.commit()

    return {"message": "Data reset successfully", "deleted": deleted}


def _load_db_config() -> dict:
    """Load database configuration from db_config.json"""
    if DB_CONFIG_FILE.exists():
        try:
            with open(DB_CONFIG_FILE, 'r') as f:
                config = json.load(f)

                # Handle legacy flat format - convert to new structure
                if "db_type" not in config and "host" in config:
                    return {
                        "db_type": "remote",
                        "remote": {
                            "host": config.get("host", ""),
                            "port": config.get("port", 3306),
                            "username": config.get("username", "user"),
                            "password": config.get("password", ""),
                            "database": config.get("database", "dev_factory")
                        },
                        "local": {
                            "database_file": "data/dev_factory.db"
                        }
                    }
                return config
        except Exception as e:
            print(f"Warning: Could not load db_config.json: {e}")

    # Return default config
    return {
        "db_type": "remote",
        "remote": {
            "host": "",
            "port": 3306,
            "username": "user",
            "password": "",
            "database": "dev_factory"
        },
        "local": {
            "database_file": "data/dev_factory.db"
        }
    }


def _save_db_config(config: dict) -> None:
    """Save database configuration to db_config.json"""
    with open(DB_CONFIG_FILE, 'w') as f:
        json.dump(config, f, indent=2)


def _mask_password(password: str) -> str:
    """Mask password for display (show first 2 and last 2 chars if long enough)"""
    if not password:
        return ""
    decoded = base64.b64decode(password).decode('utf-8') if password else ""
    if len(decoded) <= 4:
        return "*" * len(decoded)
    return decoded[:2] + "*" * (len(decoded) - 4) + decoded[-2:]


@router.get("/db-config", response_model=DbConfigResponse)
async def get_db_config():
    """Get current MySQL database configuration (password masked)"""
    config = _load_db_config()

    # Extract remote MySQL config from nested structure
    remote_config = config.get("remote", {})

    # Mask password for display (MySQL only)
    masked_config = {
        "host": remote_config.get("host", ""),
        "port": remote_config.get("port", 3306),
        "username": remote_config.get("username", "root"),
        "password_masked": _mask_password(remote_config.get("password", "")),
        "database": remote_config.get("database", "dev_factory")
    }

    return masked_config


@router.put("/db-config")
async def update_db_config(update: DbConfigUpdate):
    """Update MySQL database configuration and prompt for server restart"""
    current_config = _load_db_config()

    # Extract current remote config
    current_remote = current_config.get("remote", {})

    # Build new MySQL config
    new_config = {
        "host": update.host if update.host is not None else current_remote.get("host", ""),
        "port": update.port if update.port is not None else current_remote.get("port", 3306),
        "username": update.username if update.username is not None else current_remote.get("username", "root"),
        "database": update.database if update.database is not None else current_remote.get("database", "dev_factory")
    }

    # Update password if provided
    if update.password:
        # Encode password to base64 for storage
        new_config["password"] = base64.b64encode(update.password.encode()).decode()
    else:
        # Keep existing password
        new_config["password"] = current_remote.get("password", "")

    # Validate required fields
    if not new_config["host"]:
        raise HTTPException(status_code=400, detail="MySQL host is required")

    # Save configuration
    _save_db_config(new_config)

    return {
        "message": "MySQL settings saved. Please restart the server to apply changes.",
        "restart_required": True
    }


@router.post("/restart-server")
async def restart_server():
    """Restart the server to apply database configuration changes"""
    import subprocess

    # Get the project root directory
    project_root = Path(__file__).parent.parent.parent

    try:
        # Use the restart script if available
        restart_script = project_root / "restart.sh"
        if restart_script.exists():
            subprocess.Popen(
                ["/bin/bash", str(restart_script)],
                cwd=str(project_root),
                start_new_session=True
            )
            return {"message": "Server restarting..."}
        else:
            return {"message": "restart.sh script not found. Please restart the server manually.", "error": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Server restart failed: {str(e)}")


class L5SettingsUpdate(BaseModel):
    l5_immune_enabled: Optional[bool] = None
    l5_immune_interval_minutes: Optional[int] = None
    evolution_project_id: Optional[int] = None
    deployment_mode: Optional[str] = None  # "dry_run" or "auto"


@router.get("/l5-settings")
async def get_l5_settings():
    """Get L5 Immune System settings."""
    settings_data = file_storage_service.load_settings()
    enabled = settings_data.get("l5_immune_enabled", "false")
    interval = settings_data.get("l5_immune_interval_minutes", "30")
    from app.core.identity import factory_project_id
    evo_id = factory_project_id()
    evo_name = None
    if evo_id is not None:
        try:
            async with async_session_maker() as db:
                evo_name = (await db.execute(select(Project.name).where(Project.id == evo_id))).scalar()
        except Exception as e:  # noqa: BLE001 — the id alone is still worth showing
            logger.warning(f"Failed to load factory project name: {e}")
    # Read deployment_mode from constitution
    deployment_mode = "dry_run"
    try:
        from app.services.evolution_guardian import evolution_guardian
        constitution = evolution_guardian.load_constitution()
        deployment_mode = constitution.get("deployment_mode", {}).get("mode", "dry_run")
    except Exception as e:
        logger.warning(f"Failed to load evolution guardian constitution: {e}")
    return {
        "l5_immune_enabled": str(enabled).lower() == "true",
        "l5_immune_interval_minutes": int(interval) if interval else 30,
        "evolution_project_id": evo_id,
        "evolution_project_name": evo_name,
        "deployment_mode": deployment_mode,
    }


@router.put("/l5-settings")
async def update_l5_settings(data: L5SettingsUpdate):
    """Update L5 Immune System settings."""
    if data.l5_immune_enabled is not None:
        file_storage_service.set_setting("l5_immune_enabled", str(data.l5_immune_enabled).lower())

    if data.l5_immune_interval_minutes is not None:
        if data.l5_immune_interval_minutes < 5:
            raise HTTPException(status_code=400, detail="간격은 최소 5분 이상이어야 합니다")
        file_storage_service.set_setting(
            "l5_immune_interval_minutes", str(data.l5_immune_interval_minutes)
        )
        # Update scheduler interval
        try:
            from app.services.scheduler import scheduler
            from apscheduler.triggers.interval import IntervalTrigger
            job = scheduler.get_job("immune_system")
            if job:
                job.reschedule(IntervalTrigger(minutes=data.l5_immune_interval_minutes))
        except Exception as e:
            logger.warning(f"Failed to reschedule immune_system job: {e}")

    if data.evolution_project_id is not None:
        # One source (`identity.factory_project_id`): a second, admin-editable copy is what let
        # auto-register and the executor disagree about which project is the factory. Only
        # clearing the legacy value (0) is accepted — it is read as a fallback.
        if data.evolution_project_id != 0:
            raise HTTPException(status_code=400,
                                detail="팩토리 프로젝트는 서버 환경 변수 FACTORY_PROJECT_ID 로 정합니다")
        file_storage_service.set_setting("evolution_project_id", "")

    if data.deployment_mode is not None:
        if data.deployment_mode not in ("dry_run", "auto"):
            raise HTTPException(status_code=400, detail="deployment_mode는 dry_run 또는 auto만 가능합니다")
        try:
            from app.services.evolution_guardian import evolution_guardian
            constitution = evolution_guardian.load_constitution()
            constitution["deployment_mode"]["mode"] = data.deployment_mode
            evolution_guardian.save_constitution(constitution)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Constitution 업데이트 실패: {e}")

    settings_data = file_storage_service.load_settings()
    from app.core.identity import factory_project_id
    return {
        "l5_immune_enabled": str(settings_data.get("l5_immune_enabled", "false")).lower() == "true",
        "l5_immune_interval_minutes": int(settings_data.get("l5_immune_interval_minutes", "30")),
        "evolution_project_id": factory_project_id(),
        "message": "L5 설정이 업데이트되었습니다",
    }


@router.get("/prod-health-settings")
async def get_prod_health_settings():
    """prod 생존 감시 현황. 켜고 끄는 것은 프로젝트 편집에서 한다(전역 스위치 없음)."""
    from app.services.prod_health_monitor import prod_health_monitor
    from app.services.telegram_alert_service import resolve_credentials

    token, chat_id = resolve_credentials()
    try:
        targets = await prod_health_monitor.targets()
        target_names = [p.name for p in targets]
    except Exception as e:  # noqa: BLE001 — 조회 실패가 설정 화면을 막지 않는다
        logger.warning(f"Failed to list prod health targets: {e}")
        target_names = []

    return {
        "telegram_configured": bool(token),   # 토큰을 못 찾으면 알림이 안 간다 — UI에 드러낸다
        "chat_id": chat_id,
        "targets": target_names,
    }


@router.post("/prod-health-settings/test")
async def send_prod_health_test_alert():
    """테스트 알림 1통 발송.

    알림 시스템은 "설치했다"와 "실제로 도착한다"가 다른 사실이다. 장애를 기다리지 않고
    배선을 확인할 수 있어야 한다."""
    from app.services.telegram_alert_service import telegram_alert_service
    from app.services.prod_health_monitor import (
        prod_health_monitor,
        build_test_message,
        project_label,
    )

    try:
        targets = await prod_health_monitor.targets()
        labels = [project_label(p.name, p.id).replace(" PROD", "") for p in targets]
    except Exception as e:  # noqa: BLE001 — 목록을 못 읽어도 테스트 발송 자체는 해야 한다
        logger.warning(f"Failed to list prod health targets for test alert: {e}")
        labels = []

    ok = await telegram_alert_service.send(build_test_message(labels))
    if not ok:
        raise HTTPException(
            status_code=500,
            detail="텔레그램 전송에 실패했습니다. 서버 로그에서 [Telegram] 항목을 확인하세요.",
        )
    return {"message": "테스트 알림을 보냈습니다 (FACTORY_All)"}


class ProxySubdomainUpdate(BaseModel):
    sub_domain: str


@router.get("/proxy-subdomain/{project_id}")
async def get_proxy_subdomain(project_id: int, db: AsyncSession = Depends(get_db)):
    """Get proxy subdomain for a project"""
    result = await db.execute(
        text("SELECT sub_domain FROM proxy_subdomain_mapping WHERE project_id = :project_id"),
        {"project_id": project_id}
    )
    sub_domain = result.scalar_one_or_none()

    if not sub_domain:
        raise HTTPException(status_code=404, detail="Subdomain is not configured")

    return {"project_id": project_id, "sub_domain": sub_domain}


@router.put("/proxy-subdomain/{project_id}")
async def update_proxy_subdomain(
    project_id: int,
    data: ProxySubdomainUpdate,
    db: AsyncSession = Depends(get_db)
):
    """Update or create proxy subdomain for a project"""
    # Check if project exists
    project_result = await db.execute(
        select(Project).where(Project.id == project_id)
    )
    project = project_result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    # Check if subdomain is already taken by another project
    duplicate_result = await db.execute(
        text("""
            SELECT p.id, p.name
            FROM proxy_subdomain_mapping psm
            JOIN projects p ON psm.project_id = p.id
            WHERE psm.sub_domain = :sub_domain AND psm.project_id != :project_id
        """),
        {"sub_domain": data.sub_domain, "project_id": project_id}
    )
    duplicate = duplicate_result.first()

    if duplicate:
        raise HTTPException(
            status_code=409,
            detail=f"Subdomain '{data.sub_domain}' is already in use by project '{duplicate[1]}' (ID: {duplicate[0]})"
        )

    # Check if mapping exists for this project
    existing_result = await db.execute(
        text("SELECT id FROM proxy_subdomain_mapping WHERE project_id = :project_id"),
        {"project_id": project_id}
    )
    existing = existing_result.scalar_one_or_none()

    if existing:
        # Update existing mapping
        await db.execute(
            text("""
                UPDATE proxy_subdomain_mapping
                SET sub_domain = :sub_domain, updated_at = CURRENT_TIMESTAMP
                WHERE project_id = :project_id
            """),
            {"sub_domain": data.sub_domain, "project_id": project_id}
        )
    else:
        # Create new mapping
        await db.execute(
            text("""
                INSERT INTO proxy_subdomain_mapping (project_id, sub_domain)
                VALUES (:project_id, :sub_domain)
            """),
            {"project_id": project_id, "sub_domain": data.sub_domain}
        )

    await db.commit()

    return {"message": "Subdomain updated", "sub_domain": data.sub_domain}


@router.delete("/proxy-subdomain/{project_id}")
async def delete_proxy_subdomain(project_id: int, db: AsyncSession = Depends(get_db)):
    """Delete proxy subdomain mapping for a project"""
    # Check if mapping exists
    result = await db.execute(
        text("SELECT id FROM proxy_subdomain_mapping WHERE project_id = :project_id"),
        {"project_id": project_id}
    )
    existing = result.scalar_one_or_none()

    if not existing:
        raise HTTPException(status_code=404, detail="Subdomain mapping not found")

    # Delete mapping
    await db.execute(
        text("DELETE FROM proxy_subdomain_mapping WHERE project_id = :project_id"),
        {"project_id": project_id}
    )
    await db.commit()

    return {"message": "Subdomain mapping deleted"}


def _safe_parse_json_list(value) -> list:
    """Safely parse a JSON string into a list, returning [] on failure."""
    if not value:
        return []
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        logger.warning(f"Failed to parse modified_files JSON: {value!r}")
        return []


@router.get("/guide-update-history")
async def get_guide_update_history(db: AsyncSession = Depends(get_db)):
    """Get guide update history from guide_update_history table"""
    result = await db.execute(
        text("""
            SELECT id, updated_at, modified_files, summary, commit_hash, created_at
            FROM guide_update_history
            ORDER BY id DESC
            LIMIT 10
        """)
    )

    rows = result.fetchall()

    history = []
    for row in rows:
        history.append({
            "id": row[0],
            "updated_at": row[1].isoformat() if row[1] else None,
            "modified_files": _safe_parse_json_list(row[2]),
            "summary": row[3],
            "commit_hash": row[4],
            "created_at": row[5].isoformat() if row[5] else None
        })

    return history


# === Notification Email Endpoints ===

class NotificationEmailCreate(BaseModel):
    email: str


class NotificationEmailToggle(BaseModel):
    is_active: bool


@router.get("/notification-emails")
async def get_notification_emails(db: AsyncSession = Depends(get_db)):
    """Get all notification email addresses"""
    result = await db.execute(
        select(NotificationEmail).order_by(NotificationEmail.id.desc())
    )
    emails = result.scalars().all()
    return [
        {
            "id": e.id,
            "email": e.email,
            "is_active": e.is_active,
            "created_time": e.created_time.isoformat() if e.created_time else None,
        }
        for e in emails
    ]


@router.post("/notification-emails")
async def add_notification_email(data: NotificationEmailCreate, db: AsyncSession = Depends(get_db)):
    """Add a new notification email address"""
    email = data.email.strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="유효한 이메일 주소를 입력하세요")

    # Check duplicate
    existing = await db.execute(
        select(NotificationEmail).where(NotificationEmail.email == email)
    )
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="이미 등록된 이메일 주소입니다")

    new_email = NotificationEmail(email=email)
    db.add(new_email)
    await db.commit()
    await db.refresh(new_email)

    return {
        "id": new_email.id,
        "email": new_email.email,
        "is_active": new_email.is_active,
        "created_time": new_email.created_time.isoformat() if new_email.created_time else None,
    }


@router.put("/notification-emails/{email_id}")
async def toggle_notification_email(email_id: int, data: NotificationEmailToggle, db: AsyncSession = Depends(get_db)):
    """Toggle active status of a notification email"""
    result = await db.execute(
        select(NotificationEmail).where(NotificationEmail.id == email_id)
    )
    email = result.scalar_one_or_none()
    if not email:
        raise HTTPException(status_code=404, detail="이메일을 찾을 수 없습니다")

    email.is_active = data.is_active
    await db.commit()

    return {"id": email.id, "is_active": email.is_active}


@router.delete("/notification-emails/{email_id}")
async def delete_notification_email(email_id: int, db: AsyncSession = Depends(get_db)):
    """Delete a notification email address"""
    result = await db.execute(
        select(NotificationEmail).where(NotificationEmail.id == email_id)
    )
    email = result.scalar_one_or_none()
    if not email:
        raise HTTPException(status_code=404, detail="이메일을 찾을 수 없습니다")

    await db.delete(email)
    await db.commit()

    return {"message": "삭제되었습니다"}


# ------------------------------------------------------------------ LLM gateway ----
# Operator view of app/services/llm_gateway.py: whether the fleet is cooling down, how many
# model calls are in flight across every instance, and what the last 24h cost by phase.
# The cooldown can be set by hand ("pause the fleet's model use") and cleared ("the limit
# reset early") — the same row the gateway writes when it sees a real rate limit.


class LlmCooldownRequest(BaseModel):
    minutes: int = 15
    reason: str = "set by an operator"


@router.get("/llm-gateway")
async def llm_gateway_status(db: AsyncSession = Depends(get_db)):
    from app.services import llm_gateway

    cooling = await llm_gateway.cooldown_active()
    inflight = (await db.execute(text(
        "SELECT COUNT(*) FROM llm_calls WHERE status = 'running' "
        "AND (lease_expires_at IS NULL OR lease_expires_at > NOW())"))).scalar() or 0
    rows = (await db.execute(text(
        "SELECT phase_name, channel, COUNT(*) AS calls, "
        "SUM(status = 'rate_limited') AS rate_limited, SUM(status = 'refused') AS refused, "
        "ROUND(COALESCE(SUM(cost_usd), 0), 4) AS cost_usd, "
        "ROUND(AVG(duration_ms) / 1000, 1) AS avg_seconds "
        "FROM llm_calls WHERE started_at > DATE_SUB(NOW(), INTERVAL 1 DAY) "
        "GROUP BY phase_name, channel ORDER BY cost_usd DESC"))).mappings().all()
    return {
        "enabled": llm_gateway.gateway_enabled(),
        "max_inflight": llm_gateway.max_inflight(),
        "cooldown": {"until": str(cooling[0]), "reason": cooling[1]} if cooling else None,
        "inflight": int(inflight),
        "last_24h": [{k: (float(v) if hasattr(v, "is_finite") else v) for k, v in dict(r).items()} for r in rows],
        "total_cost_24h_usd": round(sum(float(r["cost_usd"] or 0) for r in rows), 4),
    }


@router.post("/llm-gateway/cooldown")
async def llm_gateway_set_cooldown(body: LlmCooldownRequest):
    from datetime import datetime, timedelta

    from app.services import llm_gateway
    from app.services.ticket_claim import worker_id

    if body.minutes < 1 or body.minutes > 24 * 60:
        raise HTTPException(status_code=400, detail="minutes must be between 1 and 1440")
    until = datetime.now() + timedelta(minutes=body.minutes)
    await llm_gateway.default_store().set_cooldown(until, body.reason[:500], f"admin@{worker_id()}")
    return {"cooldown_until": str(until)}


@router.get("/llm-gateway/cooldown")
async def llm_gateway_get_cooldown():
    """Just the cooldown — the Slack bot polls this every 30 s (`check_auth_once`); the status
    route above also aggregates 24 h of `llm_calls` on every call."""
    from app.services import llm_gateway

    cooling = await llm_gateway.cooldown_active()
    return {"cooldown": {"until": str(cooling[0]), "reason": cooling[1]} if cooling else None}


@router.delete("/llm-gateway/cooldown")
async def llm_gateway_clear_cooldown():
    from app.services import llm_gateway

    await llm_gateway.default_store().clear_cooldown()
    return {"cleared": True}


# The ledger as a page (/llm): what the gateway records — cost, latency, failures — was only
# reachable as the JSON above. These read `llm_calls` for the operator's screen; a ticket's
# rows link to its Langfuse trace when tracing is on (the trace has the prompts / answers, the
# ledger has every call — including the ones made while Langfuse was down).
_FAILED = "status NOT IN ('success', 'running')"
# `running` whose lease ran out: the process died before recording a result (kill -9, OOM) — no
# cost, no reason. Not a failure the gateway saw, but not "in flight" either; counted apart.
_ABANDONED = "(status = 'running' AND lease_expires_at <= NOW())"


def _hours(hours: int) -> int:
    if hours < 1 or hours > 24 * 90:
        raise HTTPException(status_code=400, detail="hours must be between 1 and 2160")
    return hours


def _num(v):
    return float(v) if hasattr(v, "is_finite") else v


def _rows(rows) -> list:
    return [{k: _num(v) for k, v in dict(r).items()} for r in rows]


@router.get("/llm-calls/summary")
async def llm_calls_summary(hours: int = 24, db: AsyncSession = Depends(get_db)):
    """Totals, per phase, and per time bucket (hour up to 48h, else day) for the last `hours`."""
    p = {"h": _hours(hours)}
    window = "started_at > DATE_SUB(NOW(), INTERVAL :h HOUR)"
    totals = (await db.execute(text(
        "SELECT COUNT(*) AS calls, ROUND(COALESCE(SUM(cost_usd), 0), 4) AS cost_usd, "
        f"COALESCE(SUM({_FAILED}), 0) AS failed, COALESCE(SUM(status = 'rate_limited'), 0) AS rate_limited, "
        f"COALESCE(SUM({_ABANDONED}), 0) AS abandoned, "
        "COALESCE(SUM(status = 'refused'), 0) AS refused, "
        "ROUND(AVG(duration_ms) / 1000, 1) AS avg_seconds, "
        "COUNT(DISTINCT ticket_id) AS tickets "
        f"FROM llm_calls WHERE {window}"), p)).mappings().one()
    by_phase = (await db.execute(text(
        "SELECT phase_name, channel, COUNT(*) AS calls, SUM(status = 'success') AS success, "
        f"SUM({_FAILED}) AS failed, SUM(status = 'rate_limited') AS rate_limited, "
        # `running` with a live lease is in flight; with an expired lease its process died before
        # recording a result (kill -9 etc.) — shown apart so it is not read as "still running"
        "SUM(status = 'running' AND (lease_expires_at IS NULL OR lease_expires_at > NOW())) AS running, "
        f"SUM({_ABANDONED}) AS abandoned, "
        "ROUND(COALESCE(SUM(cost_usd), 0), 4) AS cost_usd, "
        "ROUND(AVG(duration_ms) / 1000, 1) AS avg_seconds, ROUND(MAX(duration_ms) / 1000, 1) AS max_seconds, "
        "COALESCE(SUM(input_tokens), 0) AS input_tokens, COALESCE(SUM(output_tokens), 0) AS output_tokens "
        f"FROM llm_calls WHERE {window} GROUP BY phase_name, channel ORDER BY cost_usd DESC, calls DESC"),
        p)).mappings().all()
    bucket_fmt = "%Y-%m-%d %H:00" if hours <= 48 else "%Y-%m-%d"
    buckets = (await db.execute(text(
        f"SELECT DATE_FORMAT(started_at, '{bucket_fmt}') AS bucket, COUNT(*) AS calls, "
        f"ROUND(COALESCE(SUM(cost_usd), 0), 4) AS cost_usd, SUM({_FAILED}) AS failed "
        f"FROM llm_calls WHERE {window} GROUP BY bucket ORDER BY bucket"), p)).mappings().all()
    return {"hours": hours, "bucket": "hour" if hours <= 48 else "day",
            "totals": {k: _num(v) for k, v in dict(totals).items()},
            "by_phase": _rows(by_phase), "by_bucket": _rows(buckets)}


@router.get("/llm-calls/tickets")
async def llm_calls_by_ticket(hours: int = 24, limit: int = 20, db: AsyncSession = Depends(get_db)):
    """The most expensive tickets of the window, with their call / failure counts."""
    rows = (await db.execute(text(
        "SELECT c.ticket_id, t.title, p.name AS project_name, COUNT(*) AS calls, "
        f"ROUND(COALESCE(SUM(c.cost_usd), 0), 4) AS cost_usd, SUM(c.{_FAILED}) AS failed, "
        "ROUND(COALESCE(SUM(c.duration_ms), 0) / 1000, 1) AS model_seconds, "
        "MIN(c.started_at) AS first_at, MAX(c.started_at) AS last_at "
        "FROM llm_calls c LEFT JOIN tickets t ON t.id = c.ticket_id LEFT JOIN projects p ON p.id = t.project_id "
        "WHERE c.ticket_id IS NOT NULL AND c.started_at > DATE_SUB(NOW(), INTERVAL :h HOUR) "
        "GROUP BY c.ticket_id, t.title, p.name ORDER BY cost_usd DESC LIMIT :n"),
        {"h": _hours(hours), "n": max(1, min(limit, 200))})).mappings().all()
    return [{**r, "first_at": str(r["first_at"]), "last_at": str(r["last_at"])} for r in _rows(rows)]


@router.get("/llm-calls/ticket/{ticket_id}")
async def llm_calls_of_ticket(ticket_id: int, db: AsyncSession = Depends(get_db)):
    """Every call one ticket made, in order — and the link to its Langfuse trace."""
    import asyncio

    from app.services import llm_trace

    ticket = (await db.execute(text("SELECT id, title, status FROM tickets WHERE id = :t"),
                               {"t": ticket_id})).mappings().first()
    rows = (await db.execute(text(
        "SELECT id, phase_name, channel, model, worker_id, status, failure_kind, "
        "LEFT(failure_reason, 300) AS failure_reason, input_tokens, output_tokens, cost_usd, num_turns, "
        "duration_ms, started_at FROM llm_calls WHERE ticket_id = :t ORDER BY started_at, id"),
        {"t": ticket_id})).mappings().all()
    # a blocking HTTP lookup (cached after the first success) — off the event loop
    url = await asyncio.to_thread(llm_trace.ticket_trace_url, ticket_id)
    return {"ticket": dict(ticket) if ticket else None, "langfuse_url": url,
            "calls": [{**r, "started_at": str(r["started_at"])} for r in _rows(rows)]}


@router.get("/llm-calls/failures")
async def llm_calls_failures(hours: int = 24, limit: int = 50, db: AsyncSession = Depends(get_db)):
    """Recent calls that did not succeed (rate-limited, refused, failed …) or never recorded a
    result (abandoned `running`), newest first."""
    rows = (await db.execute(text(
        "SELECT id, phase_name, channel, ticket_id, project_id, model, worker_id, "
        f"CASE WHEN {_ABANDONED} THEN 'abandoned' ELSE status END AS status, failure_kind, "
        "LEFT(failure_reason, 300) AS failure_reason, duration_ms, started_at FROM llm_calls "
        f"WHERE ({_FAILED} OR {_ABANDONED}) AND started_at > DATE_SUB(NOW(), INTERVAL :h HOUR) "
        "ORDER BY started_at DESC, id DESC LIMIT :n"),
        {"h": _hours(hours), "n": max(1, min(limit, 500))})).mappings().all()
    return [{**r, "started_at": str(r["started_at"])} for r in _rows(rows)]



# ---------------------------------------------------------------- fleet / autoscaler ----

@router.get("/fleet")
async def fleet_status(db: AsyncSession = Depends(get_db)):
    """Every registered instance, what the queues need right now, and the autoscaler's
    recent actions (autoscaler.py / worker_registry.py). Any instance can answer."""
    from app.services import autoscaler, worker_registry

    cfg = autoscaler.AutoscaleConfig.from_env()
    snap = await autoscaler.read_snapshot()
    desired, why = autoscaler.desired_workers(snap, cfg)
    workers = await worker_registry.all_workers()
    fresh = [w for w in workers if (w["age"] or 0) <= worker_registry.STALE_AFTER_SECONDS]
    events = (await db.execute(text(
        "SELECT created_at, action, worker_id, desired, live, reason FROM autoscale_events "
        "ORDER BY id DESC LIMIT 20"))).mappings().all()
    return {
        "autoscale": {"enabled": cfg.enabled, "min": cfg.min_workers, "max": cfg.max_workers,
                      "scale_down_after_seconds": cfg.scale_down_after_seconds},
        "desired": desired,
        "why": why,
        "live": len(autoscaler.capacity_rows(fresh)),
        "workers": [{**w, "managed": bool(w["managed"])} for w in workers],
        "recent_events": [{**dict(e), "created_at": str(e["created_at"])} for e in events],
    }


@router.post("/fleet/{worker_id}/drain")
async def fleet_drain(worker_id: str):
    """Ask a worker to stop claiming, finish what it holds, and exit. Worker-role only."""
    from app.services import worker_registry

    if not await worker_registry.request_drain(worker_id, "admin request"):
        raise HTTPException(status_code=409, detail="not a running worker-role instance")
    return {"draining": worker_id}
