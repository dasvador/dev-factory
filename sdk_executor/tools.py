"""The model's only tools: five in-process MCP tools that proxy into the container.

Exposed to the model as `mcp__sandbox__<name>`. The SDK's built-in Bash/Read/Write/
Edit/... are disabled entirely (`tools=[]` in executor.build_options), so nothing the
model does can touch the host — every call lands in `SandboxContainer`.

Return shape is the SDK contract: `{"content": [{"type": "text", "text": ...}],
"is_error": bool}`. Non-zero exit codes are reported as errors so the model notices.
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable, Dict, List, Optional

from claude_agent_sdk import SdkMcpTool, tool

SANDBOX_SERVER_NAME = "sandbox"


def _text(text: str, *, is_error: bool = False) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": is_error}


def _error(exc: BaseException) -> Dict[str, Any]:
    return _text(f"{type(exc).__name__}: {exc}", is_error=True)


def build_sandbox_tools(container, *,
                        after_change: Optional[Callable[[], Awaitable[Any]]] = None) -> List[SdkMcpTool]:
    """`container` must provide async exec / read_file / write_file / list_dir.

    `after_change` runs after every tool that may change files (`run`, `write_file`,
    `edit_file`) and **before its result is returned to the model** — the factory snapshots
    the work tree there (app/services/ticket_resume.py), so a resumed conversation never
    remembers a change the snapshot lacks. It must not raise; if it does, the tool result
    is still returned.

    Two backends satisfy that: `SandboxContainer` (isolated, no network) and
    `LocalWorkspace` (the host, for machines without Docker). The model sees the same five
    tools either way — only the `run` description changes, because telling a model "there is
    no network" when there is one makes it misreport why something failed.
    """
    no_network = not getattr(container, "has_network", False)
    where = "inside the isolated sandbox" if no_network else "in the ticket workspace"
    network_note = ("The sandbox has NO network: package installs and any URL fetch will fail. "
                    if no_network else
                    "Network IS available here, but do not install packages: only edit package.json. ")

    async def _changed() -> None:
        if after_change is None:
            return
        try:
            await after_change()
        except Exception:  # noqa: BLE001 — a snapshot problem must not become the model's problem
            pass

    @tool(
        "run",
        f"Run a shell command {where} (sh -c). {network_note}"
        "cwd defaults to the workspace root. "
        "Returns exit code, stdout and stderr; a non-zero exit is reported as an error.",
        {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to run"},
                "cwd": {"type": "string", "description": "Working directory (inside the workspace)"},
                "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 3600},
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    )
    async def run(args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            res = await container.exec(
                args["command"], cwd=args.get("cwd"), timeout_seconds=args.get("timeout_seconds"),
            )
        except ValueError as exc:
            return _error(exc)
        await _changed()   # any command may have written files
        parts = [f"exit_code: {res.exit_code}" + (" (killed: timeout)" if res.timed_out else "")]
        if res.stdout:
            parts.append(f"stdout:\n{res.stdout}")
        if res.stderr:
            parts.append(f"stderr:\n{res.stderr}")
        return _text("\n".join(parts), is_error=not res.ok)

    @tool(
        "read_file",
        "Read a text file from the workspace. Paths are relative to the workspace root or absolute within it.",
        {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    )
    async def read_file(args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            data = await container.read_file(args["path"])
        except (ValueError, OSError) as exc:
            return _error(exc)
        return _text(data.decode("utf-8", "replace"))

    @tool(
        "write_file",
        "Create or overwrite a text file in the workspace (parent directories are created).",
        {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
            "additionalProperties": False,
        },
    )
    async def write_file(args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            await container.write_file(args["path"], args["content"].encode("utf-8"))
        except (ValueError, OSError) as exc:
            return _error(exc)
        await _changed()
        return _text(f"wrote {len(args['content'])} chars to {args['path']}")

    @tool(
        "edit_file",
        "Replace an exact string in a file. old_string must occur exactly once unless replace_all is true.",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_string": {"type": "string"},
                "new_string": {"type": "string"},
                "replace_all": {"type": "boolean"},
            },
            "required": ["path", "old_string", "new_string"],
            "additionalProperties": False,
        },
    )
    async def edit_file(args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            text = (await container.read_file(args["path"])).decode("utf-8", "replace")
        except (ValueError, OSError) as exc:
            return _error(exc)
        old, new = args["old_string"], args["new_string"]
        if not old:
            return _text("old_string must not be empty", is_error=True)
        count = text.count(old)
        if count == 0:
            return _text("old_string not found in file", is_error=True)
        if count > 1 and not args.get("replace_all"):
            return _text(f"old_string occurs {count} times; pass replace_all or make it unique", is_error=True)
        updated = text.replace(old, new) if args.get("replace_all") else text.replace(old, new, 1)
        try:
            await container.write_file(args["path"], updated.encode("utf-8"))
        except (ValueError, OSError) as exc:
            return _error(exc)
        await _changed()
        return _text(f"replaced {count if args.get('replace_all') else 1} occurrence(s) in {args['path']}")

    @tool(
        "list_dir",
        "List a directory in the workspace (ls -la). Defaults to the workspace root.",
        {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "additionalProperties": False,
        },
    )
    async def list_dir(args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return _text(await container.list_dir(args.get("path")))
        except (ValueError, OSError) as exc:
            return _error(exc)

    return [run, read_file, write_file, edit_file, list_dir]


def tool_names(tools: List[SdkMcpTool]) -> List[str]:
    """The `mcp__<server>__<tool>` names the model sees — what goes in allowed_tools."""
    return [f"mcp__{SANDBOX_SERVER_NAME}__{t.name}" for t in tools]
