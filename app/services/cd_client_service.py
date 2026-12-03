"""CD (Continuous Deployment) Client Service

dev: Coolify API (Docker container, shared Lightsail instance)
prod: Coolify API (Docker container, per-project Lightsail instance)
"""

import asyncio
import logging
import os
import re
import subprocess
from typing import Optional, Dict, Any
from urllib.parse import urlparse

import httpx


def _normalize_subdomain_label(raw: str) -> str:
    """Coerce arbitrary text into a valid DNS label (lowercase alnum + hyphen).

    deploy.py의 _normalize_subdomain과 동일 로직 — 순환 import 방지용 모듈 로컬 사본.
    """
    s = (raw or "").strip().lower()
    s = re.sub(r"[^a-z0-9-]", "-", s)
    s = re.sub(r"-+", "-", s).strip("-")
    return s


def dev_app_origin(dev_domain: Optional[str], dev_ip: Optional[str], port: int) -> str:
    """dev 앱의 **정규 origin** — 커스텀 도메인이 있으면 그 https origin, 없으면 ip:port.

    ⚠️ **판정은 전부 여기서 한다. 호출부는 값만 넘기고 아무것도 판단하지 않는다.**
    쓸 값이 하나도 없으면 `""` 를 돌려주므로, 호출부의 유일한 분기는 "빈 문자열인가"다.
    호출부가 `if dev_domain:` 같은 자기 판정을 두면 그게 곧 두 번째 규칙이 된다 — 실제로
    리뷰(#210)가 그 잔재를 잡았다: 공백-only 도메인일 때 helper 는 IP 로 폴백하는데
    배포 호출부만 truthy 로 읽어 `http://:3070` 을 만들고 있었다(도달 불가 URL). 같은
    모양의 사고가 B1(수동 검수 버튼이 IP 를 직접 조립)이었다.

    이 값이 곧 배포가 박는 `NEXTAUTH_URL`이고, 이 값이 곧 배포가 박는 `NEXTAUTH_URL`이고,
    앱의 `src/lib/auth/csrf.ts`(`isTrustedAuthHost`)는 **그 origin의 host만** 신뢰한다.
    따라서 여기서 갈라지는 판단은 곧 "앱이 신뢰하는 origin ≠ 우리가 접속하는 origin" =
    로그인 403 이다. 실측(2026-08-11, project 70): 브라우저 테스트만 `http://{ip}:{port}`
    를 계속 쓰는 바람에 `POST /api/auth/password/login` 이 전부 403 Origin mismatch 로
    막혀 **14회 연속 실패 · 미검수 3시간 52분 · opus 약 2시간**을 태웠다. 유일하게 통과한
    1회는 에이전트가 스스로 도메인으로 갈아탄 우연이었다. (IP 를 신뢰 목록에 넣는 반대
    방향의 해법은 ticket #2983 [CODE REVIEW] 가 일부러 닫은 self-referential 구멍을
    테스트 편의로 다시 여는 것이라 채택하지 않는다.)
    """
    domain = (dev_domain or "").strip()
    if domain:
        return f"https://{domain}"
    ip = (dev_ip or "").strip()
    if ip:
        return f"http://{ip}:{port}"
    return ""


logger = logging.getLogger(__name__)

CD_API_URL = os.environ.get("CD_API_URL", "http://10.0.142.111:8000")
CD_API_TOKEN = os.environ.get("CD_API_TOKEN", "factory-cd-api-token-2026")

# dev 서버 Nixpacks 베이스 이미지 + apt 미러.
# 미러를 바꾸려면 아래 두 상수만 고치면 된다 — 멱등성 검사도 이 값을 기준으로 하므로
# 다음 배포에서 베이스 이미지가 자동 재패치된다.
NIXPACKS_BASE_IMAGE = "ghcr.io/railwayapp/nixpacks:ubuntu-1745885067"
DEV_APT_MIRROR_HOST = "ap-northeast-1.ec2.archive.ubuntu.com"
DEV_APT_MIRROR = f"{DEV_APT_MIRROR_HOST}/ubuntu"

# Track projects currently being deployed (in-memory)
_deploying_prod_projects: set = set()
_deploying_dev_projects: set = set()
_deploying_rc_projects: set = set()


