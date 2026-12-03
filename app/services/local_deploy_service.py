"""
Local Deploy Service: Runs Next.js and FastAPI projects as local processes for testing.

Replaces the external CD service for local development/testing.
Each project gets a unique port, health-checked, and tracked in the Deployment table.
"""

import asyncio
import logging
import os
import re
import signal
import shutil
import socket
import subprocess
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Dict, Mapping, Optional

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import async_session_maker
from app.models.deployment import Deployment
from app.models.local_deployment import LocalDeployment
from app.services.execution_logger import execution_logger

logger = logging.getLogger(__name__)

IS_WINDOWS = os.name == "nt"


def _resolve_cmd(cmd_list: list) -> list:
    """Resolve command for Windows compatibility.

    On Windows, asyncio.create_subprocess_exec needs full paths for .cmd/.bat files.
    """
    if not cmd_list:
        return cmd_list
    exe = shutil.which(cmd_list[0])
    if exe:
        return [exe] + cmd_list[1:]
    return cmd_list

# Port range for local deployments
BASE_PORT = 4000
MAX_PORT = 4099

# Timeouts
INSTALL_TIMEOUT = 300  # 5 min
START_TIMEOUT = 60  # 1 min to start
HEALTH_CHECK_TIMEOUT = 120  # 2 min total for health checks
HEALTH_CHECK_INTERVAL = 5  # seconds between retries

# Deploy workspace
DEPLOY_DIR = Path(__file__).parent.parent.parent / "local_deploys"

# a row still `starting` this long after its deploy began belongs to a deploy that died
STARTING_STALE_SECONDS = 30 * 60


def _port_bindable(port: int) -> bool:
    """Nothing listens there (a `next start -p` binds 0.0.0.0)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", port))
            return True
        except OSError:
            return False


def _host_id() -> str:
    """Which host a row belongs to. `FACTORY_HOST_ID` when set — macOS derives the hostname from
    the network when HostName is unset, and a changed name would make every row look like
    another host's (stop refuses, deploy conflicts)."""
    return (os.environ.get("FACTORY_HOST_ID") or socket.gethostname())[:128]


def _group_alive(pgid: Optional[int]) -> bool:
    """Any process of the group alive. A deployment runs in its own session, so its pgid is
    the leader's pid — and the leader (`npx`, a `start.sh`) may exit while the server lives."""
    if not pgid:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _group_pids(pgid: int) -> list:
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,pgid="], capture_output=True, text=True, timeout=10).stdout
    except Exception:  # noqa: BLE001
        return []
    pids = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == str(pgid):
            pids.append(int(parts[0]))
    return pids


def _group_in_dir(pgid: int, working_dir: str) -> bool:
    """Some process of the group runs in `working_dir` — the identity check before a kill."""
    want = Path(working_dir).resolve()
    for pid in _group_pids(pgid):
        cwd = _process_cwd(pid)
        if cwd and Path(cwd).resolve() == want:
            return True
    return False


# ---------------------------------------------------------------- isolation ----

DEPLOY_BACKENDS = ("auto", "container", "local")
_LOCAL_URL = re.compile(r"^(https?://)(?:localhost|127\.0\.0\.1)(?=[:/]|$)")
DEPLOY_LABEL = "factory.local-deploy"
# what the host backend's app may inherit from the factory environment — what npm/node need to
# run, nothing that authenticates anything
HOST_ENV_ALLOW = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TZ", "TMPDIR", "NODE_OPTIONS", "NVM_DIR", "NVM_BIN",
    # proxies and CAs: not secrets, and npm behind a corporate proxy dies without them
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    # Windows: node/npm do not start without these
    "SYSTEMROOT", "SystemRoot", "WINDIR", "PATHEXT", "COMSPEC", "APPDATA", "LOCALAPPDATA",
    "USERPROFILE", "TEMP", "TMP", "PROGRAMDATA",
})
HOST_ENV_ALLOW_PREFIXES = ("LC_", "npm_config_", "NPM_CONFIG_")
# …but never an npm credential (`npm_config__authToken`, `//registry/:_auth`, a password)
_HOST_ENV_DENY_WORDS = ("auth", "token", "password", "secret")


def host_env_allowlisted(environ) -> Dict[str, str]:
    """The factory environment cut down to what model-written code on the host may see — used by
    the host deploy and by the Python stack's host CI (post_commit_pipeline._child_env)."""
    return {k: v for k, v in environ.items()
            if (k in HOST_ENV_ALLOW or k.startswith(HOST_ENV_ALLOW_PREFIXES))
            and not any(w in k.lower() for w in _HOST_ENV_DENY_WORDS)}


def configured_deploy_backend(environ=None) -> str:
    e = os.environ if environ is None else environ
    value = (e.get("FACTORY_DEPLOY_BACKEND") or "auto").strip().lower()
    return value if value in DEPLOY_BACKENDS else "auto"


def _is_ts_stack(stack: Optional[str]) -> bool:
    from app.core.stacks import TS_STACKS
    return stack in TS_STACKS


def _is_py_stack(stack: Optional[str]) -> bool:
    from app.core.stacks import PY_API
    return stack == PY_API


def app_start_argv(stack: Optional[str], port: int) -> list:
    """How the built app starts: the TypeScript templates' own `npm start` (`node api/dist/server.js`,
    reading PORT), otherwise Next.js (app/core/stacks.py)."""
    if _is_ts_stack(stack):
        return ["npm", "start"]
    return ["npx", "next", "start", "-p", str(port), "-H", "0.0.0.0"]


def health_url(deploy_url: str, stack: Optional[str]) -> str:
    """What the deploy's health check asks. The TypeScript templates have a public
    `GET /api/health` that runs the DB init (500 when it fails) — so the check also proves the
    database works, which matters most for an API-only project whose `/` is just a 404. Next.js
    keeps `GET /` (older projects may lack the route)."""
    return f"{deploy_url}/api/health" if _is_ts_stack(stack) or _is_py_stack(stack) else deploy_url


