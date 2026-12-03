"""Atomic claiming for CI requests — the same treatment the ticket queue got in #14.

`ci_test_request` is the second shared queue in this system, and it had the same shape
the ticket queue had before the claim went in:

    SELECT … WHERE status='PENDING'      ← two instances see request #42
    request.status = 'TESTING'; commit   ← both write it, both run the pipeline

The comment above that block in `ci_worker_service` even said "Atomic claim". It was not:
between the SELECT and the commit any other instance can do the same. With one process
`_processing_requests` (an in-memory set) hid it; with two the same commit gets built,
tested, reviewed and deployed twice — and a duplicate deploy is the expensive half.

There is a second race one step earlier: `_check_ticket_completion` creates a request when
it sees no active one for the project, which is read-then-insert. Two instances create two
requests for the same commit, and then each one is claimed exactly once — correctly — and
the pipeline still runs twice. So the create decision needs the same short advisory lock
the ticket selection uses (`ticket_claim.claim_lock`), since "is there already an active
request for this project?" is a judgement across rows.

Leases work as they do for tickets: the owner renews while the pipeline runs, and an
expired claim goes back to `PENDING`. A CI pipeline is **restartable** — it clones into a
fresh workspace every time — so requeueing an abandoned one is safe, which is why there is
no "already pushed → COMPLETED" branch here (that rule exists for tickets because their
commit is not repeatable).

This is what lets the CI worker leave the scheduler instance and run on every worker, i.e.
build capacity that grows with the fleet instead of one box's worth.
"""
from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy import text

from app.services.ticket_claim import lease_seconds, worker_id

logger = logging.getLogger(__name__)

# One lock for the *create* decision ("does this project already have an active request?"),
# separate from the ticket selection lock so CI creation never waits behind ticket picking.
CREATE_LOCK_NAME = "factory_ci_create"

CLAIM_SQL = (
    "UPDATE ci_test_request SET status = 'TESTING', executor_owner = :owner, "
    "lease_expires_at = DATE_ADD(NOW(), INTERVAL :lease SECOND), updated_at = NOW() "
    "WHERE id = :request_id AND status = 'PENDING'"
)
RENEW_SQL = (
    "UPDATE ci_test_request SET lease_expires_at = DATE_ADD(NOW(), INTERVAL :lease SECOND) "
    "WHERE id = :request_id AND status = 'TESTING' AND executor_owner = :owner"
)
RECLAIM_SQL = (
    "UPDATE ci_test_request SET status = 'PENDING', executor_owner = NULL, "
    "lease_expires_at = NULL, updated_at = NOW() "
    "WHERE status = 'TESTING' AND lease_expires_at IS NOT NULL AND lease_expires_at < NOW()"
)


def _rowcount(result) -> int:
    try:
        return int(result.rowcount or 0)
    except (AttributeError, TypeError, ValueError):
        return 0


async def claim_request(db, request_id: int, *, owner: Optional[str] = None,
                        lease: Optional[int] = None) -> bool:
    """Take this CI request. True = ours and now `TESTING`.

    False = somebody else took it, or it is no longer `PENDING`. Ordinary outcome: return.
    """
    result = await db.execute(text(CLAIM_SQL), {
        "owner": owner or worker_id(),
        "lease": lease or lease_seconds(),
        "request_id": request_id,
    })
    won = _rowcount(result) == 1
    await db.commit()
    return won


async def renew_lease(db, request_id: int, *, owner: Optional[str] = None,
                      lease: Optional[int] = None) -> bool:
    """Keep the claim while the pipeline runs. False = we no longer hold it."""
    result = await db.execute(text(RENEW_SQL), {
        "lease": lease or lease_seconds(),
        "request_id": request_id,
        "owner": owner or worker_id(),
    })
    held = _rowcount(result) == 1
    await db.commit()
    return held


async def reclaim_expired(db) -> int:
    """Requeue requests whose owner stopped renewing. Returns how many.

    Safe because a pipeline is restartable: it clones a fresh workspace, so re-running one
    that died halfway repeats work rather than corrupting anything.
    """
    count = _rowcount(await db.execute(text(RECLAIM_SQL)))
    if count:
        await db.commit()
        logger.warning("[CI] %d CI request(s) with an expired lease returned to PENDING", count)
    return count


def recoverable_on_startup(request, *, owner: str, now) -> bool:
    """Should restart recovery reset this `TESTING` row to `PENDING`?

    Our own rows and rows from before this column existed: yes (today's behaviour). A live
    claim held by another instance: **no** — that pipeline is running, and resetting it
    hands the same commit to a second pipeline. An expired claim: yes.
    """
    holder = getattr(request, "executor_owner", None)
    if not holder or holder == owner:
        return True
    expires = getattr(request, "lease_expires_at", None)
    return bool(expires and expires < now)
