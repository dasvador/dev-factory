"""`execute_ticket` → `sdk_executor.run_task` bridge (`FACTORY_EXECUTOR_MODE=sdk`).

The factory's ticket phases (`execute_ticket`, `execute_ticket_with_constraints`) go
through `ClaudeService._run_execute_phase`. In the default mode (`cli`) that is the
existing `_run_phase_via_pty` — one `claude --print` subprocess, optionally inside the
1단계 Docker sandbox. In `sdk` mode it is this module: the model loop runs on the host
through the Claude Agent SDK and every tool call executes in a `--network none`
container (see docs/architecture/sdk-executor.md).

The bridge returns a **`PTYPhaseResult`** so nothing downstream of the phase call
changes: `output_text` is the work summary (→ `ticket.solution`), `raw_output_text`
carries the SDK's error strings + stderr tail so `_detect_persistent_error` still
classifies rate-limit/auth failures, `timed_out`/`canceled` keep their meaning, and the
session log dir (`ai_outputs/pty_sessions/ticket_<id>/<phase>_<sid>/`) has the same
three files (prompt.txt, events.jsonl, raw.log) the PTY path writes.

Cancellation: `SdkPhaseHandle` is what goes into `ClaudeService._active_sessions`. It
has the same `session_id` + `async cancel(reason)` surface as `PTYPhaseSession`, so
`cancel_ticket_execution` and service shutdown work unchanged. Cancelling the task
unwinds `run_task`'s `async with SandboxContainer`, which removes the container.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional

from app.services import claude_pty_runtime
from app.services import run_fence
from app.services import ticket_resume
from app.services.claude_pty_runtime import PTYPhaseResult
from app.services.sandbox_runner import mount_root_for

logger = logging.getLogger(__name__)

MODES = ("cli", "sdk")
DEFAULT_MAX_TURNS = 300          # a 30-minute ticket makes far more than the skeleton's 60
STDERR_TAIL_LINES = 50


def executor_mode(environ: Optional[Mapping[str, str]] = None) -> str:
    """`sdk` (default) or `cli`.

    The default flipped to `sdk` once the SDK path stopped needing Docker: when the daemon
    is missing the TOOL BACKEND degrades to host execution (`sandbox_backend`), not the whole
    executor. Falling back to the CLI would throw away the things that have nothing to do
    with the container — the five-tool allowlist, the on-demand memory tools, per-tool-call
    metrics, turn/budget ceilings, and a prompt free of ancestor `CLAUDE.md`.
    """
    e = os.environ if environ is None else environ
    mode = (e.get("FACTORY_EXECUTOR_MODE") or "sdk").strip().lower()
    if mode not in MODES:
        logger.warning("[SdkPhase] unknown FACTORY_EXECUTOR_MODE=%r — using cli", mode)
        return "cli"
    return mode


def sdk_max_turns(environ: Optional[Mapping[str, str]] = None) -> int:
    e = os.environ if environ is None else environ
    try:
        return max(1, int(e.get("FACTORY_SDK_MAX_TURNS") or DEFAULT_MAX_TURNS))
    except ValueError:
        return DEFAULT_MAX_TURNS


def sdk_max_budget_usd(environ: Optional[Mapping[str, str]] = None) -> Optional[float]:
    e = os.environ if environ is None else environ
    raw = (e.get("FACTORY_SDK_MAX_BUDGET_USD") or "").strip()
    try:
        return float(raw) if raw else None
    except ValueError:
        return None


class SdkPhaseHandle:
    """Cancellable stand-in for PTYPhaseSession in `_active_sessions`."""

    def __init__(self, session_id: str, task: "asyncio.Task[Any]") -> None:
        self.session_id = session_id
        self._task = task
        self.cancel_reason: Optional[str] = None

    @property
    def cancel_requested(self) -> bool:
        return self.cancel_reason is not None

    async def cancel(self, reason: str = "canceled") -> None:
        self.cancel_reason = reason
        if not self._task.done():
            self._task.cancel()


BACKENDS = ("auto", "container", "local")


def configured_backend(environ: Optional[Mapping[str, str]] = None) -> str:
    """`FACTORY_SDK_BACKEND`: where the model's tool calls run.

    - `auto` (default): the isolated container when Docker answers, host execution otherwise.
    - `container`: require isolation — a missing daemon is an error, not a degradation.
    - `local`: always run the tools on the host (no isolation; CI boxes without Docker).
    """
    e = os.environ if environ is None else environ
    value = (e.get("FACTORY_SDK_BACKEND") or "auto").strip().lower()
    if value not in BACKENDS:
        logger.warning("[SdkPhase] unknown FACTORY_SDK_BACKEND=%r — using auto", value)
        return "auto"
    return value


async def resolve_backend(environ: Optional[Mapping[str, str]] = None) -> tuple:
    """`(backend, reason)` with backend in `("container", "local")`.

    Probing here rather than at `docker create` time is the point: a ticket should not get
    minutes in before discovering that Docker Desktop is not running.
    """
    want = configured_backend(environ)
    if want == "local":
        return "local", "FACTORY_SDK_BACKEND=local"
    from sdk_executor.container import ContainerConfig, docker_available

    ok, detail = await docker_available(ContainerConfig.from_env(environ))
    if ok:
        return "container", f"docker {detail}"
    if want == "container":
        raise RuntimeError(f"FACTORY_SDK_BACKEND=container but Docker is unusable: {detail}")
    logger.warning("[SdkPhase] Docker unusable (%s) — tools will run on the HOST with no isolation", detail)
    return "local", f"docker unavailable: {detail}"


_last_tool_sweep_error: Optional[str] = None


async def sweep_orphan_tool_containers() -> int:
    """Tool containers whose factory process died mid-run. The container runs `sleep infinity`
    and only `run_task`'s `async with` removes it, so a worker killed by -9/OOM left it running
    — still mounting the ticket's clone — while the re-claimed run started a second one
    (measured 2026-10-16: three left by kill -9 tests, up for hours). Only a DEAD owner's on
    this host are removed, so a sibling instance's live run is never touched. Run at startup by
    every role and periodically with the CI sweep. `FACTORY_SDK_BACKEND=local` makes none. Never raises."""
    global _last_tool_sweep_error
    if configured_backend() == "local":
        return 0
    try:
        from app.services.ci_sandbox import sweep_labelled_orphans
        from sdk_executor.container import OWNER_LABEL, SANDBOX_LABEL
        removed = await sweep_labelled_orphans(SANDBOX_LABEL, OWNER_LABEL)
    except Exception as e:  # noqa: BLE001
        # periodic on every instance — say it once, not every interval
        if str(e) != _last_tool_sweep_error:
            logger.warning("[SdkPhase] tool container orphan sweep skipped: %s", e)
        _last_tool_sweep_error = str(e)
        return 0
    _last_tool_sweep_error = None
    if removed:
        logger.info("[SdkPhase] removed %d tool container(s) left by a dead factory process", removed)
    return removed


def memory_tools_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """On-demand guide / past-case search under the SDK executor (sdk mode AND the
    tools' own switch). Read by the prompt assembly in claude_service too, so the
    push side and the pull side agree."""
    from app.services.sdk_memory_tools import memory_tools_enabled as _enabled
    return executor_mode(environ) == "sdk" and _enabled(environ)


def workspace_transport(environ: Optional[Mapping[str, str]] = None):
    """How the workspace reaches the container — `bind` (local default: the container
    edits the host clone in place) or `volume` (a seeded named volume; only a patch comes
    back, so the docker daemon may be on another instance). See sdk_executor/workspace.py."""
    from sdk_executor.workspace import WorkspaceTransport
    return WorkspaceTransport.from_env(environ)


async def prepare_workspace_volume(transport, *, volume: str, mount_root: str, emit) -> None:
    """Create + seed the workspace volume. Raises: a ticket that runs against an empty
    workspace looks exactly like a model failure, which is the worst way to lose a run."""
    from sdk_executor.container import ContainerConfig, docker_exec
    from sdk_executor.workspace import prepare_volume

    cfg = ContainerConfig.from_env()

    async def run(*argv, timeout=None):
        return await docker_exec(list(argv), timeout=timeout)

    uid = (cfg.user.split(":")[0] if cfg.user else "") or "1000"
    started = time.monotonic()
    await prepare_volume(run, cfg.docker_argv, transport, volume=volume,
                         host_mount_root=mount_root, image=cfg.image, uid=uid)
    emit("workspace_prepared", {"volume": volume, "mount_root": mount_root,
                                "seconds": round(time.monotonic() - started, 1)})


async def discard_workspace_volume(transport, *, volume: str, emit) -> None:
    from sdk_executor.container import ContainerConfig, docker_exec
    from sdk_executor.workspace import remove_volume

    cfg = ContainerConfig.from_env()

    async def run(*argv, timeout=None):
        return await docker_exec(list(argv), timeout=timeout)

    await remove_volume(run, cfg.docker_argv, transport, volume=volume)
    emit("workspace_discarded", {"volume": volume})


async def apply_workspace_patches(patches: Dict[str, str], *, mount_root: str, log_dir, emit) -> Optional[str]:
    """Apply what the container produced to the factory's own clones. Returns a failure
    reason, or None. The patch is also kept next to the session log — if applying fails,
    the run's work must not be unrecoverable."""
    from sdk_executor.workspace import apply_patch_argv

    if not patches:
        return None
    out_dir = log_dir / "patches"
    out_dir.mkdir(parents=True, exist_ok=True)
    applied, failed = [], []
    for rel, patch in sorted(patches.items()):
        safe = rel.replace("/", "_") or "root"
        (out_dir / f"{safe}.patch").write_text(patch, encoding="utf-8")
        repo_dir = mount_root if rel == "." else str(Path(mount_root) / rel)
        proc = await asyncio.create_subprocess_exec(
            *apply_patch_argv(repo_dir), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate(patch.encode("utf-8"))
        if proc.returncode == 0:
            applied.append(rel)
        else:
            failed.append(f"{rel}: {(err or b'').decode('utf-8', 'replace').strip()[:200]}")
    emit("workspace_applied", {"applied": applied, "failed": failed,
                               "chars": sum(len(v) for v in patches.values())})
    if failed:
        return "applying the sandbox workspace patch failed — " + "; ".join(failed)
    return None


def deps_prep_enabled(environ: Optional[Mapping[str, str]] = None, *, backend: Optional[str] = None) -> bool:
    """Install node_modules in a Linux container before the (no-network) task
    container starts — sdk mode only, `FACTORY_SDK_DEPS_PREP=off` to disable. ticket_executor
    never installs on the host for an isolated SDK backend (#375; on macOS the host's darwin
    binaries would not run in the sandbox, and the install runs model-written postinstall) —
    so with `off` NOTHING installs node_modules. See dependency_prewarm_service.install_location.

    ⚠️ Not for the host backend. There the tools run on the host, so the host's own
    node_modules is exactly what they need and the usual prewarm does it — a container
    install would be the wrong platform's binaries AND needs the Docker that is missing.

    ⚠️ Pass the RESOLVED `backend` when you have it. `auto` with Docker down resolves to
    `local`, and judging by the configured value alone skipped the host prewarm, then
    failed the container install and told the model "the sandbox has no network" while
    its tools ran on the host."""
    e = os.environ if environ is None else environ
    raw = (e.get("FACTORY_SDK_DEPS_PREP") or "on").strip().lower()
    if (backend or configured_backend(e)) == "local":
        return False
    return executor_mode(e) == "sdk" and raw not in ("0", "off", "false", "no")


async def prepare_workspace_deps(cwd: str, mount_root: str, emit, *, transport=None, volume: str = "",
                                 backend: Optional[str] = None) -> Optional[dict]:
    """Best-effort dependency prep — node_modules, then the Python `.venv` — each reported as
    its own `deps_prepare` event (node first). Returns every result (a list), or None when
    prep is off. Both share ONE time budget (`FACTORY_SDK_DEPS_TIMEOUT`): it runs before the
    model's own timeout starts. Never raises."""
    if not deps_prep_enabled(backend=backend):
        return None
    import dataclasses

    from sdk_executor import deps as deps_mod

    cfg = deps_mod.DepsConfig.from_env()
    deadline = time.monotonic() + cfg.timeout_seconds
    volume_mode = bool(transport and transport.is_volume)
    needed = {"node": lambda: deps_mod.needs_install(Path(cwd), volume_mode=volume_mode),
              "python": lambda: deps_mod.needs_py_install(Path(cwd), volume_mode=volume_mode)}
    results = []
    for ecosystem, prepare in (("node", deps_mod.prepare_node_modules), ("python", deps_mod.prepare_python_venv)):
        left = int(deadline - time.monotonic())
        try:
            # Out of budget — but a repo with nothing to install is a skip, not a timeout (review:
            # a node-only repo got a "Python FAILED" note after a slow npm). With nothing to do the
            # prepare call returns `skipped` without docker, carrying the marker's has_pytest.
            if left < 30 and needed[ecosystem]()[0]:
                raise TimeoutError(f"no time left of the {cfg.timeout_seconds}s dependency budget")
            result = (await prepare(cwd, mount_root=mount_root, transport=transport, volume=volume,
                                    config=dataclasses.replace(cfg, timeout_seconds=max(left, 1)))).to_dict()
        except Exception as exc:  # noqa: BLE001 — must not block the ticket
            result = {"status": "timeout" if isinstance(exc, TimeoutError) else "failed",
                      "reason": f"{type(exc).__name__}: {exc}", "ecosystem": ecosystem}
        emit("deps_prepare", result)
        if result.get("status") in ("failed", "timeout"):
            logger.warning("[SdkPhase] %s deps prep %s: %s", ecosystem, result["status"], result.get("reason"))
        elif result.get("status") == "installed":
            logger.info("[SdkPhase] %s deps prep installed: %s (%.1fs)", ecosystem, result.get("reason"),
                        result.get("seconds") or 0)
        results.append(result)
    return results


def deps_prompt_note(results: Optional[list]) -> str:
    """What the model is told about prepared dependencies. Measured 2026-09-25: left unsaid,
    a failed prep cost 12 `run` calls ($0.50) of the model trying to build without
    node_modules. A pytest hint is given only when pytest is known to be in `.venv` — the
    factory's own requirements do not include it (review)."""
    note = ""
    for r in results or []:
        what = ".venv (Python packages)" if r.get("ecosystem") == "python" else "node_modules"
        if r.get("status") in ("failed", "timeout"):
            note += (f"\nNote: dependency preparation ({what}) FAILED before you started ({r.get('reason')}). "
                     f"{what} may be missing or incomplete. The sandbox has no network, so do not try to "
                     f"install packages; do what can be done without them and state the limitation in your summary.\n")
        # a venv exists: just installed, or skipped on a marker that recorded the probe
        # ("no requirements.txt" skips carry no has_pytest)
        elif r.get("ecosystem") == "python" and (r.get("status") == "installed" or r.get("has_pytest") is not None):
            note += ("\nNote: this workspace's Python dependencies are installed in `.venv` — run Python as "
                     "`.venv/bin/python` (not `python3`). The sandbox has no network, so packages outside the "
                     "requirements files cannot be installed.")
            note += (" Tests: `.venv/bin/python -m pytest -q`.\n" if r.get("has_pytest") else
                     " pytest is NOT installed in it, so tests cannot be run here — say so in your summary.\n"
                     if r.get("has_pytest") is False else "\n")
    return note


def _memory_tools_and_prompt(project_id: Optional[int] = None) -> tuple:
    if not memory_tools_enabled():
        return [], ""
    from app.services import sdk_memory_tools
    return sdk_memory_tools.build_memory_tools(project_id), sdk_memory_tools.MEMORY_TOOLS_PROMPT


def _run_task_callable():
    # Imported lazily so the factory imports cleanly on hosts without the SDK installed
    # (cli mode never touches it).
    from sdk_executor import run_task
    return run_task


async def run_sdk_execute_phase(
    *,
    phase_name: str,
    prompt: str,
    model: Optional[str],
    cwd: str,
    ticket_id: Optional[int],
    timeout_seconds: int,
    metadata: Optional[Dict[str, Any]] = None,
    on_handle: Optional[Callable[[SdkPhaseHandle], None]] = None,
    run_task: Optional[Callable[..., Any]] = None,
) -> PTYPhaseResult:
    """Run one ticket phase through the SDK executor and report it as a PTYPhaseResult.

    Routed through the LLM gateway like every CLI phase (app/services/llm_gateway.py).
    """
    from app.services import llm_gateway

    try:
        async with llm_gateway.call(
            channel="sdk", phase_name=phase_name, ticket_id=ticket_id,
            project_id=(metadata or {}).get("project_id"), model=model or "sonnet",
            timeout_seconds=int(timeout_seconds or 1800),
        ) as gw:
            gw.io(input=prompt)                   # before the run: a crash still shows the prompt
            result = await _run_sdk_execute_phase_unguarded(
                phase_name=phase_name, prompt=prompt, model=model, cwd=cwd, ticket_id=ticket_id,
                timeout_seconds=timeout_seconds, metadata=metadata, on_handle=on_handle, run_task=run_task,
                cli_env=gw.cli_env(),
            )
            cli = result.cli_result or {}
            gw.io(output=result.output_text or result.failure_reason)
            gw.record(status=result.status, output_text=result.output_text,
                      raw_output_text=result.raw_output_text, failure_reason=result.failure_reason,
                      model=model or "sonnet", cli_result=cli,   # its usage → the ledger's token columns
                      cost_usd=cli.get("total_cost_usd"), num_turns=cli.get("num_turns"))
            return result
    except llm_gateway.GatewayRefused as refused:
        text = refused.as_cli_text()
        now = datetime.now(timezone.utc)
        return PTYPhaseResult(
            session_id="gateway-refused", phase_name=phase_name, status="persistent_error", exit_code=1,
            output_text=text, raw_output_text=text, marker_payload=None, started_at=now, ended_at=now,
            duration_seconds=0.0, log_dir="", raw_log_path="", event_log_path="", failure_reason=text,
            marker_found=False, timed_out=False, canceled=False, cli_result=None,
        )


RESUMABLE_PHASES = ("execute_ticket", "execute_ticket_with_constraints")


def _resume_context_for(phase_name: str, ticket_id: Optional[int]):
    ctx = ticket_resume.current.get()
    if ctx is None or ticket_id is None or ctx.run.ticket_id != ticket_id:
        return None
    return ctx if phase_name in RESUMABLE_PHASES else None


def _resume_did_not_take(exec_result, timed_out: bool, canceled: bool) -> bool:
    """A resumed conversation that produced nothing: an exception before any result, or a
    failed result without a single tool call of its own. Timeouts/cancels are real outcomes."""
    if timed_out or canceled:
        return False
    if exec_result is None:
        return True
    # this call's own tool calls — `num_turns` may count the resumed conversation's earlier turns
    return (not exec_result.success) and not list(getattr(exec_result, "tool_calls", None) or [])


async def _run_sdk_execute_phase_unguarded(
    *,
    phase_name: str,
    prompt: str,
    model: Optional[str],
    cwd: str,
    ticket_id: Optional[int],
    timeout_seconds: int,
    metadata: Optional[Dict[str, Any]] = None,
    on_handle: Optional[Callable[[SdkPhaseHandle], None]] = None,
    run_task: Optional[Callable[..., Any]] = None,
    cli_env: Optional[Dict[str, str]] = None,
) -> PTYPhaseResult:
    run = run_task or _run_task_callable()
    session_id = uuid.uuid4().hex[:12]
    started_at = datetime.now(timezone.utc)
    started = time.monotonic()

    log_dir = claude_pty_runtime.SESSION_LOG_DIR / f"ticket_{ticket_id or 'none'}" / f"{phase_name}_{session_id}"
    log_dir.mkdir(parents=True, exist_ok=True)
    prompt_path, event_path, raw_path = log_dir / "prompt.txt", log_dir / "events.jsonl", log_dir / "raw.log"
    prompt_path.write_text(prompt, encoding="utf-8")

    def emit(kind: str, data: Dict[str, Any]) -> None:
        record = {"ts": datetime.now(timezone.utc).isoformat(), "event": kind, "data": data}
        with event_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    mount_root = mount_root_for(cwd)
    extra_tools, extra_prompt = _memory_tools_and_prompt((metadata or {}).get("project_id"))
    try:
        backend, backend_reason = await resolve_backend()
    except Exception as exc:  # noqa: BLE001 — a required-but-missing sandbox is a phase failure
        reason = f"sandbox backend unavailable: {exc}"
        log_dir.mkdir(parents=True, exist_ok=True)
        raw_path.write_text(reason, encoding="utf-8")
        emit("session_finished", {"status": "failed", "failure_reason": reason, "duration_seconds": 0.0})
        return PTYPhaseResult(
            session_id=session_id, phase_name=phase_name, status="failed", exit_code=1,
            output_text="", raw_output_text=reason, marker_payload=None,
            started_at=started_at, ended_at=datetime.now(timezone.utc),
            duration_seconds=round(time.monotonic() - started, 1),
            log_dir=str(log_dir), raw_log_path=str(raw_path), event_log_path=str(event_path),
            failure_reason=reason, marker_found=False, timed_out=False, canceled=False, cli_result=None,
        )
    transport = workspace_transport() if backend == "container" else None
    volume = transport.volume_name(f"t{ticket_id}" if ticket_id is not None else None) \
        if (transport and transport.is_volume) else ""
    emit("session_started", {"mode": "sdk", "cwd": cwd, "mount_root": mount_root, "model": model,
                             "timeout_seconds": timeout_seconds, "memory_tools": bool(extra_tools),
                             "backend": backend, "backend_reason": backend_reason,
                             "transport": getattr(transport, "mode", "none"), "volume": volume,
                             **(metadata or {})})

    # The volume must exist before the dependency container mounts it, so the factory —
    # not the container — owns its lifecycle.
    if transport and transport.is_volume:
        try:
            await prepare_workspace_volume(transport, volume=volume, mount_root=mount_root, emit=emit)
        except Exception as exc:  # noqa: BLE001 — report as a phase failure, never as model output
            reason = f"workspace volume preparation failed: {type(exc).__name__}: {exc}"
            emit("session_finished", {"status": "failed", "failure_reason": reason, "duration_seconds": 0.0})
            await discard_workspace_volume(transport, volume=volume, emit=emit)
            raw_path.write_text(reason, encoding="utf-8")
            return PTYPhaseResult(
                session_id=session_id, phase_name=phase_name, status="failed", exit_code=1,
                output_text="", raw_output_text=reason, marker_payload=None,
                started_at=started_at, ended_at=datetime.now(timezone.utc),
                duration_seconds=round(time.monotonic() - started, 1),
                log_dir=str(log_dir), raw_log_path=str(raw_path), event_log_path=str(event_path),
                failure_reason=reason, marker_found=False, timed_out=False, canceled=False,
                cli_result=None,
            )

    # node_modules / .venv for the Linux sandbox, before the no-network container exists.
    deps_note = deps_prompt_note(await prepare_workspace_deps(cwd, mount_root, emit, transport=transport,
                                                              volume=volume, backend=backend))
    if deps_note:
        extra_prompt = (extra_prompt or "") + deps_note

    # Resuming (app/services/ticket_resume.py): only the ticket's own execute phase, only with
    # the bind transport (the volume keeps the work tree in docker until the end — nothing to
    # snapshot on the host).
    resume_ctx = _resume_context_for(phase_name, ticket_id)
    snapshotter = None
    resume_sid: Optional[str] = None
    sdk_session: Optional[str] = None
    if resume_ctx is not None:
        if not (transport and transport.is_volume):
            snapshotter = resume_ctx.snapshotter
        resume_sid = resume_ctx.resume_session_id if snapshotter is not None else None
        resume_ctx.resume_session_id = None          # once: a forced retry is a new conversation
        sdk_session = resume_sid or str(uuid.uuid4())
        resume_ctx.session_id = sdk_session
        if resume_ctx.restored_note and not resume_sid:
            extra_prompt = (extra_prompt or "") + ticket_resume.RESTORED_NOTE

    async def _attempt(send_prompt: str, *, sid: Optional[str], resume: Optional[str], extra: str):
        if resume_ctx is not None:
            await run_fence.record("model", "intent", {"session_id": resume or sid,
                                                       "snapshots": snapshotter is not None,
                                                       "resumed_from": resume}, run=resume_ctx.run)
            emit("model_session", {"session_id": resume or sid, "resume": bool(resume),
                                   "snapshots": snapshotter is not None})
        task = asyncio.ensure_future(run(
            send_prompt, cwd,
            model=model or "sonnet",
            max_turns=sdk_max_turns(),
            max_budget_usd=sdk_max_budget_usd(),
            task_id=f"t{ticket_id}" if ticket_id is not None else None,
            mount_root=mount_root,
            on_event=emit,
            extra_tools=extra_tools,
            extra_system_prompt=extra,
            transport=transport,
            volume=volume,
            backend=backend,
            **({"cli_env": cli_env} if cli_env else {}),   # trace env (llm_trace) — only when on
            **({"resume": resume} if resume else ({"session_id": sid} if sid else {})),
            **({"after_change": snapshotter.take} if snapshotter is not None else {}),
        ))
        handle = SdkPhaseHandle(session_id, task)
        if on_handle:
            on_handle(handle)
        status, failure_reason, timed_out, canceled = "failed", None, False, False
        exec_result = None
        try:
            exec_result = await asyncio.wait_for(task, timeout=timeout_seconds)
        except asyncio.TimeoutError:
            timed_out = True
            status = "timeout"
            failure_reason = f"{phase_name} timed out after {timeout_seconds}s"
        except asyncio.CancelledError:
            if not handle.cancel_requested:
                task.cancel()          # we were cancelled from outside: take the run down with us
                raise
            canceled = True
            status = "canceled"
            failure_reason = handle.cancel_reason
        except Exception as exc:  # noqa: BLE001 — CLINotFoundError, ProcessError, docker failures …
            failure_reason = f"{type(exc).__name__}: {exc}"
        return exec_result, status, failure_reason, timed_out, canceled

    if resume_sid:
        exec_result, status, failure_reason, timed_out, canceled = await _attempt(
            ticket_resume.CONTINUE_PROMPT, sid=None, resume=resume_sid, extra=extra_prompt)
        if _resume_did_not_take(exec_result, timed_out, canceled):
            # the conversation could not be continued (transcript unusable, CLI refused): the
            # restored changes stay on disk; start a new conversation told they are there
            logger.warning("[SdkPhase] ticket=%s: resuming session %s failed (%s) — new conversation",
                           ticket_id, resume_sid, failure_reason or getattr(exec_result, "subtype", ""))
            emit("resume_fallback", {"session_id": resume_sid, "reason": failure_reason})
            sdk_session = str(uuid.uuid4())
            resume_ctx.session_id = sdk_session
            exec_result, status, failure_reason, timed_out, canceled = await _attempt(
                prompt, sid=sdk_session, resume=None,
                extra=(extra_prompt or "") + ticket_resume.RESTORED_NOTE)
    else:
        exec_result, status, failure_reason, timed_out, canceled = await _attempt(
            prompt, sid=sdk_session, resume=None, extra=extra_prompt)

    apply_error: Optional[str] = None
    if transport and transport.is_volume:
        if exec_result is not None:
            apply_error = await apply_workspace_patches(
                dict(getattr(exec_result, "workspace_patches", {}) or {}),
                mount_root=mount_root, log_dir=log_dir, emit=emit)
        await discard_workspace_volume(transport, volume=volume, emit=emit)

    output_text, raw_lines, cli_result = "", [], None
    if exec_result is not None:
        output_text = exec_result.summary or ""
        raw_lines = [*exec_result.errors, *exec_result.stderr_tail]
        cli_result = {
            "subtype": exec_result.subtype,
            "num_turns": exec_result.num_turns,
            "total_cost_usd": exec_result.total_cost_usd,
            "usage": dict(getattr(exec_result, "usage", None) or {}),
            "session_id": exec_result.session_id,
            "stop_reason": exec_result.stop_reason,
            "tool_calls": len(exec_result.tool_calls),
            "container": exec_result.container_name,
        }
        if exec_result.success:
            status = "success"
        else:
            failure_reason = f"sdk executor {exec_result.subtype or 'failed'}: " + ("; ".join(exec_result.errors) or "no detail")
    if apply_error:
        # The model finished, but its work never reached the factory's clone — that is a
        # phase failure, not a success with a warning.
        status, failure_reason = "failed", apply_error
    if failure_reason:
        raw_lines.append(failure_reason)
    raw_output_text = "\n".join(raw_lines)
    raw_path.write_text((output_text + ("\n\n[stderr/errors]\n" + raw_output_text if raw_output_text else "")), encoding="utf-8")

    ended_at = datetime.now(timezone.utc)
    duration = time.monotonic() - started
    emit("session_finished", {"status": status, "failure_reason": failure_reason, "duration_seconds": round(duration, 1),
                              **({"cli_result": cli_result} if cli_result else {})})
    logger.info(
        "[SdkPhase] %s ticket=%s status=%s turns=%s tool_calls=%s cost=%s duration=%.1fs session=%s",
        phase_name, ticket_id, status,
        (cli_result or {}).get("num_turns"), (cli_result or {}).get("tool_calls"), (cli_result or {}).get("total_cost_usd"),
        duration, session_id,
    )
    return PTYPhaseResult(
        session_id=session_id,
        phase_name=phase_name,
        status=status,
        exit_code=0 if status == "success" else 1,
        output_text=output_text,
        raw_output_text=raw_output_text,
        marker_payload=None,
        started_at=started_at,
        ended_at=ended_at,
        duration_seconds=duration,
        log_dir=str(log_dir),
        raw_log_path=str(raw_path),
        event_log_path=str(event_path),
        failure_reason=failure_reason,
        marker_found=False,
        timed_out=timed_out,
        canceled=canceled,
        cli_result=cli_result,
    )
