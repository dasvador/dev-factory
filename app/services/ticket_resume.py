"""Resume an interrupted ticket run instead of starting it over.

A run that dies (kill -9, a lost worker, a superseded claim) used to start over from a fresh
clone with a fresh model conversation: a ticket cut off 25 minutes into a 30-minute run paid
the 25 minutes again. Three pieces make resuming possible, and they only work together:

1. **Workspace snapshots** (`Snapshotter`). After every tool call that may change files
   (`run`, `write_file`, `edit_file`) — and **before the model sees its result** — the work
   tree is written as a commit (through a run-private index, so the model's own index and
   HEAD are untouched) and force-pushed to a private ref
   `refs/factory/<factory namespace>/t<ticket>/g<generation>` in the snapshot store (by default a
   bare repo this factory owns — see "the snapshot store" below): never the project branch (no deploy, no CI, and push_probe never mistakes it for a result). Because
   the snapshot lands before the tool result is returned, what the model did to the work tree
   is in the snapshot — except secret-looking files (`SECRET_EXCLUDES`, deliberately not
   pushed; the list is not exhaustive — `.envrc`, `.npmrc` and the like are not in it),
   changes it `git stash`ed, and nested repositories. An unchanged tree is not pushed again.
2. **The model conversation.** Every execute phase runs with a session id chosen up front
   (journaled as `model/intent`), so a later run can `resume` it — the SDK keeps the
   transcript on the host, keyed by the workspace path, which is the same for every run of a
   ticket (`…/ticket_<id>/main`).
3. **The journal decides** (`plan_for`): what the previous generation of this ticket left —
   never what its row's status says (the status is what a crash left behind).

Only an **interrupted** run is resumed. A run that ended by itself — completed, failed,
requeued for a conflict or a timeout — journals `run/done`; a person re-registering a
failed ticket must get a fresh attempt, not a continuation of the failed one. A run that
never got to say anything (killed) or was superseded (its claim taken over) is
interrupted.

Two ways to resume:

- `after_model`: the model had finished (its final snapshot and summary are journaled) and
  the run died before its push landed. Restore the snapshot, skip the model, commit and push
  with the journaled summary.
- `mid_model`: the model was working. Restore the last snapshot and continue the same
  conversation with a short "you were interrupted; the workspace is restored to just after
  your last file change; check it and finish" message. If the transcript is gone, the
  restored changes are kept and the model starts a new conversation told they are there.

At most once in a row (`MAX_CONSECUTIVE_RESUMES`): a resumed run that is interrupted again
starts over — a crash that repeats on resume must not loop. Any failure to plan or restore
(a snapshot that no longer applies on the moved branch, a missing ref) is a fresh start,
which is exactly what happened before this module.

Off by default: `FACTORY_TICKET_RESUME=on`. With the default local store nothing leaves this
host; `FACTORY_SNAPSHOT_STORE=origin` or a shared URL makes every snapshot a remote push. Mid-run snapshots need the SDK executor with the
bind transport (the volume transport keeps the work tree inside a docker volume until the
end; the CLI executor has no tool hook), so only there can a run be resumed `mid_model`.
The final snapshot at the model's return is taken from the host work tree, so `after_model`
works with every executor and transport.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.services import run_fence

logger = logging.getLogger(__name__)

MAX_CONSECUTIVE_RESUMES = 1
SUMMARY_CAP = 20_000
GIT_TIMEOUT = 120
GC_TIMEOUT = 900

AFTER_MODEL = "after_model"
MID_MODEL = "mid_model"

CONTINUE_PROMPT = (
    "Your previous run on this ticket was interrupted (the worker stopped) before you finished. "
    "The workspace has been restored to its state right after your last file change, on top of "
    "the latest branch. Check it first (`git status`, `git diff`, re-read what you need) — do "
    "not assume anything beyond what is on disk — then finish the remaining work and end with "
    "the same summary you would normally give."
)
RESTORED_NOTE = (
    "\nNote: a previous run of this ticket was interrupted. Its uncommitted changes have been "
    "restored into the workspace (see `git status` / `git diff`). Review them, keep what is "
    "right, and complete the ticket.\n"
)


def enabled(environ=None) -> bool:
    e = os.environ if environ is None else environ
    return (e.get("FACTORY_TICKET_RESUME") or "off").strip().lower() in ("1", "on", "true", "yes")


NAMESPACE_SECRET = "resume_ref_namespace"
_namespace_cache: Optional[str] = None


def _explicit_namespace(environ=None) -> str:
    e = os.environ if environ is None else environ
    return re.sub(r"[^a-z0-9]", "", (e.get("FACTORY_RESUME_NAMESPACE") or "").lower())[:16]


async def namespace(session_maker=None, *, create: bool = True) -> Optional[str]:
    """Which factory's refs these are. Ticket ids are per database, and two factories (a laptop
    and a server) may share one GitHub remote — without this, one's sweep deletes the other's
    live snapshots, and the two overwrite each other's (ticket, generation) refs.

    A random id this factory's database stores once (`platform_secrets`, like the app-DB
    password — the primary key settles a race), so every instance of one factory agrees on it
    and no two factories collide. Not derived from the database address: two local-mode
    factories are both `localhost:3306/dev_factory`, and `localhost` vs `127.0.0.1` would
    split one factory in two (review). `FACTORY_RESUME_NAMESPACE` overrides (tests, migrations)."""
    global _namespace_cache
    explicit = _explicit_namespace()
    if explicit:
        return explicit
    if _namespace_cache:
        return _namespace_cache
    import secrets
    from sqlalchemy.exc import IntegrityError
    from app.models.platform_secret import PlatformSecret
    if session_maker is None:
        from app.models.database import async_session_maker as session_maker
    async with session_maker() as db:
        row = await db.get(PlatformSecret, NAMESPACE_SECRET)
        if row is None and not create:
            return None   # never snapshotted here: nothing of ours can be on any remote
        if row is None:
            db.add(PlatformSecret(name=NAMESPACE_SECRET, value=secrets.token_hex(4)))
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()
    async with session_maker() as db:
        _namespace_cache = (await db.get(PlatformSecret, NAMESPACE_SECRET)).value
    return _namespace_cache


# ---------------------------------------------------------------- the snapshot store ----
#
# Where snapshots live. Default: a bare repository this factory owns, outside any checkout
# (`~/.factory/snapshots.git`). Durable-execution systems keep their state in a store they own —
# Temporal's server database, LangGraph's/DBOS's Postgres checkpointer, OpenHands' persistence
# dir — never in the user's repository. Pushing snapshots to the project's own remote (the
# first version) sent every intermediate file to someone else's GitHub, a push per tool call,
# on a ref namespace GitHub was never shown to accept. `FACTORY_SNAPSHOT_STORE`:
#   unset / a path  → that local bare repo (created on first snapshot)
#   a git URL        → a shared store (several hosts resuming each other's runs)
#   "origin"         → the project's own remote (the old behaviour)
# A local store only serves instances on this host — fine while the factory is one machine;
# point every instance at one shared URL before spreading out.

DEFAULT_STORE = Path.home() / ".factory" / "snapshots.git"


def store_setting(environ=None) -> str:
    e = os.environ if environ is None else environ
    return (e.get("FACTORY_SNAPSHOT_STORE") or "").strip() or str(DEFAULT_STORE)


def classify_store(setting: str):
    """("origin", None) | ("local", absolute path) | ("remote", url) | ("invalid", reason) — by
    git's own reading of a location, so what we create and what `git push` targets agree:
    an absolute path, `~/…` or `file://…` is a directory here; anything else with a scheme or
    an scp-style `host:path` (with or without `user@`) is remote. A relative path is refused:
    it would resolve against whatever cwd the factory runs in (its own checkout) for creating,
    and against the ticket workspace for pushing (review)."""
    v = (setting or "").strip()
    if v.lower() == "origin":
        return "origin", None
    if v.startswith("file://"):
        rest = v[len("file://"):]
        if rest.startswith("localhost/"):
            rest = rest[len("localhost"):]
        # git reads file://~/x as the path "/~/x" — no home expansion; refuse anything not absolute
        return ("local", str(Path(rest))) if rest.startswith("/") and not rest.startswith("/~") \
            else ("invalid", f"unsupported file URL {setting!r}")
    if v.startswith("~"):
        try:
            v = str(Path(v).expanduser())
        except RuntimeError as exc:   # ~unknownuser/
            return "invalid", f"snapshot store {setting!r}: {exc}"
    if v.startswith("/"):
        return "local", str(Path(v))
    if "://" in v or re.match(r"^[^/]+:", v):
        return "remote", v
    return "invalid", f"relative snapshot store path {setting!r} — give an absolute path"


def _ensure_local_store(path: Path) -> None:
    if not (path / "HEAD").is_file():
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True, capture_output=True,
                       timeout=GIT_TIMEOUT)
    # Ticket workspaces are depth-1 clones: a snapshot's parent has no parents in the store, so
    # the store must accept shallow updates. READ every time (lock-free, ~ms), write only when
    # missing: a store made by hand, by an older version, or deleted and re-made under a running
    # process rejects every shallow push without it — and a write on every first use made
    # several instances on one host fight over config.lock (review).
    for attempt in (1, 2):
        got = subprocess.run(["git", "-C", str(path), "config", "--get", "receive.shallowUpdate"],
                             capture_output=True, text=True, timeout=GIT_TIMEOUT)
        if got.stdout.strip() == "true":
            return
        w = subprocess.run(["git", "-C", str(path), "config", "receive.shallowUpdate", "true"],
                           capture_output=True, text=True, timeout=GIT_TIMEOUT)
        if w.returncode == 0:
            return
        if attempt == 2:
            raise RuntimeError(f"could not enable receive.shallowUpdate on {path}: {w.stderr.strip()[:200]}")


def store_for(project_repo_url: Optional[str], *, create: bool = True, environ=None) -> Optional[str]:
    """The git location snapshots go to for this project. `create=False` (cleanup, sweep) never
    makes a local store: no store means no snapshot was ever taken there."""
    kind, value = classify_store(store_setting(environ))
    if kind == "origin":
        return project_repo_url or None
    if kind == "remote":
        return value
    if kind == "invalid":
        logger.warning("[Resume] %s — snapshots disabled", value)
        return None
    path = Path(value)
    if not (path / "HEAD").is_file() and not create:
        return None
    if create:
        _ensure_local_store(path)
    return str(path)


def owned_local_store(environ=None) -> Optional[str]:
    """The factory's own local store, if that is what is configured — the only repository the
    sweep may `gc`. Never a project's repository (`origin` mode with a local project path)."""
    kind, value = classify_store(store_setting(environ))
    return value if kind == "local" else None


