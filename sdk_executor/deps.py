"""Dependency preparation for the sandbox: `node_modules` installed by a Linux container.

The task container has no network, so `npm install` cannot happen there. Today the
factory pre-installs `node_modules` on the HOST before a ticket (#375) — fine on a
Linux host, useless on macOS: the darwin binaries npm picks (esbuild, @next/swc, …)
do not run inside the Linux container, so the model's self-verification (`tsc`,
tests, build) fails for a reason that has nothing to do with the ticket.

This step runs `npm ci` / `npm install` **inside the same runner image**, with
network, *before* the no-network task container starts:

    host  ──docker run (network: bridge | egress proxy)──▶  npm ci  ──▶  <workspace>/node_modules
                                                                              │ bind mount
    task container (--network none) ◀──────────────────────────────────────────┘

- Same image as the task container, so what `npm` resolves is what the sandbox runs.
- An npm cache volume (`factory-npm-cache`) makes repeat installs mostly offline.
- A marker (`node_modules/.factory-sdk-deps.json`) records the lockfile hash + platform;
  an unchanged lockfile is skipped. On a Linux host, host-installed modules are
  already native and are left alone.
- Best effort: any failure is reported, never raised — the ticket runs either way,
  exactly like the host prewarm it replaces.

Network policy: default `bridge` (plain egress — package install is a build step,
not model-driven code). To keep the allowlist discipline, set
`FACTORY_SDK_DEPS_NETWORK=factory-sandbox` and `FACTORY_SDK_DEPS_PROXY=http://factory-egress:3128`
with `registry.npmjs.org:443` added to the proxy's `EGRESS_ALLOW` — and, for Python repos,
`pypi.org:443` and `files.pythonhosted.org:443` (without them every pip install fails).

Python (`prepare_python_venv`, 2026-11-06): the same shape for a `requirements.txt` repo
(the `py_api` stack, the factory itself). Until then a Python ticket's model ran in a
container with python3 but no venv/pip and no network — it could not even run `pytest`.
The venv is made by the SAME image's `python3` (its `.venv/bin/python` points at
`/usr/bin/python3`, which only that image has — a venv from the CI image or the host
would not run in the task container), with a pip cache volume (`factory-pip-cache`).
`/.venv/` goes into the clone's `.git/info/exclude` FROM INSIDE the install container:
tickets commit with `git add -A` (and the volume transport collects its patch with it,
inside the volume), and a repo whose `.gitignore` lacks `.venv/` — the factory's own does —
would carry the whole venv. Writing it on the host missed the volume (seeded earlier).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from .container import DEFAULT_IMAGE
from .workspace import WorkspaceTransport

DEPS_LABEL = "factory.sdk-deps"
MARKER_NAME = ".factory-sdk-deps.json"
DEFAULT_CACHE_VOLUME = "factory-npm-cache"
CONTAINER_NPM_CACHE = "/home/node/.npm"
DEFAULT_PIP_CACHE_VOLUME = "factory-pip-cache"
CONTAINER_PIP_CACHE = "/home/node/.cache/pip"
VENV_DIR = ".venv"
PY_REQUIREMENTS = ("requirements.txt", "requirements-dev.txt")
PYTEST_PROBE = "FACTORY_VENV_HAS_PYTEST"


@dataclass(frozen=True)
class DepsConfig:
    image: str = DEFAULT_IMAGE
    network: str = "bridge"
    egress_proxy: str = ""
    cache_volume: str = DEFAULT_CACHE_VOLUME
    pip_cache_volume: str = DEFAULT_PIP_CACHE_VOLUME
    timeout_seconds: int = 600
    memory: str = "4g"
    cpus: str = "2"
    docker_cmd: str = "docker"
    docker_host: str = ""
    user: str = ""
    read_only: bool = True
    tmpfs: tuple = ("/tmp", "/home/node")
    tmpfs_size: str = "512m"
    runtime: str = ""

    @property
    def docker_argv(self) -> List[str]:
        return [self.docker_cmd, *(["-H", self.docker_host] if self.docker_host else [])]

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "DepsConfig":
        e = os.environ if environ is None else environ
        return cls(
            image=e.get("FACTORY_SDK_SANDBOX_IMAGE") or DEFAULT_IMAGE,
            network=(e.get("FACTORY_SDK_DEPS_NETWORK") or "bridge").strip(),
            egress_proxy=(e.get("FACTORY_SDK_DEPS_PROXY") or "").strip(),
            cache_volume=(e.get("FACTORY_SDK_DEPS_CACHE_VOLUME") or DEFAULT_CACHE_VOLUME).strip(),
            pip_cache_volume=(e.get("FACTORY_SDK_DEPS_PIP_CACHE_VOLUME") or DEFAULT_PIP_CACHE_VOLUME).strip(),
            timeout_seconds=int(e.get("FACTORY_SDK_DEPS_TIMEOUT") or 600),
            memory=e.get("FACTORY_SDK_SANDBOX_MEMORY") or "4g",
            cpus=e.get("FACTORY_SDK_SANDBOX_CPUS") or "2",
            docker_cmd=e.get("FACTORY_SDK_SANDBOX_DOCKER") or "docker",
            docker_host=(e.get("FACTORY_SDK_SANDBOX_DOCKER_HOST") or "").strip(),
            user=(e.get("FACTORY_SDK_SANDBOX_USER") or "").strip(),
            read_only=(e.get("FACTORY_SDK_SANDBOX_READONLY") or "on").strip().lower()
            not in ("0", "off", "false", "no"),
            tmpfs=tuple(x.strip() for x in (e.get("FACTORY_SDK_SANDBOX_TMPFS") or "/tmp,/home/node").split(",") if x.strip()),
            tmpfs_size=(e.get("FACTORY_SDK_SANDBOX_TMPFS_SIZE") or "512m").strip(),
            runtime=(e.get("FACTORY_SDK_SANDBOX_RUNTIME") or "").strip(),
        )


@dataclass
class DepsResult:
    status: str                 # installed | skipped | failed | timeout
    reason: str
    seconds: float = 0.0
    command: str = ""
    stderr_tail: str = ""
    ecosystem: str = "node"     # node | python
    stdout_tail: str = ""
    has_pytest: Optional[bool] = None   # python only: pytest importable from .venv (None = unknown)

    @property
    def ok(self) -> bool:
        return self.status in ("installed", "skipped")

    def to_dict(self) -> Dict[str, Any]:
        d = {"status": self.status, "reason": self.reason, "seconds": round(self.seconds, 1),
             "command": self.command, "stderr_tail": self.stderr_tail[-600:], "ecosystem": self.ecosystem}
        if self.has_pytest is not None:
            d["has_pytest"] = self.has_pytest
        return d


# ------------------------------------------------------------------ decisions ----

def lockfile_hash(workspace: Path) -> str:
    """Hash of what decides the install: the lockfile if present, else package.json."""
    for name in ("package-lock.json", "npm-shrinkwrap.json", "package.json"):
        p = workspace / name
        if p.exists():
            return hashlib.sha1(p.read_bytes()).hexdigest()[:16]
    return ""


def install_command(workspace: Path) -> List[str]:
    if (workspace / "package-lock.json").exists() or (workspace / "npm-shrinkwrap.json").exists():
        return ["npm", "ci", "--no-audit", "--no-fund"]
    return ["npm", "install", "--no-audit", "--no-fund"]


def needs_install(workspace: Path, *, host_system: Optional[str] = None, volume_mode: bool = False) -> tuple:
    """(needed: bool, reason: str). Pure, no docker.

    `volume_mode`: the container works in a freshly seeded volume, so whatever the HOST
    has under node_modules says nothing — the install has to happen in the volume. The
    npm cache volume is what keeps that cheap."""
    ws = Path(workspace)
    if not (ws / "package.json").exists():
        return False, "no package.json"
    if volume_mode:
        return True, "the workspace volume starts without node_modules"
    node_modules = ws / "node_modules"
    marker = node_modules / MARKER_NAME
    current = lockfile_hash(ws)
    if marker.exists():
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            data = {}
        if data.get("lockfile_hash") == current and data.get("platform") == "linux":
            return False, "node_modules already prepared for linux (lockfile unchanged)"
        return True, "lockfile changed since the last container install"
    if not node_modules.exists():
        return True, "node_modules missing"
    host = (host_system or platform.system()).lower()
    if host == "linux":
        return False, "node_modules were installed on a Linux host — already native"
    return True, f"node_modules were installed on {host} — the Linux container needs its own"


_INCLUDE = re.compile(r"^\s*(?:-r|-c|--requirement|--constraint)(?:\s+|=)(\S+)")


def requirements_hash(workspace: Path) -> str:
    """Hash of every requirements file pip will read: the two roots plus anything they pull
    in with `-r`/`-c` (a change only in `base.txt` must still reinstall)."""
    h = hashlib.sha1()
    root = Path(workspace).resolve()
    todo, seen = [root / n for n in PY_REQUIREMENTS], set()
    while todo:
        p = todo.pop(0).resolve()
        # never read outside the repo: an include is model-editable text (`-r /some/big/file`)
        if p in seen or not p.is_relative_to(root) or not p.is_file():
            continue
        seen.add(p)
        data = p.read_bytes()
        h.update(str(p.relative_to(root)).encode() + b"\0" + data + b"\0")
        for line in data.decode("utf-8", "replace").splitlines():
            m = _INCLUDE.match(line)
            if m:
                todo.append(p.parent / m.group(1))
    return h.hexdigest()[:16]


def py_install_command(workspace: Path) -> List[str]:
    """The CI's recipe (`post_commit_pipeline._py_install_cmd`) with the image's python3.
    `--clear` replaces a `.venv` some other interpreter made. TMPDIR on disk: pip unpacks
    there, and the 512m /tmp tmpfs ran out on a large wheel set (CI review)."""
    dev = " -r requirements-dev.txt" if (workspace / "requirements-dev.txt").exists() else ""
    # First, before anything can fail half-way: keep .venv out of `git add -A` — here, inside
    # the container, so the volume transport's own .git gets it too (see the module doc).
    # (a file not ending in a newline would glue the rule onto its last line — add one first)
    ex = ".git/info/exclude"
    exclude = (f"if [ -d .git ]; then mkdir -p .git/info && (grep -qxF '/{VENV_DIR}/' {ex} 2>/dev/null || "
               f"{{ if [ -s {ex} ] && [ -n \"$(tail -c1 {ex})\" ]; then echo >> {ex}; fi; "
               f"echo '/{VENV_DIR}/' >> {ex}; }}); fi")
    # The last stdout line says whether pytest ended up in the venv: the hint to the model
    # names pytest only when it can run (the factory's own requirements do not include it).
    probe = f"{VENV_DIR}/bin/python -c 'import pytest' 2>/dev/null && echo {PYTEST_PROBE}=1 || echo {PYTEST_PROBE}=0"
    return ["sh", "-c", f"{exclude}; python3 -m venv --clear {VENV_DIR} && mkdir -p {VENV_DIR}/tmp && "
                        f"TMPDIR={VENV_DIR}/tmp {VENV_DIR}/bin/pip install -q --disable-pip-version-check "
                        f"-r requirements.txt{dev} && {{ {probe}; }}"]


def needs_py_install(workspace: Path, *, volume_mode: bool = False) -> tuple:
    """(needed, reason) for the Python venv. Pure, no docker. Unlike node_modules, a `.venv`
    the host made is never kept, even on Linux: it points at the HOST's interpreter path."""
    ws = Path(workspace)
    if not (ws / "requirements.txt").exists():
        return False, "no requirements.txt"
    if volume_mode:
        return True, "the workspace volume starts without .venv"
    venv = ws / VENV_DIR
    marker = venv / MARKER_NAME
    if marker.exists():
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            data = {}
        if data.get("requirements_hash") == requirements_hash(ws) and data.get("platform") == "linux":
            return False, ".venv already prepared for the sandbox (requirements unchanged)"
        return True, "requirements changed since the last container install"
    if not venv.exists():
        return True, ".venv missing"
    return True, ".venv was not made by the sandbox image — its python is not in the container"


