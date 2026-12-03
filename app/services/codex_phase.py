"""Codex as a second ticket engine (docs/architecture/branch-flow.md, step 3).

Heavy tickets (or ones a person marks `[codex]`) run on the Codex CLI instead of Claude:

    codex exec --json --ignore-user-config -C <clone> -s workspace-write -o <last message> [-m model] -

- `--ignore-user-config`: the operator's own `~/.codex/config.toml` adds their MCP servers
  (measured 2026-12-04: a Notion server was loaded into a probe run). A ticket must not reach
  those. Login still comes from CODEX_HOME.
- `-s workspace-write`: Codex's own sandbox — writes only inside the clone. Measured: a run
  finishes without approval prompts.
- The result is returned as a `PTYPhaseResult`, so the executor does not know which engine ran.
- It goes through `llm_gateway.call(own_cooldown=True)`: recorded in the ledger as `channel=codex`,
  but it neither waits for nor sets Claude's cooldown. A Codex limit is kept here, in-process.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import time
from datetime import datetime
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

ENGINES = ("claude", "codex")
MARKER_RE = re.compile(r"\[(codex|claude)\]", re.IGNORECASE)
_RATE_LIMIT_RE = re.compile(r"usage limit|rate limit|too many requests|quota", re.IGNORECASE)
LIMIT_PAUSE_SECONDS = 30 * 60

_cooldown_until = 0.0
_login_cache: Tuple[float, bool] = (0.0, False)


# ---------------------------------------------------------------------------
# which engine
# ---------------------------------------------------------------------------

def marked_engine(*texts: Optional[str]) -> Optional[str]:
    """`[codex]` / `[claude]` written in the request — the person's choice (rule 다). Read by code
    from a fixed string only, never judged by a model. The last marker wins."""
    found = None
    for t in texts:
        for m in MARKER_RE.finditer(t or ""):
            found = m.group(1).lower()
    return found


def routing(project) -> str:
    """`projects.codex_routing`: off / heavy (default) / all."""
    v = getattr(project, "codex_routing", None)
    v = v.strip().lower() if isinstance(v, str) else ""
    return v if v in ("off", "heavy", "all") else "heavy"


def choose(ticket, project) -> Tuple[str, bool]:
    """`(engine, explicit)`. Recorded engine first (a fix ticket inherits its parent's), then a
    marker in the request (explicit), then the project's routing on the registration-time
    classification (rule 가: `recommended_model == opus` = heavy)."""
    rec = getattr(ticket, "engine", None)
    if isinstance(rec, str) and rec in ENGINES:
        return rec, True
    mark = marked_engine(getattr(ticket, "title", None), getattr(ticket, "description", None))
    if mark:
        return mark, True
    r = routing(project)
    if r == "all":
        return "codex", False
    if r == "heavy" and (getattr(ticket, "recommended_model", None) or "").lower() == "opus":
        return "codex", False
    return "claude", False


async def available() -> Tuple[bool, str]:
    """Is Codex usable right now? (installed, logged in, not paused by its own limit)."""
    global _login_cache
    if time.time() < _cooldown_until:
        return False, f"codex usage limit — paused until {datetime.fromtimestamp(_cooldown_until):%H:%M}"
    if not shutil.which("codex"):
        return False, "codex CLI not installed"
    checked_at, ok = _login_cache
    if time.time() - checked_at > 300:
        try:
            proc = await asyncio.create_subprocess_exec(
                "codex", "login", "status", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            ok = (await asyncio.wait_for(proc.wait(), timeout=30)) == 0
        except (OSError, asyncio.TimeoutError):
            ok = False
        _login_cache = (time.time(), ok)
    return (True, "") if ok else (False, "codex not logged in (`codex login`)")


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------

def parse_events(jsonl: str) -> dict:
    """session id, summed usage, last agent message and error texts from `--json` output."""
    out = {"session_id": None, "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0,
           "last_message": "", "errors": []}
    for line in (jsonl or "").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        t = ev.get("type")
        if t == "thread.started":
            out["session_id"] = ev.get("thread_id")
        elif t == "turn.completed":
            u = ev.get("usage") or {}
            for k in ("input_tokens", "cached_input_tokens", "output_tokens"):
                out[k] += int(u.get(k) or 0)
        elif t == "item.completed" and (ev.get("item") or {}).get("type") == "agent_message":
            out["last_message"] = ev["item"].get("text") or out["last_message"]
        elif t in ("error", "turn.failed"):
            msg = ev.get("message") or (ev.get("error") or {}).get("message") or json.dumps(ev)[:500]
            out["errors"].append(str(msg))
    return out


async def run(*, phase_name: str, prompt: str, cwd: str, timeout_seconds: int,
              ticket_id: Optional[int] = None, project_id: Optional[int] = None,
              model: Optional[str] = None):
    from app.services import llm_gateway
    from app.services.claude_pty_runtime import PTYPhaseResult

    global _cooldown_until
    started = datetime.now()
    model = model or os.environ.get("CODEX_MODEL") or None
    tmp = tempfile.mkdtemp(prefix="codex-phase-")
    last_path = os.path.join(tmp, "last.txt")
    cmd = ["codex", "exec", "--json", "--ignore-user-config", "-C", cwd, "-s", "workspace-write",
           "-o", last_path, *(["-m", model] if model else []), "-"]
    status, failure, raw, events = "failed", None, "", parse_events("")
    async with llm_gateway.call(channel="codex", phase_name=phase_name, ticket_id=ticket_id,
                                project_id=project_id, model=model or "codex",
                                timeout_seconds=int(timeout_seconds), own_cooldown=True) as gw:
        gw.io(input=prompt)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
            try:
                out, err = await asyncio.wait_for(proc.communicate(prompt.encode("utf-8")),
                                                  timeout=timeout_seconds)
                raw = out.decode("utf-8", "replace")
                events = parse_events(raw)
                if proc.returncode == 0:
                    status = "success"
                else:
                    failure = ("; ".join(events["errors"]) or err.decode("utf-8", "replace")[-1000:]
                               or f"codex exited {proc.returncode}")
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                status, failure = "timeout", f"codex timed out after {timeout_seconds}s"
        except OSError as e:
            failure = f"codex could not start: {e}"
        try:
            last = open(last_path, encoding="utf-8").read().strip()
        except OSError:
            last = ""
        last = last or events["last_message"]
        if status == "success" and not last:
            status, failure = "failed", "codex finished without a final message"
        limited = bool(failure and _RATE_LIMIT_RE.search(failure))
        if limited:
            _cooldown_until = time.time() + LIMIT_PAUSE_SECONDS
            logger.warning(f"[Codex] usage limit — Codex paused for {LIMIT_PAUSE_SECONDS // 60} min: {failure[:200]}")
        gw.io(output=last or failure)
        gw.record(status=status, output_text=last, failure_reason=failure, model=model or "codex",
                  rate_limited=limited,
                  cli_result={"usage": {"input_tokens": events["input_tokens"],
                                        "cache_read_input_tokens": events["cached_input_tokens"],
                                        "output_tokens": events["output_tokens"]}})
    shutil.rmtree(tmp, ignore_errors=True)
    ended = datetime.now()
    return PTYPhaseResult(
        session_id=events["session_id"] or "codex", phase_name=phase_name, status=status,
        exit_code=0 if status == "success" else 1, output_text=last, raw_output_text=raw[-20000:],
        marker_payload=None, started_at=started, ended_at=ended,
        duration_seconds=(ended - started).total_seconds(), log_dir="", raw_log_path="",
        event_log_path="", failure_reason=failure, timed_out=(status == "timeout"),
        cli_result={"engine": "codex", "usage": {"input_tokens": events["input_tokens"],
                                                  "output_tokens": events["output_tokens"]}},
    )
