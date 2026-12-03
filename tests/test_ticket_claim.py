"""티켓 선점이 **데이터베이스의 판정**이라는 것을 못박는다.

지금까지 선택 루프는 `REGISTERED` 를 읽고 → 판단하고 → `PROCESSING` 을 썼다. 한 프로세스
안에서는 `_process_pending_lock` 과 `_processing_ticket_ids` 가 그 사이를 막아 주지만,
**인스턴스가 둘이면 같은 티켓이 두 번 실행된다** — 같은 브랜치에 두 번 커밋하고, 진 쪽의 30분
작업은 push 에서 폐기된다.

이 파일이 지키는 것 셋:

1. 조건부 UPDATE(`WHERE status='REGISTERED'`)가 선점이다 — `rowcount` 가 승패를 말하고,
   **지는 것은 정상**이다(에러가 아니다).
2. 결정 구간만 잡는 짧은 advisory lock — 저장소 직렬화는 여러 행에 걸친 판단이라 한 행의
   WHERE 절에 넣을 수 없다. 락을 못 잡으면 이번 tick 을 넘긴다.
3. 임대(lease). 죽은 워커의 `PROCESSING` 을 되돌릴 수 있는 유일하게 안전한 신호가 만료다.
   그래서 재기동 복구는 **남의 살아 있는 클레임을 건드리지 않는다** — 건드리면 같은 버그가
   반대 방향으로 재현된다.
"""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import sys

from app.services import ticket_claim
from app.services.ticket_executor import TicketExecutor

TE = sys.modules["app.services.ticket_executor"]


class _TextResult:
    def __init__(self, rowcount=0, scalar=None):
        self.rowcount = rowcount
        self._scalar = scalar

    def scalar(self):
        return self._scalar

    def fetchall(self):
        return []

    def first(self):
        return None


class _DB:
    """raw SQL 만 받는 가짜 세션. 보낸 SQL·파라미터와 커밋 횟수를 기록한다."""

    def __init__(self, rowcounts=None, lock=1, generation=3):
        self.calls = []
        self.commits = 0
        self._rowcounts = list(rowcounts or [])
        self._lock = lock
        self.generation = generation

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        self.calls.append((sql, params))
        if "GET_LOCK" in sql:
            return _TextResult(scalar=self._lock)
        if "RELEASE_LOCK" in sql:
            return _TextResult(scalar=1)
        if sql == ticket_claim.CLAIMED_GENERATION_SQL:
            return _TextResult(scalar=self.generation)
        if sql.lstrip().upper().startswith("INSERT"):
            return _TextResult(rowcount=0)              # journal rows, not what the test counts
        return _TextResult(rowcount=self._rowcounts.pop(0) if self._rowcounts else 0)

    async def commit(self):
        self.commits += 1


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ------------------------------------------------------------------ identity ----

def test_worker_id_prefers_the_name_the_fleet_gave_it():
    assert ticket_claim.worker_id({"FACTORY_WORKER_ID": "worker-7"}) == "worker-7"
    assert len(ticket_claim.worker_id({"FACTORY_WORKER_ID": "x" * 200})) == 64


def test_worker_id_falls_back_to_host_and_pid():
    import os
    got = ticket_claim.worker_id({})
    assert str(os.getpid()) in got and ":" in got


def test_two_instances_in_the_same_host_get_different_ids(monkeypatch):
    a = ticket_claim.worker_id({})
    monkeypatch.setattr("os.getpid", lambda: 999999)
    assert ticket_claim.worker_id({}) != a


# ------------------------------------------------------------------ lease config ----

def test_lease_defaults_and_floor():
    assert ticket_claim.lease_seconds({}) == ticket_claim.DEFAULT_LEASE_SECONDS
    assert ticket_claim.lease_seconds({"FACTORY_TICKET_LEASE_SECONDS": "900"}) == 900
    assert ticket_claim.lease_seconds({"FACTORY_TICKET_LEASE_SECONDS": "5"}) == ticket_claim.MIN_LEASE_SECONDS
    assert ticket_claim.lease_seconds({"FACTORY_TICKET_LEASE_SECONDS": "nope"}) == ticket_claim.DEFAULT_LEASE_SECONDS


