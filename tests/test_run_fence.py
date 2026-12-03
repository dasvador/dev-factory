"""세대 번호 차단 장치 — 선점을 잃은 옛 실행은 아무것도 쓰지 못한다.

임대가 만료돼 재등록·재선점된 티켓의 옛 실행이 계속 돌면서 새 실행의 행(상태·해시)을 덮어쓰고,
새 실행이 일하는 브랜치에 push 하던 구멍(재시작 노트 문제 3)을 막는다. 못박는 것:

- 실행 세션의 **모든 커밋**은 행의 `run_generation` 이 자기 것일 때만 된다 (`before_commit`
  훅 + `FOR UPDATE` — 실제 SQLAlchemy 세션으로 확인, 가짜 세션 아님)
- 막히면 `RunSuperseded`(BaseException) — 실행 경로의 넓은 `except Exception` 이 삼키지 못한다
- push·캐시 push·팩토리 PR 직전에도 확인하고, push 할 정확한 SHA 를 일지에 남긴다
- 임대 갱신은 오류에 멈추지 않고, 세대가 바뀌었을 때만 옛 실행을 멈춘다
"""
import ast
import asyncio
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.ticket import Ticket, TicketCategory, TicketStatus
from app.models.ticket_run_event import TicketRunEvent
from app.services import run_fence
from app.services.run_fence import Run, RunSuperseded


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


async def _maker():
    eng = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with eng.begin() as c:
        await c.run_sync(lambda conn: Ticket.__table__.create(conn))
        await c.run_sync(lambda conn: TicketRunEvent.__table__.create(conn))
    mk = async_sessionmaker(eng, expire_on_commit=False)
    async with mk() as db:
        db.add(Ticket(id=1, title="t", project_id=1, category=TicketCategory.SPEC,
                      status=TicketStatus.PROCESSING, run_generation=2))
        await db.commit()
    return mk


async def _bump(mk, to):
    async with mk() as other:
        await other.execute(text("UPDATE tickets SET run_generation = :g WHERE id = 1"), {"g": to})
        await other.commit()


# ------------------------------------------------------------------ the commit fence ----

def test_a_current_run_commits_normally():
    async def go():
        mk = await _maker()
        async with mk() as db:
            run_fence.install(db, Run(1, 2))
            t = (await db.execute(select(Ticket))).scalar_one()
            t.solution = "mine"
            await db.commit()
        async with mk() as db:
            return (await db.execute(select(Ticket.solution))).scalar()
    assert _run(go()) == "mine"


def test_a_superseded_run_cannot_write_and_keeps_being_refused():
    async def go():
        mk = await _maker()
        async with mk() as db:
            run_fence.install(db, Run(1, 2))
            t = (await db.execute(select(Ticket))).scalar_one()
            await _bump(mk, 3)                       # someone claimed it again
            t.status = TicketStatus.COMPLETED
            t.commit_hash = "stale"
            with pytest.raises(RunSuperseded):
                await db.commit()
            with pytest.raises(RunSuperseded):       # and the next attempt too
                await db.commit()
            await db.rollback()
        async with mk() as db:
            return (await db.execute(select(Ticket.status, Ticket.commit_hash))).one()
    status, commit_hash = _run(go())
    assert status == TicketStatus.PROCESSING and commit_hash is None, "새 실행의 행이 그대로여야 한다"


def test_a_deleted_ticket_is_superseded_too():
    async def go():
        mk = await _maker()
        async with mk() as db:
            run_fence.install(db, Run(1, 2))
            async with mk() as other:
                await other.execute(text("DELETE FROM tickets WHERE id = 1"))
                await other.commit()
            with pytest.raises(RunSuperseded):
                await db.commit()
    _run(go())


def test_the_refusal_is_not_an_exception_so_broad_handlers_do_not_swallow_it():
    assert issubclass(RunSuperseded, BaseException) and not issubclass(RunSuperseded, Exception)


def test_the_fence_reads_the_row_for_update():
    """확인과 커밋 사이에 선점이 끼어들지 못하게 — 그 행 잠금이 커밋까지 간다."""
    src = Path(run_fence.__file__).read_text(encoding="utf-8")
    assert ".with_for_update()" in src


