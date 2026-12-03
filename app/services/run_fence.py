"""A ticket run may write only while it is still *the* run — the claim generation fence.

Every claim bumps `tickets.run_generation` (ticket_claim.CLAIM_SQL). A run that lost its
claim — its lease expired and the row was requeued and claimed again, here or on another
instance — keeps running until something stops it, and until now nothing stopped its
writes: it would mark its successor's row COMPLETED/FAILED, overwrite its commit hash,
push onto the branch the new run is working on (problem #3 of the restart notes).

Two fences, one rule ("only while `run_generation` is still mine"):

- **Database writes**: `install(session, …)` hooks the run's session `before_commit`.
  The hook reads the row `FOR UPDATE` and refuses the commit if the generation moved. The
  row lock is held from that read until the commit itself, so no claim can slip between
  the check and the write — every one of the run's ~20 commits is fenced without touching
  them one by one. The refusal is `RunSuperseded`, a **BaseException**: the run path has
  broad `except Exception` handlers (cache update, review, lessons) that would otherwise
  swallow it and carry on, and every later commit is refused again anyway.
- **Outside effects** (git push, the cache push, a snapshot, and the end-of-run side
  effects that use other sessions — lesson recording, source-schema tickets, the canary,
  failure mail, RCA): `still_current()` right before. Not atomic with the effect — nothing outside the database can be — but the
  window is the time of one push, and the journal records which generation intended it.

The run's identity travels in a ContextVar set by the task that runs it, so helpers deep
in the call tree (the push callback) need no new parameters.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
from dataclasses import dataclass
from typing import Any, Dict, Optional

from sqlalchemy import event, select, text

logger = logging.getLogger(__name__)


class RunSuperseded(BaseException):
    """This run's claim generation is no longer the row's. Stop; write nothing."""


@dataclass(frozen=True)
class Run:
    ticket_id: int
    generation: int


current_run: contextvars.ContextVar[Optional[Run]] = contextvars.ContextVar("factory_current_run", default=None)


def _generation_for_update(sync_session, ticket_id: int):
    from app.models.ticket import Ticket
    return sync_session.execute(
        select(Ticket.run_generation).where(Ticket.id == ticket_id).with_for_update()
    ).scalar()


def _release(sync_session) -> None:
    try:
        sync_session.connection().connection.dbapi_connection.rollback()
    except Exception as exc:  # noqa: BLE001 — the session rollback will still come
        logger.warning("[Fence] could not release the superseded run's transaction early: %s", exc)


def install(session, run: Run) -> None:
    """Fence every commit of `session` (an AsyncSession) on `run`'s generation."""

    def _before_commit(sync_session):
        live = _generation_for_update(sync_session, run.ticket_id)
        if live != run.generation:
            # Release the row NOW. The session can't be rolled back from inside its own commit
            # (SQLAlchemy: IllegalStateChangeError), and the session-level rollback only comes
            # after the run's `finally`s (a workspace rmtree can take a minute) — holding this
            # FOR UPDATE (and any autoflushed UPDATE) that long made the NEW run's lease renewal
            # and every instance's reclaim wait into `Lock wait timeout` (review, MySQL 8).
            # So end the DB transaction on the driver connection; SQLAlchemy's own rollback
            # later is then a no-op on it, and any further commit is refused the same way.
            _release(sync_session)
            raise RunSuperseded(
                f"ticket {run.ticket_id}: run generation {run.generation} superseded "
                f"(row has {live if live is not None else 'no row'})")

    ended = {"done": False, "pending": False}

    def _before_flush(sync_session, flush_context, instances):
        _journal_end_in_the_same_flush(sync_session, run, ended)

    def _after_commit(sync_session):
        if ended["pending"]:
            ended["done"], ended["pending"] = True, False

    def _after_rollback(sync_session):
        ended["pending"] = False   # the journal row went with it: write it again next time

    sync = session.sync_session
    event.listen(sync, "before_commit", _before_commit)
    event.listen(sync, "before_flush", _before_flush)
    event.listen(sync, "after_commit", _after_commit)
    event.listen(sync, "after_rollback", _after_rollback)


