"""The workspace transport: what makes the sandbox container movable to another host.

`bind` must stay byte-for-byte the old behaviour (that is what runs locally), and
`volume` must never leak a host path into the container or a container path into the
factory. The patch round-trip is exercised against **real git repos** — it is the only
thing that carries a run's work back, so a fake would prove nothing.
"""
import asyncio
import os
import subprocess
from types import SimpleNamespace

import pytest

from app.services import sdk_phase
from sdk_executor import deps
from sdk_executor.container import ContainerConfig, SandboxContainer, build_create_args, build_exec_args
from sdk_executor.workspace import (
    WorkspaceTransport,
    apply_patch_argv,
    build_seed_copy_args,
    build_seed_create_args,
    build_volume_create_args,
    prepare_volume,
    remove_volume,
)

BIND = WorkspaceTransport()
VOL = WorkspaceTransport(mode="volume")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class _Rec:
    """Records docker argv; returns ok unless a pattern is marked to fail."""

    def __init__(self, fail_on: str = "", stdout_for: dict = None):
        self.calls = []
        self.fail_on = fail_on
        self.stdout_for = stdout_for or {}

    async def __call__(self, *argv, timeout=None, stdin=None):
        self.calls.append(list(argv))
        joined = " ".join(argv)
        out = ""
        for needle, text in self.stdout_for.items():
            if needle in joined:
                out = text
        ok = not (self.fail_on and self.fail_on in joined)
        return SimpleNamespace(ok=ok, exit_code=0 if ok else 1, stdout=out, stderr="" if ok else "boom",
                               timed_out=False)


# ------------------------------------------------------------------ config ----

def test_bind_is_the_default_and_unknown_modes_fall_back_to_it():
    assert WorkspaceTransport.from_env({}).mode == "bind"
    assert WorkspaceTransport.from_env({"FACTORY_SDK_WORKSPACE_TRANSPORT": "volume"}).is_volume
    assert WorkspaceTransport.from_env({"FACTORY_SDK_WORKSPACE_TRANSPORT": "nfs"}).mode == "bind"
    t = WorkspaceTransport.from_env({"FACTORY_SDK_WORKSPACE_TRANSPORT": "volume",
                                     "FACTORY_SDK_WORKSPACE_CONTAINER_ROOT": "/srv/task/"})
    assert t.container_root == "/srv/task"


def test_volume_names_are_unique_and_docker_safe():
    a = VOL.volume_name("t99/1")
    b = VOL.volume_name("t99/1")
    assert a != b
    assert a.startswith("factory-ws-t99-1-")
    assert all(c.isalnum() or c in "_.-" for c in a)


# ------------------------------------------------------------------ paths ----

def test_bind_transport_is_path_identity():
    assert BIND.root_in_container("/host/ticket_1") == "/host/ticket_1"
    assert BIND.path_in_container("/host/ticket_1/main", "/host/ticket_1") == "/host/ticket_1/main"
    assert BIND.mount_args("/host/ticket_1") == ["-v", "/host/ticket_1:/host/ticket_1"]


def test_volume_transport_maps_host_paths_into_the_container():
    assert VOL.root_in_container("/host/ticket_1") == "/workspace"
    assert VOL.path_in_container("/host/ticket_1", "/host/ticket_1") == "/workspace"
    assert VOL.path_in_container("/host/ticket_1/main/src", "/host/ticket_1") == "/workspace/main/src"
    assert VOL.mount_args("/host/ticket_1", "vol1") == ["-v", "vol1:/workspace"]
    with pytest.raises(ValueError):
        VOL.path_in_container("/etc/passwd", "/host/ticket_1")
    with pytest.raises(ValueError):
        VOL.mount_args("/host/ticket_1")          # a volume name is not optional


# ------------------------------------------------------------------ argv ----

def test_create_args_bind_mode_is_unchanged():
    args = build_create_args(ContainerConfig(), "c1", "/host/t/main", "/host/t")
    assert "-v" in args and "/host/t:/host/t" in args
    assert args[args.index("-w") + 1] == "/host/t/main"


