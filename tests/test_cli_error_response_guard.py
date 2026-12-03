"""Claude CLI가 '실패를 stdout 텍스트로' 돌려줄 때의 방어 테스트.

실측 사고(#2834/#2837): CLI가 `Prompt is too long` 18자 + exit_code 1을 뱉었는데
팩토리가 이를 정상 작업요약으로 받아 ① MAB에 success 기록 ② 커밋 없음 → no_code_change
FAILED ③ 그 실패가 버그루프 차단기의 '시도 횟수'로 잡혀 다음 티켓이 실행조차 못 했다.

여기서 검증하는 계약:
- 짧고 마커로 시작하는 CLI 에러 문자열은 '답변 없음'으로 분류된다 (진짜 답변은 안 버린다)
- exit_code != 0 + 마커 없음 → phase status 는 failed (종전엔 success)
- 실행조차 못 한 실패 종류는 자동 재등록·루프 증거·지식베이스에서 빠진다
"""

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models import TicketCategory
from app.services.claude_service import (
    ClaudePromptTooLongError,
    ClaudeRateLimitError,
    _detect_persistent_error,
    detect_cli_error_response,
    is_prompt_too_long,
)
from app.services.ticket_executor import (
    BUG_LOOP_DISMISSED_KIND,
    NO_CODE_CHANGE_KIND,
    PROMPT_TOO_LONG_KIND,
    TicketExecutor,
    _NON_ATTEMPT_FAILURE_KINDS,
    _NO_AUTO_RETRY_FAILURE_KINDS,
)

MODULE_PATH = Path(__file__).resolve().parent.parent / "app" / "services" / "claude_pty_runtime.py"
_SPEC = importlib.util.spec_from_file_location("claude_pty_runtime_guard", MODULE_PATH)
claude_pty_runtime = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
_SPEC.loader.exec_module(claude_pty_runtime)
decide_phase_status = claude_pty_runtime.decide_phase_status


# ── 1. CLI 에러 문자열 분류 ───────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "Prompt is too long",
    "prompt is too long",
    "  Prompt is too long\n",
    "API Error: Connection closed mid-response",
    "Credit balance is too low",
    # 응답이 그 문구 '자체'인 경우만 — 아래 반례 참고
    "Connection refused",
    "Overloaded",
    "Connection refused.",
])
def test_cli_error_strings_are_not_answers(text):
    assert detect_cli_error_response(text) is not None


@pytest.mark.parametrize("text", [
    "",
    None,
    "수정 완료: facilityCommentRepo 의 COUNT 쿼리에 별칭 c 를 추가했습니다.",
    # ⚠️ 이 프로젝트에서 아주 흔한 형태의 짧은 작업요약. 종전 접두사 규칙(마커 12종을
    # 600자 상한으로 prefix 매칭)은 이걸 CLI 에러로 오인해 **끝난 작업을 버렸다** —
    # 그래서 원래 테스트는 같은 문장을 60배로 늘려 상한을 넘겨야만 통과했다.
    "Connection refused 오류를 재현해 커넥션 풀 설정을 수정했습니다.",
    "API Error 핸들링을 추가했습니다.",
    "Overloaded 상태에서의 재시도 로직을 손봤습니다.",
    # 에러를 '인용'하는 긴 요약 (상한 규칙)
    "API Error: 를 재현해 원인을 찾았습니다. " + "상세 분석 내용. " * 60,
])
def test_real_answers_are_kept(text):
    assert detect_cli_error_response(text) is None


def test_bare_marker_and_marker_led_summary_are_distinguished():
    """같은 단어라도 '응답 전체'면 에러, '문장의 시작'이면 작업요약이다."""
    assert detect_cli_error_response("Connection refused") == "connection refused"
    assert detect_cli_error_response("Connection refused 를 고쳤습니다") is None
    # 반대로 CLI 가 구두점까지 찍는 마커는 접두사만으로 판정해도 안전하다
    assert detect_cli_error_response("API Error: Overloaded") == "api error:"


def test_prompt_too_long_is_distinguished_from_transient_errors():
    assert is_prompt_too_long("Prompt is too long") is True
    # 일시적 오류는 재시도가 의미 있으므로 같은 취급을 하면 안 된다
    assert is_prompt_too_long("API Error: Connection closed mid-response") is False


def test_persistent_error_detector_classifies_prompt_overflow():
    err = _detect_persistent_error("Prompt is too long", "")
    assert isinstance(err, ClaudePromptTooLongError)


def test_persistent_error_detector_still_classifies_rate_limit():
    err = _detect_persistent_error("You've hit your Opus limit · resets 9pm", "")
    assert isinstance(err, ClaudeRateLimitError)


# ── 2. PTY phase status: exit_code 반영 ──────────────────────────────────

def _decide(**overrides):
    kwargs = dict(
        cancel_requested=False, timed_out=False, idle_timed_out=False,
        duplicate_marker=False, malformed_marker=False, marker_found=False,
        marker_payload=None, exit_code=0, failure_reason=None,
    )
    kwargs.update(overrides)
    return decide_phase_status(**kwargs)


