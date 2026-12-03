"""Atomic ticket claiming — what has to be true before a second executor instance exists.

Today's selection loop reads `REGISTERED` rows, decides, then writes `PROCESSING`:

    SELECT … WHERE status='REGISTERED'      ← instance A and instance B both see #123
    ticket.status = PROCESSING; commit      ← both write it, both run it

One process is safe because `_process_pending_lock` plus `_processing_ticket_ids`
serialise the decision inside that process. **Two processes are not**: the same ticket
runs twice, against the same branch, and the loser's 30-minute run is discarded at push
(the #3105/#3111 shape, except now it is the same ticket fighting itself).

Three pieces make the claim safe to run from N instances:

1. **A conditional UPDATE is the claim.** `WHERE id=… AND status='REGISTERED'` — the
   database decides, and `rowcount` says whether we won. Losing is normal, not an error.
2. **A short advisory lock around the decision.** Repo serialisation ("one ticket per
   (repo, branch)") is a judgement across *several* rows, so it cannot live in one row's
   WHERE clause. `GET_LOCK` holds only for the milliseconds of choosing — not for the
   ticket's run — so throughput is unaffected while two instances never choose at once.
3. **A lease, because a claim must expire.** A worker that dies mid-ticket would otherwise
   hold `PROCESSING` forever: restart recovery cannot help (the OTHER instances are still
   running, and resetting their live tickets would be the same bug from the other side).
   The owner renews `lease_expires_at` while it works; an expired lease is requeued.

Nothing here changes single-instance behaviour: one process claims, wins every time, and
renews its own leases.
"""
from __future__ import annotations

import logging
import os
import socket
from contextlib import asynccontextmanager
from typing import Any, Mapping, Optional

from sqlalchemy import text

logger = logging.getLogger(__name__)

DEFAULT_LEASE_SECONDS = 300      # ai_timeout is 1800s, so the owner renews ~5× per ticket
MIN_LEASE_SECONDS = 60
CLAIM_LOCK_NAME = "factory_ticket_claim"

