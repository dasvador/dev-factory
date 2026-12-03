"""Was this ticket's work already pushed? — asked of the remote, not of our own row.

Restart recovery and lease reclaim decide "finish or re-run" from `tickets.commit_hash`.
The executor writes it right after publish (PR #97), but two windows remain where the
remote already has the commit and the row does not:

1. between the push returning and that commit (milliseconds; seconds for a factory PR);
2. **the model pushed by itself mid-run** (`ai_self_commit`) — that push happens before
   our publish step even starts, so no ordering on our side can cover it.

Re-running such a ticket pushes the same change a second time. So before an abandoned
ticket with no recorded hash goes back to the queue, we look at the branch itself for a
commit carrying this ticket's marker, committed after this run's claim (`claimed_at`).

What a found commit means is decided by **our** row, never by the commit's message (the
model writes messages, and can imitate ours): `model_finished_at` is set (DB clock) the
moment the model's run returned, and cleared again while a forced retry runs the model.
Set, and the commit is from after it → the work was done, the commit is its result →
COMPLETED. Otherwise the model pushed while it was still working — maybe halfway.
COMPLETED would freeze half a change as done; re-running would push it twice. Neither:
FAILED with `SELF_PUSHED_KIND`, which the hourly re-register skips — a person looks.

UNKNOWN (the remote did not answer, or the run's window is deeper than we fetched) is
**neither** "found" nor "absent": guessing "absent" is exactly the duplicate this module
exists to stop. The row is held (`HOLD_SECONDS`) and asked again, and only after
`GIVE_UP_SECONDS` since the claim is it requeued — parked forever is worse than one
duplicate.

This module does no database work: the caller reads the candidates, **ends its
transaction**, and only then probes (a `git fetch` inside an open transaction held row
locks on `tickets` for the whole fetch — measured in review: other instances' lease
renewals hit `Lock wait timeout`).

What it cannot see: a self-commit whose message carries no marker (#2798 wrote
"Fix: … (#2798)"). That ticket is requeued as before.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

FOUND = "found"
ABSENT = "absent"
UNKNOWN = "unknown"

SELF_PUSHED_KIND = "self_pushed_unfinished"

PROBE_DEPTH = 50            # commits fetched; a run's window deeper than this is UNKNOWN
CLOCK_SKEW_SECONDS = 120    # claim time is MySQL NOW(); commit time is the workspace host's clock
# A commit counts as "after the model returned" within this margin. Small on purpose: a wider
# one calls a WIP pushed just before the end finished. If the DB clock runs ahead of the git
# host by more, a real executor commit reads as mid-run → FAILED for review, not a duplicate.
FINISH_SKEW_SECONDS = 5
HOLD_SECONDS = 300          # UNKNOWN → ask again after this
GIVE_UP_SECONDS = 2 * 3600  # … but not forever: past this (from the claim) requeue anyway
GIT_TIMEOUT = 60            # per git command; a probe runs three (init, fetch, log)

# what the caller does with a verdict
FINISH, FAIL_SELF_PUSHED, HOLD, REQUEUE = "finish", "fail_self_pushed", "hold", "requeue"


@dataclass(frozen=True)
class Probe:
    state: str
    commit: Optional[str] = None
    detail: str = ""
    commit_time: Optional[int] = None   # FOUND: the commit's %ct
    intended: bool = False              # FOUND: it is the commit this run journaled it would push


@dataclass(frozen=True)
class Candidate:
    """An abandoned `PROCESSING` row with no recorded push, as read by the caller."""
    ticket_id: int
    project_id: Optional[int]
    claimed_epoch: Optional[float]   # UNIX_TIMESTAMP(claimed_at) — the DB's own epoch
    age_seconds: Optional[int]       # since the claim
    model_finished_epoch: Optional[float]   # UNIX_TIMESTAMP(model_finished_at); None = still running
    repo_url: Optional[str]
    branch: Optional[str]
    push_intent_sha: Optional[str] = None    # journal: the exact commit this run was about to push


def is_ticket_commit(ticket_id: int, message: str) -> bool:
    """`[Ticket #N]` in the subject (the executor's and the marker self-commits) or the
    `Ticket #N` trailer line `commit_only` appends. Not the cache commit
    `Update … (Ticket #N)` — it is pushed only after the main one."""
    lines = (message or "").splitlines()
    if not lines or lines[0].startswith("Revert "):
        return False
    if f"[Ticket #{ticket_id}]" in lines[0]:
        return True
    return any(line.strip() == f"Ticket #{ticket_id}" for line in lines[1:])


def _git(cwd: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=GIT_TIMEOUT,
        # same credentials as the workspace clone (`isolated_git_service._clone_repo`)
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "LANG": "en_US.UTF-8"},
    )


def judge(ticket_id: int, since_epoch: float, log_output: str, depth: int = PROBE_DEPTH,
          intent_sha: Optional[str] = None) -> Probe:
    """Pure part: read `git log --format=%H%x1f%ct%x1f%B%x1e` (newest first).

    `intent_sha` — the commit this run journaled right before its push (run_fence). If the
    branch has it, that settles it: no marker, no clock, nothing the model can forge."""
    floor = since_epoch - CLOCK_SKEW_SECONDS
    records = [r for r in log_output.split("\x1e") if r.strip()]
    if intent_sha:
        for rec in records:
            parts = rec.strip("\n").split("\x1f", 2)
            if len(parts) == 3 and parts[0].strip() == intent_sha:
                try:
                    ct_i = int(parts[1])
                except ValueError:
                    ct_i = None
                return Probe(FOUND, intent_sha, "the commit this run was about to push",
                             commit_time=ct_i, intended=True)
    oldest_ct = None
    for rec in records:
        parts = rec.strip("\n").split("\x1f", 2)
        if len(parts) != 3:
            continue
        sha, ct, body = parts
        try:
            ct_i = int(ct)
        except ValueError:
            continue
        oldest_ct = ct_i if oldest_ct is None else min(oldest_ct, ct_i)
        if ct_i >= floor and is_ticket_commit(ticket_id, body):
            return Probe(FOUND, sha.strip(), "ticket commit after the claim", commit_time=ct_i)
    if len(records) >= depth and (oldest_ct is None or oldest_ct >= floor):
        return Probe(UNKNOWN, None, f"{depth} commits fetched and all are after the claim")
    return Probe(ABSENT, None, "no ticket commit after the claim")


def probe_sync(repo_url: str, branch: Optional[str], ticket_id: int, since_epoch: float,
               intent_sha: Optional[str] = None) -> Probe:
    if not repo_url or repo_url.startswith("-"):
        return Probe(UNKNOWN, None, "refusing a repository URL that looks like an option")
    tmp = tempfile.mkdtemp(prefix="factory-push-probe-")
    try:
        r = _git(tmp, "init", "-q", "--bare")
        if r.returncode != 0:
            return Probe(UNKNOWN, None, f"git init: {r.stderr.strip()[:200]}")
        r = _git(tmp, "fetch", "-q", f"--depth={PROBE_DEPTH}", "--no-tags", "--",
                 repo_url, f"refs/heads/{branch}" if branch else "HEAD")
        if r.returncode != 0:
            return Probe(UNKNOWN, None, f"fetch: {r.stderr.strip()[:200]}")
        r = _git(tmp, "log", "FETCH_HEAD", f"-n{PROBE_DEPTH}", "--format=%H%x1f%ct%x1f%B%x1e")
        if r.returncode != 0:
            return Probe(UNKNOWN, None, f"log: {r.stderr.strip()[:200]}")
        return judge(ticket_id, since_epoch, r.stdout, intent_sha=intent_sha)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return Probe(UNKNOWN, None, f"{type(exc).__name__}: {exc}"[:200])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def probe(repo_url: str, branch: Optional[str], ticket_id: int, since_epoch: float,
                intent_sha: Optional[str] = None) -> Probe:
    return await asyncio.to_thread(probe_sync, repo_url, branch, ticket_id, since_epoch, intent_sha)


async def verdict_for(c: Candidate, *, probe_fn=None) -> Probe:
    """Probe one candidate. Rows we cannot window or address keep the old behaviour
    (ABSENT = requeue): no claim time (claimed before the column existed), no repository,
    and the factory itself — its tickets publish to a PR branch, and a pushed branch with
    no PR yet is not "done". An UNKNOWN that has lasted `GIVE_UP_SECONDS` becomes ABSENT."""
    from app.core.identity import is_factory_project

    if c.claimed_epoch is None:
        return Probe(ABSENT, None, "no claim time (row predates claimed_at)")
    if c.project_id is None or is_factory_project(c.project_id):
        return Probe(ABSENT, None, "factory or no project — not probed")
    if not c.repo_url:
        return Probe(ABSENT, None, "project has no repository")
    if probe_fn is None:
        got = await probe(c.repo_url, c.branch or None, c.ticket_id, c.claimed_epoch,
                          intent_sha=c.push_intent_sha)
    else:
        got = await probe_fn(c.repo_url, c.branch or None, c.ticket_id, c.claimed_epoch)
    if got.state == UNKNOWN and c.age_seconds is not None and c.age_seconds >= GIVE_UP_SECONDS:
        return Probe(ABSENT, None, f"still unknown {c.age_seconds}s after the claim — requeued ({got.detail})")
    return got


def action_for(c: Candidate, verdict: Probe, *, now: Optional[float] = None) -> str:
    """FOUND is the finished work only if the model had returned **and** the commit was made
    after that — a WIP the model pushed before returning is still a mid-run push, even when
    the run went on to finish (review: the executor's own push may be what was lost).

    The journaled push intent (`intended`) settles it first: the executor records the exact
    sha right before pushing (run_fence), and only finished work is pushed. Without one (the
    run died before journaling it, or the intended sha never landed) the commit time decides
    — the one input the model can set (`GIT_COMMITTER_DATE`): a date in the future of this
    check is refused; a WIP back-dated into the window between the model's return and now is
    not caught. That residue only exists when there is no intent to match."""
    if verdict.state == FOUND and verdict.intended:
        return FINISH   # our own journaled push landed — the executor only pushes finished work
    if verdict.state == FOUND:
        now = time.time() if now is None else now
        finished = (c.model_finished_epoch is not None and verdict.commit_time is not None
                    and verdict.commit_time >= c.model_finished_epoch - FINISH_SKEW_SECONDS
                    and verdict.commit_time <= now + CLOCK_SKEW_SECONDS)
        return FINISH if finished else FAIL_SELF_PUSHED
    if verdict.state == UNKNOWN:
        return HOLD
    return REQUEUE