def test_nonzero_exit_without_marker_is_a_failure():
    """#2834 의 정확한 형태: exit 1 + 마커 없음 → 종전엔 success 였다."""
    status, reason = _decide(exit_code=1)
    assert status == "failed"
    assert "exited with code 1" in reason


def test_nonzero_exit_after_marker_stays_success():
    """마커 확인 후에는 런타임이 직접 SIGTERM 하므로 nonzero 는 우리 teardown 이다."""
    status, _ = _decide(exit_code=143, marker_found=True,
                        marker_payload={"status": "success", "summary": "done"})
    assert status == "success"


def test_malformed_marker_with_nonzero_exit_stays_success():
    """작업은 끝났고 자기보고만 깨진 경우 — 종전 계약을 유지한다."""
    status, _ = _decide(exit_code=1, malformed_marker=True)
    assert status == "success"


def test_clean_exit_is_success():
    assert _decide(exit_code=0)[0] == "success"
    assert _decide(exit_code=None)[0] == "success"


def test_cancel_and_timeout_take_precedence_over_exit_code():
    assert _decide(exit_code=1, cancel_requested=True)[0] == "canceled"
    assert _decide(exit_code=1, timed_out=True)[0] == "failed"


# ── 3. 실행조차 못 한 실패의 취급 ─────────────────────────────────────────

def test_non_attempt_kinds_are_excluded_from_auto_retry():
    """동일 티켓 replay 는 동일하게 실패한다 — 매시간 재등록되면 실패 메일만 쌓인다."""
    for kind in (PROMPT_TOO_LONG_KIND, BUG_LOOP_DISMISSED_KIND):
        assert kind in _NO_AUTO_RETRY_FAILURE_KINDS


def test_no_code_change_is_still_a_real_attempt():
    """AI 가 실제로 돌고 아무것도 안 바꾼 것은 루프의 증거로 남아야 한다."""
    assert NO_CODE_CHANGE_KIND not in _NON_ATTEMPT_FAILURE_KINDS
    assert NO_CODE_CHANGE_KIND in _NO_AUTO_RETRY_FAILURE_KINDS


