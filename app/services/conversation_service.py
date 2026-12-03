"""Conversational AI service (pilot).

Multi-turn chat backed by the `claude` CLI (no Anthropic API / no token cost).
Streams the reply token-by-token by parsing the CLI's stream-json output, and
can create a ticket from the conversation when the user confirms.

Verified CLI invocation (claude 2.1.169):
    claude --print --output-format stream-json --include-partial-messages \
           --verbose --dangerously-skip-permissions --model <m>
Text deltas arrive as:
    {"type":"stream_event","event":{"type":"content_block_delta",
       "delta":{"type":"text_delta","text":"..."}}}

The model is told to append a ```ticket-action {json}``` block ONLY when the
user confirms registration. We stream raw text (the frontend hides that block
by truncating display at the fence) and, after the turn, parse the block to
create the ticket.
"""

import asyncio
import json
import logging
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import AsyncGenerator, Optional

from sqlalchemy import select

from app.core import workspace_paths
from app.core.config import settings
from app.models import (
    async_session_maker, Conversation, ConversationMessage, Project,
    Ticket, TicketCategory, TicketStatus,
)

logger = logging.getLogger(__name__)

# Rolling context window: keep the most recent messages verbatim; older turns
# that scroll out are folded into Conversation.summary (short-term memory).
HISTORY_LIMIT = 40      # min verbatim recent messages always kept
SUMMARIZE_BATCH = 20    # fold this many oldest-out-of-window messages at a time

# Cheap repo awareness: fetch project_structure.md via the GitHub Contents API
# (single request, no clone). Cached briefly to avoid refetching every turn.
_STRUCT_CACHE: dict = {}  # project_id -> (fetched_at, content_or_None)
_STRUCT_TTL = 300  # seconds
_STRUCT_MAX_CHARS = 8000

# 디자인 토큰 CSS (lightweight 모드 전용). 순서·의미는
# `design_rules_service._CANDIDATE_PATHS` 와 같다 — 앱 소스가 먼저, 구현 전 디자인
# 산출물(`documents/shared.css`)이 마지막.
_TOKENS_CSS_PATHS = (
    "src/app/globals.css",
    "src/styles/globals.css",
    "app/globals.css",
    "styles/globals.css",
    "documents/shared.css",
)
_TOKENS_CSS_CACHE: dict = {}  # project_id -> (fetched_at, css_or_None, label_or_None)
_TOKENS_CSS_MAX_CHARS = 20000