def test_create_args_volume_mode_carries_no_host_path():
    args = build_create_args(ContainerConfig(), "c1", "/host/t/main", "/host/t", transport=VOL, volume="vol1")
    assert "vol1:/workspace" in args
    assert not any(a.startswith("/host/t:") for a in args)
    assert args[args.index("-w") + 1] == "/workspace/main"
    assert "--network" in args and args[args.index("--network") + 1] == "none"


def test_docker_host_sends_every_call_to_another_daemon():
    cfg = ContainerConfig(docker_host="tcp://10.0.0.9:2376")
    assert cfg.docker_argv == ["docker", "-H", "tcp://10.0.0.9:2376"]
    create = build_create_args(cfg, "c1", "/host/t", None, transport=VOL, volume="v")
    assert create[:3] == ["docker", "-H", "tcp://10.0.0.9:2376"]
    ex = build_exec_args(cfg, "c1", ["ls"], cwd="/workspace", timeout_seconds=5)
    assert ex[:4] == ["docker", "-H", "tcp://10.0.0.9:2376", "exec"]


def test_config_reads_the_remote_daemon_from_env():
    cfg = ContainerConfig.from_env({"FACTORY_SDK_SANDBOX_DOCKER_HOST": "ssh://build-3"})
    assert cfg.docker_host == "ssh://build-3"
    assert ContainerConfig.from_env({}).docker_argv == ["docker"]


# ------------------------------------------------------------------ seeding ----

def test_prepare_volume_creates_seeds_chowns_and_always_removes_the_seed():
    rec = _Rec()
    _run(prepare_volume(rec, ["docker"], VOL, volume="v1", host_mount_root="/host/t", image="img", uid="1000"))
    joined = [" ".join(c) for c in rec.calls]
    assert joined[0] == "docker volume create --label factory.sdk-workspace=1 v1"
    assert "create --name v1-seed" in joined[1] and "--cap-add CHOWN" in joined[1]
    assert joined[1].endswith("img chown -R 1000:1000 /workspace")
    assert joined[2] == "docker cp /host/t/. v1-seed:/workspace"
    assert joined[3] == "docker start -a v1-seed"
    assert joined[4] == "docker rm -f v1-seed"


def test_prepare_volume_raises_when_the_copy_fails_but_still_removes_the_seed():
    rec = _Rec(fail_on="docker cp")
    with pytest.raises(RuntimeError, match="docker cp"):
        _run(prepare_volume(rec, ["docker"], VOL, volume="v1", host_mount_root="/host/t", image="img"))
    assert " ".join(rec.calls[-1]) == "docker rm -f v1-seed"


def test_prepare_and_remove_are_no_ops_under_bind():
    rec = _Rec()
    _run(prepare_volume(rec, ["docker"], BIND, volume="", host_mount_root="/host/t", image="img"))
    _run(remove_volume(rec, ["docker"], BIND, volume=""))
    assert rec.calls == []


def test_remove_volume_never_raises_on_a_failed_rm():
    rec = _Rec(fail_on="volume rm")
    _run(remove_volume(rec, ["docker"], VOL, volume="v1"))        # must not raise
    assert " ".join(rec.calls[0]) == "docker volume rm -f v1"


def test_seed_argv_is_rejected_for_bind():
    with pytest.raises(ValueError):
        build_seed_create_args(["docker"], BIND, name="s", volume="v", image="img")


def test_seed_copy_copies_contents_not_the_directory():
    args = build_seed_copy_args(["docker"], VOL, name="s", host_mount_root="/host/t/")
    assert args[-2:] == ["/host/t/.", "s:/workspace"]


# ------------------------------------------------------------------ container ----

def test_container_resolves_paths_in_container_space_and_accepts_host_paths(tmp_path):
    ws = tmp_path / "ticket_1" / "main"
    ws.mkdir(parents=True)
    box = SandboxContainer(str(ws), ContainerConfig(), task_id="t1",
                           mount_root=str(tmp_path / "ticket_1"), transport=VOL, volume="v1")
    assert box.container_workspace == "/workspace/main"
    assert box.resolve_path("src/x.ts") == "/workspace/main/src/x.ts"
    assert box.resolve_path(str(ws / "src" / "x.ts")) == "/workspace/main/src/x.ts"   # host path tolerated
    assert box.resolve_path("/workspace/other/y.ts") == "/workspace/other/y.ts"
    with pytest.raises(ValueError):
        box.resolve_path("/etc/passwd")
    with pytest.raises(ValueError):
        box.resolve_path("../../../../etc/passwd")


