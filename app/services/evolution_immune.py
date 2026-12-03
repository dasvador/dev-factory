"""Evolution Immune System (L5): 시스템 건강 지표를 감시해 **사람에게 알린다.**

⚠️ 예전에는 이상을 감지하면 evolution 프로젝트에 opus 티켓을 만들어 스스로 고치려
했다("the system detects its own problems and creates fix tickets without human
intervention"). 그 자동 수정은 **폐기했다** — 근거는 `send_anomaly_alert` 의
독스트링에 실측과 함께 있다. 감지는 그대로 남아 있고, 표현 수단만 티켓에서
텔레그램 알림으로 바뀌었다.
"""

import logging
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from sqlalchemy import select, func, or_
from sqlalchemy.orm import selectinload

from app.models import async_session_maker
from app.models.ticket import Ticket, TicketStatus
from app.services.file_storage_service import file_storage_service

logger = logging.getLogger(__name__)


class EvolutionImmune:
    """시스템 건강을 감시하고 이상징후를 사람에게 알린다(티켓 생성 아님)."""

    def __init__(self):
        self._last_alert_time: Optional[datetime] = None

    async def collect_metrics(self) -> dict:
        """Collect current system health metrics from database.

        Returns:
            {
                "ticket_success_rate_1h": float,
                "ticket_success_rate_24h": float,
                "total_completed_1h": int,
                "total_failed_1h": int,
                "total_completed_24h": int,
                "total_failed_24h": int,
                "timeout_count_24h": int,
                "bug_loop_count_24h": int,
                "non_attempt_failed_1h": int,   # excluded from the rates above
                "non_attempt_failed_24h": int,
                "stale_registered_ticket_count": int,  # see _count_stuck_registered
                "error_patterns": [{"pattern": str, "count": int}]
            }

        The success rates count only tickets the AI actually attempted — see the
        `_NON_ATTEMPT_FAILURE_KINDS` note below.
        """
        now = datetime.now()
        one_hour_ago = now - timedelta(hours=1)
        one_day_ago = now - timedelta(hours=24)

        # A ticket the AI never got to run (prompt overflow, bug-loop dismissal) is an
        # infrastructure event, not a quality signal — but it lands in the same FAILED
        # bucket, so it used to drag the success rate down and file an [Immune] diagnosis
        # ticket. That ticket then ran against the factory's own repo, which is the most
        # overflow-prone target there is, failed the same way, and drove the rate down
        # further: #2834/#2835 (prompt overflow + dismissal) produced #2837, which itself
        # died of `Prompt is too long`. Counted separately below so the outage stays
        # VISIBLE without steering the alarm.
        from app.services.ticket_executor import _NON_ATTEMPT_FAILURE_KINDS
        _attempted = or_(
            Ticket.failure_kind.is_(None),
            Ticket.failure_kind.notin_(_NON_ATTEMPT_FAILURE_KINDS),
        )
        _not_attempted = Ticket.failure_kind.in_(_NON_ATTEMPT_FAILURE_KINDS)

        async with async_session_maker() as db:
            # 1h metrics
            completed_1h = await db.execute(
                select(func.count(Ticket.id)).where(
                    Ticket.status == TicketStatus.COMPLETED,
                    Ticket.updated_time >= one_hour_ago
                )
            )
            failed_1h = await db.execute(
                select(func.count(Ticket.id)).where(
                    Ticket.status == TicketStatus.FAILED,
                    Ticket.updated_time >= one_hour_ago,
                    _attempted,
                )
            )

            # 24h metrics
            completed_24h = await db.execute(
                select(func.count(Ticket.id)).where(
                    Ticket.status == TicketStatus.COMPLETED,
                    Ticket.updated_time >= one_day_ago
                )
            )
            failed_24h = await db.execute(
                select(func.count(Ticket.id)).where(
                    Ticket.status == TicketStatus.FAILED,
                    Ticket.updated_time >= one_day_ago,
                    _attempted,
                )
            )

            # Excluded above — surfaced on its own so a systemic overflow is not hidden.
            non_attempt_1h = await db.execute(
                select(func.count(Ticket.id)).where(
                    Ticket.status == TicketStatus.FAILED,
                    Ticket.updated_time >= one_hour_ago,
                    _not_attempted,
                )
            )
            non_attempt_24h = await db.execute(
                select(func.count(Ticket.id)).where(
                    Ticket.status == TicketStatus.FAILED,
                    Ticket.updated_time >= one_day_ago,
                    _not_attempted,
                )
            )

            c1h = completed_1h.scalar() or 0
            f1h = failed_1h.scalar() or 0
            c24h = completed_24h.scalar() or 0
            f24h = failed_24h.scalar() or 0
            na1h = non_attempt_1h.scalar() or 0
            na24h = non_attempt_24h.scalar() or 0

            # Reasons are fetched UNFILTERED, with the kind, and split in Python. Doing the
            # exclusion in SQL here would have taken the bug-loop counter down with it: the
            # only producer of a "Bug loop dismissed by AI" reason is the dismissal path,
            # which now stamps `bug_loop_dismissed` — so a filtered query can never see one
            # and `bug_loop_count_24h` would report 0 forever.
            #
            # ⚠️ That counter DOES feed an alarm (`detect_anomalies`: >= 3 -> the
            # `bug_loop_frequency` anomaly -> an [Immune] ticket), so keeping it counted is a
            # deliberate exception to "non-attempt failures are excluded", not an oversight:
            #   - It restores the pre-marker behaviour rather than deciding something new.
            #   - It is MORE accurate than before. Without the marker a dismissed ticket was
            #     re-registered hourly, re-dismissed, and its `updated_time` bumped, so ONE
            #     ticket kept re-entering the 24h window. Now the marker keeps it out of the
            #     sweep, so a dismissal counts exactly once.
            #   - It cannot self-amplify the way the success rate did: a dismissed ticket is
            #     never re-run, so the count can't grow on its own. And unlike a prompt
            #     overflow, three DIFFERENT tickets dismissed as loops in a day is a genuine
            #     signal — about bug filing, which is what the [Immune] ticket should look at.
            failed_tickets = await db.execute(
                select(Ticket.failure_reason, Ticket.failure_kind).where(
                    Ticket.status == TicketStatus.FAILED,
                    Ticket.updated_time >= one_day_ago,
                    Ticket.failure_reason.isnot(None),
                )
            )
            all_failures = [(r[0], r[1]) for r in failed_tickets.all() if r[0]]

            def _was_attempted(kind) -> bool:
                return kind is None or kind not in _NON_ATTEMPT_FAILURE_KINDS

            # Error patterns keep the exclusion: an infra error string grouped as a
            # recurring "error pattern" reads as a code defect that repeats.
            failure_reasons = [reason for reason, kind in all_failures if _was_attempted(kind)]
            all_failure_reasons = [reason for reason, _ in all_failures]

            # 대기열에 줄 서 있는 것과 아무도 집어가지 않는 것은 다르다 — 아래 참조.
            stale_registered_count = await self._count_stuck_registered(db, now)

            # Timeouts are a real attempt that ran out of time — count the attempted set.
            timeout_count = sum(1 for r in failure_reasons if "timeout" in r.lower())
            # Bug loops are counted over ALL failures (see above). The string scan is kept
            # rather than counting `failure_kind == bug_loop_dismissed` so rows written
            # before the marker existed still register.
            bug_loop_count = sum(
                1 for r in all_failure_reasons
                if "bug loop" in r.lower() or "bug_loop" in r.lower()
            )

            # Group error patterns
            error_patterns = self._group_error_patterns(failure_reasons)

        return {
            "ticket_success_rate_1h": c1h / (c1h + f1h) if (c1h + f1h) > 0 else 1.0,
            "ticket_success_rate_24h": c24h / (c24h + f24h) if (c24h + f24h) > 0 else 1.0,
            "total_completed_1h": c1h,
            "total_failed_1h": f1h,
            "total_completed_24h": c24h,
            "total_failed_24h": f24h,
            "timeout_count_24h": timeout_count,
            "bug_loop_count_24h": bug_loop_count,
            "non_attempt_failed_1h": na1h,
            "non_attempt_failed_24h": na24h,
            "stale_registered_ticket_count": stale_registered_count,
            "error_patterns": error_patterns
        }

    STALE_REGISTERED_MINUTES = 30

    async def _count_stuck_registered(self, db, now: datetime) -> int:
        """실행기가 **집어갈 수 있는데도 집어가지 않은** REGISTERED 티켓 수.

        ⚠️ "REGISTERED 상태로 오래 있다"는 그 자체로는 고장이 아니다. 실행기는 두 가지
        이유로 티켓을 **정상적으로** 대기시킨다 — `max_concurrent_executors`(기본 3) 슬롯
        상한과, 같은 (저장소, 브랜치) 티켓을 한 번에 하나만 돌리는 직렬화
        (`TicketExecutor._busy_repo_keys`). 티켓 하나가 `ai_timeout`(기본 30분)까지 돌 수
        있으므로, 한 프로젝트에 티켓 6개를 등록하면 뒤의 5개는 **실행기가 최고 속도로
        일하는 중에도** 30분을 넘긴다. 예전 판정은 그 대기를 곧바로 HIGH 이상징후로 올렸고,
        만들어진 [Immune] 티켓은 하필 팩토리 자기 저장소를 대상으로 돌아 슬롯을 하나 더
        먹으며 자기가 신고한 그 밀림을 키웠다(#2834/#2835 → #2837 과 같은 모양의 자가증식
        루프). 실제 신고 내용: "6 tickets stuck in REGISTERED for 30+ minutes" — 같은 창의
        1h 성공률은 100%(6건 완료 / 0건 실패)였다. 밀린 게 아니라 처리되고 있었다.

        그래서 아래 넷을 모두 만족할 때만 센다. 하나라도 걸리면 0 — 대기는 설계대로다.
          1. 실행기가 admin lock 으로 멈춰 있지 않다(사람이 일부러 세운 것은 고장이 아니다).
          2. 빈 슬롯이 있다(PROCESSING < max_concurrent_executors).
          3. 창(30분) 안에 티켓이 하나도 움직이지 않았다 — 하나라도 시작/종료됐다면
             실행기는 살아 있고, 남은 대기는 순서 문제다. 이 조건이 실제 판별자다.
          4. 그 티켓의 (저장소, 브랜치) 를 지금 돌고 있는 티켓이 점유하고 있지 않다.

        머무름은 `created_time` 이 아니라 `updated_time` 으로 잰다. REGISTERED 로 되돌리는
        경로(`recover_stuck_tickets`, 시간마다 도는 `recover_failed_tickets` 스윕,
        `_set_ticket_registered_for_conflict` 재시도, WAITING 해제)는 `created_time` 을
        건드리지 않으므로, 예전 판정은 **방금** 재등록된 티켓을 30분 넘게 멈춰 있다고 셌다.
        특히 시간당 FAILED→REGISTERED 스윕은 오래된 티켓을 한꺼번에 되돌려 "N건 정체"를
        즉석에서 만들어냈다. `collect_metrics` 의 다른 모든 집계도 `updated_time` 을 쓴다.
        """
        from app.core.config import settings
        from app.services.ticket_executor import TicketExecutor

        threshold = now - timedelta(minutes=self.STALE_REGISTERED_MINUTES)

        # 1. 사람이 멈춰 세운 실행기
        try:
            if file_storage_service.is_locked("ticket_executor"):
                return 0
        except Exception:  # 락 파일을 못 읽는다고 경보를 올릴 이유는 없다
            pass

        # 2. 슬롯 상한. `_busy_repo_keys` 와 같은 근거(프로세스 메모리가 아니라 DB 의
        #    PROCESSING)를 쓴다 — 재시작해도 남고, 복구가 유령 점유를 지워준다.
        running = (await db.execute(
            select(Ticket)
            .options(selectinload(Ticket.project))
            .where(Ticket.status == TicketStatus.PROCESSING)
        )).scalars().all()
        if len(running) >= settings.max_concurrent_executors:
            return 0

        # 3. 창 안에 티켓이 움직였는가(시작·완료·실패·취소 모두 실행기가 살아 있다는 증거)
        moved = (await db.execute(
            select(func.count(Ticket.id)).where(
                Ticket.status.in_([
                    TicketStatus.PROCESSING,
                    TicketStatus.COMPLETED,
                    TicketStatus.FAILED,
                    TicketStatus.CANCELED,
                ]),
                Ticket.updated_time >= threshold,
            )
        )).scalar() or 0
        if moved:
            return 0

        # 4. 저장소 직렬화로 밀린 티켓은 뺀다. 키 유도는 실행기 것을 그대로 쓴다 —
        #    여기서 따로 구현하면 판정 기준이 갈라진다.
        busy_repos = {TicketExecutor._repo_key(t) for t in running}
        waiting = (await db.execute(
            select(Ticket)
            .options(selectinload(Ticket.project))
            .where(
                Ticket.status == TicketStatus.REGISTERED,
                Ticket.updated_time < threshold,
            )
        )).scalars().all()

        return sum(1 for t in waiting if TicketExecutor._repo_key(t) not in busy_repos)

    def _group_error_patterns(self, failure_reasons: List[str]) -> List[dict]:
        """Group similar error patterns and count occurrences."""
        patterns = {}
        for reason in failure_reasons:
            # Simplify reason to a pattern key
            key = reason[:100].strip()
            if key in patterns:
                patterns[key]["count"] += 1
            else:
                patterns[key] = {"pattern": key, "count": 1}

        # Sort by count descending, return top 5
        sorted_patterns = sorted(patterns.values(), key=lambda x: x["count"], reverse=True)
        return sorted_patterns[:5]

    async def detect_anomalies(self, metrics: dict) -> List[dict]:
        """Detect anomalies in system metrics.

        Rules:
        - Success rate dropped below 60% in last hour (with at least 3 tickets)
        - Success rate dropped below 70% in last 24h (with at least 10 tickets)
        - 5+ timeouts in 24h
        - 3+ bug loops in 24h
        - 3+ REGISTERED tickets the executor could have started but did not
          (`_count_stuck_registered` — a stalled queue, NOT merely a long one)
        - Same error pattern repeating 3+ times

        Returns:
            List of anomaly descriptions.
        """
        anomalies = []

        # Check 1h success rate
        total_1h = metrics["total_completed_1h"] + metrics["total_failed_1h"]
        if total_1h >= 3 and metrics["ticket_success_rate_1h"] < 0.6:
            anomalies.append({
                "type": "success_rate_drop_1h",
                "severity": "high",
                "detail": f"Success rate dropped to {metrics['ticket_success_rate_1h']:.0%} "
                          f"in the last hour ({metrics['total_completed_1h']} completed, "
                          f"{metrics['total_failed_1h']} failed)"
            })

        # Check 24h success rate
        total_24h = metrics["total_completed_24h"] + metrics["total_failed_24h"]
        if total_24h >= 10 and metrics["ticket_success_rate_24h"] < 0.7:
            anomalies.append({
                "type": "success_rate_drop_24h",
                "severity": "medium",
                "detail": f"24h success rate at {metrics['ticket_success_rate_24h']:.0%} "
                          f"({metrics['total_completed_24h']} completed, "
                          f"{metrics['total_failed_24h']} failed)"
            })

        # Check timeout spike
        if metrics["timeout_count_24h"] >= 5:
            anomalies.append({
                "type": "timeout_spike",
                "severity": "medium",
                "detail": f"{metrics['timeout_count_24h']} timeouts in last 24h"
            })

        # Check bug loop frequency
        if metrics["bug_loop_count_24h"] >= 3:
            anomalies.append({
                "type": "bug_loop_frequency",
                "severity": "high",
                "detail": f"{metrics['bug_loop_count_24h']} bug loops detected in last 24h"
            })

        # Check stale registered tickets. `_count_stuck_registered` already excluded
        # everything that is waiting BY DESIGN (slot cap, repo serialization, admin
        # pause) and everything that only looks old because `created_time` never moves
        # on re-registration — so a nonzero count here means the queue is not draining,
        # not that it is long.
        if metrics.get("stale_registered_ticket_count", 0) >= 3:
            anomalies.append({
                "type": "stale_registered_tickets",
                "severity": "HIGH",
                "detail": (
                    f"{metrics['stale_registered_ticket_count']} tickets sat in REGISTERED for "
                    f"{self.STALE_REGISTERED_MINUTES}+ minutes with a free executor slot, an "
                    f"unblocked repository and no ticket starting or finishing in that window"
                )
            })

        # Check repeating error patterns
        for pattern in metrics.get("error_patterns", []):
            if pattern["count"] >= 3:
                anomalies.append({
                    "type": "repeating_error",
                    "severity": "medium",
                    "detail": f"Error pattern repeated {pattern['count']} times: {pattern['pattern'][:200]}"
                })

        return anomalies

    # 같은 조건이 해소됐다 다시 발생하는 것을 반복 통보하지 않기 위한 최소 간격.
    # 상태 모델에서 스팸이 나올 수 있는 유일한 경로가 **깜빡임**(임계 언저리에서
    # 조건이 붙었다 떨어졌다)이라, 막는 것도 그 하나면 된다.
    FLAP_GUARD_MINUTES = 60

    @staticmethod
    def anomaly_types(anomalies: List[dict]) -> set:
        """이 이상 조합의 **종류 집합**. 순수 함수.

        detail 에는 성공률 같은 숫자가 들어 있어 주기마다 달라진다. 그걸 판정에
        넣으면 같은 조건이 매번 새 조건으로 보여 상태 모델이 통째로 무너진다.
        """
        return {a["type"] for a in anomalies}

    @staticmethod
    def anomaly_signature(anomalies: List[dict]) -> str:
        """로그·표시용 문자열. ⚠️ **판정에 쓰지 말 것** — 아래 이유로 위험하다."""
        return "|".join(sorted(EvolutionImmune.anomaly_types(anomalies)))

    @classmethod
    def new_anomaly_types(cls, anomalies: List[dict], alerted_types) -> set:
        """아직 알리지 않은 종류. **판정은 오직 이것으로 한다.**

        🔴 **판정은 비대칭이어야 한다 — 증가는 알리고, 축소는 알리지 않는다.**
        초안은 `signature != active_signature` 라는 **대칭** 비교였고, 그래서
        종류가 **빠져도** 발화했다. 선언("새 이상이 붙었다")과 구현이 어긋난
        자리였고, 그 틈에서 하루 48통이 나왔다.

        임계값 모양 때문에 이건 이론이 아니라 상시 경로다 —
        `success_rate_drop_1h` 는 `total_1h >= 3` 이라 3건 중 실패 1↔2건에서
        임계를 넘나들고(30분 주기마다 뒤집힌다), `success_rate_drop_24h` 는
        24시간 창이라 몇 시간 안정적으로 켜져 있다. 그래서 종류 집합이
        `{24h}` ↔ `{1h, 24h}` 로 **진동**한다. 실측(해소 0회): **8주기 8통,
        억제 0회 = 하루 48통** — 삭제한 `MAX_DAILY_ALERTS = 3` 보다 나쁘고,
        그것도 삭제 근거로 쓴 바로 그 축("사람의 주의는 싸지 않다")에서 나쁘다.

        ⚠️ **깜빡임 가드로는 못 막는다.** 가드가 덮는 것은 `A → (해소) → A`
        뿐인데, `A → AB → A → AB` 는 해소를 거치지 않으므로 영원히 안 걸린다.
        축을 고쳐야 하는 자리이지 가드를 키울 자리가 아니다.

        🟡 **이 축의 대가 — 「부분 교대」에서 재발이 조용하다(받아들인다).**
        `alerted_types` 는 이상이 **전부** 사라질 때만 비워진다(`clear_anomaly_alert`
        는 `anomalies` 가 빈 갈래에서만 돈다). 그래서 다른 이상 하나가 계속 켜져
        있으면 사이에 끼인 종류의 재발이 통보되지 않는다:

            {A}  →  {A,B}  →  {A}  →  {A,B}
            발화     발화      침묵     **침묵**   ← B 의 재발이 안 보인다

        최악은 `success_rate_drop_24h` 처럼 24시간 창이라 며칠 이어지는 이상이
        깔려 있는 구간이다 — 첫날 이후로는 새로 알릴 것이 영영 없다.

        ⚠️ **이것은 결함이 아니라 이 축을 고른 대가다.** 그리고 이전보다 나쁘지
        않다(이전에는 같은 상황이 하루 48통이었다). 닫으려면 「연속 부재 시간이
        임계를 넘은 종류만 `alerted` 에서 제거」가 값싼 방법인데, **그 임계를 정할
        실측이 없어서 넣지 않았다** — `FLAP_GUARD_MINUTES`(60분)를 그대로 빌려
        쓰면 부재 2주기에 만료라 예민할 수 있고, 감으로 고른 값은 이 파일이
        반복해서 데인 자리다(`SCHEMA_INJECT_PROJECT_IDS`·`DEPLOY_KEY_MAP`).
        재발이 실제로 늦게 발견된 사례가 나오면 그때 그 사례로 값을 정할 것.
        """
        return cls.anomaly_types(anomalies) - set(alerted_types or [])

    async def should_alert(self, anomalies: List[dict]) -> bool:
        """이 이상 조합을 지금 알릴 것인가.

        🔴 **횟수가 아니라 상태 전이로 센다.** 초안은 쿨다운 + 일일 상한 3건이었는데
        축이 틀렸다 — 억제의 의미가 폐기와 함께 뒤집혔기 때문이다. 예전 억제는
        「opus 를 안 태웠다」(이득)였지만 지금은 「사람에게 안 알렸다」(손실)다.
        일일 상한으로는 지속 장애에서 3통을 보낸 뒤 **그날 남은 시간이 통째로
        침묵**이 되고, 그건 이 PR 이 없애려는 침묵과 같은 모양이다.

        상태 모델(`e2e_stall_monitor` 와 같다)에서는 그 침묵이 생기지 않는다:

            새 종류 발생      → 1통
            같은 종류 지속    → 침묵(이미 알렸다 = 손실 아님)
            종류 **추가**     → 다시 1통 (아직 안 알린 것이 생겼다)
            종류 **축소**     → 침묵 (알릴 새 정보가 없다)
            전부 해소        → 해소 1통

        ⚠️ **추가와 축소가 비대칭인 것이 핵심이다.** 대칭으로 비교하면 임계
        언저리에서 진동하는 종류 하나가 30분마다 발화를 만든다(`new_anomaly_types`
        에 실측 48통/일). 그래서 판정은 `signature` 비교가 아니라 **아직 안 알린
        종류가 있는가** 하나뿐이다.

        그래서 상한이 필요 없고 값을 3 이든 10 이든 고를 필요도 없다. 알림은 싸도
        **사람의 주의는 싸지 않다** — 같은 문구가 반복되면 두 주 뒤엔 아무도 안 보고,
        그것도 침묵이다.
        """
        enabled = file_storage_service.get_setting("l5_immune_enabled")
        if not enabled or enabled.lower() != "true":
            return False

        # ⚠️ `evolution_project_id` 는 더 이상 보지 않는다 — 알림은 티켓을 만들지
        #    않으므로 어느 프로젝트에 넣을지가 질문이 아니다. 그 설정에 기대면
        #    프로젝트를 지운 날 감시가 조용히 멎는다.

        if not anomalies:
            return False

        state = self._load_alert_state()
        alerted = state.get("alerted_types") or []

        if not self.new_anomaly_types(anomalies, alerted):
            # 지속이든 축소든, 알릴 **새** 정보가 없다.
            return False

        # 전부 해소된 뒤(alerted 가 비어 있다) 같은 조합이 곧바로 되살아나는
        # 깜빡임만 막는다. ⚠️ 이 가드는 축소 진동을 막지 못한다 — 그건 위 축이
        # 막는다. 둘을 섞으면 가드를 키우는 방향으로 잘못 간다.
        if not alerted and set(state.get("last_types") or []) == self.anomaly_types(anomalies):
            last = state.get("last_transition_time")
            if last:
                try:
                    elapsed = (datetime.now() - datetime.fromisoformat(last)).total_seconds() / 60
                    if elapsed < self.FLAP_GUARD_MINUTES:
                        # ⚠️ 이건 진짜 억제다 — WARNING 으로 남긴다. debug 로 두면
                        #    root 가 INFO 라 파일에도 콘솔에도 안 남아, 왜 안 왔는지
                        #    아무도 규명할 수 없다.
                        logger.warning(
                            "[IMMUNE] 같은 이상(%s)이 해소 %.0f분 만에 재발해 알림을 "
                            "억제한다 (깜빡임 가드 %d분) — 조건은 실재한다",
                            self.anomaly_signature(anomalies), elapsed, self.FLAP_GUARD_MINUTES,
                        )
                        return False
                except (ValueError, TypeError):
                    pass

        return True

    # 상태는 `evolution_memory.json` 안에 둔다 — 자가치유를 접었어도 이 파일은
    # guardian 이 계속 쓰고 있고, 알림 상태 하나 때문에 새 파일을 만들 이유가 없다.
    _STATE_KEY = "immune_alert_state"

    def _load_alert_state(self) -> dict:
        try:
            from app.services.evolution_guardian import evolution_guardian
            state = evolution_guardian.load_memory().get(self._STATE_KEY)
            return state if isinstance(state, dict) else {}
        except Exception:
            # 상태를 못 읽으면 「알린 적 없다」로 친다 — 중복 통보가 미통보보다 낫다.
            return {}

    def _save_alert_state(self, state: dict) -> None:
        from app.services.evolution_guardian import evolution_guardian
        memory = evolution_guardian.load_memory()
        memory[self._STATE_KEY] = state
        evolution_guardian.save_memory(memory)

    @staticmethod
    def build_resolved_message(metrics: dict) -> str:
        """해소 통보. 발화만 있고 해소가 없으면 받는 쪽이 언제 끝났는지 모른다."""
        return (
            "✅ 장이수 이상징후 해소\n\n"
            f"1h 성공률 {metrics['ticket_success_rate_1h']:.0%} "
            f"({metrics['total_completed_1h']}C/{metrics['total_failed_1h']}F) · "
            f"24h {metrics['ticket_success_rate_24h']:.0%} "
            f"({metrics['total_completed_24h']}C/{metrics['total_failed_24h']}F)"
        )

    async def clear_anomaly_alert(self, metrics: dict) -> bool:
        """이상이 전부 사라졌으면 해소를 1통 보내고 누적 통보 목록을 비운다.

        ⚠️ **`l5_immune_enabled` 를 보지 않는다 — 의도적이다.** L5 를 끈 뒤 조건이
        해소되면 해소 1통이 나가는데, 그게 맞다: 이미 「이상 발생」을 통보해 놓고
        스위치를 껐다고 그 루프를 열어 둔 채 끝내면 받는 쪽은 영영 끝을 모른다.
        게이팅이 비대칭인 것은 **발화는 막고 마무리는 허용**하기 위해서다.
        """
        state = self._load_alert_state()
        alerted = state.get("alerted_types") or []
        if not alerted:
            return False

        from app.services.telegram_alert_service import telegram_alert_service
        if not await telegram_alert_service.send(self.build_resolved_message(metrics)):
            # 발화 때와 같은 계약 — 전송 실패면 상태를 전진시키지 않는다.
            logger.error("[IMMUNE] 해소 알림 전송 실패 — 다음 주기에 재시도한다")
            return False

        self._save_alert_state({
            "alerted_types": [],
            "last_types": sorted(alerted),
            "last_transition_time": datetime.now().isoformat(),
        })
        logger.info("[IMMUNE] 이상징후 해소 알림 전송: %s", ",".join(sorted(alerted)))
        return True

    @staticmethod
    def build_alert_message(anomalies: List[dict], metrics: dict) -> str:
        """텔레그램 본문. 순수 함수 — 판정도 전송도 하지 않는다."""
        anomaly_details = "\n".join(
            f"- [{a['severity'].upper()}] {a['type']}: {a['detail']}"
            for a in anomalies
        )
        return (
            "🧬 장이수 이상징후\n\n"
            f"{anomaly_details}\n\n"
            f"1h 성공률 {metrics['ticket_success_rate_1h']:.0%} "
            f"({metrics['total_completed_1h']}C/{metrics['total_failed_1h']}F) · "
            f"24h {metrics['ticket_success_rate_24h']:.0%} "
            f"({metrics['total_completed_24h']}C/{metrics['total_failed_24h']}F)\n"
            f"타임아웃(24h) {metrics['timeout_count_24h']} · "
            f"버그루프(24h) {metrics['bug_loop_count_24h']}\n"
            f"미실행 실패(성공률에서 제외됨) "
            f"{metrics.get('non_attempt_failed_1h', 0)}(1h)/"
            f"{metrics.get('non_attempt_failed_24h', 0)}(24h)\n\n"
            "판단은 사람이 합니다 — 고칠 값어치가 있으면 티켓을 등록하세요."
        )

    async def send_anomaly_alert(
        self,
        anomalies: List[dict],
        metrics: dict
    ) -> bool:
        """이상징후를 텔레그램으로 알린다. 티켓은 만들지 않는다.

        🔴 **예전에는 여기서 evolution 프로젝트에 opus 티켓을 만들었다.** 폐기 근거
        네 갈래는 전수 실측이다(2026-08-31). **구조적 불능을 먼저 적는다** — 뒤의
        셋은 「실적이 나빴다」라서 그것만으로는 "튜닝하면 되지 않나"가 남지만,
        이건 튜닝으로 닿지 않는 자리이기 때문이다.

        - **구조적 불능**: #3677 은 근본 원인·수정 위치·파급 3곳을 정확히 짚고도
          「수정 지점이 `ticket_executor.py` 와 `evolution_immune.py` 로 모두
          immutable 목록에 있어 코드 변경 없이 진단만 남깁니다」로 끝냈다.
          `evolution_guide.md` §2 의 금지 목록이 **팩토리 버그가 사는 곳과 같다.**
          다음 날 사람이 손으로 고쳤다(#252). 게다가 그 안전장치는 실재하지도
          않는다 — `evolution_constitution.json` 은 한 번도 만들어진 적이 없어
          `immutable_paths` 가 빈 목록이고, `validate_diff` 를 부르는
          `evolution_pipeline.run()` 은 프로덕션 호출부가 없다(가이드 §1).
        - **실적**: 5개월간 팩토리 저장소 커밋 중 티켓이 만든 것은 5월 이후
          1,079건 중 **8건(0.7%)** 이고, 7월은 **0건**이다. 고장나서가 아니라
          멀쩡할 때도 그랬다. Immune/RCA 가 만든 티켓은 통틀어 9건이다.
        - **자연실험**: 2026-08-05 부터 4주간 이 경로는 사실상 죽어 있었는데
          (p76 프롬프트 벽) 다른 프로젝트 티켓 성공률은 94.7% → **97.9%** 로
          오히려 올랐다. 없어서 나빠진 것이 없다.
        - **비용**: 오탐 한 건(#3677, 08-27)이 opus **320턴 · 입력 5,326만 토큰**
          을 태우고 산출 코드 변경 **0건**이었다. 그 알람 자체가 가짜였다 —
          rate limit 이 `failure_kind` NULL 로 남아 성공률이 50% 로 읽혔고,
          제대로 분류했으면 67% 라 임계(60%) 위여서 티켓이 아예 안 만들어졌다.
          CLI rate limit 은 티켓 실행·사양서·브라우저 테스트와 **공유**한다.

        ⚠️ **감지(`collect_metrics`/`detect_anomalies`)는 폐기하지 않았다** — 그건
        값이 있었다(#3156 이 잡은 `stale_registered` 판정 결함은 진짜였다). 폐기한
        것은 **감지를 표현하는 수단이 opus 티켓이었던 것**뿐이다.

        🔴 **되살릴 조건 (반증 가능하게 적는다)**: `evolution_guide.md` §2 의 금지
        목록이 축소되어 `ticket_executor.py` 와 `evolution_immune.py` 가 자동 수정
        대상이 되고, **그 뒤에 발생한 팩토리 버그의 절반 이상이 「알림만으로는
        발견이 늦었다」고 판정될 때.** 앞 조건이 먼저다 — 그것 없이는 되살려도
        #3677 이 그대로 재현된다.

        ⚠️ **성공률이 폐기 전 수준(94.7%)으로 되돌아가는 것은 되살릴 근거가 아니다.**
        위 자연실험은 「없어도 나빠지지 않았다」를 보인 것이지 「그것이 성공률을
        떠받쳤다」를 보인 것이 아니다. 하락을 근거로 되살리면 상관을 인과로 읽는
        것이고, 그 방향으로 틀리면 opus 예산을 태우면서 원인은 딴 데 있게 된다.

        Returns:
            실제로 전송했으면 True.
        """
        text = self.build_alert_message(anomalies, metrics)

        from app.services.telegram_alert_service import telegram_alert_service
        if not await telegram_alert_service.send(text):
            # ⚠️ 상태를 전진시키지 않는다 — 전진시키면 다음 주기에 "이미 알렸다"로
            #    억제되어 이 이상징후는 영영 통보되지 않는다(`e2e_stall_monitor`
            #    와 같은 계약). 다음 주기에 재시도된다.
            logger.error("[IMMUNE] 이상징후 알림 전송 실패 — 다음 주기에 재시도한다")
            return False

        types = self.anomaly_types(anomalies)
        state = self._load_alert_state()
        # ⚠️ **누적한다**(`|=`). 대입하면 축소 때 alerted 가 줄어들어 그 종류가
        #    다시 「새 것」이 되고, 고친 진동이 그대로 되살아난다.
        alerted = set(state.get("alerted_types") or []) | types
        self._save_alert_state({
            "alerted_types": sorted(alerted),
            "last_types": sorted(types),
            "last_transition_time": datetime.now().isoformat(),
        })

        logger.info(
            "[IMMUNE] 이상징후 %d건 알림 전송: %s (누적 통보 종류: %s)",
            len(anomalies), self.anomaly_signature(anomalies), ",".join(sorted(alerted)),
        )
        return True


# Singleton instance
evolution_immune = EvolutionImmune()