def snapshot_subject(ticket_id: int, generation: int) -> str:
    """The snapshot commit's subject prefix — written by Snapshotter, checked by restore."""
    return f"factory snapshot t{ticket_id} g{generation} #"


def snapshot_ref(ticket_id: int, generation: int, namespace: str) -> str:
    return f"refs/factory/{namespace}/t{ticket_id}/g{generation}"


def _git(cwd: str, *args: str, env: Optional[Dict[str, str]] = None,
         stdin: Optional[str] = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=GIT_TIMEOUT, input=stdin,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "LANG": "en_US.UTF-8", **(env or {})},
    )


# ---------------------------------------------------------------- snapshots ----

# Never in a snapshot even when not .gitignore'd: a snapshot carries files the final commit
# may not (scratch files the model deletes later), and it stays in the snapshot store until swept.
SECRET_EXCLUDES = (":(exclude,glob)**/.env", ":(exclude,glob)**/.env.*", ":(exclude,glob)**/*.pem",
                   ":(exclude,glob)**/*.key", ":(exclude,glob)**/id_rsa*", ":(exclude,glob)**/id_ed25519*",
                   ":(exclude,glob)**/*.p12", ":(exclude,glob)**/credentials*.json")


class Snapshotter:
    """Writes the work tree to the private ref after each change. One per run.

    Its own index file lives for the whole run (seeded from the base once): `git add -A`
    then only re-hashes what changed — with a fresh empty index every call re-hashed the
    whole tree (review: 0.75s per `run` at 20k files vs 0.06s)."""

    def __init__(self, workspace: str, run: run_fence.Run, base_sha: str, *, namespace: str, store: str):
        self.store = store
        self.workspace = workspace
        self.run = run
        self.base_sha = base_sha
        self.ref = snapshot_ref(run.ticket_id, run.generation, namespace)
        self.last_tree: Optional[str] = None
        self.count = 0
        self._last_sha: Optional[str] = None
        self._lock = asyncio.Lock()
        self._index_dir: Optional[str] = None

    def _index_env(self) -> Dict[str, str]:
        if self._index_dir is None or not Path(self._index_dir).is_dir():
            self._index_dir = tempfile.mkdtemp(prefix="factory-snap-")
            env = {"GIT_INDEX_FILE": str(Path(self._index_dir) / "index")}
            r = _git(self.workspace, "read-tree", self.base_sha, env=env)
            if r.returncode != 0:
                raise RuntimeError(f"git read-tree: {r.stderr.strip()[:200]}")
            return env
        return {"GIT_INDEX_FILE": str(Path(self._index_dir) / "index")}

    def close(self) -> None:
        if self._index_dir:
            shutil.rmtree(self._index_dir, ignore_errors=True)
            self._index_dir = None

    def _write_commit(self) -> Optional[tuple]:
        """(tree, commit) for the current work tree, through this run's own index."""
        env = self._index_env()
        r = _git(self.workspace, "add", "-A", "--", ".", *SECRET_EXCLUDES, env=env)
        if r.returncode != 0:
            raise RuntimeError(f"git add: {r.stderr.strip()[:200]}")
        r = _git(self.workspace, "write-tree", env=env)
        if r.returncode != 0:
            raise RuntimeError(f"git write-tree: {r.stderr.strip()[:200]}")
        tree = r.stdout.strip()
        if tree == self.last_tree:
            return None
        r = _git(self.workspace, "-c", "user.name=factory", "-c", "user.email=factory@localhost",
                 "commit-tree", tree, "-p", self.base_sha,
                 "-m", f"{snapshot_subject(self.run.ticket_id, self.run.generation)}{self.count + 1}")
        if r.returncode != 0:
            raise RuntimeError(f"git commit-tree: {r.stderr.strip()[:200]}")
        return tree, r.stdout.strip()

    async def take(self, *, final: bool = False) -> Optional[str]:
        """Snapshot now; returns the pushed sha (or the last one if nothing changed). Never
        raises — a missing snapshot only makes a later resume less complete, and a run whose
        claim was superseded does not push (it would overwrite nothing of its successor's,
        the ref is per generation, but it has no business in the store)."""
        async with self._lock:
            try:
                made = await asyncio.to_thread(self._write_commit)
                if made is None:
                    if final and self.count:
                        await run_fence.record("snapshot", "done",
                                               {"sha": self._last_sha, "base": self.base_sha,
                                                "n": self.count, "final": True}, run=self.run)
                    return self._last_sha
                tree, sha = made
                if not await run_fence.still_current(self.run):
                    return None
                r = await asyncio.to_thread(_git, self.workspace, "push", "-q", "--force", "--",
                                            self.store, f"{sha}:{self.ref}")
                if r.returncode != 0:
                    err = r.stderr.strip()
                    if "shallow update not allowed" in err:
                        err += " — the snapshot store needs `git config receive.shallowUpdate true`"
                    raise RuntimeError(f"git push: {err[:300]}")
                self.last_tree, self._last_sha = tree, sha
                self.count += 1
                await run_fence.record("snapshot", "done",
                                       {"sha": sha, "base": self.base_sha, "n": self.count,
                                        "final": final}, run=self.run)
                return sha
            except Exception as exc:  # noqa: BLE001
                logger.warning("[Resume] ticket %s gen %s: snapshot failed (%s)",
                               self.run.ticket_id, self.run.generation, exc)
                return None


