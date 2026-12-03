"""Claude CLI phase runtime: one phase = one ``claude --print --output-format json``
subprocess over plain pipes.

⚠️ 이름에 남은 "PTY" (모듈명, ``PTYPhaseSession``, ``claude_service._run_phase_via_pty``)
는 역사적 이름이다. 2026-05-19 PTY 로 옮겼다가(6f65c0e6) 다음 날 trust 다이얼로그 때문에
``--print`` 를 다시 붙였고(546fc072), 그 뒤로 PTY 는 CLI 동작을 하나도 바꾸지 못한 채
ANSI/OSC 찌꺼기 제거·TUI 줄바꿈 복원·워치독 스레드만 남겼다. CLI 는 ``--print`` 가 있으면
TTY 여부와 무관하게 비대화형(entrypoint ``sdk-cli``)으로 판정한다(바이너리 2.1.281 확인).
그래서 전송을 파이프로, 결과를 ``--output-format json`` 의 구조화된 응답으로 바꿨다.
이름은 15개 넘는 테스트가 패치 대상으로 잡고 있어 그대로 둔다.

What the JSON envelope gives us over scraping stdout:
- ``result``   — the final answer text, clean (no TUI redraws to undo)
- ``is_error`` — the CLI's own failure verdict (model 404, prompt too long, limits…);
  the message itself is still in ``result``, so the string-based guards in
  ``claude_service`` keep working on it unchanged
- ``usage`` / ``total_cost_usd`` / ``num_turns`` / ``session_id`` — recorded on the
  result and in ``events.jsonl`` instead of being reconstructed from session files
"""
import asyncio
import concurrent.futures
import json
import logging
import os
import re
import shutil
import signal
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional


logger = logging.getLogger(__name__)

MARKER_PREFIX = "__AGENT_PHASE_DONE__:"
MARKER_PREFIX_ALIASES = (
    "__AGENT_PHASE_DONE__:",
    "__AGENT_PHASE_DONE:",
    "AGENT_PHASE_DONE__:",
    "AGENT_PHASE_DONE:",
)
# Placeholder values used in the prompt template example marker. If Claude quotes
# the instructions back, the example marker would otherwise be mistaken for a real
# completion marker.
TEMPLATE_PLACEHOLDER_CHANGED_FILES = ["path/if/known"]
# Directory name kept from the PTY era: prompt_usage_probe and past incident notes
# locate sessions by this path.
SESSION_LOG_DIR = Path(__file__).parent.parent.parent / "ai_outputs" / "pty_sessions"
SESSION_LOG_DIR.mkdir(parents=True, exist_ok=True)

#: Args every Claude prompt phase runs with. ``--print`` skips the workspace trust
#: dialog (every isolated clone is a "new" directory); json gives the envelope above.
CLAUDE_PRINT_JSON_ARGS = ("--print", "--output-format", "json")


class PTYRuntimeError(Exception):
    """Base error for phase runtime failures."""


class CompletionMarkerError(PTYRuntimeError):
    """Raised when the completion marker is missing or malformed."""


@dataclass
class PhaseWatchdogConfig:
    # The only bound. `--print` emits nothing until the run ends, so there is no
    # output to measure idleness against (idle detection was already disabled for
    # that reason under PTY).
    timeout_seconds: int
    terminate_grace_seconds: int = 10
    kill_grace_seconds: int = 5


@dataclass
class PTYPhaseRequest:
    session_key: str
    phase_name: str
    command: list[str]
    prompt: str
    cwd: str
    env: Dict[str, str]
    ticket_id: Optional[int] = None
    expect_completion_marker: bool = True
    watchdog: PhaseWatchdogConfig = field(default_factory=lambda: PhaseWatchdogConfig(timeout_seconds=1800))
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PTYPhaseResult:
    session_id: str
    phase_name: str
    status: str
    exit_code: Optional[int]
    output_text: str
    raw_output_text: str
    marker_payload: Optional[dict]
    started_at: datetime
    ended_at: datetime
    duration_seconds: float
    log_dir: str
    raw_log_path: str
    event_log_path: str
    failure_reason: Optional[str] = None
    marker_found: bool = False
    malformed_marker: bool = False
    duplicate_marker: bool = False
    timed_out: bool = False
    # Always False — kept because six callers still test `timed_out or idle_timed_out`.
    idle_timed_out: bool = False
    canceled: bool = False
    # The CLI's JSON envelope minus `result` (usage, total_cost_usd, num_turns,
    # session_id, is_error, subtype, …). None when stdout was not a JSON envelope.
    cli_result: Optional[dict] = None


