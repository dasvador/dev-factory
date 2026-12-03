"""prod 생존 감시의 상태 전이 판정 테스트.

서버를 실제로 죽여보며 검증할 수 없으므로, "언제 알리고 언제 알리지 않는가"는 전부 여기서
보장한다. `evaluate` 는 네트워크·파일을 건드리지 않는 순수 함수라 그대로 단언할 수 있다.
"""

from datetime import datetime, timedelta, timezone

import pytest

from app.services.prod_health_monitor import (
    FAILURE_THRESHOLD,
    HealthState,
    _fmt_duration,
    evaluate,
)

KST = timezone(timedelta(hours=9))
T0 = datetime(2026, 8, 14, 8, 37, 46, tzinfo=KST)


def _eval(state, ok, now=T0, kind="timeout"):
    return evaluate(
        state, ok, kind, "minnanocare-jp", "https://www.minnanocare.jp", now=now, project_id=70
    )


class TestNoAlertWhenHealthy:
    def test_처음_정상이면_알리지_않는다(self):
        state, alert = _eval(HealthState(), ok=True)
        assert state.status == "up"
        assert alert is None

    def test_정상이_이어지면_알리지_않는다(self):
        state, _ = _eval(HealthState(), ok=True)
        state, alert = _eval(state, ok=True)
        assert alert is None
        assert state.consecutive_failures == 0


class TestDownAlert:
    def test_실패_1회는_알리지_않는다(self):
        """일시적 네트워크 흔들림으로 알림을 보내면 신뢰를 잃는다."""
        state, alert = _eval(HealthState(status="up"), ok=False)
        assert alert is None
        assert state.consecutive_failures == 1
        assert state.status == "up"  # 아직 다운으로 확정하지 않는다

    def test_실패_2회_연속이면_알린다(self):
        state = HealthState(status="up")
        state, alert1 = _eval(state, ok=False)
        state, alert2 = _eval(state, ok=False)
        assert alert1 is None
        assert alert2 is not None
        assert "🔴" in alert2
        assert "minnanocare-jp" in alert2
        assert "https://www.minnanocare.jp" in alert2
        assert state.status == "down"
        assert state.down_since is not None

    def test_임계값은_상수와_일치한다(self):
        """FAILURE_THRESHOLD 를 바꾸면 이 테스트가 같이 움직여야 한다."""
        state = HealthState(status="up")
        alerts = []
        for _ in range(FAILURE_THRESHOLD):
            state, alert = _eval(state, ok=False)
            alerts.append(alert)
        assert alerts[:-1] == [None] * (FAILURE_THRESHOLD - 1)
        assert alerts[-1] is not None

    def test_다운이_지속되면_반복_알리지_않는다(self):
        """21분 다운에 21통이 오면 아무도 알림을 읽지 않게 된다."""
        state = HealthState(status="up")
        state, _ = _eval(state, ok=False)
        state, first = _eval(state, ok=False)
        assert first is not None
        for _ in range(10):
            state, alert = _eval(state, ok=False)
            assert alert is None
        assert state.status == "down"


class TestRecoveryAlert:
    def test_복구되면_1통_알린다(self):
        state = HealthState(status="down", consecutive_failures=5, down_since=T0.isoformat())
        state, alert = _eval(state, ok=True, now=T0 + timedelta(minutes=21, seconds=23))
        assert alert is not None
        assert "✅" in alert
        assert "21분 23초" in alert
        assert state.status == "up"
        assert state.down_since is None

    def test_복구_후에는_다시_알리지_않는다(self):
        state = HealthState(status="down", down_since=T0.isoformat())
        state, first = _eval(state, ok=True, now=T0 + timedelta(minutes=1))
        state, second = _eval(state, ok=True, now=T0 + timedelta(minutes=2))
        assert first is not None
        assert second is None

    def test_down_since가_깨져도_복구_알림은_나간다(self):
        """상태파일이 손상돼도 복구 사실 자체는 알려야 한다(다운타임만 생략)."""
        state = HealthState(status="down", down_since="not-a-timestamp")
        state, alert = _eval(state, ok=True)
        assert alert is not None
        assert "✅" in alert
        assert "다운타임" not in alert


class TestMessageShape:
    """문구는 사람이 읽는 산출물이라 모양을 고정해 둔다."""

    def test_제목은_팩토리명_번호_환경을_담는다(self):
        _, alert = _eval(HealthState(status="up", consecutive_failures=1), ok=False)
        assert alert.splitlines()[0] == "🔴 minnanocare-jp (#70) PROD 접속 불가"

    @pytest.mark.parametrize(
        "kind,expected_check",
        [
            ("timeout", "Lightsail 인스턴스 상태"),
            ("conn", "Lightsail 인스턴스 상태"),
            ("no_router", "Coolify 배포 상태"),   # 컨테이너만 죽은 경우는 볼 곳이 다르다
            ("app_error", "앱 로그"),
            ("health_bad", "앱 로그 · DB 커넥션"),
        ],
    )
    def test_유형마다_먼저_볼_곳이_다르다(self, kind, expected_check):
        """사용자에게는 똑같이 '접속 불가'지만 확인할 화면이 다르다 — 이 표가 알림의 값어치다."""
        _, alert = _eval(HealthState(status="up", consecutive_failures=1), ok=False, kind=kind)
        assert f"먼저 볼 것: {expected_check}" in alert

    def test_모르는_유형은_폴백_문구로_나간다(self):
        _, alert = _eval(HealthState(status="up", consecutive_failures=1), ok=False, kind="없는유형")
        assert "원인을 특정하지 못했습니다" in alert


class TestTestMessage:
    def test_장애_알림과_같은_틀이다(self):
        from app.services.prod_health_monitor import build_test_message

        msg = build_test_message(["minnanocare-jp (#70)"], now=T0)
        assert msg.startswith("🔔 Dev Factory 알림 테스트")
        assert "감시 중  minnanocare-jp (#70)" in msg
        assert "실제 장애가 아닙니다" in msg

    def test_감시_대상이_없으면_그_사실을_알린다(self):
        """기본 off 라 배포 후 아무도 안 켜면 조용히 감시 없는 상태가 된다 — 테스트로 드러난다."""
        from app.services.prod_health_monitor import build_test_message

        msg = build_test_message([], now=T0)
        assert "없음" in msg and "켜주세요" in msg


class TestDurationFormat:
    @pytest.mark.parametrize(
        "seconds,expected",
        [
            (5, "5초"),
            (65, "1분 5초"),
            (1283, "21분 23초"),
            (3671, "1시간 1분 11초"),
        ],
    )
    def test_사람이_읽는_형식(self, seconds, expected):
        assert _fmt_duration(seconds) == expected