async def _fetch_repo_file(repo_url: str, branch: Optional[str], rel_path: str,
                           max_chars: int) -> Optional[str]:
    """Fetch one file from the repo via the GitHub Contents API, or None.

    Uses the `gh` CLI (authenticated on both local and server — no token env var
    needed; these repos are private). Failure is non-fatal (returns None).
    """
    m = re.search(r"github\.com[:/]+([^/]+)/([^/]+?)(?:\.git)?/?$", repo_url or "")
    if not m:
        return None
    path = f"repos/{m.group(1)}/{m.group(2)}/contents/{rel_path}"
    if branch:
        path += f"?ref={branch}"
    try:
        proc = await asyncio.create_subprocess_exec(
            "gh", "api", path, "-H", "Accept: application/vnd.github.raw",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, _err = await asyncio.wait_for(proc.communicate(), timeout=15)
        if proc.returncode == 0 and out:
            return out.decode("utf-8", "replace")[:max_chars]
    except Exception as e:
        logger.warning(f"repo file fetch (gh) failed for {rel_path}: {e}")
    return None


async def _fetch_project_structure(project_id: int, repo_url: str, branch: Optional[str]) -> Optional[str]:
    """Fetch the repo's project_structure.md (architecture/tech-stack doc), or None."""
    cached = _STRUCT_CACHE.get(project_id)
    if cached and (time.time() - cached[0]) < _STRUCT_TTL:
        return cached[1]
    content = await _fetch_repo_file(repo_url, branch, "project_structure.md", _STRUCT_MAX_CHARS)
    _STRUCT_CACHE[project_id] = (time.time(), content)
    return content


async def _fetch_design_tokens_css(project_id: int, repo_url: str,
                                   branch: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """lightweight 모드에서 디자인 토큰을 읽기 위해 CSS 한 개를 가져온다.

    코드 분석 모드는 클론이 있어 `design_rules_service.find_tokens_file` 이 저장소를 직접
    훑지만, lightweight 는 클론이 없다. 그렇다고 토큰을 못 주면 "이 프로젝트 메인 색이
    뭐야?" 같은 가장 흔한 디자인 질문에 답할 수가 없다. 그래서 구조 문서와 **같은 방식**으로
    (gh api, 요청 1회) 관례 경로를 순서대로 시도한다.

    경로 순서·의미는 `design_rules_service._CANDIDATE_PATHS` 와 같다. 다만 여기서는
    `src/**/*.css` 전수 훑기를 할 수 없으므로(요청이 폭증한다) 관례 경로 + 구현 전
    디자인 산출물까지만 본다. Returns ``(css_text, label)`` — 못 찾으면 ``(None, None)``.
    """
    cached = _TOKENS_CSS_CACHE.get(project_id)
    if cached and (time.time() - cached[0]) < _STRUCT_TTL:
        return cached[1], cached[2]

    css = label = None
    for rel in _TOKENS_CSS_PATHS:
        text = await _fetch_repo_file(repo_url, branch, rel, _TOKENS_CSS_MAX_CHARS)
        if text and ":root" in text:
            css, label = text, rel
            break
    _TOKENS_CSS_CACHE[project_id] = (time.time(), css, label)
    return css, label

_CLAUDE_BASE_ARGS = [
    "claude", "--print",
    "--output-format", "stream-json",
    "--include-partial-messages",
    "--verbose",
    "--dangerously-skip-permissions",
    # Chat is read-only by contract, but "읽기 전용" in the prompt did not hold: a
    # code-mode turn asked to "방법2로 해줘" edited PatientList.tsx/.module.css in the
    # clone and reported "수정했습니다" — work that reaches no repository and no ticket
    # (alpha conv 28). Deny the edit tools outright. Write stays allowed: that is how
    # the deliverable-file capture (CSV exports) works, and it creates new files
    # rather than silently rewriting source.
    # (deny list only — measured: with Edit denied the model simply rewrote the file
    # with Write, so this raises the bar but is NOT the guarantee. The guarantee is
    # _revert_tracked_changes() after the turn. "MultiEdit" is left out on purpose:
    # this CLI has no such tool and warns "matches no known tool".)
    "--disallowedTools", "Edit,NotebookEdit",
]

# asyncio's default StreamReader buffer is 64KB. A single stream-json line can
# blow past that when the model reads a large attachment (e.g. a 169-page PDF
# tool_result on one line), making readline() raise LimitOverrunError and
# aborting the whole turn. Raise the buffer so realistic tool_result lines fit.
_STREAM_LIMIT = 16 * 1024 * 1024  # 16 MB

# Matches the trailing ```ticket-action { ... }``` directive.
TICKET_ACTION_RE = re.compile(r"```ticket-action\s*(\{.*?\})\s*```", re.DOTALL)
TICKET_ACTION_MARKER = "```ticket-action"

# Kill the turn if the CLI emits nothing for this long (cold-start + thinking headroom).
_SILENCE_TIMEOUT = 180

# In code mode the CLI can grep/read for minutes without emitting a text delta.
# Nothing would reach the browser during that window and the SSE connection would
# be dropped as idle (proxies cut at ~60s), so beat this often to keep it open.
_HEARTBEAT_INTERVAL = 15
# How long a chat turn may wait for a slot under the fleet's in-flight cap
# (FACTORY_LLM_MAX_INFLIGHT, off by default). Tickets wait up to 10 minutes; a chat turn
# waits silently here, and the proxy cuts an idle SSE connection at ~60s.
_CHAT_ADMIT_TIMEOUT = 30

# ⚠️ The read loop above is not the only place a turn goes quiet. Everything AFTER
# it — output capture, ticket generation, the read-only revert — ran with the stream
# emitting nothing at all, so a turn that ended in a ticket registration faced the
# very ~60s proxy cut this heartbeat exists to survive. Measured on conversation 35 /
# project 93 (2026-08-25): generation that took 27s survived; at 59s the browser was
# already gone — and THAT turn had produced a complete ticket JSON, which was then
# discarded, so the user saw a red error and got no ticket. 7 of 14 turns died this
# way that day (8/23: 5 of 14), against 1-5% on conversation 33, whose turns rarely
# register anything. That asymmetry is the whole bug report: "무거운 작업일 때 오류가
# 난다" = "티켓을 등록하는 턴이 길다". `beats_until` below covers those windows.

# Bound on the chat's ticket generation, on top of the beats. The phase's own
# watchdog is 600s — sized for ticket EXECUTION, not for a person watching a chat
# window — and two of the three failing turns that day produced no CLI output at
# all, so without a bound they would have sat silent for ten minutes and still
# yielded nothing. Past this we fall back to the raw agreed spec, so the user gets
# a ticket instead of a dead end. Observed successful generations: 27s and 59s.
CHAT_TICKET_GEN_TIMEOUT = 240

# Background work that must outlive the request that started it. The set holds a
# reference so the loop cannot GC a task mid-flight.
_DETACHED_TASKS: set = set()


def _on_detached_done(task: asyncio.Task) -> None:
    _DETACHED_TASKS.discard(task)
    # ⚠️ Retrieve the exception. An unretrieved one makes asyncio log "Task exception
    # was never retrieved" at ERROR on GC — and #222 just made ERROR a signal again,
    # so a detached task whose caller went away must not spend that budget. Every
    # call site handles its own failure (`.result()` re-raises into the caller's
    # try/except; `finish_interrupted_turn` guards internally), so this stays silent
    # at INFO and only whispers for orphan diagnosis.
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.debug(f"[Chat] detached task ended with {exc!r} (handled by its caller)")


def detach(coro) -> asyncio.Task:
    """Run `coro` independently of the caller's cancellation."""
    task = asyncio.ensure_future(coro)
    _DETACHED_TASKS.add(task)
    task.add_done_callback(_on_detached_done)
    return task


def elapsed_text(seconds: float) -> str:
    secs = max(0, int(seconds))
    return f"{secs // 60}분 {secs % 60}초" if secs >= 60 else f"{secs}초"


async def beats_until(task: asyncio.Task, label: str, started_at: float):
    """Yield keepalive beats while `task` runs; return once it settles.

    `task` is shielded deliberately: a browser that disappears mid-beat must NOT
    abort work already in flight — discarding a finished ticket is precisely the
    failure this function exists to end. The caller inspects the task itself for
    the result or the exception.
    """
    while not task.done():
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=_HEARTBEAT_INTERVAL)
        except asyncio.TimeoutError:
            yield {"type": "ping"}
            yield {"type": "status",
                   "message": f"{label}… ({elapsed_text(time.monotonic() - started_at)})"}
        except Exception:
            return  # settled with an error; the caller reads task.exception()


# Tool name -> what to show the user while it runs.
_TOOL_LABELS = {
    "Grep": "코드 검색 중",
    "Glob": "파일 찾는 중",
    "Read": "파일 읽는 중",
    "Bash": "명령 실행 중",
    "Edit": "파일 수정 중",
    "Write": "파일 작성 중",
    "WebFetch": "웹 문서 확인 중",
    "WebSearch": "웹 검색 중",
    "Task": "하위 작업 실행 중",
}


def _model() -> str:
    from app.services.model_alias import resolve_model_alias
    m = (settings.claude_model or "").strip()
    return resolve_model_alias(m if m and m != "default" else "sonnet")


# --- Code mode: on-demand per-conversation repo clone --------------------------
# When the user opts in ("🔍 코드 분석"), we shallow-clone the project repo once
# per conversation under isolated_workspaces/chat_{id}/main and run the turn with
# cwd=clone, so Claude can Grep/Read/Bash the actual source (and query the live
# dev DB). Big files (2600+ lines) are handled by Grep-first/partial-Read instead
# of being injected wholesale into the prompt — avoids blowing the context window.
# Anchored to the shared workspace root (outside the repo) — a clone inside the repo
# makes the CLI load the factory's own CLAUDE.md as ancestor memory. See
# app/core/workspace_paths.py.
_WORKSPACES_DIR = workspace_paths.ISOLATED_WORKSPACES_DIR
_CLONE_FRESH_TTL = 600  # re-pull a reused clone if older than this (seconds)
_clone_locks: dict = {}            # conversation_id -> asyncio.Lock (serialize clone/pull)
_clone_refreshed_at: dict = {}     # conversation_id -> last clone/pull epoch


def _clone_lock(conversation_id: int) -> asyncio.Lock:
    lock = _clone_locks.get(conversation_id)
    if lock is None:
        lock = asyncio.Lock()
        _clone_locks[conversation_id] = lock
    return lock


def _git_pull_ff(target: str) -> bool:
    """Fast-forward the clone to latest; failure is non-fatal (stale clone kept)."""
    try:
        r = subprocess.run(
            ["git", "-C", target, "pull", "--ff-only"],
            capture_output=True, text=True, timeout=120,
        )
        return r.returncode == 0
    except Exception as e:
        logger.warning(f"chat clone pull failed ({target}): {e}")
        return False


async def ensure_conversation_clone(conversation_id: int, project: Optional[Project]) -> Optional[str]:
    """Return a path to this conversation's repo clone (cloning on first use), or None.

    Reuses isolated_git_service._clone_repo (shallow depth=1, gh-authenticated).
    Same-conversation later turns reuse the clone; if it's older than
    _CLONE_FRESH_TTL it's fast-forwarded. Any failure returns None so the caller
    falls back to the lightweight (no-clone) mode.
    """
    if not project or not getattr(project, "repository_url", None):
        return None
    base = _WORKSPACES_DIR / f"chat_{conversation_id}"
    target = base / "main"
    async with _clone_lock(conversation_id):
        if (target / ".git").exists():
            last = _clone_refreshed_at.get(conversation_id, 0)
            if time.time() - last > _CLONE_FRESH_TTL:
                if await asyncio.to_thread(_git_pull_ff, str(target)):
                    _clone_refreshed_at[conversation_id] = time.time()
            return str(target)
        try:
            base.mkdir(parents=True, exist_ok=True)
            from app.services.isolated_git_service import isolated_git_service
            ok = await asyncio.to_thread(
                isolated_git_service._clone_repo,
                project.repository_url, target, project.repository_branch,
            )
        except Exception as e:
            logger.warning(f"chat clone failed (conv={conversation_id}): {e}")
            ok = False
        if not ok:
            shutil.rmtree(base, ignore_errors=True)
            return None
        _clone_refreshed_at[conversation_id] = time.time()
        logger.info(f"[Chat] cloned repo for conversation {conversation_id} -> {target}")
        return str(target)


def cleanup_conversation_clone(conversation_id: int) -> None:
    """Remove a conversation's clone dir + bookkeeping (on delete)."""
    shutil.rmtree(_WORKSPACES_DIR / f"chat_{conversation_id}", ignore_errors=True)
    _clone_refreshed_at.pop(conversation_id, None)
    _clone_locks.pop(conversation_id, None)


# Persisted chat attachments (history-preview copies). Mirror of ATTACH_ROOT in
# app/api/conversations.py — attachments can be up to 500 MB each, so unlike the
# per-turn scratch dir (auto-removed) these need a periodic TTL sweep.
_ATTACH_ROOT = Path("conversation_attachments")


async def cleanup_old_attachments(older_than_days: int = 30) -> dict:
    """Periodic cleanup: delete persisted chat attachment files older than N days.

    Sweeps by **file mtime** (not conversation age) so stale large files are
    reclaimed even inside still-active conversations. Conversation/message rows
    are preserved; only the files are removed. A message's attachment metadata
    may then reference a deleted file — the UI fetch endpoint simply 404s on it
    (old previews expire), same trade-off as the question-attachment cleanup.

    Returns a summary dict with counts (for logging / API response).
    """
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    cutoff_ts = (
        datetime.now(ZoneInfo("Asia/Seoul")) - timedelta(days=older_than_days)
    ).timestamp()

    deleted_files = 0
    freed_bytes = 0
    removed_dirs = 0
    errors: list = []

    for _root in (_ATTACH_ROOT, _OUTPUTS_ROOT):
        if not _root.exists():
            continue
        for cid_dir in _root.iterdir():
            if not cid_dir.is_dir():
                continue
            for f in cid_dir.iterdir():
                try:
                    if not f.is_file():
                        continue
                    if f.stat().st_mtime >= cutoff_ts:
                        continue
                    size = f.stat().st_size
                    f.unlink()
                    deleted_files += 1
                    freed_bytes += size
                except Exception as e:  # noqa: BLE001
                    errors.append(f"{f}: {e}")
                    logger.warning(f"[ChatAttachment] Cleanup failed for {f}: {e}")
            # Remove the conversation dir if it ended up empty.
            try:
                if not any(cid_dir.iterdir()):
                    cid_dir.rmdir()
                    removed_dirs += 1
            except Exception:  # noqa: BLE001
                pass

    summary = {
        "deleted_files": deleted_files,
        "removed_dirs": removed_dirs,
        "freed_bytes": freed_bytes,
        "freed_mb": round(freed_bytes / (1024 * 1024), 2),
        "older_than_days": older_than_days,
        "errors": errors,
    }
    logger.info(
        f"[ChatAttachment] Cleanup done: {deleted_files} files, "
        f"{summary['freed_mb']} MB freed, {removed_dirs} empty dirs removed, "
        f"errors={len(errors)}"
    )
    return summary


# --- Referenced ticket injection (parity with 질문하기) --------------------------
# When the user's message cites tickets by #N, inject those full ticket DB records
# as ground truth — the same records questions._load_referenced_tickets uses. Chat
# only injected recent ticket *titles*; a specific "#N은 왜 실패했어?" couldn't see
# the real record (ticket data lives in the DB, so code_mode grep can't find it).
_MAX_REFERENCED_TICKETS = 5
_TICKET_REF_PATTERNS = [
    re.compile(r'#\s*(\d+)'),
    re.compile(r'티켓\s*#?\s*(\d+)'),
    re.compile(r'(\d+)\s*번\s*티켓'),
    re.compile(r'(\d+)\s*번'),
    re.compile(r'ticket\s*#?\s*(\d+)', re.IGNORECASE),
]
_TICKET_REF_LIST_PATTERN = re.compile(r'\d+(?:\s*[,、]\s*\d+)+\s*번')
_TICKET_REF_LIST_NUM = re.compile(r'\d+')


def _extract_ticket_ids(text: str) -> list:
    """Order-preserving, de-duplicated ticket IDs cited in free-form text."""
    if not text:
        return []
    seen: list = []
    for match in _TICKET_REF_LIST_PATTERN.finditer(text):
        for num in _TICKET_REF_LIST_NUM.findall(match.group(0)):
            try:
                tid = int(num)
            except ValueError:
                continue
            if tid > 0 and tid not in seen:
                seen.append(tid)
    for pattern in _TICKET_REF_PATTERNS:
        for match in pattern.finditer(text):
            try:
                tid = int(match.group(1))
            except (ValueError, IndexError):
                continue
            if tid > 0 and tid not in seen:
                seen.append(tid)
    return seen


async def _referenced_tickets_section(user_text: str, project_id: int) -> str:
    """Full DB records for tickets cited by #N (project + connected project),
    rendered via the same builder 질문하기 uses. '' if none / on error."""
    ids = _extract_ticket_ids(user_text)
    if not ids:
        return ""
    ids = ids[:_MAX_REFERENCED_TICKETS]
    try:
        async with async_session_maker() as db:
            project = (await db.execute(select(Project).where(Project.id == project_id))).scalars().first()
            allowed = {project_id}
            if project and project.connected_project_id:
                allowed.add(project.connected_project_id)
            rows = (await db.execute(
                select(Ticket).where(Ticket.id.in_(ids), Ticket.project_id.in_(allowed))
            )).scalars().all()
        by_id = {t.id: t for t in rows}
        records = []
        for tid in ids:
            t = by_id.get(tid)
            if not t:
                continue
            records.append({
                "id": t.id, "title": t.title, "description": t.description,
                "status": t.status.value if t.status else None,
                "category": t.category.value if t.category else None,
                "commit_hash": t.commit_hash, "commit_url": t.commit_url,
                "solution": t.solution, "failure_reason": t.failure_reason,
                "retry_count": t.retry_count, "project_id": t.project_id,
                "created_time": t.created_time.isoformat() if t.created_time else None,
                "updated_time": t.updated_time.isoformat() if t.updated_time else None,
            })
        if not records:
            return ""
        from app.services.claude_service import claude_service  # local: avoid circular import
        return claude_service._build_referenced_tickets_section(records)
    except Exception as e:
        logger.warning(f"[Chat] referenced ticket load failed: {e}")
        return ""


# --- Downloadable output files (code_mode, parity with 질문하기) -------------------
# After a code_mode turn, capture any deliverable file Claude wrote into the clone
# (e.g. a CSV export) so the UI can offer it as a browser download — same capability
# as questions.capture_output_files. The chat clone is REUSED across turns, so we
# diff against a pre-turn untracked snapshot to only take THIS turn's new files.
_OUTPUTS_ROOT = Path("conversation_outputs")
_MAX_OUTPUT_FILES = 10
_MAX_OUTPUT_FILE_SIZE = 25 * 1024 * 1024  # 25 MB


def _list_untracked(cwd: str) -> set:
    """Set of untracked (git ls-files --others) paths in the clone; empty on error."""
    try:
        r = subprocess.run(
            ["git", "-C", cwd, "ls-files", "--others", "--exclude-standard", "-z"],
            capture_output=True, text=True, timeout=30,
        )
        return {p for p in r.stdout.split("\0") if p.strip()}
    except Exception as e:
        logger.warning(f"[Chat] untracked snapshot failed ({cwd}): {e}")
        return set()


def _is_chat_clone(path: str) -> bool:
    """True only for a directory under the shared workspaces root.

    The scope belt for the revert below: `git checkout -- .` is destructive, so it
    may only ever be aimed at a chat clone. (Proven necessary the hard way — a test
    calling stream_turn with cwd="." wiped the factory checkout's own uncommitted
    work.)
    """
    try:
        root = Path(_WORKSPACES_DIR).resolve()
        p = Path(path).resolve()
        return p == root or root in p.parents
    except Exception:
        return False


def _revert_tracked_changes(cwd: str) -> list:
    """Undo edits a chat turn made to tracked files; return the paths reverted.

    The clone is a scratch reading room, not a workspace — nothing here is ever
    committed or pushed. Left in place an edit is worse than useless: the user is
    told work happened when it didn't, and the next turn re-reads the mutated file
    as if it were the repository. Untracked files are left alone (that is the
    deliverable-output feature). Best-effort: any failure returns [].
    """
    if not _is_chat_clone(cwd):
        logger.warning(f"[Chat] refusing to revert outside the workspaces root: {cwd}")
        return []
    try:
        r = subprocess.run(["git", "-C", cwd, "diff", "--name-only"],
                           capture_output=True, text=True, timeout=30)
        changed = [p for p in r.stdout.splitlines() if p.strip()]
        if changed:
            subprocess.run(["git", "-C", cwd, "checkout", "--", "."],
                           capture_output=True, text=True, timeout=60)
        return changed
    except Exception as e:
        logger.warning(f"[Chat] revert of tracked changes failed ({cwd}): {e}")
        return []


def capture_conversation_outputs(conversation_id: int, working_dir: str, before: set) -> list:
    """Capture files Claude newly created this turn — untracked AND not in `before`
    (the pre-turn snapshot; prior turns' outputs persist as untracked and must be
    excluded). Stored under conversation_outputs/{cid}/ with a uuid-prefixed name to
    avoid cross-turn collisions. Returns [{filename, display, size, content_type}]."""
    from app.services.question_attachment_storage import _safe_filename, _group_csv
    wd = Path(working_dir)
    if not wd.exists():
        return []
    new = _list_untracked(working_dir) - (before or set())
    saved: list = []
    out_dir = None
    for rel in sorted(new):
        if rel.startswith(".imgs/") or "/.imgs/" in rel or rel.startswith(".git"):
            continue
        src = wd / rel
        if not src.is_file():
            continue
        try:
            if src.stat().st_size > _MAX_OUTPUT_FILE_SIZE:
                continue
        except OSError:
            continue
        if out_dir is None:
            out_dir = _OUTPUTS_ROOT / str(conversation_id)
            out_dir.mkdir(parents=True, exist_ok=True)
        display = _safe_filename(os.path.basename(rel))
        stored = f"{uuid.uuid4().hex[:8]}__{display}"
        dst = out_dir / stored
        try:
            shutil.copy2(src, dst)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[Chat] output copy failed {rel}: {e}")
            continue
        if display.lower().endswith(".csv"):
            _group_csv(dst)  # blank repeated leading values so it reads grouped in Excel
        ctype = mimetypes.guess_type(display)[0] or "application/octet-stream"
        saved.append({"filename": stored, "display": display,
                      "size": dst.stat().st_size, "content_type": ctype})
        if len(saved) >= _MAX_OUTPUT_FILES:
            break
    if saved:
        logger.info(f"[Chat] conv={conversation_id}: captured {len(saved)} output file(s)")
    return saved


def cleanup_conversation_outputs(conversation_id: int) -> None:
    """Remove a conversation's captured output files (on conversation delete)."""
    shutil.rmtree(_OUTPUTS_ROOT / str(conversation_id), ignore_errors=True)


def build_db_env(project: Optional[Project]) -> Optional[dict]:
    """DB_* env for the project's live dev DB (read-only use), or None.

    Mirrors app.api.questions._build_deployed_db_info but returns the env dict
    directly and stays in the service layer (no api import). web projects with a
    provisioned dev Coolify app only; others get None (code-only, no DB).
    """
    if not project or getattr(project, "project_type", None) != "web":
        return None
    if not getattr(project, "dev_coolify_app_uuid", None):
        return None
    try:
        from app.services.cd_client_service import CDClient
        dev = CDClient.ENV_CONFIG.get("dev", {})
    except Exception:
        return None
    host = dev.get("DB_HOST")
    if not host:
        return None
    return {
        "DB_HOST": str(host),
        "DB_PORT": str(dev.get("DB_PORT", "3306")),
        "DB_USER": str(dev.get("DB_USER", "")),
        "DB_PASSWORD": str(dev.get("DB_PASSWORD", "")),
        "DB_NAME": f"p{project.id}_db",
    }


async def resolve_db_env(project: Optional[Project]) -> Optional[dict]:
    """`build_db_env` for this mode: Coolify → the dev app's DB; local mode → the project's
    local schema through the read-only account (local_app_db.chat_db_access)."""
    from app.services.deploy_mode import coolify_enabled

    from app.services.llm_trace import register_secret

    if coolify_enabled():
        env = build_db_env(project)
        if env:
            register_secret(env.get("DB_PASSWORD"))   # the model may echo it into its answer → trace
        return env
    from app.services import local_app_db

    info = await local_app_db.chat_db_access(project)
    if not info:
        return None
    register_secret(info.get("password"))
    env = {"DB_HOST": info["host"], "DB_PORT": str(info["port"]), "DB_USER": info["user"],
           "DB_PASSWORD": info["password"], "DB_NAME": info["database"]}
    if info.get("source_database"):
        env["SOURCE_DB_NAME"] = info["source_database"]       # an admin project's data lives there
    return env


def cli_result_from_line(line) -> Optional[dict]:
    """The CLI's closing stream-json line — `{"type":"result", "is_error", "result",
    "total_cost_usd", "usage", "num_turns", …}` — or None for any other line."""
    raw = line.decode("utf-8", "replace") if isinstance(line, (bytes, bytearray)) else line
    if '"result"' not in raw:
        return None
    try:
        obj = json.loads(raw)
    except Exception:
        return None
    return obj if isinstance(obj, dict) and obj.get("type") == "result" else None


def cli_error_from_line(line) -> Optional[str]:
    """The `error` an assistant stream-json line carries when the CLI failed the turn
    (e.g. `{"type":"assistant", "error": "rate_limit", "message": {…}}`), else None."""
    raw = line.decode("utf-8", "replace") if isinstance(line, (bytes, bytearray)) else line
    if '"error"' not in raw:
        return None
    try:
        obj = json.loads(raw)
    except Exception:
        return None
    if isinstance(obj, dict) and obj.get("type") == "assistant" and obj.get("error"):
        return str(obj["error"])
    return None


def api_retry_from_line(line) -> Optional[dict]:
    """The CLI's `{"type":"system","subtype":"api_retry", attempt, max_retries, retry_delay_ms,
    error_status, error}` line — emitted before it retries a failed API request (529 overloaded,
    rate limit, 5xx…; code.claude.com/docs/en/headless 「Handle API retries」) — else None."""
    raw = line.decode("utf-8", "replace") if isinstance(line, (bytes, bytearray)) else line
    if "api_retry" not in raw:
        return None
    try:
        obj = json.loads(raw)
    except Exception:
        return None
    if isinstance(obj, dict) and obj.get("type") == "system" and obj.get("subtype") == "api_retry":
        return obj
    return None


_RETRY_REASONS = {"overloaded": "모델 서버가 혼잡해", "rate_limit": "요청이 몰려", "server_error": "모델 서버 오류로"}


def api_retry_status(ev: dict) -> str:
    """The status line the user sees while the CLI waits to retry (it may wait up to ~32 s)."""
    why = _RETRY_REASONS.get(str(ev.get("error") or ""), "모델 호출이 실패해")
    attempt, total = ev.get("attempt"), ev.get("max_retries")
    count = f" ({attempt}/{total})" if isinstance(attempt, int) and isinstance(total, int) else ""
    return f"{why} 다시 시도하는 중{count}…"


# Appended to a turn the model did not finish, so the saved message — what a reload shows and
# what the next turn's history carries — says so instead of passing a cut-off answer as whole.
INTERRUPTED_NOTE = "⚠️ 이 응답은 모델 오류로 중간에 끊겨 완성되지 않았습니다."
NO_ANSWER_NOTE = "⚠️ 모델 오류로 응답을 받지 못했습니다."
TIMEOUT_NOTE = "⚠️ 응답이 지연되어 중간에 중단되었습니다."    # our silence watchdog, not the model
SHUTDOWN_NOTE = "⚠️ 서버 재시작으로 응답이 중간에 끊겼습니다."
SHUTDOWN_MESSAGE = "서버가 재시작되어 응답이 중간에 끊겼습니다. 잠시 후 다시 보내 주세요."
SHUTDOWN_REFUSAL = "서버가 재시작하는 중이라 지금은 답할 수 없습니다. 잠시 후 다시 보내 주세요."

# ---- server shutdown -------------------------------------------------------------------------
# On SIGTERM uvicorn stops accepting and then WAITS for open connections before the lifespan
# shutdown runs. A chat answer still streaming held that wait until stop.sh's SIGKILL at 25 s —
# the user saw the stream just stop, and the partial answer was never saved (measured 2026-10-19).
# Now the signal first kills every chat CLI: its turn ends like a failed one (a retryable error,
# the partial answer saved with SHUTDOWN_NOTE, a ticket-action dropped), the connection closes,
# and uvicorn's wait ends in seconds. A turn not yet at its CLI is refused in-band.
_shutting_down = False
_live_turn_procs: dict = {}         # id(proc) -> the chat CLIs streaming now (by id: test doubles are unhashable)
_shutdown_killed: set = set()        # id() of the ones begin_shutdown killed (their turn ends as "server_shutdown")


def shutting_down() -> bool:
    return _shutting_down


def begin_shutdown() -> int:
    """Kill every chat CLI and refuse new turns. Idempotent; returns how many it killed."""
    global _shutting_down
    _shutting_down = True
    killed = 0
    for key, proc in list(_live_turn_procs.items()):
        if key in _shutdown_killed:
            continue
        try:
            proc.kill()
        except Exception:  # noqa: BLE001 — already exited on its own: its turn ends as it ended
            continue
        _shutdown_killed.add(key)
        killed += 1
    if killed:
        logger.warning(f"[Chat] server shutdown: ended {killed} streaming turn(s)")
    return killed


def install_shutdown_hook(loop) -> bool:
    """Run `begin_shutdown` in front of the server's own SIGTERM / SIGINT handlers.

    Called from the lifespan startup: uvicorn has installed its handlers by then
    (`Server.capture_signals` wraps the whole serve) and restores its originals on exit, so this
    wrapper lives exactly as long as the server. The handler only schedules — it runs between
    bytecodes on the main thread, and the kill happens on the loop."""
    if threading.current_thread() is not threading.main_thread():
        return False
    installed = False
    for sig in (signal.SIGTERM, signal.SIGINT):
        prev = signal.getsignal(sig)
        if not callable(prev):
            continue

        def handler(signum, frame, _prev=prev):
            try:
                loop.call_soon_threadsafe(begin_shutdown)
            except RuntimeError:        # loop already closed — never swallow the signal itself
                pass
            finally:
                _prev(signum, frame)

        signal.signal(sig, handler)
        installed = True
    return installed


def turn_failure_message(*, rate_limited: bool, last_retry: Optional[dict], partial: bool) -> str:
    """What the user sees when the CLI ended the turn as a failure after streaming began —
    the HTTP status (200) is long gone, so it travels as an in-band `error` event."""
    if rate_limited:
        why = "Claude 사용량 한도에 걸려"
    elif last_retry and last_retry.get("error") == "overloaded":
        why = "모델 서버가 혼잡해 자동 재시도 후에도"
    else:
        why = "모델 오류로"
    where = "응답이 중간에 끊겼습니다" if partial else "응답을 받지 못했습니다"
    return f"{why} {where}. 잠시 후 다시 보내 주세요."


def gateway_refusal_message(refused) -> str:
    """What the user sees when the LLM gateway does not admit a chat turn."""
    if refused.kind == "cooldown":
        when = refused.until.strftime("%H:%M") if getattr(refused, "until", None) else None
        return (f"Claude 사용량 한도에 걸려 {when}까지 AI 호출을 쉬고 있습니다. 그 이후에 다시 시도해 주세요."
                if when else "Claude 사용량 한도에 걸려 AI 호출을 잠시 쉬고 있습니다. 잠시 후 다시 시도해 주세요.")
    return "지금 AI 작업이 몰려 있어 응답을 시작하지 못했습니다. 잠시 후 다시 시도해 주세요."


def tool_use_from_line(line: str) -> Optional[str]:
    """Return the tool name when a stream-json line starts a tool_use block, else None.

    Matches: {"type":"stream_event","event":{"type":"content_block_start",
              "content_block":{"type":"tool_use","name":"Grep", ...}}}
    Used to surface a "코드 탐색 중…" status while Claude greps/reads (no text
    deltas arrive during tool use, so the bubble would otherwise look stalled).
    """
    try:
        obj = json.loads(line)
    except Exception:
        return None
    if obj.get("type") != "stream_event":
        return None
    ev = obj.get("event", {})
    if ev.get("type") != "content_block_start":
        return None
    cb = ev.get("content_block", {})
    if cb.get("type") != "tool_use":
        return None
    return cb.get("name") or "tool"


async def _summarize(existing_summary: Optional[str], folded_text: str) -> Optional[str]:
    """Fold older turns into a compact running summary via a one-shot claude call.

    Uses haiku: this is a cheap, frequent helper (summarize scrolled-out turns).
    The CLI plan's rate-limit budget is shared across models, so keeping this off
    sonnet leaves more headroom for the main reply and ticket execution.
    """
    prompt = (
        "다음은 한 대화에서 오래되어 맥락 창 밖으로 밀려난 부분입니다. 한국어로 간결히 요약하세요. "
        "기존 요약이 있으면 통합해 갱신하되, 핵심 결정·요청·합의·맥락만 bullet로 250단어 이내로 유지하세요. "
        "요약문만 출력하세요.\n\n"
        f"[기존 요약]\n{existing_summary or '(없음)'}\n\n"
        f"[추가로 요약할 대화]\n{folded_text}\n\n[갱신된 요약]"
    )
    from app.services import llm_gateway

    try:
        text = await llm_gateway.oneshot_text(prompt, phase_name="chat_summary", model="haiku", timeout=120)
        return text or existing_summary
    except Exception as e:
        logger.warning(f"summarize failed: {e}")
        return existing_summary


async def prepare_history(conversation_id: int, exclude_msg_id: int) -> tuple:
    """Return (summary, history) applying the rolling window.

    history = messages after the summarized point, kept verbatim (excluding the
    just-added user message). When that verbatim set grows past
    HISTORY_LIMIT + SUMMARIZE_BATCH, the oldest SUMMARIZE_BATCH messages are
    folded into the conversation's running summary.
    """
    async with async_session_maker() as db:
        conv = (await db.execute(select(Conversation).where(Conversation.id == conversation_id))).scalars().first()
        if conv is None:
            return None, []
        summary = conv.summary
        upto = conv.summarized_upto_id or 0
        rows = (await db.execute(
            select(ConversationMessage).where(
                ConversationMessage.conversation_id == conversation_id,
                ConversationMessage.id > upto,
                ConversationMessage.id != exclude_msg_id,
            ).order_by(ConversationMessage.id)
        )).scalars().all()

        if len(rows) > HISTORY_LIMIT + SUMMARIZE_BATCH:
            fold = rows[:SUMMARIZE_BATCH]
            folded_text = "\n".join(
                f"{'사용자' if m.role == 'user' else '어시스턴트'}: {m.content or ''}" for m in fold
            )
            new_summary = await _summarize(summary, folded_text)
            # Only advance the pointer (drop those turns from the verbatim window)
            # if the summary actually captured them. On failure _summarize returns
            # the unchanged summary -> keep the turns verbatim and retry next turn,
            # so context is never silently lost.
            if new_summary and new_summary != summary:
                summary = new_summary
                conv.summary = summary
                conv.summarized_upto_id = fold[-1].id
                await db.commit()
                rows = rows[SUMMARIZE_BATCH:]

        history = [{"role": m.role, "content": m.content or ""} for m in rows]
    return summary, history


async def save_assistant_message(conversation_id: int, content: str, tool_event=None,
                                 rag_sources=None, output_files=None) -> None:
    """Persist one assistant turn (and touch the conversation's updated_time).

    Factored out of the route's `done` branch so the SAME write can run when the
    browser disappears mid-turn. Before this, the record existed only if the client
    was still listening — so a proxy cut erased an answer the CLI had already
    produced, and the user reloaded to find their question with no reply at all.
    """
    async with async_session_maker() as db:
        db.add(ConversationMessage(
            conversation_id=conversation_id, role="assistant", content=content,
            tool_event=tool_event, rag_sources=rag_sources, output_files=output_files,
        ))
        c = (await db.execute(
            select(Conversation).where(Conversation.id == conversation_id)
        )).scalars().first()
        if c:
            c.title = c.title  # no-op write to trigger onupdate
        await db.commit()


async def turn_already_landed(conversation_id: int, after_msg_id: Optional[int]) -> bool:
    """**이 턴**의 답변이 이미 저장됐는가 = 이 턴 사용자 메시지 바로 다음이 assistant 인가.

    ⚠️ "대화의 마지막 메시지가 assistant 인가" 로 물으면 안 된다. 그건 *아무 턴이나*
    착지했는지에 답하므로, 끊긴 턴 A 가 티켓 생성을 최대 300초 기다리는 사이 사용자가
    재전송해 턴 B 가 먼저 끝나면 참이 되어 **A 를 통째로 건너뛴다** — 답변은 사라지고
    A 가 만든 티켓은 대화 어디에도 안 보이는 고아가 된다. 유실은 이 절이 없애려는
    바로 그 침묵이라 방향이 정반대다.

    ⚠️ `id > after_msg_id AND role == 'assistant'` 로도 부족하다 — B 의 답변도 그
    조건을 만족한다. 결정적인 것은 **바로 다음** 한 건이다: 사용자 메시지는 스트림을
    열기 전에 저장되므로(`post_message`), 이 턴이 아직 착지하지 않았다면 그 다음은
    없거나 다음 턴의 user 다.

    판별 불가(`after_msg_id` 없음 · 조회 실패)는 **저장 쪽으로 기운다**: 중복은
    사용자가 보고 넘길 수 있지만 유실은 규명조차 안 된다.
    """
    if after_msg_id is None:
        return False
    try:
        async with async_session_maker() as db:
            nxt = (await db.execute(
                select(ConversationMessage)
                .where(ConversationMessage.conversation_id == conversation_id,
                       ConversationMessage.id > after_msg_id)
                .order_by(ConversationMessage.id).limit(1)
            )).scalars().first()
        return bool(nxt is not None and nxt.role == "assistant")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[Chat] turn-landed check failed conv={conversation_id}: {e}")
        return False


async def finish_interrupted_turn(conversation_id: int, content: str, ticket_task=None,
                                  rag_sources=None, output_files=None,
                                  after_msg_id: Optional[int] = None) -> None:
    """Land a turn whose client went away, ticket included.

    Runs detached from the request. If ticket generation was still in flight we wait
    for it here — it was shielded, so it is still running, and its result is what
    makes the reloaded conversation show "등록 완료 #N" instead of an answer that
    silently created a ticket nobody was told about.
    """
    ticket_event = None
    try:
        if ticket_task is not None:
            tickets = await asyncio.wait_for(ticket_task, timeout=CHAT_TICKET_GEN_TIMEOUT + 60)
            if tickets:
                ticket_event = {"ticket_id": tickets[0]["id"], "title": tickets[0]["title"]}
    except Exception as e:  # noqa: BLE001 — persist the answer even if the ticket failed
        logger.warning(f"[Chat] interrupted turn: ticket wait failed conv={conversation_id}: {e}")

    # ⚠️ 멱등: 이 사이에 정상 경로가 이미 답변을 저장했을 수 있다(취소가 `done` 의
    # 저장 직후·yield 직전에 떨어지면 라우트의 saved 플래그가 서지 않는다). 그 상태로
    # 한 번 더 쓰면 같은 턴의 어시스턴트 메시지가 두 개가 된다. ⚠️ 판별은 **이 턴**으로
    # 한정해야 한다 — 프런트의 "마지막 메시지가 assistant 인가" 를 서버에 그대로 옮기면
    # 재전송한 다음 턴이 먼저 끝났을 때 이 턴을 통째로 버린다. 이유는 `turn_already_landed`
    # docstring 에 있다.
    if await turn_already_landed(conversation_id, after_msg_id):
        logger.info(f"[Chat] interrupted turn already landed conv={conversation_id}, skipping")
        return

    body = (content or "").strip()
    note = "⚠️ 연결이 끊겨 화면에는 전달되지 못했지만, 아래 내용까지 처리됐습니다."
    try:
        await save_assistant_message(
            conversation_id, f"{body}\n\n{note}".strip() if body else note,
            tool_event={**(ticket_event or {}), "interrupted": True},
            rag_sources=rag_sources, output_files=output_files,
        )
        logger.warning(
            f"[Chat] interrupted turn persisted conv={conversation_id} "
            f"({len(body)} chars, ticket={(ticket_event or {}).get('ticket_id')})"
        )
    except Exception as e:  # noqa: BLE001
        logger.error(f"[Chat] failed to persist interrupted turn conv={conversation_id}: {e}")


async def _prepare_turn_context(project_id, user_text: str, prior_summary,
                                code_mode: bool, has_live_db: bool, cwd: str) -> tuple:
    """Everything the turn needs before the CLI starts → (rag_sources, system_context).

    Grouped into one awaitable so `beats_until` can cover it. Each piece is a network
    or DB round-trip (RAG embedding + a haiku relevance call, ticket lookups, live
    schema introspection, `gh api` fetches at 15s each) and they used to run back to
    back with nothing reaching the browser — a window where the user has not seen a
    single character yet, so a cut here reads as a pure failure.
    """
    rag_context, rag_sources = "", []
    if project_id:
        from app.services import rag_retrieval_service  # local import: avoid circular import
        rag_context, rag_sources = await rag_retrieval_service.retrieve_for_context(
            project_id, user_text
        )

    # 사용자가 #N 티켓을 언급하면 그 정본 레코드를 근거로 주입(질문하기와 동일).
    referenced_tickets_section = ""
    if project_id:
        referenced_tickets_section = await _referenced_tickets_section(user_text, project_id)

    system_context = await _build_system_context(
        project_id, prior_summary, code_mode=code_mode, has_live_db=has_live_db,
        rag_context=rag_context, referenced_tickets_section=referenced_tickets_section,
        user_text=user_text, cwd=cwd,
    )
    return rag_sources, system_context


def strip_ticket_action(text: str) -> str:
    """Remove the ticket-action directive (and trailing whitespace) from display/saved text."""
    return TICKET_ACTION_RE.sub("", text).rstrip()


def text_delta_from_line(line: str) -> Optional[str]:
    """Extract the assistant text delta from one stream-json line, or None.

    Matches: {"type":"stream_event","event":{"type":"content_block_delta",
              "delta":{"type":"text_delta","text":"..."}}}
    """
    try:
        obj = json.loads(line)
    except Exception:
        return None
    if obj.get("type") != "stream_event":
        return None
    ev = obj.get("event", {})
    if ev.get("type") != "content_block_delta":
        return None
    delta = ev.get("delta", {})
    if delta.get("type") != "text_delta":
        return None
    return delta.get("text", "")


# --- Turn discipline: the model must not write the user's side of the transcript --
# The prompt is a flat "[사용자] … [어시스턴트] …" transcript, so the model can simply
# keep going past its own turn: measured on alpha (conv 26, msg #322) it wrote
#     "…등록할까요?\n\n[사용자]\nㅇㅇ\n\n이대로 티켓을 등록할게요."
# plus a ticket-action block, and ticket #3039 was created off a confirmation the user
# never gave (#2939 and #3040 the same way). An instruction alone can't be trusted
# with this, so the stream is CUT at the fabricated marker: everything after it —
# including any ticket-action — is discarded and the turn ends on the question the
# user still has to answer.
_TURN_MARKERS = ("사용자", "어시스턴트", "Human", "Assistant", "User")
_TURN_MARKER_RE = re.compile(
    r"\n[ \t]{0,3}\[(?:" + "|".join(_TURN_MARKERS) + r")\][ \t]*(?:\n|\Z)"
)
_TURN_LEAD = 4  # emitted chars kept as context so a line-start match still anchors


def _could_grow_into_marker(tail: str) -> bool:
    """True if `tail` (starting at a '\n' or '[') might still become a turn marker."""
    t = tail
    if t.startswith("\n"):
        t = t[1:].lstrip(" \t")
    if not t:
        return True
    if not t.startswith("["):
        return False
    body = t[1:]
    return body.endswith("]") or any(m.startswith(body) for m in _TURN_MARKERS)


class TurnGuard:
    """Streaming filter that truncates the turn at a fabricated turn marker.

    feed() returns the text safe to emit right now; a tail that a later delta could
    still complete into a marker is withheld until then (or until flush()). Once
    `hit` is True the caller stops the CLI and drops the rest of the turn.
    """

    def __init__(self):
        self._buf = ""      # accepted but not yet emitted
        self._lead = "\n"   # tail of what was emitted (virtual line start to begin with)
        self.hit = False

    def feed(self, text: str) -> str:
        if self.hit:
            return ""
        self._buf += text
        probe = self._lead + self._buf
        m = _TURN_MARKER_RE.search(probe)
        if m:
            self.hit = True
            out = self._buf[:max(0, m.start() - len(self._lead))].rstrip()
            self._buf = ""
            return out
        # Withhold the shortest tail that could still grow into a marker, extended
        # back over the whitespace in front of it (so "…할까요?\n\n[사용자]" doesn't
        # leak its blank line before the cut).
        cands = [c for c in (probe.rfind("\n"), probe.rfind("[")) if c >= 0
                 and _could_grow_into_marker(probe[c:])]
        keep = 0
        if cands:
            cand = min(cands)
            while cand > 0 and probe[cand - 1].isspace():
                cand -= 1
            keep = min(len(self._buf), len(probe) - cand)
        out = self._buf[:len(self._buf) - keep] if keep else self._buf
        self._buf = self._buf[len(self._buf) - keep:] if keep else ""
        if out:
            self._lead = (self._lead + out)[-_TURN_LEAD:]
        return out

    def flush(self) -> str:
        out, self._buf = ("", "") if self.hit else (self._buf, "")
        return out


# --- Registration must follow a human "go" -------------------------------------
# A turn that ASKS "이대로 티켓 등록할까요?" and registers in the same breath is
# self-contradictory by construction, so the block is dropped unless the user's own
# last message was a go-ahead. Both conditions are required: the question alone would
# also suppress a legitimate "이대로 등록할게요. 더 필요한 게 있을까요?" turn. Replayed
# over the 36 tickets chat has created on alpha this blocks exactly the 3 reported
# incidents (#2939 / #3039 / #3040) and none of the other 33.
_ASK_TICKET_RE = re.compile(
    r"(등록|생성|만들|진행)[^\n]{0,12}?"
    r"(할까요|하까요|할까\?|드릴까요|해드릴까요|하시겠|해도\s*(될|괜찮)|괜찮을까요|하면\s*될까요|하실래요)"
)
# A short bare affirmative ("응", "ㅇㅇ", "오키오킹", "ok") answering that question.
# Length-capped so a real instruction that merely opens with "응 …" (measured: "응
# 3041에서 얘기했던 폰트사이즈 빼고는 …") is not read as a go-ahead, and each
# alternative ends on a lookahead so "네이버 로그인" can't pass as "네".
_AFFIRM_MAX_CHARS = 15
_AFFIRM_RE = re.compile(
    r"^(응+|웅+|엉+|어+|넹+|네+|넵+|예+|ㅇ+|ㅇㅋ+|ㅇㅈ|ㄱㄱ+|오케이*|오키+|ok(?:ay)?|yes|yep|yeah|y|그래+|그러자|"
    r"좋아+|좋습니다|좋아요|맞아+|맞아요|콜|고고|go|굿|good|진행|해줘+|해주세요|해봐|그렇게|그대로|이대로)"
    r"(?=$|[\s,.!?~@ㅋㅎ]|[가-힣]{0,3}$)",   # "오키"오킹, "응"@ 같은 꼬리 허용
    re.IGNORECASE,
)
# An explicit registration request anywhere in the message ("티켓 등록해줘",
# "등록까지 해줘"). The short filler window keeps "만들지 말고 삭제해줘" out.
_REGISTER_INTENT_RE = re.compile(
    r"(등록|만들|생성|올려|추가|진행)[^\n]{0,6}?(해\s*줘|해\s*주세요|해\s*주라|해\s*줄래|해\s*줘야|하자|합시다|"
    r"할게|해도\s*(돼|됩니다))"
    r"|티켓.{0,10}(등록|생성|만들|올려)|register"
)


def user_confirmed_ticket(user_text: str) -> bool:
    """True if the user's last message reads as a go-ahead to register."""
    t = (user_text or "").strip()
    if not t:
        return False
    if _REGISTER_INTENT_RE.search(t):
        return True
    return len(t) <= _AFFIRM_MAX_CHARS and bool(_AFFIRM_RE.match(t))


def ticket_action_is_premature(assistant_text: str, user_text: str) -> bool:
    """True if the model asked for confirmation and registered in the same turn."""
    return bool(_ASK_TICKET_RE.search(assistant_text or "")) and not user_confirmed_ticket(user_text)


def parse_ticket_action(text: str) -> Optional[dict]:
    """Return the parsed ticket-action dict if the model emitted one, else None."""
    m = TICKET_ACTION_RE.search(text)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except Exception as e:
        logger.warning(f"ticket-action JSON parse failed: {e}")
        return None
    if not isinstance(data, dict) or not data.get("title"):
        return None
    return data


_SCHEMA_CACHE: dict = {}  # project_id -> (fetched_at, section_or_None)
_SCHEMA_TTL = 300
_SCHEMA_MAX_CHARS = 12000


async def _fetch_db_schema(project_id: int) -> Optional[str]:
    """Introspect the project's live dev DB (p{id}_db) into a schema markdown
    section, so the chat can answer column/table questions accurately. None on
    any failure (no deployed DB, connection error)."""
    cached = _SCHEMA_CACHE.get(project_id)
    if cached and (time.time() - cached[0]) < _SCHEMA_TTL:
        return cached[1]
    section = None
    try:
        from app.services.db_ops_service import DbOpsService

        conn = await DbOpsService._connect(int(project_id))  # dev p{id}_db
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, COLUMN_KEY "
                    "FROM information_schema.columns WHERE TABLE_SCHEMA = DATABASE() "
                    "ORDER BY TABLE_NAME, ORDINAL_POSITION"
                )
                rows = await cur.fetchall()
        finally:
            conn.close()
        if rows:
            cols: dict = {}
            for tname, cname, ctype, ckey in rows:
                tag = " [PK]" if ckey == "PRI" else (" [idx]" if ckey == "MUL" else "")
                cols.setdefault(tname, []).append(f"{cname} {ctype}{tag}")
            body = "\n".join(f"- `{t}`({', '.join(cs)})" for t, cs in cols.items())
            if len(body) > _SCHEMA_MAX_CHARS:
                body = body[:_SCHEMA_MAX_CHARS] + "\n- … (생략)"
            section = (
                "## 현재 DB 스키마 (dev DB의 실제 테이블·컬럼)\n"
                "아래는 이 프로젝트 dev DB에 **실제로 존재하는** 테이블/컬럼입니다. "
                "DB·컬럼·스키마 관련 질문에는 추측하지 말고 이 목록을 근거로 정확히 답하세요.\n"
                f"{body}"
            )
    except Exception as e:
        logger.warning(f"db schema fetch failed (project={project_id}): {e}")
    _SCHEMA_CACHE[project_id] = (time.time(), section)
    return section