# ---------------------------------------------------------------- the run's context ----

@dataclass
class RunResume:
    """What sdk_phase needs for this run: where to snapshot, which session to use."""
    run: run_fence.Run
    snapshotter: Optional[Snapshotter] = None
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    resume_session_id: Optional[str] = None     # set → continue that conversation
    restored_note: bool = False                 # restored changes, new conversation


current: contextvars.ContextVar[Optional[RunResume]] = contextvars.ContextVar("factory_run_resume", default=None)


# ---------------------------------------------------------------- planning ----

@dataclass(frozen=True)
class Plan:
    mode: str                     # AFTER_MODEL | MID_MODEL
    from_generation: int
    snapshot_sha: Optional[str]   # None = the model changed nothing yet
    snapshot_base: Optional[str]
    session_id: Optional[str]
    summary: str = ""


def decide(events: List[Dict[str, Any]], *, generation: int) -> Optional[Plan]:
    """Pure: from this ticket's journal rows (oldest first, every generation), what may the
    run with `generation` resume? Rules in the module docstring."""
    by_gen: Dict[int, List[Dict[str, Any]]] = {}
    for e in events:
        by_gen.setdefault(int(e["generation"]), []).append(e)
    prev = max((g for g in by_gen if g < generation), default=None)
    if prev is None:
        return None
    rows = by_gen[prev]
    kinds = [(e["kind"], e["phase"]) for e in rows]
    ended = any(k == ("run", "done") and (e.get("detail") or {}).get("outcome") != "superseded"
                for k, e in zip(kinds, rows))
    if ended or ("complete", "done") in kinds or ("push", "done") in kinds:
        return None
    # at most MAX_CONSECUTIVE_RESUMES in a row
    chain, g = 0, prev
    while g in by_gen and any(e["kind"] == "resume" or (e["kind"] == "model" and (e.get("detail") or {}).get("resumed_from"))
                              for e in by_gen[g]):
        chain += 1
        g = max((x for x in by_gen if x < g), default=None)
        if g is None:
            break
    if chain >= MAX_CONSECUTIVE_RESUMES:
        return None
    model = [e for e in rows if e["kind"] == "model"]
    if not model:
        return None   # died before the model started: nothing to save
    snaps = [e for e in rows if e["kind"] == "snapshot" and e["phase"] == "done"]
    last_snap = (snaps[-1].get("detail") or {}) if snaps else {}
    last = model[-1]
    detail = last.get("detail") or {}
    if last["phase"] == "done":
        if not (last_snap.get("final") and last_snap.get("sha")):
            return None   # model done but its final tree never reached the remote
        return Plan(AFTER_MODEL, prev, last_snap["sha"], last_snap.get("base"),
                    detail.get("session_id"), summary=str(detail.get("summary") or ""))
    intents = [e for e in model if e["phase"] == "intent" and (e.get("detail") or {}).get("session_id")]
    if not intents:
        return None
    session = intents[-1]["detail"]
    if not session.get("snapshots"):
        return None   # no snapshots were being taken: the disk can't match the conversation
    return Plan(MID_MODEL, prev, last_snap.get("sha"), last_snap.get("base"), session["session_id"])


