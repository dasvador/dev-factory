"""Tests for CI Worker deploy-hold logic (P1).

A FAILED ticket must hold the deploy ONLY when it is newer than the latest
completed ticket. An older/unrelated failure that the latest completion
supersedes must not block deploying newer, successfully-completed work.
(Regression: a loop-dismissed bug ticket #2562 silently blocked the deploy of
an unrelated completed fix #2563.)
"""

from datetime import datetime

from app.services.ci_worker_service import CIWorker


class _T:
    """Minimal stand-in for a Ticket row (only id + updated_time are read)."""

    def __init__(self, tid, updated_time):
        self.id = tid
        self.updated_time = updated_time


def _dt(minute):
    return datetime(2026, 7, 14, 8, minute, 0)


class TestBlockingFailure:
    def test_older_failure_does_not_block(self):
        # Latest completed (08:33) is newer than the failure (08:01) -> deploy proceeds.
        latest_completed = _T(2563, _dt(33))
        failed = [_T(2562, _dt(1))]
        assert CIWorker._blocking_failure(latest_completed, failed) is None

    def test_newer_failure_blocks(self):
        # A failure that happened AFTER the latest completion -> the project's most
        # recent state is broken -> hold the deploy.
        latest_completed = _T(2563, _dt(20))
        failed = [_T(2570, _dt(40))]
        blocking = CIWorker._blocking_failure(latest_completed, failed)
        assert blocking is not None and blocking.id == 2570

    def test_no_failures_does_not_block(self):
        assert CIWorker._blocking_failure(_T(1, _dt(10)), []) is None

    def test_returns_newest_blocking_when_mixed(self):
        # failed list is newest-first; an older failure is superseded, a newer one blocks.
        latest_completed = _T(100, _dt(30))
        failed = [_T(103, _dt(50)), _T(101, _dt(10))]  # newest-first
        blocking = CIWorker._blocking_failure(latest_completed, failed)
        assert blocking is not None and blocking.id == 103

    def test_equal_timestamp_does_not_block(self):
        # Same instant is not "newer" -> completion wins, deploy proceeds.
        latest_completed = _T(1, _dt(30))
        failed = [_T(2, _dt(30))]
        assert CIWorker._blocking_failure(latest_completed, failed) is None

    def test_missing_completed_time_is_safe(self):
        assert CIWorker._blocking_failure(_T(1, None), [_T(2, _dt(30))]) is None


class TestWarnThrottleState:
    def test_worker_initializes_hold_warned_set(self):
        w = CIWorker()
        assert w._deploy_hold_warned == set()


# ── 테스트·빌드 게이트와 배포 게이트는 분리돼 있다 ───────────────────────────
#
# 2026-08-30 조사: `_check_ticket_completion` 이 CI 요청을 만들기 전에 그 프로젝트의
# PROCESSING/REGISTERED 티켓을 보고 있으면 통째로 건너뛰었다. 배포 규칙이 테스트를
# 단속한 것이고, 배포 유예는 `post_commit_pipeline.run` 이 **새 세션으로 다시 읽어**
# 이미 따로 하고 있었다. 대가는 파이프라인 실행률 p70 77% · p71 56% 였고, 안 돌린
# 커밋의 파손이 다음에 도는 티켓에 청구됐다(#3724 → 실제 원인 #3721/#3722).

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import app.services.ci_worker_service as ci_mod
from app.models.ticket import TicketStatus


class _Res:
    """`db.execute(...)` 반환값 흉내 — `.scalars().all()/.first()` 만 쓰인다."""

    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


