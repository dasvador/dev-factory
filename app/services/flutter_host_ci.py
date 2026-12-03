"""Flutter CI on the macOS HOST (2026-10-10) — not in a container.

Why the host: the Android toolchain ships its Linux build only for x86_64, so on an ARM Mac the
CI container (`ghcr.io/cirruslabs/flutter`, amd64) ran under emulation. Measured 2026-10-09:
under Rosetta the release APK build aborted 2 in 3 runs with a Dart VM assert in file I/O
(`dart::bin::File::Copy`, rc 134); under QEMU a cold build took 683 s and lost its Gradle
daemon. Natively on macOS there is no emulation — and iOS, later, can only be built here anyway.

🔴 **What this gives up: isolation.** Model-written code (Gradle build scripts, pub packages'
build hooks, tests) runs as the factory's user with the network — the same level as the host
deploy and the host CI of the Python stack. What still holds:
  - the environment is the host-deploy allowlist (`local_deploy_service.host_env_allowlisted`,
    via post_commit_pipeline._child_env) plus the toolchain variables below — no factory secret;
  - pub / Gradle caches are per PROJECT (`cache_dirs`) and used by one pipeline run at a time
    (`flutter_cache_lock`); Gradle's init hooks are removed before every step (`strip_gradle_hooks`);
  - every step runs in its own session and is killed as a group however it ends, plus whatever
    still names the run's GRADLE_USER_HOME on its command line (host_ci_steps.py — a Gradle daemon
    setsid()s out of the group; it exited by itself after its client was killed, measured, and
    whether its command line names that dir is NOT verified);
  - Gradle / Kotlin run without a long-lived daemon (`GRADLE_OPTS` below) — after the measured
    builds no JVM was left.

Toolchain: `flutter` on the factory's PATH, an Android SDK (`FACTORY_CI_ANDROID_HOME`, then
`ANDROID_HOME` / `ANDROID_SDK_ROOT`, then `~/Library/Android/sdk`) and a JDK (`FACTORY_CI_JAVA_HOME`,
then `JAVA_HOME`, then macOS `/usr/libexec/java_home`). Missing → the pipeline's CI backend is
"unavailable": no step runs and no bug ticket is filed (it is the host's problem, not the code's).
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, Mapping, Optional, Tuple

from app.core import workspace_paths

logger = logging.getLogger(__name__)

CACHE_ROOT = workspace_paths.WORKSPACES_ROOT / "flutter_ci_cache"

# Gradle reads these from GRADLE_USER_HOME before the project's own settings, for every build:
# one a model-written build planted there would keep running after its commit was reverted.
GRADLE_HOME_HOOKS = ("init.d", "init.gradle", "init.gradle.kts", "gradle.properties")

# One build, then gone: a Gradle daemon idles for 3 h with the template's -Xmx8G heap, and the
# Kotlin compile daemon for 2 h — on the host they would pile up per project.
GRADLE_OPTS = "-Dorg.gradle.daemon=false -Dkotlin.compiler.execution.strategy=in-process"


def cache_dirs(project_id: int) -> Dict[str, Path]:
    """{"pub": dir, "gradle": dir} for one project (int() — no path tricks via the id)."""
    base = CACHE_ROOT / f"p{int(project_id)}"
    return {"pub": base / "pub", "gradle": base / "gradle"}


def cold_cache_dirs() -> Dict[str, Path]:
    """Throw-away caches for a run that could not take the project's lock (the caller removes
    them when the run ends). Not in the clone: `flutter analyze` would read the packages."""
    from app.services import host_ci_steps

    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix="cold-", dir=CACHE_ROOT))
    # whose they are: a factory that dies mid-run leaves them to host_ci_steps.sweep_orphans
    (base / host_ci_steps.OWNER_FILE).write_text(host_ci_steps.owner())
    return {"pub": base / "pub", "gradle": base / "gradle"}


def flutter_cache_lock(project_id: int):
    """Held by a pipeline run for its whole length before it uses the project's caches: two
    overlapping runs of one project (a lease re-claim, a restart's recovery) would block on or
    corrupt each other's Gradle locks. Not held → that run uses cold caches. Fails closed."""
    from app.services.local_deploy_service import advisory_lock

    return advisory_lock(f"factory_flutter_cache_{int(project_id)}")


def strip_gradle_hooks(gradle_home: Path) -> None:
    for name in GRADLE_HOME_HOOKS:
        p = Path(gradle_home) / name
        try:
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p)
            elif os.path.lexists(p):
                p.unlink()
        except OSError as e:
            logger.warning("[FlutterHostCI] could not remove Gradle hook %s: %s", p, e)


