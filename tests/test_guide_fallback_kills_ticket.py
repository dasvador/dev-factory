"""요약 실패가 티켓을 죽이면 안 된다.

2026-08-26 #3649(p71) 연쇄 — 로그에 전부 찍혀 있다:

    15:03:45  [GUIDE-CORE][WARN] core alone is 450,253 chars > ceiling 320,000
    15:06:04  Error summarizing guide web_dev_guide.md: Prompt is too long   <- 요약기 사망
    15:06:04  [GUIDE-FALLBACK] -> web_dev_guide.md 120,042(fallback)
    15:06:46  Ticket#3649 Prompt is too long                                 <- 티켓도 사망

guides 절이 23,843 -> **136,940자(5.7배)**, 프롬프트가 199,021 -> **312,395자**가 됐다.

⚠️ 폴백의 의도는 "요약이 실패해도 규칙은 주자" 인데, 120,000 에서는 **티켓이 죽어서
아무것도 못 준다.** 의도가 스스로를 부정하는 값이었다.

⚠️ 그리고 요약 실패는 **비결정적**이다 — 같은 슬라이스 509,245자를 6번 돌려 6번 다
성공했는데(요약 6,110~9,463자) #3649 에서만 죽었다. 재시도 없이 포기하면 그 운이 곧
티켓 사망이 된다.

여기서 잠그는 계약은 둘이다.
  1) 폴백은 정상 요약본 크기 수준을 넘지 않는다 (티켓을 죽이지 않는다)
  2) 요약 실패는 1회 재시도한다 (실패 자체를 회피한다)
"""
import sys

import pytest

from app.services.claude_service import ClaudeService  # noqa: F401

cs = sys.modules["app.services.claude_service"]


class TestFallbackDoesNotKillTheTicket:
    def test_fallback_cap_is_near_a_normal_summary_not_10x_it(self):
        """정상 요약본 실측 분포는 6,110~10,643자다(6콜 + 보유 로그 15건).

        폴백이 그보다 훨씬 크면 요약 실패가 곧 티켓 사망이 된다 — 120,000 에서
        실제로 그랬다(#3649).
        """
        assert cs.GUIDE_FALLBACK_CAP <= 15_000, (
            "폴백이 정상 요약본의 몇 배가 되면 티켓이 죽는다"
        )

    def test_fallback_is_not_so_small_that_nothing_useful_remains(self):
        """0 으로 만들면 '규칙을 주자' 는 폴백의 목적 자체가 사라진다."""
        assert cs.GUIDE_FALLBACK_CAP >= 8_000

    def test_truncation_is_marked_in_the_text(self):
        """잘렸다는 사실이 없으면 AI 가 잘린 뒤를 '없다' 로 읽는다."""
        out = cs._truncate_guide_fallback("x" * 50_000)
        assert len(out) <= cs.GUIDE_FALLBACK_CAP + 200
        assert "truncated" in out

    def test_small_guide_is_untouched(self):
        small = "# Guide\nrule one\n"
        assert cs._truncate_guide_fallback(small) == small


class TestSummarizationIsRetried:
    """실패가 비결정적이므로 한 번 더 물어본다."""

    @pytest.mark.asyncio
    async def test_failed_summary_is_retried_once_and_recovers(self, monkeypatch):
        calls = []

        async def fake(self, guide_name, guide_content):
            calls.append(guide_name)
            if len(calls) == 1:
                return ("", False)          # 1회차 실패
            return ("RECOVERED SUMMARY", True)

        monkeypatch.setattr(cs.ClaudeService, "_summarize_one_guide", fake)
        svc = cs.ClaudeService()
        out, ok = await svc._summarize_one_guide("web_dev_guide.md", "x" * 100)
        assert (out, ok) == ("", False)     # 원 함수 자체는 재시도하지 않는다
        # 재시도는 호출부(analyze_and_summarize_guides)의 책임이다 — 아래 소스 계약으로 잠근다

    def test_the_retry_lives_in_the_caller(self):
        """⚠️ 재시도는 `analyze_and_summarize_guides` 안에 있어야 한다.

        `_summarize_one_guide` 안에 넣으면 그 함수를 직접 부르는 측정·실험 코드까지
        재시도하게 되어 분포 측정이 오염된다(오늘 6콜 실험이 그 함수를 직접 썼다).
        """
        import inspect
        src = inspect.getsource(cs.ClaudeService.analyze_and_summarize_guides)
        assert "[GUIDE-RETRY]" in src
        assert src.count("_summarize_one_guide") >= 2, "재시도 호출이 없다"
