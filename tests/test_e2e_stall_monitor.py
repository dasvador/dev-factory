"""검수 정체 감시의 테스트.

서버를 실제로 죽여보며 검증할 수 없으므로, **언제 알림이 가고 언제 안 가는지**는 여기서
고정한다 — `prod_health_monitor` 와 같은 이유, 같은 모양이다.

가장 중요한 두 가지:
  1. 정체가 12시간 이어져도 알림은 **1통**이다(10분 주기 × 12시간 = 72틱).
     2026-08-20 사고에서 그 72틱이 전부 INFO 로그였고, 그래서 아무도 몰랐다.
  2. **전송 실패 시 상태를 전진시키지 않는다.** 전진시키면 다음 주기에 "이미 알렸다"로
     억제되어 그 정체는 영영 통보되지 않는다.
"""
from datetime import datetime, timedelta

import pytest

from app.services.e2e_stall_monitor import (
    ALERT,
    REASON_DEPLOY_FAILED,
    REASON_DEPLOY_UNRESOLVED,
    REASON_DOMAIN_UNREACHABLE,
    RESOLVED,
    STALL_THRESHOLD,
    StallState,
    build_resolved_message,
    build_stall_message,
    dev_label,
    evaluate,
)

T0 = datetime(2026, 8, 20, 21, 38, tzinfo=None).replace(
    tzinfo=datetime.now().astimezone().tzinfo
)


def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


def blocked(state, minutes, reason=REASON_DEPLOY_FAILED, immediate=False):
    return evaluate(state, True, reason, now=at(minutes), immediate=immediate)


# ---------- 임계 ----------

def test_no_alert_before_the_threshold():
    state = StallState()
    for minute in range(0, 60, 10):          # 10분 주기, 1시간 직전까지
        state, action = blocked(state, minute)
        assert action is None, f"{minute}분에 알림이 나갔다"