# ENUM columns store the member NAME in upper case (see database.py `_ENUM_MIGRATIONS`),
# so these literals — not the lower-case `.value` — are what the rows contain.
CLAIM_SQL = (
    "UPDATE tickets SET status = 'PROCESSING', executor_owner = :owner, "
    "lease_expires_at = DATE_ADD(NOW(), INTERVAL :lease SECOND), claimed_at = NOW(), "
    # a new run: what the previous run pushed or finished says nothing about this one —
    # a stale hash would let recovery COMPLETE this run unasked (push_probe)
    "commit_hash = NULL, commit_url = NULL, model_finished_at = NULL, "
    # the fence (run_fence): a run may write the row only while this is still its number
    "run_generation = run_generation + 1, "
    "updated_time = NOW() "
    "WHERE id = :ticket_id AND status = 'REGISTERED'"
)
RENEW_SQL = (
    "UPDATE tickets SET lease_expires_at = DATE_ADD(NOW(), INTERVAL :lease SECOND) "
    "WHERE id = :ticket_id AND status = 'PROCESSING' AND executor_owner = :owner "
    "AND run_generation = :generation"
)
CLAIMED_GENERATION_SQL = "SELECT run_generation FROM tickets WHERE id = :ticket_id"
# An abandoned ticket with no recorded push. "No recorded push" is not "never pushed" —
# the model may have pushed by itself, or we died between push and recording it — so each
# one is asked of the remote first (`push_probe`), **outside any transaction** and outside
# the selection tick (`resolve_abandoned`). This read takes no locks.
ABANDONED_UNPUSHED_SQL = (
    "SELECT t.id, t.project_id, UNIX_TIMESTAMP(t.claimed_at), "
    "TIMESTAMPDIFF(SECOND, t.claimed_at, NOW()), UNIX_TIMESTAMP(t.model_finished_at), "
    # a branch-flow ticket pushes its work branch once recorded (ticket_branch.py); before its
    # first successful push it has none, and nothing of it is on the base branch either
    "p.repository_url, COALESCE(t.work_branch, p.repository_branch), "
    # the exact commit THIS run (generation) was about to push, from its journal
    "(SELECT JSON_UNQUOTE(JSON_EXTRACT(e.detail, '$.sha')) FROM ticket_run_events e "
    " WHERE e.ticket_id = t.id AND e.generation = t.run_generation "
    " AND e.kind = 'push' AND e.phase = 'intent' ORDER BY e.id DESC LIMIT 1) "
    "FROM tickets t LEFT JOIN projects p ON p.id = t.project_id "
    "WHERE t.status = 'PROCESSING' AND t.commit_hash IS NULL "
    "AND t.lease_expires_at IS NOT NULL AND t.lease_expires_at < NOW()"
)
_ABANDONED_ROW = (
    "WHERE id = :ticket_id AND status = 'PROCESSING' AND commit_hash IS NULL "
    "AND lease_expires_at IS NOT NULL AND lease_expires_at < NOW()"
)
# … absent on the remote: back to the queue …
RECLAIM_SQL = (
    "UPDATE tickets SET status = 'REGISTERED', executor_owner = NULL, lease_expires_at = NULL, "
    "updated_time = NOW() " + _ABANDONED_ROW
)
# … found, and the model had finished: that commit is the run's result …
FINISH_PUSHED_SQL = (
    "UPDATE tickets SET status = 'COMPLETED', commit_hash = :commit, executor_owner = NULL, "
    "lease_expires_at = NULL, updated_time = NOW() " + _ABANDONED_ROW
)
# … found, but the model had NOT finished: it pushed mid-run and the run died, maybe
# halfway. Neither re-run (duplicate) nor COMPLETED (half a change frozen as done) — a
# person looks; `push_probe.SELF_PUSHED_KIND` is excluded from the hourly re-register.
# Keeping the hash is safe: a re-register's next claim clears it (CLAIM_SQL).
FAIL_SELF_PUSHED_SQL = (
    "UPDATE tickets SET status = 'FAILED', commit_hash = :commit, failure_kind = :kind, "
    "failure_reason = :reason, executor_owner = NULL, lease_expires_at = NULL, "
    "updated_time = NOW() " + _ABANDONED_ROW
)
SELF_PUSHED_REASON = (
    "⚠️ 실행이 중간에 끊겼는데, 모델이 실행 도중 직접 push 한 커밋({commit})이 원격에 있습니다. "
    "끝까지 작업했는지 알 수 없어 다시 실행하지도(중복 커밋), 완료로 처리하지도 않았습니다. "
    "커밋을 확인한 뒤 완료로 바꾸거나 재등록하세요."
)
JOURNAL_RECONCILED_SQL = (
    "INSERT INTO ticket_run_events (ticket_id, generation, kind, phase, detail, created_at) "
    "SELECT id, run_generation, 'run', 'done', JSON_OBJECT('outcome', 'reconciled', 'status', :status), NOW() "
    "FROM tickets WHERE id = :ticket_id"
)
# … the remote could not say: hold it (still PROCESSING) and ask again when this expires.
HOLD_SQL = (
    "UPDATE tickets SET lease_expires_at = DATE_ADD(NOW(), INTERVAL :hold SECOND) "
    + _ABANDONED_ROW
)
# Restart recovery does not probe inline (a slow remote would stall startup): it expires
# the row's lease so the first tick's reclaim hands it to `resolve_abandoned`.
# `claimed_at = :claimed_at`: the very claim we read — if another instance re-claimed the row
# in between, its live lease is not ours to expire.
EXPIRE_FOR_PROBE_SQL = (
    "UPDATE tickets SET lease_expires_at = DATE_SUB(NOW(), INTERVAL 1 SECOND) "
    "WHERE id = :ticket_id AND status = 'PROCESSING' AND commit_hash IS NULL "
    "AND claimed_at = :claimed_at"
)
_OUR_LIVE_ROW = "WHERE id = :ticket_id AND status = 'PROCESSING' AND executor_owner = :owner"
MODEL_FINISHED_SQL = "UPDATE tickets SET model_finished_at = NOW() " + _OUR_LIVE_ROW
MODEL_RUNNING_SQL = "UPDATE tickets SET model_finished_at = NULL " + _OUR_LIVE_ROW
# … and one that already pushed is finished, not re-run (re-running duplicates its commit —
# the rule `recover_stuck_tickets` applies on restart). Expired claims whose push IS recorded
# are read without locking, then each is completed by
# primary key and journaled as ended (a later re-register must start fresh, not "resume" a run
# finished by reconciliation — ticket_resume). Not one bulk UPDATE/INSERT…SELECT: `tickets` has
# no index led by status, so a statement-wide WHERE scans and locks every row, and two
# instances' ticks then deadlocked each other (review, MySQL 8: 31 × 1213 in 8 s).
ABANDONED_PUSHED_SQL = (
    "SELECT id FROM tickets WHERE status = 'PROCESSING' AND commit_hash IS NOT NULL "
    "AND lease_expires_at IS NOT NULL AND lease_expires_at < NOW()"
)
COMPLETE_ONE_ABANDONED_SQL = (
    "UPDATE tickets SET status = 'COMPLETED', executor_owner = NULL, lease_expires_at = NULL, "
    "updated_time = NOW() "
    "WHERE id = :ticket_id AND status = 'PROCESSING' AND commit_hash IS NOT NULL "
    "AND lease_expires_at IS NOT NULL AND lease_expires_at < NOW()"
)


