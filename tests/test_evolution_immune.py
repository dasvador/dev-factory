"""Tests for EvolutionImmune stale_registered_tickets anomaly detection."""

import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime, timedelta

from app.services.evolution_immune import EvolutionImmune


def _fake_db(results):
    """db.execute 를 호출 순서대로 흉내낸다.

    리스트를 주면 `.scalars().all()` 로, 정수를 주면 `.scalar()` 로 나온다.
    """
    calls = []

    async def execute(stmt):
        value = results[len(calls)] if len(calls) < len(results) else 0
        calls.append(stmt)
        result = MagicMock()
        if isinstance(value, list):
            result.scalars.return_value.all.return_value = value
            result.scalar.return_value = len(value)
        else:
            result.scalar.return_value = value
            result.scalars.return_value.all.return_value = []
        result.all.return_value = []
        return result

    db = AsyncMock()
    db.execute = execute
    return db, calls


def _ticket(minutes_ago, repo="https://github.com/WooDangTT/app-a", branch="main", project_id=1):
    """updated_time 이 `minutes_ago` 분 전인 티켓. _repo_key 가 읽는 필드만 채운다."""
    return SimpleNamespace(
        id=minutes_ago,
        project_id=project_id,
        updated_time=datetime.now() - timedelta(minutes=minutes_ago),
        project=SimpleNamespace(repository_url=repo, repository_branch=branch),
    )


class TestCollectMetricsStaleRegistered:
    """Tests for stale_registered_ticket_count in collect_metrics()."""

    @pytest.mark.asyncio
    async def test_collect_metrics_includes_stale_registered_count(self):
        """collect_metrics returns stale_registered_ticket_count key."""
        immune = EvolutionImmune()

        # Mock DB session and queries
        # collect_metrics makes 7 execute calls of its own, in this order:
        # c1h, f1h, c24h, f24h, non_attempt_1h, non_attempt_24h,
        # failed_tickets (uses .all()). 정체 판정은 _count_stuck_registered 가 따로
        # 질의하므로 여기서는 그 메서드를 대신 세운다(그쪽 규칙은 아래 전용 클래스에서).
        mock_scalar_results = [0, 0, 0, 0, 0, 0, 0]

        call_count = 0

        async def mock_execute_side_effect(stmt):
            nonlocal call_count
            result = MagicMock()
            result.scalar.return_value = mock_scalar_results[call_count] if call_count < len(mock_scalar_results) else 0
            result.all.return_value = []
            call_count += 1
            return result

        mock_db = AsyncMock()
        mock_db.execute = mock_execute_side_effect

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_db)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.services.evolution_immune.async_session_maker", return_value=mock_session), \
                patch.object(EvolutionImmune, "_count_stuck_registered", AsyncMock(return_value=5)):
            metrics = await immune.collect_metrics()

        assert "stale_registered_ticket_count" in metrics
        assert metrics["stale_registered_ticket_count"] == 5

    @pytest.mark.asyncio
    async def test_never_executed_failures_are_excluded_from_the_success_rate(self):
        """AI가 실행조차 못 한 실패는 성공률을 끌어내리면 안 된다.

        #2834(프롬프트 초과) + #2835(버그루프 기각)가 1h 성공률을 50%로 떨어뜨려 [Immune]
        #2837을 만들었고, #2837은 팩토리 repo를 대상으로 돌다 같은 이유로 죽었다 —
        경보가 자기 자신을 먹여 살리는 루프. 대신 별도 카운트로 노출한다.
        """
        from app.services.ticket_executor import _NON_ATTEMPT_FAILURE_KINDS

        immune = EvolutionImmune()
        seen = []
        # c1h=8, f1h=0(실행된 실패 없음), c24h=8, f24h=0, na1h=2, na24h=2, reasons
        results = [8, 0, 8, 0, 2, 2, 0]

        async def mock_execute(stmt):
            seen.append(str(stmt))
            result = MagicMock()
            result.scalar.return_value = results[len(seen) - 1]
            result.all.return_value = []
            return result

        mock_db = AsyncMock()
        mock_db.execute = mock_execute
        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_db)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.services.evolution_immune.async_session_maker", return_value=mock_session), \
                patch.object(EvolutionImmune, "_count_stuck_registered", AsyncMock(return_value=0)):
            metrics = await immune.collect_metrics()

        # 성공률은 100% — 미실행 실패 2건은 세지 않았다
        assert metrics["ticket_success_rate_1h"] == 1.0
        assert metrics["total_failed_1h"] == 0
        # ...하지만 숨기지도 않았다
        assert metrics["non_attempt_failed_1h"] == 2
        assert metrics["non_attempt_failed_24h"] == 2

        assert _NON_ATTEMPT_FAILURE_KINDS, "제외 대상이 비면 이 필터는 의미가 없다"
        assert "failure_kind" not in seen[0], "COMPLETED 집계는 건드리지 않는다"
        for idx in (1, 3):   # failed_1h, failed_24h
            assert "failure_kind" in seen[idx]

    @pytest.mark.asyncio
    async def test_bug_loop_count_survives_the_non_attempt_exclusion(self):
        """성공률에서 빼는 것과 '세지 않는 것'은 다르다.

        `Bug loop dismissed by AI` 문자열의 유일한 생산자가 곧 bug_loop_dismissed 로
        표시되는 티켓이라, 이유 조회에 제외 필터를 걸면 bug_loop_count_24h 가 영원히 0이
        된다 — 진단 프롬프트에 찍히는 표시용 지표가 조용히 거짓말을 하게 된다.
        """
        from app.services.ticket_executor import BUG_LOOP_DISMISSED_KIND, NO_CODE_CHANGE_KIND

        immune = EvolutionImmune()
        rows = [
            ("🔄 Bug loop dismissed by AI: repeated attempts", BUG_LOOP_DISMISSED_KIND),
            ("⏱️ AI execution timeout: ...", None),
            ("⚠️ 코드 변경 없음", NO_CODE_CHANGE_KIND),
        ]

        async def mock_execute(stmt):
            result = MagicMock()
            result.scalar.return_value = 0
            result.all.return_value = rows
            return result

        mock_db = AsyncMock()
        mock_db.execute = mock_execute
        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_db)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.services.evolution_immune.async_session_maker", return_value=mock_session), \
                patch.object(EvolutionImmune, "_count_stuck_registered", AsyncMock(return_value=0)):
            metrics = await immune.collect_metrics()

        assert metrics["bug_loop_count_24h"] == 1, "루프 기각은 rate 에서만 빠지고 카운트는 남아야 한다"
        assert metrics["timeout_count_24h"] == 1
        # 반대편: 미실행 실패의 사유는 '반복되는 에러 패턴'으로 묶이면 안 된다
        patterns = " ".join(p["pattern"] for p in metrics["error_patterns"])
        assert "Bug loop" not in patterns