# ------------------------------------------------------------------ outside effects + journal ----

def _patch_maker(monkeypatch, mk):
    monkeypatch.setattr("app.models.database.async_session_maker", mk)


def test_still_current_follows_the_rows_generation(monkeypatch):
    async def go():
        mk = await _maker()
        _patch_maker(monkeypatch, mk)
        before = await run_fence.still_current(Run(1, 2))
        await _bump(mk, 3)
        after = await run_fence.still_current(Run(1, 2))
        return before, after
    assert _run(go()) == (True, False)


def test_still_current_outside_a_run_never_narrows():
    assert _run(run_fence.still_current()) is True


def test_still_current_treats_an_unreadable_row_as_superseded(monkeypatch):
    class Boom:
        async def __aenter__(self):
            raise RuntimeError("db down")

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr("app.models.database.async_session_maker", lambda: Boom())
    assert _run(run_fence.still_current(Run(1, 2), delays=(0, 0))) is False


def test_a_db_blip_is_retried_not_taken_for_a_takeover(monkeypatch):
    """리뷰: 순단 한 번에 살아 있는 실행을 push 직전에 끝내 모델 비용을 다시 치르게 했다."""
    async def go():
        mk = await _maker()
        tries = []

        class Flaky:
            def __init__(self):
                self.inner = mk()

            async def __aenter__(self):
                tries.append(1)
                if len(tries) < 3:
                    raise RuntimeError("connection reset")
                return await self.inner.__aenter__()

            async def __aexit__(self, *a):
                return await self.inner.__aexit__(*a)

        monkeypatch.setattr("app.models.database.async_session_maker", lambda: Flaky())
        got = await run_fence.still_current(Run(1, 2), delays=(0, 0, 0))
        return got, len(tries)
    assert _run(go()) == (True, 3)


def test_a_refused_commit_releases_the_row_at_once(monkeypatch):
    """리뷰(MySQL 8 실측): 거부된 실행이 정리 단계 내내 FOR UPDATE 를 쥐어 새 실행의 갱신이 1205."""
    released = []
    real = run_fence._release
    monkeypatch.setattr(run_fence, "_release", lambda sess: (released.append(1), real(sess)))

    async def go():
        mk = await _maker()
        async with mk() as db:
            run_fence.install(db, Run(1, 2))
            await _bump(mk, 3)
            with pytest.raises(RunSuperseded):
                await db.commit()
            with pytest.raises(RunSuperseded):
                await db.commit()
    _run(go())
    assert released == [1, 1], "거부할 때마다 그 자리에서 드라이버 트랜잭션을 끝낸다"


def test_an_ended_run_prunes_earlier_generations_journal(monkeypatch):
    async def go():
        mk = await _maker()
        _patch_maker(monkeypatch, mk)
        for g in (1, 2, 3):
            await run_fence.record("model", "intent", run=Run(1, g))
        await run_fence.record("model", "intent", run=Run(9, 1))
        await run_fence.prune(Run(1, 3))
        async with mk() as db:
            return sorted((r.ticket_id, r.generation) for r in (await db.execute(select(TicketRunEvent))).scalars())
    assert _run(go()) == [(1, 3), (9, 1)]


def test_side_effects_that_bypass_the_commit_fence_are_fenced_first():
    """교훈·후속 티켓·canary·실패 메일·RCA 는 다른 세션/네트워크로 나간다 — 옛 실행이 보내면 안 된다."""
    for name in ("_set_ticket_failed_if_not_canceled", "_set_ticket_registered_for_conflict"):
        fn = _fn(name)
        first = next(st for st in fn.body if not (isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant)))
        assert "_fence_outside_effect" in ast.unparse(first), name
    src = ast.unparse(_fn("_process_ticket_in_scope"))
    i = src.index("ticket.status = TicketStatus.COMPLETED\n")
    assert "_fence_outside_effect('completion')" in src[max(0, i - 200):i]
    for k in [m.start() for m in __import__("re").finditer("send_failure_notification", src)]:
        assert "_fence_outside_effect('failure mail')" in src[max(0, k - 200):k]


