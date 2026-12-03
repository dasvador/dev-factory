"""The run: build options, start the container, drive the SDK loop, collect the result.

Split of responsibilities (the point of this skeleton):

- **host** — `claude-agent-sdk` `query()` calls the model (Anthropic API over the
  host's network) and runs our in-process MCP tools.
- **container** — every tool call executes in `SandboxContainer` with `--network none`.

So the model never has a tool that runs on the host: `tools=[]` removes every
built-in (Bash/Read/Write/Edit/Glob/Grep/WebFetch/…), `allowed_tools` names only the
five `mcp__sandbox__*` tools, and `permission_mode="dontAsk"` denies anything else
instead of prompting. `setting_sources` stays unset so no CLAUDE.md / hooks / skills
are loaded from disk — the prompt is exactly what we assemble here.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    create_sdk_mcp_server,
    query,
)

from .workspace import WorkspaceTransport
from .local_workspace import LocalWorkspace
from .container import ContainerConfig, SandboxContainer
from .tools import SANDBOX_SERVER_NAME, build_sandbox_tools, tool_names

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "sonnet"
DEFAULT_MAX_TURNS = 60
STDERR_KEEP_LINES = 50

SYSTEM_PROMPT = """You are an autonomous software engineer completing one task in a git repository.

Environment
- The repository is mounted at {workspace}. Paths you pass to tools may be relative to it.
- Your ONLY tools are mcp__sandbox__run, read_file, write_file, edit_file, list_dir. They execute inside an isolated sandbox container.
- The sandbox has NO network. Do not try to install packages or fetch anything; work with what is in the repository.
- The sandbox is Linux; the repository files are shared with the host, so every change you write is the deliverable.

Working rules
- Start by looking at the repository (list_dir, read_file) before changing anything.
- Make the smallest change that completes the task. Do not refactor unrelated code.
- Do not run git commit or git push; the host commits your changes after review. `git status`/`git diff` are fine.
- Verify your work with the tools available (run tests or the relevant command via mcp__sandbox__run) and report what you ran.

