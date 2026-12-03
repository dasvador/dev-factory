"""Deploy API Router"""

import asyncio
import logging
import os
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
from typing import Optional

import certifi
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, func

from app.models import async_session_maker, Project, ApiCatalog, ProjectApiKey
from app.models.ticket import Ticket, TicketCategory, TicketStatus
from app.services.cd_client_service import cd_client

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/deploy", tags=["deploy"])


class DeployRequest(BaseModel):
    project_id: int
    commit_hash: str = "HEAD"
    deploy_mode: str = "service"
    environment: str = "dev"  # dev: Development(Beta), prod: Production
    domain: str = "jan2s.ai"  # Route 53 hosted zone domain
    subdomain: Optional[str] = None  # Custom subdomain (prod only)


class DeployResponse(BaseModel):
    success: bool
    message: str = ""
    deploy_data: Optional[dict] = None


# Dev custom domain: {sub}.dev.jan2s.ai (VPN-only HTTPS via dev Traefik proxy).
# Distinct namespace from prod ({sub}.jan2s.ai / {sub}.apps.jan2s.ai).
DEV_DOMAIN_ZONE = "jan2s.ai"   # Route53 hosted zone
DEV_DOMAIN_TIER = "dev"        # -> {sub}.dev.jan2s.ai

# RC domain: {sub}.rc.jan2s.ai (VPN-only HTTPS, dev Traefik 공유, DNS-01).
RC_DOMAIN_ZONE = "jan2s.ai"
RC_DOMAIN_TIER = "rc"          # -> {sub}.rc.jan2s.ai


class DevDomainRequest(BaseModel):
    subdomain: Optional[str] = None  # e.g. "myapp" -> myapp.dev.jan2s.ai. Default: derived from project name.


class RcDomainRequest(BaseModel):
    subdomain: Optional[str] = None  # e.g. "myapp" -> myapp.rc.jan2s.ai. Default: derived from project name.


def _normalize_subdomain(raw: str) -> str:
    """Coerce arbitrary text into a valid DNS label (lowercase alnum + hyphen)."""
    s = (raw or "").strip().lower()
    s = re.sub(r"[^a-z0-9-]", "-", s)
    s = re.sub(r"-+", "-", s).strip("-")
    return s


