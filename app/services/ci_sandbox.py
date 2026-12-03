"""CI in a container — the step after the sandbox, which was still wide open.

The ticket executor's tool calls run in a container with no network, a read-only root and
no credentials (#9, #13, #18, #20). Then the post-commit pipeline took the code the model
had just written and ran it **on the host**:

- `npm install` — any `postinstall` script the model put in package.json ran with the
  factory's user, network and filesystem;
- `npm test` — with `env={**os.environ, "CI": "1"}`, i.e. **every secret the factory process
  has** (DB passwords, the Claude OAuth token, Google OAuth secrets from .env.local) in the
  environment of model-written test code, on a host with network;
- `npm run build` — `next.config.*` is executable code too.

So the isolation was bypassed one step later. This module runs those steps in the same
runner image the sandbox uses:

| step | network | why |
|---|---|---|
| install, knip | deps network (`FACTORY_SDK_DEPS_NETWORK` / `_PROXY`, same as the executor's install) | they have to reach the registry |
| clean / pre-test / unit test / build | **none** | none of them need it; build hosts are documented as offline already (next/font/google ban) |
| Python install (`py_app`, `pip`) | deps network | with `FACTORY_SDK_DEPS_PROXY` allow `pypi.org`, `files.pythonhosted.org` |
| Batch E2E | bridge | it must reach the dev DB; gets only the DB variables |

**Nothing the container wrote runs on the host afterwards.** `node_modules` is written by
an install container whose `postinstall` is model-chosen code, so every later step that
executes from it (unit test, build, knip via npx — which prefers `node_modules/.bin` —
and Batch E2E's jest) runs in a container too. The only host commands left in the CI
workspace are our own `git` queries, and `.git` is mounted **read-only** in every
container so a container cannot plant `core.fsmonitor` / hooks for them.

Every container: read-only root, `/tmp` and `$HOME` on tmpfs, `--cap-drop ALL`,
`no-new-privileges`, CPU/memory/PID caps, the one CI workspace mounted, and an
**environment allowlist** — the host environment is never forwarded.

Scope: Node frameworks (react / react_native / node_api / ts_app) in the runner image. The
Python API stack (`py_app`) runs in its own small image (`FACTORY_CI_PYTHON_IMAGE`, default
`factory-ci-python:latest` from docker/ci-python — python + venv + pip; 2026-10-09). **Flutter is
not here**: it runs on the macOS host (flutter_host_ci.py, 2026-10-10) — its Linux Android
toolchain is x86_64-only, and emulating it on an ARM Mac crashed the Dart VM.

Docker trouble is not the project's bug: a `docker run` failure (rc 125: missing image,
daemon error) comes back as `infra_error`, and the pipeline then files no bug ticket.

Backend selection mirrors the SDK executor (#20): `FACTORY_CI_BACKEND` = `auto` (container when
the Docker daemon answers, host otherwise) / `container` (fail if Docker is missing) /
`local` (always the host).
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

BACKENDS = ("auto", "container", "local")
NODE_FRAMEWORKS = frozenset({"react", "react_native", "node_api", "ts_app"})
CI_LABEL = "factory.ci-sandbox"
# "<host>:<pid>" of the factory process that started the container — only a DEAD owner's are swept
# (sweep_orphans), so a sibling instance on the same host keeps its running steps
CI_OWNER_LABEL = "factory.ci-sandbox.owner"


def _owner() -> str:
    import socket
    return f"{socket.gethostname()}:{os.getpid()}"


async def sweep_labelled_orphans(label: str, owner_label: str) -> int:
    """Remove the containers carrying `label=1` whose `owner_label` names a process on THIS
    host that is gone (`factory_verify.owner_is_gone`). A live owner's, another host's and an
    unlabelled (older) container are left alone. Raises when Docker cannot be listed — the
    callers say so once (`sweep_orphans`, `sdk_phase.sweep_orphan_tool_containers`)."""
    from app.services.factory_verify import owner_is_gone
    from sdk_executor.container import ContainerConfig, docker_exec

    docker = ContainerConfig.from_env().docker_argv
    # short: every startup pays this, and a hung daemon held it for the full minute (review)
    res = await docker_exec([*docker, "ps", "-a", "--filter", f"label={label}=1",
                             "--format", '{{.ID}} {{.Label "%s"}}' % owner_label], timeout=15)
    if res.exit_code != 0:
        # no docker / daemon down / timeout come back as an exit code, not an exception
        raise RuntimeError(f"docker ps exit {res.exit_code}")
    removed = 0
    for line in (res.stdout or "").splitlines():
        ident, _, owner = line.strip().partition(" ")
        if ident and owner_is_gone(owner):
            if (await docker_exec([*docker, "rm", "-f", ident], timeout=30)).exit_code == 0:
                removed += 1
    return removed


async def sweep_orphans() -> int:
    """CI containers whose factory process died mid-step. `docker run --rm` dies with the
    client only in the foreground; a killed factory leaves the container running — up to its
    step's timeout — while the restart's recovery re-queues the same request, so a second run
    overlapped the first in the same workspace (review). Run at startup by every role before the CI worker claims, and
    periodically (`sweep_orphans_periodic`).
    Containers without an owner label (made before it existed) are left alone. Never raises."""
    global _last_sweep_error
    removed = 0
    try:
        # inside the try: a bad FACTORY_SDK_SANDBOX_* value raised here and failed the host
        # owner's startup (review) — a sweep must never be why the factory does not come up
        removed = await sweep_labelled_orphans(CI_LABEL, CI_OWNER_LABEL)
    except Exception as e:  # noqa: BLE001
        # the periodic job runs every minute on every instance — say it once, not 1,440×/day
        if str(e) != _last_sweep_error:
            logger.warning("[CISandbox] orphan sweep skipped: %s", e)
        _last_sweep_error = str(e)
        return removed
    _last_sweep_error = None
    if removed:
        logger.info("[CISandbox] removed %d CI container(s) left by a dead factory process", removed)
    return removed


_last_sweep_error: Optional[str] = None


def sweep_interval_seconds(environ: Optional[Mapping[str, str]] = None) -> int:
    """A quarter of the CI lease, 15–60 s. A dead worker's request is re-claimed once its lease
    expires — 2/3 to 1 lease after the death, since the owner renews every lease/3 — so a sweep
    at lease/4 (plus the 15 s `docker ps` bound) lands first. A fixed 60 s lost that race when
    FACTORY_TICKET_LEASE_SECONDS was set to its 60 s floor (review)."""
    from app.services.ticket_claim import lease_seconds
    return max(15, min(60, lease_seconds(environ) // 4))


async def sweep_orphans_periodic() -> int:
    """A WORKER that died while every other instance stayed up left its containers running
    until some instance on the host restarted. Every instance
    runs this (scheduler `_add_local_jobs`): each sweeps its own Docker daemon and removes only
    containers whose owner `<host>:<pid>` is on THIS host and gone (`owner_is_gone`), so a
    live sibling's steps are never touched. A host with no live instance at all is not
    covered — nothing runs there to notice. `FACTORY_CI_BACKEND=local` makes no containers.
    ⚠️ Liveness is `kill(pid, 0)` in THIS process's PID namespace: an instance sharing the
    hostname and the Docker socket from another namespace (a factory inside a container) would
    look dead — no such deployment exists today."""
    if configured_backend() == "local":
        return 0
    return await sweep_orphans()
CLIENT_TIMEOUT_MARGIN = 30
DEPS_NETWORK = "deps"          # `run(network=DEPS_NETWORK)`: the executor install's network/proxy
DOCKER_RUN_ERROR = 125         # `docker run` itself failed (image, daemon, mount) — not the step
_clock = time.monotonic       # patched in tests (asyncio shares time.monotonic)
_LOCAL_DB_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# What crosses into the container from the step's env. NOTHING else does — notably not the
# factory's own environment, which the unit-test step used to pass wholesale.
ENV_ALLOW = frozenset({"CI", "NODE_ENV", "NODE_OPTIONS", "TZ", "LANG", "NEXT_TELEMETRY_DISABLED"})
ENV_ALLOW_PREFIXES = ("JEST_", "VITEST_")


@dataclass
class RunResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    backend: str = "container"
    infra_error: bool = False      # docker failed to run the step; the code was never judged


# ------------------------------------------------------------------ selection ----

def configured_backend(environ: Optional[Mapping[str, str]] = None) -> str:
    e = os.environ if environ is None else environ
    value = (e.get("FACTORY_CI_BACKEND") or "auto").strip().lower()
    if value not in BACKENDS:
        logger.warning("[CISandbox] unknown FACTORY_CI_BACKEND=%r — using auto", value)
        return "auto"
    return value


# frameworks with an image of their own (not the Node runner image)
# Python API stack (py_api): python + venv + pip, built by `scripts/sandbox.sh build` (docker/ci-python)
PYTHON_IMAGE_DEFAULT = "factory-ci-python:latest"
IMAGE_FRAMEWORKS = frozenset({"py_app"})


def applies_to(framework: str) -> bool:
    return framework in NODE_FRAMEWORKS or framework in IMAGE_FRAMEWORKS


def config_for(framework: Optional[str], environ: Optional[Mapping[str, str]] = None, base=None):
    """The container config for a framework's steps: the runner image, or the framework's own."""
    from dataclasses import replace

    from sdk_executor.container import ContainerConfig

    cfg = base or ContainerConfig.from_env(environ)
    if framework == "py_app":
        e = os.environ if environ is None else environ
        # read-only root stays: the venv lives in the mounted workspace, pip's cache in tmpfs HOME
        return replace(cfg, image=(e.get("FACTORY_CI_PYTHON_IMAGE") or PYTHON_IMAGE_DEFAULT).strip())
    return cfg


def framework_env(framework: Optional[str], mount_root: str, cwd: Optional[str] = None) -> Dict[str, str]:
    """Env a framework's steps need inside."""
    if framework == "py_app":
        # root and HOME are tmpfs (512m): no pip cache there, and temp files on the mounted disk —
        # torch-sized wheel sets hit ENOSPC and the failed install became a code bug (review).
        # `.venv/tmp` is made by the install right after the venv; until then (ensurepip)
        # tempfile falls back to /tmp on its own. Under the step's cwd, where the install makes
        # `.venv` — not the mount root: a project in a subdirectory of the mount got a TMPDIR that
        # never existed and silently fell back to the tmpfs (review). The container sees host
        # paths as they are (`-v mount:mount`), so the host cwd is the container cwd.
        return {"PIP_NO_CACHE_DIR": "1", "TMPDIR": f"{cwd or mount_root}/.venv/tmp"}
    return {}


