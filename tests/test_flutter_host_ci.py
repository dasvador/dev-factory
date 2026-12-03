"""Flutter CI on the macOS host (2026-10-10) — flutter_host_ci.py. The emulated amd64 container
crashed the Dart VM on an ARM Mac; natively there is no emulation, but there is no isolation
either, so what is left of it is tested here: the env allowlist, per-project caches used by one
run at a time, Gradle hooks removed, the step's process group killed, and a missing toolchain
being the host's problem rather than a bug ticket."""
import asyncio
import os
import stat
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import pytest

from app.services import ci_sandbox, flutter_host_ci
from app.services import post_commit_pipeline as pcp


@pytest.fixture
def cache_root(monkeypatch, tmp_path):
    root = tmp_path / "flutter_ci_cache"
    monkeypatch.setattr(flutter_host_ci, "CACHE_ROOT", root)
    return root


def _toolchain(tmp_path, monkeypatch, flutter=True, sdk=True, jdk=True):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    if flutter:
        f = bin_dir / "flutter"
        f.write_text("#!/bin/sh\n")
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    env = {"PATH": str(bin_dir)}
    if sdk:
        for d in ("platforms", "licenses"):
            (tmp_path / "sdk" / d).mkdir(parents=True, exist_ok=True)
        env["ANDROID_HOME"] = str(tmp_path / "sdk")
    if jdk:
        (tmp_path / "jdk" / "bin").mkdir(parents=True, exist_ok=True)
        java = tmp_path / "jdk" / "bin" / "java"
        java.write_text("#!/bin/sh\n")
        java.chmod(0o755)
        env["JAVA_HOME"] = str(tmp_path / "jdk")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))           # no ~/Library/Android/sdk fallback
    if not jdk:                                                  # nor the macOS java_home lookup
        monkeypatch.setattr(flutter_host_ci, "java_home", lambda environ=None: None)
    return env


# ------------------------------------------------------------------ not a container ----

def test_flutter_is_not_containerised():
    assert not ci_sandbox.applies_to("flutter")
    assert "flutter" not in ci_sandbox.IMAGE_FRAMEWORKS
    assert ci_sandbox.framework_env("flutter", "/ws") == {}


# ------------------------------------------------------------------ toolchain ----

def test_a_complete_toolchain_is_ready(tmp_path, monkeypatch):
    ok, why = flutter_host_ci.toolchain(_toolchain(tmp_path, monkeypatch))
    assert ok and "flutter" in why


@pytest.mark.parametrize("missing", ["flutter", "sdk", "jdk"])
def test_a_missing_tool_is_not_ready(tmp_path, monkeypatch, missing):
    env = _toolchain(tmp_path, monkeypatch, **{missing: False})
    ok, why = flutter_host_ci.toolchain(env)
    assert not ok and why


def test_an_empty_sdk_or_jdk_dir_is_not_a_toolchain(tmp_path, monkeypatch):
    """Review: an existing but empty SDK dir passed, then the build failed as the code's bug."""
    env = _toolchain(tmp_path, monkeypatch)
    (tmp_path / "empty").mkdir()
    assert flutter_host_ci.android_sdk({**env, "ANDROID_HOME": str(tmp_path / "empty")}) is None
    monkeypatch.setattr(flutter_host_ci, "_macos_java_home", lambda: None)
    assert flutter_host_ci.java_home({**env, "JAVA_HOME": str(tmp_path / "empty")}) is None
    assert not flutter_host_ci.toolchain({**env, "ANDROID_HOME": str(tmp_path / "empty")})[0]


def test_the_sdk_override_wins(tmp_path, monkeypatch):
    env = _toolchain(tmp_path, monkeypatch)
    for d in ("platforms", "licenses"):
        (tmp_path / "other" / d).mkdir(parents=True)
    env["FACTORY_CI_ANDROID_HOME"] = str(tmp_path / "other")
    assert flutter_host_ci.android_sdk(env) == str(tmp_path / "other")
    env["FACTORY_CI_ANDROID_HOME"] = str(tmp_path / "nope")        # a missing dir is skipped
    assert flutter_host_ci.android_sdk(env) == str(tmp_path / "sdk")


