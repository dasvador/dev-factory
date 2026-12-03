"""브라우저 테스트가 접속하는 origin = 배포가 NEXTAUTH_URL 로 박는 origin.

실측(2026-08-11, project 70): 배포는 `https://minnanocare-jp.dev.jan2s.ai` 를 박는데
브라우저 테스트만 `http://13.192.236.136:3070` 으로 접속해서, 앱의 csrf.ts
(`isTrustedAuthHost` = NEXTAUTH_URL host + AUTH_TRUSTED_HOSTS)가 모든 로그인을
403 Origin mismatch 로 막았다 — 14회 연속 실패, 미검수 3시간 52분.
"""
import inspect
import re
from pathlib import Path

import httpx
import pytest

from app.services import browser_test_service as bts
from app.services import cd_client_service as cds
from app.services.browser_test_service import BrowserTestService
from app.services.cd_client_service import dev_app_origin


# ---------- origin 선택 규칙 ----------

def test_domain_wins_over_ip():
    assert dev_app_origin("minnanocare-jp.dev.jan2s.ai", "13.192.236.136", 3070) == \
        "https://minnanocare-jp.dev.jan2s.ai"


def test_falls_back_to_ip_port_without_domain():
    # 도메인이 없는 프로젝트(24/54/56/…)는 기존 동작 그대로.
    assert dev_app_origin(None, "13.192.236.136", 3070) == "http://13.192.236.136:3070"
    assert dev_app_origin("", "13.192.236.136", 3024) == "http://13.192.236.136:3024"
    assert dev_app_origin("   ", "13.192.236.136", 3024) == "http://13.192.236.136:3024"


def test_domain_is_stripped():
    assert dev_app_origin("  wedding.dev.jan2s.ai  ", "1.2.3.4", 3075) == \
        "https://wedding.dev.jan2s.ai"


def test_returns_empty_when_nothing_usable():
    """쓸 값이 없으면 `""` — 호출부의 유일한 분기는 이것뿐이어야 한다.

    호출부가 스스로 `if dev_domain:` 을 두면 그게 두 번째 규칙이 된다. 실제로
    리뷰(#210)가 그 잔재를 잡았다: 공백-only 도메인일 때 helper 는 IP 로 폴백하는데
    배포 호출부만 truthy 로 읽어 `http://:3070` (도달 불가)을 만들고 있었다.
    """
    assert dev_app_origin(None, None, 3070) == ""
    assert dev_app_origin("", "", 3070) == ""
    assert dev_app_origin("   ", "   ", 3070) == ""
    # 공백 도메인 + 정상 IP → IP. 어느 호출부에서 불러도 같은 답이어야 한다.
    assert dev_app_origin("   ", "13.192.236.136", 3070) == "http://13.192.236.136:3070"


# ---------- 두 경로가 갈라지지 않는다 ----------

def test_both_deploy_and_browser_test_use_the_same_rule():
    """규칙이 복사되면 다시 갈라진다 — 양쪽이 같은 함수를 부르는지 구조로 고정한다."""
    deploy_src = inspect.getsource(cds.CDClient._deploy_dev_via_coolify)
    assert "dev_app_origin(" in deploy_src
    assert 'f"https://{dev_domain}"' not in deploy_src  # 손으로 조립한 사본이 남지 않았다
    # 호출부가 도메인 유무를 스스로 판정하면 그게 두 번째 규칙이다 — helper 가 `""` 를
    # 돌려주므로 분기는 그것 하나로 충분하다.
    assert "if dev_domain" not in deploy_src

    bt_src = inspect.getsource(BrowserTestService._get_eligible_projects)
    assert "dev_app_origin(" in bt_src
    assert 'f"http://{dev_ip}:{port}"' not in bt_src


_APP_DIR = Path(__file__).resolve().parent.parent / "app"


def _modules_calling_test_project():
    """`_test_project(` 를 **부르는** 모듈들 (정의부는 제외)."""
    found = []
    for path in sorted(_APP_DIR.rglob("*.py")):
        src = path.read_text(encoding="utf-8")
        if re.search(r"(?<!def )_test_project\s*\(", src):
            found.append((path, src))
    return found


