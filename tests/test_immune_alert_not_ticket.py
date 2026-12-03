"""L5 Immune 은 이상징후를 **알리고**, 티켓은 만들지 않는다.

폐기 근거(실측 2026-08-31)는 `evolution_immune.send_anomaly_alert` 의 독스트링에
있다 — 5개월간 팩토리 커밋의 0.7%, 4주 자연실험에서 성공률 94.7%→97.9%,
오탐 한 건이 opus 5,326만 토큰.
"""

import ast
import inspect
from datetime import datetime

import pytest

from app.services import evolution_immune as immune_mod
from app.services.evolution_immune import EvolutionImmune, evolution_immune


METRICS = {
    "ticket_success_rate_1h": 0.5,
    "total_completed_1h": 2,
    "total_failed_1h": 2,
    "ticket_success_rate_24h": 0.9,
    "total_completed_24h": 18,
    "total_failed_24h": 2,
    "timeout_count_24h": 1,
    "bug_loop_count_24h": 0,
    "non_attempt_failed_1h": 2,
    "non_attempt_failed_24h": 3,
}

ANOMALIES = [
    {"type": "success_rate_drop_1h", "severity": "high", "detail": "1h success rate 50%"},
]


class TestNoTicketPathRemains:
    """🔴 이 절이 이 PR 의 본체다."""

    def test_the_ticket_creating_methods_are_gone(self):
        assert not hasattr(evolution_immune, "generate_diagnosis_ticket")
        assert not hasattr(evolution_immune, "should_generate_ticket")

    def test_the_module_never_constructs_a_ticket(self):
        """`Ticket(...)` 생성이 모듈 어디에도 없어야 한다.

        메서드 이름만 바꾸고 어딘가에서 여전히 티켓을 만들면, 이 PR 이 없애려던
        비용(opus 320턴)이 그대로 남는다.
        """
        tree = ast.parse(inspect.getsource(immune_mod))
        constructed = [
            node.func.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Ticket"
        ]
        assert constructed == [], f"티켓을 만드는 코드가 남아 있다: {constructed}"

    def test_the_scheduler_job_no_longer_creates_tickets(self):
        # ⚠️ `from app.services import scheduler` 는 모듈이 아니라 그 안의
        #    `AsyncIOScheduler` 인스턴스로 묶인다(같은 이름이 재바인딩된다).
        import importlib

        scheduler = importlib.import_module("app.services.scheduler")

        src = inspect.getsource(scheduler._immune_system_check)
        assert "generate_diagnosis_ticket" not in src
        assert "send_anomaly_alert" in src

    def test_metrics_collection_is_kept(self):
        """감지는 폐기하지 않았다 — #3156 이 잡은 판정 결함은 진짜였다."""
        assert hasattr(evolution_immune, "collect_metrics")
        assert hasattr(evolution_immune, "detect_anomalies")


class TestAlertMessage:
    def test_it_names_the_anomaly_and_the_rates(self):
        text = EvolutionImmune.build_alert_message(ANOMALIES, METRICS)
        assert "success_rate_drop_1h" in text
        assert "50%" in text
        assert "2C/2F" in text

    def test_it_shows_never_executed_failures(self):
        """#3677 오탐의 정체가 이 숫자였다 — rate limit 이 성공률로 새어들었다.

        알림에 이 값이 없으면 사람이 「진짜 성능 저하」와 「인프라 사건」을
        구분할 수 없고, 그건 그 오탐을 사람 손으로 재현하는 것이다.
        """
        text = EvolutionImmune.build_alert_message(ANOMALIES, METRICS)
        assert "미실행 실패" in text
        assert "2(1h)/3(24h)" in text

    def test_it_says_the_human_decides(self):
        text = EvolutionImmune.build_alert_message(ANOMALIES, METRICS)
        assert "사람" in text

    def test_it_is_pure(self):
        """판정도 전송도 하지 않는다 — 같은 입력이면 같은 출력."""
        a = EvolutionImmune.build_alert_message(ANOMALIES, METRICS)
        b = EvolutionImmune.build_alert_message(ANOMALIES, METRICS)
        assert a == b


class _Memory(dict):
    pass


@pytest.fixture
def fake_guardian(monkeypatch):
    from app.services import evolution_guardian as guardian_mod

    store = _Memory()

    monkeypatch.setattr(guardian_mod.evolution_guardian, "load_memory", lambda: dict(store))
    monkeypatch.setattr(
        guardian_mod.evolution_guardian, "save_memory", lambda m: store.update(m)
    )
    return store


