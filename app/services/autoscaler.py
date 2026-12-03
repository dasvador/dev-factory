"""Queue-length autoscaling — add workers when work is waiting, drain them when it is not.

The preconditions were built one PR at a time: tickets and CI requests are claimed with a
conditional UPDATE + lease (#14, #16) so any number of workers can share the queues; the
role split (#15) keeps the singleton jobs on one instance; the LLM gateway (#21) makes the
account's rate limit a fleet fact. What was missing is the loop that turns "N things are
waiting" into "run M workers". This is it. It runs as a singleton job (scheduler / all
role), off by default: `FACTORY_AUTOSCALE=on`.

## What "queue length" means here

Not the row count. Two limits make most of a raw count unrunnable:

- **One ticket per (repository, branch) at a time** (`TicketExecutor._busy_repo_keys`).
  Ten queued tickets on one repo are ONE unit of parallel work; a second worker for them
  would sit idle. So ticket demand = tickets running + **distinct free repo keys** among
  the queued ones.
- **Slots per instance**: `max_concurrent_executors` tickets, `PIPELINE_CONCURRENCY` CI
  pipelines. Workers needed = ceil(demand / slots), for each queue; the larger wins.

And two gates on top:

- **Fleet rate-limit cooldown** (LLM gateway): workers cannot claim tickets during it, so
  queued tickets add no demand — scaling up would only add idle processes.
- **`FACTORY_LLM_MAX_INFLIGHT`**: a global cap on concurrent model calls; ticket parallelism
  beyond it is not real.
- Executor locked from the admin UI → queued tickets add no demand.

## Acting

- **Up**: `desired > live + launching` → launch up to `FACTORY_AUTOSCALE_STEP` new workers.
  A launch that has not heart-beaten within `FACTORY_AUTOSCALE_LAUNCH_TIMEOUT` (or whose
  process exited) is a failed launch: killed, recorded, and launches back off.
- **Down**: `live > desired` continuously for `FACTORY_AUTOSCALE_SCALE_DOWN_AFTER` seconds →
  drain ONE idle, managed worker (worker_registry: it stops claiming, finishes, exits).
  Never a busy one, never an operator-started one,
  never below `FACTORY_AUTOSCALE_MIN`. Then the timer starts over — one at a time, so a
  burst that returns a minute later still finds most of the fleet.

`min`/`max` count every instance that runs the queues (role `worker` or `all`), including
operator-started ones.

## The launcher

`LocalProcessProvider` starts `python -m uvicorn app.main:app` on this host with
`FACTORY_ROLE=worker`, its own `FACTORY_WORKER_ID`, a free port from `FACTORY_AUTOSCALE_PORT_BASE`
and `FACTORY_AUTOSCALE_MANAGED=1`, in its own session (it outlives a scheduler restart and is
then adopted through the registry). A container or cloud launcher replaces only `launch()`
— draining never needs the provider: a worker leaves by itself.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import socket
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import text

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]


# ------------------------------------------------------------------ config ----

def _int(e: Mapping[str, str], key: str, default: int, lo: int = 0) -> int:
    try:
        return max(lo, int(e.get(key) or default))
    except ValueError:
        return default


@dataclass(frozen=True)
class AutoscaleConfig:
    enabled: bool = False
    min_workers: int = 0
    max_workers: int = 3
    step: int = 1
    interval_seconds: int = 30
    scale_down_after_seconds: int = 300
    launch_timeout_seconds: int = 120
    launch_backoff_seconds: int = 300
    port_base: int = 8900
    port_span: int = 100

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "AutoscaleConfig":
        e = os.environ if environ is None else environ
        mn = _int(e, "FACTORY_AUTOSCALE_MIN", 0)
        return cls(
            enabled=(e.get("FACTORY_AUTOSCALE") or "off").strip().lower() in ("1", "on", "true", "yes"),
            min_workers=mn,
            max_workers=max(mn, _int(e, "FACTORY_AUTOSCALE_MAX", 3)),
            step=_int(e, "FACTORY_AUTOSCALE_STEP", 1, lo=1),
            interval_seconds=_int(e, "FACTORY_AUTOSCALE_INTERVAL", 30, lo=5),
            scale_down_after_seconds=_int(e, "FACTORY_AUTOSCALE_SCALE_DOWN_AFTER", 300),
            launch_timeout_seconds=_int(e, "FACTORY_AUTOSCALE_LAUNCH_TIMEOUT", 120, lo=10),
            launch_backoff_seconds=_int(e, "FACTORY_AUTOSCALE_LAUNCH_BACKOFF", 300),
            port_base=_int(e, "FACTORY_AUTOSCALE_PORT_BASE", 8900, lo=1024),
        )


# ------------------------------------------------------------------ demand (pure) ----

@dataclass
class QueueSnapshot:
    queued_repo_keys: List[tuple] = field(default_factory=list)   # one per REGISTERED ticket
    busy_repo_keys: set = field(default_factory=set)              # repos with a PROCESSING ticket
    processing: int = 0
    ci_active: int = 0                                            # CI requests PENDING + TESTING
    executor_locked: bool = False
    cooldown: bool = False
    max_inflight: int = 0                                         # 0 = no global cap
    ticket_slots: int = 3
    pipeline_slots: int = 2


def desired_workers(s: QueueSnapshot, cfg: AutoscaleConfig) -> Tuple[int, str]:
    """How many queue-running instances the work in `s` can actually use."""
    startable = len(set(s.queued_repo_keys) - set(s.busy_repo_keys))
    gate = ""
    if s.executor_locked:
        startable, gate = 0, "executor locked"
    elif s.cooldown:
        startable, gate = 0, "fleet rate-limit cooldown"
    ticket_parallel = s.processing + startable
    if s.max_inflight and ticket_parallel > s.max_inflight:
        ticket_parallel, gate = s.max_inflight, f"FACTORY_LLM_MAX_INFLIGHT={s.max_inflight}"
    ticket_workers = math.ceil(ticket_parallel / max(1, s.ticket_slots))
    ci_workers = math.ceil(s.ci_active / max(1, s.pipeline_slots))
    raw = max(ticket_workers, ci_workers)
    desired = min(cfg.max_workers, max(cfg.min_workers, raw))
    reason = (f"tickets: {s.processing} running + {startable} startable "
              f"({len(s.queued_repo_keys)} queued over {len(set(s.queued_repo_keys))} repo(s)) "
              f"/ {s.ticket_slots} per worker = {ticket_workers}; "
              f"ci: {s.ci_active} / {s.pipeline_slots} = {ci_workers}"
              + (f"; gate: {gate}" if gate else "")
              + (f"; clamped {raw}→{desired} [{cfg.min_workers},{cfg.max_workers}]" if desired != raw else ""))
    return desired, reason


def capacity_rows(rows: Iterable[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """Live instances that run the queues and are not leaving."""
    return [r for r in rows if r["role"] in ("worker", "all") and r["state"] == "running"]


def drain_candidate(rows: Iterable[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    """An idle, autoscaler-launched worker that can leave without taking anything with it."""
    ok = [r for r in rows
          if r["role"] == "worker" and r["state"] == "running" and r.get("managed")
          and not r.get("active_tickets") and not r.get("active_pipelines")]
    # the youngest first: the long-lived ones have warm caches
    return min(ok, key=lambda r: (r.get("uptime") or 0)) if ok else None


# ------------------------------------------------------------------ launcher ----

@dataclass
class Launch:
    worker_id: str
    pid: int
    port: int
    deadline: float
    handle: Any = None          # Popen for the local provider


class LocalProcessProvider:
    """A worker = one more uvicorn process on this host."""

    def __init__(self, cfg: AutoscaleConfig, *, python: str = sys.executable, cwd: Path = REPO_ROOT):
        self.cfg = cfg
        self.python = python
        self.cwd = cwd
        # every child we started, until it has exited AND been waited for. A drained worker
        # exits by itself; without a wait() here it stays a zombie of the scheduler
        # (measured: `<defunct>` after a clean "Finished server process").
        self.children: Dict[str, Any] = {}

    @staticmethod
    def port_free(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return True
            except OSError:
                return False

    def pick_port(self, taken: Iterable[int]) -> Optional[int]:
        taken = set(taken)
        for port in range(self.cfg.port_base, self.cfg.port_base + self.cfg.port_span):
            if port not in taken and self.port_free(port):
                return port
        return None

    def child_env(self, worker_id: str, port: int, base: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
        env = dict(os.environ if base is None else base)
        for k in ("FACTORY_AUTOSCALE",):       # a worker never runs the autoscaler
            env.pop(k, None)
        env.update({"FACTORY_ROLE": "worker", "FACTORY_WORKER_ID": worker_id, "FACTORY_PORT": str(port),
                    "FACTORY_AUTOSCALE_MANAGED": "1"})
        return env

    def argv(self, port: int) -> List[str]:
        # loopback: a worker serves no UI, and the admin API it carries is unauthenticated
        return [self.python, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)]

    def launch(self, worker_id: str, taken_ports: Iterable[int]) -> Launch:
        port = self.pick_port(taken_ports)
        if port is None:
            raise RuntimeError(f"no free port in {self.cfg.port_base}..{self.cfg.port_base + self.cfg.port_span - 1}")
        log_dir = self.cwd / "logs"
        log_dir.mkdir(exist_ok=True)
        out = open(log_dir / f"{worker_id}.log", "ab")
        try:
            proc = subprocess.Popen(self.argv(port), cwd=str(self.cwd), env=self.child_env(worker_id, port),
                                    stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    start_new_session=True)
        finally:
            out.close()
        self.children[worker_id] = proc
        return Launch(worker_id, proc.pid, port, time.monotonic() + self.cfg.launch_timeout_seconds, proc)

    def reap(self) -> List[Tuple[str, int]]:
        """Wait for children that have exited — `(worker_id, returncode)` for each."""
        done = []
        for wid, proc in list(self.children.items()):
            rc = proc.poll()          # poll() waits for an exited child: no zombie
            if rc is not None:
                self.children.pop(wid)
                done.append((wid, rc))
        return done

    @staticmethod
    def exited(launch: Launch) -> Optional[int]:
        return launch.handle.poll() if launch.handle is not None else None

    @staticmethod
    def kill(launch: Launch) -> None:
        if launch.handle is not None and launch.handle.poll() is None:
            launch.handle.kill()


# ------------------------------------------------------------------ the loop ----

async def _exec(sql: str, params: Optional[Dict[str, Any]] = None, *, commit: bool = False):
    from app.models import async_session_maker

    async with async_session_maker() as db:
        res = await db.execute(text(sql), params or {})
        if commit:
            await db.commit()
        return res


async def read_snapshot() -> QueueSnapshot:
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.core.config import settings
    from app.models import async_session_maker
    from app.models.ticket import Ticket, TicketStatus
    from app.services import llm_gateway
    from app.services.ci_worker_service import PIPELINE_CONCURRENCY
    from app.services.file_storage_service import file_storage_service
    from app.services.ticket_executor import TicketExecutor

    async with async_session_maker() as db:
        rows = (await db.execute(
            select(Ticket).options(selectinload(Ticket.project))
            .where(Ticket.status.in_([TicketStatus.REGISTERED, TicketStatus.PROCESSING]))
        )).scalars().all()
    queued = [TicketExecutor._repo_key(t) for t in rows if t.status == TicketStatus.REGISTERED]
    running = [t for t in rows if t.status == TicketStatus.PROCESSING]
    ci = (await _exec("SELECT COUNT(*) FROM ci_test_request WHERE status IN ('PENDING','TESTING')")).scalar() or 0
    cooldown = False
    if llm_gateway.gateway_enabled():
        cooldown = bool(await llm_gateway.cooldown_active())
    return QueueSnapshot(
        queued_repo_keys=queued,
        busy_repo_keys={TicketExecutor._repo_key(t) for t in running},
        processing=len(running),
        ci_active=int(ci),
        executor_locked=file_storage_service.is_locked("ticket_executor"),
        cooldown=cooldown,
        max_inflight=llm_gateway.max_inflight() if llm_gateway.gateway_enabled() else 0,
        ticket_slots=settings.max_concurrent_executors,
        pipeline_slots=PIPELINE_CONCURRENCY,
    )


async def record_event(action: str, *, worker_id: Optional[str] = None, desired: Optional[int] = None,
                       live: Optional[int] = None, reason: str = "") -> None:
    try:
        await _exec("INSERT INTO autoscale_events (created_at, action, worker_id, desired, live, reason) "
                    "VALUES (NOW(), :a, :w, :d, :l, :r)",
                    {"a": action, "w": worker_id, "d": desired, "l": live, "r": reason}, commit=True)
    except Exception as e:  # noqa: BLE001 — the record must not stop the loop
        logger.warning("[Autoscale] event write failed: %s", e)


class Autoscaler:
    def __init__(self, cfg: Optional[AutoscaleConfig] = None, provider=None, *, clock=time.monotonic):
        self.cfg = cfg or AutoscaleConfig.from_env()
        self.provider = provider or LocalProcessProvider(self.cfg)
        self.clock = clock
        self.launching: Dict[str, Launch] = {}
        self.surplus_since: Optional[float] = None
        self.backoff_until: float = 0.0
        self.last: Dict[str, Any] = {}

    async def run_once(self) -> Dict[str, Any]:
        """One observation → at most one kind of action. Never raises."""
        from app.services import worker_registry

        try:
            # with zero workers nobody else moves WAITING tickets on (ticket_executor)
            from app.models import async_session_maker
            from app.services.ticket_executor import ticket_executor
            async with async_session_maker() as db:
                await ticket_executor.unblock_waiting_tickets(db)
            snap = await read_snapshot()
            rows = await worker_registry.live_workers()
            await worker_registry.reap_stale()
        except Exception as e:  # noqa: BLE001
            logger.warning("[Autoscale] observation failed: %s", e)
            return {"action": "error", "reason": str(e)}
        return await self.decide(snap, rows)

    async def decide(self, snap: QueueSnapshot, rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        from app.services import worker_registry

        now = self.clock()
        desired, why = desired_workers(snap, self.cfg)
        await self._settle_launches(rows, desired, now)
        for wid, rc in getattr(self.provider, "reap", lambda: [])():
            logger.info("[Autoscale] %s exited (rc=%s)", wid, rc)
        live = len(capacity_rows(rows))
        pending = len(self.launching)
        # draining workers still hold work and still use the host: they count against the
        # ceiling, or a worker finishing a long ticket lets the fleet
        # grow past max
        leaving = sum(1 for r in rows if r["role"] == "worker" and r["state"] == "draining")
        headroom = self.cfg.max_workers - (live + pending + leaving)
        out: Dict[str, Any] = {"desired": desired, "live": live, "launching": pending, "draining": leaving,
                               "why": why, "action": "hold"}

        if desired > live + pending:
            self.surplus_since = None
            if now < self.backoff_until:
                out.update(action="hold", reason=f"launch backoff ({int(self.backoff_until - now)}s left)")
            elif headroom <= 0:
                out.update(action="hold", reason=f"at max {self.cfg.max_workers} counting {leaving} draining")
            else:
                n = min(self.cfg.step, desired - live - pending, headroom)
                taken = [r["port"] for r in rows if r.get("port")] + [l.port for l in self.launching.values()]
                launched = []
                for _ in range(n):
                    wid = f"auto-{uuid.uuid4().hex[:6]}"
                    try:
                        launch = self.provider.launch(wid, taken)
                    except Exception as e:  # noqa: BLE001
                        self.backoff_until = now + self.cfg.launch_backoff_seconds
                        await record_event("launch_failed", worker_id=wid, desired=desired, live=live, reason=str(e))
                        logger.warning("[Autoscale] launch failed: %s", e)
                        break
                    self.launching[wid] = launch
                    taken.append(launch.port)
                    launched.append(wid)
                    await record_event("launch", worker_id=wid, desired=desired, live=live,
                                       reason=f"port {launch.port} pid {launch.pid}; {why}")
                    logger.info("[Autoscale] launch %s (port %d, pid %d): desired %d, live %d — %s",
                                wid, launch.port, launch.pid, desired, live, why)
                out.update(action="launch" if launched else "hold", workers=launched)
        elif live > desired and not pending:
            self.surplus_since = self.surplus_since if self.surplus_since is not None else now
            waited = now - self.surplus_since
            if waited < self.cfg.scale_down_after_seconds:
                out.update(reason=f"surplus for {int(waited)}s / {self.cfg.scale_down_after_seconds}s")
            else:
                cand = drain_candidate(rows)
                if cand is None:
                    out.update(reason="surplus, but no idle autoscaler-launched worker")
                elif await worker_registry.request_drain(cand["worker_id"], f"autoscale: desired {desired}, live {live}"):
                    self.surplus_since = None
                    await record_event("drain", worker_id=cand["worker_id"], desired=desired, live=live, reason=why)
                    logger.info("[Autoscale] drain %s: desired %d, live %d — %s", cand["worker_id"], desired, live, why)
                    out.update(action="drain", workers=[cand["worker_id"]])
        else:
            self.surplus_since = None
        self.last = out
        return out

    async def _settle_launches(self, rows: Sequence[Mapping[str, Any]], desired: int, now: float) -> None:
        """A launch ends when its row appears (joined), its process exits, or it times out."""
        alive = {r["worker_id"] for r in rows}
        for wid, launch in list(self.launching.items()):
            if wid in alive:
                self.launching.pop(wid)
                logger.info("[Autoscale] %s joined the fleet", wid)
                continue
            rc = self.provider.exited(launch)
            if rc is not None or now > launch.deadline:
                self.launching.pop(wid)
                self.provider.kill(launch)
                self.backoff_until = now + self.cfg.launch_backoff_seconds
                why = f"exited rc={rc}" if rc is not None else f"no heartbeat within {self.cfg.launch_timeout_seconds}s"
                await record_event("launch_failed", worker_id=wid, desired=desired, live=len(capacity_rows(rows)),
                                   reason=f"{why}; see logs/{wid}.log")
                logger.warning("[Autoscale] launch of %s failed (%s) — backing off %ds", wid, why,
                               self.cfg.launch_backoff_seconds)


_autoscaler: Optional[Autoscaler] = None


def autoscaler() -> Autoscaler:
    global _autoscaler
    if _autoscaler is None:
        _autoscaler = Autoscaler()
    return _autoscaler


async def autoscale_tick() -> None:
    await autoscaler().run_once()
