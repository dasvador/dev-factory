"""검수(E2E) 정체 감시 — 게이트가 오래 닫혀 있으면 사람을 부른다.

**왜 필요한가** (2026-08-20~21 실측): #70 의 dev 배포가 21:38 에 실패했는데, Coolify 의
롤링 롤백이 정상 동작해 **구 컨테이너가 계속 서비스**했다. 앱은 멀쩡해 보였고, 배포 실패를
재시도하는 주체는 아무 데도 없었다(재배포는 다음 티켓의 파이프라인이 끝날 때만 일어난다).
브라우저 테스트는 fail-closed 라 10분마다 건너뛰기만 했고, 그 78줄이 **전부 INFO** 였다.
결과: 12시간 30분 미검수, 사람이 우연히 발견할 때까지 아무 신호도 없었다.

같은 함정이 `browser_test_service._is_dev_url_serving` 에도 이미 문서화돼 있다 — 도메인이
영구히 안 닿으면 "그 프로젝트는 영원히 미검수로 남고, 유일한 신호는 10분마다 반복되는
WARNING 한 줄"이다. 그래서 이 감시는 **영구 정체가 가능한 사유만** 센다.

**설계는 `prod_health_monitor` 를 그대로 따른다** — 판정은 순수 함수, 상태는 JSON 파일,
정체 1통 + 해소 1통, 반복 금지. 서버를 실제로 죽여보며 검증할 수 없으므로 "언제 알림이
가고 언제 안 가는지"는 이 파일의 테스트가 보장한다.
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Optional, Tuple

# 시간 포맷·KST 는 **복사하지 않고 가져다 쓴다**. 두 알림이 서로 다른 모양으로 갈라지면,
# 정작 장애 때 눈에 익지 않는다.
from app.services.prod_health_monitor import KST, _fmt_duration, _now

logger = logging.getLogger(__name__)

STATE_FILE = Path(__file__).parent.parent.parent / "data" / "e2e_stall_state.json"

# 정체가 이만큼 이어지면 사람을 부른다. **시각 기준**(횟수 아님) — 검수 주기가 바뀌어도
# 의미가 변하지 않는다.
STALL_THRESHOLD = timedelta(hours=1)

# 감시 대상 사유. 여기 없는 스킵(커밋 불일치·배포 진행 중·진행 중 티켓)은 정상 운영에서
# 흔하고 저절로 풀리므로 세지 않는다 — `_note_skip(benign=True)` 와 같은 판단이다.
REASON_DEPLOY_FAILED = "deploy_failed"
# 배포가 종결 상태(finished/failed)에 닿지 못한 채 멈춰 있다. `finished` 가 아니면
# 검수는 똑같이 막히므로 이것도 정체다 — 결말을 모른다고 조용히 넘기면, 고치려던
# 무신호 상태가 그대로 재현된다.
REASON_DEPLOY_UNRESOLVED = "deploy_unresolved"
REASON_DOMAIN_UNREACHABLE = "domain_unreachable"

_REASON_TEXT = {
    REASON_DEPLOY_FAILED: "dev 배포 실패",
    REASON_DEPLOY_UNRESOLVED: "dev 배포가 끝나지 않음 (종결 상태 미도달)",
    REASON_DOMAIN_UNREACHABLE: "dev 도메인에 닿지 않음",
}
_CHECK_FIRST = {
    REASON_DEPLOY_FAILED: "Coolify 배포 로그 / dev 서버 메모리·디스크",
    REASON_DEPLOY_UNRESOLVED: "Coolify 배포 큐 / dev 서버 부하",
    REASON_DOMAIN_UNREACHABLE: "Route53 A레코드 / Traefik 라우팅 / DNS-01 인증서 발급",
}

ALERT = "alert"
RESOLVED = "resolved"


def dev_label(project_name: str, project_id: int) -> str:
    """`prod_health_monitor.project_label` 과 같은 틀, 환경만 DEV."""
    return f"{project_name} (#{project_id}) DEV"


@dataclass
class StallState:
    """프로젝트 1개의 정체 상태. JSON 으로 그대로 저장된다."""
    status: str = "ok"                      # ok | alerted
    reason: Optional[str] = None            # 지금 막고 있는 사유
    blocked_since: Optional[str] = None     # ISO8601
    detail: Optional[str] = None
    # ⚠️ ⚠️ 알림을 보낼 때의 사유를 따로 기억한다. `reason` 은 정체가 이어지는 동안 바뀔
    # 수 있어서(`deploy_failed` → 재배포 시작 → `deploy_unresolved`), 해소 알림에 그걸
    # 쓰면 사람이 받은 ⚠️ 와 ✅ 의 원인이 서로 달라진다.
    alerted_reason: Optional[str] = None


def evaluate(
    state: StallState,
    blocked: bool,
    reason: Optional[str] = None,
    now: Optional[datetime] = None,
    immediate: bool = False,
) -> Tuple[StallState, Optional[str]]:
    """상태 전이 판정 — **순수 함수**(네트워크·파일 접근 없음).

    반환값의 두 번째가 None 이면 알림을 보내지 않는다. `ALERT` / `RESOLVED` 는 무엇을
    보낼지만 정하고, 문구 조립은 `build_*_message` 가 한다.

    `immediate=True` 는 **팩토리가 확실히 아는 사실**에만 쓴다 — 지금은 "자동 재배포를
    다 썼다" 하나뿐이다. 재시도가 소진된 순간부터는 사람이 필요한 것이 확정이므로, 남은
    임계 시간을 마저 기다리는 것은 손해일 뿐이다(백오프 60초+5분+15분이라 소진 시점이
    이미 약 25분, 1시간을 기다리면 확정 뒤 30분을 더 버린다).

    ⚠️ 반환된 상태는 **알림 전송에 성공했을 때만** 저장해야 한다(호출부 계약). 실패했는데
    저장하면 다음 주기에 "이미 알렸다"로 억제되어 그 정체는 영영 통보되지 않는다.
    """
    now = now or _now()
    new = StallState(**asdict(state))

    if not blocked:
        was_alerted = state.status == "alerted"
        new.status = "ok"
        new.reason = None
        new.blocked_since = None
        new.detail = None
        new.alerted_reason = None
        # 알린 적이 있을 때만 해소를 알린다. 안 그러면 평소 스킵마다 해소 알림이 날아간다.
        return new, (RESOLVED if was_alerted else None)

    # 막힘
    if state.reason != reason:
        # 사유가 바뀌면 다른 정체다 — 시계를 새로 잰다.
        #
        # ⚠️ **`status` 는 건드리지 않는다.** `status="alerted"` 는 "이 프로젝트에 아직
        # 닫히지 않은 알림이 하나 있다"는 뜻이지 "이 사유로 알렸다"가 아니다. 사유 전환에
        # 이걸 `ok` 로 되돌리면 나중에 실제로 풀렸을 때 `was_alerted` 가 False 라 **해소
        # 통보가 사라진다** — 사람은 ⚠️ 만 받고 ✅ 를 영영 못 받는다.
        #
        # 이 경로는 드문 사고가 아니라 **자동 재배포가 정상 동작할수록 자주 밟는다**:
        # 재시도 소진으로 `deploy_failed` 알림이 나간 뒤, 다음 티켓의 파이프라인 배포가
        # 시작되면 그 순간 사유가 `deploy_unresolved` 로 바뀐다.
        #
        # 이미 알린 상태에서 새 사유로 **다시** 알리지는 않는다. 사람이 받아야 할 정보는
        # "이 프로젝트 검수가 막혀 있다" 하나이고, 두 번째 ⚠️ 는 그 사실을 더해 주지
        # 않으면서 방을 시끄럽게 한다. 닫는 ✅ 는 정확히 한 번 간다.
        new.reason = reason
        new.blocked_since = now.isoformat()
    elif not new.blocked_since:
        new.blocked_since = now.isoformat()

    if new.status == "alerted":
        # 이미 알렸다 — 반복 알림 금지.
        return new, None

    if not immediate:
        try:
            started = datetime.fromisoformat(new.blocked_since)
        except (ValueError, TypeError):
            # 상태파일이 손상됐다 — 시계를 지금으로 다시 잡고 다음 주기에 판단한다.
            new.blocked_since = now.isoformat()
            return new, None
        if now - started < STALL_THRESHOLD:
            return new, None

    new.status = "alerted"
    new.alerted_reason = reason
    return new, ALERT


def build_stall_message(
    label: str,
    reason: Optional[str],
    blocked_since: Optional[str],
    detail_lines: Optional[Dict[str, str]] = None,
    now: Optional[datetime] = None,
) -> str:
    """정체 알림 문구. `prod_health_monitor` 의 장애 알림과 **같은 틀**을 쓴다."""
    now = now or _now()
    elapsed = ""
    if blocked_since:
        try:
            started = datetime.fromisoformat(blocked_since)
            elapsed = f" ({_fmt_duration((now - started).total_seconds())}째)"
        except (ValueError, TypeError):
            elapsed = ""

    lines = [
        f"⚠️ {label} 검수 정체",
        "",
        f"증상     자동 검수(E2E)가 실행되지 못하고 있습니다{elapsed}",
        f"원인     {_REASON_TEXT.get(reason or '', '알 수 없음')}",
    ]
    for key, value in (detail_lines or {}).items():
        lines.append(f"{key:<8} {value}")
    lines += ["", f"먼저 볼 것: {_CHECK_FIRST.get(reason or '', '팩토리 로그')}"]
    return "\n".join(lines)


def build_resolved_message(
    label: str,
    reason: Optional[str],
    blocked_since: Optional[str],
    now: Optional[datetime] = None,
) -> str:
    """해소 알림.

    ⚠️ "검수 재개"가 아니라 "정체 해소"다 — 이 시점에 아는 사실은 게이트가 풀렸다는 것
    뿐이고, 검수가 통과했는지는 아직 모른다. 아는 것보다 더 말하지 않는다.
    """
    now = now or _now()
    span = ""
    if blocked_since:
        try:
            started = datetime.fromisoformat(blocked_since)
            span = (
                f"정체     {_fmt_duration((now - started).total_seconds())}"
                f" ({started.astimezone(KST).strftime('%H:%M')}"
                f" → {now.astimezone(KST).strftime('%H:%M')} KST)\n"
            )
        except (ValueError, TypeError):
            span = ""
    return (
        f"✅ {label} 검수 정체 해소\n\n"
        f"{span}"
        f"원인     {_REASON_TEXT.get(reason or '', '알 수 없음')} (해소됨)\n\n"
        f"다음 검수 주기에 자동으로 실행됩니다."
    )


# ========== 상태 저장 (prod_health_monitor 와 같은 방식) ==========

def load_states() -> Dict[str, StallState]:
    try:
        raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {k: StallState(**v) for k, v in raw.items()}
    except Exception:  # noqa: BLE001 — 파일이 없거나 손상돼도 감시를 멈추지 않는다
        return {}


def save_states(states: Dict[str, StallState]) -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(
            json.dumps({k: asdict(v) for k, v in states.items()}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[E2EStall] 상태 저장 실패: %s", e)


class E2EStallMonitor:
    """게이트 판정부가 부르는 얇은 껍데기. 판단은 전부 위의 순수 함수가 한다."""

    async def report(
        self,
        project_id: int,
        project_name: str,
        blocked: bool,
        reason: Optional[str] = None,
        detail_lines: Optional[Dict[str, str]] = None,
        immediate: bool = False,
    ) -> None:
        """정체/해소를 보고한다. 어떤 실패도 호출부를 막지 않는다."""
        try:
            states = load_states()
            key = str(project_id)
            before = states.get(key, StallState())
            after, action = evaluate(before, blocked, reason, immediate=immediate)

            if action:
                label = dev_label(project_name, project_id)
                text = (
                    build_stall_message(
                        label, after.reason or reason, after.blocked_since, detail_lines
                    )
                    if action == ALERT
                    # 해소 문구의 원인은 **알릴 때의 사유**다 — 위 `alerted_reason` 참고.
                    else build_resolved_message(
                        label,
                        before.alerted_reason or before.reason,
                        before.blocked_since,
                    )
                )
                from app.services.telegram_alert_service import telegram_alert_service
                if not await telegram_alert_service.send(text):
                    # ⚠️ 상태를 전진시키지 않는다 — 전진시키면 다음 주기에 "이미 알렸다"로
                    #    억제되어 이 정체는 영영 통보되지 않는다. 다음 주기에 재시도된다.
                    logger.error(
                        "[E2EStall] 알림 전송 실패 — 상태를 전진시키지 않고 다음 주기에 "
                        "재시도합니다 project=%s action=%s",
                        project_id, action,
                    )
                    return
                logger.warning(
                    "[E2EStall] %s project=%s reason=%s",
                    "정체 알림" if action == ALERT else "해소 알림",
                    project_id, after.reason or before.reason,
                )

            if blocked and detail_lines:
                after.detail = "; ".join(f"{k}={v}" for k, v in detail_lines.items())
            states[key] = after
            save_states(states)
        except Exception as e:  # noqa: BLE001 — 감시가 검수/배포를 깨면 안 된다
            logger.warning("[E2EStall] report 실패 project=%s: %s", project_id, e)

    async def clear(self, project_id: int, project_name: str) -> None:
        """이 프로젝트는 지금 막혀 있지 않다."""
        await self.report(project_id, project_name, blocked=False)


e2e_stall_monitor = E2EStallMonitor()
