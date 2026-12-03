"""가이드를 티켓 본문으로 좁힌다 — 단, 조용히 빠지지는 않는다.

2026-08-26 실측: web 티켓이면 가이드 9개가 **무조건** 실렸다. 버튼 색 바꾸는 티켓에
결제 가이드(40,952자)가, 엑셀 다운로드 티켓에 로그인 가이드(110,594자)가 실렸다.

값의 근거는 과거 완료 web 티켓 **120건 재생**이다. 정답은 "그 티켓 커밋이 실제로 건드린
파일 경로", 후보는 "제목+설명 키워드":

    가이드                 실제 필요   키워드 선택   누락
    social_login              8          96         0
    payment_integration      27          64         0
    batch_jobs                0          34         0
    openai_vision             0          21         0
    ai_api                    6          51         0

⚠️ **누락 0 이 이 기능의 전부다 — 단 양성 41건 기준이다**(social 8 + payment 27 +
ai_api 6). batch·vision 은 표본에 실제 필요가 0건이라 재현율이 정의되지 않는다. 그 두
가이드가 불필요하다는 뜻이 **아니라** 표본에 그 작업이 없었다는 뜻이다 — p70 은
data-purge 배치를 운영 중이고 PDF 서류분석도 살아 있다. 좁히면 절감은 커지지만 규칙이 조용히 빠지고, 그 실패는
#233 이 방금 고친 "가이드가 NONE 이라 규칙을 못 봤다"와 같은 종류다. 그래서 키워드는
재현율 우선으로 넓게 두고, 여기서는 그 넓이를 **행동으로** 잠근다.

⚠️ 효과는 크지 않다 — 완벽히 골라도 티켓당 약 27,000자(프롬프트의 9%)다. 이 파일이
지키는 것은 "절감"이 아니라 **"빠지면 안 되는 것이 안 빠진다"** 이다.
"""
import json
import logging
import sys

import pytest

from app.services.claude_service import ClaudeService  # noqa: F401  (모듈 로드 보장)

cs = sys.modules["app.services.claude_service"]

WEB = dict(project_type="web", ticket_category="spec")


@pytest.fixture
def service():
    return cs.ClaudeService()


@pytest.fixture
def config():
    from app.services.claude_service import PROMPT_TEMPLATES_DIR
    return json.loads((PROMPT_TEMPLATES_DIR / "guide_config.json").read_text(encoding="utf-8"))


class TestFailOpen:
    """본문이 없으면 **싣는다** — 이 기능의 유일한 위험이 '조용히 빠지는 것'이다."""

    def test_no_ticket_text_loads_every_keyword_guide(self, service, config):
        _, names = service.collect_applicable_guides(**WEB)
        for g in ("social_login_guide", "payment_integration_guide",
                  "batch_jobs_guide", "openai_vision_guide", "ai_api_guide"):
            assert f"{g}.md" in names, g

    def test_a_broken_regex_loads_the_guide_rather_than_dropping_it(self, service):
        """잘못된 정규식이 가이드를 통째로 죽이면 안 된다."""
        conditions = {"project_types": ["web"], "keywords": r"([unclosed"}
        assert service._is_guide_applicable(conditions, "web", "spec", ticket_text="아무거나")


class TestNarrowing:
    def test_payment_guide_rides_a_payment_ticket(self, service, config):
        _, names = service.collect_applicable_guides(
            **WEB, ticket_text="구독 결제 환불 처리에서 Stripe webhook 이 누락된다")
        assert "payment_integration_guide.md" in names

    def test_payment_guide_stays_off_a_button_colour_ticket(self, service, config):
        _, names = service.collect_applicable_guides(
            **WEB, ticket_text="회원목록 엑셀 다운로드 버튼이 회색 기본 버튼으로 보인다")
        assert "payment_integration_guide.md" not in names

    def test_core_guides_are_never_narrowed(self, service, config):
        """빼면 안 되는 것: 유닛테스트·web 플랫폼 계약·기술스택."""
        _, names = service.collect_applicable_guides(
            **WEB, ticket_text="로그 레벨 임계값 도입 — prod DEBUG 로그 억제")
        for g in ("unit_test_writing_guide", "web_dev_guide", "tech_stack_guide"):
            assert f"{g}.md" in names, g

    @pytest.mark.parametrize("guide,text", [
        # 120건 재생에서 '실제 필요' 로 판정된 영역의 대표 문구
        ("social_login_guide", "LINE 로그인에 email 스코프 추가 — 가입 시 이메일 수집"),
        ("social_login_guide", "관리자 권한 없는 계정이 어드민 화면에 들어간다"),
        ("payment_integration_guide", "해지 후 재구독 시 무료기간이 리셋된다"),
        ("batch_jobs_guide", "data-purge 배치가 매일 04:00 에 안 돈다"),
        ("openai_vision_guide", "서류 이미지 OCR 결과가 다른 사람 데이터로 채워진다"),
        ("ai_api_guide", "AI 요약 호출이 조용히 실패한다"),
    ])
    def test_measured_need_cases_still_get_their_guide(self, service, guide, text):
        """⚠️ 누락 0 을 지키는 테스트 — 키워드를 좁히면 여기가 먼저 깨진다."""
        _, names = service.collect_applicable_guides(**WEB, ticket_text=text)
        assert f"{guide}.md" in names, f"{guide} 가 '{text}' 에서 빠졌다"