def test_renewal_happens_well_before_expiry():
    """놓친 갱신 한 번이 살아 있는 티켓을 남에게 넘겨서는 안 된다."""
    assert ticket_claim.renew_interval_seconds({"FACTORY_TICKET_LEASE_SECONDS": "300"}) == 100.0
    assert ticket_claim.renew_interval_seconds({"FACTORY_TICKET_LEASE_SECONDS": "60"}) == 20.0


# ------------------------------------------------------------------ the claim ----

def test_the_claim_is_conditional_on_the_row_still_being_registered():
    """이 WHERE 절이 선점 그 자체다. 지우면 두 인스턴스가 같은 티켓을 집는다."""
    assert "WHERE id = :ticket_id AND status = 'REGISTERED'" in ticket_claim.CLAIM_SQL
    assert "status = 'PROCESSING'" in ticket_claim.CLAIM_SQL


def test_enum_literals_are_upper_case_member_names():
    """ENUM 은 멤버 **이름**(대문자)으로 저장된다 — 소문자 값으로 쓰면 아무 행도 안 맞는다."""
    for sql in (ticket_claim.CLAIM_SQL, ticket_claim.RENEW_SQL,
                ticket_claim.RECLAIM_SQL, ticket_claim.COMPLETE_ONE_ABANDONED_SQL,
                ticket_claim.ABANDONED_UNPUSHED_SQL, ticket_claim.FINISH_PUSHED_SQL,
                ticket_claim.HOLD_SQL):
        assert "'registered'" not in sql and "'processing'" not in sql


def test_winning_the_claim_returns_its_generation_and_commits():
    db = _DB(rowcounts=[1], generation=5)
    assert _run(ticket_claim.claim_ticket(db, 42, owner="w1", lease=120)) == 5
    sql, params = db.calls[0]
    assert params == {"owner": "w1", "lease": 120, "ticket_id": 42}
    assert db.calls[1] == (ticket_claim.CLAIMED_GENERATION_SQL, {"ticket_id": 42})
    assert db.commits == 1


def test_a_won_claim_is_truthy_even_if_the_generation_reads_back_empty():
    assert _run(ticket_claim.claim_ticket(_DB(rowcounts=[1], generation=None), 1)) == 1


def test_every_claim_bumps_the_generation():
    """세대 번호가 차단 장치다 — 선점마다 올라야 옛 실행이 새 실행의 행에 쓰지 못한다."""
    assert "run_generation = run_generation + 1" in ticket_claim.CLAIM_SQL


def test_losing_the_claim_is_an_ordinary_zero_not_an_error():
    db = _DB(rowcounts=[0])
    assert _run(ticket_claim.claim_ticket(db, 42, owner="w2")) == 0
    assert len(db.calls) == 1   # no generation read for a lost claim


def test_a_weird_rowcount_is_treated_as_a_loss():
    class _NoRowcount:
        rowcount = None

    class _DB2(_DB):
        async def execute(self, stmt, params=None):
            return _NoRowcount()

    assert _run(ticket_claim.claim_ticket(_DB2(), 1)) == 0


# ------------------------------------------------------------------ the lease ----

def test_renewal_only_touches_a_row_we_still_own():
    assert "executor_owner = :owner" in ticket_claim.RENEW_SQL
    assert "status = 'PROCESSING'" in ticket_claim.RENEW_SQL
    assert "run_generation = :generation" in ticket_claim.RENEW_SQL
    db = _DB(rowcounts=[1])
    assert _run(ticket_claim.renew_lease(db, 7, owner="w1", lease=60, generation=4)) is True
    assert db.calls[0][1] == {"lease": 60, "ticket_id": 7, "owner": "w1", "generation": 4}


def test_losing_the_lease_stops_renewal_without_raising():
    assert _run(ticket_claim.renew_lease(_DB(rowcounts=[0]), 7, owner="w1", generation=1)) is False


def test_an_abandoned_ticket_that_never_pushed_goes_back_to_the_queue():
    assert "commit_hash IS NULL" in ticket_claim.RECLAIM_SQL
    assert "lease_expires_at < NOW()" in ticket_claim.RECLAIM_SQL
    assert "status = 'REGISTERED'" in ticket_claim.RECLAIM_SQL


def test_an_abandoned_ticket_that_already_pushed_is_completed_not_rerun():
    """재실행하면 커밋이 중복된다 — 재기동 복구가 쓰는 규칙과 같아야 한다."""
    assert "commit_hash IS NOT NULL" in ticket_claim.COMPLETE_ONE_ABANDONED_SQL
    assert "status = 'COMPLETED'" in ticket_claim.COMPLETE_ONE_ABANDONED_SQL


