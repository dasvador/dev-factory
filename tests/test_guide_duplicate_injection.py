"""같은 가이드를 요약본과 원문으로 두 번 싣지 않는다.

2026-08-26 실측(#3635, p70): 프롬프트 239,009자 중 **31,244자가 중복**이었다.

    [GUIDE-SECTION] total=29,740   ← 호출부가 모아 요약한 가이드 (unit_test 4,189 포함)
    [PROMPT-SIZE]   guides 60,987  ← 실제 주입량
                    차이  31,244   ← unit_test 원문 30,553 + tech_stack 원문 691

⚠️ `tech_stack_guide`(691자)는 `GUIDE_RAW_INJECT_MAX` 아래라 호출부도 요약 없이 원문으로
싣는다 — 즉 "요약본+원문" 이 아니라 **바이트 단위 완전 복제**가 2회 들어갔다.
차이 31,247자는 세 티켓 모두 **동일한 상수**였다(티켓 내용에 반응했다면 변했을 값이다).

`execute_ticket` §6 이 `unit_test_writing_guide`·`tech_stack_guide` 를 **원문으로** 담고,
§8 이 그것을 `guides` 뒤에 덧붙였다. 그런데 `guides` 는 호출부가
`collect_applicable_guides()` 로 모은 것이고 그 목록에 두 가이드가 **이미 들어 있다**
(guide_config.json 의 `always` / `project_types`).

그 티켓들(#3635·#3636·#3637)은 `Prompt is too long` 으로 죽었다. 요약 파이프라인이
생기기 전의 레거시 경로가 남아 있었던 것이다.

⚠️ 폴백은 남긴다 — `guides` 가 비는 호출부에서는 §6 목록이 유일한 가이드 공급원이다.
"""
import logging
import sys

import pytest

from app.services.claude_service import ClaudeService  # noqa: F401

cs = sys.modules["app.services.claude_service"]


class TestCombineGuides:
    """판정은 순수 함수 하나에 있다 — 소스 문자열이 아니라 **계약**을 잠근다.

    ⚠️ 처음엔 §8 인라인 코드를 `assert "guides_section +=" not in source` 로 검사했는데,
    그건 변수 이름에 묶인 검사라 이름만 바꿔도 초록불인 채 중복이 돌아온다.
    """

    def test_summarized_wins_and_raw_is_not_appended(self):
        section, skipped = cs.combine_guides(
            "SUMMARY", [("unit_test_writing_guide", "RAW1"), ("tech_stack_guide", "RAW2")])
        assert section == "SUMMARY"
        assert "RAW1" not in section and "RAW2" not in section
        assert skipped == [("unit_test_writing_guide", 4), ("tech_stack_guide", 4)]

    def test_fallback_uses_raw_when_there_is_no_summary(self):
        """`summarized` 가 비는 호출부에서는 §6 목록이 유일한 가이드 공급원이다."""
        section, skipped = cs.combine_guides(
            "", [("unit_test_writing_guide", "RAW1"), ("tech_stack_guide", "RAW2")])
        assert "RAW1" in section and "RAW2" in section
        assert skipped == []

    def test_empty_inputs_do_not_raise(self):
        assert cs.combine_guides("", []) == ("", [])
        assert cs.combine_guides("", None) == ("", [])
        assert cs.combine_guides("S", None) == ("S", [])

    def test_skipped_names_are_returned_not_just_a_count(self):
        """이름이 없으면 어느 둘인지 모르고, 그때 다시 붙이는 사람이 하필 §6 을 손댄다."""
        _section, skipped = cs.combine_guides("S", [("flutter_dev_guide", "XYZ")])
        assert skipped == [("flutter_dev_guide", 3)], (
            "이름과 바이트가 한 곳에서 나와야 한다 — 호출부가 따로 세면 "
            "'이 가이드만 빼자' 가 생기는 날 숫자만 틀린 로그가 된다")


class TestTheDuplicatedGuidesAreAlreadyCollected:
    """§6 이 원문으로 담던 두 가이드가 정말 `collect_applicable_guides` 에 있는가.

    이게 참이어야 §8 의 중복 제거가 **손실 없는** 변경이 된다. 아니라면 이 PR 은
    가이드를 빼앗는 것이 된다.
    """

    @pytest.fixture
    def service(self):
        return cs.ClaudeService()

    @pytest.mark.parametrize("guide", ["unit_test_writing_guide", "tech_stack_guide"])
    def test_web_ticket_already_gets_them_from_the_collector(self, service, guide):
        _, names = service.collect_applicable_guides(
            project_type="web", ticket_category="spec",
            ticket_text="회원목록 엑셀 다운로드 버튼 라벨 수정")
        assert f"{guide}.md" in names

    @pytest.mark.parametrize("guide", ["unit_test_writing_guide", "tech_stack_guide"])
    def test_mobile_ticket_already_gets_them_too(self, service, guide):
        _, names = service.collect_applicable_guides(
            project_type="mobile", ticket_category="spec", ticket_text="목록 화면 정렬 수정")
        assert f"{guide}.md" in names

    def test_mobile_ticket_already_gets_the_flutter_guide(self, service):
        """§6 이 **조건부로** 넣던 것 — 이 PR 이 정의한 위험의 절반이다."""
        _, names = service.collect_applicable_guides(
            project_type="mobile", ticket_category="spec", ticket_text="목록 화면 정렬 수정")
        assert "flutter_dev_guide.md" in names

    def test_api_ticket_already_gets_the_api_guide(self, service):
        _, names = service.collect_applicable_guides(
            project_type="api", ticket_category="spec", ticket_text="응답 코드 수정")
        assert "api_dev_guide.md" in names

    def test_api_ticket_gets_unit_test_guide(self, service):
        """api 는 tech_stack 대상이 아니다(§6 도 같은 조건). unit_test 만 확인한다."""
        _, names = service.collect_applicable_guides(
            project_type="api", ticket_category="spec", ticket_text="응답 코드 수정")
        assert "unit_test_writing_guide.md" in names
