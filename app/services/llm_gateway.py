"""LLM gateway — every model call the factory makes passes here, across every instance.

Why now: PRs #14-#16 made the executor horizontally scalable (atomic claims, roles, CI
claims). That created the problem a gateway exists for. One Claude account's limit is
shared by every worker, and until now each instance discovered it alone — by failing a
ticket. With N workers, a session limit turned into "every queued ticket gets claimed,
fails as rate_limit, and waits for the hourly sweep", N times over.

What the gateway does (and does not):

1. **Ledger** — one `llm_calls` row per model call, CLI phase or SDK query: phase, ticket,
   project, model, worker, status, tokens, cost, turns, duration. The factory never had
   this; per-call cost was scattered over `ai_outputs/**/events.jsonl`.
2. **Fleet-wide rate-limit cooldown** — when any call comes back rate-limited, the
   gateway writes `cooldown_until` (the CLI's own "resets 9pm" when it says so, else
   `FACTORY_LLM_COOLDOWN_SECONDS`). Until then every instance refuses new calls *without
   spending*, and the ticket executor stops claiming. A refused call is reported in the
   CLI's own words ("You've hit your usage limit …") so the existing classification turns
   it into a non-attempt `rate_limit` failure — downstream behaviour is unchanged.
3. **Global in-flight cap** (`FACTORY_LLM_MAX_INFLIGHT`, default 0 = off) — admission counts
   `running` rows across the fleet under an advisory lock, so N instances share one budget
   of concurrent calls.

The health-check ping (`claude_health_ping`) is a **probe**: it bypasses the cooldown, and
a successful ping clears it. Without that, a reset time parsed wrongly would keep the fleet
idle until it expired; with it, recovery is detected at the next hourly ping as before.

대화하기 is routed too (v2): the streaming turn (`conversation_service.stream_turn`) wraps
its own CLI process in `call()` — it cannot go through PTYPhaseSession, which collects the
whole output before returning — and the one-shot helpers it leans on (rolling summary, RAG
relevance judge) go through `oneshot_text()`. `tests/test_llm_gateway.py` fails on any file
that spawns `claude --print` without passing here.

Fail-open by design: if the gateway's own tables are unreachable, calls proceed (with a
rate-limited warning). The gateway exists to save model capacity, never to cost it.
`FACTORY_LLM_GATEWAY=off` disables it entirely.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

# Phases that probe the account rather than spend it: they bypass the cooldown, and a
# success clears it (this is how the fleet notices the limit has reset).
PROBE_PHASES = frozenset({"claude_health_ping"})
ADMIT_LOCK_NAME = "factory_llm_admit"
LEASE_MARGIN_SECONDS = 300

_last_warning = {"at": 0.0}


def _warn_rate_limited(msg: str, *args: Any) -> None:
    now = time.monotonic()
    if now - _last_warning["at"] > 60:
        _last_warning["at"] = now
        logger.warning(msg, *args)


# ------------------------------------------------------------------ config ----

def gateway_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    e = os.environ if environ is None else environ
    return (e.get("FACTORY_LLM_GATEWAY") or "on").strip().lower() not in ("0", "off", "false", "no")


def max_inflight(environ: Optional[Mapping[str, str]] = None) -> int:
    e = os.environ if environ is None else environ
    try:
        return max(0, int(e.get("FACTORY_LLM_MAX_INFLIGHT") or 0))
    except ValueError:
        return 0


def cooldown_seconds(environ: Optional[Mapping[str, str]] = None) -> int:
    """A rate-limit cooldown when the notice names no reset time. 15 min for the subscription (its
    limits run in hours); 60 s with FACTORY_CLAUDE_AUTH=api_key (a 429 clears in seconds to minutes,
    and the CLI has already retried it). FACTORY_LLM_COOLDOWN_SECONDS overrides either."""
    from app.core.claude_auth import API_KEY_COOLDOWN_SECONDS, api_key_mode
    e = os.environ if environ is None else environ
    default = API_KEY_COOLDOWN_SECONDS if api_key_mode(e) else 900
    try:
        return max(60, int(e.get("FACTORY_LLM_COOLDOWN_SECONDS") or default))
    except ValueError:
        return default


def admit_timeout_seconds(environ: Optional[Mapping[str, str]] = None) -> int:
    e = os.environ if environ is None else environ
    try:
        return max(1, int(e.get("FACTORY_LLM_ADMIT_TIMEOUT") or 600))
    except ValueError:
        return 600


# ------------------------------------------------------------------ classification ----

def is_rate_limited(status: str, *texts: Optional[str]) -> bool:
    """Same rule the executor already applies (claude_service): the strict plan-limit regex
    on any text; the loose "rate limit" words only on a non-success result, so a work
    summary that merely mentions rate limiting is not mistaken for one.

    ⚠️ Shared by EVERY caller (executor PTY phases, SDK, chat, one-shots, crons). On the
    executor/SDK paths a failed call's text can be the model's whole work summary (an error
    reported in the completion, a patch that failed to apply), so widening this to looser
    "… limit reached" shapes turned "Daily limit reached" / "Session limit reached" in a summary
    into a FLEET cooldown (PR #35 final review). Caller-specific shapes belong to the caller:
    the guide cron adds its own only for a run the CLI envelope marked `is_error`, and passes
    the verdict through `LlmCallHandle.record(rate_limited=...)`."""
    from app.services.claude_service import _RATE_LIMIT_PATTERNS, _RATE_LIMIT_REGEX

    joined = " ".join(t for t in texts if t)
    if not joined:
        return False
    if _RATE_LIMIT_REGEX.search(joined):
        return True
    if status != "success":
        low = joined.lower()
        return any(p in low for p in _RATE_LIMIT_PATTERNS)
    return False


_WEEKDAY_RE = (r"(mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:r(?:s(?:day)?)?)?"
               r"|fri(?:day)?|sat(?:urday)?|sun(?:day)?)")
_MONTH_RE = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
             r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
# "resets 9pm", "resets Mon 9am", "resets Apr 8, 10am" — each optional part must END ON A WORD
# BOUNDARY: "resets monthly 1" is not Monday (PR #35 final review), "resets march…" not March 1.
_RESET_RE = re.compile(
    r"resets\s+(?:at\s+)?"
    r"(?:" + _WEEKDAY_RE + r"\b\.?,?\s+(?:at\s+)?)?"
    r"(?:" + _MONTH_RE + r"\b\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(?:at\s+)?)?"
    r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*(?:\(([^)]+)\))?", re.IGNORECASE,
)
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def _next_occurrence(now: datetime, hour: int, minute: int, weekday: Optional[int],
                     month_day: Optional[tuple] = None) -> datetime:
    """The next `hour:minute` after `now` — on `weekday` (0=Mon) or on `month_day` (month, day)
    when the notice names one ("resets Mon 9am" is a weekly limit: without the day it became a
    15-minute cooldown that the fleet hit again and again until Monday)."""
    if month_day:
        month, day = month_day
        for year in (now.year, now.year + 1):
            try:
                target = now.replace(year=year, month=month, day=day, hour=hour, minute=minute,
                                     second=0, microsecond=0)
            except ValueError:                 # Feb 30 & co — not a date
                return None
            if target > now:
                return target
        return None
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if weekday is None:
        return target if target > now else target + timedelta(days=1)
    target += timedelta(days=(weekday - target.weekday()) % 7)
    return target if target > now else target + timedelta(days=7)


def parse_reset_time(text: Optional[str], now: Optional[datetime] = None) -> Optional[datetime]:
    """"… limit · resets 9pm (Asia/Seoul)" → the next 21:00 in that zone, as naive local
    time (what the DB stores); "resets Mon 9am" → the next Monday 09:00. None when the text
    names no time."""
    if not text:
        return None
    m = _RESET_RE.search(text)
    if not m:
        return None
    weekday = _WEEKDAYS.index(m.group(1).lower()[:3]) if m.group(1) else None
    month_day = (_MONTHS.index(m.group(2).lower()[:3]) + 1, int(m.group(3))) if m.group(2) else None
    hour, minute, ampm, tz_name = int(m.group(4)), int(m.group(5) or 0), (m.group(6) or "").lower(), m.group(7)
    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    local_now = now or datetime.now()
    try:
        if tz_name:
            from zoneinfo import ZoneInfo

            zone = ZoneInfo(tz_name.strip())
            zoned_now = datetime.now(zone) if now is None else local_now.astimezone(zone)
            target = _next_occurrence(zoned_now, hour, minute, weekday, month_day)
            if target is None:
                return None
            return target.astimezone().replace(tzinfo=None) + timedelta(seconds=60)
    except Exception:  # noqa: BLE001 — unknown zone name: fall back to local wall clock
        pass
    target = _next_occurrence(local_now, hour, minute, weekday, month_day)
    return None if target is None else target + timedelta(seconds=60)


# ------------------------------------------------------------------ refusal ----

class GatewayRefused(Exception):
    """The gateway did not admit the call. `kind` is `cooldown` or `inflight_cap`."""

    def __init__(self, kind: str, message: str, until: Optional[datetime] = None):
        super().__init__(message)
        self.kind = kind
        self.until = until

    def as_cli_text(self) -> str:
        """The refusal in the CLI's own words, so the EXISTING classification
        (`_RATE_LIMIT_REGEX` → ClaudeRateLimitError → non-attempt `rate_limit`) handles it
        exactly like a real limit. Nothing downstream needs to know about the gateway."""
        when = self.until.strftime("%-I:%M%p").lower() if self.until else "later"
        if self.kind == "cooldown":
            return f"You've hit your usage limit · resets {when} (LLM gateway fleet cooldown: {self}) "
        return f"LLM gateway: rate limit — in-flight cap reached ({self})"


# ------------------------------------------------------------------ stores ----

class GatewayStore:
    """Where the ledger and the cooldown live. SQL in production, memory in tests."""

    async def active_cooldown(self) -> Optional[tuple]: ...          # (until, reason) or None
    async def set_cooldown(self, until: datetime, reason: str, by: str) -> None: ...
    async def clear_cooldown(self) -> None: ...
    async def count_inflight(self) -> int: ...
    async def begin(self, row: Dict[str, Any], lease_seconds: int) -> Optional[int]: ...
    async def end(self, call_id: Optional[int], fields: Dict[str, Any]) -> None: ...
    async def running_owners(self) -> List[tuple]: ...               # (id, worker_id), lease not run out
    async def expire_leases(self, call_ids: Sequence[int]) -> int: ...

    @asynccontextmanager
    async def admit_lock(self):
        yield True


class SqlGatewayStore(GatewayStore):
    """MySQL (the factory is MySQL-only). Times are compared in SQL (`NOW()`) so app/DB clock
    skew cannot open or close a cooldown early."""

    async def _exec(self, sql: str, params: Optional[Dict[str, Any]] = None, *, commit: bool = False):
        from sqlalchemy import text

        from app.models import async_session_maker

        async with async_session_maker() as db:
            result = await db.execute(text(sql), params or {})
            if commit:
                await db.commit()
            return result

    async def active_cooldown(self) -> Optional[tuple]:
        res = await self._exec(
            "SELECT cooldown_until, cooldown_reason FROM llm_gateway_state "
            "WHERE id = 1 AND cooldown_until IS NOT NULL AND cooldown_until > NOW()")
        row = res.first()
        return (row[0], row[1]) if row else None

    async def set_cooldown(self, until: datetime, reason: str, by: str) -> None:
        # keep the LATER of an existing and a new cooldown — two instances may parse
        # different reset times from different messages
        await self._exec(
            "INSERT INTO llm_gateway_state (id, cooldown_until, cooldown_reason, cooldown_set_by, cooldown_set_at) "
            "VALUES (1, :until, :reason, :by, NOW()) "
            "ON DUPLICATE KEY UPDATE "
            "cooldown_reason = IF(cooldown_until IS NULL OR cooldown_until < VALUES(cooldown_until), VALUES(cooldown_reason), cooldown_reason), "
            "cooldown_set_by = IF(cooldown_until IS NULL OR cooldown_until < VALUES(cooldown_until), VALUES(cooldown_set_by), cooldown_set_by), "
            "cooldown_set_at = IF(cooldown_until IS NULL OR cooldown_until < VALUES(cooldown_until), NOW(), cooldown_set_at), "
            "cooldown_until = GREATEST(COALESCE(cooldown_until, VALUES(cooldown_until)), VALUES(cooldown_until))",
            {"until": until, "reason": reason[:2000], "by": by}, commit=True)

    async def clear_cooldown(self) -> None:
        await self._exec("UPDATE llm_gateway_state SET cooldown_until = NULL WHERE id = 1", commit=True)

    async def count_inflight(self) -> int:
        res = await self._exec(
            "SELECT COUNT(*) FROM llm_calls WHERE status = 'running' "
            "AND (lease_expires_at IS NULL OR lease_expires_at > NOW())")
        return int(res.scalar() or 0)

    async def begin(self, row: Dict[str, Any], lease_seconds: int) -> Optional[int]:
        from sqlalchemy import text

        from app.models import async_session_maker

        async with async_session_maker() as db:
            res = await db.execute(text(
                "INSERT INTO llm_calls (channel, phase_name, ticket_id, project_id, model, worker_id, "
                "status, started_at, lease_expires_at) VALUES (:channel, :phase_name, :ticket_id, "
                ":project_id, :model, :worker_id, :status, NOW(), DATE_ADD(NOW(), INTERVAL :lease SECOND))"),
                {**row, "lease": lease_seconds})
            await db.commit()
            return int(res.lastrowid) if res.lastrowid else None

    async def end(self, call_id: Optional[int], fields: Dict[str, Any]) -> None:
        if not call_id:
            return
        cols = ", ".join(f"{k} = :{k}" for k in fields)
        await self._exec(
            f"UPDATE llm_calls SET {cols}, ended_at = NOW(), lease_expires_at = NULL WHERE id = :call_id",
            {**fields, "call_id": call_id}, commit=True)

    async def running_owners(self) -> List[tuple]:
        res = await self._exec(
            "SELECT id, worker_id FROM llm_calls WHERE status = 'running' "
            "AND (lease_expires_at IS NULL OR lease_expires_at > NOW())")
        return [(int(r[0]), r[1]) for r in res.all()]

    async def expire_leases(self, call_ids: Sequence[int]) -> int:
        ids = [int(i) for i in call_ids]
        if not ids:
            return 0
        marks = ", ".join(f":i{n}" for n in range(len(ids)))
        res = await self._exec(
            f"UPDATE llm_calls SET lease_expires_at = NOW() WHERE status = 'running' AND id IN ({marks})",
            {f"i{n}": v for n, v in enumerate(ids)}, commit=True)
        return int(res.rowcount or 0)

    @asynccontextmanager
    async def admit_lock(self):
        from app.models import async_session_maker
        from app.services.ticket_claim import claim_lock

        async with async_session_maker() as db:
            async with claim_lock(db, name=ADMIT_LOCK_NAME, timeout=5) as held:
                yield held


class MemoryGatewayStore(GatewayStore):
    """In-process store for tests — same semantics, no database."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.cooldown: Optional[tuple] = None

    async def active_cooldown(self) -> Optional[tuple]:
        if self.cooldown and self.cooldown[0] > datetime.now():
            return self.cooldown
        return None

    async def set_cooldown(self, until: datetime, reason: str, by: str) -> None:
        if not self.cooldown or self.cooldown[0] < until:
            self.cooldown = (until, reason)

    async def clear_cooldown(self) -> None:
        self.cooldown = None

    async def count_inflight(self) -> int:
        return sum(1 for c in self.calls if c["status"] == "running" and not c.get("lease_expired"))

    async def running_owners(self) -> List[tuple]:
        return [(c["id"], c.get("worker_id")) for c in self.calls
                if c["status"] == "running" and not c.get("lease_expired")]

    async def expire_leases(self, call_ids: Sequence[int]) -> int:
        n = 0
        for c in self.calls:
            if c["id"] in set(call_ids) and c["status"] == "running" and not c.get("lease_expired"):
                c["lease_expired"] = True
                n += 1
        return n

    async def begin(self, row: Dict[str, Any], lease_seconds: int) -> Optional[int]:
        self.calls.append({**row, "id": len(self.calls) + 1})
        return len(self.calls)

    async def end(self, call_id: Optional[int], fields: Dict[str, Any]) -> None:
        if call_id:
            self.calls[call_id - 1].update(fields)


_default_store: Optional[GatewayStore] = None


def default_store() -> GatewayStore:
    global _default_store
    if _default_store is None:
        _default_store = SqlGatewayStore()
    return _default_store


async def release_dead_owners(store: Optional[GatewayStore] = None) -> int:
    """Run out the lease of `running` rows whose process on THIS host is gone, so they read as
    abandoned now — not after their lease (call timeout + LEASE_MARGIN_SECONDS, 35 min for a chat
    turn). A process killed mid-call (stop.sh SIGKILLs after 25 s) never writes its row's end;
    until the lease ran out the row counted as in flight: `count_inflight` (the in-flight cap)
    and factory_apply's idle check (measured 2026-10-19: a chat turn cut by a restart left its
    row `running` with a lease 35 min out, so a merged factory PR would wait that long).
    Same owner rule as the orphan-container sweeps (`factory_verify.owner_is_gone`): only a
    `<this host>:<pid>` whose pid is gone; another host's, a live sibling's and a named
    (`FACTORY_WORKER_ID`) worker's rows are left to their lease. Never raises.

    ⚠️ A dead process's model call can outlive it in a Docker sandbox (FACTORY_SANDBOX_MODE /
    FACTORY_SANDBOX_CHAT=docker): the container runs the CLI and nothing reaped it (review,
    measured 17 s past a restart). So that process's sandbox containers are removed FIRST, and
    when that cannot be done (Docker not answering) nothing is released this round."""
    from app.services import sandbox_runner
    from app.services.factory_verify import owner_is_gone

    st = store or default_store()
    try:
        await sandbox_runner.reap_dead_owners()
    except Exception as e:  # noqa: BLE001
        logger.warning("[LLMGateway] dead-owner sweep skipped: their sandbox containers could not be "
                       "checked (%s)", e)
        return 0
    try:
        # A 64-char id may be a `worker_id()` cut short (host:pid[:64]) — its pid is then not
        # the owner's, and a live owner would read as gone (review). Leave those to the lease.
        dead = [cid for cid, owner in await st.running_owners()
                if owner and len(owner) < 64 and owner_is_gone(owner)]
        n = await st.expire_leases(dead) if dead else 0
    except Exception as e:  # noqa: BLE001 — a sweep never stops startup or the periodic job
        logger.warning("[LLMGateway] dead-owner sweep skipped: %s", e)
        return 0
    if n:
        logger.info("[LLMGateway] %d in-flight call(s) of a dead process marked abandoned", n)
    return n


# ------------------------------------------------------------------ the call ----

@dataclass
class LlmCallHandle:
    """What the caller reports back once the model answered."""

    channel: str
    phase_name: str
    started: float = field(default_factory=time.monotonic)
    recorded: bool = False
    status: str = "failed"
    fields: Dict[str, Any] = field(default_factory=dict)
    rate_limited: bool = False
    reset_hint: Optional[str] = None
    # what the trace shows (llm_trace) — separate from `record`'s text, which is rate-limit
    # EVIDENCE and is deliberately empty for a successful chat turn
    trace_input: Optional[str] = None
    trace_output: Optional[str] = None
    trace_id: Optional[str] = None
    span_id: Optional[str] = None
    timeout_seconds: int = 1800
    environ: Optional[Mapping[str, str]] = None

    def cli_env(self) -> Dict[str, str]:
        """Env for the CLI this call spawns: its own spans go under this call's span (llm_trace,
        stage 2). {} when tracing is off — merging it changes nothing.

        Also, with FACTORY_CLAUDE_AUTH=api_key, empty values for the subscription's OAuth token: every
        model call merges this env last, so it overrides a token the child would otherwise inherit
        from the factory's env (app/core/claude_auth.py)."""
        from app.core.claude_auth import subscription_blanks

        blanks = subscription_blanks()
        try:
            from app.services import llm_trace

            return {**llm_trace.cli_env(trace_id=self.trace_id, span_id=self.span_id,
                                        ttl_seconds=self.timeout_seconds + 600, environ=self.environ),
                    **blanks}
        except Exception as exc:  # noqa: BLE001 — tracing never blocks a call
            _warn_rate_limited("[LLMGateway] cli trace env failed (%s)", exc)
            return dict(blanks)

    def io(self, *, input: Optional[str] = None, output: Optional[str] = None) -> None:
        """The prompt / answer for the trace. Optional; never affects the ledger or cooldown."""
        if input is not None:
            self.trace_input = input
        if output is not None:
            self.trace_output = output

    def record(self, *, status: str, output_text: str = "", raw_output_text: str = "",
               failure_reason: Optional[str] = None, cli_result: Optional[dict] = None,
               model: Optional[str] = None, cost_usd: Optional[float] = None,
               num_turns: Optional[int] = None, rate_limited: Optional[bool] = None) -> None:
        """`rate_limited=None` (the default, every caller but one): the shared `is_rate_limited`
        decides. A caller with its OWN, narrower evidence passes the verdict — today only the
        guide cron, for a run the CLI envelope marked `is_error` (its step-failure and the
        ledger/cooldown must not be two different judgements)."""
        cli = cli_result or {}
        usage = cli.get("usage") or {}
        self.rate_limited = (is_rate_limited(status, output_text, raw_output_text, failure_reason)
                             if rate_limited is None else bool(rate_limited))
        self.reset_hint = " ".join(t for t in (output_text, raw_output_text, failure_reason) if t)[:2000]
        self.status = "rate_limited" if self.rate_limited else ("success" if status == "success" else "failed")
        cost = cost_usd if cost_usd is not None else cli.get("total_cost_usd")
        turns = num_turns if num_turns is not None else cli.get("num_turns")
        self.fields = {
            "status": self.status,
            "failure_kind": "rate_limit" if self.rate_limited else (None if self.status == "success" else status),
            "failure_reason": (failure_reason or None) and str(failure_reason)[:2000],
            "model": model,
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "cache_read_tokens": usage.get("cache_read_input_tokens"),
            "cache_write_tokens": usage.get("cache_creation_input_tokens"),
            "cost_usd": float(cost) if isinstance(cost, (int, float)) else None,
            "num_turns": int(turns) if isinstance(turns, int) else None,
        }
        self.recorded = True


def _trace(environ, channel, phase_name, ticket_id, project_id, model, worker, call_id, start_ns,
           fields, handle) -> None:
    """One span per gateway call → Langfuse, when configured (llm_trace). Never raises."""
    try:
        from app.services import llm_trace

        llm_trace.emit(environ, channel=channel, phase_name=phase_name, ticket_id=ticket_id,
                       project_id=project_id, model=model, worker_id=worker, call_id=call_id,
                       start_ns=start_ns, end_ns=time.time_ns(), fields=fields,
                       input_text=handle.trace_input, output_text=handle.trace_output,
                       trace_id=handle.trace_id, span_id=handle.span_id)
    except Exception as exc:  # noqa: BLE001
        _warn_rate_limited("[LLMGateway] trace emit failed (%s)", exc)


async def cooldown_active(*, store: Optional[GatewayStore] = None,
                          environ: Optional[Mapping[str, str]] = None) -> Optional[tuple]:
    """`(until, reason)` while the fleet is cooling down, else None. Fail-open."""
    if not gateway_enabled(environ):
        return None
    try:
        return await (store or default_store()).active_cooldown()
    except Exception as exc:  # noqa: BLE001
        _warn_rate_limited("[LLMGateway] cooldown read failed (%s) — proceeding without it", exc)
        return None


@asynccontextmanager
async def call(*, channel: str, phase_name: str, ticket_id: Optional[int] = None,
               project_id: Optional[int] = None, model: Optional[str] = None,
               timeout_seconds: int = 1800, store: Optional[GatewayStore] = None,
               environ: Optional[Mapping[str, str]] = None,
               admit_timeout: Optional[int] = None,
               own_cooldown: bool = False):
    """Admit one model call, yield a handle, write the ledger row, act on a rate limit.

    `own_cooldown`: a provider other than Claude (Codex — codex_phase.py) neither waits for the
    shared cooldown nor sets it: Claude's plan limit must not stop a Codex ticket (that is the
    point of sending it to Codex), and a Codex limit must not stop Claude. The caller keeps its own.

    Raises `GatewayRefused` BEFORE the model is touched when the fleet is cooling down or the
    in-flight cap is full past `admit_timeout` (default `FACTORY_LLM_ADMIT_TIMEOUT`). An
    interactive caller passes a short one: a chat turn cannot sit silently in the queue for
    ten minutes behind tickets — the proxy cuts an idle SSE connection at ~60s.
    """
    handle = LlmCallHandle(channel=channel, phase_name=phase_name,
                           timeout_seconds=int(timeout_seconds), environ=environ)
    if not gateway_enabled(environ):
        yield handle
        return
    try:
        from app.services import llm_trace

        handle.trace_id, handle.span_id = llm_trace.new_ids(ticket_id, environ)
    except Exception:  # noqa: BLE001
        pass
    start_ns = time.time_ns()

    st = store or default_store()
    probe = phase_name in PROBE_PHASES
    from app.services.ticket_claim import worker_id

    me = worker_id(environ)
    row = {"channel": channel, "phase_name": phase_name[:80], "ticket_id": ticket_id,
           "project_id": project_id, "model": model, "worker_id": me, "status": "running"}

    # 1) the fleet-wide cooldown — refuse without spending
    if not probe and not own_cooldown:
        cooling = await cooldown_active(store=st, environ=environ)
        if cooling:
            until, reason = cooling
            try:
                cid = await st.begin({**row, "status": "refused"}, 0)
                await st.end(cid, {"status": "refused", "failure_kind": "rate_limit",
                                   "failure_reason": f"fleet cooldown until {until}"})
            except Exception:  # noqa: BLE001
                pass
            _trace(environ, channel, phase_name, ticket_id, project_id, model, me, None, start_ns,
                   {"status": "refused", "failure_kind": "rate_limit",
                    "failure_reason": f"fleet cooldown until {until}", "duration_ms": 0}, handle)
            raise GatewayRefused("cooldown", f"cooling down until {until} ({(reason or '')[:120]})", until)

    # 2) the global in-flight cap — count + insert under one advisory lock
    cap = max_inflight(environ)
    call_id: Optional[int] = None
    lease = int(timeout_seconds) + LEASE_MARGIN_SECONDS
    try:
        if cap > 0 and not probe:
            deadline = time.monotonic() + (admit_timeout if admit_timeout is not None
                                           else admit_timeout_seconds(environ))
            while True:
                async with st.admit_lock() as held:
                    if held and await st.count_inflight() < cap:
                        call_id = await st.begin(row, lease)
                        break
                if time.monotonic() >= deadline:
                    raise GatewayRefused("inflight_cap", f"{cap} call(s) already in flight across the fleet")
                await asyncio.sleep(2)
        else:
            call_id = await st.begin(row, lease)
    except GatewayRefused:
        raise
    except Exception as exc:  # noqa: BLE001 — fail open: the ledger is not worth a model call
        _warn_rate_limited("[LLMGateway] admission bookkeeping failed (%s) — proceeding unrecorded", exc)
        call_id = None

    start_ns = time.time_ns()                     # the span starts when the call does, not the queue
    handle.started = time.monotonic()             # …and so does duration_ms (ledger + span)
    try:
        yield handle
    finally:
        fields = dict(handle.fields) if handle.recorded else {
            "status": "failed", "failure_kind": "no_result", "failure_reason": "call ended without a recorded result"}
        fields["duration_ms"] = int((time.monotonic() - handle.started) * 1000)
        # the trace span: queued for a background thread, never awaited (llm_trace)
        _trace(environ, channel, phase_name, ticket_id, project_id, model, me, call_id, start_ns,
               fields, handle)

        async def _close() -> None:
            try:
                await st.end(call_id, fields)
                if handle.rate_limited and not own_cooldown:
                    until = parse_reset_time(handle.reset_hint) or (datetime.now() + timedelta(seconds=cooldown_seconds(environ)))
                    await st.set_cooldown(until, (handle.reset_hint or "rate limited")[:500], me)
                    logger.warning("[LLMGateway] rate limit seen by %s on %s — fleet cooldown until %s",
                                   me, phase_name, until)
                elif probe and handle.status == "success":
                    await st.clear_cooldown()
            except Exception as exc:  # noqa: BLE001
                _warn_rate_limited("[LLMGateway] ledger write failed (%s)", exc)

        # ⚠️ Shielded: a streaming caller (대화하기) is cancelled when the browser goes away,
        # and Starlette cancels through an anyio cancel scope — which re-cancels EVERY await
        # until the scope exits. An unshielded `await st.end()` there never ran, and the row
        # stayed `running` for the whole lease (timeout + 5 min), holding an in-flight slot.
        # The task finishes on its own even when our await is cancelled.
        await asyncio.shield(asyncio.ensure_future(_close()))


# ------------------------------------------------------------------ one-shot text calls ----

async def oneshot_text(prompt: str, *, phase_name: str, model: str = "haiku",
                       project_id: Optional[int] = None, ticket_id: Optional[int] = None, timeout: int = 120,
                       admit_timeout: Optional[int] = 30,
                       extra_args: Sequence[str] = ()) -> Optional[str]:
    """`claude --print` once, prompt in / text out, through the gateway. The model's text, or
    None when the call was refused, failed, timed out or could not start — callers already fall back on None
    (the chat summary keeps the old one, the RAG judge keeps every source).

    Runs at `prompt_only_cwd()`: with no cwd it inherited the factory's own, the repo root,
    and paid its `CLAUDE.md` as ancestor memory on every call.
    """
    import json

    from app.core.workspace_paths import prompt_only_cwd

    try:
        async with call(channel="cli", phase_name=phase_name, project_id=project_id, ticket_id=ticket_id,
                        model=model, timeout_seconds=timeout, admit_timeout=admit_timeout) as gw:
            gw.io(input=prompt)
            from app.services.llm_trace import strip_trace_env

            child_env = {**strip_trace_env(dict(os.environ)), **gw.cli_env()}
            try:
                proc = await asyncio.create_subprocess_exec(
                    "claude", "--print", "--model", model, "--output-format", "json", *extra_args,
                    cwd=prompt_only_cwd(), env=child_env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except Exception as exc:  # noqa: BLE001 — no CLI: the caller's fallback, not a crash
                gw.record(status="failed", failure_reason=f"spawn failed: {exc}", model=model)
                return None
            try:
                out, err = await asyncio.wait_for(proc.communicate(prompt.encode("utf-8")), timeout=timeout)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                gw.record(status="timeout", failure_reason=f"no answer within {timeout}s", model=model)
                return None
            except asyncio.CancelledError:
                # a cancelled caller (shutdown drain, a superseded background task) must not leave
                # the CLI running as an orphan that still spends on the account
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                raise
            raw = out.decode("utf-8", "replace").strip()
            stderr = err.decode("utf-8", "replace").strip()
            gw.io(output=raw or stderr)
            try:
                result = json.loads(raw)
            except ValueError:
                result = None
            # ⚠️ A successful answer's TEXT is never rate-limit evidence: a summary of a
            # conversation about plan limits quotes "5-hour limit", and reading that as a
            # limit put the whole fleet into cooldown (review repro). Only a failed call's
            # text and stderr are.
            if not isinstance(result, dict):
                # not the JSON envelope — keep the old behaviour (plain stdout is the answer)
                ok = proc.returncode == 0 and bool(raw)
                gw.record(status="success" if ok else "failed", output_text="" if ok else raw,
                          raw_output_text="" if ok else stderr,
                          failure_reason=None if ok else (stderr or f"exit {proc.returncode}")[:2000], model=model)
                return raw if ok else None
            text = str(result.get("result") or "").strip()
            gw.io(output=text or stderr)
            ok = proc.returncode == 0 and not result.get("is_error") and bool(text)
            gw.record(status="success" if ok else "failed", output_text="" if ok else text,
                      raw_output_text="" if ok else stderr,
                      failure_reason=None if ok else (text or stderr or f"exit {proc.returncode}")[:2000],
                      cli_result=result, model=model)
            return text if ok else None
    except GatewayRefused as refused:
        logger.info("[LLMGateway] %s refused (%s)", phase_name, refused)
        return None