class TestCountStuckRegistered:
    """정체(고장) 와 대기열(설계) 을 가르는 규칙.

    이 클래스가 지키는 것: **REGISTERED 로 오래 있다는 사실만으로는 이상이 아니다.**
    실행기는 슬롯 상한과 저장소 직렬화 때문에 티켓을 정상적으로 대기시키고, 티켓 하나가
    30분(`ai_timeout`)까지 돌 수 있어서 대기는 쉽게 30분을 넘는다.
    """

    @staticmethod
    def _patches(max_executors=3, locked=False):
        from app.core.config import settings
        return (
            patch.object(settings, "max_concurrent_executors", max_executors),
            patch("app.services.evolution_immune.file_storage_service.is_locked",
                  return_value=locked),
        )

    async def _count(self, results, max_executors=3, locked=False):
        """db.execute 호출 순서: running(PROCESSING) → moved(창 안 상태전이 수) → waiting."""
        immune = EvolutionImmune()
        db, calls = _fake_db(results)
        slots, lock = self._patches(max_executors, locked)
        with slots, lock:
            count = await immune._count_stuck_registered(db, datetime.now())
        return count, calls

    @pytest.mark.asyncio
    async def test_a_draining_queue_on_one_repo_is_not_an_anomaly(self):
        """이 티켓(#3156)이 신고당한 그 상황을 그대로 재현한다.

        한 프로젝트에 티켓 6개 → 1개 실행 중, 5개 대기. 같은 (저장소, 브랜치) 라
        실행기는 **일부러** 한 번에 하나만 돌린다. 같은 창의 1h 성공률은 100%(6C/0F)였다.
        예전 판정은 이걸 "6 tickets stuck in REGISTERED for 30+ minutes" HIGH 로 올렸고,
        그렇게 만들어진 [Immune] 티켓이 팩토리 저장소에서 슬롯을 하나 더 먹으며 자기가
        신고한 밀림을 키웠다.
        """
        running = [_ticket(5)]
        waiting = [_ticket(40 + i) for i in range(5)]
        # running(1) → moved(방금 하나 시작했다=1) → 여기서 끝나야 한다
        count, calls = await self._count([running, 1, waiting])
        assert count == 0
        assert len(calls) == 2, "실행기가 살아 있다고 확인된 뒤에는 더 물어볼 게 없다"

    @pytest.mark.asyncio
    async def test_same_repo_tickets_are_serialized_not_stuck(self):
        """실행기가 잠깐 조용해도, 돌고 있는 티켓과 같은 저장소면 대기가 맞다."""
        running = [_ticket(90, repo="https://github.com/WooDangTT/app-a")]
        waiting = [_ticket(40 + i, repo="https://github.com/WooDangTT/app-a") for i in range(5)]
        count, _ = await self._count([running, 0, waiting])
        assert count == 0

    @pytest.mark.asyncio
    async def test_full_executor_slots_are_not_stuck(self):
        """슬롯이 꽉 찼으면 대기는 정상이다 — 대기 티켓을 세보지도 않는다."""
        running = [_ticket(90, repo=f"https://github.com/WooDangTT/p{i}") for i in range(3)]
        count, calls = await self._count([running, 0, [_ticket(40)] * 5], max_executors=3)
        assert count == 0
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_paused_executor_is_not_an_anomaly(self):
        """사람이 admin lock 으로 멈춰 세운 것은 고장이 아니다."""
        count, calls = await self._count([[], 0, [_ticket(40)] * 5], locked=True)
        assert count == 0
        assert calls == [], "락이 걸렸으면 질의조차 하지 않는다"

    @pytest.mark.asyncio
    async def test_a_genuinely_stalled_queue_is_still_reported(self):
        """반대 방향 — 빈 슬롯이 있고, 저장소도 안 겹치고, 30분간 아무것도 안 움직였다.

        이건 실행기가 집어가야 했는데 집어가지 않은 것이다. 경보를 죽이는 게 목적이
        아니라 **진짜 정체만** 남기는 게 목적이므로 이 경우는 반드시 살아야 한다.
        """
        waiting = [_ticket(40 + i, repo=f"https://github.com/WooDangTT/p{i}") for i in range(4)]
        count, _ = await self._count([[], 0, waiting])
        assert count == 4

    @pytest.mark.asyncio
    async def test_dwell_is_measured_from_the_last_registered_transition(self):
        """`created_time` 이 아니라 `updated_time` 으로 잰다.

        REGISTERED 로 되돌리는 경로(`recover_stuck_tickets`, 시간마다 도는
        FAILED→REGISTERED 스윕, 충돌 재시도, WAITING 해제)는 `created_time` 을 건드리지
        않는다. 그래서 예전 판정은 **방금** 재등록된 오래된 티켓들을 즉석에서
        "30분 넘게 정체" 로 셌다 — 스윕 한 번이 HIGH 경보 하나를 만들어냈다.
        """
        _, calls = await self._count([[], 0, []])

        # ⚠️ **WHERE 절만 본다.** `str(stmt)` 는 SELECT 목록까지 렌더링하는데 거기엔
        # `tickets.created_time` 컬럼이 항상 들어 있어, 전체 문자열에 `not in` 을 걸면
        # **코드가 옳아도 항상 실패**한다. 실제로 그래서 이 테스트는 계속 빨간 채로
        # "기준선 실패"에 섞여 있었고, 그 사이 코드가 되돌아갔어도 아무도 몰랐을 것이다.
        # 이 저장소에서 경계 없는 부분문자열 매칭이 문제를 만든 다섯 번째 사례다(#194 참조).
        where = str(calls[2].whereclause)  # running → moved → waiting
        assert "updated_time" in where, "머무름은 마지막 상태 전이 시각으로 잰다"
        assert "created_time" not in where, (
            "created_time 은 재등록으로 갱신되지 않아 '방금 큐에 들어온 티켓'을 정체로 센다"
        )

    @pytest.mark.asyncio
    async def test_repo_key_is_borrowed_from_the_executor(self):
        """직렬화 판정 기준을 여기서 다시 구현하면 두 판정이 갈라진다."""
        import inspect
        from app.services.evolution_immune import EvolutionImmune as E

        src = inspect.getsource(E._count_stuck_registered)
        assert "TicketExecutor._repo_key" in src
        assert "repository_url" not in src, "키 유도를 복제하지 말 것"


