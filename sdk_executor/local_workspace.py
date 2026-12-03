"""The tool backend for hosts without Docker: run the model's tools **on the host**.

Why this exists: the SDK executor's value is not only the container. Even with no
isolation at all it still gives — over the CLI path — a tool list that is written in this
repo (nothing else is reachable), the on-demand memory tools, per-tool-call metrics, turn
and budget ceilings, and a prompt that is only what the code put there (no ancestor
`CLAUDE.md` loaded from disk). So when Docker is missing, falling back to the CLI throws all
of that away; falling back to **host execution** throws away only the isolation — which the
CLI path never had either.

⚠️ **No isolation here, and the tool descriptions say so.** The commands run as the factory
user with the factory's network. The only guards that remain are the ones this class
implements itself:

- paths are bounded by `mount_root` (`resolve_path`), so a tool call cannot read or write
  outside the ticket's workspace — but a `run` command can, because it is a shell;
- every command gets its own process group and is killed with the group on timeout
  (otherwise `npm`/`next` children outlive the cancel);
- output is truncated before it reaches the model's context.

Use `FACTORY_SDK_BACKEND=container` to require the sandbox and fail instead of degrading.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
from pathlib import Path
from typing import Optional

from .container import ExecResult, truncate_output

logger = logging.getLogger(__name__)


# The factory's tracing config (Langfuse host + secret key) is not the model's business: the key
# reads every trace — all tickets' prompts and answers. Kept in sync with app/services/llm_trace.
_TRACE_ENV_NAMES = ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")


def _tool_env() -> dict:
    return {k: v for k, v in os.environ.items() if k not in _TRACE_ENV_NAMES}


class LocalWorkspace:
    """Same surface as `SandboxContainer`, executing on the host. Use as `async with`."""

    #: told to the model through the tool descriptions — the container backend says False
    has_network = True
    isolated = False

    def __init__(
        self, workspace: str, *, mount_root: Optional[str] = None, task_id: Optional[str] = None,
        exec_timeout_seconds: int = 600, max_output_chars: int = 20_000,
    ) -> None:
        self.workspace = str(Path(workspace).resolve())
        self.mount_root = str(Path(mount_root).resolve()) if mount_root else self.workspace
        if self.workspace != self.mount_root and not self.workspace.startswith(self.mount_root + "/"):
            raise ValueError(f"workspace {self.workspace} is not inside mount_root {self.mount_root}")
        self.exec_timeout_seconds = exec_timeout_seconds
        self.max_output_chars = max_output_chars
        self.name = f"local:{task_id or 'task'}"
        self.started = False
        # the container backend returns patches from the volume transport; there is nothing
        # to collect here because the model edited the host clone directly
        self.collected_patches: dict = {}

    # ---- paths (identical bounding rule to the container backend) -----------

    @property
    def container_workspace(self) -> str:
        return self.workspace

    @property
    def container_root(self) -> str:
        return self.mount_root

    def resolve_path(self, path: str) -> str:
        p = Path(str(path))
        candidate = (Path(self.workspace) / p) if not p.is_absolute() else p
        normalised = Path(os.path.normpath(str(candidate)))
        try:
            normalised.relative_to(self.mount_root)
        except ValueError:
            raise ValueError(f"path escapes the workspace: {path}") from None
        return str(normalised)

    # ---- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        if not Path(self.workspace).is_dir():
            raise FileNotFoundError(f"workspace does not exist: {self.workspace}")
        logger.warning("[LocalWorkspace] tools run on the HOST with no isolation (%s)", self.workspace)
        self.started = True

    async def stop(self) -> None:
        self.started = False

    async def __aenter__(self) -> "LocalWorkspace":
        await self.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.stop()

    # ---- what the tools use ------------------------------------------------

    async def exec(self, command: str, *, cwd: Optional[str] = None,
                   timeout_seconds: Optional[int] = None) -> ExecResult:
        """`sh -c command` on the host, in its own process group so a timeout takes the
        whole tree (npm spawns node spawns …)."""
        cwd_in = self.resolve_path(cwd) if cwd else self.workspace
        t = timeout_seconds or self.exec_timeout_seconds
        try:
            proc = await asyncio.create_subprocess_exec(
                "/bin/sh", "-c", command, cwd=cwd_in, env=_tool_env(),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            return ExecResult(127, "", str(exc))
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=t)
        except asyncio.TimeoutError:
            self._kill_group(proc)
            await proc.wait()
            return ExecResult(124, "", f"command timed out after {t}s", timed_out=True)
        return ExecResult(
            proc.returncode or 0,
            truncate_output(out.decode("utf-8", "replace"), self.max_output_chars),
            truncate_output(err.decode("utf-8", "replace"), self.max_output_chars),
        )

    @staticmethod
    def _kill_group(proc) -> None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    async def read_file(self, path: str) -> bytes:
        target = Path(self.resolve_path(path))
        try:
            return await asyncio.to_thread(target.read_bytes)
        except (FileNotFoundError, IsADirectoryError) as exc:
            raise FileNotFoundError(f"cannot read {path}: {exc}") from None

    async def write_file(self, path: str, data: bytes) -> None:
        target = Path(self.resolve_path(path))
        await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(target.write_bytes, data)

    async def list_dir(self, path: Optional[str] = None) -> str:
        target = self.resolve_path(path) if path else self.workspace
        res = await self.exec(f"ls -la -- {_quote(target)}", timeout_seconds=60)
        if not res.ok:
            raise FileNotFoundError(res.stderr.strip() or f"cannot list {path}")
        return res.stdout


def _quote(value: str) -> str:
    import shlex

    return shlex.quote(value)