def container_uid(cfg: DepsConfig) -> str:
    """The uid npm runs as inside the image: `--user` if set, else the image's `node` (1000)."""
    return (cfg.user.split(":")[0] if cfg.user else "") or "1000"


def build_cache_init_args(cfg: DepsConfig, cache: Optional[tuple] = None) -> List[str]:
    """Docker creates a named volume root-owned; the non-root npm user then gets
    EACCES on `/home/node/.npm/_cacache` (measured 2026-09-25). Chown the mount
    point (non-recursive — npm owns everything it creates below) as root in a
    container that mounts ONLY the cache volume, never the workspace.
    `cache` = (volume, path in container); the npm cache by default."""
    vol, path = cache or (cfg.cache_volume, CONTAINER_NPM_CACHE)
    return [
        *cfg.docker_argv, "run", "--rm", "--user", "0:0", "--network", "none",
        "--cap-drop", "ALL", "--cap-add", "CHOWN",
        "-v", f"{vol}:{path}",
        cfg.image, "chown", f"{container_uid(cfg)}:{container_uid(cfg)}", path,
    ]


def build_install_args(
    cfg: DepsConfig, workspace: str, mount_root: Optional[str], command: List[str],
    *, transport: Optional[WorkspaceTransport] = None, volume: str = "",
    cache: Optional[tuple] = None, env: Optional[Mapping[str, str]] = None,
) -> List[str]:
    """`docker run` argv for the install. Under the volume transport it mounts the SAME
    volume the task container will use, so node_modules never crosses a machine.
    `cache` = (volume, path) mounted for the package manager (npm's by default), `env` its
    settings (npm_config_cache by default)."""
    tp = transport or WorkspaceTransport()
    mount = mount_root or workspace
    vol, path = cache or (cfg.cache_volume, CONTAINER_NPM_CACHE)
    env = env if env is not None else {"npm_config_cache": CONTAINER_NPM_CACHE}
    args = [
        *cfg.docker_argv, "run", "--rm", "--init",
        "--label", f"{DEPS_LABEL}=1",
        "--network", cfg.network,
        "--memory", cfg.memory,
        "--cpus", cfg.cpus,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        # Same read-only root as the task container. The npm cache volume and the workspace
        # are mounts, so they stay writable; /tmp and $HOME come from tmpfs.
        *(["--read-only"] if cfg.read_only else []),
        *([f for d in (cfg.tmpfs if cfg.read_only else ()) for f in ("--tmpfs", f"{d}:rw,size={cfg.tmpfs_size},mode=1777")]),
        *(["--runtime", cfg.runtime] if cfg.runtime else []),
        *tp.mount_args(mount, volume),
        "-v", f"{vol}:{path}",
        "-w", tp.path_in_container(workspace, mount),
        *[f for k, v in env.items() for f in ("-e", f"{k}={v}")],
        "-e", "CI=1",
    ]
    if cfg.egress_proxy:
        for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
            args.extend(["-e", f"{key}={cfg.egress_proxy}"])
        args.extend(["-e", "NO_PROXY="])
    if cfg.user:
        args.extend(["--user", cfg.user])
    args.append(cfg.image)
    args.extend(command)
    return args


