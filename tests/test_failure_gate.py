"""실패 차단 판정(app/services/failure_gate.py) 단위 테스트.

이 규칙은 PR #118 이 CI 배포에 대해 정한 것이고, 이 PR 에서 브라우저 테스트·코드 리뷰·
대시보드까지 같은 판정을 쓰게 했다. 그래서 여기서 지키는 것은 두 가지다 —
(1) #118 의 원래 동작이 바뀌지 않았는가, (2) park(사람 호출)이 나이 규칙에 먹히지 않는가.
"""

from datetime import datetime, timedelta

import pytest

from app.services.failure_gate import (
    ALWAYS_BLOCKING_FAILURE_KINDS,
    blocking_failure,
)


class _T:
    """테스트용 티켓 스텁 — updated_time / failure_kind 만 본다."""

    def __init__(self, tid, updated_time, failure_kind=None):
        self.id = tid
        self.updated_time = updated_time
        self.failure_kind = failure_kind


NOW = datetime(2026, 8, 4, 12, 0, 0)
EARLIER = NOW - timedelta(hours=3)
LATER = NOW + timedelta(hours=3)


# ---------------------------------------------------------------- #118 원래 동작

def test_failure_newer_than_latest_completion_blocks():
    """최신 완료보다 새로운 실패는 막는다."""
    latest_completed = _T(1, NOW)
    failed = [_T(2, LATER)]
    assert blocking_failure(latest_completed, failed).id == 2


def test_failure_older_than_latest_completion_does_not_block():
    """최신 완료가 덮은 오래된 실패는 막지 않는다 — #118 의 요점."""
    latest_completed = _T(1, NOW)
    failed = [_T(2, EARLIER)]
    assert blocking_failure(latest_completed, failed) is None


def test_newest_blocking_failure_is_returned():
    latest_completed = _T(1, NOW)
    failed = [_T(3, LATER + timedelta(hours=1)), _T(2, LATER)]
    assert blocking_failure(latest_completed, failed).id == 3


def test_no_completed_ticket_does_not_block():
    """완료 티켓이 없으면 비교 기준이 없다 — 신규 프로젝트를 잠그지 않는다."""
    assert blocking_failure(None, [_T(2, NOW)]) is None


def test_no_failures_does_not_block():
    assert blocking_failure(_T(1, NOW), []) is None
    assert blocking_failure(_T(1, NOW), None) is None


# ---------------------------------------------------------------- park 예외

def test_parked_human_review_blocks_even_when_older():
    """park 은 '고치다 실패'가 아니라 사람 호출이다 — 나이 규칙에 먹히면 안 된다.

    이게 뚫리면 다음 사이클에 프로젝트가 검수완료로 찍히고, 사람이 봐야 할 신호가
    사라진다(실측 p90 2026-07-31).
    """
    latest_completed = _T(1, NOW)
    parked = _T(2, EARLIER, failure_kind="fix_unverified")
    assert blocking_failure(latest_completed, [parked]).id == 2


def test_parked_blocks_even_without_any_completed_ticket():
    parked = _T(2, EARLIER, failure_kind="fix_unverified")
    assert blocking_failure(None, [parked]).id == 2


def test_fix_unverified_is_the_always_blocking_kind():
    assert "fix_unverified" in ALWAYS_BLOCKING_FAILURE_KINDS


def test_ordinary_failure_kinds_follow_the_age_rule():
    """no_code_change 처럼 흔한 실패는 나이 규칙을 따른다(항상 차단 아님)."""
    latest_completed = _T(1, NOW)
    old = _T(2, EARLIER, failure_kind="no_code_change")
    assert blocking_failure(latest_completed, [old]) is None


# ---------------------------------------------------------------- 위임 확인

def test_ci_worker_delegates_to_the_shared_rule():
    """#118 의 호출부가 같은 판정을 쓰는지 — 규칙이 두 벌로 갈라지지 않게."""
    from app.services.ci_worker_service import CIWorker

    latest_completed = _T(1, NOW)
    assert CIWorker._blocking_failure(latest_completed, [_T(2, EARLIER)]) is None
    assert CIWorker._blocking_failure(latest_completed, [_T(2, LATER)]).id == 2
