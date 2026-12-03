"""Coolify API Service for prod deployments.

Manages application lifecycle on Coolify:
- Create application (GitHub repo → Docker container)
- Set environment variables (DB credentials, etc.)
- Trigger deployment
- Check deployment status

Reference: my-developer/src/services/coolify-service.ts
"""

import logging
import time
from typing import Any, Dict, Optional

import httpx

logger = logging.getLogger(__name__)

COOLIFY_BASE_URL = "http://18.178.164.80:8000/api/v1"
COOLIFY_API_TOKEN = "3|PYAK09X8d4RM9a3dItou9hxNgbsoStGXqZ18inRx"
COOLIFY_PROJECT_UUID = "fgnf2julpwxrjh1y7mxoxcez"  # jang2su-apps
COOLIFY_PRIVATE_KEY_UUID = "zugfza89dq9je6ra9y8r281g"  # jang2su-deploy key (default)
COOLIFY_ENVIRONMENT_NAME = "production"

# GitHub repo for dev-factory deployed apps
from app.core.repo_defaults import GITHUB_OWNER as GITHUB_REPO_OWNER  # noqa: E402
GITHUB_REPO_NAME = "project-default"  # the template (app/core/repo_defaults.py); unknown repo names fall back to the default deploy key

# Deploy key mapping: repo name → Coolify private key UUID.
# ⚠️ 이 맵은 **레거시 고정 매핑**이다. 여기 없는 저장소(= git에서 직접 등록한 신규
# 프로젝트)는 기본 키로 fallback해 Coolify가 clone하지 못했다. 신규 저장소는
# `deploy_key_service.ensure_deploy_key()`가 키를 자동 발급/등록하고 그 UUID를
# `private_key_uuid` 인자로 넘겨준다(맵에 있는 저장소는 종전대로 이 값을 쓴다).
# NOTE: these UUIDs must match keys that currently exist in Coolify
# (GET /security/keys). A stale UUID makes NEW app creation fail with
# "Private Key not found" (404) while existing apps keep re-deploying fine
# (re-deploy doesn't read the map). minnanocare-jp's old UUID
# (vg4gs8kc8ogk8cgc88os8cgc) was no longer present in Coolify, which broke
# new dev/rc app creation (verified: alpha p80 RC + local p215 both 404'd).
# Reconciled to the live UUIDs below (verified via GET /security/keys).
DEPLOY_KEY_MAP = {
    "jang2su-prototype": COOLIFY_PRIVATE_KEY_UUID,
    "jangisu-ci": "cmxaneqjlca3dnwoedggecwo",          # jangisu-ci-deploy
    "ai-rescue": "qwok4sc04wc8ws4sccoo804o",            # ⚠️ no matching key in Coolify — create one before deploying ai-rescue
    "minnanocare-jp": "bjfw2ghu2czlfvnk6qvbac73",      # minnanocare-jp-deploy (used by p70/p80; verified new-create works)
    "minnanocare-jp-admin": "k10cq1f2q6v9krc5m3uo0oup",  # minnanocare-jp-admin-deploy (private repo; admin console p81 dev/rc)
}


