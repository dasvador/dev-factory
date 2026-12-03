"""What this process is for — the second half of "more than one instance".

PR #14 made the ticket queue safe to share: N processes can claim tickets without ever
running the same one twice. The jobs *around* the queue were not made safe, and they are
not the same kind of thing:

- The **queue pump** (`process_pending_tickets`, every 5s) must run on every instance —
  that is how a worker gets work at all.
- The **singleton jobs** must fire once per interval no matter how many instances exist.
  They are not idempotent: the Immune monitor and Code Review *file tickets*, Browser Test
  runs E2E against a deployed app and files bug tickets, the hourly health check
  re-registers FAILED tickets. Two instances = two of everything, and the duplicates are
  tickets, E2E runs and notifications.
- **Local housekeeping** (subprocess scratch sweep) is per-instance by nature: it cleans
  *this machine's* temp dirs, so every instance has to do its own.

So the role is a deployment fact, not a feature flag:

    FACTORY_ROLE=all         (default) one process does everything — today's behaviour,
                          and what a laptop with two projects should keep using
    FACTORY_ROLE=scheduler   the singleton jobs + local housekeeping; exactly one of these
    FACTORY_ROLE=worker      the queue pump + local housekeeping; as many as you want

**The CI worker is a queue job** (since `ci_claim.py`): CI requests are claimed with the
same conditional UPDATE + lease the tickets use, and the create decision is serialised by a
short advisory lock, so every worker can run pipelines and build capacity grows with the
fleet. It was a singleton for exactly one release, while its claim was still a
SELECT-then-write.
"""
from __future__ import annotations

import logging
import os
from typing import Mapping, Optional

logger = logging.getLogger(__name__)

ROLE_ALL = "all"
ROLE_SCHEDULER = "scheduler"
ROLE_WORKER = "worker"
ROLES = (ROLE_ALL, ROLE_SCHEDULER, ROLE_WORKER)


def instance_role(environ: Optional[Mapping[str, str]] = None) -> str:
    e = os.environ if environ is None else environ
    role = (e.get("FACTORY_ROLE") or ROLE_ALL).strip().lower()
    if role not in ROLES:
        logger.warning("[Role] unknown FACTORY_ROLE=%r — using %s", role, ROLE_ALL)
        return ROLE_ALL
    return role


def runs_queue_jobs(environ: Optional[Mapping[str, str]] = None) -> bool:
    """The shared queues: the ticket executor loop and the CI worker. Both claim their work
    atomically, so every worker runs them; a scheduler-only box runs neither."""
    return instance_role(environ) in (ROLE_ALL, ROLE_WORKER)


def runs_singleton_jobs(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Jobs that must fire once per interval across the whole fleet."""
    return instance_role(environ) in (ROLE_ALL, ROLE_SCHEDULER)


def runs_local_jobs(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Housekeeping for THIS machine — always on, whatever the role."""
    return True


def describe(environ: Optional[Mapping[str, str]] = None) -> str:
    role = instance_role(environ)
    parts = []
    if runs_queue_jobs(environ):
        parts.append("ticket queue")
    if runs_singleton_jobs(environ):
        parts.append("singleton jobs")
    parts.append("local housekeeping")
    return f"{role} ({', '.join(parts)})"