def test_the_journal_records_by_generation_and_never_raises(monkeypatch):
    async def go():
        mk = await _maker()
        _patch_maker(monkeypatch, mk)
        await run_fence.record("push", "intent", {"sha": "abc"}, run=Run(1, 2))
        async with mk() as db:
            rows = (await db.execute(select(TicketRunEvent))).scalars().all()
        monkeypatch.setattr("app.models.database.async_session_maker", lambda: (_ for _ in ()).throw(RuntimeError("x")))
        await run_fence.record("push", "done", run=Run(1, 2))   # must not raise
        return [(r.ticket_id, r.generation, r.kind, r.phase, r.detail) for r in rows]
    assert _run(go()) == [(1, 2, "push", "intent", {"sha": "abc"})]


def test_no_run_no_journal(monkeypatch):
    monkeypatch.setattr("app.models.database.async_session_maker", lambda: pytest.fail("기록하면 안 된다"))
    _run(run_fence.record("model", "intent"))


# ------------------------------------------------------------------ the push fence (real git) ----

def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def clone(tmp_path):
    bare, work = tmp_path / "r.git", tmp_path / "w"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True, capture_output=True)
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        _git(work, "config", k, v)
    (work / "a").write_text("1")
    _git(work, "add", "-A"); _git(work, "commit", "-q", "-m", "base"); _git(work, "push", "-q", "origin", "HEAD:main")
    _git(work, "branch", "-q", "--set-upstream-to=origin/main")
    (work / "a").write_text("2")
    _git(work, "add", "-A"); _git(work, "commit", "-q", "-m", "[Ticket #1] x")
    return SimpleNamespace(bare=bare, work=work)


def _remote_head(bare):
    return subprocess.run(["git", "rev-parse", "main"], cwd=bare, capture_output=True, text=True).stdout.strip()


def test_before_push_sees_the_exact_head_about_to_be_pushed(clone):
    from app.services.isolated_git_service import isolated_git_service
    seen = []

    async def before(sha):
        seen.append(sha)

    ok, sha, _, _ = _run(isolated_git_service.pull_and_push(str(clone.work), 1, before_push=before))
    assert ok and seen == [sha] == [_remote_head(clone.bare)]


def test_a_superseded_run_does_not_push(clone):
    from app.services.isolated_git_service import isolated_git_service
    before_remote = _remote_head(clone.bare)

    async def before(sha):
        raise RunSuperseded("gen moved")

    with pytest.raises(RunSuperseded):
        _run(isolated_git_service.pull_and_push(str(clone.work), 1, before_push=before))
    assert _remote_head(clone.bare) == before_remote, "옛 실행의 커밋이 원격에 올라가면 안 된다"


def _executor_module():
    from app.services import ticket_executor as te
    return te


def test_publish_journals_intent_with_the_sha_then_done(monkeypatch):
    te = _executor_module()
    events = []

    async def rec(kind, phase, detail=None, run=None):
        events.append((kind, phase, detail))

    async def fake_push(*, working_dir, ticket_id, before_push):
        await before_push("deadbeef")
        return True, "deadbeef", "url", None

    monkeypatch.setattr(te.run_fence, "record", rec)
    monkeypatch.setattr(te.run_fence, "still_current", AsyncMock(return_value=True))
    monkeypatch.setattr(te.isolated_git_service, "pull_and_push", fake_push)
    got = _run(te.TicketExecutor._publish_commit(
        is_factory=False, working_dir="/w", ticket=SimpleNamespace(id=1), project=None,
        review=None, self_commit=False))
    assert got[0] is True
    assert events == [("push", "intent", {"sha": "deadbeef"}), ("push", "done", {"sha": "deadbeef"})]


def test_publish_stops_before_pushing_when_superseded(monkeypatch):
    te = _executor_module()
    pushed = []

    async def fake_push(*, working_dir, ticket_id, before_push):
        await before_push("deadbeef")
        pushed.append(1)
        return True, "deadbeef", "url", None

    monkeypatch.setattr(te.run_fence, "still_current", AsyncMock(return_value=False))
    monkeypatch.setattr(te.run_fence, "record", AsyncMock())
    monkeypatch.setattr(te.isolated_git_service, "pull_and_push", fake_push)
    with pytest.raises(RunSuperseded):
        _run(te.TicketExecutor._publish_commit(
            is_factory=False, working_dir="/w", ticket=SimpleNamespace(id=1), project=None,
            review=None, self_commit=False))
    assert pushed == []
    te.run_fence.record.assert_not_awaited()


