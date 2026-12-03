"""SDK tool containers (`sleep infinity`) a killed factory process left running are swept —
and only those (2026-10-16: three left by kill -9 tests stayed up for hours, each still
mounting its ticket's clone, while the re-claimed run had started a second one)."""
import asyncio
import inspect
import os
import socket
import subprocess

from app.services import sdk_phase
from sdk_executor import container


def _dead_pid() -> int:
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


class _Res:
    def __init__(self, exit_code=0, stdout=""):
        self.exit_code, self.stdout, self.stderr, self.timed_out = exit_code, stdout, "", False


def test_every_tool_container_carries_its_owner():
    argv = container.build_create_args(container.ContainerConfig.from_env(), "n", "/ws")
    assert f"{container.OWNER_LABEL}={socket.gethostname()}:{os.getpid()}" in argv
    assert f"{container.SANDBOX_LABEL}=1" in argv


def test_only_a_dead_owners_tool_containers_are_removed(monkeypatch):
    monkeypatch.delenv("FACTORY_SDK_BACKEND", raising=False)
    host = socket.gethostname()
    listing = "\n".join([
        f"aaa {host}:{_dead_pid()}",          # this host, process gone → orphan
        f"bbb {host}:{os.getpid()}",          # this host, alive (a sibling's live run) → kept
        f"ccc other-host:{_dead_pid()}",      # another host's → never judged from here
        "ddd ",                               # made before the owner label → left alone
    ])
    calls = []

    async def docker_exec(argv, timeout=None):
        calls.append(list(argv))
        return _Res(stdout=listing) if "ps" in argv else _Res()
    monkeypatch.setattr("sdk_executor.container.docker_exec", docker_exec)
    assert asyncio.run(sdk_phase.sweep_orphan_tool_containers()) == 1
    assert [c[-1] for c in calls if c[-3:-1] == ["rm", "-f"]] == ["aaa"]
    assert any(f"label={container.SANDBOX_LABEL}=1" in c for c in calls[0])
    assert any(container.OWNER_LABEL in a for a in calls[0])


def test_the_tool_sweep_never_raises_and_says_so_once(monkeypatch, caplog):
    monkeypatch.delenv("FACTORY_SDK_BACKEND", raising=False)

    async def boom(argv, timeout=None):
        raise OSError("no docker")
    monkeypatch.setattr("sdk_executor.container.docker_exec", boom)
    monkeypatch.setattr(sdk_phase, "_last_tool_sweep_error", None)
    with caplog.at_level("WARNING", logger=sdk_phase.logger.name):
        for _ in range(3):
            assert asyncio.run(sdk_phase.sweep_orphan_tool_containers()) == 0
    assert sum("tool container orphan sweep skipped" in r.message for r in caplog.records) == 1


def test_a_bad_sandbox_setting_does_not_fail_startup(monkeypatch):
    monkeypatch.delenv("FACTORY_SDK_BACKEND", raising=False)
    monkeypatch.setenv("FACTORY_SDK_SANDBOX_EXEC_TIMEOUT", "10m")
    assert asyncio.run(sdk_phase.sweep_orphan_tool_containers()) == 0


def test_the_local_backend_makes_none_so_sweeps_none(monkeypatch):
    called = []

    async def docker_exec(argv, timeout=None):
        called.append(argv)
        return _Res()
    monkeypatch.setattr("sdk_executor.container.docker_exec", docker_exec)
    monkeypatch.setenv("FACTORY_SDK_BACKEND", "local")
    assert asyncio.run(sdk_phase.sweep_orphan_tool_containers()) == 0 and called == []


def test_startup_sweeps_tool_containers_for_every_role():
    """Every role, not only the host owner: a worker's runs are on its own process."""
    from app import main
    src = inspect.getsource(main.lifespan)
    assert src.index("sdk_phase.sweep_orphan_tool_containers()") < src.index("if _host_owner:")