async def resolve_backend(framework: str, environ: Optional[Mapping[str, str]] = None) -> tuple:
    """`(backend, reason)` — `container` or `local`. Raises when `container` is required
    but Docker is unusable."""
    if not applies_to(framework):
        return "local", f"{framework}: toolchain not in the runner image (host CI)"
    want = configured_backend(environ)
    if want == "local":
        return "local", "FACTORY_CI_BACKEND=local"
    from sdk_executor.container import ContainerConfig, docker_available

    cfg = config_for(framework, environ)
    ok, detail = await docker_available(cfg)
    if ok:
        has_image, why = await image_present(cfg)
        if has_image:
            return "container", f"docker {detail}"
        ok, detail = False, why
    if want == "container":
        raise RuntimeError(f"FACTORY_CI_BACKEND=container but Docker is unusable: {detail}")
    logger.warning("[CISandbox] container unusable (%s) — CI runs on the HOST", detail)
    return "local", f"docker unavailable: {detail}"


async def image_present(cfg) -> tuple:
    """The daemon answering is not enough: a missing runner image fails every step with
    rc 125, which would otherwise read as the project's build failing."""
    from sdk_executor.container import docker_exec

    res = await docker_exec([*cfg.docker_argv, "image", "inspect", "--format", "{{.Architecture}}", cfg.image],
                            timeout=30)
    if res.exit_code != 0:
        return False, f"runner image {cfg.image} not present"
    return True, ""