@pytest.fixture
def sent(monkeypatch):
    from app.services import telegram_alert_service as tg

    box = []

    async def fake_send(text):
        box.append(text)
        return True

    monkeypatch.setattr(tg.telegram_alert_service, "send", fake_send)
    return box


@pytest.fixture
def l5_on(monkeypatch):
    from app.services import file_storage_service as fs

    monkeypatch.setattr(
        fs.file_storage_service,
        "get_setting",
        lambda k: "true" if k == "l5_immune_enabled" else None,
    )


class TestAnomalySignature:
    def test_it_keys_on_type_not_detail(self):
        """🔴 detail 에는 성공률 숫자가 들어 있어 주기마다 달라진다.

        그걸 식별자에 넣으면 같은 조건이 매번 새 조건으로 보여 상태 모델이
        통째로 무너진다(= 30분마다 알림, 초안의 일일 상한이 막으려던 그것).
        """
        a = [{"type": "success_rate_drop_1h", "severity": "high", "detail": "50%"}]
        b = [{"type": "success_rate_drop_1h", "severity": "high", "detail": "45%"}]
        assert EvolutionImmune.anomaly_signature(a) == EvolutionImmune.anomaly_signature(b)

    def test_order_does_not_matter(self):
        x = [{"type": "b"}, {"type": "a"}]
        y = [{"type": "a"}, {"type": "b"}]
        assert EvolutionImmune.anomaly_signature(x) == EvolutionImmune.anomaly_signature(y)

    def test_a_new_anomaly_type_changes_it(self):
        one = [{"type": "success_rate_drop_1h"}]
        two = [{"type": "success_rate_drop_1h"}, {"type": "repeating_error"}]
        assert EvolutionImmune.anomaly_signature(one) != EvolutionImmune.anomaly_signature(two)


class TestNoCountingAxisRemains:
    def test_the_daily_cap_is_gone(self):
        """🔴 횟수로 세는 축 자체가 틀렸다 — 값을 고르는 문제가 아니었다.

        일일 상한은 지속 장애에서 N통 뒤 그날 남은 시간을 통째로 침묵으로
        만든다. 그건 이 PR 이 없애려는 침묵과 같은 모양이다.
        """
        assert not hasattr(EvolutionImmune, "MAX_DAILY_TICKETS")
        assert not hasattr(EvolutionImmune, "MAX_DAILY_ALERTS")

    @pytest.mark.asyncio
    async def test_no_daily_counter_is_written_on_a_real_alert(
        self, fake_guardian, sent, l5_on
    ):
        await evolution_immune.send_anomaly_alert(ANOMALIES, METRICS)
        assert "immune_daily_count" not in fake_guardian
        assert "last_immune_alert_time" not in fake_guardian