def test_reclaim_finishes_pushed_rows_one_by_one_and_always_ends_its_transaction():
    """행별 원격 판정은 tests/test_push_probe.py 가 본다."""
    class _Pushed(_DB):
        def __init__(self, ids, rowcounts):
            super().__init__(rowcounts=rowcounts)
            self.ids = ids

        async def execute(self, stmt, params=None):
            if str(stmt) == ticket_claim.ABANDONED_PUSHED_SQL:
                self.calls.append((str(stmt), params))
                return SimpleNamespace(fetchall=lambda: [(i,) for i in self.ids])
            return await super().execute(stmt, params)

    db = _Pushed([7, 8], rowcounts=[1, 0])          # 8 was taken by someone else meanwhile
    assert _run(ticket_claim.reclaim_expired_leases(db)) == {"completed": 1, "candidates": []}
    sent = [(sql, p) for sql, p in db.calls]
    assert (ticket_claim.COMPLETE_ONE_ABANDONED_SQL, {"ticket_id": 7}) in sent
    assert (ticket_claim.JOURNAL_RECONCILED_SQL, {"ticket_id": 7, "status": "COMPLETED"}) in sent
    assert not any(p == {"ticket_id": 8, "status": "COMPLETED"} for _, p in sent), "못 바꾼 행은 기록도 없다"
    assert db.commits == 1

    quiet = _Pushed([], rowcounts=[])
    assert _run(ticket_claim.reclaim_expired_leases(quiet)) == {"completed": 0, "candidates": []}
    assert quiet.commits == 1   # 읽기만 해도 트랜잭션은 닫는다


def test_no_statement_wide_write_in_the_reclaim():
    """리뷰(MySQL 8): 일괄 INSERT…SELECT/UPDATE 가 전 행을 잠가 두 인스턴스가 교착(1213)."""
    import inspect
    src = inspect.getsource(ticket_claim.reclaim_expired_leases)
    assert "COMPLETE_ONE_ABANDONED_SQL" in src and "ABANDONED_PUSHED_SQL" in src
    for name in dir(ticket_claim):
        val = getattr(ticket_claim, name)
        if isinstance(val, str) and val.lstrip().upper().startswith(("UPDATE", "INSERT")) and "tickets" in val:
            assert "id = :ticket_id" in val, f"{name}: 행 하나만 겨냥해야 한다"


# ------------------------------------------------------------------ the lock ----

def test_the_lock_is_held_and_then_released():
    db = _DB(lock=1)

    async def use():
        async with ticket_claim.claim_lock(db) as held:
            return held

    assert _run(use()) is True
    assert any("GET_LOCK" in c[0] for c in db.calls)
    assert any("RELEASE_LOCK" in c[0] for c in db.calls)


def test_a_lock_held_elsewhere_yields_false_and_is_not_released():
    db = _DB(lock=0)

    async def use():
        async with ticket_claim.claim_lock(db) as held:
            return held

    assert _run(use()) is False
    assert not any("RELEASE_LOCK" in c[0] for c in db.calls)


def test_a_database_without_get_lock_behaves_like_before():
    """MySQL 이 아니거나 권한이 없으면 프로세스 내부 락만으로 돌던 예전 동작이 정답이다."""
    class _NoLock(_DB):
        async def execute(self, stmt, params=None):
            raise RuntimeError("no such function: GET_LOCK")

    async def use():
        async with ticket_claim.claim_lock(_NoLock()) as held:
            return held

    assert _run(use()) is True


# ------------------------------------------------------------------ restart recovery ----

NOW = datetime(2026, 9, 28, 12, 0, 0)


def _t(owner=None, expires=None):
    return SimpleNamespace(id=1, executor_owner=owner, lease_expires_at=expires, commit_hash=None)


def test_recovery_takes_its_own_tickets_and_legacy_rows():
    assert ticket_claim.recoverable_on_startup(_t(owner="me"), owner="me", now=NOW) is True
    assert ticket_claim.recoverable_on_startup(_t(owner=None), owner="me", now=NOW) is True


