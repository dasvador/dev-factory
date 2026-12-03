"""Queue-length autoscaling (autoscaler.py) and the fleet registry (worker_registry.py).

What these pin:
- demand is not a row count: one ticket per (repo, branch) at a time, so N queued tickets on
  one repo are one unit of work; cooldown / executor lock / global in-flight cap remove demand
- scale up launches the missing workers (bounded by step), counts launches in flight so it
  does not launch twice, and backs off after a failed launch
- scale down waits out the surplus window, then drains ONE idle, autoscaler-launched worker
  without local deployments — never a busy, operator-started or deployment-hosting one
- a drained worker claims nothing (both queues) and exits only when idle for two beats
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services import autoscaler as asc
from app.services import worker_registry as reg
from app.services.autoscaler import AutoscaleConfig, Autoscaler, QueueSnapshot, desired_workers

CFG = AutoscaleConfig(enabled=True, min_workers=0, max_workers=5, step=2, scale_down_after_seconds=300,
                      launch_timeout_seconds=120, launch_backoff_seconds=300)
R = lambda n: ("repo", f"git@x:{n}", "main")  # noqa: E731


# ------------------------------------------------------------------ demand ----

class TestDesiredWorkers:
    def test_empty_queue_wants_the_minimum(self):
        assert desired_workers(QueueSnapshot(), CFG)[0] == 0
        assert desired_workers(QueueSnapshot(), AutoscaleConfig(min_workers=1, max_workers=3))[0] == 1

    def test_ten_tickets_on_one_repo_are_one_unit_of_work(self):
        s = QueueSnapshot(queued_repo_keys=[R(1)] * 10, ticket_slots=1)
        d, why = desired_workers(s, CFG)
        assert d == 1
        assert "10 queued over 1 repo" in why

    def test_distinct_repos_divide_by_slots(self):
        s = QueueSnapshot(queued_repo_keys=[R(i) for i in range(7)], ticket_slots=3)
        assert desired_workers(s, CFG)[0] == 3          # ceil(7/3)

    def test_a_busy_repo_adds_no_new_demand(self):
        s = QueueSnapshot(queued_repo_keys=[R(1), R(1), R(2)], busy_repo_keys={R(1)}, processing=1, ticket_slots=1)
        assert desired_workers(s, CFG)[0] == 2          # 1 running + R(2) startable

    def test_ci_queue_alone_can_drive_scale(self):
        s = QueueSnapshot(ci_active=5, pipeline_slots=2)
        assert desired_workers(s, CFG)[0] == 3

    def test_cooldown_and_lock_keep_only_the_running_work(self):
        base = dict(queued_repo_keys=[R(i) for i in range(6)], processing=2, ticket_slots=1)
        d, why = desired_workers(QueueSnapshot(**base, cooldown=True), CFG)
        assert d == 2 and "cooldown" in why
        d, why = desired_workers(QueueSnapshot(**base, executor_locked=True), CFG)
        assert d == 2 and "locked" in why

    def test_global_inflight_cap_bounds_ticket_parallelism(self):
        s = QueueSnapshot(queued_repo_keys=[R(i) for i in range(9)], ticket_slots=1, max_inflight=4)
        d, why = desired_workers(s, CFG)
        assert d == 4 and "FACTORY_LLM_MAX_INFLIGHT=4" in why

    def test_clamped_to_max(self):
        s = QueueSnapshot(queued_repo_keys=[R(i) for i in range(50)], ticket_slots=1)
        d, why = desired_workers(s, CFG)
        assert d == 5 and "clamped 50→5" in why


# ------------------------------------------------------------------ fleet rows ----

def row(wid, *, role="worker", state="running", managed=True, t=0, p=0, d=0, uptime=100, port=None):
    return {"worker_id": wid, "role": role, "state": state, "managed": managed, "active_tickets": t,
            "active_pipelines": p, "local_deploys": d, "uptime": uptime, "port": port}


def test_capacity_counts_queue_runners_that_are_not_leaving():
    rows = [row("a"), row("b", role="all"), row("s", role="scheduler"), row("c", state="draining")]
    assert [r["worker_id"] for r in asc.capacity_rows(rows)] == ["a", "b"]


def test_drain_candidate_is_idle_managed_and_hosts_nothing():
    rows = [row("busy", t=1), row("ci", p=1), row("deploys", d=1), row("manual", managed=False),
            row("all", role="all"), row("old", uptime=900), row("young", uptime=50)]
    assert asc.drain_candidate(rows)["worker_id"] == "young"
    assert asc.drain_candidate([row("busy", t=1), row("ci", p=1)]) is None
    # local deployments no longer pin a worker — they are host services that outlive it
    assert asc.drain_candidate([row("deploys", d=1)])["worker_id"] == "deploys"


# ------------------------------------------------------------------ decisions ----

class FakeProvider:
    def __init__(self, fail=False):
        self.launched = []
        self.fail = fail
        self.rc = {}

    def launch(self, wid, taken):
        if self.fail:
            raise RuntimeError("no free port")
        port = 8900 + len(self.launched)
        assert port not in set(taken)
        self.launched.append(wid)
        return asc.Launch(wid, 1000 + len(self.launched), port, deadline=clock.now + 120)

    def exited(self, launch):
        return self.rc.get(launch.worker_id)

    def kill(self, launch):
        pass


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


clock = Clock()


@pytest.fixture
def scaler(monkeypatch):
    clock.now = 1000.0
    events = []
    monkeypatch.setattr(asc, "record_event", AsyncMock(side_effect=lambda a, **k: events.append((a, k))))
    drains = []

    async def fake_drain(wid, reason):
        drains.append(wid)
        return True

    monkeypatch.setattr(reg, "request_drain", fake_drain)
    s = Autoscaler(CFG, FakeProvider(), clock=clock)
    s.events, s.drains = events, drains
    return s


def _decide(s, snap, rows):
    return asyncio.run(s.decide(snap, rows))


def test_scale_up_launches_the_missing_workers_bounded_by_step(scaler):
    snap = QueueSnapshot(queued_repo_keys=[R(i) for i in range(4)], ticket_slots=1)
    out = _decide(scaler, snap, [row("w1")])
    assert out["action"] == "launch" and len(out["workers"]) == 2          # want 4, have 1, step 2
    assert [e[0] for e in scaler.events] == ["launch", "launch"]


def test_launches_in_flight_are_not_launched_twice(scaler):
    snap = QueueSnapshot(queued_repo_keys=[R(1), R(2)], ticket_slots=1)
    _decide(scaler, snap, [])
    out = _decide(scaler, snap, [])                                         # not joined yet
    assert out["action"] == "hold" and len(scaler.provider.launched) == 2


def test_a_joined_launch_counts_as_live(scaler):
    snap = QueueSnapshot(queued_repo_keys=[R(1)], ticket_slots=1)
    _decide(scaler, snap, [])
    wid = scaler.provider.launched[0]
    out = _decide(scaler, snap, [row(wid)])
    assert out["live"] == 1 and out["launching"] == 0 and out["action"] == "hold"


def test_a_launch_that_never_joins_is_killed_recorded_and_backs_off(scaler):
    snap = QueueSnapshot(queued_repo_keys=[R(1)], ticket_slots=1)
    _decide(scaler, snap, [])
    clock.now += 121
    out = _decide(scaler, snap, [])
    assert ("launch_failed" in [e[0] for e in scaler.events])
    assert out["action"] == "hold" and "backoff" in out["reason"]
    assert len(scaler.provider.launched) == 1
    clock.now += 301
    assert _decide(scaler, snap, [])["action"] == "launch"


def test_a_launch_whose_process_exited_fails_at_once(scaler):
    snap = QueueSnapshot(queued_repo_keys=[R(1)], ticket_slots=1)
    _decide(scaler, snap, [])
    scaler.provider.rc[scaler.provider.launched[0]] = 1
    _decide(scaler, snap, [])
    assert [e for e in scaler.events if e[0] == "launch_failed"][0][1]["reason"].startswith("exited rc=1")


def test_a_launcher_error_backs_off(monkeypatch, scaler):
    scaler.provider = FakeProvider(fail=True)
    out = _decide(scaler, QueueSnapshot(queued_repo_keys=[R(1)], ticket_slots=1), [])
    assert out["action"] == "hold" and scaler.events[0][0] == "launch_failed"
    assert _decide(scaler, QueueSnapshot(queued_repo_keys=[R(1)], ticket_slots=1), [])["reason"].startswith("launch backoff")


def test_scale_down_waits_out_the_surplus_window_then_drains_one(scaler):
    rows = [row("w1", uptime=500), row("w2", uptime=60), row("w3", uptime=70)]
    out = _decide(scaler, QueueSnapshot(), rows)
    assert out["action"] == "hold" and "surplus for 0s" in out["reason"]
    clock.now += 299
    assert _decide(scaler, QueueSnapshot(), rows)["action"] == "hold"
    clock.now += 2
    out = _decide(scaler, QueueSnapshot(), rows)
    assert out["action"] == "drain" and scaler.drains == ["w2"]          # one, the youngest
    # the window starts over: the next drain needs another full window
    clock.now += 10
    assert _decide(scaler, QueueSnapshot(), rows)["action"] == "hold"


def test_a_returning_burst_resets_the_surplus_window(scaler):
    rows = [row("w1"), row("w2")]
    _decide(scaler, QueueSnapshot(), rows)
    clock.now += 200
    _decide(scaler, QueueSnapshot(queued_repo_keys=[R(1), R(2), R(3), R(4), R(5), R(6)]), rows)
    clock.now += 200
    assert _decide(scaler, QueueSnapshot(), rows)["action"] == "hold"


def test_scale_down_never_takes_busy_or_hosting_or_manual_workers(scaler):
    rows = [row("busy", t=1), row("ci", p=1), row("manual", managed=False)]
    _decide(scaler, QueueSnapshot(), rows)
    clock.now += 301
    out = _decide(scaler, QueueSnapshot(), rows)
    assert out["action"] == "hold" and "no idle autoscaler-launched worker" in out["reason"]
    assert scaler.drains == []


def test_scale_down_respects_the_minimum(scaler):
    scaler.cfg = AutoscaleConfig(enabled=True, min_workers=2, max_workers=5, scale_down_after_seconds=0)
    out = _decide(scaler, QueueSnapshot(), [row("w1"), row("w2")])
    assert out["desired"] == 2 and out["action"] == "hold" and scaler.drains == []


# ------------------------------------------------------------------ launcher ----

def test_the_child_is_a_managed_worker_and_never_an_autoscaler(tmp_path):
    p = asc.LocalProcessProvider(CFG, python="/py", cwd=tmp_path)
    env = p.child_env("auto-1", 8901, base={"FACTORY_ROLE": "scheduler", "FACTORY_AUTOSCALE": "on",
                                            "FACTORY_WORKER_ID": "sched-1", "MYSQL_HOST": "h"})
    assert env["FACTORY_ROLE"] == "worker" and env["FACTORY_WORKER_ID"] == "auto-1"
    assert env["FACTORY_AUTOSCALE_MANAGED"] == "1" and env["FACTORY_PORT"] == "8901"
    assert "FACTORY_AUTOSCALE" not in env and env["MYSQL_HOST"] == "h"
    assert p.argv(8901) == ["/py", "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8901"]


def test_port_picking_skips_taken_and_bound_ports(tmp_path, monkeypatch):
    p = asc.LocalProcessProvider(AutoscaleConfig(port_base=9100), cwd=tmp_path)
    monkeypatch.setattr(p, "port_free", lambda port: port != 9101)
    assert p.pick_port([9100]) == 9102


def test_config_from_env():
    cfg = AutoscaleConfig.from_env({"FACTORY_AUTOSCALE": "on", "FACTORY_AUTOSCALE_MIN": "2", "FACTORY_AUTOSCALE_MAX": "1"})
    assert cfg.enabled and cfg.min_workers == 2 and cfg.max_workers == 2      # max never below min
    assert not AutoscaleConfig.from_env({}).enabled


# ------------------------------------------------------------------ registry / drain ----

def test_should_exit_needs_two_draining_beats_and_nothing_held():
    idle = {"active_tickets": 0, "active_pipelines": 0, "local_deploys": 0}
    assert not reg.should_exit(1, idle)
    assert reg.should_exit(2, idle)
    assert not reg.should_exit(5, {**idle, "active_tickets": 1})
    assert not reg.should_exit(5, {**idle, "active_pipelines": 1})
    assert reg.should_exit(5, {**idle, "local_deploys": 1})      # deployments outlive the worker


def _beat(monkeypatch, state, load):
    monkeypatch.setattr(reg, "current_load", lambda: load)

    class Res:
        rowcount = 1

        def first(self):
            return (state,)

    monkeypatch.setattr(reg, "_exec", AsyncMock(return_value=Res()))
    monkeypatch.setattr(reg, "unregister", AsyncMock())


def test_a_draining_worker_exits_on_the_second_idle_beat(monkeypatch):
    idle = {"active_tickets": 0, "active_pipelines": 0, "local_deploys": 0}
    _beat(monkeypatch, "draining", idle)
    reg._state.update(draining=False, draining_beats=0, exiting=False)
    kills = []

    async def run(n):
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "call_later", lambda delay, fn, *a: kills.append(a))
        for _ in range(n):
            await reg.heartbeat()

    asyncio.run(run(1))
    assert reg.is_draining() and kills == []
    asyncio.run(run(1))
    assert kills and reg._state["exiting"]
    reg._state.update(draining=False, draining_beats=0, exiting=False)


def test_a_draining_worker_with_a_ticket_stays(monkeypatch):
    _beat(monkeypatch, "draining", {"active_tickets": 1, "active_pipelines": 0, "local_deploys": 0})
    reg._state.update(draining=False, draining_beats=0, exiting=False)
    kills = []

    async def run():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "call_later", lambda delay, fn, *a: kills.append(a))
        for _ in range(4):
            await reg.heartbeat()

    asyncio.run(run())
    assert kills == [] and reg.is_draining()
    reg._state.update(draining=False, draining_beats=0, exiting=False)


def test_draining_stops_both_claim_paths(monkeypatch):
    from app.services.ci_worker_service import ci_worker
    from app.services.ticket_executor import ticket_executor

    monkeypatch.setitem(reg._state, "draining", True)
    with patch("app.services.ticket_executor.async_session_maker") as t_db, \
         patch("app.services.ci_worker_service.async_session_maker") as c_db:
        asyncio.run(ticket_executor.process_pending_tickets())
        asyncio.run(ci_worker._process_pending_requests())
    t_db.assert_not_called()
    c_db.assert_not_called()


def test_the_autoscaler_is_a_singleton_job_and_off_by_default(monkeypatch):
    from app.services.scheduler import scheduler, setup_scheduler

    def jobs(role, autoscale):
        monkeypatch.setenv("FACTORY_ROLE", role)
        monkeypatch.setenv("CD_MODE", "local")
        monkeypatch.setenv("FACTORY_AUTOSCALE", autoscale)
        scheduler.remove_all_jobs()
        setup_scheduler()
        ids = {j.id for j in scheduler.get_jobs()}
        scheduler.remove_all_jobs()
        return ids

    assert "autoscaler" not in jobs("scheduler", "off")
    assert "autoscaler" in jobs("scheduler", "on")
    assert "autoscaler" not in jobs("worker", "on")
    assert "fleet_heartbeat" in jobs("worker", "off")


# ------------------------------------------------------------------ child reaping ----

def test_an_exited_child_is_waited_for_not_left_a_zombie(tmp_path):
    """A drained worker exits by itself; the scheduler must wait() for it. Measured: without
    this the clean exit stayed `<defunct>` under the scheduler."""
    import os
    import sys
    import time

    p = asc.LocalProcessProvider(AutoscaleConfig(port_base=9300), python=sys.executable, cwd=tmp_path)
    p.argv = lambda port: [sys.executable, "-c", "pass"]
    launch = p.launch("auto-z", [])
    deadline = time.time() + 10
    done = []
    while not done and time.time() < deadline:
        done = p.reap()
        time.sleep(0.05)
    assert done == [("auto-z", 0)]
    assert "auto-z" not in p.children
    with pytest.raises(ChildProcessError):
        os.waitpid(launch.pid, os.WNOHANG)      # already reaped: no zombie left


def test_the_decision_loop_reaps_every_tick(scaler):
    scaler.provider.reap = MagicMock(return_value=[("auto-x", 0)])
    _decide(scaler, QueueSnapshot(), [])
    scaler.provider.reap.assert_called_once()


# ------------------------------------------------------------------ the claim lock ----

class _FakeConn:
    def __init__(self, log, *, get=1, release_fails=False):
        self.log, self.get, self.release_fails = log, get, release_fails

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        self.log.append(("conn", sql))
        if "RELEASE_LOCK" in sql and self.release_fails:
            raise RuntimeError("connection lost")
        return MagicMock(scalar=lambda: self.get)

    async def invalidate(self):
        self.log.append(("conn", "INVALIDATE"))

    async def close(self):
        self.log.append(("conn", "CLOSE"))


class _FakeEngine:
    def __init__(self, conn):
        self.conn = conn

    async def connect(self):
        return self.conn


class _FakeSession:
    def __init__(self, engine, log):
        self.bind, self.log = engine, log

    async def execute(self, stmt, params=None):
        self.log.append(("session", str(stmt)))

    async def commit(self):
        self.log.append(("session", "COMMIT"))


def test_claim_lock_lives_on_its_own_connection_whatever_the_session_does():
    """The decision inside the lock commits; an AsyncSession then hands its connection back
    to the pool, so a session-scoped RELEASE_LOCK ran on another connection and the lock
    leaked (reproduced on MySQL). GET and RELEASE must be on one dedicated connection."""
    from app.services import ticket_claim

    log = []
    db = _FakeSession(_FakeEngine(_FakeConn(log)), log)

    async def use():
        async with ticket_claim.claim_lock(db) as held:
            assert held
            await db.execute("UPDATE tickets ...")
            await db.commit()

    asyncio.run(use())
    lock_sql = [(who, sql) for who, sql in log if "LOCK" in sql]
    assert [w for w, _ in lock_sql] == ["conn", "conn"]           # never through the session
    assert "GET_LOCK" in lock_sql[0][1] and "RELEASE_LOCK" in lock_sql[1][1]
    assert log[-1] == ("conn", "CLOSE")


def test_a_failed_release_drops_the_connection_instead_of_pooling_a_held_lock():
    from app.services import ticket_claim

    log = []
    db = _FakeSession(_FakeEngine(_FakeConn(log, release_fails=True)), log)

    async def use():
        async with ticket_claim.claim_lock(db) as held:
            assert held

    asyncio.run(use())
    assert ("conn", "INVALIDATE") in log and log[-1] == ("conn", "CLOSE")


def test_a_lock_held_elsewhere_is_not_released_on_the_dedicated_connection():
    from app.services import ticket_claim

    log = []
    db = _FakeSession(_FakeEngine(_FakeConn(log, get=0)), log)

    async def use():
        async with ticket_claim.claim_lock(db) as held:
            return held

    assert asyncio.run(use()) is False
    assert not any("RELEASE_LOCK" in sql for _, sql in log)


# ------------------------------------------------------------------ review fixes ----

def test_draining_workers_count_against_the_ceiling(scaler):
    """A worker kept up by its deployments is still a process on the host — counting only
    `running` let the fleet grow past max."""
    scaler.cfg = AutoscaleConfig(enabled=True, min_workers=0, max_workers=2, step=2)
    rows = [row("w1"), row("w2", state="draining", d=1)]
    out = _decide(scaler, QueueSnapshot(queued_repo_keys=[R(1), R(2), R(3)], ticket_slots=1), rows)
    assert out["action"] == "hold" and "at max 2 counting 1 draining" in out["reason"]
    assert scaler.provider.launched == []


def test_launches_stop_at_the_ceiling_even_with_a_big_step(scaler):
    scaler.cfg = AutoscaleConfig(enabled=True, min_workers=0, max_workers=3, step=5)
    out = _decide(scaler, QueueSnapshot(queued_repo_keys=[R(i) for i in range(9)], ticket_slots=1),
                  [row("w1"), row("w2", state="draining", d=1)])
    assert len(out["workers"]) == 1                     # 3 - (1 live + 1 draining)


def test_in_flight_model_work_keeps_a_drained_worker_up():
    idle = {"active_tickets": 0, "active_pipelines": 0, "local_deploys": 0, "active_llm": 0}
    assert reg.should_exit(2, idle)
    assert not reg.should_exit(2, {**idle, "active_llm": 1})


def test_a_draining_worker_leaves_already_queued_ci_requests_pending(monkeypatch):
    from app.services.ci_worker_service import ci_worker

    monkeypatch.setitem(reg._state, "draining", True)
    ci_worker._processing_requests.add(4242)
    with patch("app.services.ci_worker_service.async_session_maker") as db:
        asyncio.run(ci_worker._process_single_request(4242))
    db.assert_not_called()
    assert 4242 not in ci_worker._processing_requests


def test_the_selection_reads_a_fresh_snapshot_inside_the_lock():
    """REPEATABLE READ: reads before the lock fix the snapshot; the transaction must end
    before the lock or the REGISTERED list can predate the last holder's claim."""
    import inspect

    from app.services.ticket_executor import TicketExecutor

    src = inspect.getsource(TicketExecutor.process_pending_tickets)
    lock = src.index("async with ticket_claim.claim_lock(db)")
    assert "await db.commit()" in src[src.rindex("\n", 0, lock - 2) - 200:lock]


def test_the_autoscaler_tick_moves_waiting_tickets_on(monkeypatch):
    """With zero workers nothing else unblocks WAITING tickets, and the autoscaler would
    never see them as demand."""
    from app.services.ticket_executor import ticket_executor

    unblock = AsyncMock()
    monkeypatch.setattr(ticket_executor, "unblock_waiting_tickets", unblock)
    monkeypatch.setattr(asc, "read_snapshot", AsyncMock(return_value=QueueSnapshot()))
    monkeypatch.setattr(reg, "live_workers", AsyncMock(return_value=[]))
    monkeypatch.setattr(reg, "reap_stale", AsyncMock(return_value=0))
    s = Autoscaler(CFG, FakeProvider(), clock=clock)
    with patch("app.models.async_session_maker") as sm:
        sm.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
        sm.return_value.__aexit__ = AsyncMock(return_value=False)
        asyncio.run(s.run_once())
    unblock.assert_awaited_once()
