"""CI containers a dead factory process left running are swept at startup — and only those
(2026-10-09 review: an orphaned Flutter step overlapped the re-queued run on the Gradle cache)."""
import asyncio
import os
import socket
import subprocess

from app.services import ci_sandbox


def _dead_pid() -> int:
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


class _Res:
    def __init__(self, exit_code=0, stdout=""):
        self.exit_code, self.stdout, self.stderr, self.timed_out = exit_code, stdout, "", False


def test_only_a_dead_owners_containers_are_removed(monkeypatch):
    host = socket.gethostname()
    listing = "\n".join([
        f"aaa {host}:{_dead_pid()}",          # this host, process gone → orphan
        f"bbb {host}:{os.getpid()}",          # this host, alive (a sibling / us) → kept
        f"ccc other-host:{_dead_pid()}",      # another host's → never judged from here
        "ddd ",                               # made before the owner label → left alone
    ])
    calls = []

    async def docker_exec(argv, timeout=None):
        calls.append(list(argv))
        return _Res(stdout=listing) if "ps" in argv else _Res()
    monkeypatch.setattr("sdk_executor.container.docker_exec", docker_exec)
    assert asyncio.run(ci_sandbox.sweep_orphans()) == 1
    removed = [c[-1] for c in calls if c[-3:-1] == ["rm", "-f"]]
    assert removed == ["aaa"]
    assert any(f"label={ci_sandbox.CI_LABEL}=1" in c for c in calls[0])


def test_the_sweep_never_raises(monkeypatch):
    async def boom(argv, timeout=None):
        raise OSError("no docker")
    monkeypatch.setattr("sdk_executor.container.docker_exec", boom)
    assert asyncio.run(ci_sandbox.sweep_orphans()) == 0


def test_every_ci_container_carries_its_owner():
    from sdk_executor.container import ContainerConfig
    argv = ci_sandbox.build_run_args(ContainerConfig.from_env(), name="n", mount_root="/ws", cwd="/ws",
                                     cmd=["true"], network="none", timeout_seconds=5, env={})
    assert f"{ci_sandbox.CI_OWNER_LABEL}={socket.gethostname()}:{os.getpid()}" in argv




def test_a_bad_sandbox_setting_does_not_fail_startup(monkeypatch):
    """Review: FACTORY_SDK_SANDBOX_EXEC_TIMEOUT=10m raised out of the sweep and the lifespan died."""
    monkeypatch.setenv("FACTORY_SDK_SANDBOX_EXEC_TIMEOUT", "10m")
    assert asyncio.run(ci_sandbox.sweep_orphans()) == 0


def test_every_instance_sweeps_periodically_within_the_ci_lease(monkeypatch):
    """A worker that died while the host owner lived kept its containers until the next
    restart. The sweep is a LOCAL job (every role) and runs before the dead owner's lease
    expires and its request is re-claimed."""
    from app.services import scheduler as sched
    from app.services.ticket_claim import DEFAULT_LEASE_SECONDS
    added = {}
    monkeypatch.setattr(sched.scheduler, "add_job", lambda fn, **kw: added.setdefault(kw["id"], (fn, kw)))
    sched._add_local_jobs()
    fn, kw = added["ci_orphan_sweep"]
    called = []

    async def containers():
        called.append("containers")

    async def host_steps():
        called.append("host_steps")
    monkeypatch.setattr(ci_sandbox, "sweep_orphans_periodic", containers)
    from app.services import host_ci_steps
    monkeypatch.setattr(host_ci_steps, "sweep_orphans", host_steps)

    async def tools():
        called.append("tools")
    from app.services import sdk_phase
    monkeypatch.setattr(sdk_phase, "sweep_orphan_tool_containers", tools)
    asyncio.run(fn())
    # the CI containers, the host CI steps AND the SDK tool containers
    assert called == ["containers", "host_steps", "tools"]
    assert kw["trigger"].interval.total_seconds() == ci_sandbox.sweep_interval_seconds()
    assert kw.get("max_instances") == 1


def test_the_interval_beats_the_earliest_reclaim_for_every_lease():
    """Review: a fixed 60 s lost to a 60 s lease. The owner renews every lease/3, so its request
    can be re-claimed 2/3 of a lease after death; the sweep (+15 s `docker ps`) must land first."""
    from app.services.ticket_claim import MIN_LEASE_SECONDS, lease_seconds
    for raw in (str(MIN_LEASE_SECONDS), "90", "300", "1800"):
        env = {"FACTORY_TICKET_LEASE_SECONDS": raw}
        assert ci_sandbox.sweep_interval_seconds(env) + 15 < lease_seconds(env) * 2 / 3, raw


def test_startup_sweep_runs_for_every_role_before_the_ci_worker_resets_its_rows():
    """Review: a worker restarted under the same FACTORY_WORKER_ID resets its own TESTING rows at
    once (no lease wait) — the sweep has to run first, and not only on the host owner."""
    import inspect
    from app import main
    src = inspect.getsource(main.lifespan)
    sweep = src.index("ci_sandbox.sweep_orphans()")
    assert sweep < src.index("if _host_owner:") < src.index("await ci_worker.start()")


def test_periodic_sweep_is_off_for_the_local_backend(monkeypatch):
    called = []

    async def fake():
        called.append(1)
        return 0
    monkeypatch.setattr(ci_sandbox, "sweep_orphans", fake)
    monkeypatch.setenv("FACTORY_CI_BACKEND", "local")
    assert asyncio.run(ci_sandbox.sweep_orphans_periodic()) == 0 and called == []
    monkeypatch.setenv("FACTORY_CI_BACKEND", "auto")
    asyncio.run(ci_sandbox.sweep_orphans_periodic())
    assert called == [1]


def test_a_repeating_failure_is_logged_once(monkeypatch, caplog):
    async def boom(argv, timeout=None):
        raise OSError("no docker")
    monkeypatch.setattr("sdk_executor.container.docker_exec", boom)
    monkeypatch.setattr(ci_sandbox, "_last_sweep_error", None)
    with caplog.at_level("WARNING", logger=ci_sandbox.logger.name):
        for _ in range(3):
            asyncio.run(ci_sandbox.sweep_orphans())
    assert sum("orphan sweep skipped" in r.message for r in caplog.records) == 1


def test_a_failure_is_reported_again_after_a_success(monkeypatch, caplog):
    """The common failures (no docker, daemon down, timeout) are an exit code, not an
    exception — and a recovery resets the once-only state so the next outage is logged."""
    state = {"rc": 1}

    async def docker_exec(argv, timeout=None):
        return _Res(exit_code=state["rc"])
    monkeypatch.setattr("sdk_executor.container.docker_exec", docker_exec)
    monkeypatch.setattr(ci_sandbox, "_last_sweep_error", None)
    with caplog.at_level("WARNING", logger=ci_sandbox.logger.name):
        asyncio.run(ci_sandbox.sweep_orphans())
        asyncio.run(ci_sandbox.sweep_orphans())
        state["rc"] = 0
        asyncio.run(ci_sandbox.sweep_orphans())
        state["rc"] = 1
        asyncio.run(ci_sandbox.sweep_orphans())
    assert sum("orphan sweep skipped" in r.message for r in caplog.records) == 2
