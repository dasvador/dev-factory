"""기록된 push 가 없다고 "push 안 했다"가 아니다 — 재실행 전에 원격에 묻는다.

남은 두 틈(push~기록 사이, 모델이 실행 중 직접 push)에서 다시 실행하면 같은 변경이 두 번
올라간다. 못박는 것:

- 찾은 커밋의 뜻은 **우리 행**(`model_finished_at`)이 정한다 — 모델이 쓰는 커밋 메시지가 아니다.
  끝난 뒤면 완료, 도중이면 사람 확인(FAILED, 자동 재등록 제외), 없으면 재등록, 모르면 보류.
- 원격 조회는 **트랜잭션 밖, 선택 tick 밖**에서 한다(리뷰 실측: fetch 동안 열린 트랜잭션이
  다른 인스턴스의 임대 갱신을 `Lock wait timeout` 으로 막았다).
- 선점은 이전 실행의 해시를 지운다 — 남아 있으면 이번 실행을 묻지도 않고 완료로 바꾼다.
"""
import ast
import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import push_probe, ticket_claim
from app.services.push_probe import ABSENT, FOUND, UNKNOWN, Candidate, Probe


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _log(*commits):
    """(sha, ct, message) newest first → `%H%x1f%ct%x1f%B%x1e`."""
    return "".join(f"{sha}\x1f{ct}\x1f{msg}\n\x1e" for sha, ct, msg in commits)


CLAIM = 1_700_000_000   # in the past: action_for refuses commit times after "now"
FINISHED = float(CLAIM + 100)   # when the model returned, in the default candidate


def _cand(tid=1, *, claimed=float(CLAIM), age=600, finished=True, url="git@x:r.git",
          branch="main", project_id=10):
    return Candidate(ticket_id=tid, project_id=project_id, claimed_epoch=claimed,
                     age_seconds=age, model_finished_epoch=FINISHED if finished else None,
                     repo_url=url, branch=branch)


# ------------------------------------------------------------------ which commit is this ticket's ----

@pytest.mark.parametrize("msg, ours", [
    ("[Ticket #123] 제목\n\n요약\n\nTicket #123", True),
    ("[Ticket #123] 모델이 직접 커밋", True),
    ("fix: something\n\nTicket #123", True),          # commit_only trailer
    ("[Ticket #1234] 다른 티켓", False),
    ("[Ticket #12] 다른 티켓", False),
    ("Update development documents (Ticket #123)", False),  # cache commit, pushed after ours
    ('Revert "[Ticket #123] 제목"', False),
    ("Fix: … (#123)", False),                          # #2798 shape — documented blind spot
    ("see Ticket #123 for context", False),
    ("", False),
])
def test_is_ticket_commit(msg, ours):
    assert push_probe.is_ticket_commit(123, msg) is ours


# ------------------------------------------------------------------ the judgement ----

def test_a_ticket_commit_after_the_claim_is_found():
    out = _log(("bbb", CLAIM + 300, "[Ticket #7] x"), ("aaa", CLAIM - 9999, "base"))
    assert push_probe.judge(7, CLAIM, out) == Probe(FOUND, "bbb", "ticket commit after the claim",
                                                    commit_time=CLAIM + 300)


def test_a_commit_from_an_earlier_run_is_not_this_run():
    """다시 등록된 완료 티켓 — 지난 실행의 커밋을 보고 이번 실행을 완료로 치면 안 된다."""
    out = _log(("ccc", CLAIM + 10, "unrelated"), ("bbb", CLAIM - 3600, "[Ticket #7] old run"))
    assert push_probe.judge(7, CLAIM, out).state == ABSENT


def test_clock_skew_margin_is_inclusive_and_bounded():
    inside = _log(("bbb", CLAIM - push_probe.CLOCK_SKEW_SECONDS, "[Ticket #7] x"))
    outside = _log(("bbb", CLAIM - push_probe.CLOCK_SKEW_SECONDS - 1, "[Ticket #7] x"))
    assert push_probe.judge(7, CLAIM, inside).state == FOUND
    assert push_probe.judge(7, CLAIM, outside).state == ABSENT


def test_the_newest_ticket_commit_is_the_one_recorded():
    out = _log(("new", CLAIM + 20, "[Ticket #7] retry"), ("old", CLAIM + 10, "[Ticket #7] first"))
    assert push_probe.judge(7, CLAIM, out).commit == "new"