class TestAlertStateMachine:
    """발화 1통 + 해소 1통, 조건 지속 중엔 침묵 (`e2e_stall_monitor` 와 같은 모양)."""

    @pytest.mark.asyncio
    async def test_a_new_anomaly_fires_once(self, fake_guardian, sent, l5_on):
        assert await evolution_immune.should_alert(ANOMALIES) is True
        assert await evolution_immune.send_anomaly_alert(ANOMALIES, METRICS) is True
        assert len(sent) == 1
        assert fake_guardian["immune_alert_state"]["alerted_types"] == ["success_rate_drop_1h"]

    @pytest.mark.asyncio
    async def test_the_same_condition_persisting_stays_silent(self, fake_guardian, sent, l5_on):
        await evolution_immune.send_anomaly_alert(ANOMALIES, METRICS)
        # 다음 주기, 같은 조건 — 이미 알렸으므로 손실이 아니다.
        assert await evolution_immune.should_alert(ANOMALIES) is False
        assert len(sent) == 1

    @pytest.mark.asyncio
    async def test_an_added_type_fires_again(self, fake_guardian, sent, l5_on):
        await evolution_immune.send_anomaly_alert(ANOMALIES, METRICS)
        worse = ANOMALIES + [{"type": "repeating_error", "severity": "medium", "detail": "x3"}]
        assert await evolution_immune.should_alert(worse) is True

    @pytest.mark.asyncio
    async def test_a_shrinking_condition_is_silent(self, fake_guardian, sent, l5_on):
        """🔴 C-1 회귀. 판정은 **비대칭**이다 — 축소는 알릴 새 정보가 없다.

        초안은 `signature != active_signature` 라는 대칭 비교라 종류가 빠져도
        발화했다. `{24h}` → `{1h,24h}` → `{24h}` 에서 **세 번째가 발화**했고,
        임계 모양상 그 진동이 30분마다 반복돼 **하루 48통**이 나왔다.
        """
        a24 = [{"type": "success_rate_drop_24h", "severity": "high", "detail": "24h 60%"}]
        both = a24 + [{"type": "success_rate_drop_1h", "severity": "high", "detail": "1h 50%"}]

        assert await evolution_immune.should_alert(a24) is True
        await evolution_immune.send_anomaly_alert(a24, METRICS)

        assert await evolution_immune.should_alert(both) is True   # 추가 → 알린다
        await evolution_immune.send_anomaly_alert(both, METRICS)

        assert await evolution_immune.should_alert(a24) is False   # 축소 → 침묵
        assert len(sent) == 2

    @pytest.mark.asyncio
    async def test_the_oscillation_that_produced_48_alerts_a_day(
        self, fake_guardian, sent, l5_on
    ):
        """🔴 실측 재현. `{24h}` ↔ `{1h,24h}` 8주기(4시간) = 초안에서 8통.

        `success_rate_drop_1h` 는 `total_1h >= 3` 이라 3건 중 실패 1↔2건에서
        임계를 넘나들고, `success_rate_drop_24h` 는 24시간 창이라 안정적으로
        켜져 있다. 해소를 한 번도 거치지 않으므로 깜빡임 가드는 발화하지 않는다.
        """
        a24 = [{"type": "success_rate_drop_24h", "severity": "high", "detail": "x"}]
        both = a24 + [{"type": "success_rate_drop_1h", "severity": "high", "detail": "y"}]

        for i in range(8):
            anomalies = both if i % 2 else a24
            if await evolution_immune.should_alert(anomalies):
                await evolution_immune.send_anomaly_alert(anomalies, METRICS)

        # 첫 발생 1통 + 종류 추가 1통 = 2통. 그 뒤 진동은 전부 침묵.
        assert len(sent) == 2, f"8주기에 {len(sent)}통 (하루 {len(sent) * 6}통)"

    @pytest.mark.asyncio
    async def test_alerted_types_accumulate_rather_than_being_replaced(
        self, fake_guardian, sent, l5_on
    ):
        """⚠️ `send` 에서 대입(`=`)하면 축소 때 목록이 줄어 진동이 되살아난다."""
        a24 = [{"type": "success_rate_drop_24h", "severity": "high", "detail": "x"}]
        both = a24 + [{"type": "success_rate_drop_1h", "severity": "high", "detail": "y"}]

        await evolution_immune.send_anomaly_alert(both, METRICS)
        await evolution_immune.send_anomaly_alert(a24, METRICS)

        assert fake_guardian["immune_alert_state"]["alerted_types"] == [
            "success_rate_drop_1h",
            "success_rate_drop_24h",
        ]

    @pytest.mark.asyncio
    async def test_resolution_sends_exactly_one_message_then_stops(
        self, fake_guardian, sent, l5_on
    ):
        """발화만 있고 해소가 없으면 받는 쪽은 언제 끝났는지 모른다."""
        await evolution_immune.send_anomaly_alert(ANOMALIES, METRICS)
        assert await evolution_immune.clear_anomaly_alert(METRICS) is True
        assert len(sent) == 2
        assert "해소" in sent[1]
        # 이미 해소했으므로 다음 주기엔 아무것도 안 보낸다.
        assert await evolution_immune.clear_anomaly_alert(METRICS) is False
        assert len(sent) == 2

    @pytest.mark.asyncio
    async def test_resolution_without_a_prior_alert_is_a_no_op(self, fake_guardian, sent):
        assert await evolution_immune.clear_anomaly_alert(METRICS) is False
        assert sent == []

    @pytest.mark.asyncio
    async def test_a_flapping_condition_is_suppressed_and_says_so(
        self, fake_guardian, sent, l5_on, caplog
    ):
        """깜빡임이 상태 모델에서 스팸이 나올 수 있는 유일한 경로다.

        ⚠️ 그리고 이건 **진짜 억제**라 WARNING 이어야 한다 — debug 로 두면 root 가
        INFO 라 파일에도 콘솔에도 안 남아 왜 안 왔는지 규명할 수 없다.
        """
        import logging

        await evolution_immune.send_anomaly_alert(ANOMALIES, METRICS)
        await evolution_immune.clear_anomaly_alert(METRICS)

        with caplog.at_level(logging.WARNING):
            assert await evolution_immune.should_alert(ANOMALIES) is False
        assert "깜빡임" in caplog.text

    @pytest.mark.asyncio
    async def test_after_the_flap_guard_expires_it_fires_again(
        self, fake_guardian, sent, l5_on
    ):
        from datetime import timedelta

        await evolution_immune.send_anomaly_alert(ANOMALIES, METRICS)
        await evolution_immune.clear_anomaly_alert(METRICS)

        stale = datetime.now() - timedelta(minutes=EvolutionImmune.FLAP_GUARD_MINUTES + 1)
        state = dict(fake_guardian["immune_alert_state"])
        state["last_transition_time"] = stale.isoformat()
        fake_guardian["immune_alert_state"] = state

        assert await evolution_immune.should_alert(ANOMALIES) is True