def test_volume_transport_without_a_volume_name_is_a_wiring_bug(tmp_path):
    with pytest.raises(ValueError, match="volume name"):
        SandboxContainer(str(tmp_path), ContainerConfig(), transport=VOL)


def test_collect_patches_is_empty_under_bind(tmp_path):
    box = SandboxContainer(str(tmp_path), ContainerConfig())
    assert _run(box.collect_patches()) == {}


def test_collect_patches_asks_each_repo_for_a_binary_diff(tmp_path, monkeypatch):
    import sdk_executor.container as container_mod

    rec = _Rec(stdout_for={"for d in": "main\nconnected\n", "git diff --cached": "PATCH"})
    monkeypatch.setattr(container_mod, "docker_exec", lambda argv, **kw: rec(*argv, **kw))
    box = SandboxContainer(str(tmp_path), ContainerConfig(), transport=VOL, volume="v1")
    patches = _run(box.collect_patches())
    assert patches == {"main": "PATCH", "connected": "PATCH"}
    assert any("git add -A" in " ".join(c) for c in rec.calls)


def test_collect_patches_refuses_an_absurdly_large_patch(tmp_path, monkeypatch):
    import sdk_executor.container as container_mod

    rec = _Rec(stdout_for={"for d in": "main\n", "git diff --cached": "x" * 50})
    monkeypatch.setattr(container_mod, "docker_exec", lambda argv, **kw: rec(*argv, **kw))
    box = SandboxContainer(str(tmp_path), ContainerConfig(),
                           transport=WorkspaceTransport(mode="volume", max_patch_chars=10), volume="v1")
    with pytest.raises(RuntimeError, match="cap 10"):
        _run(box.collect_patches())


# ------------------------------------------------------------------ deps ----

def test_deps_install_mounts_the_same_volume(tmp_path):
    argv = deps.build_install_args(deps.DepsConfig(), "/host/t/main", "/host/t", ["npm", "ci"],
                                   transport=VOL, volume="v1")
    assert "v1:/workspace" in argv
    assert argv[argv.index("-w") + 1] == "/workspace/main"
    assert not any(a.startswith("/host/t:") for a in argv)


def test_deps_install_bind_mode_unchanged():
    argv = deps.build_install_args(deps.DepsConfig(), "/host/t/main", "/host/t", ["npm", "ci"])
    assert "/host/t:/host/t" in argv and argv[argv.index("-w") + 1] == "/host/t/main"


def test_volume_mode_always_installs_because_the_volume_starts_empty(tmp_path):
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / deps.MARKER_NAME).write_text(
        '{"lockfile_hash": "%s", "platform": "linux"}' % deps.lockfile_hash(tmp_path), encoding="utf-8")
    # the host marker says "ready" — irrelevant, the container works in a fresh volume
    assert deps.needs_install(tmp_path, host_system="Linux")[0] is False
    needed, reason = deps.needs_install(tmp_path, host_system="Linux", volume_mode=True)
    assert needed and "volume" in reason


def test_deps_config_reads_the_remote_daemon():
    cfg = deps.DepsConfig.from_env({"FACTORY_SDK_SANDBOX_DOCKER_HOST": "tcp://h:2375"})
    assert cfg.docker_argv == ["docker", "-H", "tcp://h:2375"]


# ------------------------------------------------------------------ the round trip ----

