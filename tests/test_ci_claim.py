"""CI 요청 선점 — 두 번째 공유 큐에 티켓과 같은 원자성을 붙인다.

`ci_worker_service._process_single_request` 의 주석은 원래 "Atomic claim" 이었지만 실제로는
SELECT 후 쓰기였다. 한 프로세스에서는 `_processing_requests`(메모리 집합)가 가려 줬지만, 인스턴스가
둘이면 **같은 커밋을 두 번 빌드·테스트·리뷰·배포**한다. 중복 배포가 그중 제일 비싸다.

한 단계 앞에도 경합이 있다: `_check_ticket_completion` 은 "이 프로젝트에 활성 요청이 없으면 만든다"
는 read-then-insert 라, 두 인스턴스가 같은 커밋에 요청을 둘 만든다. 그러면 각각은 정확히 한 번
claim 되지만 파이프라인은 여전히 두 번 돈다 — 그래서 **생성 결정**에도 짧은 advisory lock 이 필요하다.

임대는 티켓과 같다. 다만 회수 규칙이 하나 다르다: CI 파이프라인은 매번 새 워크스페이스로 클론하므로
**재시작이 안전**하다. 그래서 "이미 push 했으면 COMPLETED" 같은 분기가 없다(그 규칙은 커밋을 두 번
만들 수 없는 티켓 쪽 사정이다).
"""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services import ci_claim


class _TextResult:
    def __init__(self, rowcount=0, scalar=None):
        self.rowcount = rowcount
        self._scalar = scalar

    def scalar(self):
        return self._scalar


class _DB:
    def __init__(self, rowcounts=None):
        self.calls = []
        self.commits = 0
        self._rowcounts = list(rowcounts or [])

    async def execute(self, stmt, params=None):
        self.calls.append((str(stmt), params))
        return _TextResult(rowcount=self._rowcounts.pop(0) if self._rowcounts else 0)

    async def commit(self):
        self.commits += 1


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ------------------------------------------------------------------ the SQL ----

def test_the_claim_is_conditional_on_the_request_still_being_pending():
    """이 WHERE 절이 선점이다. 없으면 두 인스턴스가 같은 커밋을 빌드한다."""
    assert "WHERE id = :request_id AND status = 'PENDING'" in ci_claim.CLAIM_SQL
    assert "status = 'TESTING'" in ci_claim.CLAIM_SQL
    assert "executor_owner = :owner" in ci_claim.CLAIM_SQL


def test_renewal_only_touches_a_row_we_still_own():
    assert "status = 'TESTING'" in ci_claim.RENEW_SQL
    assert "executor_owner = :owner" in ci_claim.RENEW_SQL


def test_reclaim_requeues_only_an_expired_testing_row():
    assert "status = 'PENDING'" in ci_claim.RECLAIM_SQL
    assert "lease_expires_at < NOW()" in ci_claim.RECLAIM_SQL
    assert "status = 'TESTING'" in ci_claim.RECLAIM_SQL


def test_reclaim_has_no_already_pushed_branch_because_a_pipeline_is_restartable():
    """티켓에는 'push 했으면 COMPLETED' 가 있다 — 커밋을 두 번 만들 수 없기 때문이다.
    파이프라인은 새 클론에서 다시 돌 수 있으므로 그 분기가 없는 것이 맞다."""
    assert "COMPLETED" not in ci_claim.RECLAIM_SQL
    assert "commit_hash" not in ci_claim.RECLAIM_SQL


def test_the_create_lock_is_separate_from_the_ticket_selection_lock():
    """CI 생성이 티켓 고르기 뒤에서 기다리면 안 된다."""
    from app.services import ticket_claim
    assert ci_claim.CREATE_LOCK_NAME != ticket_claim.CLAIM_LOCK_NAME


# ------------------------------------------------------------------ claiming ----

def test_winning_the_claim_returns_true_and_passes_the_owner():
    db = _DB(rowcounts=[1])
    assert _run(ci_claim.claim_request(db, 42, owner="worker-1", lease=120)) is True
    assert db.calls[0][1] == {"owner": "worker-1", "lease": 120, "request_id": 42}
    assert db.commits == 1


def test_losing_the_claim_is_an_ordinary_false():
    assert _run(ci_claim.claim_request(_DB(rowcounts=[0]), 42, owner="worker-2")) is False