async def _build_system_context(
    project_id: Optional[int],
    prior_summary: Optional[str] = None,
    code_mode: bool = False,
    has_live_db: bool = False,
    rag_context: Optional[str] = None,
    referenced_tickets_section: Optional[str] = None,
    user_text: Optional[str] = None,
    cwd: Optional[str] = None,
) -> str:
    """System prompt: role, prior-conversation summary, project meta + recent tickets, ticket-action protocol.

    code_mode=True means the current working directory is a clone of the project
    repo: the assistant may Grep/Read/Bash to inspect the real source (and query
    the live dev DB read-only) instead of relying on the injected structure doc.

    ``user_text`` is this turn's message — it only gates whether the design section
    carries the full caps (see the design block below). ``cwd`` is the clone path in
    code_mode, used to read the project's design tokens straight off disk.
    """
    lines = [
        "당신은 dev-factory(자동 티켓 처리 시스템)의 개발 어시스턴트입니다.",
        "사용자와 한국어로 대화하며 프로젝트/기능/버그에 대해 답하고, 필요하면 개발 티켓 초안을 함께 잡습니다.",
    ]
    if code_mode:
        lines += [
            "현재 작업 디렉토리는 이 프로젝트 저장소의 클론입니다. 코드 질문에는 추측하지 말고 실제 소스를 직접 확인해 근거로 답하세요.",
            "탐색 규칙: 먼저 Grep으로 위치를 찾고, 해당 파일의 필요한 부분만 Read(offset/limit)하세요. "
            "큰 파일(수천 줄)을 통째로 Read하지 마세요 — 컨텍스트가 낭비됩니다. Bash도 사용할 수 있습니다.",
            "**소스 코드를 직접 고칠 수 없습니다.** 이 클론은 열람용이고 커밋·푸시되지 않으며 "
            "턴이 끝나면 변경이 되돌려집니다. 실제 저장소에 반영되는 경로는 **티켓 등록뿐**입니다. "
            "사용자가 수정을 요청하면(\"~로 해줘\", \"방법2로 해줘\") 파일을 고치려 하지 말고, "
            "바꿀 내용을 구체적으로 제시한 뒤 티켓으로 등록할지 물어보세요. "
            "\"수정했습니다/반영했습니다/고쳤습니다\"처럼 반영된 것처럼 말하지 마세요 — 반영되지 않습니다. "
            "소스 코드는 수정/생성/편집/커밋하지 마세요(읽기 전용 분석). "
            "다만 사용자가 파일/내보내기/다운로드를 명시적으로 요청하면(예: \"표로 정리해서 파일로\", 목록·스키마 덤프), "
            "작업 디렉토리에 **새 파일**로 산출물을 만드세요 — 자동으로 캡처되어 다운로드로 제공됩니다. "
            "산출물은 비개발자도 열 수 있는 **CSV(UTF-8)** 로 만들고(.sql/.xlsx 금지), 기술 타입은 쉬운 말로 옮기고 설명 컬럼을 포함하세요. "
            "서버 파일 경로만 답에 붙이지 말고 실제 파일을 쓰세요.",
        ]
    else:
        lines.append(
            "대화형 어시스턴트로만 행동하세요: 코드를 수정하거나 파일을 생성/편집하지 마세요. 첨부 이미지를 볼 때만 Read 도구를 쓰세요."
        )
    lines.append("")
    if prior_summary:
        lines.append(
            "## 이전 대화 요약 (오래되어 맥락 창 밖으로 밀려난 부분)\n"
            "아래는 이 대화의 앞부분 요약입니다. 맥락 유지를 위해 참고하세요.\n"
            f"{prior_summary}\n"
        )
    admin_source_id = None  # 어드민 프로젝트면 부모(소스) id — 티켓 등록 규약에 data_ownership 안내를 붙이는 스위치
    project_type = repo_url = repo_branch = None
    if project_id:
        try:
            async with async_session_maker() as db:
                project = (await db.execute(select(Project).where(Project.id == project_id))).scalars().first()
                if project:
                    admin_source_id = getattr(project, "db_source_project_id", None)
                    ptype = project.project_type.value if project.project_type else "?"
                    project_type, repo_url = ptype, project.repository_url
                    repo_branch = project.repository_branch
                    lines.append(f"## 현재 프로젝트\n- 이름: {project.name} (#{project.id}), 유형: {ptype}")
                    if project.repository_url:
                        lines.append(f"- 저장소: {project.repository_url} ({project.repository_branch or 'main'})")
                    # Inject the repo's structure/tech-stack doc if present (cheap, no clone).
                    if project.repository_url:
                        structure = await _fetch_project_structure(
                            project_id, project.repository_url, project.repository_branch
                        )
                        if structure:
                            lines.append(
                                "\n## 프로젝트 구조·기술스택 (project_structure.md)\n"
                                "아래는 저장소의 구조 문서입니다. 기술 스택/아키텍처 질문에 이를 근거로 답하세요.\n"
                                f"{structure}"
                            )
                recent = (await db.execute(
                    select(Ticket).where(Ticket.project_id == project_id).order_by(Ticket.id.desc()).limit(10)
                )).scalars().all()
                if recent:
                    lines.append("\n## 최근 티켓 (참고)")
                    for t in recent:
                        st = t.status.value if t.status else "?"
                        lines.append(f"- #{t.id} [{st}] {t.title}")
        except Exception as e:
            logger.warning(f"build_system_context failed: {e}")
        # 참조 티켓 (정본 레코드) — 사용자가 #N을 언급했을 때만. 질문하기와 동일하게 근거로 주입.
        if referenced_tickets_section:
            lines.append("\n" + referenced_tickets_section.rstrip())
        # RAG 지식베이스 (참고자료) — KB 활성 프로젝트에서만 채워짐. 구조 문서 다음,
        # 코드/DB 블록 앞에 두어 lightweight·code_mode 양쪽 경로에 공통 주입된다.
        if rag_context:
            lines.append("\n" + rag_context.rstrip())
        # 디자인 규율 — web 프로젝트에서만. **2단**으로 넣는다:
        #   항상        토큰 + 우선순위 조항 (2.6KB) — "이 프로젝트 메인 색이 뭐야?" 에 답하고,
        #               티켓 초안이 임의 색·px 를 적어 실행 단계와 어긋나는 걸 막는다.
        #   디자인 대화  + 정량 상한 11개 · 판단형 원칙 22개 (7.2KB)
        # 매 턴 통째로 넣으면 채팅 컨텍스트가 10~11KB → 20KB 로 두 배가 된다(실측). 채팅은 매 턴
        # 왕복하는 대화형이라 그 비용이 응답 지연·rate limit 으로 바로 돌아온다. 키워드가 새도
        # 토큰은 이미 들어가 있고, 초안이 티켓이 되면 실행 단계에서 전체 규율이 다시 걸린다.
        # 토큰 출처: code_mode 는 클론을 직접 훑고, lightweight 는 gh api 로 CSS 한 개를 받아온다.
        try:
            from app.services import design_rules_service as _drs

            css_text = css_label = None
            if not code_mode and repo_url:
                css_text, css_label = await _fetch_design_tokens_css(
                    project_id, repo_url, repo_branch
                )
            design_section = await _drs.build_design_rules_section(
                project_type,
                cwd if code_mode else None,
                css_text=css_text,
                css_label=css_label,
                include_rules=_drs.looks_design_related(user_text),
                context="chat",
            )
            if design_section:
                lines.append("\n" + design_section.rstrip())
        except Exception as e:  # noqa: BLE001 — 디자인 규율 때문에 대화가 막히지 않는다
            logger.warning(f"design rules section skipped: {e}")
        if code_mode:
            # Clone is present; let Claude query the live dev DB read-only (same
            # contract as the question feature) instead of injecting a static dump.
            if has_live_db:
                lines.append(
                    "\n## 라이브 dev DB (읽기 전용)\n"
                    "이 프로젝트의 dev DB 접속 정보가 환경변수로 제공됩니다(답변에 노출 금지): "
                    "`$DB_HOST`, `$DB_PORT`, `$DB_USER`, `$DB_PASSWORD`, `$DB_NAME`.\n"
                    "실제 런타임 데이터(행 수·특정 레코드 등)를 물으면 추측하지 말고 Bash로 mysql을 실행해 조회하세요:\n"
                    "```bash\n"
                    'mysql -h"$DB_HOST" -P"$DB_PORT" -u"$DB_USER" -p"$DB_PASSWORD" "$DB_NAME" -e "SELECT ...;"\n'
                    "```\n"
                    "`$SOURCE_DB_NAME` 이 있으면 이 프로젝트는 어드민이고, 관리 대상(부모) 앱의 실제 데이터는 그 DB에 "
                    "있습니다 — 같은 접속 정보로 `\"$SOURCE_DB_NAME\"` 을 DB 이름으로 주면 읽을 수 있습니다.\n"
                    "**오직 SELECT/SHOW/DESCRIBE만** 실행하세요. INSERT/UPDATE/DELETE/DROP/ALTER/CREATE 금지. "
                    "이것은 dev DB이며, 비밀번호나 접속문자열을 답변에 노출하지 마세요.\n"
                    "**오류 처리(중요)**: 쿼리가 실패하면(접속·인증·클라이언트 버전 오류 등) "
                    "숫자나 결과를 지어내지 말고, 조회에 실패했다는 사실과 원인을 그대로 보고하세요. "
                    "특정 환경(예: 로컬)에서 `mysql` 클라이언트 버전 문제로 접속이 안 될 수 있습니다 — "
                    "그럴 땐 추측 대신 \"이 환경에서는 DB 직접 조회가 안 됩니다\"라고 솔직히 말하세요. "
                    "또한 **이번 쿼리가 실패했다고 해서, 같은 대화에서 앞서 성공적으로 조회해 답한 결과까지 "
                    "틀렸다고 번복하지 마세요** — 지금의 도구 실패가 과거의 성공한 조회 결과를 무효화하지 않습니다."
                )
        else:
            # Lightweight mode: inject the live dev DB schema (B+) so the chat can
            # answer column/table questions without a clone.
            schema = await _fetch_db_schema(project_id)
            if schema:
                lines.append("\n" + schema)
    _ticket_action_note = (
        "\n## 티켓 등록 규약 (중요)\n"
        "**사용자가 직접 보낸 마지막 메시지가 등록 확정일 때만** 등록합니다"
        "(예: \"등록해줘\", \"이대로 만들어줘\", 또는 등록 질문에 대한 \"응\"/\"ㅇㅇ\"/\"ok\"). "
        "그럴 때 응답 맨 끝에 아래 형식의 코드블록을 정확히 한 번만 출력하세요. "
        "초안을 논의하는 중에는 절대 출력하지 마세요.\n"
        "```ticket-action\n"
        '{"title": "간결한 제목", "description": "구현 상세", "category": "spec", "attachments": ["0_시안.png"]}\n'
        "```\n"
        "category 는 spec(신규 기능) 또는 bug(버그수정) 중 하나입니다. "
        "`attachments` 는 이 대화에 올라온 파일 중 **이 티켓 작업에 실제로 필요한 것**의 파일명 목록입니다(없으면 생략). 대화에 올라온 그대로의 이름을 적으세요. "
        "이 코드블록 앞에는 한국어로 자연스러운 마무리 멘트(예: \"이대로 티켓을 등록할게요.\")를 먼저 쓰세요.\n"
        "**한 응답 안에서 묻고 동시에 등록하지 마세요.** \"등록할까요?\"라고 물었다면 그 질문으로 응답을 끝내고 "
        "ticket-action 블록은 출력하지 마세요 — 등록은 사용자가 답한 다음 턴의 일입니다. "
        "(시스템이 이를 검사해, 확정 없이 나온 블록은 무시하고 등록하지 않습니다.)"
    )
    if admin_source_id:
        _ticket_action_note += (
            f"\n\n**이 프로젝트는 어드민(부모 #{admin_source_id} 데이터 참조)입니다.** 티켓이 **새 DB 데이터를 추가**하면 "
            "ticket-action JSON에 `data_ownership` 필드를 반드시 포함하세요:\n"
            "- `\"data_ownership\":\"parent\"` — 데이터가 부모 앱(사용자 홈페이지)에서도 쓰임(사용자에게 노출되는 콘텐츠)\n"
            "- `\"data_ownership\":\"admin_only\"` — 어드민 전용(관리자 계정·감사·내부 관리)\n"
            "판단이 애매하면 등록 확정 전에 사용자에게 \"이 데이터가 사용자 홈페이지에도 보이나요?\"라고 먼저 물어보세요. "
            "데이터 추가가 없는 작업이면 이 필드는 생략합니다."
        )
    lines.append(_ticket_action_note)
    return "\n".join(lines)


