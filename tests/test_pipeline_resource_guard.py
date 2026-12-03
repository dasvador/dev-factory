"""Resource guards around the post-commit pipeline's test step.

Both guards exist because of one measured incident (2026-07-28): a single full
`npm test` over minnanocare-jp (6,419 tests) on the factory host wedged the box —
systemd and sshd stopped answering and it had to be rebooted. The host is
4 vCPU / 16 GiB with **no swap**, so memory pressure has no soft-degradation window.

Neither guard is sufficient alone: capping jest workers still lets N pipelines each
spawn their own capped set, and capping pipelines still lets each one spawn
`cpu_count - 1` workers. These tests pin both.
"""

import asyncio

import pytest

from app.services import ci_worker_service
from app.services.post_commit_pipeline import FRAMEWORK_COMMANDS


# --- guard 1: jest worker cap -------------------------------------------------

@pytest.mark.parametrize("framework", ["react", "react_native", "node_api"])
def test_jest_frameworks_cap_worker_count(framework):
    """Every jest-backed framework must pass an explicit --maxWorkers.

    Without it jest picks `cpu_count - 1`, which is what the incident ran with.
    """
    cmd = FRAMEWORK_COMMANDS[framework]["test"]
    assert any(a.startswith("--maxWorkers=") for a in cmd), (
        f"{framework} test command has no --maxWorkers cap: {cmd}"
    )
    worker_arg = next(a for a in cmd if a.startswith("--maxWorkers="))
    assert int(worker_arg.split("=", 1)[1]) <= 2, (
        f"{framework} allows too many jest workers: {worker_arg}"
    )


def test_npm_test_passes_flags_through_to_jest():
    """`npm test` needs the `--` separator or the flags go to npm, not jest.

    Silent failure mode: npm swallows the args, jest runs unbounded, and nothing
    in the output says the cap was ignored.
    """
    for framework in ("react", "node_api"):
        cmd = FRAMEWORK_COMMANDS[framework]["test"]
        assert cmd[:2] == ["npm", "test"], cmd
        sep = cmd.index("--")
        assert any(a.startswith("--maxWorkers=") for a in cmd[sep + 1:]), (
            f"{framework}: --maxWorkers must come after the '--' separator: {cmd}"
        )


# --- guard 2: concurrent pipeline cap ----------------------------------------

@pytest.mark.asyncio
async def test_pipelines_do_not_exceed_concurrency_limit(monkeypatch):
    """More claimed requests than slots must WAIT, not run in parallel."""
    monkeypatch.setattr(ci_worker_service, "PIPELINE_CONCURRENCY", 2)

    worker = ci_worker_service.CIWorker()
    live = 0
    peak = 0

    async def fake_process(request_id: int):
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        await asyncio.sleep(0.01)
        live -= 1

    monkeypatch.setattr(worker, "_process_single_request", fake_process)

    await asyncio.gather(*(worker._run_pipeline_guarded(i) for i in range(6)))

    assert peak <= 2, f"{peak} pipelines ran at once, limit was 2"


@pytest.mark.asyncio
async def test_all_queued_pipelines_still_run(monkeypatch):
    """The cap must delay work, never drop it — the queue has to drain."""
    monkeypatch.setattr(ci_worker_service, "PIPELINE_CONCURRENCY", 2)

    worker = ci_worker_service.CIWorker()
    ran = []

    async def fake_process(request_id: int):
        await asyncio.sleep(0)
        ran.append(request_id)

    monkeypatch.setattr(worker, "_process_single_request", fake_process)

    await asyncio.gather(*(worker._run_pipeline_guarded(i) for i in range(6)))

    assert sorted(ran) == list(range(6))


@pytest.mark.asyncio
async def test_semaphore_is_bound_to_the_running_loop(monkeypatch):
    """Built lazily on first use.

    CIWorker is instantiated at import time, before the app's event loop exists, so
    constructing the Semaphore in __init__ would bind it to the wrong loop.
    """
    worker = ci_worker_service.CIWorker()
    assert worker._pipeline_sem is None

    async def fake_process(request_id: int):
        return None

    monkeypatch.setattr(worker, "_process_single_request", fake_process)
    await worker._run_pipeline_guarded(1)

    assert worker._pipeline_sem is not None