async def resolve_deploy_backend(project_type: str, environ=None, stack: Optional[str] = None) -> tuple:
    """`(container|local, reason)`. Container for Node apps — web (Next.js) and the TypeScript
    stacks (SPA + API, API only); the runner image has node. A Python API would need its
    packages installed into a read-only image."""
    if project_type != "web" and not _is_ts_stack(stack):
        return "local", f"{project_type}: container backend covers Node apps (Next.js, TypeScript stacks) only"
    want = configured_deploy_backend(environ)
    if want == "local":
        return "local", "FACTORY_DEPLOY_BACKEND=local"
    from app.services import ci_sandbox
    from sdk_executor.container import ContainerConfig, docker_available

    cfg = ContainerConfig.from_env(environ)
    ok, detail = await docker_available(cfg)
    if ok:
        ok, why = await ci_sandbox.image_present(cfg)
        if ok:
            return "container", f"docker {detail}"
        detail = why
    if want == "container":
        raise RuntimeError(f"FACTORY_DEPLOY_BACKEND=container but the container is unusable: {detail}")
    logger.warning("[LocalDeploy] container unusable (%s) — the app runs on the HOST "
                   "(environment allowlisted, filesystem not isolated)", detail)
    return "local", f"container unavailable: {detail}"


def _app_container_env(env_vars: Optional[dict], port: int) -> Dict[str, str]:
    """The app's whole environment: the project's own variables and what `next start` needs.
    A DB host of `localhost` means the factory host — `host.docker.internal` from inside."""
    from app.services import ci_sandbox

    env = {"NODE_ENV": "production", "PORT": str(port), "HOSTNAME": "0.0.0.0",
           "NEXT_TELEMETRY_DISABLED": "1", "HOME": "/home/node"}
    for k, v in (env_vars or {}).items():
        env[k] = str(v)
    for k in list(env):
        if k.endswith("DB_HOST"):          # DB_HOST, MYSQL_HOST, SOURCE_DB_HOST, RAG_DB_HOST …
            env[k] = ci_sandbox.container_host(env[k])[0]
    for k, v in list(env.items()):
        # a project URL pointing at this host (`*_BASE_URL=http://localhost:4001` — a sibling app)
        env[k] = _LOCAL_URL.sub(r"\1host.docker.internal", v)
    return env


def _app_container_args(*, name: str, project_id: int, working_dir: str, port: int,
                        env: Mapping[str, str], config=None, log_file: str = "",
                        stack: Optional[str] = None) -> list:
    """`docker run -d` for the app: port published on loopback, bridge network (it calls its
    own APIs), read-only root, caps dropped, resource caps, ONLY the deploy dir mounted."""
    from app.services import ci_sandbox
    from sdk_executor.container import ContainerConfig

    cfg = config or ContainerConfig.from_env()
    args = [
        *cfg.docker_argv, "run", "-d", "--init", "--name", name,
        "--label", f"{DEPLOY_LABEL}=1", "--label", f"{DEPLOY_LABEL}.project={project_id}",
        # loopback: the deploy URL and the health check are localhost
        "--network", "bridge", "-p", f"127.0.0.1:{port}:{port}",
        "--add-host", "host.docker.internal:host-gateway",
        "--memory", cfg.memory, "--cpus", cfg.cpus, "--pids-limit", cfg.pids_limit,
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        *(["--read-only"] if cfg.read_only else []),
        *[f for d in cfg.tmpfs for f in ("--tmpfs", f"{d}:rw,size={cfg.tmpfs_size},mode=1777")],
        # the deploy dir only — NOT the log dir (see _open_log)
        "-v", f"{working_dir}:{working_dir}", "-w", working_dir,
    ]
    if cfg.runtime:
        args += ["--runtime", cfg.runtime]
    user = ci_sandbox.default_user(cfg)
    if user:
        args += ["--user", user]
    for k, v in sorted(env.items()):
        args += ["-e", f"{k}={v}"]
    # output goes to `docker logs` (fetched by the host on failure), never to a host path
    args += [cfg.image, *app_start_argv(stack, port)]
    return args


def _no_such_container(res) -> bool:
    return "no such" in ((res.stderr or "") + (res.stdout or "")).lower()


async def _container_state(name: str) -> str:
    """`running` | `stopped` | `absent` | `unknown`. ⚠️ A docker error (daemon down, a 30s
    inspect timeout) is `unknown`, NOT gone: treating it as gone deleted the row and the
    directory under a container that was still serving."""
    from sdk_executor.container import ContainerConfig, docker_exec

    res = await docker_exec([*ContainerConfig.from_env().docker_argv, "inspect", "-f", "{{.State.Running}}", name],
                            timeout=30)
    if res.exit_code == 0:
        return "running" if res.stdout.strip() == "true" else "stopped"
    return "absent" if _no_such_container(res) else "unknown"


async def _container_running(name: str) -> bool:
    return await _container_state(name) == "running"


async def _remove_container(name: str, project_id: int) -> Optional[bool]:
    """`docker rm -f` — only a container that carries this project's deploy label.
    True = removed or already gone; False = not ours (left alone); None = docker error
    (the caller must keep its row)."""
    from sdk_executor.container import ContainerConfig, docker_exec

    argv = ContainerConfig.from_env().docker_argv
    res = await docker_exec([*argv, "inspect", "-f", f'{{{{index .Config.Labels "{DEPLOY_LABEL}.project"}}}}', name],
                            timeout=30)
    if res.exit_code != 0:
        return True if _no_such_container(res) else None
    if res.stdout.strip() != str(project_id):
        logger.warning(f"[LocalDeploy] container {name} is not project {project_id}'s deployment — not removing it")
        return False
    res = await docker_exec([*argv, "rm", "-f", name], timeout=60)
    if res.exit_code == 0 or _no_such_container(res):
        return True
    return None


async def _append_container_logs(name: str, log_file: Path) -> None:
    """The app's own output, fetched by the host — the app never gets a path to write into."""
    from sdk_executor.container import ContainerConfig, docker_exec

    res = await docker_exec([*ContainerConfig.from_env().docker_argv, "logs", "--tail", "300", name], timeout=30)
    try:
        with _open_log(log_file, "a") as fh:
            fh.write(f"\n===== app container {name} =====\n{res.stdout}\n{res.stderr}\n")
    except OSError as e:
        logger.warning(f"[LocalDeploy] could not write {log_file}: {e}")


def _open_log(path: Path, mode: str):
    """Open a deploy log without following a symlink. The log directory used to be mounted
    into the app container, which let model-written code turn `project_<n>.log` into a link to
    any file the factory user can write (review repro: the host then appended npm output to
    it). It is no longer mounted; this is the second line."""
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | (os.O_APPEND if "a" in mode else os.O_TRUNC)
    fd = os.open(str(path), flags, 0o644)
    return os.fdopen(fd, mode, encoding="utf-8")


_SHA_RE = re.compile(r"[0-9a-f]{40}")