class TestDetectAnomaliesStaleRegistered:
    """Tests for stale_registered_tickets anomaly detection in detect_anomalies()."""

    def _base_metrics(self, stale_count=0):
        """Return base metrics with all required fields."""
        return {
            "ticket_success_rate_1h": 1.0,
            "ticket_success_rate_24h": 1.0,
            "total_completed_1h": 0,
            "total_failed_1h": 0,
            "total_completed_24h": 0,
            "total_failed_24h": 0,
            "timeout_count_24h": 0,
            "bug_loop_count_24h": 0,
            "stale_registered_ticket_count": stale_count,
            "error_patterns": [],
        }

    @pytest.mark.asyncio
    async def test_bug_loop_count_is_an_alarm_input_not_a_display_metric(self):
        """루프 기각을 계속 세는 선택의 실제 결과를 못박는다.

        collect_metrics 는 non-attempt 실패를 성공률에서 빼면서 이 카운터에서는 뺀다 —
        그건 '표시용이라 무해해서'가 아니라 3건이면 [Immune] 티켓이 뜬다는 걸 **알고**
        내린 결정이다(서로 다른 티켓 3개가 하루에 루프로 기각되면 버그 등록 쪽 신호).
        이 커플링이 안 보이면 다음 사람이 잘못된 전제로 되돌린다.
        """
        immune = EvolutionImmune()

        metrics = self._base_metrics()
        metrics["bug_loop_count_24h"] = 3
        anomalies = await immune.detect_anomalies(metrics)
        assert any(a["type"] == "bug_loop_frequency" for a in anomalies)

        metrics["bug_loop_count_24h"] = 2
        assert not any(
            a["type"] == "bug_loop_frequency" for a in await immune.detect_anomalies(metrics)
        )

    @pytest.mark.asyncio
    async def test_no_anomaly_when_zero_stale_tickets(self):
        """0 stale tickets should not trigger anomaly."""
        immune = EvolutionImmune()
        anomalies = await immune.detect_anomalies(self._base_metrics(0))
        stale_anomalies = [a for a in anomalies if a["type"] == "stale_registered_tickets"]
        assert len(stale_anomalies) == 0

    @pytest.mark.asyncio
    async def test_no_anomaly_when_one_stale_ticket(self):
        """1 stale ticket should not trigger anomaly."""
        immune = EvolutionImmune()
        anomalies = await immune.detect_anomalies(self._base_metrics(1))
        stale_anomalies = [a for a in anomalies if a["type"] == "stale_registered_tickets"]
        assert len(stale_anomalies) == 0

    @pytest.mark.asyncio
    async def test_no_anomaly_when_two_stale_tickets(self):
        """2 stale tickets should not trigger anomaly (below threshold)."""
        immune = EvolutionImmune()
        anomalies = await immune.detect_anomalies(self._base_metrics(2))
        stale_anomalies = [a for a in anomalies if a["type"] == "stale_registered_tickets"]
        assert len(stale_anomalies) == 0

    @pytest.mark.asyncio
    async def test_anomaly_when_exactly_three_stale_tickets(self):
        """Exactly 3 stale tickets triggers HIGH severity anomaly."""
        immune = EvolutionImmune()
        anomalies = await immune.detect_anomalies(self._base_metrics(3))
        stale_anomalies = [a for a in anomalies if a["type"] == "stale_registered_tickets"]
        assert len(stale_anomalies) == 1
        assert stale_anomalies[0]["severity"] == "HIGH"
        assert stale_anomalies[0]["type"] == "stale_registered_tickets"
        assert "3" in stale_anomalies[0]["detail"]

    @pytest.mark.asyncio
    async def test_anomaly_when_many_stale_tickets(self):
        """More than 3 stale tickets also triggers anomaly."""
        immune = EvolutionImmune()
        anomalies = await immune.detect_anomalies(self._base_metrics(10))
        stale_anomalies = [a for a in anomalies if a["type"] == "stale_registered_tickets"]
        assert len(stale_anomalies) == 1
        assert stale_anomalies[0]["severity"] == "HIGH"
        assert "10" in stale_anomalies[0]["detail"]

    @pytest.mark.asyncio
    async def test_anomaly_detail_message_format(self):
        """Anomaly detail message includes count and description."""
        immune = EvolutionImmune()
        anomalies = await immune.detect_anomalies(self._base_metrics(5))
        stale_anomalies = [a for a in anomalies if a["type"] == "stale_registered_tickets"]
        assert len(stale_anomalies) == 1
        detail = stale_anomalies[0]["detail"]
        assert "5" in detail
        assert "REGISTERED" in detail
        assert "30+" in detail

    @pytest.mark.asyncio
    async def test_no_anomaly_when_key_missing(self):
        """Missing stale_registered_ticket_count key defaults to 0 (no anomaly)."""
        immune = EvolutionImmune()
        metrics = self._base_metrics(0)
        del metrics["stale_registered_ticket_count"]
        anomalies = await immune.detect_anomalies(metrics)
        stale_anomalies = [a for a in anomalies if a["type"] == "stale_registered_tickets"]
        assert len(stale_anomalies) == 0