async def plan_for(ticket_id: int, generation: int) -> Optional[Plan]:
    if not enabled():
        return None
    from sqlalchemy import select
    from app.models.database import async_session_maker
    from app.models.ticket_run_event import TicketRunEvent
    try:
        async with async_session_maker() as db:
            rows = (await db.execute(
                select(TicketRunEvent).where(TicketRunEvent.ticket_id == ticket_id,
                                             TicketRunEvent.generation < generation)
                .order_by(TicketRunEvent.id))).scalars().all()
        events = [{"generation": r.generation, "kind": r.kind, "phase": r.phase,
                   "detail": r.detail or {}} for r in rows]
    except Exception as exc:  # noqa: BLE001 — can't read the journal → fresh start
        logger.warning("[Resume] ticket %s: journal unreadable (%s) — fresh start", ticket_id, exc)
        return None
    return decide(events, generation=generation)


# ---------------------------------------------------------------- restoring ----

def transcript_exists(workspace: str, session_id: str, environ=None) -> bool:
    """The SDK/CLI keeps a session at <config>/projects/<cwd, non-alnum → '-'>/<id>.jsonl."""
    e = os.environ if environ is None else environ
    config = Path(e.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    key = re.sub(r"[^A-Za-z0-9]", "-", str(Path(workspace).resolve()))
    return (config / "projects" / key / f"{session_id}.jsonl").is_file()


def restore_sync(workspace: str, plan: Plan, ticket_id: int, *, namespace: str, store: str) -> bool:
    """Put the snapshot's changes (snapshot − its base) on top of the fresh clone. False =
    could not (missing ref, does not apply on the moved branch) → the caller starts fresh;
    the work tree is left as cloned."""
    ref = snapshot_ref(ticket_id, plan.from_generation, namespace)
    r = _git(workspace, "fetch", "-q", "--depth=2", "--", store, ref)
    if r.returncode != 0:
        if not plan.snapshot_sha and "couldn't find remote ref" in (r.stderr or ""):
            return True   # no snapshot was ever pushed: the model had not changed a file yet
        logger.warning("[Resume] ticket %s: fetch %s failed (%s)", ticket_id, ref, r.stderr.strip()[:200])
        return False
    # The ref's tip, not the journaled sha: the ref is pushed BEFORE the tool result reaches
    # the model and the journal row is written after (and may fail silently), so the tip is
    # the snapshot that matches the conversation. Every snapshot's parent is its run's base.
    r = _git(workspace, "rev-parse", "FETCH_HEAD", "FETCH_HEAD^")
    if r.returncode != 0 or len(r.stdout.split()) != 2:
        logger.warning("[Resume] ticket %s: %s has no snapshot/base pair", ticket_id, ref)
        return False
    tip, base = r.stdout.split()
    # whose snapshot is this? a ref is ours only if it says so and sits on the base we journaled
    # (review: a colliding namespace applied another factory's files and reported success)
    subject = _git(workspace, "log", "-1", "--format=%s", tip).stdout.strip()
    if not subject.startswith(snapshot_subject(ticket_id, plan.from_generation)):
        logger.warning("[Resume] ticket %s: %s holds someone else's snapshot (%r)", ticket_id, ref, subject[:80])
        return False
    if plan.snapshot_base and base != plan.snapshot_base:
        logger.warning("[Resume] ticket %s: %s is not on the journaled base", ticket_id, ref)
        return False
    diff = _git(workspace, "diff", "--binary", base, tip)
    if diff.returncode != 0:
        logger.warning("[Resume] ticket %s: diff failed (%s)", ticket_id, diff.stderr.strip()[:200])
        return False
    if not diff.stdout.strip():
        return True
    for args in (("apply", "--whitespace=nowarn"), ("apply", "--3way", "--whitespace=nowarn")):
        r = _git(workspace, *args, stdin=diff.stdout)
        if r.returncode == 0:
            if "--3way" in args:
                _git(workspace, "reset", "-q")   # 3way stages; leave the index as the clone's
            return True
        # a fresh clone, before the model: nothing here to lose — back to exactly the clone
        # (a failed --3way leaves unmerged entries that a checkout cannot clear)
        _git(workspace, "reset", "-q", "--hard", "HEAD")
        _git(workspace, "clean", "-fdq")
    logger.warning("[Resume] ticket %s: snapshot does not apply on the current branch — fresh start",
                   ticket_id)
    return False


async def restore(workspace: str, plan: Plan, ticket_id: int, *, namespace: str, store: str) -> bool:
    try:
        return await asyncio.to_thread(restore_sync, workspace, plan, ticket_id, namespace=namespace, store=store)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Resume] ticket %s: restore failed (%s) — fresh start", ticket_id, exc)
        return False


