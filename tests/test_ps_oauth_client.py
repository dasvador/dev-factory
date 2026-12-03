"""project_settings OAuth 자격증명: 배포 env 주입 + sign-in 테스트 authorize URL.

핵심 검증은 두 가지다:
1. build_deploy_env_vars()가 provider별로 {PROVIDER}_CLIENT_ID/SECRET을 만든다 —
   이 변환이 배포 앱의 route.ts(가이드 §3)가 읽는 유일한 통로. provider.upper()로
   일반화돼 있어 kakao도 KAKAO_CLIENT_ID/SECRET으로 자동 주입돼야 한다.
2. build_oauth_authorize_url()가 kakao에 대해 kakao authorize 엔드포인트 + 고정
   콜백 컨벤션(/api/auth/callback/kakao)을 만든다 (operator sign-in 테스트).
"""
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlparse, parse_qs

import pytest

from app.models.ps_oauth_client import PsOauthClient
from app.project_settings.service import ProjectSettingsService


def _client(provider, cid, secret):
    return PsOauthClient(
        project_id=1, environment="dev", provider=provider,
        client_id=cid, client_secret=secret,
    )


def _svc_with_oauth(clients):
    """OAuth clients만 주입하고 결제/메일/스토리지는 비운 서비스."""
    svc = ProjectSettingsService()
    svc.list_oauth_clients = AsyncMock(return_value=clients)
    svc.get_payment_account = AsyncMock(return_value=None)
    svc.get_mail_account = AsyncMock(return_value=None)
    svc.get_storage_account = AsyncMock(return_value=None)
    svc.get_or_create_cron_secret = AsyncMock(return_value="test-cron")
    return svc


def _db_returning(scalar):
    """db.execute(...).scalar_one_or_none() == scalar 인 최소 async DB 목."""
    result = MagicMock()
    result.scalar_one_or_none = MagicMock(return_value=scalar)
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    return db


class TestOauthEnvInjection:
    @pytest.mark.asyncio
    async def test_kakao_injects_client_id_and_secret(self):
        svc = _svc_with_oauth([_client("kakao", "kakao-rest-key", "kakao-secret")])
        # oauth_present=True → NEXTAUTH_URL 조회(PsProjectSettings)까지 도달하므로
        # db.execute가 awaitable이어야 한다. allowed_origins 없는 설정으로 반환.
        env = await svc.build_deploy_env_vars(_db_returning(None), 1, "dev")
        assert env["KAKAO_CLIENT_ID"] == "kakao-rest-key"
        assert env["KAKAO_CLIENT_SECRET"] == "kakao-secret"

    @pytest.mark.asyncio
    async def test_all_three_providers_injected_by_prefix(self):
        svc = _svc_with_oauth([
            _client("google", "g-id", "g-secret"),
            _client("line", "l-id", "l-secret"),
            _client("kakao", "k-id", "k-secret"),
        ])
        env = await svc.build_deploy_env_vars(_db_returning(None), 1, "dev")
        assert env["GOOGLE_CLIENT_ID"] == "g-id"
        assert env["LINE_CLIENT_ID"] == "l-id"
        assert env["KAKAO_CLIENT_ID"] == "k-id"

    @pytest.mark.asyncio
    async def test_incomplete_kakao_row_omitted(self):
        # secret 없는 불완전 행 → 주입하지 않음 (route.ts 가드가 provider를 비활성 유지)
        svc = _svc_with_oauth([_client("kakao", "k-id", "")])
        env = await svc.build_deploy_env_vars(_db_returning(None), 1, "dev")
        assert "KAKAO_CLIENT_ID" not in env
        assert "KAKAO_CLIENT_SECRET" not in env


class TestKakaoAuthorizeUrl:
    @pytest.mark.asyncio
    async def test_kakao_authorize_url(self):
        svc = ProjectSettingsService()
        svc._first_allowed_origin = AsyncMock(return_value="https://app.example.com")
        svc.log_audit = AsyncMock()
        db = _db_returning(_client("kakao", "kakao-rest-key", "s"))

        url = await svc.build_oauth_authorize_url(db, 1, "dev", "kakao")

        parsed = urlparse(url)
        assert parsed.netloc == "kauth.kakao.com"
        assert parsed.path == "/oauth/authorize"
        qs = parse_qs(parsed.query)
        assert qs["client_id"] == ["kakao-rest-key"]
        # NextAuth 고정 콜백 컨벤션과 일치해야 콘솔 Redirect URI 등록이 맞는다.
        assert qs["redirect_uri"] == ["https://app.example.com/api/auth/callback/kakao"]
        assert qs["response_type"] == ["code"]
        assert "account_email" in qs["scope"][0]

    @pytest.mark.asyncio
    async def test_missing_client_raises(self):
        svc = ProjectSettingsService()
        svc._first_allowed_origin = AsyncMock(return_value="https://app.example.com")
        svc.log_audit = AsyncMock()
        db = _db_returning(None)  # 등록된 kakao client 없음
        with pytest.raises(ValueError):
            await svc.build_oauth_authorize_url(db, 1, "dev", "kakao")