def worker_id(environ: Optional[Mapping[str, str]] = None) -> str:
    """Who holds a claim. `FACTORY_WORKER_ID` when the fleet names its workers (a pod name,
    an instance id); otherwise host:pid, which is unique enough to tell two local
    processes apart."""
    e = os.environ if environ is None else environ
    explicit = (e.get("FACTORY_WORKER_ID") or "").strip()
    if explicit:
        return explicit[:64]
    return f"{socket.gethostname()}:{os.getpid()}"[:64]


def lease_seconds(environ: Optional[Mapping[str, str]] = None) -> int:
    e = os.environ if environ is None else environ
    try:
        raw = int(e.get("FACTORY_TICKET_LEASE_SECONDS") or DEFAULT_LEASE_SECONDS)
    except ValueError:
        return DEFAULT_LEASE_SECONDS
    return max(MIN_LEASE_SECONDS, raw)


def renew_interval_seconds(environ: Optional[Mapping[str, str]] = None) -> float:
    """Renew well before expiry — a missed renewal must not hand a live ticket away."""
    return max(20.0, lease_seconds(environ) / 3.0)


def _rowcount(result: Any) -> int:
    try:
        return int(result.rowcount or 0)
    except (AttributeError, TypeError, ValueError):
        return 0


async def claim_ticket(db, ticket_id: int, *, owner: Optional[str] = None,
                       lease: Optional[int] = None) -> int:
    """Try to take this ticket. Returns this run's **generation** (≥ 1, truthy) when it is
    ours and now `PROCESSING`, 0 otherwise.

    0 means somebody else claimed it (or it left `REGISTERED` — canceled, deleted,
    blocked) between our SELECT and this UPDATE. That is an ordinary outcome: skip it.
    The generation is read in the same transaction as the UPDATE (its row lock still
    held), so it is the number this claim wrote.
    """
    result = await db.execute(text(CLAIM_SQL), {
        "owner": owner or worker_id(),
        "lease": lease or lease_seconds(),
        "ticket_id": ticket_id,
    })
    generation = 0
    if _rowcount(result) == 1:
        got = (await db.execute(text(CLAIMED_GENERATION_SQL), {"ticket_id": ticket_id})).scalar()
        try:
            generation = int(got) if got is not None else 0
        except (TypeError, ValueError):
            generation = 0
        generation = generation or 1   # a won claim is always truthy, even on a double without the column
    await db.commit()
    return generation


async def renew_lease(db, ticket_id: int, *, owner: Optional[str] = None,
                      lease: Optional[int] = None, generation: int) -> bool:
    """Extend our claim. False = this run no longer owns the row (reclaimed and claimed
    again, canceled, finished) — the caller stops the run (ticket_executor)."""
    result = await db.execute(text(RENEW_SQL), {
        "lease": lease or lease_seconds(),
        "ticket_id": ticket_id,
        "owner": owner or worker_id(),
        "generation": generation,
    })
    held = _rowcount(result) == 1
    await db.commit()
    return held