def _assemble_prompt(system_context: str, history: list, user_text: str, image_rel_paths: list) -> str:
    """Flatten system + prior turns + the new user message into a single CLI prompt."""
    parts = [system_context, "\n\n# 대화 내역"]
    for msg in history:
        who = "사용자" if msg["role"] == "user" else "어시스턴트"
        parts.append(f"\n[{who}]\n{msg['content']}")
    parts.append(f"\n[사용자]\n{user_text}")
    if image_rel_paths:
        parts.append(
            "\n\n첨부 파일(현재 작업 디렉토리 기준 경로, 이미지·PDF·텍스트 등):\n"
            + "\n".join(f"- {p}" for p in image_rel_paths)
            + "\nRead 도구로 각 파일을 확인한 뒤 답하세요."
        )
    # The language rule has to sit at the tail, not only in the system context: a long
    # Japanese prompt plus Japanese source/RAG documents otherwise drowns it out and the
    # answer comes back in the source's language.
    parts.append(
        "\n\n[어시스턴트]\n위 맥락을 바탕으로 사용자의 마지막 메시지에 답하세요.\n"
        "**당신의 턴 하나만 씁니다.** `[사용자]`·`[어시스턴트]` 같은 턴 표시를 출력하지 말고, "
        "사용자의 대답을 대신 지어내지 마세요. 질문을 했다면 그 질문에서 응답을 끝내고 답을 기다립니다.\n"
        "**보고 언어는 한국어입니다.** 사용자 메시지·소스 코드·문서가 다른 언어(예: 일본어)여도 "
        "보고 본문은 한국어로 쓰세요. 사용자가 언어를 명시하면 그 지시를 최우선으로 따르세요. "
        "식별자·코드·UI 문자열 등 원문 인용은 번역하지 말고 원문 그대로 두세요."
    )
    return "\n".join(parts)


