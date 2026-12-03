"""SDK-split ticket executor (next-generation skeleton).

The agent loop (model calls) runs on the host through the Claude Agent SDK; every
tool call the model makes — shell, read, write, edit, list — is executed inside a
one-shot Docker container with **no network at all** (`--network none`). The
container never talks to the model, so the literal `--network none` that a CLI-in-
container design cannot afford (the CLI must reach the API) is possible here.

    host                                   container (--network none)
    ┌───────────────────────────┐          ┌──────────────────────────┐
    │ sdk_executor.run_task     │ docker   │ /workspace (bind mount)  │
    │  └ claude-agent-sdk query │  exec    │  sh -c "<command>"       │
    │     tools=[] (no built-in)│ ───────▶ │  cat / write / edit      │
    │     mcp: sandbox.*        │ ◀─────── │                          │
    └───────────┬───────────────┘  stdout  └──────────────────────────┘
                │ HTTPS
                ▼
          api.anthropic.com

Modules: `container` (docker lifecycle + exec), `tools` (SDK MCP tools that proxy
into the container), `executor` (options, system prompt, the run), `__main__`
(CLI). See docs/architecture/sdk-executor.md.
"""
from .container import ContainerConfig, ExecResult, SandboxContainer, docker_available
from .local_workspace import LocalWorkspace
from .deps import DepsConfig, DepsResult, prepare_node_modules, prepare_python_venv
from .executor import ExecutionResult, build_options, run_task
from .tools import SANDBOX_SERVER_NAME, build_sandbox_tools, tool_names

__all__ = [
    "ContainerConfig", "ExecResult", "SandboxContainer", "docker_available", "LocalWorkspace",
    "DepsConfig", "DepsResult", "prepare_node_modules", "prepare_python_venv",
    "ExecutionResult", "build_options", "run_task",
    "SANDBOX_SERVER_NAME", "build_sandbox_tools", "tool_names",
]
