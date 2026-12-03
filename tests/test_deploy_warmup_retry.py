"""배포 실패 → 자동 재배포의 테스트.

배포를 실제로 실패시켜 볼 수 없으므로, "언제 재시도하고 언제 포기하는가"는 여기서
고정한다. Coolify 응답은 실측에서 관측된 상태 문자열(`in_progress` / `failed` /
`finished`)만 쓴다.

⚠️ 이 파일이 지키는 가장 중요한 회귀는 **폴링 예산**이다. 예전 코드는 `finished` 만
기다리다 정확히 360초에 포기했는데, Coolify 전수 실측(앱 42 · 배포 920)에서 성공은
최대 439초, 실패는 최대 432초였다 — 즉 360초 예산은 느린 성공을 timeout 으로 오인하고
느린 실패를 놓친다(죽는 빌드는 죽기 전에 느려진다). 그래서 2026-08-20 사고 건은
warm-up 이 21:37:45 에 포기하고 34초 뒤 Coolify 가 `failed` 를 찍어, `failed` 에
매달린 재시도가 **한 번도 발화하지 않는** 상태였다.
"""
import asyncio
from pathlib import Path

import pytest

from app.services import deploy_warmup_service as dws


class FakeCoolify:
    """`get_latest_deployment` 를 대본대로 돌려주는 가짜.

    `deploy()` 가 불릴 때마다 새 deployment_uuid 를 발급해, 재배포가 **직전 실패를
    다시 읽지 않는지**(ignore_uuid) 확인할 수 있게 한다.
    """

    def __init__(self, script):
        self.script = list(script)          # [(status, uuid), ...]
        self.deploys = []                   # [(app_uuid, force), ...]
        self.log_calls = []

    async def get_latest_deployment(self, app_uuid):
        if not self.script:
            return {"status": "finished", "deployment_uuid": "final", "commit": "abc1234"}
        status, uuid = self.script.pop(0)
        return {"status": status, "deployment_uuid": uuid, "commit": "abc1234",
                "finished_at": "2026-08-20T12:38:19Z"}

    async def get_deployment_logs(self, deployment_uuid):
        self.log_calls.append(deployment_uuid)
        return ""       # 실측 9건 중 3건과 같은 "원인 미기록"

    async def deploy(self, app_uuid, force=True):
        self.deploys.append((app_uuid, force))
        return {"deployment_uuid": f"retry{len(self.deploys)}"}


@pytest.fixture(autouse=True)
def _no_real_sleep_or_alerts(monkeypatch, tmp_path):
    """sleep 을 없애고(테스트가 20분을 기다릴 수는 없다) 알림/상태를 격리한다."""
    async def _instant(_seconds):
        return None
    monkeypatch.setattr(dws.asyncio, "sleep", _instant)

    from app.services import e2e_stall_monitor as esm
    monkeypatch.setattr(esm, "STATE_FILE", Path(tmp_path) / "stall.json")
    sent = []

    class _Tel:
        async def send(self, text):
            sent.append(text)
            return True

    monkeypatch.setattr("app.services.telegram_alert_service.telegram_alert_service", _Tel())

    # Step 2(HTTP 워밍업)는 이 파일의 관심사가 아니다. 실제 httpx 를 두면 닿지 않는
    # 주소로 16회 × 타임아웃이 걸려 테스트가 2분 넘게 돈다.
    import httpx

    class _DeadClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **kw):
            raise httpx.ConnectError("test: warm-up 대상 없음")

    monkeypatch.setattr(httpx, "AsyncClient", _DeadClient)
    return sent


# 닿지 않는 주소 — Step 2(HTTP 워밍업)까지 가더라도 즉시 connection refused 로 끝난다.
# ⚠️ base_url 을 비우면 안 된다: 함수 첫머리의 `missing app_uuid/base_url` 가드에 걸려
# Step 1 에 도달하지도 못한 채 반환된다(이 테스트가 처음 그렇게 잘못 짜여 전부 통과처럼
# 보였다 — 실제로는 아무것도 실행되지 않았다).
_UNREACHABLE = "http://127.0.0.1:1"


async def _run(fake, **kwargs):
    """warm-up 전체를 돌린다. Step 2 는 즉시 실패하고 지나간다.

    ⚠️ `asyncio.get_event_loop().run_until_complete` 를 쓰지 않는다 — 단독 실행에서는
    통과하지만 전체 스위트에서는 앞선 pytest-asyncio 테스트가 루프를 닫아 두어 깨진다
    (실측: 단독 9 passed / 전체 9 failed).
    """
    import app.services.coolify_service as cs
    original = cs.coolify_service
    cs.coolify_service = fake
    try:
        return await dws.warmup_after_deploy(
            project_id=70, project_name="minnanocare-jp",
            app_uuid="app-uuid", base_url=_UNREACHABLE, **kwargs,
        )
    finally:
        cs.coolify_service = original


