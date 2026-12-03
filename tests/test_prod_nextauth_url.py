"""prod 배포의 NEXTAUTH_URL 결정 규칙.

프로젝트 91 사고: 재배포가 NEXTAUTH_URL을 **프로젝트명에서 계산한** 서브도메인으로
덮어써서, 실제 도메인(dongdong.jan2s.ai)과 달라졌다. CSRF 화이트리스트(csrf.ts)가
NEXTAUTH_URL로 구성되므로 로그인이 403 Origin mismatch로 죽었다.
계산값은 아직 앱이 없을 때의 최후 폴백이어야 하고, 이미 있는 앱은 Coolify에 등록된
실제 FQDN을 따라야 한다.
"""

import pytest

from app.services.cd_client_service import CDClient


class _FakeCoolify:
    def __init__(self, fqdn):
        self.fqdn = fqdn
        self.calls = []

    async def get_application(self, app_uuid):
        self.calls.append(app_uuid)
        if self.fqdn is None:
            raise RuntimeError("Coolify unreachable")
        return {"uuid": app_uuid, "fqdn": self.fqdn}


@pytest.fixture
def fake_coolify(monkeypatch):
    """`_live_fqdn_origin`이 함수 안에서 import하는 싱글턴을 갈아끼운다."""

    def _install(fqdn):
        import app.services.coolify_service as mod

        fake = _FakeCoolify(fqdn)
        monkeypatch.setattr(mod, "coolify_service", fake)
        return fake

    return _install


@pytest.mark.asyncio
async def test_uses_the_apps_live_fqdn(fake_coolify):
    fake_coolify("https://dongdong.jan2s.ai")
    assert await CDClient._live_fqdn_origin("app-uuid") == "https://dongdong.jan2s.ai"


@pytest.mark.asyncio
async def test_takes_only_the_first_of_several_domains(fake_coolify):
    """Coolify fqdn은 콤마로 여러 도메인을 담는다(www 포함/미포함 등).
    NEXTAUTH_URL은 정규 origin 하나여야 하므로 첫 도메인만 쓴다."""
    fake_coolify("https://www.minnanocare.jp,https://minnanocare.jp")
    assert await CDClient._live_fqdn_origin("app-uuid") == "https://www.minnanocare.jp"


@pytest.mark.asyncio
async def test_drops_path_and_keeps_scheme_and_host(fake_coolify):
    fake_coolify("https://example.jan2s.ai/some/path")
    assert await CDClient._live_fqdn_origin("app-uuid") == "https://example.jan2s.ai"


@pytest.mark.asyncio
@pytest.mark.parametrize("fqdn", ["", "   ", None])
async def test_empty_or_unreachable_falls_back_to_caller(fake_coolify, fqdn):
    """조회 실패/빈 FQDN은 ""로 — 호출부의 계산 폴백으로 넘어가고 배포는 계속된다.
    (None = Coolify 호출 자체가 예외)"""
    fake_coolify(fqdn)
    assert await CDClient._live_fqdn_origin("app-uuid") == ""