# ------------------------------------------------------------------ argv ----

def mount_root_for(cwd: str) -> str:
    """The one directory the container sees: the CI request's (or ticket's) top-level
    workspace dir when `cwd` is inside one, else `cwd` itself."""
    from app.core import workspace_paths

    resolved = Path(cwd).resolve()
    for root in (workspace_paths.CI_WORKSPACE_DIR, workspace_paths.ISOLATED_WORKSPACES_DIR):
        try:
            rel = resolved.relative_to(Path(root).resolve())
        except ValueError:
            continue
        if rel.parts:
            return str(Path(root).resolve() / rel.parts[0])
    return str(resolved)


def git_dirs(mount_root: str, cwd: str) -> List[str]:
    """`.git` directories between `cwd` and `mount_root` (inclusive) — mounted read-only so
    the host's later `git` queries in this workspace cannot be steered by the container."""
    out = []
    root = Path(mount_root).resolve()
    cur = Path(cwd).resolve()
    while True:
        if (cur / ".git").is_dir():
            out.append(str(cur / ".git"))
        if cur == root or cur.parent == cur or root not in cur.parents:
            break
        cur = cur.parent
    return out


def container_host(host: str) -> tuple:
    """A DB host as seen from a container: `localhost` on the factory host is
    `host.docker.internal` inside. Returns `(host, extra_docker_args)`."""
    if host in _LOCAL_DB_HOSTS:
        return "host.docker.internal", ["--add-host", "host.docker.internal:host-gateway"]
    return host, []