async def _checkout_head(working_dir: str) -> Optional[str]:
    """The commit checked out in a deployment directory, or None."""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            # --verify ^{commit}: the app container can write this .git — a HEAD naming no real
            # commit is refused (review). It can still point at another real commit; this path is
            # only taken when the deploy record holds no SHA.
            *_resolve_cmd(["git", "rev-parse", "--verify", "--quiet", "HEAD^{commit}"]), cwd=working_dir,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        sha = out.decode(errors="replace").strip()
        return sha if proc.returncode == 0 and _SHA_RE.fullmatch(sha) else None
    except Exception:  # noqa: BLE001 - unknown stays unknown (the caller keeps the recorded value)
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
        return None


async def _row_alive(row: dict) -> bool:
    if row.get("container"):
        return await _container_running(row["container"])
    return _group_alive(row.get("pid"))


class _HostApp:
    """A deployment running as a process group on this host."""

    def __init__(self, svc, process):
        self._svc, self.process, self.pid = svc, process, process.pid

    async def alive(self) -> bool:
        return _group_alive(self.pid)

    async def kill(self) -> None:
        self._svc._kill_process(self.process)

    def matches(self, row: dict) -> bool:
        return not row.get("container") and row.get("pid") == self.pid


class _ContainerApp:
    """A deployment running as a container."""

    def __init__(self, name: str, project_id: int):
        self.name, self.project_id, self.pid = name, project_id, None

    async def alive(self) -> bool:
        return await _container_running(self.name)

    async def kill(self) -> None:
        await _remove_container(self.name, self.project_id)

    def matches(self, row: dict) -> bool:
        return row.get("container") == self.name


async def _platform_env(project_id: int, port: int) -> Dict[str, str]:
    """The platform's variables for a local app (local_app_db.app_env). Never raises: an app
    without them is what local mode had before."""
    try:
        from app.models.project import Project
        from app.services import local_app_db

        async with async_session_maker() as db:
            source = (await db.execute(select(Project.db_source_project_id)
                                       .where(Project.id == project_id))).scalar_one_or_none()
        return await local_app_db.app_env(project_id, port, db_source_project_id=source)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[LocalDeploy] platform env for project {project_id} unavailable: {e}")
        return {}


def _in_progress(row: Optional[dict]) -> Optional[str]:
    """A reason string when `row` is a deploy still in progress (fresh `starting`)."""
    if row and row.get("status") == "starting" and (row.get("age") or 0) <= STARTING_STALE_SECONDS:
        return (f"a deploy of project {row['project_id']} is in progress "
                f"(by {row.get('owner')} on {row.get('host')}, {int(row.get('age') or 0)}s)")
    return None


def _process_cwd(pid: int) -> Optional[str]:
    """The process's working directory, or None — /proc on Linux, lsof elsewhere."""
    try:
        if sys.platform.startswith("linux"):
            return os.readlink(f"/proc/{pid}/cwd")
        out = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                             capture_output=True, text=True, timeout=10).stdout
        for line in out.splitlines():
            if line.startswith("n"):
                return line[1:]
    except Exception:  # noqa: BLE001
        return None
    return None


def _row_dict(r) -> dict:
    d = {c.name: getattr(r, c.name) for c in r.__table__.columns}
    if d.get("started_at"):
        d["age"] = (datetime.now() - d["started_at"]).total_seconds()
    return d


def lifecycle_lock_name(project_id: int) -> str:
    return f"factory_project_lifecycle_{int(project_id)}"


@asynccontextmanager
async def project_lifecycle_lock(project_id: int):
    """One deploy OR one delete of a project at a time, across every instance on the factory
    DB (MySQL `GET_LOCK` on its own connection — the session's would be returned to the pool on
    commit, see ticket_claim.claim_lock). Never waits: yields False when someone else holds it.

    🔴 Fails CLOSED, unlike claim_lock (which yields True and leans on an in-process lock): there
    is no second lock behind this one, so "could not lock" passing as "locked" silently brought
    back the race it exists for — reproduced with an exhausted pool (review)."""
    async with advisory_lock(lifecycle_lock_name(project_id)) as held:
        yield held


@asynccontextmanager
async def advisory_lock(name: str):
    """A MySQL `GET_LOCK` on its own connection, never waiting, failing CLOSED (see
    project_lifecycle_lock). Also flutter_host_ci.flutter_cache_lock."""
    from sqlalchemy import text

    engine = async_session_maker.kw.get("bind")
    conn, held = None, False
    try:
        conn = await engine.connect()
        held = bool((await conn.execute(text("SELECT GET_LOCK(:n, 0)"), {"n": name})).scalar())
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[LocalDeploy] lock {name} unavailable ({e}) — treating as held elsewhere")
    try:
        yield held
    finally:
        if conn is not None:
            try:
                if held:
                    await conn.execute(text("SELECT RELEASE_LOCK(:n)"), {"n": name})
            except Exception as e:  # noqa: BLE001
                # never hand a connection that may still hold the lock back to the pool
                logger.warning(f"[LocalDeploy] releasing {name} failed ({e}) — dropping the connection")
                await conn.invalidate()
            finally:
                await conn.close()


async def _project_exists(project_id: int) -> bool:
    from app.models import Project

    async with async_session_maker() as db:
        return (await db.execute(select(Project.id).where(Project.id == project_id))).first() is not None


