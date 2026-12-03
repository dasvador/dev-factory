"""Coolify 배포 키 자동 등록.

**문제**: Coolify 앱은 `/applications/private-deploy-key`로 만들고 SSH URL로
clone하므로 저장소마다 배포 키가 필요하다. 키 매핑이 `coolify_service.DEPLOY_KEY_MAP`에
하드코딩돼 있어서, 맵에 없는 저장소(= git에서 직접 등록한 신규 프로젝트)는 기본
키로 fallback → Coolify가 clone하지 못해 배포가 빌드 단계에서 실패했다.

**해결**: 저장소별로 ed25519 키페어를 만들어 GitHub deploy key(read-only)로 등록하고,
같은 개인키를 Coolify private key로 등록한 뒤 매핑을 DB(`deploy_keys`)에 남긴다.

계약:
- 실패해도 **예외를 던지지 않는다**. `(uuid_or_None, message)`를 돌려주고, 호출부는
  None이면 기존 fallback(기본 키)으로 진행한다 — 자동화 실패가 배포 시도 자체를
  막지는 않는다(기존 저장소는 여전히 기본 키로 잘 돈다).
- 순서는 **GitHub 먼저, Coolify 나중**. Coolify 등록이 실패하면 방금 만든 GitHub
  키를 지워 고아 키를 남기지 않는다. (반대로 하면 Coolify에 고아 키가 쌓인다.)
- GitHub deploy key 등록에는 해당 저장소의 admin 권한이 필요하다. 권한이 없으면
  (403/404) 그 사유를 그대로 message에 실어 UI에 노출한다.
- 토큰은 `GITHUB_TOKEN` env가 우선이고, 없으면 `gh auth token`으로 폴백한다
  (alpha는 env가 아니라 gh CLI로 인증돼 있다).
"""

import logging
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Optional, Tuple

import httpx

logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
KEY_TITLE_PREFIX = "dev-factory"


def parse_github_repo(repo_url: str) -> Optional[str]:
    """저장소 URL → "owner/repo" (소문자). GitHub이 아니면 None."""
    if not repo_url:
        return None
    url = repo_url.strip().rstrip("/").removesuffix(".git")
    m = re.match(r"^https?://github\.com/([^/]+)/([^/]+)$", url)
    if not m:
        m = re.match(r"^git@github\.com:([^/]+)/([^/]+)$", url)
    if not m:
        return None
    return f"{m.group(1)}/{m.group(2)}".lower()


def _github_token() -> str:
    """GitHub 토큰: GITHUB_TOKEN env → 없으면 `gh auth token`.

    alpha에는 GITHUB_TOKEN이 설정돼 있지 않고, 대신 git이 `gh auth git-credential`
    helper로 인증한다(private repo clone은 그래서 잘 된다). env만 보면 deploy key
    자동 등록이 그 환경에서 항상 "GITHUB_TOKEN 미설정"으로 실패하므로, 이미
    인증돼 있는 gh CLI를 폴백으로 쓴다.
    """
    token = os.getenv("GITHUB_TOKEN", "") or ""
    if token:
        return token
    try:
        out = subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, timeout=10,
        )
        if out.returncode == 0:
            return out.stdout.strip()
    except Exception as e:  # noqa: BLE001 — gh 미설치/미인증은 정상 시나리오
        logger.debug("[deploy-key] gh auth token 폴백 실패: %s", e)
    return ""


def _generate_keypair() -> Tuple[str, str]:
    """ed25519 키페어 생성 → (private_pem, public_line)."""
    with tempfile.TemporaryDirectory(prefix="factory_deploy_key_") as tmp:
        key_path = Path(tmp) / "id_ed25519"
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", KEY_TITLE_PREFIX, "-f", str(key_path)],
            check=True, capture_output=True, timeout=30,
        )
        private = key_path.read_text()
        public = (key_path.with_suffix(".pub")).read_text().strip()
    return private, public


