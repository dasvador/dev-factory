"""문서 요약 폴백도 가이드와 **같은 폭탄**이었다.

2026-08-26 전체 점검에서 찾았다. `GUIDE_FALLBACK_CAP`(120,000 → 12,000)을 고치고
"이제 안 나겠지" 를 확인하려다 같은 구조가 하나 더 있는 것을 발견했다:

    DOC_FALLBACK_CAP = 80_000        <- 문서 요약이 빈 응답이면 이만큼 실린다
    정상 문서 요약 출력  2,094 ~ 4,780자
    p70·p71 프롬프트     199,021 ~ 208,806자   <- 여유가 거의 없다

#3649 는 documents 50,381자였으므로 폴백이었다면 198,734 → **246,734자**가 됐다.

⚠️ **실패는 실제로 일어난다** — 보유 로그에 문서 요약 실패 10건. 그리고 `prompt_too_long`
과 시각이 붙어 있다:

    08-24 16:58:09  문서 요약 실패  ->  16:58:20  prompt_too_long   (11초 뒤)
    08-24 17:09:41  문서 요약 실패  ->  17:09:53  prompt_too_long   (12초 뒤)
    08-24 09:55:16  가이드 요약 실패 ->  09:55:16  prompt_too_long   (같은 초)

⚠️ **그래서 "#233 이 원인" 이라던 아침 진단은 부분적으로 틀렸다.** 08-24 사고 6건은
#233 배포(08-25 14:55)보다 **하루 앞선다**. #233 은 평상시 여유를 깎아 폴백이 걸렸을 때
더 쉽게 죽게 만든 것이지, 방아쇠는 **요약 실패 → 원문 폴백** 이었다.

⚠️ 문서 경로는 두 갈래이고 **하나만 위험하다**:
  - `PTY phase failed` -> `return ""` (문서 절 없이 진행) — 안전
  - **빈 응답 -> 원문 폴백** — 위험. 이 파일이 잠그는 것은 이쪽이다.
"""
import sys

from app.services.claude_service import ClaudeService  # noqa: F401

cs = sys.modules["app.services.claude_service"]


class TestDocFallbackDoesNotExplodeThePrompt:
    def test_cap_is_near_a_normal_summary_not_20x_it(self):
        """정상 출력 2,094~4,780자. 80,000 은 그 17~38배였다."""
        assert cs.DOC_FALLBACK_CAP <= 10_000

    def test_cap_is_not_zero(self):
        """0 이면 '요약이 실패해도 문서는 주자' 는 폴백의 목적이 사라진다."""
        assert cs.DOC_FALLBACK_CAP >= 5_000

    def test_it_is_smaller_than_the_summarizer_input_cap(self):
        """폴백이 요약기 입력보다 크면 앞뒤가 안 맞는다."""
        assert cs.DOC_FALLBACK_CAP < cs.DOC_SUMMARY_INPUT_CAP

    def test_truncation_is_marked(self):
        out = cs._truncate_text("y" * 50_000, cs.DOC_FALLBACK_CAP, "documents truncated")
        assert len(out) <= cs.DOC_FALLBACK_CAP + 200
        assert "truncated" in out


class TestBothFallbacksAreBoundedTogether:
    """⚠️ 두 폴백이 **동시에** 걸려도 프롬프트가 살아야 한다.

    가이드 12,000 + 문서 8,000 = 20,000. 정상(요약본 약 6,800 + 2,100 = 8,900) 대비
    +11,100자다. p70·p71 이 199,021~208,806자이므로 최악에도 약 220,000자로,
    관측된 사망 구간(238,435 이상)에 닿지 않는다.

    ⚠️ 이 여유는 프롬프트가 더 자라면 사라진다 — `[PROMPT-SIZE][WARN]`(230,000)이
    그 경고다.
    """

    def test_worst_case_of_both_fallbacks_stays_under_the_warn_line(self):
        BASELINE_WITHOUT_GUIDE_AND_DOCS = 208_806 - 6_836 - 2_094   # 관측 최대에서 정상분 제외
        worst = BASELINE_WITHOUT_GUIDE_AND_DOCS + cs.GUIDE_FALLBACK_CAP + cs.DOC_FALLBACK_CAP
        assert worst < 230_000, f"두 폴백이 겹치면 {worst:,}자 — 관측선을 넘는다"


class TestRetryBeforeFallback:
    def test_document_summary_retries_once(self):
        """가이드와 같은 이유 — 빈 응답은 그 판의 운인 경우가 많다."""
        import inspect
        src = inspect.getsource(cs.ClaudeService.analyze_and_summarize_documents)
        assert "[DOC-RETRY]" in src
        assert src.count("_run_phase_via_pty") >= 2, "재시도 호출이 없다"

    def test_retry_uses_the_same_phase_api_as_the_original(self):
        """⚠️ `_run_text_phase_via_pty`(튜플)와 `_run_phase_via_pty`(객체)는 반환이 다르다.

        섞으면 런타임에 터지고, 그 자리는 **티켓 실행 경로**다.
        """
        import inspect
        src = inspect.getsource(cs.ClaudeService.analyze_and_summarize_documents)
        assert "_run_text_phase_via_pty" not in src
