"""프롬프트 크기 계측 + '코드 교훈이 아닌 실패' 제외.

2026-08-26 사고: p70·p71 티켓 3건이 `Prompt is too long` 으로 죽고 두 프로젝트가
멈췄다. 원인 규명에 `ai_outputs/pty_sessions/*/prompt.txt` 를 손으로 뒤져야 했던
이유는 **조립된 전체 프롬프트 크기가 어디에도 안 남았기 때문**이다.

⚠️ **단위는 문자다.** 최초 임계 280,000 은 `wc -c`(바이트) 관측에서 뽑아 `len(prompt)`
(문자)와 비교해, 일본어 프로젝트(바이트/문자 1.19~1.28)에서 **한 번도 발화할 수 없었다**.
죽은 세 건이 전부 임계 아래였다 — #3637 은 301,442 **바이트** = 243,860 **자**.

⚠️ **크기 경계는 존재하지 않는다.** 토큰 실측: #3634 135,261tok 생존 / #3637 187,043tok
사망인데 크기 차는 640자다. 그래서 이 값은 "죽는 선"이 아니라 **노이즈 바닥**이고,
테스트도 그 성질로 잠근다.
"""
import logging

import pytest

import sys

from app.services.claude_service import ClaudeService  # noqa: F401  (모듈 로드 보장)

# ⚠️ `import app.services.claude_service as cs` 는 모듈이 아니라 **싱글톤 인스턴스**를 준다 —
# `app/services/__init__.py` 가 `from .claude_service import claude_service` 로 같은 이름을
# 패키지 속성에 덮어쓰기 때문이다. 기존 테스트(`test_guide_summary_ticket_independence.py`)
# 도 같은 함정을 sys.modules 로 피한다.
cs = sys.modules["app.services.claude_service"]
from app.services.ticket_executor import (
    DEPLOY_ARTIFACT_KIND,
    NO_CODE_CHANGE_KIND,
    PROMPT_TOO_LONG_KIND,
    _NON_ATTEMPT_FAILURE_KINDS,
    _NOT_A_CODE_LESSON_KINDS,
)


@pytest.fixture(autouse=True)
def _clear_warn_dedup():
    cs._PROMPT_SIZE_WARNED.clear()
    yield
    cs._PROMPT_SIZE_WARNED.clear()