def test_a_superseded_run_opens_no_factory_pr(monkeypatch):
    te = _executor_module()
    monkeypatch.setattr(te.run_fence, "still_current", AsyncMock(return_value=False))
    import app.services.factory_pr as fpr
    monkeypatch.setattr(fpr, "publish_factory_pr", AsyncMock(side_effect=AssertionError("PR 을 열면 안 된다")))
    with pytest.raises(RunSuperseded):
        _run(te.TicketExecutor._publish_commit(
            is_factory=True, working_dir="/w", ticket=SimpleNamespace(id=1),
            project=SimpleNamespace(repository_branch="main"), review=None, self_commit=False))


def _fn(name):
    src = Path(_executor_module().__file__).read_text(encoding="utf-8")
    return next(n for n in ast.walk(ast.parse(src))
                if isinstance(n, ast.AsyncFunctionDef) and n.name == name)


def test_the_cache_push_is_fenced_too():
    fn = _fn("_process_ticket_in_scope")
    fence = [n.lineno for n in ast.walk(fn) if isinstance(n, ast.Call)
             and getattr(n.func, "attr", "") == "_fence_outside_effect"
             and any("cache" in ast.unparse(a) for a in n.args)]
    push = [n.lineno for n in ast.walk(fn) if isinstance(n, ast.Call)
            and ast.unparse(n.func) == "git_service.commit_and_push"]
    assert fence and push and fence[0] < push[0]


# ------------------------------------------------------------------ the run wrapper ----

class _Sess:
    def __init__(self):
        self.rolled = 0
        self.sync_session = SimpleNamespace()

    async def execute(self, stmt, params=None):
        return SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(id=1))

    async def rollback(self):
        self.rolled += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def test_a_superseded_run_stops_quietly_and_journals_it(monkeypatch):
    te = _executor_module()
    sess = _Sess()
    installed, events, seen_run = [], [], []
    monkeypatch.setattr(te, "async_session_maker", lambda: sess)
    monkeypatch.setattr(te.run_fence, "install", lambda db, run: installed.append(run))

    async def rec(kind, phase, detail=None, run=None):
        events.append((kind, phase, detail, run))

    monkeypatch.setattr(te.run_fence, "record", rec)
    ex = te.TicketExecutor.__new__(te.TicketExecutor)

    async def process(db, ticket):
        seen_run.append(te.run_fence.current_run.get())
        raise RunSuperseded("gen moved")

    ex._process_ticket = process
    _run(ex._process_ticket_by_id(1, generation=4))   # must not raise
    assert installed == [Run(1, 4)] and seen_run == [Run(1, 4)]
    assert sess.rolled == 1
    assert events == [("run", "done", {"outcome": "superseded"}, Run(1, 4))]


def test_a_run_without_a_claim_is_not_fenced(monkeypatch):
    te = _executor_module()
    sess = _Sess()
    monkeypatch.setattr(te, "async_session_maker", lambda: sess)
    monkeypatch.setattr(te.run_fence, "install", lambda db, run: pytest.fail("설치하면 안 된다"))
    ex = te.TicketExecutor.__new__(te.TicketExecutor)
    ex._process_ticket = AsyncMock()
    _run(ex._process_ticket_by_id(1))
    ex._process_ticket.assert_awaited()


# ------------------------------------------------------------------ the lease loop ----

class _RenewSess:
    def __init__(self, live):
        self.live = live

    async def execute(self, stmt, params=None):
        return SimpleNamespace(scalar=lambda: self.live)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _lease_executor(monkeypatch, renew, live):
    te = _executor_module()
    monkeypatch.setattr(te.ticket_claim, "renew_interval_seconds", lambda *a, **k: 0.001)
    monkeypatch.setattr(te, "async_session_maker", lambda: _RenewSess(live))
    monkeypatch.setattr(te.ticket_claim, "renew_lease", renew)
    ex = te.TicketExecutor.__new__(te.TicketExecutor)
    ex.worker_id = "me"
    ex._stop_superseded_run = AsyncMock()
    return ex