def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _repo(path):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@t")
    _git(path, "config", "user.name", "t")
    (path / "a.txt").write_text("one\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "base")
    return path


def test_a_real_patch_from_a_clone_applies_to_the_factorys_clone(tmp_path):
    """What the container does (`git add -A; git diff --cached --binary`) and what the
    factory does (`git apply`) must agree on new, changed and deleted files."""
    src = _repo(tmp_path / "in_container" / "main")
    (src / "a.txt").write_text("two\n", encoding="utf-8")
    (src / "new" / "deep").mkdir(parents=True)
    (src / "new" / "deep" / "b.ts").write_text("export const b = 1;\n", encoding="utf-8")
    (src / "gone.txt").write_text("x\n", encoding="utf-8")
    _git(src, "add", "-A")
    _git(src, "commit", "-qm", "second")
    (src / "gone.txt").unlink()
    _git(src, "add", "-A")
    patch = subprocess.run(["git", "-C", str(src), "diff", "--cached", "--binary", "--no-color"],
                           check=True, capture_output=True, text=True).stdout

    dest = tmp_path / "on_host" / "main"
    subprocess.run(["git", "clone", "-q", str(src), str(dest)], check=True, capture_output=True)
    _git(dest, "reset", "-q", "--hard", "HEAD")
    proc = subprocess.run(apply_patch_argv(str(dest)), input=patch, text=True, capture_output=True)
    assert proc.returncode == 0, proc.stderr
    assert (dest / "a.txt").read_text() == "two\n"
    assert not (dest / "gone.txt").exists()


def test_apply_workspace_patches_writes_the_patch_next_to_the_session_log(tmp_path):
    repo = _repo(tmp_path / "ws" / "main")
    (repo / "a.txt").write_text("changed\n", encoding="utf-8")
    _git(repo, "add", "-A")
    patch = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--binary"],
                           check=True, capture_output=True, text=True).stdout
    _git(repo, "reset", "-q", "--hard", "HEAD")          # host clone is back at base

    events = []
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    err = _run(sdk_phase.apply_workspace_patches(
        {"main": patch}, mount_root=str(tmp_path / "ws"), log_dir=log_dir,
        emit=lambda k, d: events.append((k, d))))
    assert err is None
    assert (repo / "a.txt").read_text() == "changed\n"
    assert (log_dir / "patches" / "main.patch").read_text() == patch
    assert events[0][0] == "workspace_applied" and events[0][1]["applied"] == ["main"]


def test_apply_failure_is_reported_as_a_reason_not_swallowed(tmp_path):
    repo = _repo(tmp_path / "ws" / "main")
    events = []
    bad = "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -9,1 +9,1 @@\n-nope\n+yes\n"
    err = _run(sdk_phase.apply_workspace_patches(
        {"main": bad}, mount_root=str(tmp_path / "ws"), log_dir=tmp_path / "log",
        emit=lambda k, d: events.append((k, d))))
    assert err and "main" in err
    assert events[0][1]["failed"]


def test_no_patches_means_nothing_to_do(tmp_path):
    assert _run(sdk_phase.apply_workspace_patches({}, mount_root=str(tmp_path), log_dir=tmp_path, emit=lambda *a: None)) is None


# ------------------------------------------------------------------ the bridge ----


def _pin_container_backend(monkeypatch):
    """These tests are about the volume/bind plumbing on the container backend. Without this
    they ran `resolve_backend()` against the machine's real Docker: on a host without it (or
    in the factory PR verification container) `auto` falls back to the host backend, no
    transport is chosen, and the tests failed for that reason alone (measured)."""
    async def container(environ=None):
        return "container", "pinned by test"
    monkeypatch.setattr(sdk_phase, "resolve_backend", container)