def _ticket(**kw):
    base = dict(
        id=2834, title="[Browser Test] GET /api/comments returns 500",
        description="comments section broken", failure_reason="prompt overflow",
        solution=None, category=TicketCategory.BUG, failure_kind=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_non_attempt_failure_is_not_filed_as_a_past_lesson():
    """인프라 사고를 '과거 실패 사례'로 주입하면 다음 티켓이 멀쩡한 접근을 피한다."""
    with patch(
        "app.services.lesson_service.schedule"
    ) as rec:
        TicketExecutor._record_ticket_knowledge(
            None, _ticket(failure_kind=PROMPT_TOO_LONG_KIND), success=False
        )
    rec.assert_not_called()


def test_real_attempt_failure_is_still_recorded():
    with patch(
        "app.services.lesson_service.schedule"
    ) as rec:
        TicketExecutor._record_ticket_knowledge(
            None, _ticket(failure_kind=NO_CODE_CHANGE_KIND), success=False
        )
    rec.assert_called_once()


def test_wrapped_prompt_overflow_is_classified_as_overflow_not_transient():
    """CLI 가 오버플로를 JSON 으로 감싸 내보내도 재시도 경로로 새면 안 된다.

    마커 기준으로만 판정하면 이 문자열은 `api error:` 로 잡혀 transient → 3회 재시도인데,
    재시도마다 같은 프롬프트를 다시 조립하므로 똑같이 초과한다. `_detect_persistent_error`
    는 substring 으로 이미 올바르게 판정하므로, 두 경로가 같은 문자열에 다른 답을 내면 안 된다.
    """
    wrapped = ('API Error: 400 {"type":"error","error":{"type":"invalid_request_error",'
               '"message":"prompt is too long: 215068 tokens > 200000 maximum"}}')
    assert detect_cli_error_response(wrapped) is not None
    assert is_prompt_too_long(wrapped) is True
    assert isinstance(_detect_persistent_error(wrapped, ""), ClaudePromptTooLongError)


def test_plain_transient_error_is_still_not_an_overflow():
    """substring 으로 넓혔다고 일시 오류까지 overflow 로 끌고 오면 재시도 기회를 잃는다."""
    assert is_prompt_too_long("API Error: Connection closed mid-response") is False
    assert is_prompt_too_long("Overloaded") is False


def test_a_real_summary_mentioning_overflow_is_not_an_overflow_verdict():
    """게이트는 여전히 detect_cli_error_response 다 — 진짜 요약은 통과시키지 않는다."""
    summary = "Prompt is too long 문제를 재현해 project_structure 주입 상한을 낮췄습니다. " * 4
    assert detect_cli_error_response(summary) is None
    assert is_prompt_too_long(summary) is False


# ── 4. 직접 PTY 호출부(_run_phase_via_pty)도 같은 가드를 받는가 ─────────────

class _FakeResult:
    def __init__(self, output_text, status="success"):
        self.output_text = output_text
        self.raw_output_text = output_text
        self.status = status
        self.session_id = "sess"
        self.phase_name = "fake"
        self.failure_reason = None
        self.exit_code = 0
        self.timed_out = False
        self.idle_timed_out = False
        self.marker_payload = None


def test_accepted_output_text_empties_a_cli_error_but_passes_a_real_answer():
    from app.services.claude_service import _accepted_output_text

    assert _accepted_output_text(_FakeResult("Prompt is too long")) == ""
    real = "# Project Structure\n\n- src/app/page.tsx"
    assert _accepted_output_text(_FakeResult(real)) == real


@pytest.mark.asyncio
async def test_cli_error_is_never_committed_as_the_project_structure(monkeypatch):
    """가장 나쁜 결과: 에러 문자열이 project_structure.md 로 **커밋+푸시**된다.

    `_sanitize_structure_output` 은 docstring 대로 '헤더가 없으면 원문 그대로' 반환하므로
    `Prompt is too long` 18자는 아무 필터에도 안 걸리고 고객 저장소에 들어간다. exit_code
    레이어가 보통 먼저 잡지만, 이 모듈의 전제가 'CLI 는 실패를 stdout 으로도 준다'인 이상
    여기서도 막혀야 한다.

    ⚠️ 이제 CLI 를 부르는 구조 경로는 **문서가 아예 없는 프로젝트의 최초 생성 한 번**뿐이다
    (매 커밋 재생성은 제거됐다 — `bootstrap_project_structure` 참조). 그래서 이 시나리오도
    `current_structure=None` 로 잡는다. 되돌릴 문서조차 없는 상태라 실패가 더 나쁘다:
    잡지 못하면 그 18자가 **새 문서로 커밋된다.**
    """
    from app.services.claude_service import claude_service

    async def fake_phase(**kwargs):
        return _FakeResult("Prompt is too long")   # status="success" 그대로

    class _Git:
        returncode = 0
        stdout = b"src/app/page.tsx\n"
        stderr = b""

    monkeypatch.setattr(claude_service, "_run_phase_via_pty", fake_phase)
    monkeypatch.setattr("subprocess.run", lambda *a, **k: _Git())

    got = await claude_service.bootstrap_project_structure(
        working_dir=".", commit_hash="abc1234", current_structure=None,
    )

    assert not got, "에러 문자열이 새 구조 문서로 저장되면 안 된다"
    assert "Prompt is too long" not in (got or "")


# ── 5. 미실행 실패는 evolution canary 도 오염시키면 안 된다 ──────────────────

@pytest.mark.asyncio
async def test_non_attempt_failure_does_not_feed_the_evolution_canary(monkeypatch):
    """canary 지표에 비-시도 실패가 섞이지 않게 한다. 그 지표로 **사람 없이 롤백**하던 5분
    주기 잡은 2026-10-08 제거됐지만(factory_apply.py 로 대체), 지표를 다시 롤백에 잇는 순간
    프롬프트 초과 몇 건으로 멀쩡한 배포가 되돌려진다 — Immune 성공률에서 이미 막은
    자기증폭 루프와 같은 클래스다.
    """
    from app.services.ticket_executor import ticket_executor
    from app.models import TicketStatus

    recorded = []

    class _Guardian:
        @staticmethod
        def record_ticket_outcome(**kw):
            recorded.append(kw)

    monkeypatch.setattr("app.services.evolution_guardian.evolution_guardian", _Guardian)

    async def run(kind):
        recorded.clear()
        ticket = SimpleNamespace(
            id=2834, project_id=80, title="t", description="d", solution=None,
            failure_reason=None, failure_kind=None, retry_count=0,
            category=TicketCategory.BUG, status=TicketStatus.PROCESSING,
        )
        db = MagicMock()
        fresh = SimpleNamespace(status=TicketStatus.PROCESSING)
        res = MagicMock()
        res.scalar_one_or_none.return_value = fresh
        check_db = AsyncMock()
        check_db.execute = AsyncMock(return_value=res)
        session = AsyncMock()
        session.__aenter__ = AsyncMock(return_value=check_db)
        session.__aexit__ = AsyncMock(return_value=False)
        # NOTE: the dotted-string form resolves `app.services.ticket_executor` to the
        # SINGLETON re-exported by app/services/__init__.py, not the module. Go through
        # sys.modules so the patch lands on the module attribute the code actually reads.
        monkeypatch.setattr(sys.modules["app.services.ticket_executor"],
                            "async_session_maker", lambda: session)
        await ticket_executor._set_ticket_failed_if_not_canceled(
            db, ticket, "boom", failure_kind=kind, send_email=False
        )
        return list(recorded)

    assert await run(PROMPT_TOO_LONG_KIND) == [], "실행조차 못 한 실패가 canary 를 끌어내리면 안 된다"
    assert await run(BUG_LOOP_DISMISSED_KIND) == []
    # 진짜 시도의 실패는 종전대로 기록된다 — 이게 canary 의 존재 이유다
    assert len(await run(NO_CODE_CHANGE_KIND)) == 1
    assert len(await run(None)) == 1