def build_runtime_env(base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = dict(base_env or os.environ.copy())
    # A CLAUDECODE left over from a parent Claude session makes the CLI refuse to
    # start ("nested session").
    env.pop("CLAUDECODE", None)
    # The Langfuse secret key reads every trace of the project — all tickets' prompts and
    # answers — through Langfuse's public API. The model's tools must not see it (llm_trace).
    from app.services.llm_trace import strip_trace_env

    strip_trace_env(env)
    # FACTORY_CLAUDE_AUTH=api_key: the key pays, not an inherited subscription token (claude_auth)
    from app.core.claude_auth import OAUTH_ENV, api_key_mode
    if api_key_mode(env):
        for k in OAUTH_ENV:
            env.pop(k, None)
    env.setdefault("NO_COLOR", "1")
    env.setdefault("LANG", "en_US.UTF-8")
    env.setdefault("LC_ALL", "en_US.UTF-8")
    return env


# Env a model-facing CLI on the HOST gets when it answers users (대화하기, 질문) — what the CLI
# itself needs to run and authenticate, nothing of the factory's. Those phases run model-written
# shell (`mysql`, Bash) with `--dangerously-skip-permissions`; inheriting the factory's env
# handed them MYSQL_PASSWORD (often root), FACTORY_LOCAL_APP_DB_PASSWORD, AWS keys and bot tokens.
# Same spirit as the container allowlist in sandbox_runner (`ANTHROPIC_*`, `CLAUDE_CODE_*`).
_MODEL_ENV_EXACT = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TMP", "TEMP",
    "LANG", "LC_ALL", "LC_CTYPE", "TERM", "NO_COLOR", "TZ",
    "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "CLAUDE_CONFIG_DIR",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
})
_MODEL_ENV_PREFIXES = ("ANTHROPIC_",)
# ...minus the `ANTHROPIC_*` names that are a SESSION's identity or secret, not the CLI's auth
# (PR #36 re-review; names from the CLI binary 2.1.287). Auth/config stays: API_KEY, AUTH_TOKEN,
# BASE_URL, the *_BASE_URL / *_API_KEY / *_AUTH_TOKEN of each backend, model names, IDENTITY_TOKEN
# (workload-identity auth).
_MODEL_ENV_ANTHROPIC_DENY = frozenset({
    "ANTHROPIC_SESSION_ID", "ANTHROPIC_WORK_ID", "ANTHROPIC_WORK_SECRET",
    "ANTHROPIC_WEBHOOK_SIGNING_KEY", "ANTHROPIC_ENVIRONMENT_KEY",
})
_MODEL_ENV_ANTHROPIC_DENY_PREFIXES = ("ANTHROPIC_SECRET_",)
# `CLAUDE_CODE_*` by NAME, not by prefix. The prefix also carries the identity of a Claude Code
# session the factory itself was started from (a worktree server) — session / remote / bridge /
# host ids, messaging socket+token, tool-use / task ids, MCP serve token, coordinator / agent-team
# switches. A deny list of those (PR #33 follow-up) still let ten more through (PR #36 review,
# names taken from the CLI binary), and every new CLI release can add one. So: only what the CLI
# needs to authenticate and to behave as configured. Anything else → `FACTORY_MODEL_ENV_EXTRA`.
# ⚠️ An auth / backend / proxy name missing here silently drops that installation back to
# keychain auth (or fails it) — the first cut missed ten (PR #36 re-review). Names are checked
# against the CLI binary in tests/test_local_app_db.py when it is present.
_MODEL_ENV_CLAUDE_CODE = frozenset({
    "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_GATEWAY", "CLAUDE_CODE_GATEWAY_TOKEN",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS", "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD", "CLAUDE_CODE_USE_MANTLE",
    "CLAUDE_CODE_SKIP_BEDROCK_AUTH", "CLAUDE_CODE_SKIP_VERTEX_AUTH", "CLAUDE_CODE_SKIP_FOUNDRY_AUTH",
    "CLAUDE_CODE_SKIP_ANTHROPIC_AWS_AUTH", "CLAUDE_CODE_SKIP_ANTHROPIC_GOOGLE_CLOUD_AUTH",
    "CLAUDE_CODE_SKIP_MANTLE_AUTH",
    "CLAUDE_CODE_CERT_STORE", "CLAUDE_CODE_HTTPS_PROXY", "CLAUDE_CODE_HTTP_PROXY", "CLAUDE_CODE_PROXY_URL",
    "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS",
    "CLAUDE_CODE_API_KEY_HELPER_TTL_MS",
    "CLAUDE_CODE_CLIENT_CERT", "CLAUDE_CODE_CLIENT_KEY", "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE",
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS", "CLAUDE_CODE_SUBAGENT_MODEL",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "CLAUDE_CODE_DISABLE_TERMINAL_TITLE",
})