class CoolifyService:
    """Coolify API wrapper for prod deployments."""

    def __init__(
        self,
        base_url: str = COOLIFY_BASE_URL,
        api_token: str = COOLIFY_API_TOKEN,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_token = api_token

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _request(
        self,
        method: str,
        path: str,
        data: Optional[Dict[str, Any]] = None,
        retries: int = 3,
        expected_statuses: Optional[frozenset] = None,
    ) -> Dict[str, Any]:
        """Make Coolify API request with exponential backoff retry.

        `expected_statuses` 는 **호출부가 제어 흐름으로 쓰는** 상태코드다. 여전히 예외를
        던지지만(호출부가 그걸 잡는 게 설계다) 로그는 DEBUG 로 낮춘다.

        ⚠️ 왜 필요한가: `set_env_var` 는 "POST 로 만들고 이미 있으면 409 를 받아 PATCH" 라는
        **정상 경로**인데, 여기가 모든 4xx 를 ERROR 로 찍어서 배포 1회마다 env 개수만큼
        가짜 ERROR 가 쌓였다. 실측 2026-08-17~19 **37시간에 1,232건**, 그 기간 ERROR 로그의
        사실상 전부다. 그 노이즈가 진짜 신호를 덮었다 — 08-15·16 에 코드리뷰가 이틀 밤 통째로
        죽으면서 남긴 `Prompt is too long` ERROR 18건이 이 잡음에 묻혀 **나흘간 아무도 못 봤다.**
        「ERROR 0건」을 건강 신호로 쓰려면 ERROR 가 실제로 비정상일 때만 찍혀야 한다.
        """
        from app.services.deploy_mode import CoolifyDisabledError, coolify_enabled, disabled_reason
        if not coolify_enabled():
            # CD_MODE=local: nothing here may reach the network. Raising (not returning
            # {}) keeps every caller's error path honest — an empty dict would read as
            # "no apps / no deployment" and silently change decisions.
            raise CoolifyDisabledError(f"{disabled_reason()}: {method} {path}")
        url = f"{self.base_url}{path}"

        for attempt in range(1, retries + 1):
            try:
                async with httpx.AsyncClient(timeout=30) as client:
                    if method == "GET":
                        resp = await client.get(url, headers=self._headers())
                    elif method == "POST":
                        resp = await client.post(url, headers=self._headers(), json=data)
                    elif method == "PATCH":
                        resp = await client.patch(url, headers=self._headers(), json=data)
                    elif method == "DELETE":
                        resp = await client.delete(url, headers=self._headers())
                    else:
                        raise ValueError(f"Unsupported method: {method}")

                    content_type = resp.headers.get("content-type", "")
                    body = resp.json() if "application/json" in content_type else {}

                    if resp.status_code >= 500 or resp.status_code == 429:
                        if attempt < retries:
                            delay = min(2 ** (attempt - 1), 10)
                            logger.warning(
                                "Coolify API %s %s returned %d, retrying in %ds...",
                                method, path, resp.status_code, delay,
                            )
                            time.sleep(delay)
                            continue

                    if resp.status_code >= 400:
                        # 예외는 그대로 던진다 — 호출부의 제어 흐름이 그것에 걸려 있다.
                        # 바뀌는 것은 **로그 등급뿐**이다.
                        if expected_statuses and resp.status_code in expected_statuses:
                            logger.debug("Coolify API %s %s returned expected %d: %s",
                                         method, path, resp.status_code, body)
                        else:
                            logger.error("Coolify API error %d: %s", resp.status_code, body)
                        raise Exception(f"Coolify API error ({resp.status_code}): {body}")

                    return body

            except httpx.HTTPError as e:
                if attempt < retries:
                    delay = min(2 ** (attempt - 1), 10)
                    logger.warning("Coolify API request failed (attempt %d): %s", attempt, e)
                    time.sleep(delay)
                    continue
                raise

        raise Exception(f"Coolify API failed after {retries} attempts")

    async def get_environment(self) -> Dict[str, Any]:
        """Get or find the environment for our project."""
        result = await self._request("GET", f"/projects/{COOLIFY_PROJECT_UUID}/environments")
        if isinstance(result, list) and result:
            return result[0]
        return result

    @staticmethod
    def _to_ssh_url(repo_url: str) -> str:
        """Convert HTTPS repo URL to SSH format for Coolify.
        e.g. https://github.com/WooDangTT/ai-rescue → git@github.com:WooDangTT/ai-rescue.git
        """
        url = repo_url.rstrip("/").removesuffix(".git")
        if url.startswith("https://github.com/"):
            path = url.replace("https://github.com/", "")
            return f"git@github.com:{path}.git"
        if url.startswith("git@"):
            return url if url.endswith(".git") else f"{url}.git"
        return repo_url

    @staticmethod
    def _get_deploy_key_uuid(repo_url: str) -> str:
        """Get the Coolify deploy key UUID for a given repo URL."""
        url = repo_url.rstrip("/").removesuffix(".git")
        # Extract repo name from URL (e.g. "ai-rescue" from "https://github.com/WooDangTT/ai-rescue")
        repo_name = url.rsplit("/", 1)[-1] if "/" in url else url
        return DEPLOY_KEY_MAP.get(repo_name, COOLIFY_PRIVATE_KEY_UUID)

    async def create_application(
        self,
        project_id: int,
        branch_name: str,
        server_uuid: str,
        repo_url: str = "",
        private_key_uuid: str = "",
    ) -> Dict[str, Any]:
        """Create a Coolify application on a specific server.

        Args:
            project_id: dev-factory project ID
            branch_name: Git branch (e.g., project_206)
            server_uuid: Coolify server UUID to deploy on
            repo_url: Git repository URL (HTTPS or SSH)
        """
        git_repo = self._to_ssh_url(repo_url) if repo_url else f"git@github.com:{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}.git"

        logger.info(
            "[Project#%d] Creating Coolify app: branch=%s, server=%s, repo=%s",
            project_id, branch_name, server_uuid, git_repo,
        )

        payload = {
            "project_uuid": COOLIFY_PROJECT_UUID,
            "environment_name": COOLIFY_ENVIRONMENT_NAME,
            "server_uuid": server_uuid,
            "name": f"jang2su-p{project_id}",
            "description": f"dev-factory project {project_id}",
            "git_repository": git_repo,
            "git_branch": branch_name,
            "private_key_uuid": private_key_uuid or (self._get_deploy_key_uuid(repo_url) if repo_url else COOLIFY_PRIVATE_KEY_UUID),
            "build_pack": "nixpacks",
            "ports_exposes": "3000",
            "instant_deploy": False,
        }

        result = await self._request("POST", "/applications/private-deploy-key", payload)
        app_uuid = result.get("uuid", "")
        logger.info("[Project#%d] Coolify app created: %s", project_id, app_uuid)

        # Enable health check for rolling updates (failed deploy keeps old container)
        if app_uuid:
            await self.enable_health_check(app_uuid)

        return result

    async def set_env_var(
        self,
        app_uuid: str,
        key: str,
        value: str,
        is_preview: bool = False,
    ) -> None:
        """Set environment variable on a Coolify application.

        Uses POST to create; falls back to PATCH if the key already exists (409).
        """
        try:
            # 409(이미 존재)는 오류가 아니라 **아래 PATCH 분기로 가는 정상 경로**다.
            # 선언하지 않으면 배포마다 env 개수만큼 가짜 ERROR 가 쌓인다(위 주석 참조).
            await self._request("POST", f"/applications/{app_uuid}/envs", {
                "key": key,
                "value": value,
                "is_preview": is_preview,
            }, expected_statuses=frozenset({409}))
        except Exception as e:
            if "409" in str(e):
                await self._request("PATCH", f"/applications/{app_uuid}/envs", {
                    "key": key,
                    "value": value,
                    "is_preview": is_preview,
                })
            else:
                raise

    async def set_db_env(
        self,
        app_uuid: str,
        project_id: int,
        environment: str = "prod",
        db_source_project_id: Optional[int] = None,
    ) -> None:
        """Set DB environment variables for a deployed app.

        admin: db_source_project_id가 주어지면 자기 DB(DB_*=p{id}_db)에 더해
        관리 대상 프로젝트 DB(SOURCE_DB_*=p{source}_db)를 같은 환경 RDS로 추가 주입한다
        (RAG_DB_* 패턴과 동일 — 앱이 두 DB를 동시에 본다)."""
        from app.services.cd_client_service import CDClient

        env_config = CDClient.ENV_CONFIG.get(environment, CDClient.ENV_CONFIG["dev"])

        for key, value in env_config.items():
            await self.set_env_var(app_uuid, key, value)

        # DB_NAME: 모든 환경(dev/rc/prod)이 동일 스키마 `p{id}_db`를 사용한다.
        # 단 호스트(RDS)가 다르다: dev=BETA RDS, **rc=prod와 동일 PROD RDS**, prod=PROD RDS.
        # 즉 RC와 PROD는 PROD RDS의 같은 `p{id}_db`를 공유한다 — RC QA/테스트가 실제 prod
        # 데이터에 반영되도록(별도 `p{id}_rc_db` 없음). 데이터는 공유하되 JWT/NextAuth 시크릿이
        # 환경별로 달라 세션 cross-env 재사용은 차단된다. (호스트/크리덴셜은 ENV_CONFIG 참조.)
        # lib/db.ts의 ensureSchema()가 CREATE DATABASE IF NOT EXISTS로 lazy 생성하므로,
        # RC가 먼저 만든 prod DB는 이후 prod 배포 시 재생성 없이 그대로 재사용(skip)된다.
        db_name = f"p{project_id}_db"
        await self.set_env_var(app_uuid, "DB_NAME", db_name)

        # admin: 관리 대상 프로젝트 DB를 SOURCE_DB_*로 추가 주입한다. 호스트/크리덴셜은
        # 현재 환경의 RDS와 동일(env_config) — dev=BETA(=대상 dev DB), rc=PROD(=대상 prod DB).
        # 어드민 앱은 자기 DB(DB_*)와 관리 대상 DB(SOURCE_DB_*)를 동시에 연결한다.
        if db_source_project_id:
            source_db = f"p{db_source_project_id}_db"
            await self.set_env_var(app_uuid, "SOURCE_DB_HOST", env_config["DB_HOST"])
            await self.set_env_var(app_uuid, "SOURCE_DB_PORT", env_config.get("DB_PORT", "3306"))
            await self.set_env_var(app_uuid, "SOURCE_DB_USER", env_config["DB_USER"])
            await self.set_env_var(app_uuid, "SOURCE_DB_PASSWORD", env_config["DB_PASSWORD"])
            await self.set_env_var(app_uuid, "SOURCE_DB_NAME", source_db)
            logger.info("[Project#%d] SOURCE_DB env injected (source=%s, env=%s)",
                        project_id, source_db, environment)
        else:
            # 어드민→일반 강등 시 잔존 SOURCE_DB_*가 다른 프로젝트 DB로 계속 연결되는 걸 막는다.
            # 삭제 API가 없어 빈값으로 무력화. 실패해도 배포를 막지 않는다(best-effort).
            try:
                for k in ("SOURCE_DB_HOST", "SOURCE_DB_PORT", "SOURCE_DB_USER",
                          "SOURCE_DB_PASSWORD", "SOURCE_DB_NAME"):
                    await self.set_env_var(app_uuid, k, "")
            except Exception as e:  # noqa: BLE001 — 클리어 실패가 배포를 막지 않게
                logger.warning("[Project#%d] SOURCE_DB 클리어 실패(무시): %s", project_id, e)

        # Set timezone
        await self.set_env_var(app_uuid, "TZ", "Asia/Seoul")

        # RAG 리트리벌 env — RAG 활성(참조 컬렉션 ≥1개) 프로젝트에만 주입(비-RAG 앱엔 안 줌).
        # factory_rag는 단일 스토어로 **Prod RDS**에 있으므로 dev/rc/prod 모두 RAG_DB_HOST는
        # prod를 가리킨다(일반 DB_*는 환경별 RDS, RAG_DB_*만 별도로 Prod RDS의 factory_rag).
        # 색인(factory)과 질의(앱)가 같은 임베딩 모델을 써야 내적이 유효 → RAG_EMBED_MODEL 핀.
        #
        # KB는 **이름 있는 컬렉션** 단위. 프로젝트가 참조하는 컬렉션 kb_key들을 **RAG_KB_KEYS**
        # (콤마구분)로 주입한다 → 앱(TS)은 `WHERE collection_id IN (SELECT id FROM rag_repos
        # WHERE repo_key IN (…))` 로 합집합 조회. 정수 변환·포인터 해석 불필요.
        try:
            from app.services import rag_ingest_service
            keys = await rag_ingest_service._project_collection_keys(project_id)
            if keys:
                prod_cfg = CDClient.ENV_CONFIG["prod"]
                rag_env = {
                    "RAG_DB_HOST": prod_cfg["DB_HOST"],
                    "RAG_DB_PORT": prod_cfg.get("DB_PORT", "3306"),
                    "RAG_DB_USER": prod_cfg["DB_USER"],
                    "RAG_DB_PASSWORD": prod_cfg["DB_PASSWORD"],
                    "RAG_DB_NAME": "factory_rag",
                    "RAG_KB_KEYS": ",".join(keys),
                    "RAG_EMBED_MODEL": rag_ingest_service.EMBED_MODEL,
                }
                for k, v in rag_env.items():
                    await self.set_env_var(app_uuid, k, v)
                logger.info("[Project#%d] RAG env injected (kb_keys=%s, env=%s)",
                            project_id, keys, environment)
        except Exception as e:  # noqa: BLE001 — RAG env 주입 실패가 배포를 막지 않게
            logger.warning("[Project#%d] RAG env 주입 skip: %s", project_id, e)

        logger.info("[Project#%d] DB env vars set (env=%s, db_name=%s)", project_id, environment, db_name)

    async def enable_health_check(self, app_uuid: str) -> None:
        """Enable health check for rolling updates.

        When enabled, Coolify keeps the old container running until the new one
        passes health checks. If the new container fails, the old one continues
        serving traffic (automatic rollback).
        """
        logger.info("Enabling health check for app %s", app_uuid)
        await self._request("PATCH", f"/applications/{app_uuid}", {
            "health_check_enabled": True,
            "health_check_path": "/",
            "health_check_port": "3000",
            "health_check_interval": 30,
            "health_check_timeout": 10,
            "health_check_retries": 3,
            "health_check_start_period": 30,
        })

    async def deploy(self, app_uuid: str, force: bool = True) -> Dict[str, Any]:
        """Trigger deployment (full rebuild). Returns deployment info including deployment_uuid."""
        logger.info("Deploying app %s (force=%s)", app_uuid, force)
        force_param = "&force=true" if force else ""
        result = await self._request("GET", f"/deploy?uuid={app_uuid}{force_param}")
        # Extract deployment_uuid from response
        deployments = result.get("deployments", [])
        if deployments:
            result["deployment_uuid"] = deployments[0].get("deployment_uuid", "")
        return result

    async def get_latest_deployment(self, app_uuid: str) -> Optional[Dict[str, Any]]:
        """Get latest deployment info for an app (commit, status, timestamps)."""
        try:
            result = await self._request("GET", f"/deployments/applications/{app_uuid}?take=1")
            deployments = result.get("deployments", [])
            if deployments:
                d = deployments[0]
                return {
                    "deployment_uuid": d.get("deployment_uuid", ""),
                    "status": d.get("status", ""),
                    "commit": (d.get("commit") or "")[:8],
                    "commit_full": d.get("commit") or "",
                    "created_at": d.get("created_at"),
                    "finished_at": d.get("finished_at"),
                }
        except Exception as e:
            logger.warning("Failed to get latest deployment for %s: %s", app_uuid, e)
        return None

    async def get_deployment_logs(self, deployment_uuid: str) -> str:
        """배포 1건의 원시 로그(JSON 문자열). 실패 사유를 뽑기 위한 유일한 출처.

        지금까지 이 값은 **팩토리 어디에도 남지 않았다** — 배포가 왜 죽었는지 알려면 사람이
        Coolify API 를 직접 두드려야 했고, 그래서 2026-08-20 사고의 원인은 12시간 동안
        아무도 몰랐다. `deploy_failure.extract_failure_reason` 이 이 문자열을 읽는다.
        """
        try:
            result = await self._request("GET", f"/deployments/{deployment_uuid}")
            return result.get("logs") or ""
        except Exception as e:  # noqa: BLE001 — 사유를 못 얻어도 재배포 판단은 계속된다
            logger.warning("Failed to get deployment logs for %s: %s", deployment_uuid, e)
            return ""

    async def get_deployment_status(self, deployment_uuid: str) -> str:
        """Get deployment status: queued/in_progress/finished/failed."""
        result = await self._request("GET", f"/deployments/{deployment_uuid}")
        return result.get("status", "unknown")

    async def get_application(self, app_uuid: str) -> Dict[str, Any]:
        """Get application details."""
        return await self._request("GET", f"/applications/{app_uuid}")

    async def get_application_status(self, app_uuid: str) -> str:
        """Get application runtime status (running, exited, etc.)."""
        result = await self._request("GET", f"/applications/{app_uuid}")
        return result.get("status", "unknown")

    async def delete_application(self, app_uuid: str) -> None:
        """Delete a Coolify application."""
        logger.info("Deleting Coolify app %s", app_uuid)
        await self._request("DELETE", f"/applications/{app_uuid}")

    async def list_servers(self) -> list:
        """List all Coolify servers."""
        return await self._request("GET", "/servers")

    async def update_fqdn(self, app_uuid: str, fqdn: str) -> None:
        """Set the FQDN (domain) for an application."""
        await self._request("PATCH", f"/applications/{app_uuid}", {
            "domains": fqdn,
        })
        logger.info("FQDN set: %s → %s", app_uuid, fqdn)

    async def list_project_apps(self) -> list:
        """List all apps in our Coolify project (jang2su-apps)."""
        result = await self._request(
            "GET", f"/projects/{COOLIFY_PROJECT_UUID}/{COOLIFY_ENVIRONMENT_NAME}"
        )
        return result.get("applications", []) if isinstance(result, dict) else []

    async def find_app_by_project_id(self, project_id: int) -> Optional[Dict[str, Any]]:
        """Find Coolify app for a dev-factory project by name convention (jang2su-p{id})."""
        apps = await self.list_project_apps()
        target_name = f"jang2su-p{project_id}"
        for app in apps:
            if isinstance(app, dict) and app.get("name") == target_name:
                return app
        return None

    async def find_dev_app_by_project_id(self, project_id: int) -> Optional[Dict[str, Any]]:
        """Find Coolify dev app by name convention (jang2su-dev-p{id})."""
        apps = await self.list_project_apps()
        target_name = f"jang2su-dev-p{project_id}"
        for app in apps:
            if isinstance(app, dict) and app.get("name") == target_name:
                return app
        return None

    async def find_rc_app_by_project_id(self, project_id: int) -> Optional[Dict[str, Any]]:
        """Find Coolify rc app by name convention (jang2su-rc-p{id})."""
        apps = await self.list_project_apps()
        target_name = f"jang2su-rc-p{project_id}"
        for app in apps:
            if isinstance(app, dict) and app.get("name") == target_name:
                return app
        return None

    @staticmethod
    def dev_port(project_id: int) -> int:
        """Deterministic dev port: 3000 + (project_id % 300)."""
        return 3000 + (project_id % 300)

    @staticmethod
    def rc_port(project_id: int) -> int:
        """Deterministic rc port: 3300 + (project_id % 300). 비충돌 with dev(3000-3299)."""
        return 3300 + (project_id % 300)

    async def create_dev_application(
        self,
        project_id: int,
        branch_name: str,
        server_uuid: str,
        repo_url: str = "",
        private_key_uuid: str = "",
    ) -> Dict[str, Any]:
        """Create a Coolify dev application with port mapping, no health check.

        Args:
            project_id: dev-factory project ID
            branch_name: Git branch (e.g., project_206)
            server_uuid: Shared dev server UUID
            repo_url: Git repository URL (HTTPS or SSH)
        """
        git_repo = self._to_ssh_url(repo_url) if repo_url else f"git@github.com:{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}.git"
        port = self.dev_port(project_id)
        logger.info(
            "[Project#%d] Creating Coolify dev app: branch=%s, port=%d, repo=%s",
            project_id, branch_name, port, git_repo,
        )

        payload = {
            "project_uuid": COOLIFY_PROJECT_UUID,
            "environment_name": COOLIFY_ENVIRONMENT_NAME,
            "server_uuid": server_uuid,
            "name": f"jang2su-dev-p{project_id}",
            "description": f"dev-factory dev project {project_id}",
            "git_repository": git_repo,
            "git_branch": branch_name,
            "private_key_uuid": private_key_uuid or (self._get_deploy_key_uuid(repo_url) if repo_url else COOLIFY_PRIVATE_KEY_UUID),
            "build_pack": "nixpacks",
            "ports_exposes": "3000",
            "ports_mappings": f"{port}:3000",
            "instant_deploy": False,
        }

        result = await self._request("POST", "/applications/private-deploy-key", payload)
        app_uuid = result.get("uuid", "")
        logger.info("[Project#%d] Coolify dev app created: %s (port %d)", project_id, app_uuid, port)

        # Disable health check for dev (no rolling update needed)
        if app_uuid:
            await self._request("PATCH", f"/applications/{app_uuid}", {
                "health_check_enabled": False,
            })

        return result

    @staticmethod
    def _rc_build_command(project_id: int) -> str:
        """RC 빌드 시 lib/db.ts의 하드코딩된 schema를 process.env.DB_NAME 인지 패턴으로 자동 패치.

        ⚠️ schema 통합 정책(RC와 dev가 `p{id}_db` 공유) 이후 이 sed는 효과적으로 no-op:
        주입 DB_NAME(p{id}_db)과 fallback(p{id}_db)이 같아져서 어느 경로로 가도 같은 schema를
        본다. 그래도 유지하는 이유는 (a) 가이드의 env-aware 패턴과의 일관성, (b) 향후 정책이
        다시 바뀔 때 패치 인프라가 이미 있다는 점. 완전 제거를 원하면 `_rc_build_command`/
        `ensure_rc_build_command` 두 메서드와 호출부 모두 정리하는 후속 PR이 깔끔하다.

        동작:
        1. nixpacks가 install 단계 자동 수행 (npm ci)
        2. build 단계에서 sed (sandbox copy만 패치) → npm run build
        3. 런타임에 DB_NAME=p{id}_db env로 ensureSchema()가 IF NOT EXISTS lazy 생성

        매칭 시나리오 (모두 안전):
        - 하드코딩 패턴: 패치 적중, 환경변수 인지 코드로 컴파일
        - 이미 env-aware: sed 미매칭 = no-op (GNU sed exit 0)
        - lib/db.ts 부재: sed 진짜 실패 → && 로 build 차단 → fail-loud

        ! Coolify validator 제약 — `;`는 422 거부, `&&`만 허용 (실험으로 확인).
        """
        # sed: 따옴표 내부의 single-quote, 컨테이너 셸 이스케이프 1회만.
        # &&로 연결 (Coolify validator가 ;을 거부). sed exit 0이면 build 진행:
        #   - 매칭 성공: 패치 후 build (의도된 경로)
        #   - 매칭 실패: no-op 후 build (가이드 따랐으면 발생 안 함)
        #   - 진짜 실패(파일 없음): build 차단 → 배포 실패 → 사용자가 인지
        # npm ci는 nixpacks install 단계가 자동 처리하므로 build_command에는 npm run build만.
        return (
            f"sed -i \"s/const SCHEMA_NAME = 'p{project_id}_db';/"
            f"const SCHEMA_NAME = process.env.DB_NAME || 'p{project_id}_db';/\" "
            "src/lib/db.ts && npm run build"
        )

    async def ensure_rc_build_command(self, app_uuid: str, project_id: int) -> None:
        """기존 RC 앱에도 build_command를 idempotent하게 적용 (재배포 시 매번 보장)."""
        try:
            await self._request("PATCH", f"/applications/{app_uuid}", {
                "build_command": self._rc_build_command(project_id),
            })
        except Exception as e:
            logger.warning("[Project#%d] Failed to set rc build_command: %s", project_id, e)

    async def create_rc_application(
        self,
        project_id: int,
        branch_name: str,
        server_uuid: str,
        repo_url: str = "",
        private_key_uuid: str = "",
    ) -> Dict[str, Any]:
        """Create a Coolify rc application on the shared dev server.

        RC는 dev와 같은 인스턴스를 공유하지만 별도 포트 범위(3300+)와 별도 Coolify 앱명을 사용한다.
        Health check는 활성화 — RC는 안정성 우선(롤링 업데이트).
        build_command로 lib/db.ts 자동 패치 → 코드 수정 없이 BETA RDS 내 schema 격리.
        """
        git_repo = self._to_ssh_url(repo_url) if repo_url else f"git@github.com:{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}.git"
        port = self.rc_port(project_id)
        logger.info(
            "[Project#%d] Creating Coolify rc app: branch=%s, port=%d, repo=%s",
            project_id, branch_name, port, git_repo,
        )

        payload = {
            "project_uuid": COOLIFY_PROJECT_UUID,
            "environment_name": COOLIFY_ENVIRONMENT_NAME,
            "server_uuid": server_uuid,
            "name": f"jang2su-rc-p{project_id}",
            "description": f"dev-factory rc project {project_id}",
            "git_repository": git_repo,
            "git_branch": branch_name,
            "private_key_uuid": private_key_uuid or (self._get_deploy_key_uuid(repo_url) if repo_url else COOLIFY_PRIVATE_KEY_UUID),
            "build_pack": "nixpacks",
            "ports_exposes": "3000",
            "ports_mappings": f"{port}:3000",
            "build_command": self._rc_build_command(project_id),
            "instant_deploy": False,
        }

        result = await self._request("POST", "/applications/private-deploy-key", payload)
        app_uuid = result.get("uuid", "")
        logger.info("[Project#%d] Coolify rc app created: %s (port %d)", project_id, app_uuid, port)

        # RC는 health check 활성 (롤링 업데이트로 QA 화면 다운타임 방지)
        if app_uuid:
            await self.enable_health_check(app_uuid)

        return result

    async def get_rc_status(self, project_id: int) -> Dict[str, Any]:
        """Get rc deployment status for a project."""
        from app.services.cd_client_service import _deploying_rc_projects
        from app.services.file_storage_service import FileStorageService

        if project_id in _deploying_rc_projects:
            return {"deployed": True, "status": "building", "url": None, "app_uuid": None}

        app = await self.find_rc_app_by_project_id(project_id)
        if not app:
            return {"deployed": False, "status": "not_deployed", "url": None, "app_uuid": None}

        status = app.get("status", "unknown")
        if not status.startswith("running"):
            status = "building"

        # RC는 항상 도메인 기반 (FQDN이 우선). 없으면 IP:포트 fallback.
        fqdn = app.get("fqdn", "")
        if fqdn:
            url = fqdn.split(",")[0].strip()
        else:
            dev_ip = FileStorageService().get_setting("dev_server_ip") or ""
            port = self.rc_port(project_id)
            url = f"http://{dev_ip}:{port}" if dev_ip else None

        return {
            "deployed": True,
            "status": status,
            "url": url,
            "app_uuid": app.get("uuid", ""),
        }

    async def get_dev_status(self, project_id: int) -> Dict[str, Any]:
        """Get dev deployment status for a project.

        Returns dict with 'deployed', 'status', 'url', 'app_uuid'.
        """
        from app.services.cd_client_service import _deploying_dev_projects
        from app.services.file_storage_service import FileStorageService

        if project_id in _deploying_dev_projects:
            return {"deployed": True, "status": "building", "url": None, "app_uuid": None}

        app = await self.find_dev_app_by_project_id(project_id)
        if not app:
            return {"deployed": False, "status": "not_deployed", "url": None, "app_uuid": None}

        status = app.get("status", "unknown")
        if not status.startswith("running"):
            status = "building"

        dev_ip = FileStorageService().get_setting("dev_server_ip") or ""
        port = self.dev_port(project_id)
        url = f"http://{dev_ip}:{port}" if dev_ip else None

        return {
            "deployed": True,
            "status": status,
            "url": url,
            "app_uuid": app.get("uuid", ""),
        }

    async def get_prod_status(self, project_id: int) -> Dict[str, Any]:
        """Get prod deployment status for a project.

        Returns dict with 'deployed', 'status', 'url', 'app_uuid'.
        """
        from app.services.cd_client_service import _deploying_prod_projects

        # Check if deployment is in progress (Lightsail creation, etc.)
        if project_id in _deploying_prod_projects:
            return {"deployed": True, "status": "building", "url": None, "app_uuid": None}

        app = await self.find_app_by_project_id(project_id)
        if not app:
            return {"deployed": False, "status": "not_deployed", "url": None, "app_uuid": None}

        status = app.get("status", "unknown")

        # exited/unknown = not yet running. Treat as "building" since
        # Coolify deploys automatically after app creation.
        if not status.startswith("running"):
            status = "building"

        return {
            "deployed": True,
            "status": status,
            "url": app.get("fqdn", ""),
            "app_uuid": app.get("uuid", ""),
        }


coolify_service = CoolifyService()
