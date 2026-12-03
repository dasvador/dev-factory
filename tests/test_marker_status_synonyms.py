"""완료 마커의 `status` 동의어 때문에 완주한 작업을 버리지 않는다.

프롬프트는 `"status":"success"` / `"error"` 둘만 안내하지만 모델은 동의어를 쓴다.
판정이 **허용 목록**(`success` 만 통과)이었기 때문에, 일을 다 끝낸 페이즈가 단어 하나로
실패 처리됐다 — 그러면 워크스페이스가 폐기되고 클론부터 다시 돌아 결과물이 통째로 사라진다.

실측:
  #2965 1차  17분 소실
  #3111 2차  18분 소실 — `__AGENT_PHASE_DONE__:{"status":"completed","ticket":"3111"}`
             1,462자 작업 요약문(`Ticket #3111 구현을 마쳤습니다...`)과 함께 버려졌다.

마커는 Claude 의 **자기 보고**일 뿐이고 실제 근거는 커밋될 diff 다. 그래서 모르는 단어는
성공으로 본다(fail-open). 진짜 에러 보고만 거부 목록으로 잡는다.
"""

import pytest

from app.services.claude_pty_runtime import decide_phase_status


def _decide(status_value, **over):
    kwargs = dict(
        cancel_requested=False,
        timed_out=False,
        idle_timed_out=False,
        duplicate_marker=False,
        malformed_marker=False,
        marker_found=True,
        marker_payload={"status": status_value} if status_value is not _NO else None,
        exit_code=0,
        failure_reason=None,
    )
    kwargs.update(over)
    return decide_phase_status(**kwargs)


class _NoMarker:
    pass


_NO = _NoMarker()


# --- 성공으로 봐야 하는 것 ---------------------------------------------------

@pytest.mark.parametrize("status", [
    "success",
    "completed",   # ← #3111 이 실제로 낸 값
    "complete",
    "done",
    "ok",
    "finished",
    "SUCCESS",
    " completed ",
    None,
])
def test_non_error_status_keeps_the_work(status):
    assert _decide(status)[0] == "success"


@pytest.mark.parametrize("status", [True, 1, {"nested": "error"}, ["error"]])
def test_non_string_status_is_not_an_error(status):
    """타입이 예상 밖이면 판단하지 않는다 — 판단 못 해서 18분을 버리는 쪽이 더 나쁘다."""
    assert _decide(status)[0] == "success"


def test_no_marker_payload_at_all_is_success():
    assert _decide(_NO)[0] == "success"


# --- 실패로 봐야 하는 것 -----------------------------------------------------

@pytest.mark.parametrize("status", [
    "error", "errored", "failed", "failure", "fail",
    "aborted", "abort", "canceled", "cancelled", "incomplete",
    "ERROR", " failed ",
])
def test_error_status_still_fails_the_phase(status):
    """가드가 너무 관대해져 진짜 에러 보고까지 통과시키면 안 된다."""
    assert _decide(status)[0] == "failed"


def test_error_status_uses_the_markers_summary_as_the_reason():
    status, reason = decide_phase_status(
        cancel_requested=False, timed_out=False, idle_timed_out=False,
        duplicate_marker=False, malformed_marker=False, marker_found=True,
        marker_payload={"status": "error", "summary": "테스트가 통과하지 않습니다"},
        exit_code=0, failure_reason=None,
    )
    assert status == "failed"
    assert reason == "테스트가 통과하지 않습니다"


def test_error_status_without_summary_falls_back_to_a_generic_reason():
    assert _decide("error")[1] == "phase reported error"


# --- 다른 판정 단계는 건드리지 않았다 -----------------------------------------

def test_cancel_still_wins_over_a_success_marker():
    assert _decide("completed", cancel_requested=True)[0] == "canceled"


def test_timeout_still_wins_over_a_success_marker():
    assert _decide("completed", timed_out=True)[0] == "failed"


def test_duplicate_marker_still_fails():
    assert _decide("completed", duplicate_marker=True)[0] == "failed"


def test_nonzero_exit_without_marker_still_fails():
    """#2834 (`Prompt is too long`, exit 1) 가드가 살아 있는지."""
    assert _decide(_NO, marker_found=False, exit_code=1)[0] == "failed"