class LocalDeployService:
    """Manages locally deployed project processes — as HOST services, tracked in the DB.

    ## Why a table (2026-10-03)

    The state used to be `self._running`, a dict in the memory of whichever factory process
    ran the deploy. That held while one process ran on a host. With several (the role split,
    CI claims, the autoscaler) it broke four ways:

    - **Ports collided**: each process picked "the first port not in MY dict", so two
      workers both chose 4000; the second `next start` failed with EADDRINUSE, and its health
      check on `localhost:4000` reached the FIRST app and reported success.
    - **Stop/redeploy reached nothing**: a redeploy on another worker found no entry, left
      the old app running and re-cloned its directory underneath it; the UI's stop button
      goes to :8888, a process that never deployed anything.
    - **A worker leaving took its apps along** (shutdown `stop_all`) — or, when killed,
      left orphans nobody tracked (measured: two `next-server` orphans from earlier test
      runs on 4000/4001).
    - So the autoscaler could not drain a worker that had ever deployed.

    Now the row is the truth: (host, port) is UNIQUE, so inserting the row reserves the
    port across every process on the host; any instance on the host can stop or replace a
    deployment by its row; the app runs in its own session (pgid == its pid) and outlives the
    instance that started it. No instance stops the apps at shutdown (2026-10-08): a factory
    restart — including the automatic one after a merged factory PR (factory_apply.py) — leaves
    them serving, and the next startup's `reconcile()` drops the rows of apps that did not survive.

    ## One deploy per project at a time

    A row that is `starting` belongs to a deploy still cloning / building / health-checking
    somewhere. Nobody stops it and nobody deploys over it: the first version of this table did,
    and a second deploy of the same project deleted the in-flight one's row and `rmtree`d its
    directory under its build (seen in the live run, reproduced by review). Every write a deploy
    makes to its row is keyed by its own `token`, so a deploy that lost its row cannot overwrite
    or delete another one's. A `starting` row older than `STARTING_STALE_SECONDS` is a deploy
    that died and may be replaced.

    ⚠️ A kill goes by the recorded process GROUP, and only after checking that some process of
    that group still runs in the deployment's directory — a pid recorded hours ago may belong
    to anything now, and the group leader (`npx`, a `start.sh`) may have exited while the real
    server keeps serving.
    """

    def __init__(self):
        # this process's own handles (precise kill, exit-code check); the authoritative
        # state is the `local_deployments` table
        self._running: Dict[int, dict] = {}
        self.host = _host_id()

    # ---------------------------------------------------------------- public API ----

    async def deploy(self, project_id: int, *args, **kwargs) -> dict:
        """`_deploy` under the project's lifecycle lock (`project_lifecycle_lock`), and only
        while the project still exists. A delete holds the same lock: before it, a deploy
        that started right after the delete's "is anything deployed?" check brought the app
        — and its DB — back for a project that no longer existed (review)."""
        async with project_lifecycle_lock(project_id) as held:
            if not held:
                return {"success": False, "error": "a deploy or delete of this project is in progress"}
            if not await _project_exists(project_id):
                logger.warning(f"[LocalDeploy] project {project_id} no longer exists — not deploying")
                return {"success": False, "error": "project deleted"}
            return await self._deploy(project_id, *args, **kwargs)

    async def _deploy(
        self,
        project_id: int,
        project_name: str,
        project_type: str,
        repo_url: str,
        commit_hash: str,
        branch: Optional[str] = None,
        ticket_id: Optional[int] = None,
        env_vars: Optional[Dict[str, str]] = None,
        stack: Optional[str] = None,
    ) -> dict:
        """Deploy a project locally. `stack` (app/core/stacks.py) picks how it builds and starts.

        1. Refuse if a deploy of this project is in progress anywhere
        2. Stop its running deployment — whichever instance on this host made it
        3. Reserve a port (row insert; (host, port) unique, project_id the primary key)
        4. Clone, install, start (record the pid at once), health-check
        5. Mark running; record the Deployment

        Returns: {"success": bool, "deploy_url": str, "port": int, "error": str}
        """
        logger.info(f"[LocalDeploy] Starting deploy for project {project_id} ({project_name})")

        busy = _in_progress(await self._get_row(project_id))
        if busy:
            return {"success": False, "error": busy}
        commit_hash = await self._resolve_commit(repo_url, commit_hash, branch)
        await self.stop(project_id)

        deploy_dir = DEPLOY_DIR / f"project_{project_id}"
        port, token, err = await self._reserve_port(project_id, project_name, str(deploy_dir))
        if not port:
            return {"success": False, "error": err or "No available ports"}

        log_file = DEPLOY_DIR / "logs" / f"project_{project_id}.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)

        try:
            # this attempt's identity on a (project, commit) record that later attempts reuse: a stale
            # attempt waking up must not overwrite a newer one's result (review)
            attempt_at = datetime.now().replace(microsecond=0)
            deployment_id = await self._create_deployment_record(
                attempt_at=attempt_at,
                ticket_id=ticket_id,
                project_id=project_id,
                commit_hash=commit_hash,
                status="RUNNING",
                payload={"port": port, "project_type": project_type, "mode": "local"},
            )
        except Exception as e:
            # the port is reserved by now — give it back, or the row sits `starting` until
            # the stale sweep (measured: a duplicate (project, commit) record left one behind)
            await self._delete_row(project_id, token)
            logger.error(f"[LocalDeploy] Deploy record failed for project {project_id}: {e}")
            return {"success": False, "error": f"deployment record: {e}"}

        app = None
        try:
            # the platform's variables (DB_*, DB_NAME, JWT/NextAuth, SOURCE_DB_* …) — what Coolify's
            # set_db_env injects for dev. Same precedence as Coolify: platform first, then the
            # project's own variables (a project-set NEXTAUTH_URL is respected there too)
            env_vars = {**await _platform_env(project_id, port), **(env_vars or {})}
            await self._clone_repo(repo_url, commit_hash, str(deploy_dir), branch)
            backend, why = await resolve_deploy_backend(project_type, stack=stack)
            logger.info(f"[LocalDeploy] project {project_id}: backend {backend} ({why})")
            if backend == "container":
                # model-written code: install / build / run in the runner image — the app never
                # sees the factory's environment or filesystem (see _app_container_args)
                app = await self._container_up(project_id, token, str(deploy_dir), port, log_file, env_vars,
                                               stack=stack)
                await self._update_row(project_id, token, container=app.name)
            else:
                await self._install_deps(project_type, str(deploy_dir), env_vars, stack=stack)
                process = await self._start_process(
                    project_type, str(deploy_dir), port, log_file, env_vars, stack=stack
                )
                app = _HostApp(self, process)
                # recorded before the health check (up to 2 min): the process is killable by
                # its row from the moment it exists
                await self._update_row(project_id, token, pid=process.pid)

            deploy_url = f"http://localhost:{port}"
            healthy = await self._health_check(health_url(deploy_url, stack))
            # A health check only proves that SOMETHING answers on the port — our app must
            # still be the one alive (EADDRINUSE + an old app answering = failure).
            if healthy and not await app.alive():
                healthy = False
                logger.warning(f"[LocalDeploy] {deploy_url} answered but our app is gone "
                               f"— something else holds the port")

            if not healthy:
                if isinstance(app, _ContainerApp):
                    await _append_container_logs(app.name, log_file)
                await app.kill()
                await self._delete_row(project_id, token)
                await self._update_deployment_record(
                    deployment_id, attempt_at=attempt_at, status="FAILED",
                    error_message="Health check failed after startup",
                    log_path=str(log_file),
                )
                return {"success": False, "error": "Health check failed", "port": port}

            if not await self._update_row(project_id, token, status="running", deployment_id=deployment_id):
                # our row was replaced (stale sweep) — do not leave an untracked app behind
                await app.kill()
                await self._update_deployment_record(deployment_id, attempt_at=attempt_at, status="FAILED",
                                                     error_message="deployment row lost", log_path=str(log_file))
                return {"success": False, "error": "deployment row lost", "port": port}
            self._running[project_id] = {
                "app": app,
                "port": port,
                "working_dir": str(deploy_dir),
                "deployment_id": deployment_id,
                "project_name": project_name,
                "started_at": datetime.now().isoformat(),
            }

            await self._update_deployment_record(
                deployment_id, attempt_at=attempt_at, status="SUCCEEDED",
                deploy_url=deploy_url, log_path=str(log_file),
            )

            logger.info(f"[LocalDeploy] Project {project_id} deployed at {deploy_url}")
            return {"success": True, "deploy_url": deploy_url, "port": port}

        except Exception as e:
            logger.error(f"[LocalDeploy] Deploy failed for project {project_id}: {e}")
            if app is not None:
                await app.kill()
            await self._delete_row(project_id, token)
            await self._update_deployment_record(
                deployment_id, attempt_at=attempt_at, status="FAILED",
                error_message=str(e), log_path=str(log_file),
            )
            return {"success": False, "error": str(e)}

    async def stop(self, project_id: int) -> bool:
        """Stop a project's local deployment, whichever instance on this host started it.
        A deploy still in progress is left alone (returns False)."""
        row = await self._get_row(project_id)
        if row and row["host"] != self.host:
            logger.warning(f"[LocalDeploy] Project {project_id} is deployed on {row['host']}, "
                           f"not on this host ({self.host}) — cannot stop it from here")
            return False
        busy = _in_progress(row)
        if busy:
            logger.warning(f"[LocalDeploy] Not stopping project {project_id}: {busy}")
            return False

        info = self._running.pop(project_id, None)
        if info and row and (row.get("pid") or row.get("container")) and not info["app"].matches(row):
            # another instance replaced this deployment since we started it: our handle is
            # stale (its app is already gone) and the row's app is the live one
            info = None
        if not info and not row:
            return False

        if info:
            await info["app"].kill()
        elif row.get("container"):
            if await _remove_container(row["container"], project_id) is None:
                logger.warning(f"[LocalDeploy] docker error removing {row['container']} — keeping the row "
                               f"of project {project_id} (its app may still be serving)")
                return False
        elif row.get("pid"):
            await self._kill_recorded(row["pid"], row["working_dir"])

        working_dir = (info or {}).get("working_dir") or (row or {}).get("working_dir")
        port = (info or {}).get("port") or (row or {}).get("port")
        await self._delete_row(project_id)
        if working_dir and Path(working_dir).exists():
            shutil.rmtree(str(working_dir), ignore_errors=True)

        logger.info(f"[LocalDeploy] Stopped project {project_id} (port {port})")
        return True

    async def stop_all(self):
        """Stop every local deployment on THIS host (not only this process's). Deploys still
        in progress are skipped — their worker finishes or the stale sweep takes them."""
        project_ids = set(self._running) | {r["project_id"] for r in await self._host_rows()}
        stopped = 0
        for pid in sorted(project_ids):
            stopped += bool(await self.stop(pid))
        logger.info(f"[LocalDeploy] Stopped all deployments ({stopped} services)")

    async def get_running_services(self) -> list:
        """Local deployments on this host, from the table (any instance's)."""
        services = []
        for r in await self._host_rows():
            services.append({
                "project_id": r["project_id"],
                "project_name": r.get("project_name") or "",
                "port": r["port"],
                "deploy_url": f"http://localhost:{r['port']}",
                "alive": r["status"] == "running" and await _row_alive(r),
                "backend": "container" if r.get("container") else "host",
                "status": r["status"],
                "owner": r.get("owner"),
                "started_at": str(r.get("started_at") or ""),
            })
        return services

    async def serving_apps(self) -> Dict[int, dict]:
        """{project_id: {"url", "commit", "deployment_id", "started_at"}} for apps on this host
        that are up and serving — the browser test's local-mode targets. `commit` is the one the
        deploy record says it started (`deployments.commit_hash`; the clone's own HEAD when that
        record is not a SHA), so a caller can refuse to test a stale build. `started_at` identifies THIS deploy: a redeploy of the same commit reuses
        the (project, commit) deployment record, so `deployment_id` alone does not change."""
        rows = [r for r in await self._host_rows() if r["status"] == "running" and r.get("deployment_id")]
        alive = [r for r in rows if await _row_alive(r)]
        if not alive:
            return {}
        async with async_session_maker() as db:
            commits = dict((await db.execute(
                select(Deployment.id, Deployment.commit_hash)
                .where(Deployment.id.in_([r["deployment_id"] for r in alive]))
            )).all())
        commit_of = {}
        for r in alive:
            commit = (commits.get(r["deployment_id"]) or "").strip()
            if not _SHA_RE.fullmatch(commit):
                # `_resolve_commit` records "HEAD" when ls-remote failed; the browser test would
                # then never see the deploy as current. What actually runs is the clone's HEAD.
                commit = await _checkout_head(r["working_dir"]) or commit
            commit_of[r["project_id"]] = commit
        return {r["project_id"]: {"url": f"http://localhost:{r['port']}",
                                  "commit": commit_of[r["project_id"]],
                                  "deployment_id": r["deployment_id"],
                                  "started_at": str(r.get("started_at") or "")}
                for r in alive}

    async def reconcile(self) -> int:
        """Startup (host owner): drop rows whose process is gone — a crash, a reboot, a kill,
        or a pid since reused by something that does not run in the deployment's directory.
        A row still `starting` long after its deploy began is a deploy that died mid-way."""
        removed = 0
        for r in await self._host_rows():
            if r["status"] == "running" and r.get("container"):
                # only a container docker says is stopped/absent — never on a docker error
                gone = await _container_state(r["container"]) in ("stopped", "absent")
            elif r["status"] == "running":
                gone = not _group_alive(r.get("pid")) or not await asyncio.to_thread(
                    _group_in_dir, r["pid"], r["working_dir"])
            else:
                gone = (r.get("age") or 0) > STARTING_STALE_SECONDS
            if gone:
                if r.get("container"):
                    await _remove_container(r["container"], r["project_id"])
                await self._delete_row(r["project_id"])
                removed += 1
        if removed:
            logger.info(f"[LocalDeploy] Reconciled {removed} dead local deployment row(s)")
        return removed

    def hosted_count(self) -> int:
        """Deployments this process started (heartbeat metric; they no longer pin it)."""
        return len(self._running)

    # ---------------------------------------------------------------- the table ----

    async def _reserve_port(self, project_id: int, project_name: str, working_dir: str) -> tuple:
        """`(port, token, error)`. Insert this project's row on the first port that is free
        on the host AND not reserved by another instance. The unique (host, port) key makes
        the reservation atomic across processes; the bind check catches anything outside the
        table. A conflict on the PROJECT (primary key) is not a busy port — it is another
        deploy of this project that got there first."""
        from sqlalchemy.exc import IntegrityError

        from app.services.ticket_claim import worker_id

        token = uuid.uuid4().hex
        for port in range(BASE_PORT, MAX_PORT + 1):
            if not _port_bindable(port):
                continue
            try:
                async with async_session_maker() as db:
                    # timestamps from THIS clock: `reconcile` ages rows with datetime.now(), and a
                    # DB default would be the server's zone (RDS = UTC vs TZ=Asia/Seoul here) —
                    # a fresh `starting` row would look 9 hours old and be reaped mid-deploy
                    now = datetime.now()
                    db.add(LocalDeployment(project_id=project_id, host=self.host, port=port, pid=None,
                                           status="starting", token=token, working_dir=working_dir,
                                           project_name=project_name, owner=worker_id(),
                                           started_at=now, updated_at=now))
                    await db.commit()
                return port, token, None
            except IntegrityError:
                row = await self._get_row(project_id)
                if row:
                    return None, None, (_in_progress(row) or
                                        f"project {project_id} already has a deployment on {row['host']}")
                continue          # another instance reserved this port a moment ago — next port
        return None, None, "No available ports"

    async def _update_row(self, project_id: int, token: str, **values) -> bool:
        """Write to OUR row only (token) — a deploy that lost its row must not touch another's."""
        async with async_session_maker() as db:
            res = await db.execute(update(LocalDeployment)
                                   .where(LocalDeployment.project_id == project_id, LocalDeployment.token == token)
                                   .values(updated_at=datetime.now(), **values))
            await db.commit()
            return bool(res.rowcount)

    async def _delete_row(self, project_id: int, token: Optional[str] = None) -> None:
        try:
            async with async_session_maker() as db:
                q = delete(LocalDeployment).where(LocalDeployment.project_id == project_id)
                if token is not None:
                    q = q.where(LocalDeployment.token == token)
                await db.execute(q)
                await db.commit()
        except Exception as e:  # noqa: BLE001 — a stale row is reconciled at the next startup
            logger.warning(f"[LocalDeploy] could not delete the row of project {project_id}: {e}")

    async def _get_row(self, project_id: int) -> Optional[dict]:
        async with async_session_maker() as db:
            r = (await db.execute(select(LocalDeployment).where(LocalDeployment.project_id == project_id))).scalar_one_or_none()
            return _row_dict(r) if r else None

    async def _host_rows(self) -> list:
        async with async_session_maker() as db:
            rows = (await db.execute(select(LocalDeployment).where(LocalDeployment.host == self.host))).scalars().all()
            return [_row_dict(r) for r in rows]

    async def _kill_recorded(self, pgid: int, working_dir: str) -> bool:
        """Kill a deployment another instance started — only if some process of its group
        still runs in the deployment's directory (pid reuse)."""
        if not await asyncio.to_thread(_group_in_dir, pgid, working_dir):
            logger.warning(f"[LocalDeploy] process group {pgid} does not run in {working_dir} "
                           f"— not killing it")
            return False
        try:
            os.killpg(pgid, signal.SIGTERM)
            return True
        except (ProcessLookupError, OSError):
            return False

    # ========== Internal Methods ==========

    async def _clone_repo(self, repo_url: str, commit_hash: str, dest: str, branch: Optional[str] = None):
        """Clone repository and checkout specific branch/commit."""
        dest_path = Path(dest)
        if dest_path.exists():
            if IS_WINDOWS:
                # Windows: use rmdir /s /q which handles locked .git files better
                import subprocess
                subprocess.run(
                    ["cmd", "/c", "rmdir", "/s", "/q", str(dest_path)],
                    capture_output=True, timeout=30
                )
            else:
                shutil.rmtree(str(dest_path), ignore_errors=True)
            # If still exists, wait and retry once
            if dest_path.exists():
                import time
                time.sleep(1)
                shutil.rmtree(str(dest_path), ignore_errors=True)
        dest_path.parent.mkdir(parents=True, exist_ok=True)

        # Clone with branch if specified
        clone_args = ["git", "clone", "--depth", "50"]
        if branch:
            clone_args += ["--branch", branch]
        clone_args += [repo_url, dest]
        clone_cmd = _resolve_cmd(clone_args)
        proc = await asyncio.create_subprocess_exec(
            *clone_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
        if proc.returncode != 0:
            raise RuntimeError(f"git clone failed: {stderr.decode(errors='replace')}")

        # Checkout commit if specific hash given
        if commit_hash and commit_hash != "HEAD":
            checkout_cmd = _resolve_cmd(["git", "checkout", commit_hash])
            proc = await asyncio.create_subprocess_exec(
                *checkout_cmd,
                cwd=dest,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.wait_for(proc.communicate(), timeout=30)

    async def _install_deps(self, project_type: str, working_dir: str, env_vars: Optional[dict] = None,
                            stack: Optional[str] = None):
        """Install project dependencies."""
        env = self._build_env(env_vars)

        if _is_py_stack(stack):
            # the project's OWN virtualenv in the deploy dir — never the host pip, which on a
            # factory host is the factory's venv (a model-written requirements.txt would install
            # into it). Host deploy: the runner image has no python (project-stacks.md).
            from app.core.stacks import base_python
            cmd = ["bash", "-c", f'"{base_python()}" -m venv .venv && .venv/bin/pip install -q -r requirements.txt']
        elif project_type == "api":
            # Detect Python or Node
            if Path(working_dir, "requirements.txt").exists():
                cmd = ["pip", "install", "-r", "requirements.txt"]
            elif Path(working_dir, "package.json").exists():
                cmd = ["npm", "install"]
            else:
                return
        elif project_type == "web":
            cmd = ["npm", "install"]
        else:
            return

        cmd = _resolve_cmd(cmd)
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=working_dir, env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=INSTALL_TIMEOUT)
        if proc.returncode != 0:
            raise RuntimeError(f"Install failed: {stderr.decode(errors='replace')[:500]}")

    async def _start_process(
        self, project_type: str, working_dir: str,
        port: int, log_file: Path, env_vars: Optional[dict] = None, stack: Optional[str] = None,
    ):
        """Start the project process."""
        env = self._build_env(env_vars)
        env["PORT"] = str(port)

        log_handle = _open_log(log_file, "w")

        if _is_py_stack(stack):
            # Python API: the template's start.sh runs uvicorn with the project venv's python
            env["PYTHON"] = str(Path(working_dir) / ".venv" / "bin" / "python")
            process = await asyncio.create_subprocess_exec(
                *_resolve_cmd(["bash", "start.sh"]), cwd=working_dir, env=env,
                stdout=log_handle, stderr=log_handle,
                **({"start_new_session": True} if not IS_WINDOWS else {}),
            )

        elif _is_ts_stack(stack):
            # TypeScript SPA + API / API only: build at the root (api tsc + web vite), then the
            # template's `npm start` — one process, PORT from the environment
            build_proc = await asyncio.create_subprocess_exec(
                *_resolve_cmd(["npm", "run", "build"]), cwd=working_dir, env=env,
                stdout=log_handle, stderr=log_handle,
            )
            await asyncio.wait_for(build_proc.communicate(), timeout=INSTALL_TIMEOUT)
            if build_proc.returncode != 0:
                log_handle.close()
                raise RuntimeError("npm run build failed")
            process = await asyncio.create_subprocess_exec(
                *_resolve_cmd(app_start_argv(stack, port)), cwd=working_dir, env=env,
                stdout=log_handle, stderr=log_handle,
                **({"start_new_session": True} if not IS_WINDOWS else {}),
            )

        elif project_type == "web":
            # Next.js: build then start
            build_cmd = _resolve_cmd(["npm", "run", "build"])
            build_proc = await asyncio.create_subprocess_exec(
                *build_cmd,
                cwd=working_dir, env=env,
                stdout=log_handle, stderr=log_handle,
            )
            await asyncio.wait_for(build_proc.communicate(), timeout=INSTALL_TIMEOUT)
            if build_proc.returncode != 0:
                log_handle.close()
                raise RuntimeError("npm run build failed")

            start_cmd = _resolve_cmd(["npx", "next", "start", "-p", str(port)])
            process = await asyncio.create_subprocess_exec(
                *start_cmd,
                cwd=working_dir, env=env,
                stdout=log_handle, stderr=log_handle,
                **({"start_new_session": True} if not IS_WINDOWS else {}),
            )

        elif project_type == "api":
            if Path(working_dir, "start.sh").exists():
                env["PORT"] = str(port)
                start_cmd = _resolve_cmd(["bash", "start.sh"])
                process = await asyncio.create_subprocess_exec(
                    *start_cmd,
                    cwd=working_dir, env=env,
                    stdout=log_handle, stderr=log_handle,
                    **({"start_new_session": True} if not IS_WINDOWS else {}),
                )
            elif Path(working_dir, "requirements.txt").exists():
                # Python FastAPI
                start_cmd = _resolve_cmd(["uvicorn", "main:app", "--host", "0.0.0.0", "--port", str(port)])
                process = await asyncio.create_subprocess_exec(
                    *start_cmd,
                    cwd=working_dir, env=env,
                    stdout=log_handle, stderr=log_handle,
                    **({"start_new_session": True} if not IS_WINDOWS else {}),
                )
            elif Path(working_dir, "package.json").exists():
                # Node API
                start_cmd = _resolve_cmd(["npm", "start"])
                process = await asyncio.create_subprocess_exec(
                    *start_cmd,
                    cwd=working_dir, env=env,
                    stdout=log_handle, stderr=log_handle,
                    **({"start_new_session": True} if not IS_WINDOWS else {}),
                )
            else:
                log_handle.close()
                raise RuntimeError("Cannot determine how to start API project")
        else:
            log_handle.close()
            raise RuntimeError(f"Unsupported project type for local deploy: {project_type}")

        # Give process a moment to start
        await asyncio.sleep(3)

        if process.returncode is not None:
            log_handle.close()
            raise RuntimeError(f"Process exited immediately with code {process.returncode}")

        return process

    async def _health_check(self, url: str) -> bool:
        """Wait for service to become healthy."""
        import httpx

        deadline = asyncio.get_event_loop().time() + HEALTH_CHECK_TIMEOUT
        last = "no answer"
        while asyncio.get_event_loop().time() < deadline:
            try:
                async with httpx.AsyncClient(timeout=5) as client:
                    resp = await client.get(url)
                    if resp.status_code < 500:
                        logger.info(f"[LocalDeploy] Health check passed: {url} (status={resp.status_code})")
                        return True
                    last = f"{resp.status_code} {resp.text[:300]!r}"
            except Exception as e:  # noqa: BLE001 — not up yet
                last = f"{type(e).__name__}"
            await asyncio.sleep(HEALTH_CHECK_INTERVAL)

        # the last answer says why — on the TS stacks' /api/health a 500 carries the DB error
        # (`DB_NAME` missing, access denied, a DDL that fails on re-run)
        logger.warning(f"[LocalDeploy] Health check failed after {HEALTH_CHECK_TIMEOUT}s: {url} — last: {last}")
        return False

    def _kill_process(self, process):
        """Kill a subprocess and all its children."""
        try:
            if process.returncode is None:
                if os.name == "nt":
                    # taskkill /T kills the entire process tree on Windows
                    import subprocess
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                        capture_output=True, timeout=10
                    )
                else:
                    os.killpg(process.pid, signal.SIGTERM)
            elif os.name != "nt":
                # the leader exited, but its session may live on (a `start.sh` that
                # backgrounds the server): start_new_session made pgid == its pid
                os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, OSError):
            pass

    def _build_env(self, extra_vars: Optional[dict] = None) -> dict:
        """Environment for the deployed app on the HOST backend: an allowlist of the factory's
        environment (what npm/node need to run) + the project's own variables.

        ⚠️ It used to be `os.environ.copy()` — the app (model-written code) got every secret
        the factory holds: Google OAuth secret, session secret, the RAG DB password, the
        factory DB credentials. The host backend still has no filesystem isolation; this
        removes the secrets from its environment. The container backend is the isolation."""
        return {**host_env_allowlisted(os.environ), **(extra_vars or {})}

    # ---------------------------------------------------------------- container backend ----

    async def _container_up(self, project_id: int, token: str, working_dir: str, port: int,
                            log_file: Path, env_vars: Optional[dict],
                            stack: Optional[str] = None) -> "_ContainerApp":
        """Install (deps network) → build (no network) → run (detached, published port) — all
        in the runner image, the app with only the project's variables."""
        from app.services import ci_sandbox

        _open_log(log_file, "w").close()          # this deploy's log starts empty

        def _log(label: str, res) -> None:
            with _open_log(log_file, "a") as fh:
                fh.write(f"\n===== {label} (rc={res.returncode}) =====\n{res.stdout}\n{res.stderr}\n")

        cmd = ["npm", "ci"] if (Path(working_dir) / "package-lock.json").exists() else ["npm", "install"]
        res = await ci_sandbox.run([*cmd, "--no-audit", "--no-fund"], cwd=working_dir, timeout_seconds=INSTALL_TIMEOUT,
                                   env={"CI": "1"}, network=ci_sandbox.DEPS_NETWORK)
        _log("install", res)
        if res.returncode != 0:
            raise RuntimeError(f"Install failed in the container (rc={res.returncode})")
        res = await ci_sandbox.run(["npm", "run", "build"], cwd=working_dir, timeout_seconds=INSTALL_TIMEOUT,
                                   env={}, network="none", pass_env=_app_container_env(env_vars, port))
        _log("build", res)
        if res.returncode != 0:
            raise RuntimeError("npm run build failed (container)")

        name = f"factory-deploy-p{project_id}-{token[:8]}"
        argv = _app_container_args(name=name, project_id=project_id, working_dir=working_dir, port=port,
                                   env=_app_container_env(env_vars, port), stack=stack)
        from sdk_executor.container import docker_exec

        res = await docker_exec(argv, timeout=120)
        app = _ContainerApp(name, project_id)
        if res.exit_code != 0:
            # a failed `docker run -d` can leave a Created container (port already allocated),
            # and a client timeout a RUNNING one — nothing would ever track either
            await app.kill()
            raise RuntimeError(f"container start failed: {(res.stderr or res.stdout).strip()[:300]}")
        await asyncio.sleep(3)
        if await _container_state(name) != "running":
            await _append_container_logs(name, log_file)
            await app.kill()
            raise RuntimeError("app container exited right after starting (see the deploy log)")
        return app

    # ========== Database Operations ==========

    async def _create_deployment_record(
        self, ticket_id, project_id, commit_hash, status, payload=None, attempt_at: Optional[datetime] = None,
    ) -> int:
        """The Deployment record for this attempt — a NEW row, or the existing row of the same
        (project, commit) reset for this attempt.

        ⚠️ Some databases carry a UNIQUE (project_id, commit_hash) index that is in neither the
        model nor the history (the local one does: `uniq_deployments_project_commit`). There an
        insert for a commit deployed before is IntegrityError 1062 — and redeploying the same
        commit is ordinary: a CI request re-run, a manual redeploy, and every manual deploy with
        the default `HEAD` after the first. All of those failed with "deployment record:
        Duplicate entry" (measured repeatedly). Reusing the row works with or without the index;
        a concurrent insert that loses the race is retried as an update."""
        from sqlalchemy.exc import IntegrityError

        now = attempt_at or datetime.now().replace(microsecond=0)
        # one row per (project, commit): id and created_at stay those of the first attempt;
        # queued_at / started_at say when THIS attempt began
        values = dict(ticket_id=ticket_id, status=status, payload=payload, queued_at=now, started_at=now,
                      finished_at=None, error_message=None, deploy_url=None)
        last_error: Optional[Exception] = None
        for _ in range(2):
            async with async_session_maker() as db:
                existing = (await db.execute(
                    select(Deployment).where(Deployment.project_id == project_id,
                                             Deployment.commit_hash == commit_hash)
                    .order_by(Deployment.id.desc()).limit(1)
                )).scalar_one_or_none()
                if existing is not None:
                    for k, v in values.items():
                        setattr(existing, k, v)
                    await db.commit()
                    return existing.id
                deployment = Deployment(project_id=project_id, commit_hash=commit_hash, **values)
                db.add(deployment)
                try:
                    await db.commit()
                except IntegrityError as e:
                    await db.rollback()
                    last_error = e
                    continue            # another instance recorded this commit a moment ago
                await db.refresh(deployment)
                return deployment.id
        # not a race (the row still is not there): the real cause, not a generic message
        raise last_error

    async def _resolve_commit(self, repo_url: str, commit_hash: str, branch: Optional[str]) -> str:
        """`HEAD` (the manual API's default) → the branch tip's actual SHA, so the record says
        what was deployed. Anything that is not HEAD is returned as is; on any failure, HEAD."""
        if commit_hash and commit_hash != "HEAD":
            return commit_hash
        ref = f"refs/heads/{branch}" if branch else "HEAD"
        proc = None
        try:
            # never a credential prompt: a private https repo on a tty would wait for it
            proc = await asyncio.create_subprocess_exec(
                *_resolve_cmd(["git", "ls-remote", repo_url, ref]),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                stdin=asyncio.subprocess.DEVNULL, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            first = out.decode(errors="replace").split()
            if proc.returncode == 0 and first and len(first[0]) == 40:
                return first[0]
        except Exception as e:  # noqa: BLE001
            if proc is not None and proc.returncode is None:
                proc.kill()
                await proc.wait()
            logger.warning(f"[LocalDeploy] could not resolve HEAD of {repo_url}: {type(e).__name__} {e}")
        return commit_hash or "HEAD"

    async def _update_deployment_record(
        self, deployment_id: int, status: str,
        deploy_url: str = None, error_message: str = None, log_path: str = None,
        attempt_at: Optional[datetime] = None,
    ):
        """Update a Deployment record — only if it still belongs to `attempt_at` (when given): a
        later attempt of the same commit has reused the row, and its result must stand."""
        async with async_session_maker() as db:
            values = {"status": status}
            if deploy_url:
                values["deploy_url"] = deploy_url
            if error_message:
                values["error_message"] = error_message
            if log_path:
                values["log_path"] = log_path
            if status in ("SUCCEEDED", "FAILED"):
                values["finished_at"] = datetime.now()

            q = update(Deployment).where(Deployment.id == deployment_id)
            if attempt_at is not None:
                q = q.where(Deployment.started_at == attempt_at)
            res = await db.execute(q.values(**values))
            await db.commit()
            if attempt_at is not None and not res.rowcount:
                logger.info(f"[LocalDeploy] deployment record {deployment_id} belongs to a newer attempt "
                            f"— this attempt's {status} is not written over it")


# Singleton
local_deploy_service = LocalDeployService()