async def _wait_then_reap(proc, spec) -> None:
    """Wait for the turn's CLI process; then, if it ran in a sandbox, remove its container."""
    try:
        await proc.wait()
    except Exception:  # noqa: BLE001
        pass
    if spec.sandboxed:
        from app.services import sandbox_runner

        await sandbox_runner.reap_container(spec.container_name, docker_cmd=spec.docker_cmd)


async def stream_turn(
    project_id: Optional[int],
    history: list,
    user_text: str,
    image_rel_paths: list,
    cwd: str,
    prior_summary: Optional[str] = None,
    code_mode: bool = False,
    db_env: Optional[dict] = None,
    conversation_id: Optional[int] = None,
) -> AsyncGenerator[dict, None]:
    """Yield events for one assistant turn.

    Events:
      {"type": "delta", "text": "..."}   incremental assistant text
      {"type": "sources", "sources": [...]}   RAG 출처 카드(있을 때 1회, delta 전)
      {"type": "status", "message": "..."}   transient progress note (code mode)
      {"type": "ticket", "ticket_id": N, "title": "..."}   a ticket was created
      {"type": "done", "content": "<cleaned full text>"}   turn finished
      {"type": "error", "message": "...", "retryable": bool?}
        before the CLI starts, or — after text streamed — when the CLI failed the turn; a failed
        turn still ends with `done`, its content carrying INTERRUPTED_NOTE

    code_mode=True means cwd is a repo clone and the assistant may explore the
    source (and, if db_env is provided, query the live dev DB read-only).
    """
    # ⚠️ 프롤로그도 무음 구간이다. RAG 리트리벌(임베딩 왕복 + haiku 관련성 판정),
    # 티켓 조회, 시스템 컨텍스트 조립(라이브 DB 스키마 introspect + `gh api` 로 CSS/구조
    # 가져오기, 각 15s 타임아웃)이 전부 CLI 가 뜨기 전에 돈다. 여기서 60초를 넘기면
    # 사용자는 답변 한 글자도 못 보고 끊긴다 — 그래서 한 태스크로 묶어 beat 를 깐다.
    prep_at = time.monotonic()
    prep_task = detach(_prepare_turn_context(
        project_id=project_id, user_text=user_text, prior_summary=prior_summary,
        code_mode=code_mode, has_live_db=bool(db_env), cwd=cwd,
    ))
    async for beat in beats_until(prep_task, "질문을 이해하는 중", prep_at):
        yield beat
    rag_sources, system_context = prep_task.result()
    if rag_sources:
        yield {"type": "sources", "sources": rag_sources}

    prompt = _assemble_prompt(system_context, history, user_text, image_rel_paths)

    # Pre-turn untracked snapshot so we can capture only THIS turn's new deliverable
    # files afterward (the code_mode clone is reused, so prior outputs persist).
    untracked_before = _list_untracked(cwd) if (code_mode and conversation_id) else set()

    # Allowlisted env, never the factory's own (MYSQL_PASSWORD, FACTORY_LOCAL_APP_DB_PASSWORD, AWS
    # keys, bot tokens): this CLI runs model-written shell with skip-permissions. DB_* only in
    # code mode, and only the project's read-only reader (resolve_db_env).
    from app.services.claude_pty_runtime import model_cli_env

    env = model_cli_env(db_env if code_mode else None)

    from app.services import llm_gateway

    if _shutting_down:
        yield {"type": "error", "retryable": True, "message": SHUTDOWN_REFUSAL}
        return

    model = _model()
    # Code mode greps/reads/queries take longer and go silent during tool use.
    silence_timeout = 300 if code_mode else _SILENCE_TIMEOUT
    result_line: Optional[dict] = None     # the CLI's closing {"type":"result",…}: cost, usage, is_error
    cli_error: Optional[str] = None        # an assistant line's `error` (the CLI failed the turn)
    outcome: Optional[str] = None          # set when WE end the turn early
    turn_failed = False                    # the CLI ended the turn as a failure (is_error / no result)
    rate_limited = False
    last_retry: Optional[dict] = None      # the last `api_retry` the CLI announced
    try:
        # One ledger row per turn, and the fleet cooldown applies here too: a chat turn
        # during a rate limit would only fail — and a limit a chat turn hits now stops
        # the ticket executor from claiming, like any other call.
        async with llm_gateway.call(
            channel="cli", phase_name="chat_turn_code" if code_mode else "chat_turn",
            project_id=project_id, model=model, admit_timeout=_CHAT_ADMIT_TIMEOUT,
        ) as gw:
            gw.io(input=prompt)
            cli_trace = gw.cli_env()              # the CLI's own spans nest under this turn (llm_trace)
            # FACTORY_SANDBOX_CHAT=docker: the CLI runs in a one-shot container that sees only
            # this cwd (clone / scratch dir) — not db_config.json, ~/.factory, the factory code.
            # The project DB, if any, is reached through the DB relay (sandbox_runner).
            from app.services import sandbox_runner

            spec = sandbox_runner.wrap_phase(
                command=[*_CLAUDE_BASE_ARGS, "--model", model], cwd=cwd, env=env,
                phase_name="chat_turn", trace_env=cli_trace,
            )
            try:
                proc = await asyncio.create_subprocess_exec(
                    *spec.command,
                    cwd=spec.cwd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=spec.env,
                    limit=_STREAM_LIMIT,
                )
            except Exception as e:
                logger.error(f"failed to start claude: {e}")
                gw.record(status="failed", failure_reason=f"spawn failed: {e}", model=model)
                yield {"type": "error", "message": "AI 프로세스를 시작하지 못했습니다."}
                return

            try:
                proc.stdin.write(prompt.encode("utf-8"))
                await proc.stdin.drain()
                proc.stdin.close()
            except Exception as e:
                logger.warning(f"stdin write failed: {e}")

            started = time.monotonic()
            last_line_at = started
            # What keeps the browser connection open is a byte reaching the CLIENT, not a
            # line arriving on stdout. The CLI stays noisy during tool use (tool_result,
            # thinking deltas...) while emitting nothing we forward, so beat off the last
            # time we yielded — a stdout-silence-only beat misses that window entirely.
            last_emit_at = started
            current_tool: Optional[str] = None
            chunks: list[str] = []
            guard = TurnGuard()  # cuts the turn if the model starts writing the user's side

            def _progress() -> str:
                secs = int(time.monotonic() - started)
                elapsed = f"{secs // 60}분 {secs % 60}초" if secs >= 60 else f"{secs}초"
                what = _TOOL_LABELS.get(current_tool, f"{current_tool} 실행 중") if current_tool else "응답 준비 중"
                return f"{what}… ({elapsed})"

            # Registered here, right before the try whose finally unregisters it: a cancellation
            # in the stdin write above would otherwise leave it in the registry for good (review).
            _live_turn_procs[id(proc)] = proc
            try:
                if _shutting_down:      # the signal landed between the check above and here
                    begin_shutdown()
                while True:
                    try:
                        line = await asyncio.wait_for(proc.stdout.readline(), timeout=_HEARTBEAT_INTERVAL)
                    except asyncio.TimeoutError:
                        # Nothing on stdout for one beat. Give up only once the CLI has been
                        # silent for the whole budget; otherwise fall through to the beat.
                        if time.monotonic() - last_line_at >= silence_timeout:
                            logger.warning("claude stream timed out (silence)")
                            outcome = "silence_timeout"
                            try:
                                proc.kill()
                            except Exception:
                                pass
                            yield {"type": "error", "retryable": True,
                                   "message": "응답이 지연되어 중단되었습니다. 다시 시도해 주세요."}
                            break
                        line = None
                    except (asyncio.LimitOverrunError, ValueError) as e:
                        # One stream-json line still exceeded _STREAM_LIMIT (pathological).
                        # Drain the oversized chunk so readline() doesn't re-raise on it,
                        # then skip it — losing a single tool_result line is fine; the
                        # user still gets the assistant's text deltas. Don't kill the turn.
                        logger.warning(f"claude stream line over buffer limit, skipping: {e}")
                        try:
                            await proc.stdout.read(_STREAM_LIMIT)
                        except Exception:
                            pass
                        line = None

                    if line == b"":  # EOF: the CLI is done
                        break
                    if line is not None:
                        last_line_at = time.monotonic()
                        s = line.strip()
                        if s:
                            if result_line is None:
                                result_line = cli_result_from_line(s)
                            if cli_error is None:
                                cli_error = cli_error_from_line(s)
                            retry = api_retry_from_line(s)
                            if retry:
                                # The CLI backs off (0.5 s → 32 s for a 529) and retries up to
                                # 10 times on its own; say so instead of looking stalled.
                                last_retry = retry
                                yield {"type": "status", "message": api_retry_status(retry)}
                                last_emit_at = time.monotonic()
                                continue
                            text = text_delta_from_line(s)
                            if text:
                                safe = guard.feed(text)
                                if safe:
                                    chunks.append(safe)
                                    yield {"type": "delta", "text": safe}
                                    last_emit_at = time.monotonic()
                                if guard.hit:
                                    # It went on to write "[사용자] 응" and answer itself. Stop
                                    # here: the turn ends on the question it just asked, and
                                    # everything after (incl. a ticket-action) is dropped.
                                    logger.warning("[Chat] turn cut at a fabricated user-turn marker")
                                    outcome = "cut_at_user_marker"
                                    try:
                                        proc.kill()
                                    except Exception:
                                        pass
                                    break
                                continue
                            if code_mode:
                                name = tool_use_from_line(s)
                                if name:
                                    current_tool = name
                                    yield {"type": "status", "message": _progress()}
                                    last_emit_at = time.monotonic()
                                    continue

                    # This line (or this idle beat) forwarded nothing to the client. Most of a
                    # code-mode turn lands here — tool_result / thinking lines keep stdout busy
                    # while the browser sees no bytes — so beat on *emit* age, not stdout age.
                    if time.monotonic() - last_emit_at >= _HEARTBEAT_INTERVAL:
                        yield {"type": "ping"}
                        if code_mode:
                            yield {"type": "status", "message": _progress()}
                        last_emit_at = time.monotonic()
            except (asyncio.CancelledError, GeneratorExit):
                # The browser went away. Nobody reads this turn any more (the route lands what
                # already streamed), so stop the CLI rather than let it spend on, unrecorded.
                outcome = "client_disconnected"
                gw.io(output="".join(chunks))
                gw.record(status="client_disconnected", failure_reason="client disconnected", model=model)
                try:
                    proc.kill()
                except Exception:
                    pass
                raise
            finally:
                # Detached, not awaited in line: Starlette/anyio re-cancels the cleanup of a
                # disconnected stream, so an `await proc.wait()` here takes a second
                # CancelledError and nothing after it runs — a sandboxed turn's container
                # (killing the docker CLIENT does not stop it) was left running, unrecorded
                # (review repro). The task outlives that: it waits for the killed client,
                # then reaps. A CancelledError still propagates to the caller.
                _live_turn_procs.pop(id(proc), None)
                cleanup = detach(_wait_then_reap(proc, spec))
                try:
                    await asyncio.shield(cleanup)
                except Exception:  # noqa: BLE001
                    pass
            if id(proc) in _shutdown_killed:
                _shutdown_killed.discard(id(proc))
                if outcome is None:
                    outcome = "server_shutdown"

            stderr_text = ""
            if getattr(proc, "stderr", None) is not None and proc.returncode is not None:
                try:
                    stderr_text = (await asyncio.wait_for(proc.stderr.read(), timeout=5)).decode("utf-8", "replace")
                except Exception:  # noqa: BLE001
                    pass
            result_text = str((result_line or {}).get("result") or "")
            if outcome == "cut_at_user_marker":
                # the user got a real answer — we only dropped what came after it
                status, reason = "success", None
            elif outcome:
                status, reason = outcome, outcome
            elif cli_error or (result_line or {}).get("is_error"):
                status, reason = "failed", " ".join(t for t in (cli_error, result_text, stderr_text.strip()) if t) or "is_error"
            elif result_line is None:
                status, reason = "failed", (stderr_text.strip() or f"no result line (exit {proc.returncode})")
            else:
                status, reason = "success", None
            # ⚠️ Rate-limit evidence is the CLI's STRUCTURED failure (is_error / an assistant
            # line's `error`) plus stderr — never a successful answer's text. Answers are
            # free-form: "한도 걸리면 뭐라고 떠?" is answered by quoting the limit notice,
            # and reading that as a limit put the whole fleet into cooldown (review repro).
            gw.io(output="".join(chunks) or result_text or stderr_text)
            gw.record(status=status, output_text="" if status == "success" else result_text,
                      raw_output_text="" if status == "success" else stderr_text,
                      failure_reason=reason, cli_result=result_line, model=model)
            # Tell the USER only about an explicit failure (is_error / an assistant `error`) or an
            # abnormal exit. A clean exit (0) that merely lacks the result line stays a ledger
            # failure but is not called "끊겼다" — the answer may well be whole.
            turn_failed = status == "failed" and not (
                result_line is None and not cli_error and proc.returncode == 0)
            rate_limited = bool(getattr(gw, "rate_limited", False))
    except llm_gateway.GatewayRefused as refused:
        logger.warning(f"[Chat] turn refused by the LLM gateway conv={conversation_id}: {refused}")
        yield {"type": "error", "message": gateway_refusal_message(refused)}
        return

    tail = guard.flush()
    if tail:
        chunks.append(tail)
        yield {"type": "delta", "text": tail}
    full_text = "".join(chunks)
    cleaned = strip_ticket_action(full_text)
    notices: list = []
    # Streaming started with a 200; a failure after that can only travel in-band. Until now a
    # turn the CLI failed (e.g. 529s past its own retries) ended with a plain `done`, and the
    # cut-off text was saved as a finished answer — into the next turn's history too.
    interrupted = turn_failed or outcome in ("silence_timeout", "server_shutdown")
    if outcome == "server_shutdown":
        yield {"type": "error", "retryable": True, "message": SHUTDOWN_MESSAGE}
    if turn_failed:
        yield {"type": "error", "retryable": True,
               "message": turn_failure_message(rate_limited=rate_limited, last_retry=last_retry,
                                               partial=bool(full_text.strip()))}

    logger.info(
        f"[Chat] CLI turn done conv={conversation_id} "
        f"in {elapsed_text(time.monotonic() - started)} ({len(full_text)} chars)"
    )

    # Capture any deliverable file Claude wrote this turn (code_mode only) so the UI
    # can offer it as a download — parity with 질문하기's output-file capture.
    if code_mode and conversation_id:
        cap_at = time.monotonic()
        cap_task = detach(asyncio.to_thread(
            capture_conversation_outputs, conversation_id, cwd, untracked_before
        ))
        async for beat in beats_until(cap_task, "산출물 정리 중", cap_at):
            yield beat
        try:
            outputs = cap_task.result()
            if outputs:
                yield {"type": "outputs", "outputs": outputs}
        except Exception as e:  # noqa: BLE001 — capture never blocks the answer
            logger.warning(f"[Chat] output capture failed: {e}")

    # Create a ticket if the model emitted a confirmed ticket-action.
    action = parse_ticket_action(full_text)
    created_ticket = False
    if action and interrupted:
        # The turn failed after the model wrote a ticket-action: registering it AND telling the
        # user "끊겼으니 다시 보내 주세요" invites a second, duplicate ticket on resend (review).
        logger.warning(f"[Chat] ticket-action dropped: the turn failed conv={conversation_id}")
        action = None
        notices.append("응답이 끊겨 티켓은 등록하지 않았습니다. 다시 보내 주시면 이어서 등록할게요.")
    if action and ticket_action_is_premature(cleaned, user_text):
        # Asked "이대로 티켓 등록할까요?" and registered in the same breath — the user
        # never said go (measured: tickets #2939 / #3039 / #3040). Drop the block and
        # say so, otherwise the turn reads as a question with a ticket under it.
        logger.warning("[Chat] ticket-action dropped: asked for confirmation in the same turn")
        action = None
        notices.append("확인을 위해 아직 등록하지 않았습니다. 위 내용대로 진행할지 답해 주시면 티켓을 등록할게요.")
    if action:
        if not project_id:
            yield {"type": "ticket_error", "message": "티켓을 만들려면 먼저 프로젝트를 선택하세요."}
        else:
            gen_at = time.monotonic()
            gen_task = detach(_create_ticket(
                project_id, action, conversation_id=conversation_id, notices=notices
            ))
            # Internal handoff: the route keeps this so that if the browser goes away
            # mid-generation it can still persist the finished turn (answer + ticket
            # card) instead of the work vanishing. Never forwarded to the client.
            yield {"type": "_ticket_task", "task": gen_task}
            yield {"type": "status", "message": "티켓을 프로젝트 구조에 맞게 구조화해 등록하는 중…"}
            async for beat in beats_until(
                gen_task, "티켓을 구조화해 등록하는 중", gen_at
            ):
                yield beat
            try:
                tickets = gen_task.result() or []
            except Exception as e:  # noqa: BLE001 — a failed generation is not a crash
                logger.error(f"[Chat] ticket creation failed conv={conversation_id}: {e}")
                tickets = []
            logger.info(
                f"[Chat] ticket generation conv={conversation_id} "
                f"took {elapsed_text(time.monotonic() - gen_at)} -> {len(tickets)} ticket(s)"
            )
            if tickets:
                created_ticket = True
                for t in tickets:
                    yield {"type": "ticket", "ticket_id": t["id"], "title": t["title"]}
            else:
                yield {"type": "ticket_error", "message": "티켓 등록에 실패했습니다. 잠시 후 다시 시도해 주세요."}

    # Chat is read-only. If the turn still changed tracked files (Bash/Write get
    # through even with the edit tools denied), undo it and say so: the edit reaches
    # no repository, and left in place it also poisons the next turn's reads — which
    # is how "수정했습니다" came to describe work that never existed (alpha conv 28).
    if code_mode:
        rev_at = time.monotonic()
        rev_task = detach(asyncio.to_thread(_revert_tracked_changes, cwd))
        async for beat in beats_until(rev_task, "작업 공간 정리 중", rev_at):
            yield beat
        try:
            touched = rev_task.result()
        except Exception as e:  # noqa: BLE001 — cleanup never breaks the answer
            logger.warning(f"[Chat] revert failed conv={conversation_id}: {e}")
            touched = []
        if touched and not created_ticket:
            logger.warning(f"[Chat] reverted {len(touched)} file(s) edited during a chat turn")
            notices.append(
                "이 대화에서 고친 파일은 실제 저장소에 반영되지 않습니다(대화는 읽기 전용). "
                "반영하려면 티켓으로 등록해야 합니다."
            )

    for n in notices:
        yield {"type": "notice", "message": n}
    if notices:
        cleaned = (cleaned + "\n\n" + "\n".join(f"⚠️ {n}" for n in notices)).strip()
    if interrupted:
        note = (TIMEOUT_NOTE if outcome == "silence_timeout"
                else SHUTDOWN_NOTE if outcome == "server_shutdown"
                else INTERRUPTED_NOTE if full_text.strip() else NO_ANSWER_NOTE)
        cleaned = (cleaned + "\n\n" + note).strip()

    yield {"type": "done", "content": cleaned}