def default_user(cfg) -> str:
    """On Linux the bind mount keeps numeric ownership: without `--user` the image's
    uid 1000 may not be able to write the factory's clone at all. Default to the factory's
    own uid there; macOS Docker Desktop maps ownership itself (measured)."""
    if cfg.user:
        return cfg.user
    if sys.platform.startswith("linux") and hasattr(os, "getuid"):
        return f"{os.getuid()}:{os.getgid()}"
    return ""


def container_env(env: Optional[Mapping[str, str]]) -> Dict[str, str]:
    """The allowlisted part of the step's env, plus what the tools need inside."""
    out = {"HOME": "/home/node", "TMPDIR": "/tmp", "CI": "1", "NEXT_TELEMETRY_DISABLED": "1"}
    for k, v in (env or {}).items():
        if k in ENV_ALLOW or k.startswith(ENV_ALLOW_PREFIXES):
            out[k] = str(v)
    return out


def container_command(cmd: Sequence[str]) -> List[str]:
    """`_resolve_cmd` hands us HOST absolute paths (/Users/…/.nvm/…/npm). Those do not
    exist in the image; the image's PATH has node/npm/npx."""
    if not cmd:
        return []
    first = cmd[0]
    return [os.path.basename(first) if os.path.isabs(first) else first, *cmd[1:]]


def build_run_args(cfg, *, name: str, mount_root: str, cwd: str, cmd: Sequence[str],
                   network: str, timeout_seconds: int, env: Mapping[str, str],
                   cache_volume: Optional[str] = None, extra_args: Sequence[str] = (),
                   user: str = "") -> List[str]:
    args = [
        *cfg.docker_argv, "run", "--rm", "--init",
        "--name", name,
        "--label", f"{CI_LABEL}=1",
        "--label", f"{CI_OWNER_LABEL}={_owner()}",
        "--network", network,
        "--memory", cfg.memory, "--cpus", cfg.cpus, "--pids-limit", cfg.pids_limit,
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        *(["--read-only"] if cfg.read_only else []),
        *[f for d in cfg.tmpfs for f in ("--tmpfs", f"{d}:rw,size={cfg.tmpfs_size},mode=1777")],
        "-v", f"{mount_root}:{mount_root}",
        *[f for g in git_dirs(mount_root, cwd) for f in ("-v", f"{g}:{g}:ro")],
        "-w", cwd,
        *extra_args,
    ]
    if cache_volume:
        args += ["-v", f"{cache_volume}:/home/node/.npm", "-e", "npm_config_cache=/home/node/.npm"]
    if cfg.runtime:
        args += ["--runtime", cfg.runtime]
    if user:
        args += ["--user", user]
    for k, v in sorted(env.items()):
        args += ["-e", f"{k}={v}"]
    args += [cfg.image, "timeout", "-s", "KILL", str(int(timeout_seconds)), *container_command(cmd)]
    return args