def _journal_end_in_the_same_flush(sync_session, run: Run, ended: dict) -> None:
    """The flush that takes the row out of PROCESSING (COMPLETED / FAILED / REGISTERED) also
    writes `run/done ended` — in the same transaction, so they commit (or roll back) together.
    Written any later (it used to be after the workspace rmtree), a self-requeued ticket could
    be claimed by another instance in between and mistaken for an interrupted run: resumed
    instead of started fresh (review). Hooked on `before_flush`, not `before_commit`: an
    explicit `flush()` or an autoflush between the status change and the commit would
    otherwise have flushed the change before anyone looked (review). Marked done only once
    that transaction commits (`after_commit`); a rollback re-arms it."""
    if ended["done"] or ended["pending"]:
        return
    from sqlalchemy import inspect as sa_inspect
    from app.models.ticket import Ticket, TicketStatus
    from app.models.ticket_run_event import TicketRunEvent
    for obj in list(sync_session.dirty):
        if not isinstance(obj, Ticket) or obj.id != run.ticket_id:
            continue
        hist = sa_inspect(obj).attrs.status.history
        if hist.has_changes() and obj.status != TicketStatus.PROCESSING:
            status = getattr(obj.status, "name", str(obj.status))
            sync_session.add(TicketRunEvent(ticket_id=run.ticket_id, generation=run.generation,
                                            kind="run", phase="done",
                                            detail={"outcome": "ended", "status": status}))
            ended["pending"] = True
            return


CHECK_RETRY_DELAYS = (1.0, 2.0, 4.0)   # a DB blip is not a takeover (review)


async def still_current(run: Optional[Run] = None, *, delays=CHECK_RETRY_DELAYS) -> bool:
    """Right before an outside effect. No run in context (a call outside a ticket run, a
    test) → True: the fence only ever narrows what a run may do.

    A failed read is retried (`delays`): one connection blip used to end a live run right
    before its push — the whole model cost paid again. Still unreadable after ~7s → False:
    a database that is down that long would refuse the run's next commit anyway, and acting
    without knowing whose turn it is is the one thing this must not do."""
    run = run or current_run.get()
    if run is None:
        return True
    from app.models.database import async_session_maker
    last_exc: Optional[Exception] = None
    for attempt in range(len(delays) + 1):
        try:
            async with async_session_maker() as db:
                live = (await db.execute(text("SELECT run_generation FROM tickets WHERE id = :id"),
                                         {"id": run.ticket_id})).scalar()
            return live == run.generation
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < len(delays):
                await asyncio.sleep(delays[attempt])
    logger.warning("[Fence] ticket %s: generation unreadable after %d tries (%s) — not acting",
                   run.ticket_id, len(delays) + 1, last_exc)
    return False


async def record(kind: str, phase: str, detail: Optional[Dict[str, Any]] = None,
                 run: Optional[Run] = None) -> None:
    """Append to the run journal (`ticket_run_events`) in its own short transaction.
    Never raises: a missing row degrades reconciliation to the remote-only judgement,
    it must not fail the ticket."""
    run = run or current_run.get()
    if run is None:
        return
    from app.models.database import async_session_maker
    from app.models.ticket_run_event import TicketRunEvent
    try:
        async with async_session_maker() as db:
            db.add(TicketRunEvent(ticket_id=run.ticket_id, generation=run.generation,
                                  kind=kind, phase=phase, detail=detail or None))
            await db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Fence] ticket %s gen %s: journal %s/%s not written (%s)",
                       run.ticket_id, run.generation, kind, phase, exc)


async def prune(run: Run) -> None:
    """A run that ended by itself makes every earlier generation's journal moot (nothing of
    them can be resumed any more) — keep only this run's rows, so the table stays bounded at
    one run per ticket. Never raises."""
    from app.models.database import async_session_maker
    try:
        async with async_session_maker() as db:
            await db.execute(text("DELETE FROM ticket_run_events WHERE ticket_id = :t AND generation < :g"),
                             {"t": run.ticket_id, "g": run.generation})
            await db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Fence] ticket %s: pruning old journal rows failed (%s)", run.ticket_id, exc)
