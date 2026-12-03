"""Claude CLI login watch — the hourly health ping, with `auth` told apart from everything else.

Why: from 2026-10-31 10:01 to 11-03 19:01 the account's OAuth session was expired. The hourly
ping failed 28 times and only wrote a WARNING (`scheduler._claude_health_check_and_recover`);
nobody was told for 3½ days, and queued tickets kept being claimed into a CLI that could not
log in. A rate limit fixes itself (gateway cooldown + the hourly FAILED sweep). An expired
login never does — a human has to log in again, so a human has to be told.

On an `auth` ping:
1. The fleet-wide LLM gateway cooldown is set with the reason `auth: …`. Every instance stops
   claiming tickets and refuses model calls without spending — the same path a rate limit
   takes (`llm_gateway`, `ticket_executor`). The ping is a probe: it bypasses the cooldown, and
   a successful ping clears it, so recovery is noticed at the first ping after the re-login
   (or at once via `DELETE /api/admin/llm-gateway/cooldown`).
   ⚠️ The pause is LONG (`AUTH_PAUSE`, renewed by every auth ping) — only a good ping or a
   human ends it. A pause sized to "the next hourly ping" ran out on its own: the hourly job
   is skipped while the Mac sleeps (18 of 24 runs missed on 10-31), so replaying the real
   outage gave 9 "login lost" alerts, 8 false "restored" posts on Slack and the fleet claiming
   into the broken CLI between them (review repro). Its only job is to outlive a missed ping.
2. An alert goes out ONCE, on the transition. The state is the cooldown itself — an `auth:`
   cooldown still active when the ping runs means it was already announced, which survives
   restarts and is shared by every instance — plus a process-local flag for when the
   cooldown cannot carry it: the gateway is off (`FACTORY_LLM_GATEWAY=off`, nothing pauses
   then, and the alert says so), or a longer rate-limit cooldown keeps its own reason
   (`set_cooldown` keeps the later of two). Recovery is announced once, the same way.

Telegram here (`telegram_alert_service`); the Slack bot (`scripts/slack_bot.py`) polls
`GET /api/admin/llm-gateway/cooldown` and announces the same `auth:` cooldown in its channels
(so it is silent in the two cases the cooldown cannot carry the state).
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

AUTH_REASON_PREFIX = "auth:"
AUTH_PAUSE = timedelta(hours=24)
_TOKENISH = re.compile(r"[A-Za-z0-9_\-]{24,}")   # never echo anything token-shaped into a chat
_announced = {"auth": False}                      # see 2. above — the cooldown is the main state


def is_auth_cooldown(cooling: Optional[tuple]) -> bool:
    return bool(cooling) and (cooling[1] or "").startswith(AUTH_REASON_PREFIX)


def redact(text: str, limit: int = 300) -> str:
    return _TOKENISH.sub("…", " ".join((text or "").split()))[:limit]


def auth_lost_message(detail: str, paused: bool = True) -> str:
    effect = ("다시 로그인할 때까지 모든 인스턴스가 티켓 선점과 모델 호출을 멈춥니다." if paused else
              "LLM 게이트웨이가 꺼져 있어(FACTORY_LLM_GATEWAY=off) 티켓 선점은 멈추지 않습니다.")
    tail = ("다시 로그인하면 다음 헬스체크(매시 1분)에 자동으로 풀립니다. 바로 풀려면 "
            "DELETE /api/admin/llm-gateway/cooldown" if paused else "다시 로그인해 주세요.")
    return (f"🔐 Claude CLI 로그인이 만료됐습니다 — {effect}\n"
            f"오류: {redact(detail) or '알 수 없음'}\n{tail}")


AUTH_RESTORED_MESSAGE = "✅ Claude CLI 로그인이 복구됐습니다 — 티켓 선점과 모델 호출을 다시 시작합니다."


async def check(ping: Callable[[], Awaitable], *, store=None,
                send: Optional[Callable[[str], Awaitable]] = None,
                by: Optional[str] = None, now: Optional[datetime] = None):
    """Run the ping, act on an `auth` result or a recovery from one, return the ping result.
    Never raises past the ping itself: the bookkeeping is fail-open like the gateway's, and
    the alert does not depend on the cooldown write succeeding."""
    from app.services import llm_gateway

    st = store or llm_gateway.default_store()
    paused = llm_gateway.gateway_enabled()
    before = await llm_gateway.cooldown_active(store=st)     # read BEFORE: a good probe clears it
    was_lost = is_auth_cooldown(before) or _announced["auth"]
    res = await ping()
    if res.kind == "auth":
        logger.error("[HEALTH] Claude CLI login is gone (%s)", redact(res.detail))
        if paused:
            try:
                if by is None:
                    from app.services.ticket_claim import worker_id
                    by = worker_id()
                until = (now or datetime.now()) + AUTH_PAUSE
                await st.set_cooldown(until, f"{AUTH_REASON_PREFIX} {redact(res.detail)}"[:500], by)
            except Exception as e:  # noqa: BLE001 — still tell the human
                logger.warning("[HEALTH] could not pause the fleet for the lost login: %s", e)
        if not was_lost:
            await _send(send, auth_lost_message(res.detail, paused))
        _announced["auth"] = True
    elif res.ok and was_lost:
        if is_auth_cooldown(before):
            try:
                await st.clear_cooldown()                     # the probe did it too; idempotent
            except Exception as e:  # noqa: BLE001
                logger.warning("[HEALTH] could not clear the login pause: %s", e)
        logger.info("[HEALTH] Claude CLI login restored")
        await _send(send, AUTH_RESTORED_MESSAGE)
        _announced["auth"] = False
    return res


async def _send(send, text: str) -> None:
    if send is None:
        from app.services.telegram_alert_service import telegram_alert_service
        send = telegram_alert_service.send
    try:
        await send(text)
    except Exception as e:  # noqa: BLE001
        logger.warning("[HEALTH] login alert not sent: %s", e)