def test_renewal_reports_whether_we_still_hold_it():
    assert _run(ci_claim.renew_lease(_DB(rowcounts=[1]), 7, owner="w")) is True
    assert _run(ci_claim.renew_lease(_DB(rowcounts=[0]), 7, owner="w")) is False


def test_reclaim_counts_and_commits_only_when_something_moved():
    db = _DB(rowcounts=[3])
    assert _run(ci_claim.reclaim_expired(db)) == 3
    assert db.commits == 1
    quiet = _DB(rowcounts=[0])
    assert _run(ci_claim.reclaim_expired(quiet)) == 0
    assert quiet.commits == 0


def test_a_weird_rowcount_is_treated_as_a_loss():
    class _Odd(_DB):
        async def execute(self, stmt, params=None):
            return SimpleNamespace(rowcount=None)

    assert _run(ci_claim.claim_request(_Odd(), 1)) is False


# ------------------------------------------------------------------ restart recovery ----

NOW = datetime(2026, 9, 29, 12, 0, 0)


def _req(owner=None, expires=None):
    return SimpleNamespace(id=1, project_id=1, executor_owner=owner, lease_expires_at=expires)


def test_recovery_takes_its_own_and_legacy_rows():
    assert ci_claim.recoverable_on_startup(_req(owner="me"), owner="me", now=NOW) is True
    assert ci_claim.recoverable_on_startup(_req(owner=None), owner="me", now=NOW) is True


def test_recovery_leaves_a_sibling_pipeline_running():
    live = _req(owner="worker-2", expires=NOW + timedelta(minutes=3))
    assert ci_claim.recoverable_on_startup(live, owner="worker-1", now=NOW) is False


def test_recovery_requeues_an_expired_claim():
    dead = _req(owner="worker-2", expires=NOW - timedelta(seconds=1))
    assert ci_claim.recoverable_on_startup(dead, owner="worker-1", now=NOW) is True


# ------------------------------------------------------------------ the worker ----

def test_the_pipeline_claim_path_uses_the_conditional_update():
    """`_process_single_request` 가 옛 SELECT-후-쓰기로 되돌아가면 이 단언이 깨진다."""
    from pathlib import Path
    src = Path(__file__).resolve().parent.parent / "app" / "services" / "ci_worker_service.py"
    body = src.read_text(encoding="utf-8")
    fn = body[body.index("async def _process_single_request"):]
    fn = fn[:fn.index("\n    async def ", 10)] if "\n    async def " in fn[10:] else fn
    assert "ci_claim.claim_request(" in fn
    assert 'request.status = "TESTING"' not in fn


def test_the_create_scan_runs_under_the_advisory_lock():
    from pathlib import Path
    src = Path(__file__).resolve().parent.parent / "app" / "services" / "ci_worker_service.py"
    body = src.read_text(encoding="utf-8")
    fn = body[body.index("async def _check_ticket_completion"):]
    fn = fn[:fn.index("\n    async def ", 10)]
    assert "claim_lock(db, name=ci_claim.CREATE_LOCK_NAME)" in fn
    assert "if not held" in fn


def test_every_tick_reclaims_expired_leases():
    from pathlib import Path
    src = Path(__file__).resolve().parent.parent / "app" / "services" / "ci_worker_service.py"
    body = src.read_text(encoding="utf-8")
    fn = body[body.index("async def check_and_process"):]
    fn = fn[:fn.index("\n    async def ", 10)]
    assert "ci_claim.reclaim_expired(db)" in fn


def test_the_heartbeat_stops_when_the_claim_is_gone(monkeypatch):
    import sys
    from app.services.ci_worker_service import ci_worker

    CI = sys.modules["app.services.ci_worker_service"]
    monkeypatch.setattr(CI, "renew_interval_seconds", lambda *a, **k: 0.01)

    class _Session:
        async def __aenter__(self):
            return _DB()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(CI, "async_session_maker", lambda: _Session())
    calls = []

    async def fake_renew(db, request_id, *, owner=None, lease=None):
        calls.append(request_id)
        return len(calls) < 2

    monkeypatch.setattr(ci_claim, "renew_lease", fake_renew)
    _run(ci_worker._renew_ci_lease_until_done(11))
    assert calls == [11, 11]


def test_the_ci_worker_has_a_worker_identity_matching_the_ticket_claim():
    from app.services.ci_worker_service import ci_worker
    from app.services.ticket_claim import worker_id
    assert ci_worker.worker_id == worker_id()