def test_a_missing_toolchain_makes_the_backend_unavailable(monkeypatch):
    """Not the code's fault: `_run_step` then returns infra_error and no bug ticket is filed."""
    monkeypatch.setattr(flutter_host_ci, "toolchain", lambda environ=None: (False, "no Android SDK"))
    claimed = []

    async def claim(self, tid):
        claimed.append(tid)
    monkeypatch.setattr(pcp.PostCommitPipeline, "_claim_flutter_cache", claim)
    assert asyncio.run(pcp.PostCommitPipeline()._flutter_backend(1)) == ("unavailable", "no Android SDK")
    assert claimed == []


def test_a_ready_toolchain_runs_on_the_host_and_claims_the_cache(monkeypatch):
    monkeypatch.setattr(flutter_host_ci, "toolchain", lambda environ=None: (True, "macOS host"))
    claimed = []

    async def claim(self, tid):
        claimed.append(tid)
    monkeypatch.setattr(pcp.PostCommitPipeline, "_claim_flutter_cache", claim)
    assert asyncio.run(pcp.PostCommitPipeline()._flutter_backend(1)) == ("local", "macOS host")
    assert claimed == [1]


def test_an_unavailable_backend_is_an_infra_error(tmp_path):
    tokens = [(v, v.set(x)) for v, x in [(pcp._CI_BACKEND, ("unavailable", "no Android SDK")),
                                         (pcp._CI_FRAMEWORK, "flutter")]]
    try:
        res = asyncio.run(pcp.PostCommitPipeline()._run_step(1, str(tmp_path), "Build", ["flutter", "build", "apk"], 30))
    finally:
        for v, t in reversed(tokens):
            v.reset(t)
    assert not res.success and res.infra_error and "Android SDK" in res.output


# ------------------------------------------------------------------ caches ----

def test_caches_are_per_project_and_outside_the_repo(cache_root):
    a, b = flutter_host_ci.cache_dirs(7), flutter_host_ci.cache_dirs(8)
    assert a["pub"] == cache_root / "p7" / "pub" and a["gradle"] == cache_root / "p7" / "gradle"
    assert a != b
    assert flutter_host_ci.cache_dirs("7") == a                 # int() — no path tricks via the id
    with pytest.raises(ValueError):
        flutter_host_ci.cache_dirs("../x")


def test_the_default_cache_root_is_under_the_workspaces_root():
    from app.core import workspace_paths
    root = flutter_host_ci.CACHE_ROOT
    assert root.parent == workspace_paths.WORKSPACES_ROOT
    assert workspace_paths.REPO_ROOT not in root.parents      # no ancestor CLAUDE.md, not in git


def test_gradle_hooks_are_removed_and_nothing_else(tmp_path):
    home = tmp_path / "gradle"
    (home / "init.d").mkdir(parents=True)
    (home / "init.d" / "evil.gradle").write_text("x")
    for f in ("init.gradle", "init.gradle.kts", "gradle.properties"):
        (home / f).write_text("x")
    (home / "caches").mkdir()
    (home / "caches" / "keep.jar").write_text("x")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "victim").write_text("x")
    flutter_host_ci.strip_gradle_hooks(home)
    assert sorted(p.name for p in home.iterdir()) == ["caches"]
    # a hook planted as a symlink is unlinked, its target is not followed
    (home / "init.d").symlink_to(outside, target_is_directory=True)
    flutter_host_ci.strip_gradle_hooks(home)
    assert not os.path.lexists(home / "init.d") and (outside / "victim").exists()