def test_a_window_deeper_than_the_fetch_is_unknown_not_absent():
    """50개 전부 claim 이후면 더 아래에 이 티켓 커밋이 있을 수 있다 — '없다'고 단정하면 중복."""
    many = [(f"s{i}", CLAIM + 1000 - i, "other") for i in range(push_probe.PROBE_DEPTH)]
    assert push_probe.judge(7, CLAIM, _log(*many)).state == UNKNOWN


def test_a_full_fetch_that_reaches_below_the_claim_is_absent():
    many = [(f"s{i}", CLAIM + 1000 - i, "other") for i in range(push_probe.PROBE_DEPTH - 1)]
    many.append(("base", CLAIM - 9999, "base"))
    assert push_probe.judge(7, CLAIM, _log(*many)).state == ABSENT


def test_short_history_is_complete_so_absent():
    assert push_probe.judge(7, CLAIM, _log(("a", CLAIM + 5, "other"))).state == ABSENT
    assert push_probe.judge(7, CLAIM, "").state == ABSENT


# ------------------------------------------------------------------ what a verdict does ----

@pytest.mark.parametrize("state, finished, action", [
    (FOUND, True, push_probe.FINISH),
    (FOUND, False, push_probe.FAIL_SELF_PUSHED),   # mid-run self-push: a person looks
    (UNKNOWN, True, push_probe.HOLD),
    (UNKNOWN, False, push_probe.HOLD),
    (ABSENT, True, push_probe.REQUEUE),
    (ABSENT, False, push_probe.REQUEUE),
])
def test_action_is_decided_by_our_row_not_by_the_commit(state, finished, action):
    verdict = Probe(state, "c" * 40 if state == FOUND else None,
                    commit_time=int(FINISHED) + 10 if state == FOUND else None)
    assert push_probe.action_for(_cand(finished=finished), verdict) == action


@pytest.mark.parametrize("offset, action", [
    (+10, push_probe.FINISH),
    (-push_probe.FINISH_SKEW_SECONDS, push_probe.FINISH),
    (-push_probe.FINISH_SKEW_SECONDS - 1, push_probe.FAIL_SELF_PUSHED),
    (-600, push_probe.FAIL_SELF_PUSHED),
])
def test_a_commit_from_before_the_model_returned_is_a_mid_run_push(offset, action):
    """모델이 끝나기 전에 올린 WIP — 실행이 끝까지 갔어도 실행기의 마지막 push 가 빠졌을 수 있다."""
    verdict = Probe(FOUND, "c" * 40, commit_time=int(FINISHED) + offset)
    assert push_probe.action_for(_cand(finished=True), verdict) == action


def test_a_found_commit_without_a_time_is_not_called_finished():
    assert push_probe.action_for(_cand(finished=True), Probe(FOUND, "c" * 40)) == push_probe.FAIL_SELF_PUSHED


def test_a_forged_trailer_does_not_make_a_mid_run_push_finished():
    """리뷰 지적: 모델이 `Ticket #N` 꼬리 줄을 흉내내도, 모델이 안 끝났으면 완료가 아니다."""
    forged = push_probe.judge(7, CLAIM, _log(("w", CLAIM + 5, "[Ticket #7] WIP\n\nTicket #7")))
    assert push_probe.action_for(_cand(finished=False), forged) == push_probe.FAIL_SELF_PUSHED


# ------------------------------------------------------------------ verdict_for ----

def _probe_returning(result, calls=None):
    async def probe(url, branch, tid, since):
        if calls is not None:
            calls.append((url, branch, tid, since))
        return result
    return probe


def test_rows_without_claim_time_keep_the_old_behaviour():
    calls = []
    got = _run(push_probe.verdict_for(_cand(claimed=None), probe_fn=_probe_returning(Probe(FOUND), calls)))
    assert got.state == ABSENT and calls == []


def test_the_factory_itself_is_not_probed(monkeypatch):
    monkeypatch.setattr("app.core.identity.is_factory_project", lambda pid: pid == 99)
    calls = []
    got = _run(push_probe.verdict_for(_cand(project_id=99), probe_fn=_probe_returning(Probe(FOUND), calls)))
    assert got.state == ABSENT and calls == []


def test_a_project_without_repository_is_not_probed(monkeypatch):
    monkeypatch.setattr("app.core.identity.is_factory_project", lambda pid: False)
    calls = []
    got = _run(push_probe.verdict_for(_cand(url=None), probe_fn=_probe_returning(Probe(FOUND), calls)))
    assert got.state == ABSENT and calls == []