# Implementation discipline auto-appended to chat-created spec/bug tickets.
# Closes the gap PR #86's generator prompt didn't make explicit: the chat path
# produced specs that invented file paths and restructured working components
# (Ticket #2291). These rules steer the executor to reuse, verify, and report.
_CHAT_TICKET_GUARDRAILS = (
    "\n\n## 구현 규율 (필수)\n"
    "- **기존 기능·코드 재사용 우선**: 유사 기능이 이미 있으면 그 위치·패턴·핸들러를 재사용하고, "
    "새로 만들기보다 확장한다(테이블·라우트·컴포넌트 모두).\n"
    "- **항상 코드 확인 후 구현**: 파일 경로·라우트·컴포넌트·함수명은 추측하지 말고 실제 코드에서 확인한 뒤 결정한다.\n"
    "- **불명확하면 보고**: 구조가 불명확하거나 기존 설계와 충돌하면 임의로 신설하지 말고 보고한다.\n"
    "- **발명 금지 / 기존 동작 보존**: 검증하지 못한 구체(경로·계약·API)를 지어내지 말고, "
    "이미 동작하는 기존 코드를 깨뜨리지 않는다."
)


def _coerce_category(raw) -> TicketCategory:
    cat = (raw or "spec")
    cat = cat.lower() if isinstance(cat, str) else "spec"
    if cat not in ("spec", "bug", "db_operation"):
        cat = "spec"
    try:
        return TicketCategory(cat)
    except ValueError:
        return TicketCategory.SPEC


