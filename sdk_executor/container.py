"""One `--network none` container per task; the only place model-chosen commands run.

The container is created once (`sleep infinity` as PID 1 under `--init`) and every
tool call is a `docker exec` into it, so state between calls (installed files,
background processes the model started) behaves like a normal shell session. It
sees exactly one directory — the task workspace — either the host's own path (the
`bind` transport) or a named volume at a fixed path (the `volume` transport, which is
what lets the daemon live on another machine; see `workspace.py`).

Hardening, in the order it was added: no network (`--network none`), no capabilities
(`--cap-drop ALL`), no privilege escalation, resource caps, non-root user, exactly one
mount — and now a **read-only root filesystem** with the toolchain's writable paths on a
per-container tmpfs (`FACTORY_SDK_SANDBOX_READONLY=off` to go back). What remains shared with
the host is the kernel; `FACTORY_SDK_SANDBOX_RUNTIME=runsc` hands the container to gVisor
where the daemon has it, which is the only part of this file that is **not** verified
locally (Docker Desktop on macOS has no runsc runtime).

Everything that touches docker is async subprocess; `build_*_args` are pure so the
argv policy is unit-testable without docker (tests drive the real subprocess path
with a fake `docker` script).
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
import shlex
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .workspace import COLLECT_SCRIPT, FIND_REPOS_SCRIPT, WorkspaceTransport

logger = logging.getLogger(__name__)

SANDBOX_LABEL = "factory.sdk-sandbox"
# "<host>:<pid>" of the process that created the container. The container runs `sleep
# infinity` and `async with` removes it, so a process killed mid-run (kill -9, OOM) left it
# running for good; the factory sweeps only a DEAD owner's (`ci_sandbox.sweep_labelled_orphans`),
# so a sibling instance on the same host keeps its live tool containers.
OWNER_LABEL = "factory.sdk-sandbox.owner"
DEFAULT_IMAGE = "factory-ticket-runner:latest"   # docker/ticket-runner — git/node/python, non-root


@dataclass(frozen=True)
class ContainerConfig:
    image: str = DEFAULT_IMAGE
    network: str = "none"            # literal none: the container never needs the model
    memory: str = "4g"
    cpus: str = "2"
    pids_limit: str = "512"
    docker_cmd: str = "docker"
    docker_host: str = ""            # DOCKER_HOST-style endpoint; empty = the local daemon
    user: str = ""                   # optional --user uid:gid for Linux hosts
    # Hardening. The container already has no network, no capabilities and one mount; these
    # two remove the rest of the writable surface and (where available) the shared kernel.
    read_only: bool = True           # `--read-only` root fs; writables are the tmpfs list below
    tmpfs: tuple = ("/tmp", "/home/node")   # ephemeral, per-container, gone with it
    tmpfs_size: str = "512m"
    runtime: str = ""                # e.g. "runsc" (gVisor). Empty = the daemon's default
    exec_timeout_seconds: int = 600  # per tool call, enforced INSIDE the container
    max_output_chars: int = 20_000   # tool output returned to the model (head+tail)

    @property
    def docker_argv(self) -> List[str]:
        """Every docker invocation starts with this. `-H` is what sends the container to
        another instance — the argv is otherwise identical, which is the point."""
        return [self.docker_cmd, *(["-H", self.docker_host] if self.docker_host else [])]

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "ContainerConfig":
        e = os.environ if environ is None else environ
        return cls(
            image=e.get("FACTORY_SDK_SANDBOX_IMAGE") or DEFAULT_IMAGE,
            network=(e.get("FACTORY_SDK_SANDBOX_NETWORK") or "none").strip(),
            memory=e.get("FACTORY_SDK_SANDBOX_MEMORY") or "4g",
            cpus=e.get("FACTORY_SDK_SANDBOX_CPUS") or "2",
            pids_limit=e.get("FACTORY_SDK_SANDBOX_PIDS") or "512",
            docker_cmd=e.get("FACTORY_SDK_SANDBOX_DOCKER") or "docker",
            docker_host=(e.get("FACTORY_SDK_SANDBOX_DOCKER_HOST") or "").strip(),
            user=(e.get("FACTORY_SDK_SANDBOX_USER") or "").strip(),
            read_only=(e.get("FACTORY_SDK_SANDBOX_READONLY") or "on").strip().lower()
            not in ("0", "off", "false", "no"),
            tmpfs=tuple(x.strip() for x in (e.get("FACTORY_SDK_SANDBOX_TMPFS") or "/tmp,/home/node").split(",") if x.strip()),
            tmpfs_size=(e.get("FACTORY_SDK_SANDBOX_TMPFS_SIZE") or "512m").strip(),
            runtime=(e.get("FACTORY_SDK_SANDBOX_RUNTIME") or "").strip(),
            exec_timeout_seconds=int(e.get("FACTORY_SDK_SANDBOX_EXEC_TIMEOUT") or 600),
            max_output_chars=int(e.get("FACTORY_SDK_SANDBOX_MAX_OUTPUT") or 20_000),
        )


@dataclass
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


def owner_id() -> str:
    import socket
    return f"{socket.gethostname()}:{os.getpid()}"


def container_name_for(task_id: Optional[str]) -> str:
    return f"factory-sdk-sandbox-{task_id or 'task'}-{uuid.uuid4().hex[:8]}"


def build_create_args(
    cfg: ContainerConfig, name: str, workspace: str, mount_root: Optional[str] = None,
    *, transport: Optional[WorkspaceTransport] = None, volume: str = "",
) -> List[str]:
    """`docker create` argv: no network, exactly one mount, resource caps, non-root.

    `mount_root` (default = workspace) is the one host directory the container sees;
    the working directory is `workspace`, which must lie inside it. The factory uses
    this to expose a ticket's whole `ticket_<id>/` (main clone + connected clone).

    `transport` decides HOW that directory gets in: `bind` mounts the host path at
    itself, `volume` mounts a seeded named volume at `transport.container_root` — the
    latter has no host-path dependency, so the daemon may be on another machine."""
    tp = transport or WorkspaceTransport()
    mount = mount_root or workspace
    args = [
        *cfg.docker_argv, "create",
        "--name", name,
        "--label", f"{SANDBOX_LABEL}=1",
        "--label", f"{OWNER_LABEL}={owner_id()}",
        "--init",
        "--network", cfg.network,
        "--memory", cfg.memory,
        "--cpus", cfg.cpus,
        "--pids-limit", cfg.pids_limit,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        *(["--read-only"] if cfg.read_only else []),
        # Writable, ephemeral, and NOT the image: everything the toolchain needs to write
        # outside the workspace (jest/npm temp, $HOME) lives in a tmpfs that dies with the
        # container. Without these a read-only root breaks `npm ci` and jest.
        *([f for d in (cfg.tmpfs if cfg.read_only else ()) for f in ("--tmpfs", f"{d}:rw,size={cfg.tmpfs_size},mode=1777")]),
        *(["--runtime", cfg.runtime] if cfg.runtime else []),
        *tp.mount_args(mount, volume),
        "-w", tp.path_in_container(workspace, mount),
        # the clone is owned by the host account; without this git says "dubious ownership"
        "-e", "GIT_CONFIG_COUNT=1", "-e", "GIT_CONFIG_KEY_0=safe.directory", "-e", "GIT_CONFIG_VALUE_0=*",
    ]
    if cfg.user:
        args.extend(["--user", cfg.user])
    args.extend([cfg.image, "sleep", "infinity"])
    return args


def build_exec_args(
    cfg: ContainerConfig, name: str, argv: Sequence[str], *, cwd: str, timeout_seconds: int, interactive: bool = False,
) -> List[str]:
    """`docker exec` argv. The timeout is coreutils `timeout` INSIDE the container so a
    runaway command dies there — killing only the docker client would leave it running."""
    args = [*cfg.docker_argv, "exec"]
    if interactive:
        args.append("-i")
    args.extend(["-w", cwd, name, "timeout", "-s", "KILL", str(timeout_seconds), *argv])
    return args


def truncate_output(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    head = max_chars * 2 // 3
    tail = max_chars - head
    omitted = len(text) - head - tail
    return f"{text[:head]}\n…[{omitted} chars omitted]…\n{text[-tail:]}"


async def docker_exec(argv: Sequence[str], *, stdin: Optional[bytes] = None,
                      timeout: Optional[float] = None) -> ExecResult:
    """One docker client invocation. Module-level so volume plumbing (workspace.py,
    driven by the factory) uses exactly the same path as the container's own calls."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return ExecResult(127, "", f"{argv[0]}: not found")
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return ExecResult(124, "", "docker client timeout", timed_out=True)
    return ExecResult(proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"))


_DOCKER_PROBE: Dict[str, Any] = {"at": 0.0, "ok": False, "detail": ""}
DOCKER_PROBE_TTL_SECONDS = 60.0


async def docker_available(config: Optional[ContainerConfig] = None, *, force: bool = False) -> tuple:
    """`(ok, detail)` — can we actually create containers right now?

    Checked by asking the DAEMON (`docker version --format {{.Server.Version}}`), not by
    looking for the binary: Docker Desktop being installed but not running is the common
    case, and it fails at `docker create`, i.e. after the ticket has already started.

    Cached for a minute. A ticket takes minutes, so the probe cost is noise, but polling it
    per tool call would not be.
    """
    cfg = config or ContainerConfig.from_env()
    now = time.monotonic()
    if not force and (now - _DOCKER_PROBE["at"]) < DOCKER_PROBE_TTL_SECONDS:
        return bool(_DOCKER_PROBE["ok"]), str(_DOCKER_PROBE["detail"])
    res = await docker_exec([*cfg.docker_argv, "version", "--format", "{{.Server.Version}}"], timeout=10)
    ok = res.ok and bool(res.stdout.strip())
    detail = res.stdout.strip() if ok else (res.stderr.strip() or f"exit {res.exit_code}")[:200]
    _DOCKER_PROBE.update({"at": now, "ok": ok, "detail": detail})
    return ok, detail


class SandboxContainer:
    """Lifecycle + exec for one task's container. Use as `async with`."""

    def __init__(
        self, workspace: str, config: Optional[ContainerConfig] = None, *,
        task_id: Optional[str] = None, mount_root: Optional[str] = None,
        transport: Optional[WorkspaceTransport] = None, volume: str = "",
    ):
        self.workspace = str(Path(workspace).resolve())
        self.mount_root = str(Path(mount_root).resolve()) if mount_root else self.workspace
        if self.workspace != self.mount_root and not self.workspace.startswith(self.mount_root + "/"):
            raise ValueError(f"workspace {self.workspace} is not inside mount_root {self.mount_root}")
        self.config = config or ContainerConfig.from_env()
        self.transport = transport or WorkspaceTransport()
        self.volume = volume
        if self.transport.is_volume and not volume:
            # The volume is the CALLER's (the dependency step mounts it before this
            # container exists), so a missing name is a wiring bug, not a default.
            raise ValueError("the volume transport needs the caller's volume name")
        # What the model sees. Identical to the host paths under the bind transport.
        self.container_root = self.transport.root_in_container(self.mount_root)
        self.container_workspace = self.transport.path_in_container(self.workspace, self.mount_root)
        self.name = container_name_for(task_id)
        self.started = False
        # filled by __aexit__ under the volume transport, so a crashed run still has
        # its work collected before the container is removed
        self.collected_patches: Dict[str, str] = {}

    # ---- paths -------------------------------------------------------------

    def resolve_path(self, path: str) -> str:
        """Absolute path **inside the container**, or ValueError. Relative = from the
        workspace root. Under the volume transport a host path is accepted and
        translated, so a model that echoes back a host path still works."""
        raw = str(path)
        if self.transport.is_volume and os.path.isabs(raw):
            # `realpath` too: the mount root was resolved in __init__, and on macOS an
            # unresolved /var/... prefix would otherwise look like an escape.
            for form in (raw, os.path.realpath(raw)):
                if form == self.mount_root or form.startswith(self.mount_root + "/"):
                    raw = self.transport.path_in_container(form, self.mount_root)
                    break
        p = Path(raw)
        candidate = (Path(self.container_workspace) / p) if not p.is_absolute() else p
        # normalise without touching the host filesystem (the file may only exist in the box)
        normalised = Path(os.path.normpath(str(candidate)))
        try:
            normalised.relative_to(self.container_root)
        except ValueError:
            raise ValueError(f"path escapes the workspace: {path}") from None
        return str(normalised)

    # ---- docker plumbing ---------------------------------------------------

    async def _docker(self, *args: str, stdin: Optional[bytes] = None, timeout: Optional[float] = None) -> ExecResult:
        return await docker_exec(list(args), stdin=stdin, timeout=timeout)

    async def start(self) -> None:
        create = await self._docker(
            *build_create_args(self.config, self.name, self.workspace, self.mount_root,
                               transport=self.transport, volume=self.volume),
            timeout=60,
        )
        if not create.ok:
            raise RuntimeError(f"docker create failed ({create.exit_code}): {create.stderr.strip()[:400]}")
        run = await self._docker(*self.config.docker_argv, "start", self.name, timeout=60)
        if not run.ok:
            await self.stop()
            raise RuntimeError(f"docker start failed ({run.exit_code}): {run.stderr.strip()[:400]}")
        self.started = True

    async def stop(self) -> None:
        """Removes the container. The workspace VOLUME is the caller's to remove — the
        dependency step created it before this container existed."""
        await self._docker(*self.config.docker_argv, "rm", "-f", self.name, timeout=60)
        self.started = False

    # ---- getting the work back out -----------------------------------------

    async def collect_patches(self) -> Dict[str, str]:
        """`{repo dir relative to the mount root: git patch}` for every clone that
        changed. Empty under the bind transport — there the host already holds the
        edits; copying them back would be the same bytes twice.

        This is the ONLY thing that crosses back from the container, which is what
        keeps the worker replaceable: no host paths, no credentials, no node_modules
        (`git add -A` honours .gitignore).
        """
        if not self.transport.is_volume:
            return {}
        found = await self.exec_raw(["sh", "-c", FIND_REPOS_SCRIPT.format(root=self.container_root)])
        patches: Dict[str, str] = {}
        for line in (found.stdout or "").splitlines():
            rel = line.strip()
            if not rel:
                continue
            repo = self.container_root if rel == "." else f"{self.container_root}/{rel}"
            diff = await self.exec_raw(["sh", "-c", COLLECT_SCRIPT.format(repo=repo)])
            if not diff.ok:
                raise RuntimeError(f"collecting the patch for {rel} failed: {diff.stderr.strip()[:300]}")
            text = diff.stdout or ""
            if not text.strip():
                continue
            if len(text) > self.transport.max_patch_chars:
                raise RuntimeError(
                    f"patch for {rel} is {len(text)} chars (cap {self.transport.max_patch_chars}) — "
                    "generated or ignored files are probably tracked"
                )
            patches[rel] = text
        return patches

    async def __aenter__(self) -> "SandboxContainer":
        await self.start()
        return self

    async def __aexit__(self, *exc) -> None:
        if self.transport.is_volume and self.started:
            try:
                self.collected_patches = await self.collect_patches()
            except Exception:  # noqa: BLE001 — teardown must still remove the container
                logger.exception("[Sandbox] collecting the workspace patch failed")
        await self.stop()

    # ---- what the tools use -------------------------------------------------

    async def exec(
        self, command: str, *, cwd: Optional[str] = None, timeout_seconds: Optional[int] = None,
    ) -> ExecResult:
        """Run `sh -c command` in the container. Output is truncated for the model."""
        cwd_in = self.resolve_path(cwd) if cwd else self.container_workspace
        t = timeout_seconds or self.config.exec_timeout_seconds
        res = await self._docker(
            *build_exec_args(self.config, self.name, ["sh", "-c", command], cwd=cwd_in, timeout_seconds=t),
            timeout=t + 15,  # the in-container timeout fires first; this is the safety net
        )
        if res.exit_code == 137 and not res.timed_out:
            res.timed_out = True  # coreutils timeout -s KILL → 137
        res.stdout = truncate_output(res.stdout, self.config.max_output_chars)
        res.stderr = truncate_output(res.stderr, self.config.max_output_chars)
        return res

    async def exec_raw(self, argv, *, timeout_seconds: Optional[int] = None) -> ExecResult:
        """Like `exec` but argv-based and NOT truncated — for our own plumbing (patch
        collection), never for model output."""
        t = timeout_seconds or self.config.exec_timeout_seconds
        res = await self._docker(
            *build_exec_args(self.config, self.name, list(argv), cwd=self.container_workspace, timeout_seconds=t),
            timeout=t + 15,
        )
        if res.exit_code == 137 and not res.timed_out:
            res.timed_out = True
        return res

    async def read_file(self, path: str) -> bytes:
        target = self.resolve_path(path)
        res = await self._docker(
            *build_exec_args(self.config, self.name, ["cat", "--", target], cwd=self.container_workspace, timeout_seconds=60),
            timeout=75,
        )
        if not res.ok:
            raise FileNotFoundError(res.stderr.strip() or f"cannot read {path}")
        return res.stdout.encode("utf-8")

    async def write_file(self, path: str, data: bytes) -> None:
        target = self.resolve_path(path)
        script = f'mkdir -p "$(dirname -- {shlex.quote(target)})" && cat > {shlex.quote(target)}'
        res = await self._docker(
            *build_exec_args(self.config, self.name, ["sh", "-c", script], cwd=self.container_workspace,
                             timeout_seconds=60, interactive=True),
            stdin=data, timeout=75,
        )
        if not res.ok:
            raise OSError(res.stderr.strip() or f"cannot write {path}")

    async def list_dir(self, path: Optional[str] = None) -> str:
        target = self.resolve_path(path) if path else self.container_workspace
        res = await self._docker(
            *build_exec_args(self.config, self.name, ["ls", "-la", "--", target], cwd=self.container_workspace, timeout_seconds=60),
            timeout=75,
        )
        if not res.ok:
            raise FileNotFoundError(res.stderr.strip() or f"cannot list {path}")
        return truncate_output(res.stdout, self.config.max_output_chars)


async def reap_all(config: Optional[ContainerConfig] = None) -> int:
    """Remove EVERY container we labelled — a live sibling instance's runs included, so the
    factory does NOT call this; it sweeps only dead owners' (`sdk_phase.sweep_orphan_tool_containers`).
    For a host with no factory running (manual cleanup). Returns the count."""
    cfg = config or ContainerConfig.from_env()
    probe = SandboxContainer("/", cfg)  # never started; only used for _docker
    ps = await probe._docker(*cfg.docker_argv, "ps", "-aq", "--filter", f"label={SANDBOX_LABEL}=1", timeout=30)
    ids = [line.strip() for line in ps.stdout.splitlines() if line.strip()] if ps.ok else []
    if not ids:
        return 0
    rm = await probe._docker(*cfg.docker_argv, "rm", "-f", *ids, timeout=120)
    return len(ids) if rm.ok else 0