# ---------- 폴링 예산: 종결 상태에 닿을 때까지 ----------

@pytest.mark.asyncio
async def test_slow_failure_past_the_old_360s_budget_is_still_seen_as_failed():
    """2026-08-20 사고의 재현. 예전 예산(18틱=360초)을 넘겨 `failed` 가 나온다.

    20초 × 18틱 = 360초 지점 이후에야 failed 가 되도록 in_progress 를 20번 깐다.
    옛 코드라면 여기서 timeout 으로 끝나 재배포가 0회였다.
    """
    fake = FakeCoolify([("in_progress", "d1")] * 20 + [("failed", "d1"), ("finished", "r1")])
    await _run(fake, auto_redeploy=True)
    assert fake.deploys, "느린 실패를 timeout 으로 흘려보냈다 — 재배포가 발화하지 않았다"


def test_budget_is_terminal_state_not_success_distribution():
    """상한은 성공 분포가 아니라 넉넉한 안전장치여야 한다(관측 최댓값 439초의 2배 이상)."""
    assert dws.DEPLOY_BUDGET_SECONDS >= 1200
    assert dws.DEPLOY_BUDGET_SECONDS <= 3600      # Coolify 자체 상한을 넘지 않는다


# ---------- 재시도 ----------

@pytest.mark.asyncio
async def test_failed_then_retry_recovers_and_stops():
    fake = FakeCoolify([("failed", "d1"), ("finished", "r1")])
    await _run(fake, auto_redeploy=True)
    assert len(fake.deploys) == 1
    assert fake.deploys[0][1] is False, "force=False 여야 한다 (완성 이미지 재사용)"


@pytest.mark.asyncio
async def test_retries_are_capped_and_then_give_up():
    fake = FakeCoolify([("failed", f"d{i}") for i in range(1, 9)])
    await _run(fake, auto_redeploy=True)
    assert len(fake.deploys) == len(dws.RETRY_DELAYS) == 3


@pytest.mark.asyncio
async def test_no_retry_when_not_opted_in():
    """기본값은 꺼짐 — rc(PROD RDS)·수동 dev 배포가 인자를 잊어도 켜진 채로 태어나지 않는다."""
    fake = FakeCoolify([("failed", "d1")])
    await _run(fake)                                   # auto_redeploy 미지정
    assert fake.deploys == []


@pytest.mark.asyncio
async def test_deterministic_failure_is_not_retried(monkeypatch):
    monkeypatch.setattr(dws, "classify_failure", lambda _block: dws.DETERMINISTIC)
    fake = FakeCoolify([("failed", "d1")])
    await _run(fake, auto_redeploy=True)
    assert fake.deploys == []


@pytest.mark.asyncio
async def test_previous_failed_deployment_is_not_read_again():
    """재배포 직후 Coolify 의 '최신 배포'가 아직 직전 실패일 수 있다.

    그걸 그대로 읽으면 방금 건 재배포가 시작하기도 전에 failed 로 판정돼 재시도가
    즉시 소진된다.
    """
    fake = FakeCoolify([
        ("failed", "d1"),        # 1차 실패
        ("failed", "d1"),        # 재배포 직후 — 아직 옛 실패가 최신이다 (건너뛰어야 함)
        ("finished", "r1"),      # 새 배포가 성공
    ])
    await _run(fake, auto_redeploy=True)
    assert len(fake.deploys) == 1, "직전 실패를 다시 읽어 재시도를 헛되이 소진했다"


# ---------- 재시도 소진은 즉시 사람을 부른다 ----------

@pytest.mark.asyncio
async def test_exhausted_retries_alert_immediately(_no_real_sleep_or_alerts):
    sent = _no_real_sleep_or_alerts
    fake = FakeCoolify([("failed", f"d{i}") for i in range(1, 9)])
    await _run(fake, auto_redeploy=True)
    assert len(sent) == 1, "재시도 소진 시 정확히 1통"
    assert "검수 정체" in sent[0]
    assert "재시도" in sent[0]


@pytest.mark.asyncio
async def test_successful_deploy_sends_no_alert(_no_real_sleep_or_alerts):
    sent = _no_real_sleep_or_alerts
    await _run(FakeCoolify([("finished", "d1")]), auto_redeploy=True)
    assert sent == []