def test_recovery_leaves_another_live_instances_ticket_alone():
    """이걸 되돌리면 남이 돌리고 있는 티켓을 다시 돌린다 — 막으려던 그 버그다."""
    live = _t(owner="other", expires=NOW + timedelta(minutes=4))
    assert ticket_claim.recoverable_on_startup(live, owner="me", now=NOW) is False


def test_recovery_takes_an_expired_claim_from_a_dead_instance():
    dead = _t(owner="other", expires=NOW - timedelta(seconds=1))
    assert ticket_claim.recoverable_on_startup(dead, owner="me", now=NOW) is True


def test_a_foreign_claim_without_a_lease_is_left_alone():
    assert ticket_claim.recoverable_on_startup(_t(owner="other"), owner="me", now=NOW) is False


# ------------------------------------------------------------------ the executor ----

class _Project:
    repository_url = "https://github.com/x/y"
    repository_branch = "main"


class _Ticket:
    def __init__(self, tid):
        self.id = tid
        self.project_id = 1
        self.project = _Project()
        self.status = None
        self.blocked_by_ticket_id = None
        self.required_inputs = None


class _OrmResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _MixedSession:
    """ORM 조회는 큐에서, raw SQL 은 설정대로."""

    def __init__(self, orm_results, lock=1, claim_rowcount=1, generation=9):
        self._queue = list(orm_results)
        self.sql = []
        self.commits = 0
        self._lock = lock
        self._claim = claim_rowcount
        self.generation = generation

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        if sql.lstrip().upper().startswith("INSERT"):
            return _TextResult(rowcount=0)                           # journal rows
        if sql == ticket_claim.CLAIMED_GENERATION_SQL:
            self.sql.append(sql)
            return _TextResult(scalar=self.generation)
        if sql.lstrip().upper().startswith(("UPDATE", "SELECT GET_LOCK", "SELECT RELEASE_LOCK")) \
                or sql in (ticket_claim.ABANDONED_UNPUSHED_SQL, ticket_claim.ABANDONED_PUSHED_SQL):
            self.sql.append(sql)
            if "GET_LOCK" in sql:
                return _TextResult(scalar=self._lock)
            if "RELEASE_LOCK" in sql:
                return _TextResult(scalar=1)
            if "executor_owner = :owner" in sql and "status = 'PROCESSING', " in sql:
                return _TextResult(rowcount=self._claim)
            return _TextResult(rowcount=0)
        return _OrmResult(self._queue.pop(0) if self._queue else [])

    async def commit(self):
        self.commits += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _select(monkeypatch, session, slots=3):
    from app.core.config import settings
    ex = TicketExecutor()
    monkeypatch.setattr(TE, "async_session_maker", lambda: session)
    monkeypatch.setattr(settings, "max_concurrent_executors", 3, raising=False)
    spawned = []
    with patch.object(ex, "get_available_slots", return_value=slots), \
         patch.object(ex, "_busy_repo_keys", new=AsyncMock(return_value=set())), \
         patch.object(ex, "_check_and_trigger_auto_test_execution", new=AsyncMock()), \
         patch.object(ex, "_spawn_ticket_processor", side_effect=lambda tid, **kw: spawned.append(tid)):
        _run(ex.process_pending_tickets())
    return ex, spawned


def test_a_claimed_ticket_is_spawned_and_the_claim_carries_our_worker_id(monkeypatch):
    session = _MixedSession([[], [_Ticket(11)]], claim_rowcount=1)
    ex, spawned = _select(monkeypatch, session)
    assert spawned == [11]
    assert any("executor_owner = :owner" in s for s in session.sql)


def test_the_run_is_spawned_with_the_generation_its_claim_wrote(monkeypatch):
    from app.core.config import settings
    session = _MixedSession([[], [_Ticket(11)]], claim_rowcount=1, generation=9)
    ex = TicketExecutor()
    monkeypatch.setattr(TE, "async_session_maker", lambda: session)
    monkeypatch.setattr(settings, "max_concurrent_executors", 3, raising=False)
    got = []
    with patch.object(ex, "get_available_slots", return_value=3), \
         patch.object(ex, "_busy_repo_keys", new=AsyncMock(return_value=set())), \
         patch.object(ex, "_check_and_trigger_auto_test_execution", new=AsyncMock()), \
         patch.object(ex, "_spawn_ticket_processor", side_effect=lambda tid, **kw: got.append((tid, kw))):
        _run(ex.process_pending_tickets())
    assert got == [(11, {"generation": 9})]


