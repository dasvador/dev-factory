"""Who is in the fleet — every instance's heartbeat, and the drain switch.

PR #14–#16 made the queues safe to share across N instances, but the fleet had no shared
picture of itself: a claim named its owner, nothing said which owners were alive or how
busy they were. The autoscaler (autoscaler.py) needs exactly that, and needs one more
thing — a way to take a worker OUT without killing what it is running.

- **Heartbeat** (every instance, every `FACTORY_HEARTBEAT_SECONDS`, default 15s): upsert this
  process's row with its load — tickets running, CI pipelines held, local deployments
  hosted. A row whose heartbeat is older than `STALE_AFTER_SECONDS` is not alive.
- **Drain**: the autoscaler (or an operator) sets `state='draining'`. The worker reads it
  back on its next beat and stops CLAIMING (ticket queue and CI queue both check
  `is_draining()`); whatever it already holds runs to the end. When it has been draining
  for two consecutive beats and holds nothing, it SIGTERMs itself — the normal uvicorn
  shutdown, the same path as `stop.sh`.

Local deployments (`CD_MODE=local`) do NOT pin a worker: they are host services tracked in
`local_deployments` and run in their own session, so they outlive the worker that started
them, and no instance's shutdown stops them (local_deploy_service.py). Until
2026-10-03 they did pin it — a worker that had ever deployed could never be drained.

Two beats, not one: the beat that first sees `draining` may race a claim that already
passed the `is_draining()` check a moment earlier. One beat later that claim is either
visible as load or did not happen.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
from typing import Any, Dict, List, Mapping, Optional

from sqlalchemy import text

logger = logging.getLogger(__name__)

DEFAULT_HEARTBEAT_SECONDS = 15
STALE_AFTER_SECONDS = 60          # 4 missed beats
REAP_AFTER_SECONDS = 600          # stale rows are deleted after this

_state: Dict[str, Any] = {"draining": False, "draining_beats": 0, "exiting": False}


def heartbeat_seconds(environ: Optional[Mapping[str, str]] = None) -> int:
    e = os.environ if environ is None else environ
    try:
        return max(5, int(e.get("FACTORY_HEARTBEAT_SECONDS") or DEFAULT_HEARTBEAT_SECONDS))
    except ValueError:
        return DEFAULT_HEARTBEAT_SECONDS


def is_managed(environ: Optional[Mapping[str, str]] = None) -> bool:
    e = os.environ if environ is None else environ
    return (e.get("FACTORY_AUTOSCALE_MANAGED") or "").strip() == "1"


def own_port(environ: Optional[Mapping[str, str]] = None) -> Optional[int]:
    e = os.environ if environ is None else environ
    try:
        return int(e.get("FACTORY_PORT") or 0) or None
    except ValueError:
        return None


def is_draining() -> bool:
    """Read by the claim paths (ticket queue, CI queue) — in memory, refreshed by the beat,
    so the 5-second queue pump costs no extra query. Also true while a claim hold is on."""
    return bool(_state["draining"] or _hold["reason"])


# A claim hold: this process claims nothing new but does NOT leave (unlike a drain). Set while
# a merged factory PR waits for the fleet to go idle before the restart (factory_apply.py).
# In memory only — the restart it waits for clears it, and so does any other restart.
_hold: Dict[str, Optional[str]] = {"reason": None}


def hold_claims(reason: str) -> None:
    if not _hold["reason"]:
        logger.info("[Fleet] claim hold on — %s", reason)
    _hold["reason"] = reason


def release_claims() -> None:
    if _hold["reason"]:
        logger.info("[Fleet] claim hold off (was: %s)", _hold["reason"])
    _hold["reason"] = None


def claims_held() -> Optional[str]:
    return _hold["reason"]


def current_load() -> Dict[str, int]:
    """This process's load, as the heartbeat reports it."""
    from app.services.ci_worker_service import ci_worker
    from app.services.local_deploy_service import local_deploy_service
    from app.services.ticket_executor import ticket_executor

    from app.services.claude_service import claude_service

    return {
        "active_tickets": ticket_executor.get_active_executor_count(),
        "active_pipelines": len(ci_worker._processing_requests),
        "local_deploys": local_deploy_service.hosted_count(),     # informational only
        # fire-and-forget model work (failure RCA, summaries) holds no ticket or pipeline
        # but dies with the process (`claude_service.shutdown`)
        "active_llm": len(claude_service._active_processes) + len(claude_service._active_sessions),
    }


def should_exit(draining_beats: int, load: Mapping[str, int]) -> bool:
    """Pure: drained long enough AND holding nothing that would die with the process."""
    return (draining_beats >= 2 and not load.get("active_tickets") and not load.get("active_pipelines")
            and not load.get("active_llm"))


# ------------------------------------------------------------------ SQL ----

async def _exec(sql: str, params: Optional[Dict[str, Any]] = None, *, commit: bool = False):
    from app.models import async_session_maker

    async with async_session_maker() as db:
        res = await db.execute(text(sql), params or {})
        if commit:
            await db.commit()
        return res


