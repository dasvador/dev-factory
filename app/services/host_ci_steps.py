"""Host CI steps leave nothing running (2026-10-10, with flutter_host_ci.py).

A host step (post_commit_pipeline._communicate) runs in its OWN session so it can be killed as a
group: `process.kill()` alone left the step's children running. Three ways something could still
outlive it, each handled here:
  - **a child that left the group.** Gradle's daemon calls setsid (`DaemonMain.maybeDetachProcess`),
    so even a single-use daemon is in no group of ours. Measured 2026-10-10: after a 45 s timeout
    killed the client's group the daemon exited by itself within 5 s — `kill_gradle_home_users`
    is the backstop: every process whose command line names the run's GRADLE_USER_HOME. Safe to
    kill — one pipeline run owns that dir at a time (flutter_host_ci.flutter_cache_lock).
  - **a cancelled step** (`CancelledError` from a shutdown) — `_communicate` ends it like a timeout.
  - **a factory that died mid-step.** Its step's session survives it (signals to the factory never
    reach it). Every running step is recorded in `STEPS_DIR` with its owner `<host>:<pid>`;
    `sweep_orphans` (startup, every role, and the periodic `ci_orphan_sweep` job) ends the steps
    of a DEAD owner on this host, and removes a dead run's throw-away Flutter caches.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import uuid
from pathlib import Path
from typing import Optional

from app.core import workspace_paths

logger = logging.getLogger(__name__)

STEPS_DIR = workspace_paths.WORKSPACES_ROOT / "_host_ci_steps"
OWNER_FILE = "OWNER"


def owner() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def register(pgid: int, cwd: str, gradle_home: Optional[str]) -> Optional[Path]:
    try:
        STEPS_DIR.mkdir(parents=True, exist_ok=True)
        path = STEPS_DIR / f"{uuid.uuid4().hex}.json"
        path.write_text(json.dumps({"owner": owner(), "pgid": int(pgid), "cwd": str(cwd),
                                    "gradle_home": gradle_home}))
        return path
    except OSError as e:
        logger.warning("[HostCI] could not record a running step: %s", e)
        return None


def unregister(path: Optional[Path]) -> None:
    if path is not None:
        try:
            path.unlink()
        except OSError:
            pass


def kill_group(pgid: int) -> None:
    """SIGKILL a step's process group. Never our own group, never pid 0/1 (killpg(0) = ours)."""
    if os.name != "posix" or not isinstance(pgid, int) or pgid <= 1 or pgid == os.getpgrp():
        return
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def kill_gradle_home_users(gradle_home: Optional[str]) -> int:
    """SIGKILL every process whose command line names `gradle_home` (a Gradle daemon detaches
    from the step's group, its classpath lives under GRADLE_USER_HOME). Returns how many."""
    if not gradle_home or os.name != "posix":
        return 0
    needle = str(Path(gradle_home)) + os.sep
    try:
        out = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True,
                             timeout=10).stdout
    except Exception:  # noqa: BLE001
        return 0
    me, killed = os.getpid(), 0
    for line in out.splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit() and int(pid) != me and needle in command:
            try:
                os.kill(int(pid), signal.SIGKILL)
                killed += 1
            except (ProcessLookupError, PermissionError):
                pass
    return killed


def end_step(pgid: int, gradle_home: Optional[str]) -> None:
    kill_group(pgid)
    n = kill_gradle_home_users(gradle_home)
    if n:
        logger.warning("[HostCI] killed %d process(es) still using %s after the step", n, gradle_home)


def _project_of(gradle_home: str) -> Optional[int]:
    """p{id} of a project cache dir (flutter_host_ci.cache_dirs), None for anything else."""
    name = Path(gradle_home).parent.name
    return int(name[1:]) if name.startswith("p") and name[1:].isdigit() else None


async def sweep_orphans() -> int:
    """End the recorded steps of a dead factory process on this host and remove dead runs'
    throw-away caches. Never raises. Returns how many steps it ended."""
    from app.services import flutter_host_ci
    from app.services.factory_verify import owner_is_gone
    from app.services.local_deploy_service import _group_in_dir

    ended = 0
    try:
        records = sorted(STEPS_DIR.glob("*.json")) if STEPS_DIR.is_dir() else []
    except OSError:
        records = []
    for path in records:
        # one bad record must not stop the sweep — nor the factory's startup, which awaits this
        # (review: a well-formed JSON of the wrong shape raised). The dir is writable by the
        # model-written code that runs on the host, so nothing in it is trusted.
        try:
            if await _sweep_record(path, flutter_host_ci, owner_is_gone, _group_in_dir):
                ended += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("[HostCI] could not sweep %s: %s", path.name, e)
    try:
        colds = list(flutter_host_ci.CACHE_ROOT.glob("cold-*")) if flutter_host_ci.CACHE_ROOT.is_dir() else []
    except OSError:
        colds = []
    for d in colds:
        try:
            if owner_is_gone((d / OWNER_FILE).read_text().strip()):
                await asyncio.to_thread(shutil.rmtree, d, True)
        except Exception:  # noqa: BLE001 — no OWNER (yet), unreadable: leave it
            continue
    if ended:
        logger.warning("[HostCI] ended %d host CI step(s) a dead factory process left running", ended)
    return ended


async def _sweep_record(path: Path, flutter_host_ci, owner_is_gone, _group_in_dir) -> bool:
    """End one recorded step if its owner is dead. True when it was ended (record removed)."""
    try:
        rec = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    if not isinstance(rec, dict) or not isinstance(rec.get("owner"), str):
        return False
    if not owner_is_gone(rec["owner"]):
        return False
    pgid, cwd, gh = rec.get("pgid"), rec.get("cwd"), rec.get("gradle_home")
    # the pgid could have been reused since: only a group still working in the step's dir
    if isinstance(pgid, int) and isinstance(cwd, str) and cwd and await asyncio.to_thread(_group_in_dir, pgid, cwd):
        kill_group(pgid)
    if isinstance(gh, str) and gh:
        pid = _project_of(gh)
        if pid is None:
            await asyncio.to_thread(kill_gradle_home_users, gh)              # a dead run's cold cache
        else:
            # the dead run's lock went with its connection: a NEW run may own the dir now — then
            # keep the record and try again next sweep (review)
            async with flutter_host_ci.flutter_cache_lock(pid) as held:
                if not held:
                    return False
                await asyncio.to_thread(kill_gradle_home_users, gh)
    unregister(path)
    return True