# ------------------------------------------------------------------ the step ----

async def _install(cfg: DepsConfig, tp: WorkspaceTransport, ws: Path, mount_root: Optional[str], volume: str,
                   command: List[str], cache: tuple, env: Mapping[str, str], label: str) -> DepsResult:
    """Cache-volume init + the install container. Returns `installed` with no marker written
    (the caller owns its marker) or a failure. Never raises."""
    shown = " ".join(command)
    started = time.monotonic()

    # 1) make the cache volume writable by the container user (see build_cache_init_args)
    try:
        init = await asyncio.create_subprocess_exec(
            *build_cache_init_args(cfg, cache), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        _, init_err = await asyncio.wait_for(init.communicate(), timeout=60)
        if init.returncode != 0:
            return DepsResult("failed", f"{label} cache volume init exited {init.returncode}", seconds=time.monotonic() - started,
                              command=f"chown {label} cache", stderr_tail=(init_err or b"").decode("utf-8", "replace")[-600:])
    except FileNotFoundError:
        return DepsResult("failed", f"{cfg.docker_cmd}: not found", command=shown)
    except asyncio.TimeoutError:
        return DepsResult("timeout", f"{label} cache volume init exceeded 60s", seconds=time.monotonic() - started,
                          command=f"chown {label} cache")

    # 2) the install itself
    argv = build_install_args(cfg, str(ws), str(Path(mount_root).resolve()) if mount_root else None, command,
                              transport=tp, volume=volume, cache=cache, env=env)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return DepsResult("failed", f"{cfg.docker_cmd}: not found", command=shown)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=cfg.timeout_seconds)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return DepsResult("timeout", f"{shown} exceeded {cfg.timeout_seconds}s",
                          seconds=time.monotonic() - started, command=shown)
    seconds = time.monotonic() - started
    stderr = (err or b"").decode("utf-8", "replace")
    if proc.returncode != 0:
        return DepsResult("failed", f"{shown} exited {proc.returncode}", seconds=seconds,
                          command=shown, stderr_tail=stderr[-2000:])
    return DepsResult("installed", "", seconds=seconds, command=shown, stderr_tail=stderr[-600:],
                      stdout_tail=(out or b"").decode("utf-8", "replace")[-2000:])