def test_losing_the_claim_means_the_ticket_is_not_run_and_the_slot_is_released(monkeypatch):
    """다른 인스턴스가 먼저 집었다 — 건너뛰고 내부 집합도 비워야 다음 tick 이 정상이다."""
    session = _MixedSession([[], [_Ticket(12)]], claim_rowcount=0)
    ex, spawned = _select(monkeypatch, session)
    assert spawned == []
    assert 12 not in ex._processing_ticket_ids


def test_when_another_instance_is_choosing_we_skip_the_tick(monkeypatch):
    session = _MixedSession([[], [_Ticket(13)]], lock=0)
    ex, spawned = _select(monkeypatch, session)
    assert spawned == []
    # REGISTERED 조회까지 가지 않는다 — 판정은 락을 잡은 쪽이 한다
    assert session._queue, "락을 못 잡았는데 티켓을 조회했다"


def test_expired_leases_are_reclaimed_every_tick(monkeypatch):
    session = _MixedSession([[], []])
    _select(monkeypatch, session)
    # 매 tick: 이미 push 한 행 완료 + 기록 없는 행 조회(행별 원격 판정은 test_push_probe.py)
    assert ticket_claim.ABANDONED_PUSHED_SQL in session.sql
    assert ticket_claim.ABANDONED_UNPUSHED_SQL in session.sql


# ------------------------------------------------------------------ the heartbeat ----

def test_the_heartbeat_stops_when_the_claim_is_gone(monkeypatch):
    ex = TicketExecutor()
    monkeypatch.setattr(ticket_claim, "renew_interval_seconds", lambda *a, **k: 0.01)
    monkeypatch.setattr(TE, "async_session_maker", lambda: _MixedSession([]))
    calls = []

    async def fake_renew(db, ticket_id, *, owner=None, lease=None, generation=None):
        calls.append((ticket_id, generation))
        return len(calls) < 3          # 세 번째에 소유권을 잃는다

    monkeypatch.setattr(ticket_claim, "renew_lease", fake_renew)
    _run(ex._renew_lease_until_done(5, generation=9))   # _MixedSession reads back generation 9
    assert calls == [(5, 9), (5, 9), (5, 9)]


def test_finishing_a_ticket_cancels_its_heartbeat(monkeypatch):
    ex = TicketExecutor()

    async def forever():
        await asyncio.sleep(3600)

    async def scenario():
        ex._lease_tasks[9] = asyncio.ensure_future(forever())
        ex._stop_lease_renewal(9)
        await asyncio.sleep(0)
        assert 9 not in ex._lease_tasks

    _run(scenario())


def test_abandoned_unpushed_rows_go_to_the_background_resolver_not_the_tick(monkeypatch):
    """기록 없는 끊긴 행은 tick 이 직접 묻지 않고 백그라운드 판정기로 넘긴다."""
    handed = []

    async def fake_reclaim(db):
        return {"completed": 0, "candidates": ["cand-7"]}

    monkeypatch.setattr(ticket_claim, "reclaim_expired_leases", fake_reclaim)
    monkeypatch.setattr(TicketExecutor, "_resolve_abandoned_in_background",
                        lambda self, cands: handed.append(cands))
    _select(monkeypatch, _MixedSession([[], []]))
    assert handed == [["cand-7"]]


def test_every_write_the_reclaim_sends_targets_one_ticket():
    """일괄 WHERE 로 되돌리면(교착 회귀) 여기서 잡힌다 — 보낸 UPDATE/INSERT 마다 ticket_id 하나."""
    class _Pushed(_DB):
        async def execute(self, stmt, params=None):
            sql = str(stmt)
            if sql == ticket_claim.ABANDONED_PUSHED_SQL:
                self.calls.append((sql, params))
                return SimpleNamespace(fetchall=lambda: [(7,), (8,)])
            return await super().execute(stmt, params)

    db = _Pushed(rowcounts=[1, 1])
    _run(ticket_claim.reclaim_expired_leases(db))
    writes = [(sql, p) for sql, p in db.calls if sql.lstrip().upper().startswith(("UPDATE", "INSERT"))]
    assert writes and all(p and isinstance(p.get("ticket_id"), int) for _, p in writes)
    assert all("id = :ticket_id" in sql for sql, _ in writes)
