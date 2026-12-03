"""문서 자동 갱신이 **코드를 읽고** 쓰도록 강제하는 계약.

실측 사고(프로젝트 233, 티켓 #99030 → #99032):
이관 티켓은 원본 파이썬의 409를 그대로 옮겨 정확했다. 그런데 같은 파이프라인의 문서
갱신 단계가 `api_spec.md` 에 "동시 수강 가능 강좌 수 초과 시 **400**" 이라고 적었고,
이어진 코드 리뷰가 **그 문서를 계약으로 삼아** 정상 코드를 "심각한 이슈"로 판정해
Auto-Bug 가 409 → 400 으로 되돌렸다. 파이프라인이 스스로 원본과 어긋나는 결과를 만들었다.

근본 원인은 문서 갱신 프롬프트가 **diff 앞 2,000자만** 보고 명세를 쓰게 한 것이다.
이관 커밋은 16개 파일이라 2,000자는 극히 일부였고, 모델은 나머지를 관례로 추론했다
(그래서 "업무 규칙 위반 = 400" 이라는 흔한 관례를 적었다). 프롬프트는 `cwd` 가 저장소라
코드를 읽을 수 있었는데도 읽으라는 지시가 없었다.
"""

import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "app" / "services" / "claude_service.py"


@pytest.fixture(scope="module")
def source():
    return SRC.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def doc_prompt(source):
    """update_documents_from_changes 안의 프롬프트 리터럴만 잘라낸다."""
    start = source.index("Project development documents (API specs, ERD, spec documents) need to be updated.")
    end = source.index("**Important**: Include only documents", start)
    return source[start:end]


class TestDiffBudget:
    def test_budget_is_not_the_old_2000(self):
        from app.services.claude_service import _DOC_DIFF_CHARS

        assert _DOC_DIFF_CHARS >= 20_000, (
            "2,000자로는 다중 파일 커밋의 diff를 거의 못 본다 — 모델이 나머지를 추론해 쓴다"
        )

    def test_prompt_uses_the_constant_not_a_literal_slice(self, doc_prompt):
        assert "_DOC_DIFF_CHARS" in doc_prompt
        assert "commit_diff[:2000]" not in doc_prompt

    def test_prompt_admits_the_diff_is_truncated(self, doc_prompt):
        """잘린 것을 알려주지 않으면 모델은 그게 전부라고 믿는다."""
        assert "TRUNCATED" in doc_prompt


class TestGroundingInstruction:
    def test_tells_the_model_to_read_the_code(self, doc_prompt):
        assert "Read/Grep" in doc_prompt
        assert "do not infer" in doc_prompt.lower()

    def test_names_the_value_kinds_that_must_be_verified(self, doc_prompt):
        """추론으로 새는 것은 대개 이런 구체값들이다."""
        for kind in ("HTTP status codes", "field names", "error message", "default values"):
            assert kind in doc_prompt, f"검증 대상으로 명시되지 않음: {kind}"

    def test_prefers_omission_over_guessing(self, doc_prompt):
        assert "omit it" in doc_prompt

    def test_explains_why_a_wrong_document_is_costly(self, doc_prompt):
        """문서는 이후 티켓에 주입되므로, 틀린 값은 나중 작업이 따라가는 거짓 계약이 된다."""
        assert "injected into later tickets" in doc_prompt