When done, reply with a short summary: files changed, how you verified, anything left undone.
"""


@dataclass
class ToolCall:
    name: str
    input: Dict[str, Any]
    tool_use_id: str
    is_error: Optional[bool] = None
    result_preview: str = ""


@dataclass
class ExecutionResult:
    success: bool
    summary: str
    subtype: str = ""
    num_turns: int = 0
    total_cost_usd: Optional[float] = None
    # ResultMessage.usage as the CLI reports it (input/output/cache tokens) — the gateway
    # ledger reads the same keys from the CLI envelope (llm_gateway.CallHandle.record)
    usage: Dict[str, Any] = field(default_factory=dict)
    duration_ms: int = 0
    session_id: str = ""
    stop_reason: Optional[str] = None
    tool_calls: List[ToolCall] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    stderr_tail: List[str] = field(default_factory=list)
    container_name: str = ""
    # volume transport only: {repo dir relative to the mount root: git patch}. The only
    # thing that crosses back from the container — the caller applies it to its clone.
    workspace_patches: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "workspace_patches": {k: len(v) for k, v in self.workspace_patches.items()},
            "success": self.success,
            "summary": self.summary,
            "subtype": self.subtype,
            "num_turns": self.num_turns,
            "total_cost_usd": self.total_cost_usd,
            "usage": self.usage,
            "duration_ms": self.duration_ms,
            "session_id": self.session_id,
            "stop_reason": self.stop_reason,
            "tool_calls": [
                {"name": c.name, "input": c.input, "is_error": c.is_error, "result_preview": c.result_preview}
                for c in self.tool_calls
            ],
            "errors": self.errors,
            "stderr_tail": self.stderr_tail,
            "container_name": self.container_name,
        }


def build_options(
    container,
    *,
    workspace: str,
    model: str = DEFAULT_MODEL,
    max_turns: int = DEFAULT_MAX_TURNS,
    host_cwd: Optional[str] = None,
    stderr: Optional[Callable[[str], None]] = None,
    extra_system_prompt: str = "",
    max_budget_usd: Optional[float] = None,
    mount_root: Optional[str] = None,
    extra_tools: Optional[List[Any]] = None,
    env: Optional[Dict[str, str]] = None,
    session_id: Optional[str] = None,
    resume: Optional[str] = None,
    after_change: Optional[Callable[[], Any]] = None,
) -> ClaudeAgentOptions:
    """Pure: the SDK options that make the container the only place tools run.

    `extra_tools` are additional `SdkMcpTool`s that run on the HOST (e.g. the
    factory's guide / past-case search). They join the same in-process MCP server,
    so the model sees them as `mcp__sandbox__<name>` next to the sandbox tools."""
    tools = [*build_sandbox_tools(container, after_change=after_change), *(extra_tools or [])]
    server = create_sdk_mcp_server(SANDBOX_SERVER_NAME, version="1.0.0", tools=tools)
    prompt = SYSTEM_PROMPT.format(workspace=workspace)
    if mount_root and str(mount_root) != str(workspace):
        prompt += (f"\nEverything under {mount_root} is also visible (e.g. a connected project's clone); "
                   f"paths outside it do not exist.\n")
    if extra_system_prompt:
        prompt = f"{prompt}\n{extra_system_prompt.strip()}\n"
    return ClaudeAgentOptions(
        tools=[],                                  # no built-in tools at all
        mcp_servers={SANDBOX_SERVER_NAME: server},
        allowed_tools=tool_names(tools),           # the sandbox five (+ extra_tools)
        permission_mode="dontAsk",                 # anything else is denied, never prompted
        system_prompt=prompt,
        model=model,
        max_turns=max_turns,
        max_budget_usd=max_budget_usd,
        cwd=host_cwd or workspace,                 # host-side CLI cwd; no tool runs there
        setting_sources=None,                      # no CLAUDE.md / hooks / skills from disk
        stderr=stderr,
        max_buffer_size=16 * 1024 * 1024,
        **({"env": dict(env)} if env else {}),     # e.g. the CLI's trace env (app/services/llm_trace)
        # a session id chosen up front (so a later run can resume it), or the one to continue
        **({"resume": resume} if resume else ({"session_id": session_id} if session_id else {})),
    )


def _preview(content: Any, limit: int = 200) -> str:
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = " ".join(
            (b.get("text", "") if isinstance(b, dict) else getattr(b, "text", "")) for b in content
        )
    else:
        text = str(content or "")
    text = " ".join(text.split())
    return text[:limit]


async def run_task(
    prompt: str,
    workspace: str,
    *,
    model: str = DEFAULT_MODEL,
    max_turns: int = DEFAULT_MAX_TURNS,
    config: Optional[ContainerConfig] = None,
    task_id: Optional[str] = None,
    extra_system_prompt: str = "",
    max_budget_usd: Optional[float] = None,
    on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    mount_root: Optional[str] = None,
    extra_tools: Optional[List[Any]] = None,
    transport: Optional[WorkspaceTransport] = None,
    volume: str = "",
    backend: str = "container",
    cli_env: Optional[Dict[str, str]] = None,
    session_id: Optional[str] = None,
    resume: Optional[str] = None,
    after_change: Optional[Callable[[], Any]] = None,
) -> ExecutionResult:
    """Run one task. The container lives exactly as long as this call.

    `mount_root` widens what the container sees beyond `workspace` (must contain it).
    `extra_tools` are host-side SdkMcpTools added next to the sandbox tools.
    `transport`/`volume` pick how the workspace reaches the container: the default bind
    transport edits the host clone in place, the volume transport returns
    `workspace_patches` instead (and needs no host path, so the daemon can be remote).

    `backend` is WHERE the model's tool calls run: `"container"` (isolated) or `"local"`
    (the host, for machines without Docker — no isolation, see local_workspace.py). The
    loop, the tool list, the memory tools and the metrics are the same either way."""
    ws = str(Path(workspace).resolve())
    if not Path(ws).is_dir():
        raise FileNotFoundError(f"workspace does not exist: {ws}")

    stderr_tail: List[str] = []

    def _stderr(line: str) -> None:
        stderr_tail.append(line.rstrip())
        del stderr_tail[:-STDERR_KEEP_LINES]

    def emit(kind: str, data: Dict[str, Any]) -> None:
        if on_event:
            try:
                on_event(kind, data)
            except Exception:  # noqa: BLE001 — observers must not break the run
                logger.exception("on_event failed")

    started = time.monotonic()
    calls: List[ToolCall] = []
    by_id: Dict[str, ToolCall] = {}
    final: Optional[ResultMessage] = None
    last_text = ""

    box = (LocalWorkspace(ws, mount_root=mount_root, task_id=task_id,
                          exec_timeout_seconds=(config or ContainerConfig.from_env()).exec_timeout_seconds,
                          max_output_chars=(config or ContainerConfig.from_env()).max_output_chars)
           if backend == "local" else
           SandboxContainer(ws, config, task_id=task_id, mount_root=mount_root,
                            transport=transport, volume=volume))
    async with box as container:
        emit("container_started", {"name": container.name, "workspace": ws, "mount_root": container.mount_root,
                                   "backend": backend, "isolated": getattr(container, "isolated", True),
                                   "transport": getattr(getattr(container, "transport", None), "mode", "bind"),
                                   "volume": getattr(container, "volume", ""),
                                   "container_workspace": container.container_workspace})
        options = build_options(
            container, workspace=container.container_workspace, model=model, max_turns=max_turns, stderr=_stderr,
            extra_system_prompt=extra_system_prompt, max_budget_usd=max_budget_usd,
            mount_root=container.container_root, host_cwd=ws, extra_tools=extra_tools, env=cli_env,
            session_id=session_id, resume=resume, after_change=after_change,
        )
        async for message in query(prompt=prompt, options=options):
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, ToolUseBlock):
                        call = ToolCall(name=block.name, input=dict(block.input or {}), tool_use_id=block.id)
                        calls.append(call)
                        by_id[block.id] = call
                        emit("tool_use", {"name": block.name, "input": call.input})
                    elif isinstance(block, TextBlock) and block.text.strip():
                        last_text = block.text
                        emit("assistant_text", {"text": block.text})
            elif isinstance(message, UserMessage) and isinstance(message.content, list):
                for block in message.content:
                    if isinstance(block, ToolResultBlock) and block.tool_use_id in by_id:
                        call = by_id[block.tool_use_id]
                        call.is_error = bool(block.is_error)
                        call.result_preview = _preview(block.content)
                        emit("tool_result", {"name": call.name, "is_error": call.is_error, "preview": call.result_preview})
            elif isinstance(message, ResultMessage):
                final = message
        container_name = container.name

    patches = dict(container.collected_patches)
    if patches:
        emit("workspace_patches", {"repos": sorted(patches), "chars": sum(len(v) for v in patches.values())})

    duration_ms = int((time.monotonic() - started) * 1000)
    if final is None:
        return ExecutionResult(
            success=False, summary=last_text, subtype="no_result", duration_ms=duration_ms,
            tool_calls=calls, errors=["the SDK stream ended without a ResultMessage"],
            stderr_tail=list(stderr_tail), container_name=container_name, workspace_patches=patches,
        )
    success = final.subtype == "success" and not final.is_error
    return ExecutionResult(
        success=success,
        summary=(final.result or last_text or "").strip(),
        subtype=final.subtype,
        num_turns=final.num_turns,
        total_cost_usd=final.total_cost_usd,
        usage=dict(final.usage or {}),
        duration_ms=final.duration_ms or duration_ms,
        session_id=final.session_id,
        stop_reason=final.stop_reason,
        tool_calls=calls,
        errors=list(final.errors or []),
        stderr_tail=list(stderr_tail),
        container_name=container_name,
        workspace_patches=patches,
    )