def model_cli_env(extra: Optional[Dict[str, str]] = None,
                  base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Allowlisted env for a model-facing CLI on the host, plus `extra` (e.g. the DB_* of a
    read-only project reader). The disk is NOT covered: a host CLI with skip-permissions can
    still read files the factory user can (db_config.json, ~/.aws) — only a container fixes that."""
    src = dict(os.environ if base_env is None else base_env)
    # A Bedrock / Vertex setup authenticates the CLI with AWS_* / GOOGLE_* — name them explicitly
    # (comma list) rather than widening the allowlist for everyone.
    opt_in = {n.strip() for n in (src.get("FACTORY_MODEL_ENV_EXTRA") or "").split(",") if n.strip()}
    env = {k: v for k, v in src.items()
           if k in _MODEL_ENV_EXACT or k in _MODEL_ENV_CLAUDE_CODE or k in opt_in
           or (k.startswith(_MODEL_ENV_PREFIXES) and k not in _MODEL_ENV_ANTHROPIC_DENY
               and not k.startswith(_MODEL_ENV_ANTHROPIC_DENY_PREFIXES))}
    # FACTORY_CLAUDE_AUTH=api_key: the subscription's token must not decide who pays (app/core/claude_auth.py)
    from app.core.claude_auth import OAUTH_ENV, api_key_mode
    if api_key_mode(src):
        for k in OAUTH_ENV:
            env.pop(k, None)
    # ⚠️ not build_runtime_env(env): it treats an EMPTY dict as "no base" and copies os.environ
    env.setdefault("NO_COLOR", "1")
    env.setdefault("LANG", "en_US.UTF-8")
    env.setdefault("LC_ALL", "en_US.UTF-8")
    if extra:
        env.update({k: str(v) for k, v in extra.items()})
    return env


def append_completion_marker_instructions(prompt: str, phase_name: str) -> str:
    marker_block = f"""

FINALIZATION REQUIREMENTS FOR THIS PHASE:
- Complete the task normally.
- Keep your normal response format/content exactly as needed for the task.
- After your normal response, emit exactly one final completion marker on a new line.
- The marker format MUST be:
{MARKER_PREFIX}{{"status":"success","phase":"{phase_name}","summary":"short summary","changed_files":["path/if/known"],"tests_passed":true}}
- If the phase cannot be completed successfully, still emit the marker with `"status":"error"` and a short `"summary"`.
- Do not emit more than one completion marker.
"""
    return prompt.rstrip() + marker_block


def parse_cli_json_envelope(stdout_text: str) -> Optional[dict]:
    """Return the ``--output-format json`` envelope, or None if stdout isn't one.

    None covers commands that never asked for JSON (``claude --version``) and a CLI
    that died before printing its envelope — the caller then falls back to raw stdout.
    """
    text = (stdout_text or "").strip()
    # Whole stdout first (the normal case: one JSON line), then the last line that
    # is an envelope — a stray notice printed ahead of it must not turn the raw
    # JSON blob into the "answer".
    for candidate in (text, *reversed(text.splitlines())):
        candidate = candidate.strip()
        if not candidate.startswith("{"):
            continue
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and payload.get("type") == "result":
            return payload
    return None


def _cli_error_reason(envelope: dict) -> str:
    detail = str(envelope.get("result") or "").strip()[:300]
    tags = [str(envelope.get(k)) for k in ("subtype", "api_error_status", "terminal_reason") if envelope.get(k)]
    return f"claude CLI reported error ({'/'.join(tags) or 'is_error'}): {detail}".rstrip(": ")


def _extract_balanced_json(text: str, start_index: int) -> Optional[tuple[int, int, str]]:
    brace_start = text.find("{", start_index)
    if brace_start == -1:
        return None

    depth = 0
    in_string = False
    escaped = False
    for idx in range(brace_start, len(text)):
        ch = text[idx]
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return brace_start, idx + 1, text[brace_start:idx + 1]
    return None


def _find_all_marker_positions(output_text: str) -> list[tuple[int, str]]:
    matches: list[tuple[int, str]] = []
    for prefix in MARKER_PREFIX_ALIASES:
        start = 0
        while True:
            idx = output_text.find(prefix, start)
            if idx == -1:
                break
            matches.append((idx, prefix))
            start = idx + 1
    matches.sort(key=lambda item: item[0])
    return matches


def _is_prompt_template_marker(payload: Optional[dict]) -> bool:
    if not isinstance(payload, dict):
        return False
    return payload.get("changed_files") == TEMPLATE_PLACEHOLDER_CHANGED_FILES


def parse_completion_marker(output_text: str) -> tuple[Optional[dict], str, bool, bool]:
    matches = _find_all_marker_positions(output_text)
    if not matches:
        return None, output_text.strip(), False, False

    parsed: list[tuple[int, int, dict]] = []
    seen_payload_spans: set[tuple[int, int]] = set()
    deferred_error: Optional[CompletionMarkerError] = None
    for start_idx, prefix in matches:
        payload_info = _extract_balanced_json(output_text, start_idx + len(prefix))
        if payload_info is None:
            deferred_error = CompletionMarkerError(
                "completion marker found but JSON payload is incomplete"
            )
            continue
        json_start, json_end, json_text = payload_info
        # Multiple alias prefixes can match overlapping positions for the same
        # marker (e.g. "__AGENT_PHASE_DONE__:" and "AGENT_PHASE_DONE__:" both
        # match the same JSON). Dedupe by the JSON span so we don't double-count.
        if (json_start, json_end) in seen_payload_spans:
            continue
        seen_payload_spans.add((json_start, json_end))
        try:
            payload = json.loads(json_text)
        except json.JSONDecodeError as exc:
            deferred_error = CompletionMarkerError(
                f"completion marker JSON is invalid: {exc}"
            )
            continue
        if _is_prompt_template_marker(payload):
            # Skip the prompt template example that Claude's TUI echoes back.
            continue
        parsed.append((start_idx, json_end, payload))

    if not parsed:
        if deferred_error is not None:
            raise deferred_error
        return None, output_text.strip(), False, False

    first_idx, first_end, first_payload = parsed[0]
    remaining = (output_text[:first_idx] + output_text[first_end:]).strip()
    duplicate = len(parsed) > 1
    return first_payload, remaining, True, duplicate


#: 완료 마커의 `status` 가 **에러를 보고할 때** 쓰는 값들. 이 목록에 걸릴 때만 페이즈를 실패시킨다.
#: 프롬프트는 `"success"` / `"error"` 둘만 안내하지만 모델은 동의어를 쓴다 — 실측:
#: `{"status":"completed","ticket":"3111"}` (#3111 2차, 2026-08-03).
_MARKER_ERROR_STATUSES = frozenset({
    "error", "errored", "failed", "failure", "fail",
    "aborted", "abort", "canceled", "cancelled", "incomplete",
})


def _marker_reports_error(status) -> bool:
    """마커가 **에러를 보고했는가**. 판단이 안 서면 False(= 성공으로 본다).

    ⚠️ 허용 목록(`status == "success"` 만 통과)이 아니라 **거부 목록**인 것이 이 함수의 전부다.
    마커는 Claude 의 **자기 보고**일 뿐이고, 실제 근거는 작업 결과물(커밋될 diff)이다. 그래서
    모르는 단어를 만나면 작업을 버리는 쪽이 아니라 살리는 쪽으로 기운다 — 버리면 워크스페이스가
    폐기되고 클론부터 다시 돌아 **완주한 작업이 통째로 사라진다**.

    허용 목록이었을 때 실제로 잃은 것: #2965 1차 17분, #3111 2차 18분(1,462자 요약문과 함께).
    두 번 다 Claude 는 일을 끝냈고, `"success"` 대신 동의어를 적었다는 이유로 버려졌다.

    프롬프트를 더 강하게 적는 방식은 택하지 않았다 — 모델이 동의어를 쓰는 것을 문구로 100%
    막을 수 없고, 못 막을 때의 대가가 18분이다. 판정 쪽을 관대하게 두는 편이 싸다.
    """
    if not isinstance(status, str):
        return False
    return status.strip().lower() in _MARKER_ERROR_STATUSES


def decide_phase_status(
    *,
    cancel_requested: bool,
    timed_out: bool,
    idle_timed_out: bool,
    duplicate_marker: bool,
    malformed_marker: bool,
    marker_found: bool,
    marker_payload: Optional[dict],
    exit_code: Optional[int],
    failure_reason: Optional[str],
) -> tuple[str, Optional[str]]:
    """Decide a phase's final ``(status, failure_reason)``.

    Extracted from ``_collect_until_done`` so the ladder is testable without
    spawning the CLI.
    """
    if cancel_requested:
        return "canceled", failure_reason
    if timed_out or idle_timed_out:
        return "failed", failure_reason
    if duplicate_marker:
        return "failed", failure_reason or "duplicate completion marker detected"
    if failure_reason:
        return "failed", failure_reason
    if marker_payload and _marker_reports_error(marker_payload.get("status")):
        return "failed", marker_payload.get("summary") or "phase reported error"
    if exit_code not in (None, 0) and not marker_found and not malformed_marker:
        # exit_code was recorded but never consulted, so a CLI that died with a nonzero
        # code while printing a short error to stdout came back as status="success" —
        # that is how `Prompt is too long` (exit 1, 18 chars) was accepted as a ticket
        # work summary (#2834/#2837). A marker-confirmed run is deliberately left alone
        # (under PTY the runtime SIGTERMed the CLI after the marker, so a nonzero code
        # there was our own teardown; with JSON output a real CLI failure now arrives
        # as `is_error` → failure_reason, handled above). malformed_marker is excluded
        # for the same reason it never failed the phase before — the work finished,
        # only Claude's self-report was unparseable.
        return "failed", f"claude CLI exited with code {exit_code} and no completion marker"
    # malformed_marker alone does NOT fail the phase.
    return "success", failure_reason


# How long to keep reading stdout/stderr after the CLI has exited.
_PIPE_EOF_GRACE_SECONDS = 5
_EXIT_POLL_SECONDS = 0.2


class PTYPhaseSession:
    """Run one phase: spawn the CLI over pipes, feed the prompt on stdin, wait for exit.

    The child gets its own process group so timeout/cancel reach every descendant
    (MCP servers, dev servers a ticket started, …), not just the CLI.
    """

    def __init__(
        self,
        request: PTYPhaseRequest,
        event_callback: Optional[Callable[[dict], Any]] = None,
    ) -> None:
        self.request = request
        self.event_callback = event_callback
        self.session_id = uuid.uuid4().hex[:12]
        self.started_at = datetime.now(timezone.utc)
        self._started_monotonic = time.monotonic()
        self.ended_at: Optional[datetime] = None
        self._process: Optional[asyncio.subprocess.Process] = None
        self._cancel_requested = False
        self._log_dir = SESSION_LOG_DIR / f"ticket_{request.ticket_id or 'none'}" / f"{request.phase_name}_{self.session_id}"
        self._log_dir.mkdir(parents=True, exist_ok=True)
        self._raw_log_path = self._log_dir / "raw.log"
        self._event_log_path = self._log_dir / "events.jsonl"
        self._prompt_path = self._log_dir / "prompt.txt"

    @property
    def process(self) -> Optional[asyncio.subprocess.Process]:
        return self._process

    async def cancel(self, reason: str = "canceled") -> None:
        self._cancel_requested = True
        await self._terminate(reason=reason)

    async def run(self) -> PTYPhaseResult:
        """Every CLI phase in the factory ends here, so this is where the LLM gateway sits
        (app/services/llm_gateway.py): admission (fleet cooldown, in-flight cap), the call
        ledger, and the rate-limit cooldown it writes for the whole fleet."""
        from app.services import llm_gateway

        req = self.request
        model = None
        if "--model" in req.command:
            i = req.command.index("--model")
            model = req.command[i + 1] if i + 1 < len(req.command) else None
        try:
            async with llm_gateway.call(
                channel="cli", phase_name=req.phase_name, ticket_id=req.ticket_id,
                project_id=(req.metadata or {}).get("project_id"), model=model,
                timeout_seconds=int(req.watchdog.timeout_seconds or 1800),
            ) as gw:
                gw.io(input=req.prompt)           # before the run: a crash still shows the prompt
                cli_trace = gw.cli_env()          # the CLI's own spans nest under this call (llm_trace)
                if cli_trace:
                    self.request.env = {**(self.request.env or build_runtime_env()), **cli_trace}
                result = await self._run_unguarded()
                gw.io(output=result.output_text or result.failure_reason)
                gw.record(status=result.status, output_text=result.output_text,
                          raw_output_text=result.raw_output_text, failure_reason=result.failure_reason,
                          cli_result=result.cli_result, model=model)
                return result
        except llm_gateway.GatewayRefused as refused:
            # Reported in the CLI's own words so the existing classification treats it as
            # a rate limit (non-attempt) — nothing downstream needs to know about the gateway.
            text = refused.as_cli_text()
            await self._emit_event("gateway_refused", {"kind": refused.kind, "reason": str(refused)})
            self._raw_log_path.write_text(text, encoding="utf-8")
            return self._build_result(status="persistent_error", exit_code=None, output_text=text,
                                      raw_output_text=text, failure_reason=text)

    async def _run_unguarded(self) -> PTYPhaseResult:
        self._prompt_path.write_text(self.request.prompt, encoding="utf-8")
        try:
            self._process = await asyncio.create_subprocess_exec(
                *self.request.command,
                cwd=self.request.cwd,
                env=self.request.env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except FileNotFoundError:
            reason = f"claude CLI not found: {self.request.command[0]}"
            await self._emit_event("session_finished", {"status": "failed", "exit_code": None, "failure_reason": reason})
            return self._build_result(status="failed", exit_code=None, output_text="", raw_output_text="", failure_reason=reason)

        await self._emit_event(
            "session_started",
            {"pid": self._process.pid, "cwd": self.request.cwd, "command": self.request.command},
        )
        try:
            if self._cancel_requested:
                # cancel() arrived while the spawn was being awaited, when there was
                # no process to signal yet — honour it now instead of running to the end.
                await self._terminate(reason="canceled_before_start")
            return await self._collect_until_done()
        except asyncio.CancelledError:
            # The awaiting task was cancelled (e.g. service shutdown): don't orphan the CLI.
            self._cancel_requested = True
            await asyncio.shield(self._terminate(reason="task_cancelled"))
            raise
        finally:
            # A pipe still held by a detached grandchild keeps the transport (and its
            # fds) open forever; this server runs for weeks, so close it ourselves.
            # asyncio.subprocess.Process exposes no public close().
            transport = getattr(self._process, "_transport", None)
            if transport is not None:
                transport.close()

    async def _collect_until_done(self) -> PTYPhaseResult:
        process = self._process
        assert process is not None
        watchdog = self.request.watchdog
        stdout_buf, stderr_buf = bytearray(), bytearray()
        # Drain into buffers we own rather than communicate(): completion is the CLI
        # *exiting*, not pipe EOF. A detached grandchild (a dev server a ticket left
        # running) can hold stdout open forever — communicate() would then wait out
        # the whole timeout and, cancelled, drop what it had already read.
        io_tasks = [
            asyncio.ensure_future(self._feed_stdin(process)),
            asyncio.ensure_future(self._drain(process.stdout, stdout_buf)),
            asyncio.ensure_future(self._drain(process.stderr, stderr_buf)),
        ]
        # ⚠️ Not process.wait(): from Python 3.11 it returns only once every pipe has
        # closed, so a leftover child holding stdout turned a finished run into a
        # timeout (reproduced on 3.11/3.12; 3.10 hid it). `returncode` is set the
        # moment the child is reaped, independent of the pipes.
        exit_wait = asyncio.ensure_future(self._wait_for_exit(process))
        timed_out = False
        failure_reason: Optional[str] = None
        try:
            done, _ = await asyncio.wait({exit_wait}, timeout=watchdog.timeout_seconds)
            if not done:
                timed_out = True
                failure_reason = f"phase timeout after {watchdog.timeout_seconds}s"
                await self._emit_event("phase_timeout", {"reason": failure_reason})
                await self._terminate(reason="timeout")
            _, pending = await asyncio.wait(io_tasks, timeout=_PIPE_EOF_GRACE_SECONDS)
            if pending:
                # The CLI is gone but something it started still holds our pipes
                # (an MCP server, a browser, a server a ticket left running). Under
                # PTY the session leader's exit hung those up; do the same.
                await self._emit_event("pipe_eof_grace_elapsed", {"pending": len(pending)})
                self._kill_group(signal.SIGKILL)
                await asyncio.wait(pending, timeout=1)
        finally:
            for task in (*io_tasks, exit_wait):
                task.cancel()
        exit_code = process.returncode
        stdout_bytes, stderr_bytes = bytes(stdout_buf), bytes(stderr_buf)

        stdout_text = stdout_bytes.decode("utf-8", errors="replace") if stdout_bytes else ""
        stderr_text = stderr_bytes.decode("utf-8", errors="replace") if stderr_bytes else ""
        raw_output_text = stdout_text + (f"\n----- STDERR -----\n{stderr_text}" if stderr_text else "")
        self._raw_log_path.write_text(raw_output_text, encoding="utf-8")

        envelope = parse_cli_json_envelope(stdout_text)
        cli_result: Optional[dict] = None
        if envelope is not None:
            output_text = str(envelope.get("result") or "")
            cli_result = {k: v for k, v in envelope.items() if k != "result"}
            if envelope.get("is_error") and failure_reason is None:
                failure_reason = _cli_error_reason(envelope)
        else:
            output_text = stdout_text

        marker_payload: Optional[dict] = None
        marker_found = malformed_marker = duplicate_marker = False
        if self.request.expect_completion_marker:
            try:
                marker_payload, stripped, marker_found, duplicate_marker = parse_completion_marker(output_text)
                output_text = stripped
            except CompletionMarkerError:
                # Prefix present but JSON unparseable: the work finished, only Claude's
                # self-report is broken — not a failure by itself (decide_phase_status).
                malformed_marker = True
            if not output_text.strip() and marker_payload:
                output_text = str(marker_payload.get("summary") or "")
            if (
                failure_reason is None
                and not marker_found
                and not malformed_marker
                and not output_text.strip()
            ):
                failure_reason = "completion marker missing and output empty"
            if duplicate_marker and failure_reason is None:
                failure_reason = "duplicate completion marker detected"

        if (
            envelope is None
            and exit_code not in (None, 0)
            and failure_reason is None
            and not marker_found
            and not malformed_marker
        ):
            # The CLI died before printing its envelope: stderr is the only account of why.
            detail = (stderr_text or stdout_text).strip()[:500]
            failure_reason = f"claude CLI exit code {exit_code}" + (f": {detail}" if detail else "")

        status, failure_reason = decide_phase_status(
            cancel_requested=self._cancel_requested,
            timed_out=timed_out,
            idle_timed_out=False,
            duplicate_marker=duplicate_marker,
            malformed_marker=malformed_marker,
            marker_found=marker_found,
            marker_payload=marker_payload,
            exit_code=exit_code,
            failure_reason=failure_reason,
        )

        finished_payload: Dict[str, Any] = {
            "status": status,
            "exit_code": exit_code,
            "duration_seconds": (datetime.now(timezone.utc) - self.started_at).total_seconds(),
            "failure_reason": failure_reason,
            "marker_found": marker_found,
            "duplicate_marker": duplicate_marker,
            "malformed_marker": malformed_marker,
            "stdout_length": len(stdout_text),
            "stderr_length": len(stderr_text),
        }
        if cli_result is not None:
            for key in ("is_error", "subtype", "num_turns", "total_cost_usd", "usage", "session_id", "duration_api_ms"):
                if key in cli_result:
                    finished_payload[f"cli_{key}"] = cli_result[key]
        await self._emit_event("session_finished", finished_payload)

        return self._build_result(
            status=status,
            exit_code=exit_code,
            output_text=output_text,
            raw_output_text=raw_output_text,
            failure_reason=failure_reason,
            marker_payload=marker_payload,
            marker_found=marker_found,
            malformed_marker=malformed_marker,
            duplicate_marker=duplicate_marker,
            timed_out=timed_out,
            cli_result=cli_result,
        )

    async def _feed_stdin(self, process: asyncio.subprocess.Process) -> None:
        stdin = process.stdin
        if stdin is None:
            return
        try:
            stdin.write(self.request.prompt.encode("utf-8"))
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass  # CLI exited before reading its prompt; its exit code/stderr say why
        finally:
            try:
                stdin.close()
                # Retrieve the close result, or asyncio logs "Future exception was
                # never retrieved: BrokenPipeError" when the CLI skipped its stdin.
                await stdin.wait_closed()
            except Exception:
                pass

    @staticmethod
    async def _drain(stream: Optional[asyncio.StreamReader], buf: bytearray) -> None:
        if stream is None:
            return
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                return
            buf.extend(chunk)

    def _build_result(self, *, status: str, exit_code: Optional[int], output_text: str,
                      raw_output_text: str, failure_reason: Optional[str], **extra: Any) -> PTYPhaseResult:
        self.ended_at = datetime.now(timezone.utc)
        return PTYPhaseResult(
            session_id=self.session_id,
            phase_name=self.request.phase_name,
            status=status,
            exit_code=exit_code,
            output_text=output_text.strip(),
            raw_output_text=raw_output_text,
            marker_payload=extra.pop("marker_payload", None),
            started_at=self.started_at,
            ended_at=self.ended_at,
            duration_seconds=(self.ended_at - self.started_at).total_seconds(),
            log_dir=str(self._log_dir),
            raw_log_path=str(self._raw_log_path),
            event_log_path=str(self._event_log_path),
            failure_reason=failure_reason,
            canceled=self._cancel_requested,
            **extra,
        )

    async def _terminate(self, reason: str) -> None:
        process = self._process
        if process is None or process.returncode is not None:
            return
        await self._emit_event("session_terminating", {"reason": reason})
        watchdog = self.request.watchdog
        for sig, grace in ((signal.SIGTERM, watchdog.terminate_grace_seconds),
                           (signal.SIGKILL, watchdog.kill_grace_seconds)):
            if not self._kill_group(sig):
                return
            try:
                await asyncio.wait_for(self._wait_for_exit(process), timeout=grace)
                return
            except asyncio.TimeoutError:
                continue

    def _kill_group(self, sig: int) -> bool:
        """Signal the CLI's whole process group. False if the group is already gone."""
        if self._process is None:
            return False
        try:
            os.killpg(self._process.pid, sig)
            return True
        except (ProcessLookupError, PermissionError):
            return False

    @staticmethod
    async def _wait_for_exit(process: asyncio.subprocess.Process) -> int:
        while process.returncode is None:
            await asyncio.sleep(_EXIT_POLL_SECONDS)
        return process.returncode

    async def _emit_event(self, event_type: str, payload: Dict[str, Any]) -> None:
        event = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "session_id": self.session_id,
            "ticket_id": self.request.ticket_id,
            "phase_name": self.request.phase_name,
            "session_key": self.request.session_key,
            "event_type": event_type,
            "elapsed_seconds": round(time.monotonic() - self._started_monotonic, 3),
            "payload": payload,
            "metadata": self.request.metadata,
        }
        with self._event_log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        if self.event_callback is not None:
            maybe_awaitable = self.event_callback(event)
            if asyncio.iscoroutine(maybe_awaitable):
                await maybe_awaitable