def test_alert_fires_once_at_the_threshold():
    state, _ = blocked(StallState(), 0)
    state, action = blocked(state, int(STALL_THRESHOLD.total_seconds() // 60))
    assert action == ALERT
    assert state.status == "alerted"


def test_a_long_stall_still_sends_exactly_one_alert():
    """2026-08-20 사고의 재현 — 12시간 30분 정체(75틱)에 알림은 1통이어야 한다."""
    state, alerts = StallState(), []
    for minute in range(0, 12 * 60 + 30, 10):
        state, action = blocked(state, minute)
        if action:
            alerts.append((minute, action))
    assert [a for _, a in alerts] == [ALERT]
    assert alerts[0][0] == 60, "1시간에 정확히 울려야 한다"


# ---------- 즉시 알림(재시도 소진) ----------

def test_immediate_alert_skips_the_threshold():
    """'자동 재배포를 다 썼다'는 팩토리가 확실히 아는 사실이라 기다릴 이유가 없다."""
    state, action = blocked(StallState(), 0, immediate=True)
    assert action == ALERT


def test_immediate_alert_is_still_not_repeated():
    state, _ = blocked(StallState(), 0, immediate=True)
    for minute in (10, 20, 600):
        state, action = blocked(state, minute, immediate=True)
        assert action is None


# ---------- 해소 ----------

def test_resolution_sends_one_message_and_clears_state():
    state, _ = blocked(StallState(), 0)
    state, _ = blocked(state, 60)
    state, action = evaluate(state, False, now=at(100))
    assert action == RESOLVED
    assert state.status == "ok" and state.blocked_since is None and state.reason is None


def test_no_resolution_message_if_we_never_alerted():
    """평소 스킵마다 해소 알림이 날아가면 안 된다."""
    state, _ = blocked(StallState(), 0)           # 막혔지만 아직 임계 미만
    _, action = evaluate(state, False, now=at(20))
    assert action is None


def test_clean_project_never_alerts():
    state = StallState()
    for minute in range(0, 600, 10):
        state, action = evaluate(state, False, now=at(minute))
        assert action is None


# ---------- 사유가 바뀌면 다른 정체다 ----------

def test_changing_reason_restarts_the_clock():
    state, _ = blocked(StallState(), 0, reason=REASON_DEPLOY_FAILED)
    state, action = blocked(state, 50, reason=REASON_DOMAIN_UNREACHABLE)
    assert action is None, "사유가 바뀌었으면 시계를 새로 재야 한다"
    state, action = blocked(state, 50 + 60, reason=REASON_DOMAIN_UNREACHABLE)
    assert action == ALERT


def test_reason_change_while_alerted_keeps_the_alert_open():
    """⚠️ 를 받은 뒤 사유가 바뀌어도 **✅ 를 반드시 받는다**.

    이 경로는 드문 사고가 아니라 **자동 재배포가 정상 동작할수록 자주 밟는다** — 재시도
    소진으로 `deploy_failed` 알림이 나간 직후, 다음 티켓의 파이프라인 배포가 시작되면
    그 순간 사유가 `deploy_unresolved` 로 바뀐다. 첫 판은 여기서 `status` 를 `ok` 로
    되돌려, 나중에 실제로 풀렸을 때 해소 통보를 잃었다(⚠️ 만 받고 ✅ 는 영영 못 받음).
    """
    state, _ = blocked(StallState(), 0, reason=REASON_DEPLOY_FAILED)
    state, action = blocked(state, 60, reason=REASON_DEPLOY_FAILED)
    assert action == ALERT
    assert state.alerted_reason == REASON_DEPLOY_FAILED

    # 새 배포가 돌기 시작한다 — 사유 전환.
    state, action = blocked(state, 70, reason=REASON_DEPLOY_UNRESOLVED)
    assert action is None, "사유가 바뀌었다고 두 번째 경고를 보내면 안 된다"
    assert state.status == "alerted", "열린 알림이 닫히지 않은 채로 사라졌다"
    assert state.alerted_reason == REASON_DEPLOY_FAILED, "알릴 때의 사유가 바뀌었다"

    state, action = evaluate(state, False, now=at(80))
    assert action == RESOLVED


def test_resolved_message_reports_the_reason_we_alerted_on():
    """⚠️ 와 ✅ 의 원인이 서로 달라 보이면 사람이 다른 사건으로 읽는다."""
    state, _ = blocked(StallState(), 0, reason=REASON_DEPLOY_FAILED)
    state, _ = blocked(state, 60, reason=REASON_DEPLOY_FAILED)
    state, _ = blocked(state, 70, reason=REASON_DEPLOY_UNRESOLVED)
    msg = build_resolved_message("p (#1) DEV", state.alerted_reason, state.blocked_since, now=at(80))
    assert "dev 배포 실패" in msg


def test_alert_can_fire_again_after_a_resolved_stall():
    """한 번 알리고 해소된 뒤 다시 막히면 다시 알려야 한다(영구 침묵 금지)."""
    state, _ = blocked(StallState(), 0)
    state, _ = blocked(state, 60)
    state, _ = evaluate(state, False, now=at(70))
    state, _ = blocked(state, 80)
    state, action = blocked(state, 140)
    assert action == ALERT


# ---------- 상태파일이 손상돼도 감시를 멈추지 않는다 ----------

def test_corrupt_timestamp_reclocks_instead_of_crashing():
    state = StallState(status="ok", reason=REASON_DEPLOY_FAILED, blocked_since="not-a-date")
    state, action = blocked(state, 0)
    assert action is None
    assert state.blocked_since != "not-a-date"


# ---------- 문구 ----------

def test_stall_message_carries_cause_impact_and_next_step():
    msg = build_stall_message(
        dev_label("minnanocare-jp", 70),
        REASON_DEPLOY_FAILED,
        at(0).isoformat(),
        {"사유": "build.sh exit 255", "재시도": "3회 모두 실패"},
        now=at(70),
    )
    assert "minnanocare-jp (#70) DEV" in msg
    assert "검수 정체" in msg
    assert "dev 배포 실패" in msg
    assert "build.sh exit 255" in msg and "3회 모두 실패" in msg
    assert "먼저 볼 것:" in msg
    assert "1시간 10분" in msg


@pytest.mark.parametrize(
    "reason", [REASON_DEPLOY_FAILED, REASON_DEPLOY_UNRESOLVED, REASON_DOMAIN_UNREACHABLE]
)
def test_every_reason_has_human_text_and_a_first_thing_to_check(reason):
    """사유를 추가하고 문구를 빠뜨리면 '알 수 없음' 알림이 나간다."""
    msg = build_stall_message("p (#1) DEV", reason, at(0).isoformat(), now=at(70))
    assert "알 수 없음" not in msg
    assert msg.rstrip().splitlines()[-1] != "먼저 볼 것: 팩토리 로그"


def test_resolved_message_does_not_claim_the_test_passed():
    """이 시점에 아는 사실은 게이트가 풀렸다는 것뿐이다 — 아는 것보다 더 말하지 않는다."""
    msg = build_resolved_message(
        dev_label("minnanocare-jp", 70), REASON_DEPLOY_FAILED, at(0).isoformat(), now=at(100)
    )
    assert "정체 해소" in msg
    assert "검수 재개" not in msg
    assert "통과" not in msg
    assert "1시간 40분" in msg


# ---------- 전송 실패 시 상태 미전진 (호출부 계약) ----------

@pytest.mark.asyncio
async def test_send_failure_does_not_advance_state(monkeypatch, tmp_path):
    from app.services import e2e_stall_monitor as esm

    monkeypatch.setattr(esm, "STATE_FILE", tmp_path / "stall.json")

    class _Failing:
        sent = 0

        async def send(self, _text):
            _Failing.sent += 1
            return False

    monkeypatch.setattr("app.services.telegram_alert_service.telegram_alert_service", _Failing())

    # 임계를 넘겨 알림이 나가야 하는 상태를 만든다.
    esm.save_states({"70": esm.StallState(
        status="ok", reason=REASON_DEPLOY_FAILED,
        blocked_since=(datetime.now().astimezone() - timedelta(hours=3)).isoformat(),
    )})
    await esm.e2e_stall_monitor.report(70, "p", blocked=True, reason=REASON_DEPLOY_FAILED)

    assert _Failing.sent == 1
    after = esm.load_states()["70"]
    assert after.status == "ok", "전송 실패인데 alerted 로 전진했다 — 이 정체는 영영 통보되지 않는다"

    # 다음 주기에 재시도되는지 확인한다.
    await esm.e2e_stall_monitor.report(70, "p", blocked=True, reason=REASON_DEPLOY_FAILED)
    assert _Failing.sent == 2
