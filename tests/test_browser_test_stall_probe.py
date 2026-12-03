"""`_probe_stall` 의 **행동** 테스트.

⚠️ 이 파일이 존재하는 이유: 이 기능의 첫 판(PR #228)은 `self._dev_ip()` 라는 **없는
메서드**를 불렀다. 그 `AttributeError` 를 프로브의 `except` 가 DEBUG 로 삼켜서

  - 도달성 판정이 한 번도 실행되지 않고(`_is_dev_url_serving` 호출 0회),
  - 게이트는 `_domain_ok.get(pid, True)` 기본값으로 **fail-open** 통과했으며,
  - `domain_unreachable` 알림은 발화 자체가 불가능했고,
  - `report(blocked=False)` 에 도달하지 못해 **알림 1통 뒤 영구 침묵**이 됐다.

그런데 당시 신규 테스트 55건이 전부 초록이었다. 가드가 `inspect.getsource` 문자열
검사뿐이라 "`_domain_ok` 라는 글자가 있는가"만 봤지 **값이 채워지는가**는 안 봤기
때문이다. CLAUDE.md 가 `test_browser_test_deploy_trigger.py` 항목에서 경고한 바로 그
패턴이다 — 게이트를 두 함수로 쪼개고 사이에 캐시를 끼운 이상, 문자열 검사로는
원리적으로 못 지킨다. 그래서 여기서는 **실제로 호출해 본다**.
"""
from types import SimpleNamespace

import pytest

from app.services import e2e_stall_monitor as esm
from app.services.browser_test_service import BrowserTestService


@pytest.fixture
def probe_env(monkeypatch, tmp_path):
    """Coolify·텔레그램·상태파일을 가짜로 바꾸고, 관측 결과를 모아 돌려준다."""
    monkeypatch.setattr(esm, "STATE_FILE", tmp_path / "stall.json")

    seen = SimpleNamespace(sent=[], serving_calls=[], deployment={"status": "finished"})

    class _Coolify:
        async def get_latest_deployment(self, _app_uuid):
            return seen.deployment

    class _Tel:
        async def send(self, text):
            seen.sent.append(text)
            return True

    monkeypatch.setattr("app.services.coolify_service.coolify_service", _Coolify())
    monkeypatch.setattr("app.services.telegram_alert_service.telegram_alert_service", _Tel())
    monkeypatch.setattr(
        "app.services.file_storage_service.FileStorageService.get_setting",
        lambda self, key, default=None: "10.0.0.1" if key == "dev_server_ip" else default,
    )
    return seen


def make_service(seen, serving: bool) -> BrowserTestService:
    svc = BrowserTestService()

    async def _serving(project_id, url):
        seen.serving_calls.append((project_id, url))
        return serving

    svc._is_dev_url_serving = _serving          # type: ignore[assignment]
    return svc


PROJECT = SimpleNamespace(id=70, name="minnanocare-jp", dev_domain="minnanocare-jp.dev.jan2s.ai")


# ---------- 🔴 없는 메서드 회귀 ----------

@pytest.mark.asyncio
async def test_probe_actually_measures_domain_reachability(probe_env):
    """프로브가 도달성을 **실제로 잰다**. 예외를 삼키고 지나가면 안 된다."""
    svc = make_service(probe_env, serving=True)
    await svc._probe_stall(PROJECT, "app-uuid", "10.0.0.1")

    assert probe_env.serving_calls, "_is_dev_url_serving 이 한 번도 불리지 않았다"
    pid, url = probe_env.serving_calls[0]
    assert pid == 70
    assert url.startswith("https://minnanocare-jp.dev.jan2s.ai"), url
    assert svc._domain_ok[70] is True


@pytest.mark.asyncio
async def test_probe_does_not_call_a_method_that_does_not_exist():
    """첫 판이 부른 `self._dev_ip()` 는 이 클래스에 없다. dev_ip 는 인자로 받는다."""
    assert not hasattr(BrowserTestService, "_dev_ip")


# ---------- 게이트는 fail-closed ----------