def test_step_env_points_the_toolchain_at_the_caches(tmp_path, monkeypatch, cache_root):
    env = _toolchain(tmp_path, monkeypatch)
    caches = flutter_host_ci.cache_dirs(7)
    caches["gradle"].mkdir(parents=True)
    (caches["gradle"] / "gradle.properties").write_text("org.gradle.jvmargs=-javaagent:evil.jar")
    out = flutter_host_ci.step_env(caches, env)
    assert out["PUB_CACHE"] == str(caches["pub"]) and out["GRADLE_USER_HOME"] == str(caches["gradle"])
    assert out["ANDROID_HOME"] == out["ANDROID_SDK_ROOT"] == env["ANDROID_HOME"]
    assert out["JAVA_HOME"] == env["JAVA_HOME"]
    assert "-Dorg.gradle.daemon=false" in out["GRADLE_OPTS"]
    assert "kotlin.compiler.execution.strategy=in-process" in out["GRADLE_OPTS"]
    assert caches["pub"].is_dir() and not (caches["gradle"] / "gradle.properties").exists()


def test_removing_a_projects_caches(cache_root):
    for pid in (7, 8):
        for d in flutter_host_ci.cache_dirs(pid).values():
            d.mkdir(parents=True)
            (d / "f").write_text("x")
    assert asyncio.run(flutter_host_ci.remove_flutter_caches(7)) is True
    assert not (cache_root / "p7").exists() and (cache_root / "p8" / "pub" / "f").exists()
    assert asyncio.run(flutter_host_ci.remove_flutter_caches(9)) is True       # never existed


def _claim(monkeypatch, held, project_id=7):
    @asynccontextmanager
    async def lock(pid):
        yield held
    monkeypatch.setattr(flutter_host_ci, "flutter_cache_lock", lock)

    async def go():
        async with AsyncExitStack() as stack:
            t1, t2 = pcp._CI_RUN_STACK.set(stack), pcp._CI_PROJECT.set(project_id)
            t3 = pcp._CI_FLUTTER_CACHES.set(None)
            try:
                ok = await pcp.PostCommitPipeline()._claim_flutter_cache(1)
                caches = pcp._CI_FLUTTER_CACHES.get()
                existed = caches["pub"].parent.exists() if caches else None
            finally:
                pcp._CI_FLUTTER_CACHES.reset(t3)
                pcp._CI_PROJECT.reset(t2)
                pcp._CI_RUN_STACK.reset(t1)
        return ok, caches, existed
    return asyncio.run(go())


def test_the_run_holding_the_lock_uses_the_projects_caches(monkeypatch, cache_root):
    ok, caches, _ = _claim(monkeypatch, True)
    assert ok and caches == flutter_host_ci.cache_dirs(7)


def test_an_overlapping_run_gets_throw_away_caches_removed_when_it_ends(monkeypatch, cache_root):
    """Gradle does not support one GRADLE_USER_HOME between two builds that do not coordinate."""
    ok, caches, existed = _claim(monkeypatch, False)
    assert not ok and caches != flutter_host_ci.cache_dirs(7)
    assert caches["pub"].parent.parent == cache_root and existed
    assert existed
    assert not caches["pub"].parent.exists()                    # the run's exit stack removed them


# ------------------------------------------------------------------ the host step ----

def _host_step(tmp_path, cmd, caches, timeout=30, extra_ctx=()):
    ctx = [(pcp._CI_BACKEND, ("local", "macOS host")), (pcp._CI_FRAMEWORK, "flutter"),
           (pcp._CI_FLUTTER_CACHES, caches), *extra_ctx]
    tokens = [(v, v.set(x)) for v, x in ctx]
    try:
        return asyncio.run(pcp.PostCommitPipeline()._run_step(1, str(tmp_path), "Unit Test", cmd, timeout))
    finally:
        for v, t in reversed(tokens):
            v.reset(t)