MAX_TICKET_ATTACHMENTS = 10
# 티켓 업로드 API(`app/api/attachments.py`)와 같은 상한. 대화 첨부도 같은 500MB 라
# 정상 경로에서는 걸리지 않지만, 양쪽이 갈라져도 티켓 쪽 한도를 넘기지 않게 여기서 막는다.
MAX_TICKET_ATTACHMENT_BYTES = 500 * 1024 * 1024


async def _copy_attachments_to_ticket(cid: int, ticket_id: int, names: list) -> list:
    """대화에 올린 파일을 티켓 첨부로 복사한다. 복사된 원본 파일명 목록을 반환.

    **왜 필요한가**: 대화 첨부(`conversation_attachments/`)와 티켓 첨부(`attachments/`)는
    서랍이 완전히 별개라, 시안을 대화에 올리고 "이대로 티켓 만들어줘" 하면 파일이 티켓에
    따라가지 않았다. 실행 단계 AI 는 원본을 못 본 채 산문 설명만으로 만들게 되고, 그게
    alpha p70 LP 의 실패(#2951 → 복원 티켓 2건)와 같은 상황이다.

    **어떤 파일을 복사하나**: 모델이 ``ticket-action`` 의 ``attachments`` 에 **지목한
    것만**. 대화 전체를 무차별 복사하지 않는다 — 앞부분에서 참고로 보여준 엑셀이 디자인
    티켓에 딸려가면, 실행 단계의 「첨부가 DATA 파일이면 DB 에 적재하라」 지시가 걸려 엉뚱한
    임포트를 시도한다. 지목한 이름은 **그 대화의 실제 첨부 목록과 대조**하고 없는 이름은
    버린다(모델이 지어낸 이름 차단). 이 코드베이스가 사양서 검증·플로우 게이트에서 쓰는
    "모델은 제안하고 코드가 판정한다" 와 같은 방식.

    실패는 티켓 등록을 막지 않는다 — 복사만 건너뛰고 로그를 남긴다.
    """
    if not cid or not names:
        return []
    from app.models.conversation_message import ConversationMessage
    from app.models.ticket_attachment import TicketAttachment
    from app.services.attachment_storage import attachment_storage
    from app.services.image_processor import (compress_image_to_fhd,
                                              get_image_dimensions, is_supported_image)

    copied = []
    try:
        async with async_session_maker() as db:
            msgs = (await db.execute(
                select(ConversationMessage).where(ConversationMessage.conversation_id == cid)
            )).scalars().all()
            # 이 대화에 실제로 올라온 파일: 저장명 -> content_type
            known = {}
            for m in msgs:
                for a in (m.attachments or []):
                    if isinstance(a, dict) and a.get("filename"):
                        known[a["filename"]] = a.get("content_type") or "application/octet-stream"

            wanted = [n for n in names if isinstance(n, str)][:MAX_TICKET_ATTACHMENTS]
            for name in wanted:
                if name not in known:
                    logger.warning(f"[Chat] attachment '{name}' not in conversation {cid} — skipped")
                    continue
                path = _ATTACH_ROOT / str(cid) / name
                if not path.is_file():
                    logger.warning(f"[Chat] attachment file gone (TTL swept?): {path}")
                    continue
                data = path.read_bytes()
                if len(data) > MAX_TICKET_ATTACHMENT_BYTES:
                    logger.warning(f"[Chat] attachment too large, skipped: {name}")
                    continue
                ctype = known[name]
                # 저장명은 `{i}_원본이름` 이므로 티켓에는 원본 이름으로 붙인다.
                original = re.sub(r"^\d+_", "", name)
                width = height = None
                is_compressed = False
                if is_supported_image(ctype):
                    data, ctype, width, height, is_compressed = compress_image_to_fhd(data, ctype)
                    if not width or not height:
                        width, height = get_image_dimensions(data)
                storage_path, checksum = await attachment_storage.save(
                    file_data=data, filename=original, ticket_id=ticket_id)
                db.add(TicketAttachment(
                    ticket_id=ticket_id, original_filename=original, storage_path=storage_path,
                    file_size=len(data), content_type=ctype, checksum=checksum,
                    width=width, height=height, is_compressed=is_compressed))
                copied.append(original)
            if copied:
                await db.commit()
                logger.info(f"[Chat] copied {len(copied)} attachment(s) to ticket #{ticket_id}: {copied}")
    except Exception as e:  # noqa: BLE001 — 복사 실패가 티켓 등록을 막지 않는다
        logger.error(f"[Chat] attachment copy to ticket #{ticket_id} failed: {e}")
    return copied