class TestPromptSizeLogging:
    def test_info_is_emitted_every_time_even_when_small(self, caplog):
        """분포가 쌓여야 다음 임계값을 고를 수 있다 — INFO 는 매번."""
        with caplog.at_level(logging.INFO, logger="app.services.claude_service"):
            for _ in range(3):
                cs._log_ticket_prompt_size("x" * 100, [("guides", "g" * 100)], ticket_id=1, project_id=70)
        assert sum("[PROMPT-SIZE]" in r.message for r in caplog.records) == 3

    def test_warns_above_threshold_and_names_the_biggest_section(self, caplog):
        big = "x" * (cs.TICKET_PROMPT_WARN_CHARS + 1)
        with caplog.at_level(logging.WARNING, logger="app.services.claude_service"):
            cs._log_ticket_prompt_size(
                big,
                [("project_structure", "s" * 131_208), ("guides", "g" * 38_296)],
                ticket_id=3635, project_id=70,
            )
        warns = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warns) == 1
        assert "project_structure" in warns[0].getMessage()

    def test_warning_is_deduped_per_project_bucket(self, caplog):
        """상시 조건이라 티켓마다 찍으면 배경 소음이 된다."""
        big = "x" * (cs.TICKET_PROMPT_WARN_CHARS + 1)
        with caplog.at_level(logging.WARNING, logger="app.services.claude_service"):
            for tid in (1, 2, 3):
                cs._log_ticket_prompt_size(big, [("guides", "y" * 10)], ticket_id=tid, project_id=70)
        assert sum(r.levelno == logging.WARNING for r in caplog.records) == 1

    def test_different_projects_each_get_their_own_warning(self, caplog):
        big = "x" * (cs.TICKET_PROMPT_WARN_CHARS + 1)
        with caplog.at_level(logging.WARNING, logger="app.services.claude_service"):
            cs._log_ticket_prompt_size(big, [("guides", "y" * 10)], ticket_id=1, project_id=70)
            cs._log_ticket_prompt_size(big, [("guides", "y" * 10)], ticket_id=2, project_id=71)
        assert sum(r.levelno == logging.WARNING for r in caplog.records) == 2

    def test_threshold_is_below_the_observed_failure_band_in_CHARACTERS(self):
        """⚠️ 단위가 이 테스트의 전부다 — 관측은 바이트, 코드가 재는 것은 문자.

        #3634 300,204B = 243,220자 (생존) / #3637 301,442B = 243,860자 (사망).
        코드가 잴 값은 여기서 마커 578자를 더 뺀 값이다. 임계가 그 구간 위로
        올라가면(예: 바이트 관측을 그대로 쓴 280,000) 실제로는 **한 번도 울리지
        않는다** — 이 PR 의 첫 판이 정확히 그랬다.
        """
        OBSERVED_FAILURE_CHARS = 243_860 - 578
        assert cs.TICKET_PROMPT_WARN_CHARS < OBSERVED_FAILURE_CHARS

    def test_other_bucket_accounts_for_unlisted_sections(self, caplog):
        """목록에 없는 절도 합계에 잡혀야 한다 — 안 그러면 범인 후보에 못 오른다."""
        with caplog.at_level(logging.INFO, logger="app.services.claude_service"):
            cs._log_ticket_prompt_size("x" * 10_000, [("guides", "y" * 1_000)],
                                       ticket_id=1, project_id=70)
        assert any("9,000" in r.getMessage() for r in caplog.records),             [r.getMessage() for r in caplog.records]

    def test_total_is_logged_even_when_the_section_breakdown_blows_up(self, caplog):
        """절 내역이 실패해도 총량은 남아야 "INFO 는 매번" 이 참이 된다.

        ⚠️ 하필 프롬프트가 이상한 날 크기 기록이 통째로 사라지면, 그게 이 계측이
        없애려던 침묵이다. 그래서 총량 확정 → 내역 조립 → 로깅 이 각각 분리돼 있고,
        이 테스트가 그 분리를 잠근다(합치면 아래 assert 가 깨진다).
        """
        class Exploding(list):
            def __iter__(self):
                raise RuntimeError("boom")

        with caplog.at_level(logging.INFO, logger="app.services.claude_service"):
            cs._log_ticket_prompt_size("x" * 12_345, Exploding(), ticket_id=1, project_id=70)
        msgs = [r.getMessage() for r in caplog.records]
        assert any("total=12345" in m for m in msgs), msgs

    def test_unlisted_bucket_is_labelled_as_also_covering_named_sections(self, caplog):
        """`(기타·미표시)` — shown 밖으로 밀린 **명명** 절도 여기 담긴다.

        "기타" 라고만 적으면 p71 처럼 절이 8~9개인 프로젝트에서 밀려난 3개가
        이름 없는 무언가로 읽힌다.

        ⚠️ 소스 문자열 검사가 아니라 **로그 문구**로 잠근다 — 이 저장소가 여러 번
        경계한 모양이다(test_attachment_text_wiring, test_browser_test_deploy_trigger).
        getsource 검사는 주석에 그 문자열을 적어도 통과한다.
        """
        sections = [(f"s{i}", "x" * (100 - i)) for i in range(9)]  # 9개 → 3개가 밀린다
        with caplog.at_level(logging.INFO, logger="app.services.claude_service"):
            cs._log_ticket_prompt_size("x" * 5_000, sections, ticket_id=1, project_id=71)
        msgs = [r.getMessage() for r in caplog.records]
        assert any("기타·미표시" in m for m in msgs), msgs

    def test_none_section_value_does_not_raise(self):
        """절 하나가 None 이 되는 날에도 티켓은 살아야 한다."""
        cs._log_ticket_prompt_size("x" * 100, [("guides", None), ("schema", "y")],
                                   ticket_id=1, project_id=70)

    def test_instrumentation_never_breaks_the_ticket(self, caplog):
        """계측이 티켓을 막지 않는다 — 어떤 입력에도 예외를 밖으로 내지 않는다."""
        cs._log_ticket_prompt_size(None, None, ticket_id=1, project_id=70)  # must not raise
        cs._log_ticket_prompt_size("x", [("bad", object())], ticket_id=1, project_id=70)

    def test_it_returns_none_and_never_hands_back_a_shortened_prompt(self):
        """자르면 어느 절이 사라졌는지 모른 채 AI 가 '그 부분은 없다'로 읽는다.

        ⚠️ 문자열이 불변이라 '원본이 안 잘렸다'는 어떤 구현으로도 참이다. 그래서 이
        테스트가 실제로 잠그는 것은 **반환값이 None** 이라는 계약 하나다 — 계측이
        잘라낸 프롬프트를 돌려주는 형태로 바뀌면 호출부가 그것을 쓸 수 있게 된다.
        """
        big = "x" * (cs.TICKET_PROMPT_WARN_CHARS + 5_000)
        assert cs._log_ticket_prompt_size(big, [("guides", "y" * 10)]) is None


class TestNotACodeLesson:
    def test_deploy_artifact_is_excluded_from_the_knowledge_base(self):
        """소스에 결함이 없다고 판정된 건은 코드에 대한 교훈이 아니다."""
        assert DEPLOY_ARTIFACT_KIND in _NOT_A_CODE_LESSON_KINDS

    def test_non_attempt_kinds_stay_excluded(self):
        assert _NON_ATTEMPT_FAILURE_KINDS <= _NOT_A_CODE_LESSON_KINDS

    def test_deploy_artifact_is_NOT_added_to_the_non_attempt_set(self):
        """AI 가 실행됐으므로 '시도조차 못 함' 집합의 정의를 깨서는 안 된다.

        그 집합은 bug-loop 카운트와 immune 성공률에도 쓰이므로, 의미를 넓히면
        이 PR 이 의도하지 않은 두 곳의 판정이 조용히 바뀐다.
        """
        assert DEPLOY_ARTIFACT_KIND not in _NON_ATTEMPT_FAILURE_KINDS

    def test_no_code_change_is_still_a_lesson(self):
        """진짜 시도가 아무것도 만들지 못한 것은 코드에 대한 증거가 맞다."""
        assert NO_CODE_CHANGE_KIND not in _NOT_A_CODE_LESSON_KINDS

    def test_prompt_too_long_is_still_excluded(self):
        assert PROMPT_TOO_LONG_KIND in _NOT_A_CODE_LESSON_KINDS