class TestSendFailureDoesNotAdvanceState:
    """⚠️ `e2e_stall_monitor` 와 같은 계약 — 전진시키면 다음 주기에 「이미 알렸다」로
    억제되어 이 이상징후는 영영 통보되지 않는다. 실패가 침묵으로 바뀐다."""

    @pytest.fixture
    def failing_send(self, monkeypatch):
        from app.services import telegram_alert_service as tg

        async def fail(text):
            return False

        monkeypatch.setattr(tg.telegram_alert_service, "send", fail)

    @pytest.mark.asyncio
    async def test_alert(self, fake_guardian, failing_send):
        assert await evolution_immune.send_anomaly_alert(ANOMALIES, METRICS) is False
        assert "immune_alert_state" not in fake_guardian

    @pytest.mark.asyncio
    async def test_resolution(self, fake_guardian, monkeypatch, sent, l5_on):
        await evolution_immune.send_anomaly_alert(ANOMALIES, METRICS)
        before = dict(fake_guardian["immune_alert_state"])

        from app.services import telegram_alert_service as tg

        async def fail(text):
            return False

        monkeypatch.setattr(tg.telegram_alert_service, "send", fail)

        assert await evolution_immune.clear_anomaly_alert(METRICS) is False
        # 상태가 그대로 = 다음 주기에 해소를 다시 시도한다.
        assert fake_guardian["immune_alert_state"] == before


class TestShouldAlert:
    @pytest.mark.asyncio
    async def test_disabled_l5_blocks_alerts(self, monkeypatch):
        from app.services import file_storage_service as fs

        monkeypatch.setattr(
            fs.file_storage_service, "get_setting", lambda k: "false" if k == "l5_immune_enabled" else None
        )
        assert await evolution_immune.should_alert(ANOMALIES) is False

    @pytest.mark.asyncio
    async def test_a_missing_evolution_project_no_longer_blocks_alerts(
        self, fake_guardian, l5_on
    ):
        """⚠️ 알림은 티켓을 만들지 않으므로 「어느 프로젝트에」가 질문이 아니다.

        그 설정에 계속 기대면 프로젝트를 지운 날 감시가 조용히 멎는다.
        """
        assert await evolution_immune.should_alert(ANOMALIES) is True

    @pytest.mark.asyncio
    async def test_no_anomalies_never_alerts(self, fake_guardian, l5_on):
        assert await evolution_immune.should_alert([]) is False


class TestSchedulerDrivesBothEdges:
    def test_the_no_anomaly_branch_still_clears(self):
        """🔴 이상이 없을 때 그냥 return 하면 **해소 통보가 영영 안 나간다.**

        「함수 어딘가에 clear 가 있다」로는 부족하다 — `if not anomalies:` 갈래
        **안에** 있어야 한다. 밖에 있으면 그 갈래는 여전히 곧장 return 한다.
        """
        import importlib
        import textwrap

        scheduler = importlib.import_module("app.services.scheduler")
        fn = ast.parse(
            textwrap.dedent(inspect.getsource(scheduler._immune_system_check))
        ).body[0]

        no_anomaly_branches = [
            node
            for node in ast.walk(fn)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.UnaryOp)
            and isinstance(node.test.op, ast.Not)
            and getattr(node.test.operand, "id", None) == "anomalies"
        ]
        assert no_anomaly_branches, "`if not anomalies:` 갈래가 없다"

        called = {
            node.func.attr
            for branch in no_anomaly_branches
            for node in ast.walk(branch)
            if isinstance(node, ast.Call) and hasattr(node.func, "attr")
        }
        assert "clear_anomaly_alert" in called, (
            f"이상 없음 갈래에서 해소 통보를 하지 않는다 (호출: {called})"
        )