def test_every_test_project_entrypoint_uses_the_shared_origin_rule():
    """⚠️ `_test_project` 진입점은 **하나가 아니다** — 스케줄러(`run_once`)와 수동
    '전체 검수 실행' 버튼(`admin.run_full_browser_test`) 둘 다다.

    PR 리뷰(#210 B1)가 잡은 실제 구멍: 자동 경로만 고치고 수동 경로는 계속
    `http://{dev_ip}:{port}` 를 조립하고 있었는데, 구조 테스트가
    `browser_test_service` 모듈만 검사해서 **초록불인 채로 규칙이 두 갈래**였다.
    그래서 파일 하나가 아니라 **호출부 전체**를 훑는다 — 세 번째 진입점이 생겨도
    같은 함수를 안 쓰면 여기서 걸린다.
    """
    callers = _modules_calling_test_project()
    names = {p.name for p, _ in callers}
    assert {"browser_test_service.py", "admin.py"} <= names, names
    for path, src in callers:
        assert "dev_app_origin(" in src, (
            f"{path.relative_to(_APP_DIR.parent)} 가 dev URL 을 직접 조립한다 — "
            "cd_client_service.dev_app_origin 을 써야 한다"
        )


def test_manual_full_scan_does_not_start_against_an_unreachable_domain():
    """수동 경로는 사람이 누른 버튼이라, 닿지 않으면 조용히 스킵하지 않고 이유를 돌려준다.

    전체 모드는 자동 diff 모드보다 훨씬 비싸므로 doomed 한 30분짜리 스캔을 띄우면 안 된다.
    """
    from app.api import admin as admin_api

    src = inspect.getsource(admin_api.run_full_browser_test)
    assert "dev_app_origin(" in src
    assert 'f"http://{dev_ip}:{port}"' not in src
    assert "_is_dev_url_serving" in src
    assert "503" in src


# ---------- 도메인 도달 확인은 상태코드로 판정하지 않는다 ----------

class _FakeResponse:
    def __init__(self, status_code):
        self.status_code = status_code


class _FakeClient:
    def __init__(self, result):
        self._result = result

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url):
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


def _patch_client(monkeypatch, result):
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: _FakeClient(result))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 307, 401, 403, 500])
async def test_any_http_status_counts_as_serving(monkeypatch, status):
    """dev 앱 7개 중 5개가 `/` 에서 307(로그인 리다이렉트)을 준다 — 4xx/5xx 도 살아있는 앱이다."""
    _patch_client(monkeypatch, _FakeResponse(status))
    assert await BrowserTestService()._is_dev_url_serving(70, "https://x.dev.jan2s.ai") is True


@pytest.mark.asyncio
@pytest.mark.parametrize("err", [
    httpx.ConnectError("connection refused"),
    httpx.ConnectTimeout("timeout"),
    httpx.HTTPError("tls handshake failed"),  # DNS-01 인증서 미발급
])
async def test_unreachable_domain_is_not_serving(monkeypatch, err):
    _patch_client(monkeypatch, err)
    assert await BrowserTestService()._is_dev_url_serving(70, "https://x.dev.jan2s.ai") is False


@pytest.mark.asyncio
async def test_unreachable_domain_never_falls_back_to_ip(monkeypatch):
    """폴백하면 로그인 403 인 채로 10분마다 opus 를 태우던 실패 모드가 재현된다."""
    _patch_client(monkeypatch, httpx.ConnectError("boom"))
    src = inspect.getsource(BrowserTestService._get_eligible_projects)
    # 도달 실패 → 스킵. IP 로 다시 조립하는 경로가 없어야 한다.
    #
    # ⚠️ 도달성 **호출**은 `_probe_stall` 로 옮겨졌다 — 정체 감시(`e2e_stall_monitor`)와
    # 같은 곳에서 재야 상태 키 하나를 두 곳이 쓰지 않고, HTTP 호출과 WARNING 로그도
    # 사이클당 한 번만 난다. 자격 게이트는 그 결과(`_domain_ok`)를 읽는다. 지켜야 할
    # 성질은 "누가 부르느냐"가 아니라 **도달 실패가 자격을 막고, IP 로 되돌아가지 않는
    # 것**이므로 두 조각을 각각 확인한다.
    probe = inspect.getsource(BrowserTestService._probe_stall)
    assert "_is_dev_url_serving" in probe, "도달성 판정이 사라졌다"
    assert "_domain_ok" in src, "자격 게이트가 도달성 판정 결과를 읽지 않는다"
    assert src.count("dev_app_origin(") == 1
    assert probe.count("dev_app_origin(") == 1
    assert await BrowserTestService()._is_dev_url_serving(70, "https://x.dev.jan2s.ai") is False


def test_no_url_construction_left_in_browser_test(monkeypatch):
    """모듈 전체에 손으로 만든 dev URL 이 남아 있지 않다."""
    src = inspect.getsource(bts)
    assert 'http://{dev_ip}' not in src