# ------------------------------------------------------------------ the run ----

async def run(cmd: Sequence[str], *, cwd: str, timeout_seconds: int,
              env: Optional[Mapping[str, str]] = None, network: str = "none",
              pass_env: Optional[Mapping[str, str]] = None, extra_args: Sequence[str] = (),
              config=None, framework: Optional[str] = None) -> RunResult:
    """Run one CI step in a fresh container. Never raises for a failing command — that is
    a `returncode`; raises only when docker itself cannot be invoked.

    `env` is the step's env and is FILTERED (`container_env`). `pass_env` is forwarded
    verbatim — only for values our own code chose for this step (Batch E2E's DB vars)."""
    from sdk_executor.container import ContainerConfig, docker_exec
    from sdk_executor.deps import DEFAULT_CACHE_VOLUME, DepsConfig, build_cache_init_args

    cfg = config or config_for(framework)
    mount = mount_root_for(cwd)
    name = f"factory-ci-{uuid.uuid4().hex[:10]}"
    cache = None
    step_env = container_env(env)
    step_env.update(framework_env(framework, mount, cwd=str(Path(cwd).resolve())))
    if network == DEPS_NETWORK:
        # install / knip: the npm cache volume, made writable for the container user first
        # (Docker creates named volumes root-owned — measured EACCES in #9), and the same
        # network + egress proxy the executor's own install uses
        dcfg = DepsConfig.from_env()
        if framework not in IMAGE_FRAMEWORKS:
            # Python has no use for the npm cache, and a root container writing into
            # the volume every Node install shares would leave files Node cannot overwrite (review)
            cache = dcfg.cache_volume or DEFAULT_CACHE_VOLUME
            await docker_exec(build_cache_init_args(dcfg), timeout=60)
        network = dcfg.network
        if dcfg.egress_proxy:
            for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
                step_env[key] = dcfg.egress_proxy
            step_env["NO_PROXY"] = ""
    step_env.update({k: str(v) for k, v in (pass_env or {}).items()})
    user = default_user(cfg)
    argv = build_run_args(cfg, name=name, mount_root=mount, cwd=str(Path(cwd).resolve()), cmd=cmd,
                          network=network, timeout_seconds=timeout_seconds,
                          env=step_env, cache_volume=cache,
                          extra_args=extra_args,
                          user=user)
    started = _clock()
    res = await docker_exec(argv, timeout=timeout_seconds + CLIENT_TIMEOUT_MARGIN)
    elapsed = _clock() - started
    # 137 = SIGKILL: the in-container `timeout -s KILL` — or the OOM killer under --memory.
    # Only the clock tells them apart; an OOM reported as "timed out" sends the fix the
    # wrong way.
    if res.timed_out or (res.exit_code == 137 and elapsed >= timeout_seconds - 1):
        # `--rm` only fires on a clean client exit; a timed-out client leaves the container
        await docker_exec([*cfg.docker_argv, "rm", "-f", name], timeout=30)
        return RunResult(124, res.stdout, res.stderr, timed_out=True)
    if res.exit_code == 137:
        return RunResult(137, res.stdout,
                         (res.stderr + "\n" if res.stderr else "")
                         + f"[ci-sandbox] killed (exit 137) after {elapsed:.0f}s — likely out of memory "
                           f"(container --memory {cfg.memory})")
    if res.exit_code == DOCKER_RUN_ERROR:
        return RunResult(res.exit_code, res.stdout, res.stderr, infra_error=True)
    return RunResult(res.exit_code, res.stdout, res.stderr)