async def _ticket_attachment_ids(ticket_id: int) -> list:
    from sqlalchemy import select

    from app.models.ticket_attachment import TicketAttachment
    try:
        async with async_session_maker() as db:
            return list((await db.execute(
                select(TicketAttachment.id).where(TicketAttachment.ticket_id == ticket_id))).scalars().all())
    except Exception as exc:  # noqa: BLE001 — criteria without the attachments, not none at all
        logger.warning(f"[Chat] attachment ids of ticket #{ticket_id}: {exc}")
        return []


async def _create_ticket(project_id: int, action: dict, conversation_id: Optional[int] = None,
                         notices: Optional[list] = None) -> list:
    """Create REGISTERED ticket(s) from a confirmed chat ticket-action.

    The chat-emitted ```ticket-action``` JSON alone has no project-structure grounding
    and no "preserve existing behavior / reuse existing code" guardrails — on Ticket
    #2291 that produced a spec which broke working components. So we route the chat's
    agreed spec through the SAME structure-aware pipeline /tickets auto-register uses
    (`claude_service.generate_tickets_from_prompt`), which injects project_structure.md
    and returns a structured plan + recommended_model. Falls back to the raw action
    JSON if generation yields nothing, so a confirmed ticket is never lost.
    Returns a list of {id, title}.
    """
    raw_title = str(action.get("title") or "").strip()
    raw_desc = str(action.get("description") or "").strip()
    free_text = (f"{raw_title}\n\n{raw_desc}".strip()) or raw_title or raw_desc

    # Load project + its structure doc to feed the structure-aware generator.
    project = None
    project_info = None
    try:
        async with async_session_maker() as db:
            project = (await db.execute(select(Project).where(Project.id == project_id))).scalars().first()
        if project:
            structure = await _fetch_project_structure(
                project_id, project.repository_url, project.repository_branch
            )
            project_info = {
                "project_name": project.name,
                "project_type": project.project_type.value if project.project_type else "",
                "project_structure": structure,
            }
    except Exception as e:
        logger.warning(f"[Chat] project_info build failed (continuing): {e}")

    # Structure-aware generation (same pipeline as auto-register); fall back on failure.
    # ⚠️ Bounded (`CHAT_TICKET_GEN_TIMEOUT`) because the phase's own watchdog is 600s —
    # sized for ticket execution, not for a person watching a chat window. Two turns on
    # 2026-08-25 produced no CLI output at all and would have sat silent for ten minutes;
    # the fallback below turns that into a ticket the user can still act on.
    generated = []
    degraded = ""
    try:
        from app.services.claude_service import claude_service
        results = await asyncio.wait_for(
            claude_service.generate_tickets_from_prompt(
                free_text, project_id=project_id, project_info=project_info
            ),
            timeout=CHAT_TICKET_GEN_TIMEOUT,
        )
        if results:
            generated = results
        else:
            degraded = "구조화 생성이 빈 결과를 내"
    except asyncio.TimeoutError:
        degraded = f"구조화 생성이 {CHAT_TICKET_GEN_TIMEOUT}초를 넘겨"
        logger.warning(
            f"[Chat] structured ticket generation timed out after {CHAT_TICKET_GEN_TIMEOUT}s, "
            f"using raw action (conv={conversation_id}, project={project_id})"
        )
    except Exception as e:
        degraded = "구조화 생성이 실패해"
        logger.warning(f"[Chat] structured ticket generation failed, using raw action: {e}")

    if not generated:
        # ⚠️ 이 폴백은 `generate_tickets_from_prompt` 를 **거치지 않는다** — 채팅 모델이 낸
        # ticket-action 의 raw_title 이 그대로 제목이 된다. 그래서 생성기 안에 있는 제목
        # 계측도 안 탄다. 하필 구조화 보정이 빠진, 품질이 더 나쁜 경로다(발화 기록:
        # 2026-08-25 두 턴). 여기서 한 번 재 준다 — 경고만 남기고 티켓은 그대로다.
        from app.services.claude_service import warn_on_long_titles

        generated = warn_on_long_titles([{
            "title": raw_title or "AI 생성 티켓",
            "description": raw_desc,
            "category": action.get("category") or "spec",
            "recommended_model": "sonnet",
        }], project_id)
        # Say it out loud. The fallback ticket carries the agreed spec but none of the
        # project-structure grounding, so the user must know which one they got.
        if notices is not None and degraded:
            notices.append(
                f"{degraded} 대화에서 합의한 내용 그대로 등록했습니다. "
                "프로젝트 구조에 맞춘 보정은 빠져 있으니 티켓 내용을 한 번 확인해 주세요."
            )

    connected_id = project.connected_project_id if project else None
    created = []
    try:
        async with async_session_maker() as db:
            for r in generated:
                model = r.get("recommended_model", "sonnet")
                if model not in ("sonnet", "opus"):
                    model = "sonnet"
                # Only trust an AI-specified project_id when it's the connected project.
                tpid = r.get("project_id")
                eff_pid = tpid if (tpid and connected_id and tpid == connected_id) else project_id
                category = _coerce_category(r.get("category"))
                description = r.get("description") or raw_desc or ""
                title = str(r.get("title") or raw_title or "AI 생성 티켓")
                # 어드민 프로젝트: 대화에서 확정된 데이터 소유 위치(data_ownership)를 지시문으로
                # 못박고 제목에 [Admin] 태그 (자동등록 모달과 동일 규율 — 부모-소비 테이블이
                # 어드민 DB에 잘못 생성되는 것 방지). 어드민이 아니거나 미지정이면 무시.
                _src_id = getattr(project, "db_source_project_id", None) if project else None
                _ownership = str(action.get("data_ownership") or "").strip()
                if _src_id and _ownership in ("parent", "admin_only"):
                    try:
                        from app.api.tickets import _build_data_ownership_directive
                        _dir = _build_data_ownership_directive(_ownership, _src_id)
                        if _dir:
                            description = f"{_dir}\n\n{description}".strip()
                        if not title.startswith("[Admin]"):
                            title = f"[Admin] {title}"
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"[Chat] data-ownership 주입 실패(무시): {e}")
                # Auto-append implementation discipline for code tickets (not data ops).
                if category != TicketCategory.DB_OPERATION:
                    description += _CHAT_TICKET_GUARDRAILS
                ticket = Ticket(
                    title=title[:255],
                    description=description,
                    # what the conversation agreed (the chat model's ticket action the user
                    # confirmed) — before the generator turned it into a plan
                    request_text=free_text,
                    request_source="chat",
                    project_id=eff_pid,
                    category=category,
                    status=TicketStatus.REGISTERED,
                    recommended_model=model,
                )
                db.add(ticket)
                await db.flush()
                created.append({"id": ticket.id, "title": ticket.title})
            await db.commit()
        for c in created:
            logger.info(f"[Chat] created ticket #{c['id']} for project {project_id} (via auto-register pipeline)")
        # 모델이 지목한 대화 첨부를 티켓으로 복사. 티켓이 여러 개면(모바일+API) 첫 번째에만
        # 붙인다 — 같은 파일을 여러 티켓에 붙이면 데이터 임포트가 중복 실행될 수 있다.
        names = action.get("attachments")
        attachment_ids: list = []
        try:
            if created and conversation_id and isinstance(names, list):
                files = await _copy_attachments_to_ticket(conversation_id, created[0]["id"], names)
                if files:
                    created[0]["attachments"] = files
                    attachment_ids = await _ticket_attachment_ids(created[0]["id"])
        finally:
            # the request's checkable conditions (acceptance_criteria), with the same attachments
            # a later regenerate would use — scheduled even when the copy fails (review)
            from app.services import acceptance_criteria
            acceptance_criteria.schedule([c["id"] for c in created], attachment_ids)
        return created
    except Exception as e:
        logger.error(f"[Chat] ticket creation failed: {e}")
        return []