async def register(role: str) -> None:
    """Startup: a fresh row (state running) — a restarted worker with the same id is new."""
    from app.services.ticket_claim import worker_id

    await _exec(
        "INSERT INTO worker_instances (worker_id, role, host, pid, port, managed, state, "
        "active_tickets, active_pipelines, local_deploys, started_at, last_heartbeat) "
        "VALUES (:w, :role, :host, :pid, :port, :managed, 'running', 0, 0, 0, NOW(), NOW()) "
        "ON DUPLICATE KEY UPDATE role=VALUES(role), host=VALUES(host), pid=VALUES(pid), port=VALUES(port), "
        "managed=VALUES(managed), state='running', started_at=NOW(), last_heartbeat=NOW(), "
        "drain_requested_at=NULL, drain_reason=NULL",
        {"w": worker_id(), "role": role, "host": socket.gethostname()[:128], "pid": os.getpid(),
         "port": own_port(), "managed": is_managed()},
        commit=True,
    )
    _state.update(draining=False, draining_beats=0, exiting=False)


async def unregister() -> None:
    from app.services.ticket_claim import worker_id

    try:
        await _exec("DELETE FROM worker_instances WHERE worker_id = :w", {"w": worker_id()}, commit=True)
    except Exception as e:  # noqa: BLE001 — shutdown must go on
        logger.warning("[Fleet] unregister failed: %s", e)


async def heartbeat() -> None:
    """Every instance. Writes load, reads back the drain flag, exits when drained."""
    from app.services.instance_role import instance_role
    from app.services.ticket_claim import worker_id

    if _state["exiting"]:
        return
    load = current_load()
    try:
        res = await _exec(
            "UPDATE worker_instances SET last_heartbeat=NOW(), active_tickets=:t, active_pipelines=:p, "
            "local_deploys=:d WHERE worker_id=:w",
            {"t": load["active_tickets"], "p": load["active_pipelines"], "d": load["local_deploys"],
             "w": worker_id()}, commit=True)
        if not (res.rowcount or 0):
            # row reaped while we were unreachable (DB outage longer than REAP_AFTER) — re-join
            await register(instance_role())
            return
        row = (await _exec("SELECT state FROM worker_instances WHERE worker_id=:w", {"w": worker_id()})).first()
    except Exception as e:  # noqa: BLE001 — a DB blip must not stop the queue pump
        logger.warning("[Fleet] heartbeat failed: %s", e)
        return

    draining = bool(row and row[0] == "draining")
    if draining and not _state["draining"]:
        logger.info("[Fleet] %s is draining — claiming nothing new; exits when idle", worker_id())
    _state["draining"] = draining
    _state["draining_beats"] = _state["draining_beats"] + 1 if draining else 0
    if not draining:
        return
    if should_exit(_state["draining_beats"], load):
        _state["exiting"] = True
        logger.info("[Fleet] %s drained and idle — shutting down", worker_id())
        await unregister()
        # the normal uvicorn shutdown path (lifespan cleanup), same as stop.sh's SIGTERM
        asyncio.get_running_loop().call_later(0.5, os.kill, os.getpid(), signal.SIGTERM)


async def live_workers() -> List[Dict[str, Any]]:
    """Rows with a fresh heartbeat (ages computed by the DB clock — no host skew)."""
    res = await _exec(
        "SELECT worker_id, role, host, pid, port, managed, state, active_tickets, active_pipelines, "
        "local_deploys, TIMESTAMPDIFF(SECOND, last_heartbeat, NOW()) AS age, "
        "TIMESTAMPDIFF(SECOND, started_at, NOW()) AS uptime "
        "FROM worker_instances WHERE last_heartbeat > NOW() - INTERVAL :stale SECOND",
        {"stale": STALE_AFTER_SECONDS})
    return [dict(r._mapping) for r in res]


async def all_workers() -> List[Dict[str, Any]]:
    res = await _exec(
        "SELECT worker_id, role, host, pid, port, managed, state, active_tickets, active_pipelines, "
        "local_deploys, TIMESTAMPDIFF(SECOND, last_heartbeat, NOW()) AS age, drain_reason "
        "FROM worker_instances ORDER BY worker_id")
    return [dict(r._mapping) for r in res]


async def request_drain(target: str, reason: str) -> bool:
    """Mark a worker-role instance draining. Only `worker` rows: a scheduler or `all`
    instance owns the singleton jobs and must not leave."""
    res = await _exec(
        "UPDATE worker_instances SET state='draining', drain_requested_at=NOW(), drain_reason=:r "
        "WHERE worker_id=:w AND role='worker' AND state='running'",
        {"w": target, "r": reason[:255]}, commit=True)
    return bool(res.rowcount)


async def cancel_drain(reason_prefix: str) -> int:
    """Put workers drained for `reason_prefix` back to claiming — those still alive. One that
    already exited has no row; nothing brings it back but the autoscaler or a person."""
    res = await _exec(
        "UPDATE worker_instances SET state='running', drain_requested_at=NULL, drain_reason=NULL "
        "WHERE state='draining' AND drain_reason LIKE :r",
        {"r": reason_prefix.replace("%", "") + "%"}, commit=True)
    return int(res.rowcount or 0)


async def reap_stale() -> int:
    """Delete rows that stopped beating long ago (a crashed or killed process)."""
    res = await _exec("DELETE FROM worker_instances WHERE last_heartbeat < NOW() - INTERVAL :s SECOND",
                      {"s": REAP_AFTER_SECONDS}, commit=True)
    return int(res.rowcount or 0)