class TestObservability:
    def test_dropped_guides_are_named_in_the_log(self, service, caplog):
        """조용히 빠지면 '왜 이 티켓이 그 규칙을 못 봤나' 를 사후에 규명할 수 없다."""
        with caplog.at_level(logging.INFO, logger="app.services.claude_service"):
            service.collect_applicable_guides(
                **WEB, ticket_text="회원목록 엑셀 다운로드 버튼이 회색으로 보인다")
        msgs = [r.getMessage() for r in caplog.records]
        dropped = [m for m in msgs if "[GUIDE-KEYWORDS]" in m]
        assert dropped, msgs
        assert "payment_integration_guide" in dropped[0]


class TestConfigIntegrity:
    def test_keywords_beat_always(self, service, config):
        """`always: true` 와 `keywords` 는 **공존한다** — 키워드가 앞쪽 veto 이기 때문.

        ⚠️ 처음엔 반대로 만들었다(공존 금지 + `ai_api_guide` 의 always 를 제거). 그러면
        `is_evolution and not always` 에 걸려 **evolution 티켓이 그 가이드를 통째로
        잃는다** — `ai_api_guide` 는 evolution 티켓이 받던 유일한 비-evolution 가이드이고,
        팩토리 자신이 OpenAI 를 세 곳에서 부른다(rag_ingest / post_commit_pipeline /
        design_guide.engine). 키워드를 함수 앞으로 옮겨 함정 자체를 없앴다.
        """
        conditions = {"always": True, "keywords": r"결제|payment"}
        assert service._is_guide_applicable(conditions, "web", "spec", ticket_text="결제 오류")
        assert not service._is_guide_applicable(conditions, "web", "spec", ticket_text="버튼 색상")

    def test_evolution_tickets_keep_their_always_guides(self, service, config):
        """evolution 티켓이 받던 가이드 구성이 유지된다 (PR #237 리뷰가 잡은 회귀)."""
        _, names = service.collect_applicable_guides(
            project_type="web", ticket_category="spec", is_evolution=True,
            ticket_text="OpenAI 임베딩 호출이 조용히 실패한다")
        assert "ai_api_guide.md" in names
        assert "unit_test_writing_guide.md" in names

    def test_evolution_ticket_without_ai_work_drops_the_ai_guide(self, service):
        """좁힘은 evolution 에서도 동작한다 — 잃는 게 아니라 골라 받는 것."""
        _, names = service.collect_applicable_guides(
            project_type="web", ticket_category="spec", is_evolution=True,
            ticket_text="로그 회전이 재시작마다 밀린다")
        assert "ai_api_guide.md" not in names
        assert "unit_test_writing_guide.md" in names

    def test_ai_keyword_matches_AI_glued_to_hangul(self, service):
        r"""`\bai\b` 는 한글에 붙은 AI 를 못 잡는다 — 파이썬 re 는 한글도 `\w` 다."""
        for text in ("AI연동 기능 추가", "AI채팅 응답이 느리다"):
            _, names = service.collect_applicable_guides(
                project_type="web", ticket_category="spec", ticket_text=text)
            assert "ai_api_guide.md" in names, text

    def test_ai_keyword_does_not_match_ordinary_english(self, service):
        """said / main / Thailand 가 AI 가이드를 끌고 오면 안 된다."""
        _, names = service.collect_applicable_guides(
            project_type="web", ticket_category="spec",
            ticket_text="he said the main list in Thailand is wrong")
        assert "ai_api_guide.md" not in names

    def test_keyword_measurements_are_recorded_next_to_the_rule(self, config):
        """값의 근거가 규칙 옆에 없으면 다음 사람이 취향으로 좁힌다."""
        for name, node in config["guides"].items():
            if "keywords" in node["conditions"]:
                assert node.get("keywords_note"), name