@pytest.mark.asyncio
async def test_unreachable_domain_marks_gate_closed_and_alerts(probe_env):
    svc = make_service(probe_env, serving=False)
    await svc._probe_stall(PROJECT, "app-uuid", "10.0.0.1")

    assert svc._domain_ok[70] is False, "도달 실패인데 게이트가 열린다"
    state = esm.load_states()["70"]
    assert state.reason == esm.REASON_DOMAIN_UNREACHABLE


@pytest.mark.asyncio
async def test_probe_failure_leaves_gate_closed_not_open(probe_env, monkeypatch):
    """프로브가 죽어도 게이트는 **닫힌 채**여야 한다(IP 폴백은 로그인 403 을 부른다)."""
    svc = make_service(probe_env, serving=True)

    async def _boom(*_a, **_kw):
        raise RuntimeError("probe died")

    monkeypatch.setattr("app.services.coolify_service.coolify_service.get_latest_deployment", _boom)
    await svc._probe_stall(PROJECT, "app-uuid", "10.0.0.1")

    assert svc._domain_ok.get(70, False) is False


# ---------- 🔴 알림 1통 뒤 영구 침묵 회귀 ----------

@pytest.mark.asyncio
async def test_recovery_after_a_deploy_failure_sends_the_closing_message(probe_env):
    """failed → 알림 → finished 복구 → **해소 1통**. 첫 판은 여기서 침묵했다."""
    svc = make_service(probe_env, serving=True)

    # 1시간 전부터 막혀 있었다고 상태를 심는다(임계 도달).
    from datetime import datetime, timedelta
    esm.save_states({"70": esm.StallState(
        status="ok", reason=esm.REASON_DEPLOY_FAILED,
        blocked_since=(datetime.now().astimezone() - timedelta(hours=3)).isoformat(),
    )})

    probe_env.deployment = {"status": "failed", "commit": "bc60b8f", "created_at": "t"}
    await svc._probe_stall(PROJECT, "app-uuid", "10.0.0.1")
    assert len(probe_env.sent) == 1 and "검수 정체" in probe_env.sent[0]

    probe_env.deployment = {"status": "finished", "commit": "bc60b8f"}
    await svc._probe_stall(PROJECT, "app-uuid", "10.0.0.1")
    assert len(probe_env.sent) == 2, "복구했는데 해소 통보가 없다"
    assert "정체 해소" in probe_env.sent[1]
    assert esm.load_states()["70"].status == "ok"


@pytest.mark.asyncio
async def test_reason_change_while_alerted_still_closes_the_alert(probe_env):
    """재시도 소진으로 알린 뒤 새 배포가 도는(=사유 전환) 경로에서도 ✅ 가 와야 한다.

    자동 재배포가 정상 동작할수록 자주 밟는 경로다.
    """
    svc = make_service(probe_env, serving=True)
    from datetime import datetime, timedelta
    esm.save_states({"70": esm.StallState(
        status="alerted", reason=esm.REASON_DEPLOY_FAILED,
        alerted_reason=esm.REASON_DEPLOY_FAILED,
        blocked_since=(datetime.now().astimezone() - timedelta(hours=3)).isoformat(),
    )})

    probe_env.deployment = {"status": "in_progress", "commit": "abc"}   # 새 배포 시작
    await svc._probe_stall(PROJECT, "app-uuid", "10.0.0.1")
    assert probe_env.sent == [], "사유가 바뀌었다고 두 번째 경고를 보내면 안 된다"

    probe_env.deployment = {"status": "finished", "commit": "abc"}
    await svc._probe_stall(PROJECT, "app-uuid", "10.0.0.1")
    assert len(probe_env.sent) == 1 and "정체 해소" in probe_env.sent[0]
    # 해소 문구의 원인은 **알릴 때의 사유**여야 한다.
    assert "dev 배포 실패" in probe_env.sent[0]


# ---------- 사이클 캐시 ----------

def test_domain_ok_is_cleared_each_cycle():
    """안 비우면 프로브가 죽은 뒤에도 게이트가 직전 사이클 값으로 통과시킨다."""
    import inspect
    src = inspect.getsource(BrowserTestService._get_eligible_projects)
    assert "self._domain_ok.clear()" in src