class CDClient:
    """배포 클라이언트"""

    # 환경별 배포 env — 배포 시 process.env로 주입
    # JWT_SECRET: 템플릿 앱은 NODE_ENV=production(=`next start`)에서 JWT_SECRET이
    # 없으면 토큰 발급 시 throw하여 모든 가입/로그인이 500이 된다. 세션 서명키가
    # 없을 때 폴백 시크릿을 만드는 앱은 없다(만들면 위조가 가능해지므로 일부러 실패시킨다)
    # — 그래서 이 키는 **모든 환경에 반드시 있어야 한다**. prod만 비어 있어서 dev/rc는
    # 멀쩡한데 리얼 배포에서만 로그인이 500으로 죽는 사고가 있었다(프로젝트 91):
    #   POST /api/auth/login → 500 "로그인 설정이 완료되지 않아 로그인할 수 없습니다."
    # DB·계정은 정상인데 signSession()이 JWT_SECRET 부재로 null을 돌려준 것이라,
    # 증상이 "비밀번호가 틀렸다"처럼 보여 원인 찾기가 오래 걸린다.
    # 값은 환경별로 달라야 한다 — rc와 prod는 **같은 PROD RDS의 같은 p{id}_db**를 쓰므로
    # 시크릿까지 같으면 rc에서 발급한 세션 쿠키가 prod에서 그대로 통한다(세션 격리가 무너짐).
    ENV_CONFIG = {
        "dev": {
            "DB_HOST": "factory-beta.cdo62e0eaar7.ap-northeast-1.rds.amazonaws.com",
            "DB_PORT": "3306",
            "DB_USER": "user",
            "DB_PASSWORD": "factory-dev-1107",
            "JWT_SECRET": "factory-dev-shared-jwt-secret-2026",
            # NextAuth JWT 서명키 — project_settings에 없는 플랫폼 주입값 (JWT_SECRET과 동일 성격)
            "NEXTAUTH_SECRET": "factory-dev-shared-nextauth-secret-2026",
        },
        # RC는 PROD RDS의 `p{id}_db`를 PROD와 그대로 공유한다 — RC에서의 QA/테스트(데이터
        # 입력·삭제·Browser Test)가 실제 prod 데이터에 그대로 반영되는 것이 목적. 별도
        # `p{id}_rc_db`는 만들지 않는다 (DB_HOST/포트/크리덴셜 모두 prod와 동일).
        # 데이터·스키마는 prod와 공유하지만 JWT/NextAuth 시크릿은 rc 전용이라 세션은 prod와 격리.
        # ⚠️ 이 DB는 곧 PROD DB다 — rc 정리/삭제 로직에서 절대 DROP 금지(= prod 데이터 삭제됨).
        "rc": {
            "DB_HOST": "factory-prod.cluster-cdo62e0eaar7.ap-northeast-1.rds.amazonaws.com",
            "DB_PORT": "3306",
            "DB_USER": "user",
            "DB_PASSWORD": "factory-dev-1107",
            "JWT_SECRET": "factory-rc-shared-jwt-secret-2026",
            "NEXTAUTH_SECRET": "factory-rc-shared-nextauth-secret-2026",
        },
        "prod": {
            "DB_HOST": "factory-prod.cluster-cdo62e0eaar7.ap-northeast-1.rds.amazonaws.com",
            "DB_PORT": "3306",
            "DB_USER": "user",
            "DB_PASSWORD": "factory-dev-1107",
            "JWT_SECRET": "factory-prod-shared-jwt-secret-2026",
            "NEXTAUTH_SECRET": "factory-prod-shared-nextauth-secret-2026",
        },
    }

    # 세션 서명키 — 어느 환경이든 비면 그 환경의 로그인이 통째로 죽는다.
    # test_cd_client_env_config.py가 이 목록으로 3개 환경을 전부 검사한다.
    SESSION_SECRET_KEYS = ("JWT_SECRET", "NEXTAUTH_SECRET")

    def __init__(self, api_url: Optional[str] = None, api_token: Optional[str] = None):
        self.api_url = api_url or CD_API_URL
        self.api_token = api_token or CD_API_TOKEN

    @staticmethod
    async def _live_fqdn_origin(app_uuid: str) -> str:
        """Coolify에 등록된 앱의 **실제** FQDN을 origin("https://host")으로 돌려준다.

        Coolify의 fqdn은 콤마로 여러 도메인을 담을 수 있어(예: www 포함/미포함 2개)
        첫 도메인만 쓴다 — NEXTAUTH_URL은 정규 origin 하나여야 한다.
        조회 실패·빈 값은 "" — 호출부가 계산 폴백으로 넘어간다(배포를 막지 않는다).
        """
        from app.services.coolify_service import coolify_service

        try:
            app = await coolify_service.get_application(app_uuid)
        except Exception as e:  # noqa: BLE001 - 폴백이 있으므로 배포를 막지 않는다
            logger.warning("Coolify 앱 FQDN 조회 실패 (%s): %s", app_uuid, e)
            return ""

        first = ((app or {}).get("fqdn") or "").split(",")[0].strip()
        if not first:
            return ""
        try:
            parsed = urlparse(first if "://" in first else f"https://{first}")
        except ValueError:
            return ""
        if not parsed.hostname:
            return ""
        return f"{parsed.scheme}://{parsed.netloc}"

    async def deploy(
        self,
        repo_url: str,
        commit_hash: str,
        project_id: int,
        project_name: str = "",
        branch_name: str = "",
        deploy_mode: str = "service",
        env_vars: Optional[Dict[str, str]] = None,
        environment: str = "dev",
        coolify_app_uuid: str = "",
        domain: str = "jan2s.ai",
        subdomain: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Request deployment.

        dev: Coolify (shared Lightsail, port-mapped)
        prod: Coolify (per-project Lightsail, domain-based)
        """
        branch = branch_name or f"project_{project_id}"

        # Verify branch exists on remote before creating any resources.
        # Only fail-closed on a *successful* lookup that returns no ref (rc==0,
        # empty stdout = branch genuinely missing). A non-zero rc or exception
        # means the lookup itself failed (network blip, GitHub hiccup, TLS) —
        # that must NOT be misread as "branch missing", which would abort a
        # deploy of a branch that actually exists. Retry transient failures a
        # few times, then proceed rather than blocking on an inconclusive check.
        branch_verified = False
        for attempt in range(3):
            try:
                result = await asyncio.to_thread(
                    subprocess.run,
                    ["git", "ls-remote", "--heads", repo_url, f"refs/heads/{branch}"],
                    capture_output=True, text=True, timeout=15,
                )
            except Exception as e:
                logger.warning(
                    "[Project#%d] Branch verify attempt %d/3 errored: %s",
                    project_id, attempt + 1, e,
                )
                await asyncio.sleep(2 * (attempt + 1))
                continue

            if result.returncode == 0:
                if result.stdout.strip():
                    branch_verified = True
                else:
                    logger.warning("[Project#%d] Branch '%s' not found in %s", project_id, branch, repo_url)
                    return {"success": False, "error": f"Branch '{branch}' not found in repository"}
                break

            # rc != 0 → lookup failed, not a missing branch. Retry.
            logger.warning(
                "[Project#%d] Branch verify attempt %d/3 failed (rc=%s): %s",
                project_id, attempt + 1, result.returncode,
                (result.stderr or "").strip()[:200],
            )
            await asyncio.sleep(2 * (attempt + 1))

        if not branch_verified:
            # Could not confirm either way after retries. Proceed rather than
            # fail-closed — a genuinely missing branch will surface downstream
            # in Coolify; a transient hiccup should not block a valid deploy.
            logger.warning(
                "[Project#%d] Branch '%s' verification inconclusive after retries; proceeding with deploy",
                project_id, branch,
            )

        # project_settings에 등록된 secret(OAuth/Stripe)을 배포 env로 주입.
        # 가이드 env 계약(GOOGLE_*/LINE_*/STRIPE_*)을 따르며, 자격증명이 없는
        # provider는 생략된다. 호출자가 명시한 env_vars(예: API 카탈로그 키)가
        # 충돌 시 우선하도록 settings를 base로 깔고 그 위에 덮는다. 실패해도
        # 배포를 막지 않는다(헬퍼가 fail-open).
        from app.project_settings.service import build_settings_env_vars
        settings_env = await build_settings_env_vars(project_id, environment)
        if settings_env:
            merged = dict(settings_env)
            merged.update(env_vars or {})
            env_vars = merged
            logger.info(
                "[Project#%d] Injected %d project_settings env vars: %s",
                project_id, len(settings_env), sorted(settings_env.keys()),
            )

        # admin(DB 참조) 프로젝트는 prod 배포 금지. enforcement를 디스패처에 둬서
        # trigger 엔드포인트 외 경로(post_commit / auto-redeploy / 미래 호출자)도 우회 못 하게 한다.
        if environment == "prod" and await self._get_db_source(project_id):
            logger.warning("[Project#%d] prod 배포 차단 — 어드민 프로젝트(rc까지만)", project_id)
            return {"success": False, "error": "어드민 프로젝트는 rc까지만 배포됩니다 (prod 미지원)"}

        if environment == "prod":
            result = await self._deploy_via_coolify(
                project_id=project_id,
                project_name=project_name,
                branch_name=branch,
                repo_url=repo_url,
                coolify_app_uuid=coolify_app_uuid,
                domain=domain,
                env_vars=env_vars,
                subdomain=subdomain,
            )
        elif environment == "rc":
            # rc: Coolify on shared dev instance, port 3300+, VPN-only HTTPS via dev Traefik
            result = await self._deploy_rc_via_coolify(
                project_id=project_id,
                project_name=project_name,
                branch_name=branch,
                repo_url=repo_url,
                env_vars=env_vars,
                subdomain=subdomain,
            )
        else:
            # dev: Coolify (shared instance)
            result = await self._deploy_dev_via_coolify(
                project_id=project_id,
                branch_name=branch,
                repo_url=repo_url,
                env_vars=env_vars,
            )

        # Mark deploy cache as in_progress so subsequent get_app_detail calls
        # refresh from Coolify and pick up the new last_deploy_time. This covers
        # both manual deploys (via POST /api/deploy/trigger) and auto deploys
        # (via post_commit_pipeline → cd_client.deploy() directly). Without this,
        # auto-deploys leave the cache stuck on the previous "finished" snapshot
        # and the dashboard shows a stale 마지막 배포일.
        if result.get("success"):
            try:
                await self._mark_cache_in_progress(project_id, environment)
            except Exception as e:
                logger.warning("[Project#%d] Failed to invalidate deploy cache: %s", project_id, e)

        return result

    async def _mark_cache_in_progress(self, project_id: int, environment: str):
        """Set CoolifyDeployCache.deploy_status='in_progress' so the next read
        falls into the fetch-from-Coolify path in get_app_detail and refreshes
        all cached fields including last_deploy_time."""
        from app.models import async_session_maker
        from app.models.coolify_deploy_cache import CoolifyDeployCache
        from sqlalchemy import select

        async with async_session_maker() as db:
            existing = await db.execute(
                select(CoolifyDeployCache).where(
                    CoolifyDeployCache.project_id == project_id,
                    CoolifyDeployCache.environment == environment,
                )
            )
            cache = existing.scalar_one_or_none()
            if cache:
                cache.deploy_status = "in_progress"
            else:
                db.add(CoolifyDeployCache(
                    project_id=project_id,
                    environment=environment,
                    deploy_status="in_progress",
                ))
            await db.commit()

    @staticmethod
    async def _get_db_source(project_id: int) -> Optional[int]:
        """admin: 이 프로젝트의 'DB 참조 대상'(db_source_project_id) 조회. 일반 프로젝트는 None.
        set_db_env에 전달해 SOURCE_DB_*를 추가 주입하기 위함."""
        try:
            from app.models.database import async_session_maker
            from app.models.project import Project
            from sqlalchemy import select
            async with async_session_maker() as db:
                r = await db.execute(
                    select(Project.db_source_project_id).where(Project.id == project_id)
                )
                return r.scalar_one_or_none()
        except Exception as e:  # noqa: BLE001 — 조회 실패가 배포를 막지 않게
            logger.warning("[Project#%d] db_source 조회 실패(무시): %s", project_id, e)
            return None

    @staticmethod
    async def _get_dev_domain(project_id: int) -> Optional[str]:
        """dev 커스텀 도메인(설정 시 https origin). 없으면 None.
        NEXTAUTH_URL을 IP:port가 아닌 https 도메인으로 맞추기 위함(OAuth callback)."""
        try:
            from app.models.database import async_session_maker
            from app.models.project import Project
            from sqlalchemy import select
            async with async_session_maker() as db:
                r = await db.execute(select(Project.dev_domain).where(Project.id == project_id))
                return r.scalar_one_or_none()
        except Exception as e:  # noqa: BLE001
            logger.warning("[Project#%d] dev_domain 조회 실패(무시): %s", project_id, e)
            return None

    @staticmethod
    def _mirror_public_nextauth_url(env_vars: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
        """NEXTAUTH_URL을 클라이언트에도 같은 값으로 노출한다(NEXT_PUBLIC_NEXTAUTH_URL).

        `social_login_guide.md` §7.7은 커스텀 도메인으로 서비스되는 앱에 **둘 다**를 요구한다.
        서버용 NEXTAUTH_URL만 주입해 온 탓에, 가이드대로 만들어진 로그인 화면의 origin 교정
        (`LoginClient.crossOriginTarget`)이 **모든 프로젝트에서 항상 꺼져 있었다**. 그래서
        IP:port로 들어온 사용자는 그 자리에서 signIn이 시작되고 → 콜백은 도메인으로 돌아오는데
        쿠키는 IP origin에 떨어져 → 아무 안내 없이 로그인만 조용히 실패했다(실측: 프로젝트 90).

        들어온 값을 존중하지 않고 **NEXTAUTH_URL을 항상 그대로 복제**한다. 둘이 달라야 할 이유가
        없기 때문이다 — 클라이언트가 "표준 origin"이라며 사용자를 옮기는 값과, NextAuth가 OAuth
        콜백·CSRF 화이트리스트를 만드는 값이 어긋나면 그 자체로 로그인이 깨진다. rc가 NEXTAUTH_URL을
        무조건 덮어쓰는 것과 같은 이유(환경별 실제 serving origin이 언제나 이긴다)다.

        ⚠️ `NEXT_PUBLIC_*`는 Next.js가 **빌드 시점에 번들로 인라인**한다 — 값이 반영되려면
        컨테이너 재시작이 아니라 재빌드(= 재배포)가 필요하다.
        """
        if not env_vars:
            return env_vars
        origin = env_vars.get("NEXTAUTH_URL")
        if not origin:
            return env_vars
        env_vars = dict(env_vars)
        env_vars["NEXT_PUBLIC_NEXTAUTH_URL"] = origin
        return env_vars

    async def _deploy_dev_via_coolify(
        self,
        project_id: int,
        branch_name: str,
        repo_url: str = "",
        env_vars: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Deploy to dev via Coolify API (shared Lightsail instance)."""
        from app.services.coolify_service import coolify_service
        from app.services.deploy_key_service import deploy_key_service
        from app.services.lightsail_service import lightsail_service

        # NextAuth needs the public origin to build OAuth callback URLs.
        # 커스텀 dev 도메인이 있으면 그 https origin을 NEXTAUTH_URL로 쓴다(없으면 http://{ip}:{port}).
        # 도메인을 무시하고 IP로 박으면 OAuth redirect_uri_mismatch가 난다(도메인 부여 후에도).
        if not (env_vars and env_vars.get("NEXTAUTH_URL")):
            # 판정은 `dev_app_origin` 이 전부 한다 — 여기서 도메인 유무를 따로 보면
            # 그게 두 번째 규칙이 되고, 두 규칙은 반드시 갈라진다(#210 리뷰).
            origin = dev_app_origin(
                await self._get_dev_domain(project_id),
                await self._get_dev_ip(),
                coolify_service.dev_port(project_id),
            )
            if origin:
                env_vars = dict(env_vars or {})
                env_vars["NEXTAUTH_URL"] = origin
        env_vars = self._mirror_public_nextauth_url(env_vars)

        _deploying_dev_projects.add(project_id)
        try:
            # Clean up Docker on dev server before deploy
            await self._docker_prune_dev()

            # Ensure Nixpacks base image uses fast Japanese apt mirror
            await self._ensure_apt_mirror_dev()

            # Check if dev app already exists
            existing = await coolify_service.find_dev_app_by_project_id(project_id)
            if existing:
                app_uuid = existing.get("uuid", "")
                logger.info("[Project#%d] Redeploying dev app %s", project_id, app_uuid)
                await self._save_coolify_uuid(project_id, "dev", app_uuid)

                # Re-apply baseline env (DB_* + JWT_SECRET + TZ) on every redeploy
                # so existing apps stay in sync when ENV_CONFIG changes. Without
                # this, apps created before a config change never receive new
                # vars (set_db_env previously ran only on first creation).
                # set_env_var is idempotent (POST-or-PATCH).
                await coolify_service.set_db_env(app_uuid, project_id, "dev", db_source_project_id=await self._get_db_source(project_id))

                # Update env vars (API keys, etc.) before redeploy
                if env_vars:
                    for key, value in env_vars.items():
                        await coolify_service.set_env_var(app_uuid, key, value)

                # Force rebuild if NEXT_PUBLIC_ env vars changed (baked into JS bundle at build time)
                force = await self._should_force_rebuild_for_next_public(app_uuid, env_vars)
                result = await coolify_service.deploy(app_uuid, force=force)
                _deploying_dev_projects.discard(project_id)

                dev_ip = (await self._get_dev_ip()) or ""
                port = coolify_service.dev_port(project_id)
                return {
                    "success": True,
                    "coolify_app_uuid": app_uuid,
                    "deploy_url": f"http://{dev_ip}:{port}",
                    **result,
                }

            # New dev app — ensure shared dev instance
            logger.info("[Project#%d] Creating new dev app", project_id)

            infra = await lightsail_service.ensure_dev_instance()
            if not infra:
                _deploying_dev_projects.discard(project_id)
                return {"success": False, "error": "Failed to provision dev instance"}

            server_uuid = infra["server_uuid"]
            dev_ip = infra["ip"]

            # Create dev application
            # 신규 앱 생성 전에 배포 키를 확보한다. 하드코딩 맵에 없는 저장소는
            # 여기서 자동 발급/등록되고, 실패하면 종전 기본 키로 진행한다(fail-open).
            key_uuid, key_msg = await deploy_key_service.ensure_deploy_key(repo_url)
            if not key_uuid:
                logger.warning("[Project#%d] dev 배포 키 미확보 — 기본 키로 진행: %s", project_id, key_msg)

            app_result = await coolify_service.create_dev_application(
                project_id=project_id,
                branch_name=branch_name,
                server_uuid=server_uuid,
                repo_url=repo_url,
                private_key_uuid=key_uuid or "",
            )
            app_uuid = app_result.get("uuid", "")

            if not app_uuid:
                _deploying_dev_projects.discard(project_id)
                return {"success": False, "error": "Failed to create dev app"}

            # Save UUID to project
            await self._save_coolify_uuid(project_id, "dev", app_uuid)

            # Set DB environment variables (dev)
            await coolify_service.set_db_env(app_uuid, project_id, "dev", db_source_project_id=await self._get_db_source(project_id))

            # Set additional env vars (API keys, etc.)
            if env_vars:
                for key, value in env_vars.items():
                    await coolify_service.set_env_var(app_uuid, key, value)

            # Trigger deploy
            deploy_result = await coolify_service.deploy(app_uuid, force=False)

            port = coolify_service.dev_port(project_id)
            logger.info(
                "[Project#%d] Dev deploy triggered: app=%s, url=http://%s:%d",
                project_id, app_uuid, dev_ip, port,
            )

            _deploying_dev_projects.discard(project_id)
            return {
                "success": True,
                "coolify_app_uuid": app_uuid,
                "deploy_url": f"http://{dev_ip}:{port}",
                **deploy_result,
            }

        except Exception as e:
            _deploying_dev_projects.discard(project_id)
            logger.error("[Project#%d] Dev deploy failed: %s", project_id, e)
            return {"success": False, "error": str(e)}

    async def _get_dev_ip(self) -> Optional[str]:
        """Get cached dev server IP."""
        from app.services.file_storage_service import FileStorageService
        return FileStorageService().get_setting("dev_server_ip")

    @staticmethod
    async def _docker_prune_dev():
        """Run docker system prune on dev server only when disk usage exceeds 80%.

        Preserves Docker image layer cache (which gives ~3 min builds) by
        skipping prune when disk is healthy. Same threshold Coolify uses
        for its own cleanup.
        """
        from app.services.file_storage_service import FileStorageService
        import os
        dev_ip = FileStorageService().get_setting("dev_server_ip")
        if not dev_ip:
            return
        key_path = os.path.expanduser("~/.ssh/jang2su-deploy")
        if not os.path.exists(key_path):
            logger.warning("Docker prune skipped: SSH key not found at %s", key_path)
            return
        ssh_base = ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=10",
                     "-i", key_path, f"root@{dev_ip}"]
        try:
            # Check disk usage first — only prune when ≥ 80%
            check_proc = await asyncio.create_subprocess_exec(
                *ssh_base, "df / --output=pcent | tail -1 | tr -d ' %'",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(check_proc.communicate(), timeout=15)
            disk_pct = int(stdout.decode().strip() or "0")

            if disk_pct < 80:
                logger.info("Docker prune skipped: disk at %d%% (threshold 80%%)", disk_pct)
                return

            logger.info("Docker prune triggered: disk at %d%% (≥80%%)", disk_pct)
            proc = await asyncio.create_subprocess_exec(
                *ssh_base,
                "docker system prune -af --filter 'until=24h' 2>/dev/null; echo done",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
            logger.info("Docker prune completed on dev server %s: %s", dev_ip, stdout.decode().strip()[-200:])
        except Exception as e:
            logger.warning("Docker prune failed on dev server: %s", e)

    @staticmethod
    async def _ensure_apt_mirror_dev():
        """Patch Nixpacks base image to use a fast apt mirror if needed.

        archive.ubuntu.com is slow from AWS Tokyo, so the base image's apt sources
        are repointed at a faster mirror. 측정(dev 서버, 2026-07-21):

            ftp.riken.go.jp                       연결 불가 (사망)
            archive.ubuntu.com                    0.89 MB/s
            jp.archive.ubuntu.com                 0.63 MB/s
            ap-northeast-1.ec2.archive.ubuntu.com 216 MB/s  ← 채택

        ⚠️ 예전에는 ftp.riken.go.jp를 썼는데 그 미러가 죽으면서 **콜드 빌드가 전부
        실패**했다(apt-get update 타임아웃 → `E: Unable to locate package wget` →
        exit 100). 캐시가 한동안 이를 가려줬을 뿐이고, 베이스 이미지가 갱신되면
        그 다음 빌드부터 바로 터졌다 — 신규 프로젝트 등록 시 가장 먼저 만나는 상황이다.
        그래서 대학 FTP 미러 대신 **AWS가 리전 내부에서 운영하는 미러**로 옮긴다
        (같은 리전이라 빠르고, 외부 egress도 타지 않는다).

        멱등성 검사는 **현재 설정된 미러 호스트**(DEV_APT_MIRROR)를 기준으로 한다.
        예전처럼 특정 호스트명을 하드코딩해 검사하면, 미러를 바꿔도 "이미 패치됨"으로
        판정돼 영원히 옛 미러를 쓰게 된다.
        """
        from app.services.file_storage_service import FileStorageService
        import os
        dev_ip = FileStorageService().get_setting("dev_server_ip")
        if not dev_ip:
            return
        key_path = os.path.expanduser("~/.ssh/jang2su-deploy")
        if not os.path.exists(key_path):
            return
        ssh_base = ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=10",
                     "-i", key_path, f"root@{dev_ip}"]
        try:
            # 현재 미러 기준으로 패치 여부를 판정한다(호스트명 하드코딩 금지 — 위 docstring 참조)
            check_proc = await asyncio.create_subprocess_exec(
                *ssh_base,
                f"docker run --rm {NIXPACKS_BASE_IMAGE} "
                f"grep -q {DEV_APT_MIRROR_HOST} /etc/apt/sources.list.d/ubuntu.sources 2>/dev/null "
                f"&& echo patched || echo unpatched",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(check_proc.communicate(), timeout=30)
            result = stdout.decode().strip()

            if result == "patched":
                logger.info("Nixpacks base image already uses %s", DEV_APT_MIRROR_HOST)
                return

            # Patch: rebuild base image with the fast mirror (same tag).
            # 옛 미러(ftp.riken.go.jp)도 함께 치환한다 — 이미 riken으로 패치된 이미지를
            # 베이스로 다시 빌드하는 경우 archive.ubuntu.com 패턴은 매칭되지 않기 때문이다.
            logger.info("Patching Nixpacks base image to use %s...", DEV_APT_MIRROR_HOST)
            sed_exprs = " ".join(
                f"-e 's|{src}|http://{DEV_APT_MIRROR}|g'" for src in (
                    "http://archive.ubuntu.com/ubuntu",
                    "http://security.ubuntu.com/ubuntu",
                    "http://ftp.riken.go.jp/Linux/ubuntu",
                )
            )
            patch_proc = await asyncio.create_subprocess_exec(
                *ssh_base,
                f"docker build -t {NIXPACKS_BASE_IMAGE} - <<'EOF'\n"
                f"FROM {NIXPACKS_BASE_IMAGE}\n"
                f"RUN sed -i {sed_exprs} /etc/apt/sources.list.d/ubuntu.sources\n"
                "EOF",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(patch_proc.communicate(), timeout=60)
            if patch_proc.returncode == 0:
                logger.info("Nixpacks base image patched to use %s", DEV_APT_MIRROR_HOST)
            else:
                logger.warning("Failed to patch Nixpacks base image: %s", stdout.decode().strip()[-200:])
        except Exception as e:
            logger.warning("Nixpacks mirror patch skipped: %s", e)

    @staticmethod
    async def _should_force_rebuild_for_next_public(
        app_uuid: str, env_vars: Optional[Dict[str, str]]
    ) -> bool:
        """Check if NEXT_PUBLIC_ env vars changed — if so, force rebuild.

        NEXT_PUBLIC_ values are baked into the JS bundle at build time.
        If they change, cached layers won't reflect the new values.
        """
        if not env_vars:
            return False

        # Only care about NEXT_PUBLIC_ vars in the incoming env_vars
        new_public = {k: v for k, v in env_vars.items() if k.startswith("NEXT_PUBLIC_")}
        if not new_public:
            return False

        # Get current env vars from Coolify
        try:
            from app.services.coolify_service import coolify_service
            result = await coolify_service._request("GET", f"/applications/{app_uuid}/envs")
            current_envs = result if isinstance(result, list) else []
            current_public = {
                e["key"]: e["value"] for e in current_envs
                if e.get("key", "").startswith("NEXT_PUBLIC_") and not e.get("is_preview", False)
            }

            for key, new_val in new_public.items():
                old_val = current_public.get(key)
                if old_val is None or old_val != new_val:
                    logger.info("NEXT_PUBLIC_ env changed: %s — forcing rebuild", key)
                    return True
        except Exception as e:
            logger.warning("Failed to check NEXT_PUBLIC_ envs: %s", e)

        return False

    @staticmethod
    async def _save_coolify_uuid(project_id: int, env: str, app_uuid: str) -> None:
        """Save Coolify app UUID to project for fast lookups."""
        from app.models import async_session_maker, Project

        try:
            async with async_session_maker() as db:
                from sqlalchemy import select
                result = await db.execute(select(Project).where(Project.id == project_id))
                project = result.scalar_one_or_none()
                if project:
                    if env == "dev":
                        project.dev_coolify_app_uuid = app_uuid
                    elif env == "rc":
                        project.rc_coolify_app_uuid = app_uuid
                    else:
                        project.prod_coolify_app_uuid = app_uuid
                    await db.commit()
                    logger.info("[Project#%d] Saved %s coolify UUID: %s", project_id, env, app_uuid)
        except Exception as e:
            logger.warning("[Project#%d] Failed to save coolify UUID: %s", project_id, e)

    # RC 도메인 zone (dev Traefik이 처리). dev custom domain과 같은 트리(*.dev.jan2s.ai 하위).
    RC_DOMAIN_ZONE = "jan2s.ai"
    RC_DOMAIN_TIER = "rc"  # → {sub}.rc.jan2s.ai

    async def _deploy_rc_via_coolify(
        self,
        project_id: int,
        project_name: str,
        branch_name: str,
        repo_url: str = "",
        env_vars: Optional[Dict[str, str]] = None,
        subdomain: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Deploy to rc via Coolify API on the shared dev Lightsail instance.

        - 인프라: jang2su-dev 재활용 (별도 인스턴스 X)
        - 앱명: jang2su-rc-p{id}
        - 포트: 3300 + (id % 300)
        - URL: https://{sub}.rc.jan2s.ai (VPN-only HTTPS, dev Traefik + DNS-01)
        - DB: BETA RDS, schema p{id}_db (DEV와 동일 schema 공유 — DB_NAME으로 주입)
        - 가드: web 프로젝트만 지원 (mobile=APK 배포, api=RC 단계 없음)
        """
        from app.services.coolify_service import coolify_service
        from app.services.deploy_key_service import deploy_key_service
        from app.services.lightsail_service import lightsail_service
        from app.services.spec_gen_service import korean_to_english_name
        from app.models import async_session_maker, Project
        from sqlalchemy import select

        # web 프로젝트가 아니면 거부 — API 레이어 가드와 중복이지만
        # 다른 호출 경로(향후 자동화 등)가 생겨도 안전하도록 service 레이어에도 둠.
        async with async_session_maker() as db:
            result = await db.execute(select(Project).where(Project.id == project_id))
            project = result.scalar_one_or_none()
            if not project:
                return {"success": False, "error": "Project not found"}
            if project.project_type.value != "web":
                return {"success": False, "error": f"RC 배포는 web 프로젝트만 지원됩니다 (현재: {project.project_type.value})"}

        # Subdomain 결정 (사용자 입력 우선, 없으면 프로젝트명 영문 변환)
        raw_sub = subdomain if subdomain else korean_to_english_name(project_name).replace("_", "-")
        sub = _normalize_subdomain_label(raw_sub)
        if not sub:
            return {"success": False, "error": "유효한 subdomain이 아닙니다"}

        record_name = f"{sub}.{self.RC_DOMAIN_TIER}"           # {sub}.rc
        fqdn_host = f"{record_name}.{self.RC_DOMAIN_ZONE}"      # {sub}.rc.jan2s.ai
        fqdn_url = f"https://{fqdn_host}"

        # NextAuth OAuth callbacks MUST point at the actual serving origin. RC is always
        # served at the https rc FQDN, so OVERRIDE NEXTAUTH_URL with it unconditionally.
        # (Bug: a value bled in from project_settings — keyed to the dev domain — left RC's
        # NEXTAUTH_URL = dev domain, so RC logins redirected to the dev app and never hit
        # the rc/prod DB. The env-specific serving origin must always win.)
        env_vars = dict(env_vars or {})
        env_vars["NEXTAUTH_URL"] = fqdn_url
        env_vars = self._mirror_public_nextauth_url(env_vars)

        _deploying_rc_projects.add(project_id)
        try:
            # dev와 동일 인스턴스를 공유하므로 dev용 정비 작업 재사용
            await self._docker_prune_dev()
            await self._ensure_apt_mirror_dev()

            # 기존 rc 앱이 있으면 재배포
            existing = await coolify_service.find_rc_app_by_project_id(project_id)
            if existing:
                app_uuid = existing.get("uuid", "")
                logger.info("[Project#%d] Redeploying rc app %s", project_id, app_uuid)
                await self._save_coolify_uuid(project_id, "rc", app_uuid)

                # Baseline env 매번 재적용 (ENV_CONFIG 변경 시 기존 앱도 동기화)
                await coolify_service.set_db_env(app_uuid, project_id, "rc", db_source_project_id=await self._get_db_source(project_id))

                # build_command 매번 보장 (기존 앱에도 패치 반영 — sed→npm ci&&build)
                await coolify_service.ensure_rc_build_command(app_uuid, project_id)

                if env_vars:
                    for key, value in env_vars.items():
                        await coolify_service.set_env_var(app_uuid, key, value)

                force = await self._should_force_rebuild_for_next_public(app_uuid, env_vars)
                result = await coolify_service.deploy(app_uuid, force=force)
                _deploying_rc_projects.discard(project_id)

                return {
                    "success": True,
                    "coolify_app_uuid": app_uuid,
                    "deploy_url": fqdn_url,
                    **result,
                }

            # 신규 rc 앱 — dev 인스턴스 확보
            logger.info("[Project#%d] Creating new rc app", project_id)
            infra = await lightsail_service.ensure_dev_instance()
            if not infra:
                _deploying_rc_projects.discard(project_id)
                return {"success": False, "error": "Failed to provision dev instance for rc"}

            server_uuid = infra["server_uuid"]
            dev_ip = infra["ip"]

            # DNS 충돌 검사: 이미 다른 IP를 가리키면 거부 (같은 dev IP면 idempotent)
            existing_ip = await lightsail_service.check_dns_record(record_name, self.RC_DOMAIN_ZONE)
            if existing_ip and existing_ip != dev_ip:
                _deploying_rc_projects.discard(project_id)
                return {"success": False, "error": f"{fqdn_host} 는 이미 {existing_ip} 로 사용 중입니다"}

            # Route53 A레코드 → dev 서버 IP
            if not await lightsail_service.create_dns_record(record_name, dev_ip, self.RC_DOMAIN_ZONE):
                _deploying_rc_projects.discard(project_id)
                return {"success": False, "error": "DNS 레코드 생성 실패"}

            # Coolify rc 앱 생성 (포트 3300+, health check 활성)
            # 신규 앱 생성 전에 배포 키를 확보한다. 하드코딩 맵에 없는 저장소는
            # 여기서 자동 발급/등록되고, 실패하면 종전 기본 키로 진행한다(fail-open).
            key_uuid, key_msg = await deploy_key_service.ensure_deploy_key(repo_url)
            if not key_uuid:
                logger.warning("[Project#%d] rc 배포 키 미확보 — 기본 키로 진행: %s", project_id, key_msg)

            app_result = await coolify_service.create_rc_application(
                project_id=project_id,
                branch_name=branch_name,
                server_uuid=server_uuid,
                repo_url=repo_url,
                private_key_uuid=key_uuid or "",
            )
            app_uuid = app_result.get("uuid", "")

            if not app_uuid:
                _deploying_rc_projects.discard(project_id)
                return {"success": False, "error": "Failed to create rc app"}

            await self._save_coolify_uuid(project_id, "rc", app_uuid)

            # DB env (rc → DB_NAME=p{id}_db, dev와 schema 공유)
            await coolify_service.set_db_env(app_uuid, project_id, "rc", db_source_project_id=await self._get_db_source(project_id))

            if env_vars:
                for key, value in env_vars.items():
                    await coolify_service.set_env_var(app_uuid, key, value)

            # FQDN 설정 (https) — Traefik이 DNS-01로 LE 인증서 발급
            await coolify_service.update_fqdn(app_uuid, fqdn_url)

            # 프로젝트에 rc_domain 저장
            await self._save_rc_domain(project_id, fqdn_host)

            # 배포 트리거
            deploy_result = await coolify_service.deploy(app_uuid, force=False)

            logger.info(
                "[Project#%d] Rc deploy triggered: app=%s, fqdn=%s, port=%d",
                project_id, app_uuid, fqdn_host, coolify_service.rc_port(project_id),
            )

            _deploying_rc_projects.discard(project_id)
            return {
                "success": True,
                "coolify_app_uuid": app_uuid,
                "deploy_url": fqdn_url,
                **deploy_result,
            }

        except Exception as e:
            _deploying_rc_projects.discard(project_id)
            logger.error("[Project#%d] Rc deploy failed: %s", project_id, e)
            return {"success": False, "error": str(e)}

    @staticmethod
    async def _save_rc_domain(project_id: int, fqdn_host: str) -> None:
        """Persist rc_domain on the project record."""
        from app.models import async_session_maker, Project
        from sqlalchemy import select
        try:
            async with async_session_maker() as db:
                result = await db.execute(select(Project).where(Project.id == project_id))
                project = result.scalar_one_or_none()
                if project:
                    project.rc_domain = fqdn_host
                    await db.commit()
        except Exception as e:
            logger.warning("[Project#%d] Failed to save rc_domain: %s", project_id, e)

    async def _deploy_via_coolify(
        self,
        project_id: int,
        project_name: str,
        branch_name: str,
        repo_url: str = "",
        coolify_app_uuid: str = "",
        domain: str = "jan2s.ai",
        env_vars: Optional[Dict[str, str]] = None,
        subdomain: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Deploy to prod via Coolify API."""
        from app.services.coolify_service import coolify_service
        from app.services.deploy_key_service import deploy_key_service

        _deploying_prod_projects.add(project_id)
        try:
            # Check if app already exists in Coolify (by name convention)
            if not coolify_app_uuid:
                existing = await coolify_service.find_app_by_project_id(project_id)
                if existing:
                    coolify_app_uuid = existing.get("uuid", "")

            # NextAuth public origin for prod. Prod uses a per-project CUSTOM domain
            # (e.g. https://www.minnanocare.jp), so the computed {sub}.{domain} is a
            # last resort — it is derived from the PROJECT NAME and has no reason to
            # match the domain the app is actually served at. 우선순위:
            #   1) project_settings(allowed_origins) — env_vars에 이미 실려 온다
            #   2) **Coolify에 등록된 앱의 실제 FQDN** ← 기존 앱은 여기서 끝난다
            #   3) 프로젝트명에서 계산한 {sub}.{domain} — 아직 앱이 없을 때만
            # 2번이 없어서, 커스텀 서브도메인으로 배포된 앱을 재배포하면 NEXTAUTH_URL이
            # 엉뚱한 값으로 덮였다. 실측(프로젝트 91): 실제 도메인은 dongdong.jan2s.ai인데
            # integrated-ward-management-demo.jan2s.ai가 들어가 CSRF 화이트리스트
            # (csrf.ts가 NEXTAUTH_URL로 구성)에서 밀려 로그인이 403 Origin mismatch로 죽었다.
            # NextAuth의 OAuth callback URL도 이 값 기준이라 같은 이유로 깨진다.
            if not (env_vars and env_vars.get("NEXTAUTH_URL")):
                origin = ""
                if coolify_app_uuid:
                    origin = await self._live_fqdn_origin(coolify_app_uuid)
                if not origin:
                    sub_for_url = subdomain
                    if not sub_for_url:
                        from app.services.spec_gen_service import korean_to_english_name
                        sub_for_url = korean_to_english_name(project_name).replace("_", "-")
                    origin = f"https://{sub_for_url}.{domain}"
                env_vars = dict(env_vars or {})
                env_vars["NEXTAUTH_URL"] = origin
            env_vars = self._mirror_public_nextauth_url(env_vars)

            if coolify_app_uuid:
                # Existing app — ensure health check enabled, update env vars, then redeploy
                logger.info("[Project#%d] Redeploying existing Coolify app %s", project_id, coolify_app_uuid)
                await coolify_service.enable_health_check(coolify_app_uuid)

                # baseline env(DB_* + 세션 시크릿 + TZ)를 재배포마다 다시 적용한다 —
                # dev(위)·rc와 같은 이유이고, 여기만 빠져 있었다. 이게 없으면
                # ENV_CONFIG를 고쳐도 **이미 만들어진 prod 앱은 영원히 못 받는다**
                # (set_db_env가 신규 생성 분기에서만 돌았다). JWT_SECRET 누락으로
                # 리얼 로그인이 500이던 프로젝트 91이 정확히 이 상태였다 —
                # 값을 채워도 재배포로 전달될 경로가 없었다. set_env_var는 멱등(POST-or-PATCH).
                await coolify_service.set_db_env(coolify_app_uuid, project_id, "prod", db_source_project_id=await self._get_db_source(project_id))

                # Update env vars (API keys, etc.) before redeploy
                if env_vars:
                    for key, value in env_vars.items():
                        await coolify_service.set_env_var(coolify_app_uuid, key, value)

                result = await coolify_service.deploy(coolify_app_uuid)
                _deploying_prod_projects.discard(project_id)
                return {"success": True, "coolify_app_uuid": coolify_app_uuid, **result}

            # New app — auto-create Lightsail instance + register in Coolify + deploy
            logger.info("[Project#%d] Creating new Coolify app for prod", project_id)

            from app.services.lightsail_service import lightsail_service

            # Resolve subdomain early to check for conflicts BEFORE creating resources
            if not subdomain:
                from app.services.spec_gen_service import korean_to_english_name
                subdomain = korean_to_english_name(project_name).replace("_", "-")

            existing_ip = await lightsail_service.check_dns_record(subdomain, domain)
            if existing_ip:
                logger.warning(
                    "[Project#%d] Subdomain conflict: %s.%s already points to %s",
                    project_id, subdomain, domain, existing_ip,
                )
                _deploying_prod_projects.discard(project_id)
                return {"success": False, "error": f"Subdomain '{subdomain}.{domain}' is already in use (points to {existing_ip})"}

            # Ensure Lightsail instance exists (create + setup + register if needed)
            infra = await lightsail_service.ensure_instance_for_project(project_id)
            if not infra:
                return {"success": False, "error": "Failed to provision Lightsail instance"}

            server_uuid = infra["server_uuid"]

            # Create application
            # 신규 앱 생성 전에 배포 키를 확보한다. 하드코딩 맵에 없는 저장소는
            # 여기서 자동 발급/등록되고, 실패하면 종전 기본 키로 진행한다(fail-open).
            key_uuid, key_msg = await deploy_key_service.ensure_deploy_key(repo_url)
            if not key_uuid:
                logger.warning("[Project#%d] prod 배포 키 미확보 — 기본 키로 진행: %s", project_id, key_msg)

            app_result = await coolify_service.create_application(
                project_id=project_id,
                branch_name=branch_name,
                server_uuid=server_uuid,
                repo_url=repo_url,
                private_key_uuid=key_uuid or "",
            )
            app_uuid = app_result.get("uuid", "")

            if not app_uuid:
                return {"success": False, "error": "Failed to create Coolify app"}

            # Save UUID to project
            await self._save_coolify_uuid(project_id, "prod", app_uuid)

            # Set DB environment variables
            await coolify_service.set_db_env(app_uuid, project_id, "prod", db_source_project_id=await self._get_db_source(project_id))

            # Set additional env vars
            if env_vars:
                for key, value in env_vars.items():
                    await coolify_service.set_env_var(app_uuid, key, value)

            # Set FQDN + create DNS record (subdomain already resolved above)
            fqdn = f"https://{subdomain}.{domain}"

            await coolify_service.update_fqdn(app_uuid, fqdn)
            await lightsail_service.create_dns_record(subdomain, infra["ip"], domain)

            # Trigger deploy
            deploy_result = await coolify_service.deploy(app_uuid)

            # Lock down SSH after deploy is triggered (Coolify already connected)
            await lightsail_service.lock_down_ssh(project_id)

            logger.info(
                "[Project#%d] Coolify prod deploy triggered: app=%s, fqdn=%s",
                project_id, app_uuid, fqdn,
            )

            _deploying_prod_projects.discard(project_id)
            return {
                "success": True,
                "coolify_app_uuid": app_uuid,
                "deploy_url": fqdn,
                **deploy_result,
            }

        except Exception as e:
            _deploying_prod_projects.discard(project_id)
            logger.error("[Project#%d] Coolify deploy failed: %s", project_id, e)
            return {"success": False, "error": str(e)}

    async def health_check(self) -> bool:
        """Check dev CD service health"""
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(f"{self.api_url}/health")
                return response.status_code == 200
        except Exception:
            return False


cd_client = CDClient()