class DeployKeyService:
    async def ensure_deploy_key(self, repo_url: str) -> Tuple[Optional[str], str]:
        """저장소에 쓸 Coolify private key UUID를 확보한다.

        Returns: (coolify_key_uuid | None, 사람이 읽는 상태 메시지)
        """
        from app.services.deploy_mode import coolify_enabled, disabled_reason
        if not coolify_enabled():
            return None, f"배포 키 등록 건너뜀 — {disabled_reason()}"
        try:
            from app.services.coolify_service import DEPLOY_KEY_MAP

            full_name = parse_github_repo(repo_url)
            if not full_name:
                return None, "GitHub 저장소가 아니어서 배포 키 자동 등록을 건너뜁니다"

            repo_name = full_name.split("/")[-1]
            mapped = DEPLOY_KEY_MAP.get(repo_name)
            if mapped:
                # 맵에 있다고 그냥 믿으면 안 된다 — 이 맵은 손으로 관리되는 UUID라
                # Coolify에서 키가 지워지면 그대로 stale이 된다(실제로 ai-rescue의
                # 항목은 대응하는 키가 Coolify에 없다). 죽은 UUID로 앱을 만들면
                # "Private Key not found" 404로 배포가 죽으므로, 존재를 확인하고
                # 없으면 아래 자동 발급 경로로 흘려보낸다.
                if await self._coolify_key_exists(mapped):
                    return mapped, "기존 배포 키 사용"
                logger.warning(
                    "[deploy-key] %s: 매핑된 Coolify 키 %s 부재 — 자동 발급으로 전환",
                    full_name, mapped,
                )

            existing = await self._lookup(full_name)
            if existing:
                if await self._coolify_key_exists(existing):
                    return existing, "등록된 배포 키 재사용"
                # Coolify에서 사라진 UUID를 그대로 쓰면 신규 앱 생성이 404로 죽는다.
                logger.warning("[deploy-key] %s: Coolify 키 %s 부재 — 재발급", full_name, existing)
                await self._forget(full_name)

            return await self._create(full_name)
        except Exception as e:  # noqa: BLE001 — 키 자동화 실패가 배포를 막지 않게
            logger.warning("[deploy-key] ensure failed for %s: %s", repo_url, e)
            return None, f"배포 키 자동 등록 실패: {e}"

    # ---------- DB ----------

    @staticmethod
    async def _lookup(full_name: str) -> Optional[str]:
        from sqlalchemy import select
        from app.models import async_session_maker
        from app.models.deploy_key import DeployKey

        async with async_session_maker() as db:
            row = await db.execute(
                select(DeployKey).where(DeployKey.repo_full_name == full_name)
            )
            key = row.scalar_one_or_none()
            return key.coolify_key_uuid if key else None

    @staticmethod
    async def _forget(full_name: str) -> None:
        from sqlalchemy import delete
        from app.models import async_session_maker
        from app.models.deploy_key import DeployKey

        async with async_session_maker() as db:
            await db.execute(delete(DeployKey).where(DeployKey.repo_full_name == full_name))
            await db.commit()

    @staticmethod
    async def _remember(full_name: str, uuid: str, github_key_id: Optional[int]) -> None:
        from app.models import async_session_maker
        from app.models.deploy_key import DeployKey

        async with async_session_maker() as db:
            db.add(DeployKey(
                repo_full_name=full_name,
                coolify_key_uuid=uuid,
                github_key_id=github_key_id,
            ))
            await db.commit()

    # ---------- Coolify ----------

    @staticmethod
    async def _coolify_key_exists(uuid: str) -> bool:
        from app.services.coolify_service import coolify_service
        try:
            keys = await coolify_service._request("GET", "/security/keys")
            if isinstance(keys, list):
                return any(k.get("uuid") == uuid for k in keys)
        except Exception as e:  # noqa: BLE001
            logger.warning("[deploy-key] Coolify 키 목록 조회 실패(존재한다고 가정): %s", e)
            return True  # 조회 실패로 멀쩡한 키를 버리지 않는다
        return False

    @staticmethod
    async def _coolify_create_key(name: str, private_key: str) -> Optional[str]:
        from app.services.coolify_service import coolify_service
        result = await coolify_service._request("POST", "/security/keys", {
            "name": name,
            "description": f"Auto-created by dev-factory for {name}",
            "private_key": private_key,
        })
        return (result or {}).get("uuid") or None

    # ---------- GitHub ----------

    @staticmethod
    async def _github_add_deploy_key(full_name: str, public_key: str) -> Tuple[Optional[int], str]:
        token = _github_token()
        if not token:
            return None, "GITHUB_TOKEN 미설정 — deploy key를 등록할 수 없습니다"

        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{GITHUB_API}/repos/{full_name}/keys",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                },
                json={
                    "title": f"{KEY_TITLE_PREFIX} deploy key",
                    "key": public_key,
                    "read_only": True,
                },
            )
        if resp.status_code in (200, 201):
            return resp.json().get("id"), "GitHub deploy key 등록 완료"
        if resp.status_code in (403, 404):
            return None, (
                f"GitHub deploy key 등록 권한 없음({resp.status_code}) — "
                f"{full_name}에 admin 권한이 있는 GITHUB_TOKEN이 필요합니다"
            )
        return None, f"GitHub deploy key 등록 실패({resp.status_code}): {resp.text[:200]}"

    @staticmethod
    async def _github_delete_deploy_key(full_name: str, key_id: int) -> None:
        token = _github_token()
        if not token:
            return
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                await client.delete(
                    f"{GITHUB_API}/repos/{full_name}/keys/{key_id}",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                    },
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("[deploy-key] GitHub 키 롤백 실패 %s#%s: %s", full_name, key_id, e)

    # ---------- create ----------

    async def _create(self, full_name: str) -> Tuple[Optional[str], str]:
        private_key, public_key = _generate_keypair()

        key_id, msg = await self._github_add_deploy_key(full_name, public_key)
        if key_id is None:
            return None, msg

        try:
            uuid = await self._coolify_create_key(f"{KEY_TITLE_PREFIX}-{full_name.replace('/', '-')}", private_key)
        except Exception as e:  # noqa: BLE001
            await self._github_delete_deploy_key(full_name, key_id)
            return None, f"Coolify 키 등록 실패(GitHub 키 롤백함): {e}"

        if not uuid:
            await self._github_delete_deploy_key(full_name, key_id)
            return None, "Coolify 키 등록 실패: UUID 응답 없음(GitHub 키 롤백함)"

        await self._remember(full_name, uuid, key_id)
        logger.info("[deploy-key] %s: 배포 키 자동 등록 완료 (coolify=%s)", full_name, uuid)
        return uuid, "배포 키 자동 등록 완료"


deploy_key_service = DeployKeyService()