async def reclaim_expired_leases(db) -> dict:
    """Finish expired claims that already pushed; list the ones that did not.

    `{completed, candidates}` — candidates are `push_probe.Candidate`s for
    `resolve_abandoned`, which the caller runs **in the background**: deciding them means a
    `git fetch` each, and neither the selection tick nor a database transaction may wait
    on a remote.

    This is what replaces "restart resets every PROCESSING row" once more than one
    instance exists — the only safe signal that a claim is dead is its own expiry.
    """
    from app.services.push_probe import Candidate

    completed = 0
    for (ticket_id,) in (await db.execute(text(ABANDONED_PUSHED_SQL))).fetchall():
        if _rowcount(await db.execute(text(COMPLETE_ONE_ABANDONED_SQL), {"ticket_id": ticket_id})):
            completed += 1
            await db.execute(text(JOURNAL_RECONCILED_SQL), {"ticket_id": ticket_id, "status": "COMPLETED"})
    rows = (await db.execute(text(ABANDONED_UNPUSHED_SQL))).fetchall()
    await db.commit()   # end the transaction (the UPDATE's row locks) before anything slow
    if completed:
        logger.warning("[Claim] expired leases: %d marked completed (already pushed)", completed)
    candidates = [
        Candidate(ticket_id=int(r[0]), project_id=r[1],
                  claimed_epoch=float(r[2]) if r[2] is not None else None,
                  age_seconds=int(r[3]) if r[3] is not None else None,
                  model_finished_epoch=float(r[4]) if r[4] is not None else None,
                  repo_url=r[5], branch=r[6],
                  push_intent_sha=(r[7] if len(r) > 7 else None) or None)
        for r in rows
    ]
    return {"completed": completed, "candidates": candidates}


async def resolve_abandoned(candidates, *, session_maker, probe_fn=None) -> dict:
    """Ask the remote about each candidate, then apply the answer in its own short
    transaction. Every UPDATE re-checks the abandoned row (`_ABANDONED_ROW`): an owner
    that came back, a cancel, or another instance's resolver in the meantime → 0 rows."""
    from app.services import push_probe

    counts = {"requeued": 0, "completed": 0, "held": 0, "failed": 0}
    for c in candidates:
        verdict = await push_probe.verdict_for(c, probe_fn=probe_fn)   # no transaction open
        action = push_probe.action_for(c, verdict)
        if action == push_probe.FINISH:
            sql, params, key = FINISH_PUSHED_SQL, {"commit": verdict.commit}, "completed"
        elif action == push_probe.FAIL_SELF_PUSHED:
            sql, key = FAIL_SELF_PUSHED_SQL, "failed"
            params = {"commit": verdict.commit, "kind": push_probe.SELF_PUSHED_KIND,
                      "reason": SELF_PUSHED_REASON.format(commit=verdict.commit[:8])}
        elif action == push_probe.HOLD:
            sql, params, key = HOLD_SQL, {"hold": push_probe.HOLD_SECONDS}, "held"
        else:
            sql, params, key = RECLAIM_SQL, {}, "requeued"
        async with session_maker() as db:
            n = _rowcount(await db.execute(text(sql), {"ticket_id": c.ticket_id, **params}))
            if n and action in (push_probe.FINISH, push_probe.FAIL_SELF_PUSHED):
                # finished by reconciliation: a later re-register starts fresh (ticket_resume)
                await db.execute(text(JOURNAL_RECONCILED_SQL), {
                    "ticket_id": c.ticket_id,
                    "status": "COMPLETED" if action == push_probe.FINISH else "FAILED"})
            await db.commit()
        counts[key] += n
        if n and action != push_probe.REQUEUE:
            logger.warning("[Claim] ticket %s: no recorded push — %s (%s%s)", c.ticket_id, action,
                           verdict.detail, f", {verdict.commit[:8]}" if verdict.commit else "")
    if any(counts.values()):
        logger.warning("[Claim] abandoned without a recorded push: %d requeued, %d completed "
                       "(found on the remote), %d failed (model pushed mid-run), %d held "
                       "(remote unknown)", counts["requeued"], counts["completed"],
                       counts["failed"], counts["held"])
    return counts


LIVE_CLAIMS_SQL = (
    "SELECT id FROM tickets WHERE status = 'PROCESSING' "
    "AND lease_expires_at IS NOT NULL AND lease_expires_at > NOW()"
)