async def remove_flutter_caches(project_id: int) -> bool:
    """A deleted project's caches go with it (GBs of Gradle), and the reset endpoint empties a
    corrupted or poisoned cache. Never raises; True when they are gone (or never existed)."""
    base = CACHE_ROOT / f"p{int(project_id)}"
    await asyncio.to_thread(shutil.rmtree, base, True)
    if base.exists():
        logger.warning("[FlutterHostCI] caches of project %s not fully removed: %s", project_id, base)
        return False
    return True


def _first_dir(*candidates: Optional[str]) -> Optional[str]:
    for c in candidates:
        if c and Path(c).expanduser().is_dir():
            return str(Path(c).expanduser())
    return None


def android_sdk(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The first candidate that looks INSTALLED (a platform and accepted licenses), not merely an
    existing dir: an empty SDK would fail the build and file the failure as the code's bug."""
    e = os.environ if environ is None else environ
    for c in (e.get("FACTORY_CI_ANDROID_HOME"), e.get("ANDROID_HOME"), e.get("ANDROID_SDK_ROOT"),
              "~/Library/Android/sdk"):
        d = _first_dir(c)
        if d and _first_dir(os.path.join(d, "platforms")) and _first_dir(os.path.join(d, "licenses")):
            return d
    return None


def _is_jdk(d: Optional[str]) -> bool:
    return bool(d) and os.access(os.path.join(d, "bin", "java"), os.X_OK)


def java_home(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    e = os.environ if environ is None else environ
    for c in (e.get("FACTORY_CI_JAVA_HOME"), e.get("JAVA_HOME")):
        d = _first_dir(c)
        if _is_jdk(d):
            return d
    found = _macos_java_home()
    return found if _is_jdk(found) else None


_JAVA_HOME_FOUND: Optional[str] = None


def _macos_java_home() -> Optional[str]:
    """`/usr/libexec/java_home`, remembered once it FOUND one (it is called for every step) — a
    miss is asked again, so installing a JDK takes effect without a restart (review)."""
    global _JAVA_HOME_FOUND
    if _JAVA_HOME_FOUND or not Path("/usr/libexec/java_home").exists():
        return _JAVA_HOME_FOUND
    try:
        out = subprocess.run(["/usr/libexec/java_home"], capture_output=True, text=True, timeout=10)
    except Exception:  # noqa: BLE001
        return None
    _JAVA_HOME_FOUND = _first_dir(out.stdout.strip()) if out.returncode == 0 else None
    return _JAVA_HOME_FOUND


def toolchain(environ: Optional[Mapping[str, str]] = None) -> Tuple[bool, str]:
    """(ready, reason). Not ready = the host lacks a tool — an infra problem, not the code's."""
    e = os.environ if environ is None else environ
    flutter = shutil.which("flutter", path=e.get("PATH"))
    if not flutter:
        return False, "flutter is not on the factory's PATH (host Flutter CI)"
    if not android_sdk(e):
        return False, ("no installed Android SDK — `platforms/` and `licenses/` (FACTORY_CI_ANDROID_HOME / "
                       "ANDROID_HOME / ANDROID_SDK_ROOT / ~/Library/Android/sdk)")
    if not java_home(e):
        return False, "no JDK (FACTORY_CI_JAVA_HOME / JAVA_HOME / java_home)"
    return True, f"macOS host ({flutter})"


def step_env(caches: Mapping[str, Path], environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """What a Flutter step needs on top of the allowlisted host env. Strips the Gradle hooks —
    call it right before spawning the step."""
    e = os.environ if environ is None else environ
    for d in caches.values():
        Path(d).mkdir(parents=True, exist_ok=True)
    strip_gradle_hooks(caches["gradle"])
    env = {"PUB_CACHE": str(caches["pub"]), "GRADLE_USER_HOME": str(caches["gradle"]),
           "GRADLE_OPTS": GRADLE_OPTS}
    sdk, jdk = android_sdk(e), java_home(e)
    if sdk:
        env["ANDROID_HOME"] = env["ANDROID_SDK_ROOT"] = sdk
    if jdk:
        env["JAVA_HOME"] = jdk
    return env