def test_the_phase_prepares_the_volume_runs_and_discards_it(monkeypatch, tmp_path):
    monkeypatch.setenv("FACTORY_EXECUTOR_MODE", "sdk")
    _pin_container_backend(monkeypatch)
    monkeypatch.setenv("FACTORY_SDK_WORKSPACE_TRANSPORT", "volume")
    monkeypatch.setenv("FACTORY_SDK_DEPS_PREP", "off")
    monkeypatch.setattr(sdk_phase.claude_pty_runtime, "SESSION_LOG_DIR", tmp_path / "sessions")
    # make the ticket layout real, so mount_root is `ticket_5/` and the patch key is `main`
    from app.services import sandbox_runner
    monkeypatch.setattr(sandbox_runner.workspace_paths, "ISOLATED_WORKSPACES_DIR", tmp_path)

    order = []
    repo = _repo(tmp_path / "ticket_5" / "main")
    (repo / "a.txt").write_text("from the sandbox\n", encoding="utf-8")
    _git(repo, "add", "-A")
    patch = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--binary"],
                           check=True, capture_output=True, text=True).stdout
    _git(repo, "reset", "-q", "--hard", "HEAD")

    async def fake_prepare(transport, *, volume, mount_root, emit):
        order.append(("prepare", volume, mount_root))

    async def fake_discard(transport, *, volume, emit):
        order.append(("discard", volume))

    async def fake_run_task(prompt, workspace, **kw):
        order.append(("task", kw.get("transport").mode, kw.get("volume")))
        return SimpleNamespace(success=True, summary="done", subtype="success", num_turns=2, total_cost_usd=0.1,
                               duration_ms=5, session_id="s", stop_reason="end_turn", tool_calls=[], errors=[],
                               stderr_tail=[], container_name="c", workspace_patches={"main": patch})

    monkeypatch.setattr(sdk_phase, "prepare_workspace_volume", fake_prepare)
    monkeypatch.setattr(sdk_phase, "discard_workspace_volume", fake_discard)

    result = _run(sdk_phase.run_sdk_execute_phase(
        phase_name="execute_ticket", prompt="p", model=None, cwd=str(repo), ticket_id=5,
        timeout_seconds=30, run_task=fake_run_task))

    assert result.status == "success"
    assert [o[0] for o in order] == ["prepare", "task", "discard"]
    assert order[0][1] == order[2][1] and order[0][1].startswith("factory-ws-t5-")
    assert order[1][1] == "volume"
    # the model's edit reached the factory's clone
    assert (repo / "a.txt").read_text() == "from the sandbox\n"


def test_a_volume_that_cannot_be_prepared_fails_the_phase_instead_of_running_empty(monkeypatch, tmp_path):
    monkeypatch.setenv("FACTORY_EXECUTOR_MODE", "sdk")
    _pin_container_backend(monkeypatch)
    monkeypatch.setenv("FACTORY_SDK_WORKSPACE_TRANSPORT", "volume")
    monkeypatch.setattr(sdk_phase.claude_pty_runtime, "SESSION_LOG_DIR", tmp_path / "sessions")
    ran = []

    async def boom(transport, *, volume, mount_root, emit):
        raise RuntimeError("docker cp into the workspace volume failed")

    async def fake_discard(transport, *, volume, emit):
        ran.append("discard")

    async def fake_run_task(prompt, workspace, **kw):
        ran.append("task")
        raise AssertionError("the task must not start without a workspace")

    monkeypatch.setattr(sdk_phase, "prepare_workspace_volume", boom)
    monkeypatch.setattr(sdk_phase, "discard_workspace_volume", fake_discard)
    result = _run(sdk_phase.run_sdk_execute_phase(
        phase_name="execute_ticket", prompt="p", model=None, cwd=str(tmp_path), ticket_id=6,
        timeout_seconds=30, run_task=fake_run_task))
    assert result.status == "failed" and "volume preparation failed" in result.failure_reason
    assert ran == ["discard"]


def test_bind_mode_never_touches_volumes(monkeypatch, tmp_path):
    monkeypatch.setenv("FACTORY_EXECUTOR_MODE", "sdk")
    _pin_container_backend(monkeypatch)
    monkeypatch.delenv("FACTORY_SDK_WORKSPACE_TRANSPORT", raising=False)
    monkeypatch.setenv("FACTORY_SDK_DEPS_PREP", "off")
    monkeypatch.setattr(sdk_phase.claude_pty_runtime, "SESSION_LOG_DIR", tmp_path / "sessions")

    async def fail(*a, **kw):
        raise AssertionError("bind mode must not prepare a volume")

    monkeypatch.setattr(sdk_phase, "prepare_workspace_volume", fail)

    async def fake_run_task(prompt, workspace, **kw):
        assert kw["transport"].mode == "bind" and kw["volume"] == ""
        return SimpleNamespace(success=True, summary="ok", subtype="success", num_turns=1, total_cost_usd=0.0,
                               duration_ms=1, session_id="s", stop_reason="end_turn", tool_calls=[], errors=[],
                               stderr_tail=[], container_name="c", workspace_patches={})

    result = _run(sdk_phase.run_sdk_execute_phase(
        phase_name="execute_ticket", prompt="p", model=None, cwd=str(tmp_path), ticket_id=7,
        timeout_seconds=30, run_task=fake_run_task))
    assert result.status == "success"