async def live_claimed_ticket_ids(db) -> set:
    """Tickets some instance is holding right now.

    Startup housekeeping used to assume "I am the only process on this machine": it
    deleted every ticket workspace it found. With two instances on one host that deletes
    a RUNNING ticket's clone out from under its `git`/`npm` (the #2688 half-deleted-tree
    shape, now caused by a sibling rather than by shutdown). A live lease is the signal
    for "someone is working in there".
    """
    try:
        rows = (await db.execute(text(LIVE_CLAIMS_SQL))).fetchall()
    except Exception as exc:  # noqa: BLE001 — housekeeping must not block startup
        logger.warning("[Claim] could not read live claims (%s) — skipping none", exc)
        return set()
    return {int(r[0]) for r in rows}


def _lock_engine(db):
    """The engine behind a session — the lock needs its OWN connection (see claim_lock)."""
    bind = getattr(db, "bind", None)
    return bind if hasattr(bind, "connect") else None


@asynccontextmanager
async def claim_lock(db, *, name: str = CLAIM_LOCK_NAME, timeout: int = 0):
    """Serialise the *decision* across instances. Yields True when held.

    `GET_LOCK` is MySQL-specific and **connection**-scoped. On any database that does not
    have it we yield True: the in-process lock still serialises a single instance, which is
    exactly the old behaviour.

    🔴 **The lock lives on a dedicated connection, not on the caller's session.** It used
    to be taken through `db`, and the decision inside it commits (`claim_ticket`). An
    `AsyncSession` hands its connection back to the pool on commit, so the `RELEASE_LOCK`
    afterwards ran on a DIFFERENT connection, released nothing, and the lock stayed on a
    pooled connection of the winning process — re-entrant for that process, a wall for
    every other one. Measured 2026-10-03 (autoscale run, `max_concurrent_executors=1`): the
    worker that claimed a ticket kept `factory_ticket_claim` (`IS_USED_LOCK` → its idle
    connection, Sleep 66s+), and the second worker never claimed the other project's ticket:
    one worker's worth of parallelism however many ran. The old comment "the session closing
    releases it anyway" was wrong — closing a session returns the connection, it does not
    close it.
    """
    engine = _lock_engine(db)
    if engine is None:
        # no engine behind it (test doubles): the session-scoped path
        async with _session_lock(db, name=name, timeout=timeout) as held:
            yield held
        return
    try:
        conn = await engine.connect()
    except Exception as exc:  # noqa: BLE001
        logger.debug("[Claim] no connection for the advisory lock (%s) — relying on the in-process lock", exc)
        yield True
        return
    held = False
    try:
        try:
            got = (await conn.execute(text("SELECT GET_LOCK(:name, :timeout)"),
                                      {"name": name, "timeout": timeout})).scalar()
            held = bool(got)
        except Exception as exc:  # noqa: BLE001 — not MySQL, or no privilege
            logger.debug("[Claim] advisory lock unavailable (%s) — relying on the in-process lock", exc)
            yield True
            return
        yield held
    finally:
        try:
            if held:
                await conn.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": name})
        except Exception as exc:  # noqa: BLE001
            # never return a connection that may still hold the lock to the pool
            logger.warning("[Claim] releasing %s failed (%s) — dropping the connection", name, exc)
            await conn.invalidate()
        finally:
            await conn.close()


@asynccontextmanager
async def _session_lock(db, *, name: str, timeout: int):
    held = False
    try:
        got = (await db.execute(text("SELECT GET_LOCK(:name, :timeout)"),
                                {"name": name, "timeout": timeout})).scalar()
        held = bool(got)
    except Exception as exc:  # noqa: BLE001 — not MySQL, or no privilege
        logger.debug("[Claim] advisory lock unavailable (%s) — relying on the in-process lock", exc)
        yield True
        return
    try:
        yield held
    finally:
        if held:
            try:
                await db.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": name})
            except Exception as exc:  # noqa: BLE001
                logger.debug("[Claim] releasing the advisory lock failed: %s", exc)


def recoverable_on_startup(ticket, *, owner: str, now) -> bool:
    """Should restart recovery touch this `PROCESSING` row?

    Yes for our own rows (this process just died and came back — today's behaviour) and
    for rows written before this column existed (`executor_owner IS NULL`). **No** for a
    live claim held by another instance: that is a running ticket, and resetting it would
    be the double-execution bug from the other direction. An expired lease is fair game.
    """
    holder = getattr(ticket, "executor_owner", None)
    if not holder or holder == owner:
        return True
    expires = getattr(ticket, "lease_expires_at", None)
    return bool(expires and expires < now)