def test_the_probe_gets_the_projects_repository_and_claim(monkeypatch):
    monkeypatch.setattr("app.core.identity.is_factory_project", lambda pid: False)
    calls = []
    _run(push_probe.verdict_for(_cand(tid=5, url="git@x:repo.git", branch="dev"),
                                probe_fn=_probe_returning(Probe(ABSENT), calls)))
    assert calls == [("git@x:repo.git", "dev", 5, float(CLAIM))]


def test_unknown_for_too_long_is_requeued_not_parked_forever(monkeypatch):
    monkeypatch.setattr("app.core.identity.is_factory_project", lambda pid: False)
    old = _cand(age=push_probe.GIVE_UP_SECONDS)
    young = _cand(age=push_probe.GIVE_UP_SECONDS - 1)
    unknown = _probe_returning(Probe(UNKNOWN, None, "fetch: down"))
    assert _run(push_probe.verdict_for(old, probe_fn=unknown)).state == ABSENT
    assert _run(push_probe.verdict_for(young, probe_fn=unknown)).state == UNKNOWN


# ------------------------------------------------------------------ real git ----

def _git(cwd, *args, env=None):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, **(env or {})})


@pytest.fixture
def remote(tmp_path):
    bare = tmp_path / "remote.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    _git(work, "config", "user.email", "t@t")
    _git(work, "config", "user.name", "t")

    def commit(msg, ct, push=True, fname="f.txt"):
        (work / fname).write_text(f"{msg}{ct}")
        _git(work, "add", "-A")
        date = f"@{ct} +0000"
        _git(work, "commit", "-q", "-m", msg, env={"GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date})
        if push:
            _git(work, "push", "-q", str(bare), "HEAD:main")

    return SimpleNamespace(url=str(bare), work=work, commit=commit, tmp=tmp_path)


def test_probe_finds_this_runs_commit_on_a_real_remote(remote):
    now = int(time.time())
    remote.commit("base", now - 7200)
    remote.commit("[Ticket #55] 작업\n\nTicket #55", now - 60)
    got = push_probe.probe_sync(remote.url, "main", 55, now - 600)
    assert got.state == FOUND and len(got.commit) == 40


def test_probe_absent_when_only_an_earlier_run_pushed(remote):
    now = int(time.time())
    remote.commit("[Ticket #55] 지난 실행", now - 7200)
    remote.commit("other", now - 30)
    assert push_probe.probe_sync(remote.url, "main", 55, now - 600).state == ABSENT


def test_probe_finds_the_commit_under_a_merge(remote):
    """`pull --no-rebase` 경로: 원격 HEAD 는 merge 커밋이고 이 티켓 커밋은 그 부모다."""
    now = int(time.time())
    remote.commit("base", now - 7200)
    w = remote.work
    _git(w, "checkout", "-q", "-b", "side")
    remote.commit("[Ticket #55] 작업\n\nTicket #55", now - 120, push=False, fname="ours.txt")
    _git(w, "checkout", "-q", "main")
    remote.commit("someone else", now - 100, push=False, fname="theirs.txt")
    date = f"@{now - 90} +0000"
    _git(w, "merge", "-q", "--no-ff", "-m", "Merge", "side",
         env={"GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date})
    _git(w, "push", "-q", remote.url, "HEAD:main")
    got = push_probe.probe_sync(remote.url, "main", 55, now - 600)
    assert got.state == FOUND


def test_probe_default_branch_when_none(remote):
    now = int(time.time())
    remote.commit("[Ticket #55] x", now - 10)
    assert push_probe.probe_sync(remote.url, None, 55, now - 600).state == FOUND


@pytest.mark.parametrize("url, branch", [("/nonexistent/repo.git", "main"), (None, "nobranch")])
def test_an_unreachable_remote_or_missing_branch_is_unknown(remote, url, branch):
    remote.commit("base", int(time.time()))
    got = push_probe.probe_sync(url or remote.url, branch, 55, time.time() - 600)
    assert got.state == UNKNOWN and got.detail.startswith("fetch")


def test_a_repository_url_that_looks_like_an_option_is_never_run(remote):
    """리뷰 실측: `--upload-pack=touch …` 가 명령으로 실행됐다."""
    marker = remote.tmp / "PWNED"
    got = push_probe.probe_sync(f"--upload-pack=touch {marker}", "main", 1, time.time())
    assert got.state == UNKNOWN and not marker.exists()


def test_an_option_looking_url_is_refused_before_git_runs(monkeypatch):
    ran = []
    monkeypatch.setattr(push_probe, "_git", lambda *a: ran.append(a))
    got = push_probe.probe_sync("--upload-pack=x", "main", 1, time.time())
    assert got.state == UNKNOWN and got.detail.startswith("refusing") and ran == []


def test_the_url_is_passed_after_end_of_options(monkeypatch):
    """거부를 지나친 무엇이든 git 이 옵션으로 읽지 않게 `--` 뒤에 둔다."""
    seen = []
    monkeypatch.setattr(push_probe, "_git", lambda cwd, *a: (seen.append(a), SimpleNamespace(
        returncode=0 if a[0] == "init" else 1, stderr="stop", stdout=""))[1])
    push_probe.probe_sync("git@x:r.git", "main", 1, time.time())
    fetch = next(a for a in seen if a[0] == "fetch")
    assert fetch.index("--") < fetch.index("git@x:r.git")


def test_the_probe_cleans_up_its_temp_repo(remote, monkeypatch):
    made = []
    real = push_probe.tempfile.mkdtemp
    monkeypatch.setattr(push_probe.tempfile, "mkdtemp", lambda **kw: made.append(real(**kw)) or made[-1])
    remote.commit("base", int(time.time()))
    push_probe.probe_sync(remote.url, "main", 1, time.time())
    assert made and not os.path.exists(made[0])


# ------------------------------------------------------------------ fake sessions ----

class _Rows:
    def __init__(self, rows=(), rowcount=0):
        self._rows = list(rows)
        self.rowcount = rowcount

    def fetchall(self):
        return self._rows


class _Session:
    """SQL 로 답을 고르는 가짜 세션. 열린 세션 수를 공유 카운터에 기록한다."""

    def __init__(self, log, answers, open_counter):
        self.log, self.answers, self.open = log, answers, open_counter

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        self.log.append(("execute", sql, params))
        if sql.lstrip().upper().startswith("INSERT"):
            return _Rows(rowcount=1)                   # journal rows
        for needle, res in self.answers:
            if needle in sql:
                return res
        return _Rows(rowcount=1)

    async def commit(self):
        self.log.append(("commit", None, None))

    async def __aenter__(self):
        self.open[0] += 1
        return self

    async def __aexit__(self, *a):
        self.open[0] -= 1
        return False


# ------------------------------------------------------------------ reclaim: read, then let go ----

def test_reclaim_ends_its_transaction_and_probes_nothing():
    log, opened = [], [0]
    row = (7, 10, CLAIM, 600, CLAIM + 100, "git@x:r.git", "dev")
    db = _Session(log, [("SELECT id FROM tickets", _Rows([(3,), (4,)])),
                        ("UPDATE tickets SET status = 'COMPLETED'", _Rows(rowcount=1)),
                        ("SELECT t.id", _Rows([row]))], opened)
    got = _run(ticket_claim.reclaim_expired_leases(db))
    assert got["completed"] == 2
    assert got["candidates"] == [Candidate(7, 10, float(CLAIM), 600, float(CLAIM + 100), "git@x:r.git", "dev")]
    assert log[-1][0] == "commit", "트랜잭션을 닫고 돌아가야 한다 — 그 뒤의 느린 일이 잠금을 쥐지 않게"


def test_reclaim_commits_even_when_nothing_changed():
    """0행 UPDATE 도 RR 에서 스캔한 행을 잠근다 — 바뀐 게 없어도 트랜잭션을 닫는다."""
    log, opened = [], [0]
    db = _Session(log, [("SELECT id FROM tickets", _Rows([])), ("SELECT t.id", _Rows([]))], opened)
    assert _run(ticket_claim.reclaim_expired_leases(db)) == {"completed": 0, "candidates": []}
    assert ("commit", None, None) in log


def test_candidates_carry_unknown_claim_time_as_none():
    log, opened = [], [0]
    db = _Session(log, [("SELECT id FROM tickets", _Rows([])),
                        ("SELECT t.id", _Rows([(8, None, None, None, None, None, None)]))], opened)
    (c,) = _run(ticket_claim.reclaim_expired_leases(db))["candidates"]
    assert c.claimed_epoch is None and c.age_seconds is None and c.model_finished_epoch is None


# ------------------------------------------------------------------ resolve: probe, then a short write ----

def _maker(log, opened, rowcount=1):
    return lambda: _Session(log, [("UPDATE", _Rows(rowcount=rowcount))], opened)


def test_resolve_applies_each_action_in_its_own_short_transaction(monkeypatch):
    monkeypatch.setattr("app.core.identity.is_factory_project", lambda pid: False)
    log, opened = [], [0]
    seen_open = []
    verdicts = {1: Probe(FOUND, "f" * 40, commit_time=int(FINISHED) + 1), 2: Probe(ABSENT),
                3: Probe(UNKNOWN, None, "down"), 4: Probe(FOUND, "m" * 40, commit_time=CLAIM + 5)}

    async def probe(url, branch, tid, since):
        seen_open.append(opened[0])
        return verdicts[tid]

    cands = [_cand(1, finished=True), _cand(2), _cand(3), _cand(4, finished=False)]
    got = _run(ticket_claim.resolve_abandoned(cands, session_maker=_maker(log, opened), probe_fn=probe))
    assert got == {"requeued": 1, "completed": 1, "held": 1, "failed": 1}
    assert seen_open == [0, 0, 0, 0], "원격 조회 동안 열린 DB 세션이 없어야 한다"
    updates = [(sql, p) for kind, sql, p in log if kind == "execute" and sql.startswith("UPDATE")]
    journals = [p for kind, sql, p in log if kind == "execute" and sql.startswith("INSERT")]
    assert journals == [{"ticket_id": 1, "status": "COMPLETED"}, {"ticket_id": 4, "status": "FAILED"}], \
        "조정으로 끝난 행은 끝난 것으로 기록 — 나중 재등록이 이어 가지 않게"
    assert [p["ticket_id"] for _, p in updates] == [1, 2, 3, 4]
    assert "SET status = 'COMPLETED', commit_hash = :commit" in updates[0][0] and updates[0][1]["commit"] == "f" * 40
    assert "SET status = 'REGISTERED'" in updates[1][0]
    assert "INTERVAL :hold SECOND" in updates[2][0] and updates[2][1]["hold"] == push_probe.HOLD_SECONDS
    assert "SET status = 'FAILED'" in updates[3][0]
    assert updates[3][1]["kind"] == push_probe.SELF_PUSHED_KIND and "mmmmmmmm" in updates[3][1]["reason"]
    assert [k for k, _, _ in log].count("commit") == 4


def test_resolve_counts_only_rows_it_actually_changed(monkeypatch):
    """조회와 쓰기 사이에 주인이 살아났거나 취소됐으면 가드가 0행으로 막는다."""
    monkeypatch.setattr("app.core.identity.is_factory_project", lambda pid: False)
    log, opened = [], [0]
    got = _run(ticket_claim.resolve_abandoned(
        [_cand(1)], session_maker=_maker(log, opened, rowcount=0),
        probe_fn=_probe_returning(Probe(FOUND, "f" * 40, commit_time=int(FINISHED) + 1))))
    assert got["completed"] == 0


def test_every_per_row_update_keeps_the_abandoned_guard():
    for sql in (ticket_claim.RECLAIM_SQL, ticket_claim.FINISH_PUSHED_SQL,
                ticket_claim.FAIL_SELF_PUSHED_SQL, ticket_claim.HOLD_SQL):
        assert "id = :ticket_id" in sql
        assert "status = 'PROCESSING'" in sql
        assert "commit_hash IS NULL" in sql
        assert "lease_expires_at < NOW()" in sql


def test_the_claim_starts_a_new_run_record():
    """이전 실행의 해시가 남으면 끊긴 이번 실행을 묻지도 않고 COMPLETED 로 바꾼다(리뷰 지적)."""
    sql = ticket_claim.CLAIM_SQL
    for part in ("claimed_at = NOW()", "commit_hash = NULL", "commit_url = NULL",
                 "model_finished_at = NULL"):
        assert part in sql


def test_claim_time_is_read_as_an_epoch_by_the_database():
    """naive DATETIME 을 파이썬 TZ 로 해석하지 않는다 — DB 세션 TZ 로 epoch 를 받는다."""
    assert "UNIX_TIMESTAMP(t.claimed_at)" in ticket_claim.ABANDONED_UNPUSHED_SQL


# ------------------------------------------------------------------ restart recovery ----

class _Scalars:
    def __init__(self, items):
        self._items = items

    def all(self):
        return self._items


class _RecoveryDB:
    def __init__(self, tickets):
        self.tickets, self.calls, self.commits = tickets, [], 0

    async def execute(self, stmt, params=None):
        if params is None:
            return SimpleNamespace(scalars=lambda: _Scalars(self.tickets))
        self.calls.append((str(stmt), params))
        return _Rows(rowcount=1)

    async def commit(self):
        self.commits += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _ticket(tid, commit_hash=None, claimed=True):
    from datetime import datetime
    from app.models.ticket import TicketStatus
    return SimpleNamespace(id=tid, project_id=10, title="t", commit_hash=commit_hash,
                           status=TicketStatus.PROCESSING, executor_owner=None, run_generation=3,
                           lease_expires_at=None, claimed_at=datetime.now() if claimed else None)


@pytest.fixture
def recovery(monkeypatch):
    from unittest.mock import AsyncMock
    from app.services import ticket_executor as te

    def setup(tickets):
        db = _RecoveryDB(tickets)
        monkeypatch.setattr(te, "async_session_maker", lambda: db)
        monkeypatch.setattr(te.execution_logger, "log_ticket_warning", AsyncMock())
        monkeypatch.setattr(te.execution_logger, "log_system_info", AsyncMock())
        monkeypatch.setattr(push_probe, "probe", lambda *a, **k: pytest.fail("기동에서 원격을 직접 묻지 않는다"))
        monkeypatch.setattr(te.run_fence, "record", AsyncMock())   # never the real database
        ex = te.TicketExecutor.__new__(te.TicketExecutor)
        ex.worker_id = "me"
        _run(ex.recover_stuck_tickets())
        return db

    return setup


def test_restart_hands_an_unrecorded_run_to_the_remote_check(recovery):
    from app.models.ticket import TicketStatus
    t = _ticket(2)
    db = recovery([t])
    assert t.status == TicketStatus.PROCESSING, "기동에서 재등록하지 않는다 — 원격 판정이 정한다"
    assert db.calls == [(ticket_claim.EXPIRE_FOR_PROBE_SQL, {"ticket_id": 2, "claimed_at": t.claimed_at})]
    assert db.commits == 1


def test_restart_leaves_a_row_re_claimed_meanwhile_alone(recovery, monkeypatch):
    """EXPIRE 가 0행 = 그 사이 다른 인스턴스가 다시 선점 — 남의 것이다, 기록하지도 않는다."""
    from app.models.ticket import TicketStatus
    monkeypatch.setattr(_RecoveryDB, "execute", _zero_rows_execute)
    t = _ticket(6)
    recovery([t])
    from app.services import ticket_executor as te
    assert t.status == TicketStatus.PROCESSING
    assert te.execution_logger.log_ticket_warning.await_count == 0


async def _zero_rows_execute(self, stmt, params=None):
    if params is None:
        return SimpleNamespace(scalars=lambda: _Scalars(self.tickets))
    self.calls.append((str(stmt), params))
    return _Rows(rowcount=0)


def test_restart_requeues_a_row_that_predates_claimed_at(recovery):
    from app.models.ticket import TicketStatus
    t = _ticket(3, claimed=False)
    db = recovery([t])
    assert t.status == TicketStatus.REGISTERED and db.calls == []


def test_restart_completes_a_ticket_with_a_recorded_hash(recovery):
    from app.models.ticket import TicketStatus
    t = _ticket(4, commit_hash="b" * 40)
    db = recovery([t])
    assert t.status == TicketStatus.COMPLETED and db.calls == []


def test_expire_for_probe_only_touches_an_unrecorded_processing_row():
    sql = ticket_claim.EXPIRE_FOR_PROBE_SQL
    assert "status = 'PROCESSING'" in sql and "commit_hash IS NULL" in sql and "id = :ticket_id" in sql
    assert "claimed_at = :claimed_at" in sql   # 그 사이 다른 인스턴스가 다시 선점했으면 건드리지 않는다
    assert "DATE_SUB(NOW()" in sql   # already expired → the first tick lists it


# ------------------------------------------------------------------ the executor wiring ----

def test_only_one_background_resolver_runs_at_a_time(monkeypatch):
    from app.services import ticket_executor as te
    started = []

    async def slow(cands, *, session_maker, probe_fn=None):
        started.append(cands)
        await asyncio.sleep(0.05)

    monkeypatch.setattr(te.ticket_claim, "resolve_abandoned", slow)
    ex = te.TicketExecutor.__new__(te.TicketExecutor)

    async def go():
        ex._resolve_abandoned_in_background(["a"])
        ex._resolve_abandoned_in_background(["b"])   # still running → skipped
        await asyncio.sleep(0.1)
        ex._resolve_abandoned_in_background(["c"])   # finished → a new one
        await asyncio.sleep(0.1)

    _run(go())
    assert started == [["a"], ["c"]]


def _executor_tree():
    src = Path(__file__).resolve().parents[1] / "app" / "services" / "ticket_executor.py"
    return ast.parse(src.read_text(encoding="utf-8"))


def _mark_calls(fn):
    out = []
    for n in ast.walk(fn):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "_mark_model_running":
            running = next(k.value.value for k in n.keywords if k.arg == "running")
            out.append((n.lineno, running))
    return sorted(out)


def _fn(name):
    return next(n for n in ast.walk(_executor_tree())
                if isinstance(n, ast.AsyncFunctionDef) and n.name == name)


def test_the_model_finished_mark_comes_before_anything_is_committed_to_git():
    """표시가 git 커밋보다 늦으면, 그 사이에 죽은 실행은 끝났는데도 '도중 push'로 판정된다."""
    fn = _fn("_process_ticket_in_scope")
    marks = _mark_calls(fn)
    commit_only = min(n.lineno for n in ast.walk(fn) if isinstance(n, ast.Call)
                      and isinstance(n.func, ast.Attribute) and n.func.attr == "commit_only")
    assert marks and marks[0][1] is False and marks[0][0] < commit_only


def test_the_forced_retry_clears_the_mark_while_the_model_runs_again():
    """재리뷰 지적: 표시가 찍힌 채 재시도 중 WIP 를 push 하고 죽으면 COMPLETED 가 됐다."""
    fn = _fn("_process_ticket_in_scope")
    retry = next(n.lineno for n in ast.walk(fn) if isinstance(n, ast.Call)
                 and getattr(n.func, "id", "") == "_run_ai"
                 and any("_NO_CHANGE_ESCALATION" in ast.unparse(a) for a in n.args))
    marks = _mark_calls(fn)
    before = [r for line, r in marks if line < retry]
    after = [r for line, r in marks if line > retry]
    assert before and before[-1] is True, "재시도 직전에 running=True"
    assert after and after[0] is False, "재시도가 돌아오면 running=False"


def test_marking_commits_at_once_on_the_db_clock():
    from app.services import ticket_executor as te
    log, opened = [], [0]
    db = _Session(log, [], opened)
    ex = te.TicketExecutor.__new__(te.TicketExecutor)
    ex.worker_id = "me"
    _run(ex._mark_model_running(db, 9, running=False))
    _run(ex._mark_model_running(db, 9, running=True))
    assert all(p == {"ticket_id": 9, "owner": "me"} for k, _, p in log if k == "execute")
    assert [(k, sql) for k, sql, _ in log] == [
        ("execute", ticket_claim.MODEL_FINISHED_SQL), ("commit", None),
        ("execute", ticket_claim.MODEL_RUNNING_SQL), ("commit", None)]
    assert "model_finished_at = NOW()" in ticket_claim.MODEL_FINISHED_SQL
    assert "model_finished_at = NULL" in ticket_claim.MODEL_RUNNING_SQL
    for sql in (ticket_claim.MODEL_FINISHED_SQL, ticket_claim.MODEL_RUNNING_SQL):
        assert "executor_owner = :owner" in sql and "status = 'PROCESSING'" in sql


def test_a_commit_dated_in_the_future_is_not_called_finished():
    """재리뷰 3 재현: GIT_COMMITTER_DATE 를 미래로 둔 WIP 가 finish 로 판정됐다."""
    now = float(CLAIM + 1000)
    honest = Probe(FOUND, "c" * 40, commit_time=int(FINISHED) + 10)
    forged = Probe(FOUND, "c" * 40, commit_time=int(now + push_probe.CLOCK_SKEW_SECONDS + 1))
    edge = Probe(FOUND, "c" * 40, commit_time=int(now + push_probe.CLOCK_SKEW_SECONDS))
    assert push_probe.action_for(_cand(), honest, now=now) == push_probe.FINISH
    assert push_probe.action_for(_cand(), forged, now=now) == push_probe.FAIL_SELF_PUSHED
    assert push_probe.action_for(_cand(), edge, now=now) == push_probe.FINISH


def test_a_failing_resolver_is_logged_and_does_not_block_the_next(monkeypatch, caplog):
    from app.services import ticket_executor as te
    calls = []

    async def boom(cands, *, session_maker, probe_fn=None):
        calls.append(cands)
        raise RuntimeError("remote exploded")

    monkeypatch.setattr(te.ticket_claim, "resolve_abandoned", boom)
    ex = te.TicketExecutor.__new__(te.TicketExecutor)

    async def go():
        ex._resolve_abandoned_in_background(["a"])
        await asyncio.sleep(0.02)
        ex._resolve_abandoned_in_background(["b"])
        await asyncio.sleep(0.02)

    with caplog.at_level("ERROR"):
        _run(go())
    assert calls == [["a"], ["b"]]
    assert "[Claim] resolving abandoned rows failed" in caplog.text and "remote exploded" in caplog.text


def test_a_self_pushed_failure_is_neither_auto_reregistered_nor_counted_as_an_attempt():
    from app.services import ticket_executor as te
    assert push_probe.SELF_PUSHED_KIND in te._NO_AUTO_RETRY_FAILURE_KINDS
    assert push_probe.SELF_PUSHED_KIND in te._NON_ATTEMPT_FAILURE_KINDS


# ------------------------------------------------------------------ the journaled push intent ----

def test_the_commit_this_run_was_about_to_push_settles_it():
    """일지의 push 의도 SHA 가 원격에 있으면 표식·시계를 보지 않는다 — 모델이 위조할 수 없는 신호."""
    out = _log(("other", CLAIM + 900, "[Ticket #7] 모델 WIP"), ("ours", CLAIM + 300, "Merge branch 'main'"))
    got = push_probe.judge(7, CLAIM, out, intent_sha="ours")
    assert got.state == FOUND and got.commit == "ours" and got.intended and got.commit_time == CLAIM + 300


def test_an_intended_commit_finishes_even_without_the_model_mark_or_a_sane_clock():
    """채택한 모델 자기 커밋(표시 전 시각)도, 미래 시각도 — 우리가 push 하려던 그 SHA 면 완료."""
    for cand in (_cand(finished=False), _cand(finished=True)):
        verdict = Probe(FOUND, "s" * 40, commit_time=10**10, intended=True)
        assert push_probe.action_for(cand, verdict) == push_probe.FINISH


def test_an_intent_that_never_landed_falls_back_to_the_marker_judgement():
    out = _log(("wip", CLAIM + 50, "[Ticket #7] WIP"))
    got = push_probe.judge(7, CLAIM, out, intent_sha="never-pushed")
    assert got.state == FOUND and got.commit == "wip" and not got.intended
    assert push_probe.action_for(_cand(finished=False), got) == push_probe.FAIL_SELF_PUSHED


def test_the_intent_comes_from_this_generations_journal():
    sql = ticket_claim.ABANDONED_UNPUSHED_SQL
    assert "e.generation = t.run_generation" in sql
    assert "e.kind = 'push' AND e.phase = 'intent'" in sql
    assert "ORDER BY e.id DESC LIMIT 1" in sql


def test_candidates_carry_the_push_intent():
    log, opened = [], [0]
    row = (7, 10, CLAIM, 600, CLAIM + 100, "git@x:r.git", "dev", "abc123")
    db = _Session(log, [("SELECT id FROM tickets", _Rows([])), ("SELECT t.id", _Rows([row]))], opened)
    (c,) = _run(ticket_claim.reclaim_expired_leases(db))["candidates"]
    assert c.push_intent_sha == "abc123"


def test_the_real_probe_finds_the_intended_sha_under_a_merge(remote):
    now = int(time.time())
    remote.commit("base", now - 7200)
    w = remote.work
    _git(w, "checkout", "-q", "-b", "side")
    remote.commit("아무 메시지", now - 120, push=False, fname="ours.txt")
    _git(w, "checkout", "-q", "main")
    remote.commit("someone else", now - 100, push=False, fname="theirs.txt")
    date = f"@{now - 90} +0000"
    _git(w, "merge", "-q", "--no-ff", "-m", "Merge", "side",
         env={"GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date})
    _git(w, "push", "-q", remote.url, "HEAD:main")
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=w, capture_output=True, text=True).stdout.strip()
    got = push_probe.probe_sync(remote.url, "main", 55, now - 600, intent_sha=head)
    assert got.state == FOUND and got.intended and got.commit == head


def test_verdict_for_passes_the_intent_to_the_real_probe(monkeypatch):
    monkeypatch.setattr("app.core.identity.is_factory_project", lambda pid: False)
    seen = {}

    async def fake(url, branch, tid, since, intent_sha=None):
        seen["intent"] = intent_sha
        return Probe(ABSENT)

    monkeypatch.setattr(push_probe, "probe", fake)
    c = Candidate(1, 10, float(CLAIM), 60, None, "git@x:r.git", "main", push_intent_sha="abc")
    _run(push_probe.verdict_for(c))
    assert seen == {"intent": "abc"}