def build_claude_command(
    *,
    claude_cmd: Optional[str] = None,
    model: Optional[str] = None,
    extra_args: Optional[list[str]] = None,
) -> list[str]:
    command = [claude_cmd or shutil.which("claude") or "claude", "--dangerously-skip-permissions"]
    if extra_args:
        command.extend(extra_args)
    if model and model != "default":
        from app.services.model_alias import resolve_model_alias
        command.extend(["--model", resolve_model_alias(model)])
    return command


async def run_claude_print_phase(
    *,
    phase_name: str,
    prompt: str,
    cwd: str,
    timeout_seconds: int = 120,
    session_key: Optional[str] = None,
    model: Optional[str] = None,
    claude_cmd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    ticket_id: Optional[int] = None,
    metadata: Optional[Dict[str, Any]] = None,
    extra_args: Optional[list[str]] = None,
) -> PTYPhaseResult:
    """Run a prompt-only phase with no completion marker; ``output_text`` is the answer.

    For callers outside ``claude_service`` (spec_gen, design_forge, design_guide).
    Same session as ticket phases, just without the marker contract.
    """
    request = PTYPhaseRequest(
        session_key=session_key or phase_name,
        phase_name=phase_name,
        command=build_claude_command(
            claude_cmd=claude_cmd,
            model=model,
            extra_args=[*CLAUDE_PRINT_JSON_ARGS, *(extra_args or [])],
        ),
        prompt=prompt,
        cwd=cwd,
        env=build_runtime_env(env or os.environ.copy()),
        ticket_id=ticket_id,
        expect_completion_marker=False,
        watchdog=PhaseWatchdogConfig(timeout_seconds=timeout_seconds),
        metadata=metadata or {},
    )
    return await PTYPhaseSession(request=request).run()


def run_claude_print_phase_sync(
    *,
    phase_name: str,
    prompt: str,
    cwd: str,
    timeout_seconds: int = 120,
    session_key: Optional[str] = None,
    model: Optional[str] = None,
    claude_cmd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    ticket_id: Optional[int] = None,
    metadata: Optional[Dict[str, Any]] = None,
    extra_args: Optional[list[str]] = None,
) -> PTYPhaseResult:
    """Synchronous wrapper for :func:`run_claude_print_phase`.

    Runs the async function on a fresh event loop, using a thread when an outer
    loop is already running.
    """
    def _runner() -> PTYPhaseResult:
        return asyncio.run(
            run_claude_print_phase(
                phase_name=phase_name,
                prompt=prompt,
                cwd=cwd,
                timeout_seconds=timeout_seconds,
                session_key=session_key,
                model=model,
                claude_cmd=claude_cmd,
                env=env,
                ticket_id=ticket_id,
                metadata=metadata,
                extra_args=extra_args,
            )
        )

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return _runner()

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(_runner).result()