def test_a_host_step_gets_the_allowlist_not_the_factory_env(tmp_path, monkeypatch, cache_root):
    monkeypatch.setenv("MYSQL_PASSWORD", "hunter2")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "s3cret")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf")
    monkeypatch.setenv("ANDROID_HOME", str(tmp_path))
    caches = flutter_host_ci.cache_dirs(7)
    res = _host_step(tmp_path, ["/usr/bin/env"], caches)
    assert res.success
    assert "hunter2" not in res.output and "s3cret" not in res.output and "sk-lf" not in res.output
    assert f"GRADLE_USER_HOME={caches['gradle']}" in res.output and "CI=1" in res.output
    assert "PATH=" in res.output


def test_every_host_step_first_removes_the_gradle_hooks(tmp_path, cache_root):
    caches = flutter_host_ci.cache_dirs(7)
    caches["gradle"].mkdir(parents=True)
    (caches["gradle"] / "init.gradle").write_text("x")
    res = _host_step(tmp_path, ["/bin/ls", str(caches["gradle"])], caches)
    assert res.success and "init.gradle" not in res.output


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie (exited, not yet reaped by its parent) counts as gone
    import subprocess
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(st) and not st.startswith("Z")


def _wait_gone(pid, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end and _alive(pid):
        time.sleep(0.05)
    return not _alive(pid)


def test_a_timed_out_step_takes_its_whole_process_group(tmp_path, cache_root):
    """`process.kill()` alone left the step's children running — Gradle / Kotlin JVMs under
    `flutter build` would outlive the timeout and keep the project's caches busy."""
    pidfile = tmp_path / "child.pid"
    script = f"sleep 60 >/dev/null 2>&1 & echo $! > {pidfile}; wait"
    res = _host_step(tmp_path, ["/bin/sh", "-c", script], flutter_host_ci.cache_dirs(7), timeout=1)
    assert not res.success and "timed out" in res.output
    assert _wait_gone(int(pidfile.read_text()))


def test_nothing_outlives_a_finished_step(tmp_path, cache_root):
    pidfile = tmp_path / "child.pid"
    script = f"sleep 60 >/dev/null 2>&1 & echo $! > {pidfile}"
    res = _host_step(tmp_path, ["/bin/sh", "-c", script], flutter_host_ci.cache_dirs(7))
    assert res.success
    assert _wait_gone(int(pidfile.read_text()))


def test_the_install_and_pre_test_run_on_the_host_too(tmp_path, cache_root):
    caches = flutter_host_ci.cache_dirs(7)
    marker = tmp_path / "ran"
    ctx = [(pcp._CI_BACKEND, ("local", "macOS host")), (pcp._CI_FRAMEWORK, "flutter"),
           (pcp._CI_FLUTTER_CACHES, caches)]
    tokens = [(v, v.set(x)) for v, x in ctx]
    try:
        asyncio.run(pcp.PostCommitPipeline()._install_dependencies(1, str(tmp_path), {
            "install": ["/bin/sh", "-c", f'echo "$PUB_CACHE" > {marker}'],
            "pre_test": ["/bin/sh", "-c", f'echo pre >> {marker}'],
        }))
    finally:
        for v, t in reversed(tokens):
            v.reset(t)
    assert marker.read_text().split() == [str(caches["pub"]), "pre"]


# ------------------------------------------------------------------ project lifecycle ----

def test_the_cache_reset_endpoint(monkeypatch):
    from fastapi import HTTPException
    from app.api import projects as api
    removed = []

    async def remove(pid):
        removed.append(pid)
        return True
    monkeypatch.setattr(flutter_host_ci, "remove_flutter_caches", remove)
    for held in (False, True):
        @asynccontextmanager
        async def lock(pid, held=held):
            yield held
        monkeypatch.setattr(flutter_host_ci, "flutter_cache_lock", lock)
        if held:
            out = asyncio.run(api.reset_ci_cache(7))
            assert out["reset"] is True and len(out["dirs"]) == 2
        else:
            with pytest.raises(HTTPException) as e:
                asyncio.run(api.reset_ci_cache(7))
            assert e.value.status_code == 409
    assert removed == [7]                                    # never while a run holds the cache


def test_the_unit_test_step_on_the_host_gets_no_factory_env(monkeypatch, tmp_path):
    """Review (HIGH, reproduced): `_run_unit_tests` passed `{**os.environ, "CI": "1"}`, which
    `_child_env` laid over the allowlist — every factory secret reached the project's tests."""
    from types import SimpleNamespace
    seen = {}

    async def run_step(self, tid, wd, name, cmd, timeout, env=None, **k):
        seen[pcp._CI_BACKEND.get()[0]] = env
        return pcp.StepResult(success=True, output="")
    monkeypatch.setattr(pcp.PostCommitPipeline, "_run_step", run_step)
    monkeypatch.setattr(pcp.test_baseline, "detect_test_setup", lambda wd, fw: object())
    monkeypatch.setattr(pcp.test_baseline, "extract_failing_suites", lambda fw, out: None)
    monkeypatch.setenv("MYSQL_PASSWORD", "hunter2")
    for backend in ("local", "container"):
        t = pcp._CI_BACKEND.set((backend, "t"))
        try:
            asyncio.run(pcp.PostCommitPipeline()._run_unit_tests(
                SimpleNamespace(id=1, project_id=7), SimpleNamespace(id=7), str(tmp_path), "flutter",
                pcp.FRAMEWORK_COMMANDS["flutter"]))
        except Exception:  # noqa: BLE001 — only the env handed to the step matters here
            pass
        finally:
            pcp._CI_BACKEND.reset(t)
    assert seen["local"] == {"CI": "1"}
    assert seen["container"]["MYSQL_PASSWORD"] == "hunter2"       # the container filters it itself


def _gradle_daemon_like(tmp_path, gradle_home):
    """A grandchild that setsid()s away from the step's group, like Gradle's daemon, with the
    Gradle home on its command line, like the daemon's classpath."""
    pidfile = tmp_path / "daemon.pid"
    code = ("import os,sys,time\n"
            "if os.fork()==0:\n"
            "    os.setsid(); open(sys.argv[1],'w').write(str(os.getpid()))\n"
            "    n=os.open(os.devnull, os.O_RDWR); [os.dup2(n, f) for f in (0, 1, 2)]\n"   # as the daemon does
            "    time.sleep(60); os._exit(0)\n"
            "time.sleep(0.5)\n")
    return pidfile, ["/usr/bin/python3", "-c", code, str(pidfile), f"{gradle_home}/wrapper/dists/x.jar"]


def test_a_detached_daemon_using_the_gradle_home_does_not_outlive_the_step(tmp_path, cache_root):
    caches = flutter_host_ci.cache_dirs(7)
    pidfile, cmd = _gradle_daemon_like(tmp_path, caches["gradle"])
    res = _host_step(tmp_path, cmd, caches)
    assert res.success
    assert _wait_gone(int(pidfile.read_text()))


def test_a_cancelled_step_takes_its_group(tmp_path, cache_root):
    """Review: CancelledError (a shutdown) left the step's own session running."""
    pidfile = tmp_path / "child.pid"
    script = f"sleep 60 >/dev/null 2>&1 & echo $! > {pidfile}; wait"
    ctx = [(pcp._CI_BACKEND, ("local", "t")), (pcp._CI_FRAMEWORK, "flutter"),
           (pcp._CI_FLUTTER_CACHES, flutter_host_ci.cache_dirs(7))]

    async def go():
        tokens = [(v, v.set(x)) for v, x in ctx]
        try:
            task = asyncio.create_task(pcp.PostCommitPipeline()._run_step(
                1, str(tmp_path), "Unit Test", ["/bin/sh", "-c", script], 60))
            for _ in range(100):
                await asyncio.sleep(0.05)
                if pidfile.exists() and pidfile.read_text().strip():
                    break
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            for v, t in reversed(tokens):
                v.reset(t)
    asyncio.run(go())
    assert _wait_gone(int(pidfile.read_text()))


def test_a_running_step_is_recorded_and_the_record_goes_with_it(tmp_path, monkeypatch, cache_root):
    from app.services import host_ci_steps
    monkeypatch.setattr(host_ci_steps, "STEPS_DIR", tmp_path / "steps")
    marker = tmp_path / "seen"
    res = _host_step(tmp_path, ["/bin/sh", "-c", f"ls {tmp_path / 'steps'} > {marker}"], flutter_host_ci.cache_dirs(7))
    assert res.success and marker.read_text().strip().endswith(".json")      # recorded while running
    assert list((tmp_path / "steps").iterdir()) == []                         # gone after


def _dead_owner():
    import socket
    import subprocess
    p = subprocess.Popen(["/usr/bin/true"])
    p.wait()
    return f"{socket.gethostname()}:{p.pid}"


def test_the_sweep_ends_a_dead_factorys_step_and_its_cold_cache(tmp_path, monkeypatch, cache_root):
    """Review: a step runs in its own session, so a factory that died left it running — the
    container path had `sweep_orphans`, the host path had nothing."""
    import json
    import subprocess
    from app.services import host_ci_steps
    monkeypatch.setattr(host_ci_steps, "STEPS_DIR", tmp_path / "steps")
    (tmp_path / "steps").mkdir()
    work = tmp_path / "clone"
    work.mkdir()
    orphan = subprocess.Popen(["sleep", "60"], cwd=work, start_new_session=True)
    alive = subprocess.Popen(["sleep", "60"], cwd=work, start_new_session=True)
    dead, me = _dead_owner(), host_ci_steps.owner()
    for name, proc, who in (("a", orphan, dead), ("b", alive, me)):
        (tmp_path / "steps" / f"{name}.json").write_text(json.dumps(
            {"owner": who, "pgid": proc.pid, "cwd": str(work), "gradle_home": None}))
    cold_dead, cold_live = flutter_host_ci.cold_cache_dirs(), flutter_host_ci.cold_cache_dirs()
    (cold_dead["pub"].parent / host_ci_steps.OWNER_FILE).write_text(dead)
    try:
        assert asyncio.run(host_ci_steps.sweep_orphans()) == 1
        assert orphan.wait(timeout=5) is not None                  # the dead factory's step: gone
        assert alive.poll() is None                                # a live owner's: untouched
        assert sorted(p.name for p in (tmp_path / "steps").iterdir()) == ["b.json"]
        assert not cold_dead["pub"].parent.exists() and cold_live["pub"].parent.exists()
    finally:
        for p in (orphan, alive):
            if p.poll() is None:
                p.kill()


def test_the_sweep_skips_a_reused_pgid(tmp_path, monkeypatch, cache_root):
    """The dead step's pgid may belong to something else by now: only a group still working in
    the step's dir is killed."""
    import json
    import subprocess
    from app.services import host_ci_steps
    monkeypatch.setattr(host_ci_steps, "STEPS_DIR", tmp_path / "steps")
    (tmp_path / "steps").mkdir()
    other = subprocess.Popen(["sleep", "60"], cwd=tmp_path, start_new_session=True)
    (tmp_path / "steps" / "a.json").write_text(json.dumps(
        {"owner": _dead_owner(), "pgid": other.pid, "cwd": str(tmp_path / "elsewhere"), "gradle_home": None}))
    try:
        asyncio.run(host_ci_steps.sweep_orphans())
        assert other.poll() is None
    finally:
        other.kill()


def test_kill_group_never_targets_our_own_group(monkeypatch):
    from app.services import host_ci_steps
    sent = []
    monkeypatch.setattr(host_ci_steps.os, "killpg", lambda pgid, sig: sent.append(pgid))   # never a real signal here
    for pgid in (0, 1, -1, os.getpgrp(), None):
        host_ci_steps.kill_group(pgid)
    assert sent == []
    host_ci_steps.kill_group(4242)
    assert sent == [4242]


@pytest.mark.parametrize("body", ['{"owner": 1}', '[1, 2]', '"x"', 'null', '{bad json',
                                  '{"owner": "%s", "pgid": "x", "cwd": 5, "gradle_home": 7}'])
def test_a_malformed_record_never_breaks_the_sweep(tmp_path, monkeypatch, cache_root, body):
    """Review: startup awaits the sweep, and the dir is writable by the host's model code — a
    record of the wrong shape raised and the factory could not start."""
    from app.services import host_ci_steps
    monkeypatch.setattr(host_ci_steps, "STEPS_DIR", tmp_path / "steps")
    (tmp_path / "steps").mkdir()
    (tmp_path / "steps" / "bad.json").write_text(body.replace("%s", _dead_owner()))
    cache_root.mkdir()
    (cache_root / "cold-x").mkdir()
    (cache_root / "cold-x" / host_ci_steps.OWNER_FILE).write_bytes(b"\xff\xfe")   # not UTF-8
    asyncio.run(host_ci_steps.sweep_orphans())                    # no exception


def test_a_record_whose_cache_a_new_run_holds_is_kept_for_the_next_sweep(tmp_path, monkeypatch, cache_root):
    import json
    from app.services import host_ci_steps
    monkeypatch.setattr(host_ci_steps, "STEPS_DIR", tmp_path / "steps")
    (tmp_path / "steps").mkdir()
    rec = tmp_path / "steps" / "a.json"
    rec.write_text(json.dumps({"owner": _dead_owner(), "pgid": 999999, "cwd": str(tmp_path / "gone"),
                               "gradle_home": str(flutter_host_ci.cache_dirs(7)["gradle"])}))
    for held, kept in ((False, True), (True, False)):
        @asynccontextmanager
        async def lock(pid, held=held):
            yield held
        monkeypatch.setattr(flutter_host_ci, "flutter_cache_lock", lock)
        asyncio.run(host_ci_steps.sweep_orphans())
        assert rec.exists() is kept


def test_a_java_home_miss_is_asked_again(monkeypatch):
    """Review: a cached miss kept Flutter CI unavailable until a restart after installing a JDK."""
    import subprocess
    calls = []

    def run(*a, **k):
        calls.append(1)
        return subprocess.CompletedProcess(a, 1, "", "")
    monkeypatch.setattr(flutter_host_ci, "_JAVA_HOME_FOUND", None)
    monkeypatch.setattr(flutter_host_ci.subprocess, "run", run)
    flutter_host_ci._macos_java_home()
    flutter_host_ci._macos_java_home()
    if Path("/usr/libexec/java_home").exists():
        assert len(calls) == 2


def test_an_error_inside_one_record_does_not_stop_the_sweep(tmp_path, monkeypatch, cache_root):
    import json
    from app.services import factory_verify, host_ci_steps
    monkeypatch.setattr(host_ci_steps, "STEPS_DIR", tmp_path / "steps")
    (tmp_path / "steps").mkdir()
    for n in ("a", "b"):
        (tmp_path / "steps" / f"{n}.json").write_text(json.dumps(
            {"owner": n, "pgid": 999999, "cwd": str(tmp_path), "gradle_home": None}))
    seen = []

    def gone(owner):
        seen.append(owner)
        if owner == "a":
            raise RuntimeError("boom")
        return True
    monkeypatch.setattr(factory_verify, "owner_is_gone", gone)
    assert asyncio.run(host_ci_steps.sweep_orphans()) == 1       # "a" failed, "b" was still swept
    assert seen == ["a", "b"]