class _Session:
    """엔티티별 **순서대로** 답을 돌려주는 가짜 세션.

    🔴 이 순서 의존이 이 테스트의 감지 장치다. 큐 게이트가 되살아나면 첫 번째 Ticket
    조회가 「진행 중 티켓」 조회가 되고, 거기에 완료 티켓 답이 실려 truthy 가 되어
    함수가 `continue` 로 빠진다 → CI 요청이 안 만들어져 아래 단언이 깨진다.
    """

    def __init__(self, projects, ci_rows, ticket_rows):
        self._answers = {"Project": list(projects), "CITestRequest": list(ci_rows),
                         "Ticket": list(ticket_rows)}
        self.added = []
        self.commit = AsyncMock()

    async def execute(self, stmt):
        name = stmt.column_descriptions[0]["entity"].__name__
        queue = self._answers[name]
        return _Res(queue.pop(0) if queue else [])

    def add(self, obj):
        self.added.append(obj)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _run_check(session):
    worker = CIWorker()
    with patch.object(ci_mod, "async_session_maker", lambda: session), \
         patch.object(ci_mod, "logger", MagicMock()):
        asyncio.run(worker._check_ticket_completion())
    return session.added


class TestPipelineRunsWhileTheQueueIsBusy:
    def _project(self):
        return MagicMock(id=70, name="minnanocare-jp", is_active=True)

    def _completed(self):
        t = MagicMock(id=3723, status=TicketStatus.COMPLETED, updated_time=_dt(30))
        t.commit_hash, t.commit_url = "abc123", None
        return t

    def test_a_busy_queue_no_longer_blocks_the_unit_test(self):
        """🔴 본론 — 진행 중 티켓이 있어도 완료된 티켓의 파이프라인은 열려야 한다."""
        session = _Session(
            projects=[[self._project()]],
            ci_rows=[[], []],                      # 활성 요청 없음 · 직전 CI 없음
            ticket_rows=[[self._completed()], []],  # 완료 1건 · FAILED 없음
        )

        added = _run_check(session)

        assert len(added) == 1, "큐가 바쁘다는 이유로 테스트를 건너뛰면 안 된다"
        assert added[0].commit_hash == "abc123"

    def test_a_newer_failure_still_holds_the_deploy(self):
        """배포 홀드는 그대로다 — 이 PR 이 떼어낸 것은 큐 게이트뿐이다."""
        failed = MagicMock(id=3799, status=TicketStatus.FAILED, updated_time=_dt(50))
        session = _Session(
            projects=[[self._project()]],
            ci_rows=[[], []],
            ticket_rows=[[self._completed()], [failed]],
        )

        assert _run_check(session) == []

    def test_an_active_ci_request_still_wins(self):
        """이미 도는 요청이 있으면 새로 만들지 않는다 — 중복 파이프라인 방지."""
        session = _Session(
            projects=[[self._project()]],
            ci_rows=[[MagicMock(id=1)]],
            ticket_rows=[[self._completed()], []],
        )

        assert _run_check(session) == []


class TestTheFactoryHasNoCIRequest:
    def test_a_factory_ticket_opens_no_ci_request(self, monkeypatch):
        """팩토리 티켓은 PR 브랜치에서 끝난다. 이 파이프라인은 프로젝트 브랜치를 클론하므로
        변경 없는 코드를 테스트·배포하게 된다 — 요청 자체를 만들지 않는다."""
        monkeypatch.setenv("FACTORY_PROJECT_ID", "70")
        project = MagicMock(id=70, name="factory", is_active=True)
        done = MagicMock(id=1, status=TicketStatus.COMPLETED, updated_time=_dt(30))
        done.commit_hash, done.commit_url = "abc123", None
        session = _Session(projects=[[project]], ci_rows=[[], []], ticket_rows=[[done], []])
        assert _run_check(session) == []

    def test_other_projects_still_get_one(self, monkeypatch):
        monkeypatch.setenv("FACTORY_PROJECT_ID", "71")
        project = MagicMock(id=70, name="app", is_active=True)
        done = MagicMock(id=1, status=TicketStatus.COMPLETED, updated_time=_dt(30))
        done.commit_hash, done.commit_url = "abc123", None
        session = _Session(projects=[[project]], ci_rows=[[], []], ticket_rows=[[done], []])
        assert len(_run_check(session)) == 1