def _write_marker(directory: Path, data: Dict[str, Any]) -> None:
    if directory.is_dir():
        try:
            (directory / MARKER_NAME).write_text(json.dumps({"platform": "linux", **data}), encoding="utf-8")
        except OSError:
            pass


async def prepare_node_modules(
    workspace: str,
    *,
    mount_root: Optional[str] = None,
    config: Optional[DepsConfig] = None,
    host_system: Optional[str] = None,
    transport: Optional[WorkspaceTransport] = None,
    volume: str = "",
) -> DepsResult:
    """Install node_modules for the Linux sandbox if needed. Never raises."""
    cfg = config or DepsConfig.from_env()
    tp = transport or WorkspaceTransport()
    ws = Path(workspace).resolve()
    needed, reason = needs_install(ws, host_system=host_system, volume_mode=tp.is_volume)
    if not needed:
        return DepsResult("skipped", reason)

    command = install_command(ws)
    res = await _install(cfg, tp, ws, mount_root, volume, command, (cfg.cache_volume, CONTAINER_NPM_CACHE),
                         {"npm_config_cache": CONTAINER_NPM_CACHE}, "npm")
    if res.status != "installed":
        return res
    _write_marker(ws / "node_modules", {"image": cfg.image, "lockfile_hash": lockfile_hash(ws),
                                        "command": res.command, "seconds": round(res.seconds, 1)})
    res.reason = reason
    return res


