"""How the task's workspace reaches the container — and why that decides where the
container may run.

Until now the container saw the host's clone directory **at the same absolute path**
(`-v /Users/…/ticket_12/main:/Users/…/ticket_12/main`). That is the cheapest thing
locally and it is why the executor is pinned to one machine: a bind mount only exists
where the directory exists, so the docker daemon has to be the local one.

Two transports, one code path:

- `bind` (default, local): today's behaviour. Host path == container path, the model's
  edits land straight in the host clone, nothing is copied. Two projects on a laptop
  need nothing more than this.
- `volume` (a fleet): the clone is seeded into a **named volume**, the container sees it
  at a fixed path (`/workspace`), and the only thing that crosses back is a
  `git diff --binary` **patch**, which the factory applies to its own clone. Nothing
  requires the daemon to be local, so with `FACTORY_SDK_SANDBOX_DOCKER_HOST` the container
  runs on another instance while commit/push and the credentials for them stay on the
  control plane. `node_modules` is installed into the volume and never travels.

Volume lifecycle is owned by the **caller** (`app/services/sdk_phase.py`), not by
`SandboxContainer`: the dependency step has to mount the same volume before the task
container exists, so creation cannot hide inside the container's `async with`.

Seeding also has to fix ownership. `docker cp` preserves the host's numeric uid, so on
macOS the files land owned by 501 while the image runs as `node` (1000) — the model's
first write would get EACCES. The seed container therefore runs `chown -R` as root
(`--cap-add CHOWN`) after the copy, while the tree is still small (before
`node_modules`).
"""
from __future__ import annotations

import logging
import os
import re
import uuid
from dataclasses import dataclass
from typing import Awaitable, Callable, List, Mapping, Optional, Protocol

logger = logging.getLogger(__name__)

TRANSPORT_MODES = ("bind", "volume")
DEFAULT_CONTAINER_ROOT = "/workspace"
DEFAULT_VOLUME_PREFIX = "factory-ws"
SEED_LABEL = "factory.sdk-workspace"
_NAME_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")


class DockerRun(Protocol):
    """`async def (*argv) -> object with .ok / .exit_code / .stdout / .stderr`."""

    def __call__(self, *argv: str, **kwargs) -> Awaitable:  # pragma: no cover - typing only
        ...


@dataclass(frozen=True)
class WorkspaceTransport:
    mode: str = "bind"
    container_root: str = DEFAULT_CONTAINER_ROOT
    volume_prefix: str = DEFAULT_VOLUME_PREFIX
    seed_timeout_seconds: int = 600
    # A patch bigger than this is a symptom (generated data, a committed build dir),
    # not a ticket — fail loudly instead of pushing it through the pipeline.
    max_patch_chars: int = 4_000_000

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "WorkspaceTransport":
        e = os.environ if environ is None else environ
        mode = (e.get("FACTORY_SDK_WORKSPACE_TRANSPORT") or "bind").strip().lower()
        if mode not in TRANSPORT_MODES:
            logger.warning("[Workspace] unknown FACTORY_SDK_WORKSPACE_TRANSPORT=%r — using bind", mode)
            mode = "bind"
        root = (e.get("FACTORY_SDK_WORKSPACE_CONTAINER_ROOT") or DEFAULT_CONTAINER_ROOT).strip() or DEFAULT_CONTAINER_ROOT
        return cls(
            mode=mode,
            container_root=root.rstrip("/") or "/",
            volume_prefix=(e.get("FACTORY_SDK_WORKSPACE_VOLUME_PREFIX") or DEFAULT_VOLUME_PREFIX).strip(),
            seed_timeout_seconds=int(e.get("FACTORY_SDK_WORKSPACE_SEED_TIMEOUT") or 600),
            max_patch_chars=int(e.get("FACTORY_SDK_WORKSPACE_MAX_PATCH") or 4_000_000),
        )

    @property
    def is_volume(self) -> bool:
        return self.mode == "volume"

    # ---- names and paths ---------------------------------------------------

    def volume_name(self, task_id: Optional[str] = None) -> str:
        slug = _NAME_SAFE.sub("-", str(task_id or "task")).strip("-")[:40] or "task"
        return f"{self.volume_prefix}-{slug}-{uuid.uuid4().hex[:8]}"

    def root_in_container(self, host_mount_root: str) -> str:
        """Where the mount root appears inside the container."""
        return self.container_root if self.is_volume else str(host_mount_root)

    def path_in_container(self, host_path: str, host_mount_root: str) -> str:
        """Translate a host path under the mount root to its container path.

        In `bind` mode this is the identity — which is exactly why every caller can
        keep passing host paths around.
        """
        if not self.is_volume:
            return str(host_path)
        root = str(host_mount_root).rstrip("/")
        p = str(host_path).rstrip("/") or str(host_path)
        if p == root:
            return self.container_root
        if not p.startswith(root + "/"):
            raise ValueError(f"path {host_path} is not inside the mount root {host_mount_root}")
        rel = p[len(root) + 1:]
        return f"{self.container_root}/{rel}"

    def mount_args(self, host_mount_root: str, volume: str = "") -> List[str]:
        if not self.is_volume:
            return ["-v", f"{host_mount_root}:{host_mount_root}"]
        if not volume:
            raise ValueError("volume transport needs a volume name")
        return ["-v", f"{volume}:{self.container_root}"]