def test_a_lost_claim_whose_generation_moved_stops_the_run(monkeypatch):
    ex = _lease_executor(monkeypatch, AsyncMock(return_value=False), live=5)
    _run(ex._renew_lease_until_done(7, generation=4))
    ex._stop_superseded_run.assert_awaited_once_with(7)


def test_a_claim_this_run_ended_itself_just_stops_renewing(monkeypatch):
    """끝났거나 취소됐거나 이 실행이 스스로 재등록한 경우 — 세대가 그대로면 실행을 건드리지 않는다."""
    ex = _lease_executor(monkeypatch, AsyncMock(return_value=False), live=4)
    _run(ex._renew_lease_until_done(7, generation=4))
    ex._stop_superseded_run.assert_not_awaited()


def test_a_renewal_error_is_retried_not_the_end(monkeypatch):
    """예전엔 예외 한 번에 갱신이 영구히 멈춰 살아 있는 티켓의 임대가 만료됐다."""
    calls = []

    async def flaky(db, ticket_id, *, owner=None, lease=None, generation=None):
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("db blip")
        return len(calls) < 5

    ex = _lease_executor(monkeypatch, flaky, live=4)
    _run(ex._renew_lease_until_done(7, generation=4))
    assert len(calls) == 5


def test_no_claim_no_heartbeat(monkeypatch):
    ex = _lease_executor(monkeypatch, AsyncMock(side_effect=AssertionError("갱신하면 안 된다")), live=1)
    _run(ex._renew_lease_until_done(7, generation=None))


def test_stopping_a_superseded_run_kills_its_process_and_task(monkeypatch):
    te = _executor_module()
    killed = []
    monkeypatch.setattr(te.claude_service, "cancel_ticket_execution",
                        AsyncMock(side_effect=lambda tid: killed.append(tid) or True))
    ex = te.TicketExecutor.__new__(te.TicketExecutor)

    async def go():
        task = asyncio.create_task(asyncio.sleep(10))
        ex._run_tasks = {7: task}
        await ex._stop_superseded_run(7)
        await asyncio.sleep(0)
        return task.cancelled()

    assert _run(go()) is True and killed == [7]


def test_the_commit_that_ends_the_run_journals_it_in_the_same_transaction():
    """리뷰: 종료 기록이 작업공간 rmtree 뒤라, 그 사이 재선점된 티켓이 '끊긴 실행'으로 이어졌다."""
    async def go():
        mk = await _maker()
        async with mk() as db:
            run_fence.install(db, Run(1, 2))
            t = (await db.execute(select(Ticket))).scalar_one()
            t.solution = "progress"
            await db.commit()                                   # still PROCESSING: no end
            t.status = TicketStatus.REGISTERED                  # e.g. a conflict retry
            await db.commit()
            t.failure_reason = "later"
            await db.commit()                                   # recorded once only
        async with mk() as db:
            return [(r.generation, r.kind, r.phase, r.detail)
                    for r in (await db.execute(select(TicketRunEvent))).scalars()]
    assert _run(go()) == [(2, "run", "done", {"outcome": "ended", "status": "REGISTERED"})]


def test_a_refused_commit_journals_no_end():
    async def go():
        mk = await _maker()
        async with mk() as db:
            run_fence.install(db, Run(1, 2))
            t = (await db.execute(select(Ticket))).scalar_one()
            await _bump(mk, 3)
            t.status = TicketStatus.COMPLETED
            with pytest.raises(RunSuperseded):
                await db.commit()
            await db.rollback()
        async with mk() as db:
            return (await db.execute(select(TicketRunEvent))).scalars().all()
    assert _run(go()) == []


def test_an_explicit_flush_between_the_status_change_and_the_commit_still_journals_the_end():
    """리뷰: 상태 대입과 커밋 사이 flush()/autoflush 가 변경을 먼저 내보내면 기록이 빠졌다."""
    async def go():
        mk = await _maker()
        async with mk() as db:
            run_fence.install(db, Run(1, 2))
            t = (await db.execute(select(Ticket))).scalar_one()
            t.status = TicketStatus.FAILED
            await db.flush()
            await db.execute(select(Ticket.id))                 # and an autoflushing query
            await db.commit()
        async with mk() as db:
            return [(r.kind, r.detail) for r in (await db.execute(select(TicketRunEvent))).scalars()]
    assert _run(go()) == [("run", {"outcome": "ended", "status": "FAILED"})]