async def prepare_python_venv(
    workspace: str,
    *,
    mount_root: Optional[str] = None,
    config: Optional[DepsConfig] = None,
    transport: Optional[WorkspaceTransport] = None,
    volume: str = "",
) -> DepsResult:
    """Make `.venv` with the sandbox image's python3 and install requirements if needed.
    Never raises."""
    cfg = config or DepsConfig.from_env()
    tp = transport or WorkspaceTransport()
    ws = Path(workspace).resolve()
    needed, reason = needs_py_install(ws, volume_mode=tp.is_volume)
    if not needed:
        try:
            marked = json.loads((ws / VENV_DIR / MARKER_NAME).read_text(encoding="utf-8")).get("has_pytest")
        except Exception:  # noqa: BLE001
            marked = None
        return DepsResult("skipped", reason, ecosystem="python", has_pytest=marked)

    command = py_install_command(ws)
    res = await _install(cfg, tp, ws, mount_root, volume, command, (cfg.pip_cache_volume, CONTAINER_PIP_CACHE),
                         {"PIP_CACHE_DIR": CONTAINER_PIP_CACHE}, "pip")
    res.ecosystem = "python"
    if res.status != "installed":
        return res
    found = re.findall(rf"^{PYTEST_PROBE}=([01])\s*$", res.stdout_tail, re.M)
    res.has_pytest = (found[-1] == "1") if found else None
    _write_marker(ws / VENV_DIR, {"image": cfg.image, "requirements_hash": requirements_hash(ws),
                                  "command": res.command, "seconds": round(res.seconds, 1),
                                  "has_pytest": res.has_pytest})
    res.reason = reason
    return res