# ---------------------------------------------------------------- seeding ----


def build_volume_create_args(docker_argv: List[str], volume: str) -> List[str]:
    return [*docker_argv, "volume", "create", "--label", f"{SEED_LABEL}=1", volume]


def build_seed_create_args(
    docker_argv: List[str], transport: WorkspaceTransport, *, name: str, volume: str, image: str, uid: str = "1000",
) -> List[str]:
    """A one-shot root container whose only job is to own the copy target and then
    hand the tree to the unprivileged image user."""
    if not transport.is_volume:
        raise ValueError("the seed container only exists for the volume transport")
    return [
        *docker_argv, "create", "--name", name,
        "--label", f"{SEED_LABEL}=1",
        "--user", "0:0", "--network", "none",
        "--cap-drop", "ALL", "--cap-add", "CHOWN", "--cap-add", "FOWNER",
        "--security-opt", "no-new-privileges",
        *transport.mount_args("", volume),
        image, "chown", "-R", f"{uid}:{uid}", transport.container_root,
    ]


def build_seed_copy_args(docker_argv: List[str], transport: WorkspaceTransport, *, name: str, host_mount_root: str) -> List[str]:
    # `<dir>/.` copies the CONTENTS into an existing directory (the volume's mountpoint).
    return [*docker_argv, "cp", f"{str(host_mount_root).rstrip('/')}/.", f"{name}:{transport.container_root}"]


def build_volume_remove_args(docker_argv: List[str], volume: str) -> List[str]:
    return [*docker_argv, "volume", "rm", "-f", volume]


async def prepare_volume(
    run: Callable, docker_argv: List[str], transport: WorkspaceTransport, *,
    volume: str, host_mount_root: str, image: str, uid: str = "1000",
) -> None:
    """Create the volume and seed it with the host clone. Raises on failure — a ticket
    that runs against an empty workspace would look like a model failure."""
    if not transport.is_volume:
        return
    seed = f"{volume}-seed"
    created = await run(*build_volume_create_args(docker_argv, volume), timeout=60)
    if not created.ok:
        raise RuntimeError(f"docker volume create failed: {created.stderr.strip()[:300]}")
    made = await run(*build_seed_create_args(docker_argv, transport, name=seed, volume=volume, image=image, uid=uid), timeout=120)
    if not made.ok:
        raise RuntimeError(f"seed container create failed: {made.stderr.strip()[:300]}")
    try:
        copied = await run(*build_seed_copy_args(docker_argv, transport, name=seed, host_mount_root=host_mount_root),
                           timeout=transport.seed_timeout_seconds)
        if not copied.ok:
            raise RuntimeError(f"docker cp into the workspace volume failed: {copied.stderr.strip()[:300]}")
        # start -a runs the chown and waits for it
        owned = await run(*docker_argv, "start", "-a", seed, timeout=transport.seed_timeout_seconds)
        if not owned.ok:
            raise RuntimeError(f"chown of the seeded workspace failed: {owned.stderr.strip()[:300]}")
    finally:
        await run(*docker_argv, "rm", "-f", seed, timeout=60)


async def remove_volume(run: Callable, docker_argv: List[str], transport: WorkspaceTransport, *, volume: str) -> None:
    """Best effort — a leaked volume is cheap, a raised exception in teardown is not."""
    if not transport.is_volume or not volume:
        return
    result = await run(*build_volume_remove_args(docker_argv, volume), timeout=60)
    if not result.ok:
        logger.warning("[Workspace] volume rm %s failed: %s", volume, result.stderr.strip()[:200])


# ---------------------------------------------------------------- patches ----

# `git add -A` respects .gitignore, so node_modules / .next never enter the patch.
COLLECT_SCRIPT = (
    "set -e; cd {repo}; git add -A >/dev/null 2>&1 || true; "
    "git diff --cached --binary --no-color"
)
FIND_REPOS_SCRIPT = (
    "cd {root} 2>/dev/null || exit 0; "
    "for d in . */ ; do if [ -e \"$d/.git\" ]; then printf '%s\\n' \"${{d%/}}\"; fi; done"
)


def apply_patch_argv(repo_dir: str) -> List[str]:
    """Host-side counterpart: apply what the container produced to the factory's clone."""
    return ["git", "-C", str(repo_dir), "apply", "--binary", "--whitespace=nowarn", "-"]