def test_a_rolled_back_end_is_journaled_again_on_the_next_commit():
    """리뷰: '기록함' 표시를 커밋 성공 전에 세워, 커밋이 실패하면 다음 커밋에서 기록이 빠졌다."""
    async def go():
        mk = await _maker()
        async with mk() as db:
            run_fence.install(db, Run(1, 2))
            t = (await db.execute(select(Ticket))).scalar_one()
            t.status = TicketStatus.REGISTERED
            await db.flush()                                    # journal row goes out with it
            await db.rollback()                                 # … and comes back with it
            t = (await db.execute(select(Ticket))).scalar_one()
            t.status = TicketStatus.REGISTERED
            await db.commit()
        async with mk() as db:
            return [(r.kind, r.detail) for r in (await db.execute(select(TicketRunEvent))).scalars()]
    assert _run(go()) == [("run", {"outcome": "ended", "status": "REGISTERED"})]


def test_a_user_cancel_journals_the_end_of_the_live_generation(monkeypatch):
    """취소한 실행을 재등록하면 새 시도여야 한다 — 취소도 '끝남'이다."""
    te = _executor_module()
    events = []

    async def rec(kind, phase, detail=None, run=None):
        events.append((kind, phase, detail, run))

    ticket = SimpleNamespace(id=7, status=TicketStatus.PROCESSING, run_generation=4)

    class Sess:
        async def execute(self, *a, **k):
            return SimpleNamespace(scalar_one_or_none=lambda: ticket)

        async def commit(self):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(te, "async_session_maker", lambda: Sess())
    monkeypatch.setattr(te.run_fence, "record", rec)
    monkeypatch.setattr(te.claude_service, "cancel_ticket_execution", AsyncMock(return_value=True))
    monkeypatch.setattr(te.execution_logger, "log_ticket_warning", AsyncMock())
    ex = te.TicketExecutor.__new__(te.TicketExecutor)
    ex._processing_ticket_ids = {7}
    assert _run(ex.stop_ticket(7)) is True
    assert events == [("run", "done", {"outcome": "canceled"}, Run(7, 4))]


def test_startup_recovery_journals_a_completion_it_reconciles(monkeypatch):
    te = _executor_module()
    events = []

    async def rec(kind, phase, detail=None, run=None):
        events.append((kind, phase, detail, run))

    t = SimpleNamespace(id=9, project_id=1, title="t", commit_hash="c" * 40, status=TicketStatus.PROCESSING,
                        executor_owner=None, lease_expires_at=None, claimed_at=None, run_generation=6)

    class Sess:
        async def execute(self, stmt, params=None):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [t]))

        async def commit(self):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(te, "async_session_maker", lambda: Sess())
    monkeypatch.setattr(te.run_fence, "record", rec)
    monkeypatch.setattr(te.execution_logger, "log_ticket_warning", AsyncMock())
    monkeypatch.setattr(te.execution_logger, "log_system_info", AsyncMock())
    ex = te.TicketExecutor.__new__(te.TicketExecutor)
    ex.worker_id = "me"
    _run(ex.recover_stuck_tickets())
    assert t.status == TicketStatus.COMPLETED
    assert events == [("run", "done", {"outcome": "reconciled", "status": "COMPLETED"}, Run(9, 6))]


def test_the_end_is_journaled_once_even_after_a_later_rollback():
    async def go():
        mk = await _maker()
        async with mk() as db:
            run_fence.install(db, Run(1, 2))
            t = (await db.execute(select(Ticket))).scalar_one()
            t.status = TicketStatus.COMPLETED
            await db.commit()
            await db.execute(select(Ticket.id))                  # a new transaction …
            await db.rollback()                                  # … rolled back, unrelated
            t = (await db.execute(select(Ticket))).scalar_one()
            t.status = TicketStatus.FAILED                      # e.g. a late failure path
            await db.commit()
        async with mk() as db:
            return len((await db.execute(select(TicketRunEvent))).scalars().all())
    assert _run(go()) == 1
