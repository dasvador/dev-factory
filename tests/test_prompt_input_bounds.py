"""Bounding of non-guide prompt inputs that scale with PROJECT size:
documents/ summarization (input + fallback) and raw project_structure injection.
Prevents the same "Prompt is too long" class of bug as a project grows."""
import asyncio
from unittest.mock import patch, AsyncMock, MagicMock

from app.services.claude_service import (
    ClaudeService,
    _truncate_text,
    DOC_FALLBACK_CAP,
    DOC_SUMMARY_INPUT_CAP,
    PROJECT_STRUCTURE_CAP,
)


def _phase_obj(text, status="success"):
    return MagicMock(output_text=text, raw_output_text=text, status=status,
                     failure_reason=None, session_id="s")


def _run(coro):
    return asyncio.run(coro)


def _svc():
    with patch("shutil.which", return_value="/usr/bin/claude"):
        return ClaudeService()


def test_truncate_text_under_and_over_cap():
    assert _truncate_text("hi", 100, "n") == "hi"
    assert _truncate_text("", 100, "n") == ""
    out = _truncate_text("x" * 1000, 100, "note here")
    assert out.startswith("x" * 100)
    assert "note here" in out
    assert len(out) <= 100 + 120  # cap + short marker


def test_project_structure_cap_value_sane():
    # ⚠️ 이 단언은 "한 절이 혼자서는 창을 못 넘는다"만 말한다. **오버플로가 불가능하다는
    #   뜻이 아니다** — 죽는 것은 절의 합이다. 2026-08-27 #3652 는 이 단언을 통과한 채
    #   173,159 토큰으로 죽었다. 합을 지키는 것은 전역 예산의 몫이다.
    #   절별 상한의 합계와 벽의 실측 구간은 claude_service.PROJECT_STRUCTURE_CAP 위 주석에
    #   있다 — **숫자는 그쪽 한 곳에만 두고 여기서 복제하지 않는다**(갈라지면 그 합을 근거로
    #   쓰는 판단이 조용히 틀어진다).
    assert PROJECT_STRUCTURE_CAP <= 150_000
    assert DOC_FALLBACK_CAP < DOC_SUMMARY_INPUT_CAP


def test_documents_empty_response_falls_back_bounded():
    svc = _svc()
    huge = "## File: spec.md\n" + ("y" * 500_000)
    with patch.object(svc, "_run_phase_via_pty", new_callable=AsyncMock,
                      return_value=_phase_obj("")):  # empty -> fallback path
        result = _run(svc.analyze_and_summarize_documents(
            documents_content=huge, ticket_title="t", ticket_description="d",
            ticket_type="web", ticket_category="spec",
            project_id=None, doc_file_paths=None))
    assert len(result) <= DOC_FALLBACK_CAP + 120   # bounded, NOT the full 500K
    assert len(result) < len(huge)


def test_documents_input_capped_before_summarization():
    svc = _svc()
    huge = "z" * 500_000
    seen = {}

    async def fake(**kw):
        seen["prompt_len"] = len(kw["prompt"])
        return _phase_obj("real summary")

    with patch.object(svc, "_run_phase_via_pty", new=fake):
        result = _run(svc.analyze_and_summarize_documents(
            documents_content=huge, ticket_title="t", ticket_description="d",
            ticket_type="web", ticket_category="spec",
            project_id=None, doc_file_paths=None))
    # the prompt embeds documents_content, which was capped before summarizing
    assert seen["prompt_len"] <= DOC_SUMMARY_INPUT_CAP + 3000  # + prompt template
    assert result == "real summary"