# ---------------------------------------------------------------- cleanup ----

_REF = re.compile(r"^refs/factory/([a-z0-9]+)/t(\d+)/g(\d+)$")


def list_refs_sync(repo_url: str, pattern: Optional[str] = None, *, namespace: str) -> List[tuple]:
    """[(ref, ticket_id, generation)] of THIS factory's namespace in the store. Raises when
    the store can't be listed — a silent empty list read as "nothing to clean" (review)."""
    if not repo_url or repo_url.startswith("-"):
        return []
    ns = namespace
    r = subprocess.run(["git", "ls-remote", "--", repo_url, pattern or f"refs/factory/{ns}/*"],
                       capture_output=True, text=True, timeout=GIT_TIMEOUT,
                       env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if r.returncode != 0:
        raise RuntimeError(f"ls-remote failed: {r.stderr.strip()[:200]}")
    out = []
    for line in r.stdout.splitlines():
        if "\t" not in line:
            continue
        ref = line.split("\t", 1)[1].strip()
        m = _REF.match(ref)
        if m and m.group(1) == ns:
            out.append((ref, int(m.group(2)), int(m.group(3))))
    return out


def delete_refs_sync(repo_url: str, refs: List[str]) -> int:
    if not refs or not repo_url or repo_url.startswith("-"):
        return 0
    tmp = tempfile.mkdtemp(prefix="factory-snap-gc-")
    try:
        subprocess.run(["git", "init", "-q", "--bare"], cwd=tmp, capture_output=True, timeout=GIT_TIMEOUT)
        d = subprocess.run(["git", "push", "-q", "--", repo_url, *[f":{ref}" for ref in refs]],
                           cwd=tmp, capture_output=True, text=True, timeout=GIT_TIMEOUT,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        if d.returncode != 0:
            logger.warning("[Resume] deleting snapshot refs failed (%s)", d.stderr.strip()[:200])
            return 0
        return len(refs)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def cleanup_refs_sync(repo_url: str, ticket_id: int, upto_generation: Optional[int] = None, *,
                      namespace: str) -> int:
    """Delete this ticket's snapshot refs (the run ended) — only up to its own generation: a
    successor that claimed the row meanwhile owns the newer ones (review)."""
    ns = namespace
    refs = [ref for ref, t, g in list_refs_sync(repo_url, f"refs/factory/{ns}/t{ticket_id}/*", namespace=ns)
            if t == ticket_id and (upto_generation is None or g <= upto_generation)]
    return delete_refs_sync(repo_url, refs)


async def cleanup_refs(repo_url: Optional[str], ticket_id: int, upto_generation: Optional[int] = None) -> int:
    try:
        store = store_for(repo_url, create=False)
        if not store:
            return 0
        ns = await namespace()
        return await asyncio.to_thread(lambda: cleanup_refs_sync(store, ticket_id, upto_generation,
                                                                 namespace=ns))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Resume] ticket %s: snapshot cleanup failed (%s)", ticket_id, exc)
        return 0


def stale_refs(refs: List[tuple], tickets: Dict[int, tuple]) -> List[str]:
    """Pure: which snapshot refs no run can still use. `tickets` = {id: (status, generation)}.
    Every ref of a ticket still PROCESSING/REGISTERED is kept, whatever its generation:
    `decide` resumes from the latest earlier generation that left a journal, which need not be
    the previous one (a run that died before journaling anything is skipped over) — a sweep
    keyed on "current − 1" deleted the very ref a run was about to restore (review). Those
    refs go when that ticket's run ends (`cleanup_refs`, up to its generation) or it leaves
    the queue. Refs of finished, failed, canceled or deleted tickets go."""
    out = []
    for ref, tid, gen in refs:
        row = tickets.get(tid)
        if row is None or row[0] not in ("PROCESSING", "REGISTERED"):
            out.append(ref)
    return out


async def sweep_refs() -> int:
    """Hourly (scheduler): delete snapshot refs nothing can use any more, in the snapshot
    store (the factory's own, or each project's remote in `origin` mode). Catches every path the per-run cleanup misses — reconciled completions, a crash
    before cleanup, deleted tickets, the switch turned off, a failed delete. Runs whether or
    not resuming is on (refs from when it was on still need to go)."""
    from sqlalchemy import bindparam, text as sql_text
    from app.models.database import async_session_maker
    try:
        async with async_session_maker() as db:
            repos = [r[0] for r in (await db.execute(sql_text(
                "SELECT DISTINCT repository_url FROM projects WHERE repository_url IS NOT NULL "
                "AND repository_url <> ''"))).fetchall()]
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Resume] sweep: projects unreadable (%s)", exc)
        return 0
    deleted = 0
    try:
        ns = await namespace(create=False)   # read-only: a factory that never resumed writes nothing
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Resume] sweep: namespace unreadable (%s)", exc)
        return 0
    if not ns:
        return 0
    stores: List[str] = []
    for r in repos:   # resolved per repo: one bad setting/URL must not stop the whole sweep
        try:
            st = store_for(r, create=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[Resume] sweep: no store for %s (%s)", r, exc)
            continue
        if st and st not in stores:
            stores.append(st)
    for repo in stores:   # one local store for every project, or each project's remote ("origin")
        try:
            refs = await asyncio.to_thread(lambda r=repo: list_refs_sync(r, namespace=ns))
            if refs:
                ids = sorted({t for _, t, _ in refs})
                async with async_session_maker() as db:
                    rows = (await db.execute(sql_text(
                        "SELECT id, status, run_generation FROM tickets WHERE id IN :ids").bindparams(
                        bindparam("ids", expanding=True)), {"ids": ids})).fetchall()
                tickets = {int(r[0]): (str(r[1]), int(r[2] or 0)) for r in rows}
                deleted += await asyncio.to_thread(delete_refs_sync, repo, stale_refs(refs, tickets))
        except Exception as exc:  # noqa: BLE001 — one unreachable remote must not stop the sweep
            logger.warning("[Resume] sweep: %s skipped (%s)", repo, exc)
            continue
        if repo == owned_local_store():
            # Every hour, deleted or not: a depth-1 workspace doesn't know the store already holds
            # its base tree, so EVERY ticket's first snapshot sends the whole tree again (review:
            # +6 MB per ticket on a 6 MB tree, deduplicated only when a repack merges the packs —
            # auto-gc waits for 50 of them). Repacking hourly bounds the peak to about one hour of
            # tickets × the tree size. NOT `--prune=now`: racing a running ticket's push it
            # deleted objects that push still needed and corrupted the store (review: later pushes
            # on that base 121/127 failed). Plain gc keeps loose unreachable objects for git's
            # grace period (gc.pruneExpire, 2 weeks by pack/object mtime) — that window makes the
            # race a far narrower one, not an impossible one.
            try:
                g = await asyncio.to_thread(subprocess.run, ["git", "-C", repo, "gc", "-q"],
                                            capture_output=True, text=True, timeout=GC_TIMEOUT)
                if g.returncode != 0:
                    logger.warning("[Resume] sweep: gc of %s failed (%s)", repo, (g.stderr or "").strip()[:200])
            except Exception as exc:  # noqa: BLE001
                logger.warning("[Resume] sweep: gc of %s failed (%s)", repo, exc)
    if deleted:
        logger.info("[Resume] sweep: deleted %d stale snapshot ref(s)", deleted)
    return deleted