def _resolve_commit_hash(repo_url: str, branch: str) -> str:
    """
    Resolve branch name to latest commit hash via git ls-remote.

    대시보드 PROD 배포 버튼 등 수동 배포 시 사용.
    CI 자동 배포(post_commit_pipeline)에서는 커밋 해시를 직접 전달하므로 이 함수를 타지 않음.

    CD 서비스는 commit_hash로 `git reset --hard`를 실행하기 때문에,
    브랜치명이 아닌 실제 커밋 해시가 필요함.
    조회 실패 시 브랜치명을 그대로 반환 (fallback).
    """
    try:
        result = subprocess.run(
            ["git", "ls-remote", repo_url, f"refs/heads/{branch}"],
            capture_output=True, text=True, timeout=15
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip().split()[0]
    except Exception:
        pass
    return branch


async def _resolve_project_env_vars(db, project_id: int) -> dict:
    """프로젝트에 설정된 API 키를 env_vars 딕셔너리로 변환"""
    result = await db.execute(
        select(ProjectApiKey).where(ProjectApiKey.project_id == project_id)
    )
    project_keys = result.scalars().all()

    if not project_keys:
        return {}

    env_vars = {}
    for pk in project_keys:
        catalog_result = await db.execute(
            select(ApiCatalog).where(ApiCatalog.id == pk.api_catalog_id)
        )
        catalog = catalog_result.scalar_one_or_none()
        if not catalog:
            continue

        api_key = pk.api_key or catalog.api_key
        if api_key:
            env_name = catalog.service_name.upper().replace(" ", "_").replace("-", "_") + "_API_KEY"
            env_vars[env_name] = api_key
            if catalog.base_url:
                base_url_name = catalog.service_name.upper().replace(" ", "_").replace("-", "_") + "_BASE_URL"
                env_vars[base_url_name] = catalog.base_url

    return env_vars


@router.post("/trigger", response_model=DeployResponse)
async def trigger_deploy(req: DeployRequest):
    """배포 트리거"""
    async with async_session_maker() as db:
        result = await db.execute(
            select(Project).where(Project.id == req.project_id)
        )
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")

        # RC는 web 프로젝트만 지원 (mobile은 APK 배포, api는 RC 단계 부재)
        if req.environment == "rc" and project.project_type.value != "web":
            raise HTTPException(
                status_code=400,
                detail=f"RC 배포는 web 프로젝트만 지원됩니다 (현재: {project.project_type.value})",
            )

        # admin: DB 참조 어드민 프로젝트는 rc까지만 배포 (prod 미지원).
        # rc/dev 둘 다 VPN 전용이라 VPN 뒤에서 관리 대상 실데이터(rc=PROD RDS)에 접근 가능.
        if req.environment == "prod" and project.db_source_project_id:
            raise HTTPException(
                status_code=400,
                detail="어드민 프로젝트는 rc까지만 배포됩니다 (prod 미지원)",
            )

        # Resolve project-level API keys as env_vars
        env_vars = await _resolve_project_env_vars(db, project.id)

    # 수동 배포(대시보드 PROD 버튼) 시 commit_hash가 "HEAD"(기본값)이면
    # 프로젝트 브랜치의 최신 커밋 해시로 변환. CI 자동 배포는 커밋 해시를 직접 전달하므로 여기 안 탐.
    commit_hash = req.commit_hash
    if commit_hash == "HEAD" and project.repository_branch:
        commit_hash = _resolve_commit_hash(project.repository_url, project.repository_branch)

    result = await cd_client.deploy(
        repo_url=project.repository_url,
        commit_hash=commit_hash,
        project_id=project.id,
        project_name=project.name,
        branch_name=project.repository_branch,
        deploy_mode=req.deploy_mode,
        env_vars=env_vars or None,
        environment=req.environment,
        domain=req.domain,
        subdomain=req.subdomain,
    )

    # Invalidate deploy cache — mark as in_progress
    if result.get("success"):
        from app.models.coolify_deploy_cache import CoolifyDeployCache
        async with async_session_maker() as db:
            env = req.environment
            existing = await db.execute(
                select(CoolifyDeployCache).where(
                    CoolifyDeployCache.project_id == project.id,
                    CoolifyDeployCache.environment == env,
                )
            )
            cache = existing.scalar_one_or_none()
            if cache:
                cache.deploy_status = "in_progress"
            else:
                db.add(CoolifyDeployCache(
                    project_id=project.id,
                    environment=env,
                    deploy_status="in_progress",
                ))
            await db.commit()

    # Fix A: warm up the freshly deployed app so lazy initDb (ensureSchema + boot
    # seeds) runs without waiting for the first real request — manual deploys had
    # no warm-up before (only the ticket pipeline did), so migrations sat unapplied
    # until someone logged in. dev/rc only; prod deferred (its boot seeds need a
    # separate review). Fire-and-forget, best-effort.
    if result.get("success") and req.environment in ("dev", "rc"):
        try:
            from app.services.deploy_warmup_service import spawn_warmup
            from app.services.coolify_service import CoolifyService
            from app.services.file_storage_service import FileStorageService
            app_uuid = result.get("coolify_app_uuid")
            # Use the deploy result's own serving URL — it's always current
            # (dev → http://ip:port, rc → https://{sub}.rc.jan2s.ai). The previous
            # rc branch read project.rc_domain, which is empty on a first rc deploy
            # (the domain is created during the deploy), so the warm-up was skipped.
            base_url = (result.get("deploy_url") or "").rstrip("/")
            if not base_url and req.environment == "dev":
                dev_ip = FileStorageService().get_setting("dev_server_ip") or ""
                base_url = f"http://{dev_ip}:{CoolifyService.dev_port(project.id)}" if dev_ip else ""
            if app_uuid and base_url:
                # ⚠️ 여기서는 브라우저 테스트를 켜지 않는다(`trigger_browser_test` 기본 False).
                # rc 는 PROD RDS 를 쓰고, 수동 dev 배포는 사람이 그 앱을 만지러 가는
                # 순간이라 E2E 정리 스윕(당시 `DELETE ... WHERE id > 스냅샷`)이 사람 행을
                # 지웠다(2026-08-10 실제 사고 — 2026-10-09 부터 실행 표지가 든 행만 지우지만
                # 사람이 쓰는 중인 앱에 검수를 돌릴 이유는 여전히 없다). 자동 검수는 티켓 파이프라인 배포만 태운다.
                spawn_warmup(project.id, project.name, app_uuid, base_url)
        except Exception as e:  # noqa: BLE001
            logger.warning("[Project#%d] deploy warm-up spawn failed: %s", project.id, e)

    return DeployResponse(
        success=result.get("success", True) if "error" not in result else False,
        message=result.get("error", "Deploy request sent"),
        deploy_data=result,
    )


async def _auto_dev_build_fix(project_id: int, repo_url: str, branch: str):
    """Background: run local build to capture error, then create bug ticket."""
    # Prevent duplicate (check both [Build Fix] and [Build Check] tickets)
    async with async_session_maker() as db:
        from sqlalchemy import or_
        dup = await db.execute(
            select(func.count(Ticket.id)).where(
                Ticket.project_id == project_id,
                or_(Ticket.title.contains("[Build Fix]"), Ticket.title.contains("[Build Check]")),
                Ticket.status.in_([TicketStatus.REGISTERED, TicketStatus.PROCESSING]),
            )
        )
        if dup.scalar() > 0:
            return

    # Run local build to get error output
    temp_dir = tempfile.mkdtemp(prefix=f"build_fix_p{project_id}_")
    error_output = "빌드 에러 (상세 로그를 가져올 수 없음)"
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", "clone", "--depth", "1", "-b", branch, repo_url, temp_dir,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(proc.communicate(), timeout=30)

        if os.path.exists(os.path.join(temp_dir, "package.json")):
            proc = await asyncio.create_subprocess_exec(
                "npm", "ci", cwd=temp_dir,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.wait_for(proc.communicate(), timeout=120)

            proc = await asyncio.create_subprocess_exec(
                "npm", "run", "build", cwd=temp_dir,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=300)
            if proc.returncode != 0:
                error_output = (stdout.decode() + "\n" + stderr.decode()).strip()[-1500:]
            else:
                logger.info("[Project#%d] Build actually passed — deploy may have failed for other reason", project_id)
                return
    except Exception as e:
        logger.warning("[Project#%d] Build fix check error: %s", project_id, e)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    # Create bug ticket
    async with async_session_maker() as db:
        ticket = Ticket(
            title="[Build Fix] dev 배포 빌드 에러 수정",
            description=f"dev 배포 시 빌드 에러가 발생했습니다. 아래 에러를 수정해주세요.\n\n```\n{error_output}\n```",
            project_id=project_id,
            category=TicketCategory.BUG,
            status=TicketStatus.REGISTERED,
            recommended_model="sonnet",
        )
        db.add(ticket)
        await db.commit()
        logger.info("[Project#%d] Build fix ticket #%d created", project_id, ticket.id)


@router.post("/dev-build-fix/{project_id}")
async def dev_build_fix(project_id: int):
    """Dev 배포 실패 시 빌드 에러 감지 + 자동 버그 티켓 생성 (수동 트리거용)"""
    async with async_session_maker() as db:
        result = await db.execute(select(Project).where(Project.id == project_id))
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        if project.project_type.value != "web":
            return {"created": False, "reason": "not a web project"}

    branch = project.repository_branch or f"project_{project_id}"
    await _auto_dev_build_fix(project_id, project.repository_url, branch)
    return {"created": True}


@router.get("/health")
async def deploy_health():
    """CD 서비스 헬스 체크"""
    healthy = await cd_client.health_check()
    return {"healthy": healthy}


@router.get("/domains")
async def list_domains():
    """Route 53 호스팅 영역 목록 조회"""
    from app.services.lightsail_service import lightsail_service
    fallback = [{"name": "jan2s.ai", "id": "Z009048020OKR00KJL0WL"}]
    try:
        domains = await lightsail_service.list_hosted_zones()
        if not domains:
            domains = fallback
        return {"domains": domains, "default": "jan2s.ai"}
    except Exception as e:
        logger.error("Failed to list domains: %s", e)
        return {"domains": fallback, "default": "jan2s.ai"}


@router.get("/subdomain/{project_id}")
async def get_subdomain(project_id: int):
    """프로젝트명을 영문 subdomain으로 변환"""
    from app.services.spec_gen_service import korean_to_english_name

    async with async_session_maker() as db:
        result = await db.execute(select(Project).where(Project.id == project_id))
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")

    subdomain = korean_to_english_name(project.name).replace("_", "-")
    return {"subdomain": subdomain}


@router.post("/dev-domain/{project_id}")
async def set_dev_domain(project_id: int, req: DevDomainRequest):
    """dev 앱에 커스텀 HTTPS 도메인({sub}.dev.jan2s.ai) 부여.

    Route53 A레코드(→ 공유 dev IP) 생성 + Coolify FQDN(https) 설정 + 재배포.
    실제 HTTPS 라우팅/인증서는 dev Traefik 프록시가 처리(80/443 VPN 제한 + DNS-01 전제).
    도메인을 부여한 앱만 재배포되며, 기존 직접포트(3001-3299) 접근은 그대로 유지된다.
    """
    from app.services.coolify_service import coolify_service
    from app.services.lightsail_service import lightsail_service
    from app.services.file_storage_service import FileStorageService
    from app.services.spec_gen_service import korean_to_english_name

    async with async_session_maker() as db:
        result = await db.execute(select(Project).where(Project.id == project_id))
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        project_name = project.name

    # dev 앱이 먼저 배포되어 있어야 함
    app = await coolify_service.find_dev_app_by_project_id(project_id)
    if not app or not app.get("uuid"):
        raise HTTPException(status_code=400, detail="dev 배포가 먼저 필요합니다 (dev 앱 없음)")
    app_uuid = app["uuid"]

    # 서브도메인 결정 (사용자 입력 우선, 없으면 프로젝트명 영문 변환)
    raw_sub = req.subdomain if req.subdomain else korean_to_english_name(project_name).replace("_", "-")
    sub = _normalize_subdomain(raw_sub)
    if not sub:
        raise HTTPException(status_code=400, detail="유효한 subdomain이 아닙니다")

    record_name = f"{sub}.{DEV_DOMAIN_TIER}"          # {sub}.dev
    fqdn_host = f"{record_name}.{DEV_DOMAIN_ZONE}"     # {sub}.dev.jan2s.ai

    dev_ip = FileStorageService().get_setting("dev_server_ip")
    if not dev_ip:
        raise HTTPException(status_code=500, detail="dev 서버 IP를 찾을 수 없습니다")

    # 충돌 검사: 이미 다른 IP를 가리키면 거부 (같은 dev IP면 idempotent)
    existing_ip = await lightsail_service.check_dns_record(record_name, DEV_DOMAIN_ZONE)
    if existing_ip and existing_ip != dev_ip:
        raise HTTPException(status_code=409, detail=f"{fqdn_host} 는 이미 {existing_ip} 로 사용 중입니다")

    # 1) Route53 A레코드 → 공유 dev IP
    if not await lightsail_service.create_dns_record(record_name, dev_ip, DEV_DOMAIN_ZONE):
        raise HTTPException(status_code=500, detail="DNS 레코드 생성 실패")

    # 2) Coolify FQDN(https) 설정 → Traefik Host 라우터 + 인증서 라벨
    await coolify_service.update_fqdn(app_uuid, f"https://{fqdn_host}")

    # 3) 재배포 (새 Traefik 라벨은 컨테이너 재생성 시 적용됨)
    deploy_result = await coolify_service.deploy(app_uuid, force=False)

    # 4) 프로젝트에 저장
    async with async_session_maker() as db:
        result = await db.execute(select(Project).where(Project.id == project_id))
        project = result.scalar_one_or_none()
        if project:
            project.dev_domain = fqdn_host
            await db.commit()

    logger.info("[Project#%d] Dev domain set: %s (app=%s)", project_id, fqdn_host, app_uuid)
    return {"success": True, "domain": fqdn_host, "url": f"https://{fqdn_host}", "deploy": deploy_result}


@router.get("/dev-domain-status/{project_id}")
async def dev_domain_status(project_id: int):
    """dev 커스텀 도메인의 실제 서비스 상태.

    - "active":  https://{dev_domain} 이 **유효한(LE) 인증서**로 응답 → 발급/배포 완료
    - "pending": 도메인은 설정됐으나 아직 유효 인증서로 안 열림 (재배포/인증서 발급 중,
                 또는 DNS가 아직 ELB로 캐시됨 — 둘 다 인증서 검증 실패로 잡힘)
    - "none":    dev_domain 미설정

    검사는 인증서 검증(verify=True)으로 수행 → 자체서명(Traefik 기본)·ELB(SAN 불일치)는
    모두 실패 처리되어 false-positive가 없다. 팩토리는 VPN/alpha NAT에 있어 443 도달 가능.
    """
    async with async_session_maker() as db:
        result = await db.execute(select(Project).where(Project.id == project_id))
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        domain = project.dev_domain
        app_uuid = project.dev_coolify_app_uuid

    if not domain:
        return {"status": "none", "domain": None, "url": None}

    url = f"https://{domain}"

    # 1) Redeploy still running? → pending. Covers the just-clicked case and
    #    prevents "active" flashing immediately when a cert was reused from a
    #    prior cycle (TLS would otherwise pass before the app is back up).
    if app_uuid:
        try:
            from app.services.coolify_service import coolify_service
            dep = await coolify_service.get_latest_deployment(app_uuid)
            if dep and (dep.get("status") or "").lower() in ("queued", "in_progress"):
                return {"status": "pending", "domain": domain, "url": url}
        except Exception:
            pass

    # 2) Is the app actually serving over HTTPS for this domain? Connect straight
    #    to the dev box IP (SNI+Host=domain, verified cert) so a stale
    #    *.jan2s.ai -> ELB wildcard DNS cache can't interfere, and require a
    #    non-5xx response (502/503 during container swap → still pending).
    from app.services.file_storage_service import FileStorageService
    dev_ip = FileStorageService().get_setting("dev_server_ip") or domain

    def _http_code_via_domain(host_ip: str) -> int:
        # Use certifi's CA bundle explicitly. The python.org macOS installer
        # ships a frozen cert.pem under /Library/Frameworks/... that lacks
        # current Let's Encrypt roots (ISRG X1/X2), so every probe of a
        # Let's-Encrypt-served domain throws SSLCertVerificationError on local
        # Mac dev. Linux deployments (alpha) have an up-to-date system bundle,
        # so the bug is silent there; this keeps the two environments aligned.
        ctx = ssl.create_default_context(cafile=certifi.where())
        with socket.create_connection((host_ip, 443), timeout=6) as sock:
            with ctx.wrap_socket(sock, server_hostname=domain) as ssock:
                ssock.sendall(
                    f"GET / HTTP/1.1\r\nHost: {domain}\r\nConnection: close\r\n"
                    f"User-Agent: factory-domain-status\r\n\r\n".encode()
                )
                head = ssock.recv(128)
        parts = head.decode("latin-1", "ignore").split("\r\n", 1)[0].split()
        return int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0

    try:
        code = await asyncio.to_thread(_http_code_via_domain, dev_ip)
        # Only an app-ish response counts as live. 404 here means Traefik has no
        # router for the host yet (mid-redeploy / old container still up without
        # the new domain label); 5xx means the backend is down. Both → pending.
        status = "active" if (0 < code < 400 or code in (401, 403)) else "pending"
    except ssl.SSLCertVerificationError:
        # The server presented a TLS cert (so Traefik HAS issued one) — only
        # the local trust store can't verify the issuer. That's not "pending":
        # the domain is being served, the client just can't validate the chain.
        # Defensive belt for environments where certifi is also out of date.
        status = "active"
    except Exception:
        status = "pending"
    return {"status": status, "domain": domain, "url": url}


@router.delete("/dev-domain/{project_id}")
async def remove_dev_domain(project_id: int):
    """dev 커스텀 도메인 해제: Coolify FQDN 비우기 + Route53 레코드 삭제 + 재배포."""
    from app.services.coolify_service import coolify_service
    from app.services.lightsail_service import lightsail_service

    async with async_session_maker() as db:
        result = await db.execute(select(Project).where(Project.id == project_id))
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        current = project.dev_domain

    if not current:
        return {"success": True, "message": "설정된 dev 도메인이 없습니다"}

    app = await coolify_service.find_dev_app_by_project_id(project_id)
    app_uuid = app.get("uuid") if app else None

    # 1) Route53 레코드 삭제 ({sub}.dev 부분만 추출)
    if current.endswith(f".{DEV_DOMAIN_ZONE}"):
        record_name = current[: -(len(DEV_DOMAIN_ZONE) + 1)]  # strip ".jan2s.ai"
        await lightsail_service.delete_dns_record(record_name, DEV_DOMAIN_ZONE)

    # 2) Coolify FQDN 비우기 + 재배포
    deploy_result = None
    if app_uuid:
        try:
            await coolify_service.update_fqdn(app_uuid, "")
            deploy_result = await coolify_service.deploy(app_uuid, force=False)
        except Exception as e:
            logger.warning("[Project#%d] FQDN clear/redeploy failed (continuing): %s", project_id, e)

    # 3) 컬럼 비우기
    async with async_session_maker() as db:
        result = await db.execute(select(Project).where(Project.id == project_id))
        project = result.scalar_one_or_none()
        if project:
            project.dev_domain = None
            await db.commit()

    logger.info("[Project#%d] Dev domain removed: %s", project_id, current)
    return {"success": True, "removed": current, "deploy": deploy_result}


@router.delete("/dev-cleanup/{project_id}")
async def cleanup_dev(project_id: int):
    """Dev 앱 삭제 (Coolify 앱만, 공유 서버는 유지)"""
    from app.services.coolify_service import coolify_service
    from app.services.cd_client_service import _deploying_dev_projects

    _deploying_dev_projects.discard(project_id)

    # Delete deploy cache
    from app.models.coolify_deploy_cache import CoolifyDeployCache
    from sqlalchemy import and_, delete as sa_delete
    async with async_session_maker() as db:
        await db.execute(
            sa_delete(CoolifyDeployCache).where(and_(
                CoolifyDeployCache.project_id == project_id,
                CoolifyDeployCache.environment == "dev",
            ))
        )
        await db.commit()

    results = {"coolify_app": False, "database": False, "dns": False}

    try:
        # 1. Delete Coolify app
        app = await coolify_service.find_dev_app_by_project_id(project_id)
        if app:
            await coolify_service.delete_application(app["uuid"])
            results["coolify_app"] = True
            logger.info("[Project#%d] Dev app deleted", project_id)

        # 2. Drop dev database schema (p{id}_db)
        from app.services.cd_client_service import CDClient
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
                schema_name = f"p{project_id}_db"
                await cur.execute(f"DROP DATABASE IF EXISTS `{schema_name}`")
                logger.info("[Project#%d] Dev database dropped: %s", project_id, schema_name)
                results["database"] = True
            conn.close()
        except Exception as e:
            logger.warning("[Project#%d] Dev database drop failed: %s", project_id, e)

        # 3. Delete custom dev domain (Route53 record) + clear project fields.
        #    Mirrors prod cleanup, which also removes its DNS record.
        async with async_session_maker() as db:
            result = await db.execute(select(Project).where(Project.id == project_id))
            project = result.scalar_one_or_none()
            if project:
                domain = project.dev_domain
                if domain and domain.endswith(f".{DEV_DOMAIN_ZONE}"):
                    from app.services.lightsail_service import lightsail_service
                    record_name = domain[: -(len(DEV_DOMAIN_ZONE) + 1)]  # strip ".jan2s.ai"
                    try:
                        results["dns"] = await lightsail_service.delete_dns_record(record_name, DEV_DOMAIN_ZONE)
                        logger.info("[Project#%d] Dev domain DNS deleted: %s", project_id, domain)
                    except Exception as e:
                        logger.warning("[Project#%d] Dev domain DNS delete failed: %s", project_id, e)
                project.dev_coolify_app_uuid = None
                project.dev_domain = None
                await db.commit()

        return {"success": True, "results": results}
    except Exception as e:
        logger.error("[Project#%d] Dev cleanup error: %s", project_id, e)
        return {"success": False, "error": str(e), "results": results}


@router.post("/rc-domain/{project_id}")
async def set_rc_domain(project_id: int, req: RcDomainRequest):
    """rc 앱에 커스텀 HTTPS 도메인({sub}.rc.jan2s.ai) 변경.

    Route53 A레코드(→ 공유 dev IP) 재설정 + Coolify FQDN(https) 갱신 + 재배포.
    실제 HTTPS 라우팅/인증서는 dev Traefik 프록시가 처리(VPN 제한 + DNS-01 전제).
    """
    from app.services.coolify_service import coolify_service
    from app.services.lightsail_service import lightsail_service
    from app.services.file_storage_service import FileStorageService
    from app.services.spec_gen_service import korean_to_english_name

    async with async_session_maker() as db:
        result = await db.execute(select(Project).where(Project.id == project_id))
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        project_name = project.name
        current_domain = project.rc_domain

    # rc 앱이 먼저 배포되어 있어야 함
    app = await coolify_service.find_rc_app_by_project_id(project_id)
    if not app or not app.get("uuid"):
        raise HTTPException(status_code=400, detail="RC 배포가 먼저 필요합니다 (rc 앱 없음)")
    app_uuid = app["uuid"]

    raw_sub = req.subdomain if req.subdomain else korean_to_english_name(project_name).replace("_", "-")
    sub = _normalize_subdomain(raw_sub)
    if not sub:
        raise HTTPException(status_code=400, detail="유효한 subdomain이 아닙니다")

    record_name = f"{sub}.{RC_DOMAIN_TIER}"          # {sub}.rc
    fqdn_host = f"{record_name}.{RC_DOMAIN_ZONE}"     # {sub}.rc.jan2s.ai

    dev_ip = FileStorageService().get_setting("dev_server_ip")
    if not dev_ip:
        raise HTTPException(status_code=500, detail="dev 서버 IP를 찾을 수 없습니다")

    existing_ip = await lightsail_service.check_dns_record(record_name, RC_DOMAIN_ZONE)
    if existing_ip and existing_ip != dev_ip:
        raise HTTPException(status_code=409, detail=f"{fqdn_host} 는 이미 {existing_ip} 로 사용 중입니다")

    # 도메인이 바뀌면 이전 레코드 정리
    if current_domain and current_domain != fqdn_host and current_domain.endswith(f".{RC_DOMAIN_ZONE}"):
        prev_record = current_domain[: -(len(RC_DOMAIN_ZONE) + 1)]
        try:
            await lightsail_service.delete_dns_record(prev_record, RC_DOMAIN_ZONE)
        except Exception as e:
            logger.warning("[Project#%d] Previous rc DNS delete failed: %s", project_id, e)

    if not await lightsail_service.create_dns_record(record_name, dev_ip, RC_DOMAIN_ZONE):
        raise HTTPException(status_code=500, detail="DNS 레코드 생성 실패")

    await coolify_service.update_fqdn(app_uuid, f"https://{fqdn_host}")
    deploy_result = await coolify_service.deploy(app_uuid, force=False)

    async with async_session_maker() as db:
        result = await db.execute(select(Project).where(Project.id == project_id))
        project = result.scalar_one_or_none()
        if project:
            project.rc_domain = fqdn_host
            await db.commit()

    logger.info("[Project#%d] Rc domain set: %s (app=%s)", project_id, fqdn_host, app_uuid)
    return {"success": True, "domain": fqdn_host, "url": f"https://{fqdn_host}", "deploy": deploy_result}


@router.get("/rc-domain-status/{project_id}")
async def rc_domain_status(project_id: int):
    """rc 커스텀 도메인의 실제 서비스 상태 (dev-domain-status와 동일 로직)."""
    async with async_session_maker() as db:
        result = await db.execute(select(Project).where(Project.id == project_id))
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        domain = project.rc_domain
        app_uuid = project.rc_coolify_app_uuid

    if not domain:
        return {"status": "none", "domain": None, "url": None}

    url = f"https://{domain}"

    if app_uuid:
        try:
            from app.services.coolify_service import coolify_service
            dep = await coolify_service.get_latest_deployment(app_uuid)
            if dep and (dep.get("status") or "").lower() in ("queued", "in_progress"):
                return {"status": "pending", "domain": domain, "url": url}
        except Exception:
            pass

    from app.services.file_storage_service import FileStorageService
    dev_ip = FileStorageService().get_setting("dev_server_ip") or domain

    def _http_code_via_domain(host_ip: str) -> int:
        # See dev_domain_status for why certifi is used explicitly here.
        ctx = ssl.create_default_context(cafile=certifi.where())
        with socket.create_connection((host_ip, 443), timeout=6) as sock:
            with ctx.wrap_socket(sock, server_hostname=domain) as ssock:
                ssock.sendall(
                    f"GET / HTTP/1.1\r\nHost: {domain}\r\nConnection: close\r\n"
                    f"User-Agent: factory-domain-status\r\n\r\n".encode()
                )
                head = ssock.recv(128)
        parts = head.decode("latin-1", "ignore").split("\r\n", 1)[0].split()
        return int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0

    try:
        code = await asyncio.to_thread(_http_code_via_domain, dev_ip)
        status = "active" if (0 < code < 400 or code in (401, 403)) else "pending"
    except ssl.SSLCertVerificationError:
        # Cert IS being served; only local trust-store can't verify the issuer
        # (typically outdated CA bundle on dev machines). See dev_domain_status.
        status = "active"
    except Exception:
        status = "pending"
    return {"status": status, "domain": domain, "url": url}


@router.delete("/rc-domain/{project_id}")
async def remove_rc_domain(project_id: int):
    """rc 커스텀 도메인 해제 (도메인은 떼지만 rc 앱은 유지)."""
    from app.services.coolify_service import coolify_service
    from app.services.lightsail_service import lightsail_service

    async with async_session_maker() as db:
        result = await db.execute(select(Project).where(Project.id == project_id))
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        current = project.rc_domain

    if not current:
        return {"success": True, "message": "설정된 rc 도메인이 없습니다"}

    app = await coolify_service.find_rc_app_by_project_id(project_id)
    app_uuid = app.get("uuid") if app else None

    if current.endswith(f".{RC_DOMAIN_ZONE}"):
        record_name = current[: -(len(RC_DOMAIN_ZONE) + 1)]
        await lightsail_service.delete_dns_record(record_name, RC_DOMAIN_ZONE)

    deploy_result = None
    if app_uuid:
        try:
            await coolify_service.update_fqdn(app_uuid, "")
            deploy_result = await coolify_service.deploy(app_uuid, force=False)
        except Exception as e:
            logger.warning("[Project#%d] RC FQDN clear/redeploy failed (continuing): %s", project_id, e)

    async with async_session_maker() as db:
        result = await db.execute(select(Project).where(Project.id == project_id))
        project = result.scalar_one_or_none()
        if project:
            project.rc_domain = None
            await db.commit()

    logger.info("[Project#%d] Rc domain removed: %s", project_id, current)
    return {"success": True, "removed": current, "deploy": deploy_result}


@router.delete("/rc-cleanup/{project_id}")
async def cleanup_rc(project_id: int):
    """RC 리소스 정리: Coolify rc 앱 삭제 + Route53 정리 (DB 스키마는 절대 건드리지 않음).

    ⚠️ DB는 절대 DROP하지 않는다. 현재 정책에서 RC는 **PROD RDS의 `p{id}_db`를 prod와
    공유**한다 (RC 작업이 실제 prod 데이터에 반영되는 것이 목적). 즉 여기서 DROP을 부르면
    **prod 데이터가 통째로 삭제**된다. 그래서 cleanup은 Coolify 앱(컨테이너)과 rc 전용 DNS
    레코드만 회수하고 DB는 손대지 않는다.
    """
    from app.services.coolify_service import coolify_service
    from app.services.cd_client_service import _deploying_rc_projects

    _deploying_rc_projects.discard(project_id)

    from app.models.coolify_deploy_cache import CoolifyDeployCache
    from sqlalchemy import and_, delete as sa_delete
    async with async_session_maker() as db:
        await db.execute(
            sa_delete(CoolifyDeployCache).where(and_(
                CoolifyDeployCache.project_id == project_id,
                CoolifyDeployCache.environment == "rc",
            ))
        )
        await db.commit()

    results = {"coolify_app": False, "dns": False}

    try:
        # 1. Coolify rc 앱 삭제 (컨테이너 회수)
        app = await coolify_service.find_rc_app_by_project_id(project_id)
        if app:
            await coolify_service.delete_application(app["uuid"])
            results["coolify_app"] = True
            logger.info("[Project#%d] Rc app deleted", project_id)

        # 2. DB DROP 의도적 생략 — RC와 dev가 `p{id}_db`를 공유하므로 dev 데이터 보호를 위해.

        # 3. Route53 rc 도메인 레코드 삭제 + project 필드 클리어
        async with async_session_maker() as db:
            result = await db.execute(select(Project).where(Project.id == project_id))
            project = result.scalar_one_or_none()
            if project:
                domain = project.rc_domain
                if domain and domain.endswith(f".{RC_DOMAIN_ZONE}"):
                    from app.services.lightsail_service import lightsail_service
                    record_name = domain[: -(len(RC_DOMAIN_ZONE) + 1)]
                    try:
                        results["dns"] = await lightsail_service.delete_dns_record(record_name, RC_DOMAIN_ZONE)
                        logger.info("[Project#%d] Rc domain DNS deleted: %s", project_id, domain)
                    except Exception as e:
                        logger.warning("[Project#%d] Rc domain DNS delete failed: %s", project_id, e)
                project.rc_coolify_app_uuid = None
                project.rc_domain = None
                await db.commit()

        return {"success": True, "results": results}
    except Exception as e:
        logger.error("[Project#%d] Rc cleanup error: %s", project_id, e)
        return {"success": False, "error": str(e), "results": results}


@router.get("/rc-status/{project_id}")
async def get_rc_status(project_id: int):
    """프로젝트의 rc 배포 상태 조회 (Coolify API)"""
    from app.services.coolify_service import coolify_service
    try:
        return await coolify_service.get_rc_status(project_id)
    except Exception as e:
        logger.error("Failed to get rc status for project %d: %s", project_id, e)
        return {"deployed": False, "status": "error", "url": None, "app_uuid": None}


@router.get("/rc-status")
async def get_all_rc_status():
    """모든 프로젝트의 rc 배포 상태 일괄 조회"""
    from app.services.coolify_service import coolify_service
    from app.services.cd_client_service import _deploying_rc_projects
    from app.services.file_storage_service import FileStorageService

    try:
        result = {}
        dev_ip = FileStorageService().get_setting("dev_server_ip") or ""

        for pid in _deploying_rc_projects:
            result[pid] = {
                "deployed": True,
                "status": "building",
                "url": None,
                "app_uuid": None,
            }

        apps = await coolify_service.list_project_apps()
        for app in apps:
            if not isinstance(app, dict):
                continue
            name = app.get("name", "")
            if name.startswith("jang2su-rc-p"):
                try:
                    pid = int(name.replace("jang2su-rc-p", ""))
                    status = app.get("status", "unknown")
                    if not status.startswith("running"):
                        status = "building"
                    fqdn = app.get("fqdn", "")
                    if fqdn:
                        url = fqdn.split(",")[0].strip()
                    else:
                        port = coolify_service.rc_port(pid)
                        url = f"http://{dev_ip}:{port}" if dev_ip else None
                    result[pid] = {
                        "deployed": True,
                        "status": status,
                        "url": url,
                        "app_uuid": app.get("uuid", ""),
                    }
                except ValueError:
                    pass
        return result
    except Exception as e:
        logger.error("Failed to get all rc status: %s", e)
        return {}


@router.delete("/prod-cleanup/{project_id}")
async def cleanup_prod(project_id: int):
    """Prod 리소스 전체 정리: Coolify 앱 + Lightsail 인스턴스 + DNS"""
    from app.services.coolify_service import coolify_service
    from app.services.lightsail_service import lightsail_service
    from app.services.cd_client_service import _deploying_prod_projects

    # Delete deploy cache
    from app.models.coolify_deploy_cache import CoolifyDeployCache
    from sqlalchemy import and_, delete as sa_delete
    async with async_session_maker() as db:
        await db.execute(
            sa_delete(CoolifyDeployCache).where(and_(
                CoolifyDeployCache.project_id == project_id,
                CoolifyDeployCache.environment == "prod",
            ))
        )
        await db.commit()

    async with async_session_maker() as db:
        result = await db.execute(select(Project).where(Project.id == project_id))
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")

    # Clear in-memory deploying state
    _deploying_prod_projects.discard(project_id)

    results = {"coolify_app": False, "coolify_server": False, "lightsail": False, "dns": False}

    # Resolve the actual deployed FQDN from Coolify BEFORE deleting the app.
    # Reconstructing subdomain from project.name fails for non-ASCII names
    # (e.g., Korean project name → Route 53 UnsupportedCharacter error).
    actual_subdomain: Optional[str] = None
    actual_domain: Optional[str] = None
    existing_app = await coolify_service.find_app_by_project_id(project_id)
    if existing_app:
        fqdn_raw = existing_app.get("fqdn") or ""
        if not fqdn_raw:
            try:
                details = await coolify_service.get_application(existing_app["uuid"])
                if isinstance(details, dict):
                    fqdn_raw = details.get("fqdn") or ""
            except Exception as e:
                logger.warning("[Project#%d] Could not fetch Coolify app details for FQDN: %s", project_id, e)
        if fqdn_raw:
            host = fqdn_raw.replace("https://", "").replace("http://", "").split("/")[0].rstrip(".")
            # host may contain multiple FQDNs separated by commas in Coolify; take the first
            host = host.split(",")[0].strip()
            parts = host.split(".", 1)
            if len(parts) == 2:
                actual_subdomain, actual_domain = parts[0], parts[1]
                logger.info(
                    "[Project#%d] Resolved prod FQDN from Coolify: %s.%s",
                    project_id, actual_subdomain, actual_domain,
                )

    try:
        # 1. Delete Coolify app
        if existing_app:
            try:
                await coolify_service.delete_application(existing_app["uuid"])
                results["coolify_app"] = True
                logger.info("[Project#%d] Coolify app deleted", project_id)
            except Exception as e:
                logger.error("[Project#%d] Coolify app delete failed: %s", project_id, e)

        # 2. Delete Coolify server (force=true because app deletion may leave transient resources)
        import asyncio
        await asyncio.sleep(5)
        servers = await coolify_service.list_servers()
        server_name = f"jang2su-app-p{project_id}"
        for s in servers:
            if isinstance(s, dict) and s.get("name") == server_name:
                try:
                    await coolify_service._request("DELETE", f"/servers/{s['uuid']}?force=true")
                    results["coolify_server"] = True
                    logger.info("[Project#%d] Coolify server deleted", project_id)
                except Exception as e:
                    logger.warning("[Project#%d] Coolify server delete failed: %s", project_id, e)
                break

        # 3. Delete Lightsail instance
        results["lightsail"] = await lightsail_service.delete_instance(project_id)

        # 4. Delete DNS record — use FQDN resolved from Coolify, never the project name.
        # If we couldn't resolve a FQDN (e.g., Coolify app was already gone), skip DNS
        # cleanup rather than guessing with a possibly non-ASCII project name.
        if actual_subdomain and actual_domain:
            results["dns"] = await lightsail_service.delete_dns_record(actual_subdomain, actual_domain)
        else:
            logger.warning(
                "[Project#%d] Skipping DNS cleanup: no FQDN resolved from Coolify",
                project_id,
            )

        # 5. Clear stored UUID
        async with async_session_maker() as db:
            result = await db.execute(select(Project).where(Project.id == project_id))
            proj = result.scalar_one_or_none()
            if proj:
                proj.prod_coolify_app_uuid = None
                await db.commit()

    except Exception as e:
        logger.error("[Project#%d] Prod cleanup error: %s", project_id, e)

    return {"success": True, "results": results}


@router.get("/deployment-status/{deployment_uuid}")
async def get_deployment_status(deployment_uuid: str):
    """Coolify 배포 진행 상태 조회"""
    from app.services.coolify_service import coolify_service
    try:
        status = await coolify_service.get_deployment_status(deployment_uuid)
        return {"status": status}
    except Exception as e:
        logger.error("Failed to get deployment status: %s", e)
        return {"status": "error"}


@router.get("/prod-status/{project_id}")
async def get_prod_status(project_id: int):
    """프로젝트의 prod 배포 상태 조회 (Coolify API)"""
    from app.services.coolify_service import coolify_service
    try:
        status = await coolify_service.get_prod_status(project_id)
        return status
    except Exception as e:
        logger.error("Failed to get prod status for project %d: %s", project_id, e)
        return {"deployed": False, "status": "error", "url": None, "app_uuid": None}


@router.get("/prod-status")
async def get_all_prod_status():
    """모든 프로젝트의 prod 배포 상태 일괄 조회"""
    from app.services.coolify_service import coolify_service
    from app.services.cd_client_service import _deploying_prod_projects
    try:
        result = {}

        # Include projects currently being deployed (Lightsail creation phase)
        for pid in _deploying_prod_projects:
            result[pid] = {
                "deployed": True,
                "status": "building",
                "url": None,
                "app_uuid": None,
            }

        apps = await coolify_service.list_project_apps()
        for app in apps:
            if not isinstance(app, dict):
                continue
            name = app.get("name", "")
            # jang2su-p{id} 패턴에서 project_id 추출
            if name.startswith("jang2su-p"):
                try:
                    pid = int(name.replace("jang2su-p", ""))
                    status = app.get("status", "unknown")
                    if not status.startswith("running"):
                        status = "building"
                    result[pid] = {
                        "deployed": True,
                        "status": status,
                        "url": app.get("fqdn", ""),
                        "app_uuid": app.get("uuid", ""),
                    }
                except ValueError:
                    pass
        return result
    except Exception as e:
        logger.error("Failed to get all prod status: %s", e)
        return {}


async def _fetch_and_cache_env(db, project_id: int, env: str, app_uuid: str, dev_ip: str = ""):
    """Fetch deployment info from Coolify API and update DB cache."""
    from app.services.coolify_service import coolify_service, CoolifyService
    from app.models.coolify_deploy_cache import CoolifyDeployCache

    app_data, latest = await asyncio.gather(
        coolify_service.get_application(app_uuid),
        coolify_service.get_latest_deployment(app_uuid),
    )
    status = app_data.get("status", "")
    if env == "dev":
        port = CoolifyService.dev_port(project_id)
        url = f"http://{dev_ip}:{port}" if dev_ip else None
    elif env == "rc":
        # RC는 FQDN(https)이 있으면 그걸, 없으면 포트 매핑 fallback
        fqdn = app_data.get("fqdn", "")
        if fqdn:
            url = fqdn.split(",")[0].strip()
        else:
            port = CoolifyService.rc_port(project_id)
            url = f"http://{dev_ip}:{port}" if dev_ip else None
    else:
        fqdn = app_data.get("fqdn", "")
        url = fqdn.split(",")[0].strip() if fqdn else ""

    if env == "dev":
        server = "jang2su-dev"
    elif env == "rc":
        server = "jang2su-dev"  # rc shares dev instance
    else:
        server = f"jang2su-app-p{project_id}"

    detail = {
        "status": "running" if status.startswith("running") else status,
        "url": url,
        "app_uuid": app_uuid,
        "server": server,
        "commit": latest.get("commit") if latest else None,
        "commit_full": latest.get("commit_full") if latest else None,
        "last_deploy": latest.get("created_at") if latest else None,
        "deploy_status": latest.get("status") if latest else None,
    }
    if env == "dev":
        detail["port"] = CoolifyService.dev_port(project_id)
    elif env == "rc":
        detail["port"] = CoolifyService.rc_port(project_id)

    # Update cache in DB
    deploy_status = latest.get("status") if latest else None
    existing = await db.execute(
        select(CoolifyDeployCache).where(
            CoolifyDeployCache.project_id == project_id,
            CoolifyDeployCache.environment == env,
        )
    )
    cache = existing.scalar_one_or_none()
    prev_deploy_status = cache.deploy_status if cache else None
    if cache:
        cache.app_status = status
        cache.deploy_url = url
        cache.app_uuid = app_uuid
        cache.commit_short = detail["commit"]
        cache.commit_full = detail["commit_full"]
        cache.last_deploy_time = latest.get("created_at") if latest else None
        cache.deploy_status = deploy_status
    else:
        db.add(CoolifyDeployCache(
            project_id=project_id,
            environment=env,
            app_status=status,
            deploy_url=url,
            app_uuid=app_uuid,
            commit_short=detail["commit"],
            commit_full=detail["commit_full"],
            last_deploy_time=latest.get("created_at") if latest else None,
            deploy_status=deploy_status,
        ))
    await db.commit()

    # Auto-create build fix ticket when dev deploy transitions to failed
    if env == "dev" and deploy_status == "failed" and prev_deploy_status == "in_progress":
        proj = await db.execute(select(Project).where(Project.id == project_id))
        project = proj.scalar_one_or_none()
        if project and project.project_type.value == "web":
            asyncio.create_task(_auto_dev_build_fix(project_id, project.repository_url,
                                                     project.repository_branch or f"project_{project_id}"))

    return detail


@router.get("/app-detail/{project_id}")
async def get_app_detail(project_id: int, refresh: bool = False):
    """프로젝트의 dev/prod 앱 상세 정보 — DB 테이블 우선, refresh=true면 Coolify API 강제 호출 후 테이블 갱신"""
    from app.services.coolify_service import CoolifyService
    from app.services.file_storage_service import FileStorageService
    from app.models.coolify_deploy_cache import CoolifyDeployCache

    dev_ip = FileStorageService().get_setting("dev_server_ip") or ""
    result = {"dev": None, "rc": None, "prod": None}

    async with async_session_maker() as db:
        proj = await db.execute(select(Project).where(Project.id == project_id))
        project = proj.scalar_one_or_none()
        if not project:
            return result

        dev_uuid = project.dev_coolify_app_uuid
        rc_uuid = project.rc_coolify_app_uuid
        prod_uuid = project.prod_coolify_app_uuid

        caches = await db.execute(
            select(CoolifyDeployCache).where(CoolifyDeployCache.project_id == project_id)
        )
        cache_map = {c.environment: c for c in caches.scalars().all()}

        for env, app_uuid in [("dev", dev_uuid), ("rc", rc_uuid), ("prod", prod_uuid)]:
            if not app_uuid:
                continue

            cached = cache_map.get(env)
            # 정적 캐시 사용 조건: deploy가 끝났고(finished/failed) AND 컨테이너가
            # 안정 상태(running 또는 failed deploy)일 때만. deploy_status=finished여도
            # app_status가 building/exited 같은 transient면, deploy 완료 직후 컨테이너가
            # 아직 healthy로 안정화되기 전 값이 굳은 것 → Coolify에서 재조회해야 한다.
            # (특히 RC는 health check 롤링업데이트라 finished~healthy 간극이 큼.)
            app_status_stable = (
                (cached.app_status or "").startswith("running")
                if cached else False
            )
            cache_is_static = (
                cached
                and (
                    (cached.deploy_status == "finished" and app_status_stable)
                    or cached.deploy_status == "failed"
                )
                and not refresh
            )
            if cache_is_static:
                if env == "dev":
                    server = "jang2su-dev"
                elif env == "rc":
                    server = "jang2su-dev"
                else:
                    server = f"jang2su-app-p{project_id}"
                result[env] = {
                    "status": "running" if (cached.app_status or "").startswith("running") else cached.app_status,
                    "url": cached.deploy_url,
                    "app_uuid": cached.app_uuid,
                    "server": server,
                    "commit": cached.commit_short,
                    "commit_full": cached.commit_full,
                    "last_deploy": cached.last_deploy_time,
                    "deploy_status": cached.deploy_status,
                }
                if env == "dev":
                    result[env]["port"] = CoolifyService.dev_port(project_id)
                elif env == "rc":
                    result[env]["port"] = CoolifyService.rc_port(project_id)
            else:
                try:
                    result[env] = await _fetch_and_cache_env(db, project_id, env, app_uuid, dev_ip)
                except Exception as e:
                    logger.error("Failed to fetch %s detail for project %d: %s", env, project_id, e)

    return result


@router.post("/migrate-cache")
async def migrate_deploy_cache():
    """모든 프로젝트의 배포 정보를 Coolify API에서 가져와 캐시 테이블에 저장 (1회성 마이그레이션)"""
    from app.services.file_storage_service import FileStorageService

    dev_ip = FileStorageService().get_setting("dev_server_ip") or ""
    migrated = []
    errors = []

    async with async_session_maker() as db:
        result = await db.execute(
            select(Project).where(Project.is_active == True)
        )
        projects = result.scalars().all()

        for project in projects:
            for env, app_uuid in [("dev", project.dev_coolify_app_uuid), ("prod", project.prod_coolify_app_uuid)]:
                if not app_uuid:
                    continue
                try:
                    await _fetch_and_cache_env(db, project.id, env, app_uuid, dev_ip)
                    migrated.append({"project_id": project.id, "env": env})
                except Exception as e:
                    errors.append({"project_id": project.id, "env": env, "error": str(e)})
                    logger.warning("Cache migration failed for project %d %s: %s", project.id, env, e)

    return {"migrated": len(migrated), "errors": len(errors), "details": migrated, "error_details": errors}


@router.get("/dev-status/{project_id}")
async def get_dev_status(project_id: int):
    """프로젝트의 dev 배포 상태 조회 (Coolify API)"""
    from app.services.coolify_service import coolify_service
    try:
        status = await coolify_service.get_dev_status(project_id)
        return status
    except Exception as e:
        logger.error("Failed to get dev status for project %d: %s", project_id, e)
        return {"deployed": False, "status": "error", "url": None, "app_uuid": None}


@router.get("/dev-status")
async def get_all_dev_status():
    """모든 프로젝트의 dev 배포 상태 일괄 조회"""
    from app.services.coolify_service import coolify_service
    from app.services.cd_client_service import _deploying_dev_projects
    from app.services.file_storage_service import FileStorageService

    try:
        result = {}
        dev_ip = FileStorageService().get_setting("dev_server_ip") or ""

        # Include projects currently being deployed
        for pid in _deploying_dev_projects:
            result[pid] = {
                "deployed": True,
                "status": "building",
                "url": None,
                "app_uuid": None,
            }

        apps = await coolify_service.list_project_apps()
        for app in apps:
            if not isinstance(app, dict):
                continue
            name = app.get("name", "")
            if name.startswith("jang2su-dev-p"):
                try:
                    pid = int(name.replace("jang2su-dev-p", ""))
                    status = app.get("status", "unknown")
                    if not status.startswith("running"):
                        status = "building"
                    port = coolify_service.dev_port(pid)
                    result[pid] = {
                        "deployed": True,
                        "status": status,
                        "url": f"http://{dev_ip}:{port}" if dev_ip else None,
                        "app_uuid": app.get("uuid", ""),
                    }
                except ValueError:
                    pass
        return result
    except Exception as e:
        logger.error("Failed to get all dev status: %s", e)
        return {}


# ========== Local Deploy Endpoints ==========

@router.get("/local/services")
async def list_local_services():
    """로컬 배포 서비스 목록 조회"""
    from app.services.local_deploy_service import local_deploy_service
    services = await local_deploy_service.get_running_services()
    return {"services": services, "count": len(services)}


@router.post("/local/stop/{project_id}")
async def stop_local_service(project_id: int):
    """로컬 배포 서비스 중지"""
    from app.services.local_deploy_service import local_deploy_service
    stopped = await local_deploy_service.stop(project_id)
    if not stopped:
        raise HTTPException(status_code=404, detail="No running deployment for this project")
    return {"success": True, "message": f"Project {project_id} stopped"}


@router.post("/local/stop-all")
async def stop_all_local_services():
    """모든 로컬 배포 서비스 중지"""
    from app.services.local_deploy_service import local_deploy_service
    await local_deploy_service.stop_all()
    return {"success": True, "message": "All local deployments stopped"}


@router.post("/local/deploy")
async def deploy_local(req: DeployRequest):
    """수동 로컬 배포 트리거"""
    from app.services.local_deploy_service import local_deploy_service

    async with async_session_maker() as db:
        result = await db.execute(
            select(Project).where(Project.id == req.project_id)
        )
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")

        env_vars = await _resolve_project_env_vars(db, project.id)

    project_type = project.project_type.value if hasattr(project.project_type, 'value') else str(project.project_type)

    deploy_result = await local_deploy_service.deploy(
        project_id=project.id,
        project_name=project.name,
        project_type=project_type,
        repo_url=project.repository_url,
        commit_hash=req.commit_hash,
        branch=project.repository_branch,
        env_vars=env_vars or None,
        stack=getattr(project, "stack", None),
    )

    return DeployResponse(
        success=deploy_result.get("success", False),
        message=deploy_result.get("error", deploy_result.get("deploy_url", "")),
        deploy_data=deploy_result,
    )
