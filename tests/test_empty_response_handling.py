"""
Tests for empty response handling in ClaudeService.

Verifies that analyze_and_summarize_guides and analyze_and_summarize_documents
fall back to original content when the underlying PTY summarization phase returns
an empty/whitespace response (or fails).

Behavior (after the per-guide PTY summarization refactor):
- Both methods run summarization through ``_run_phase_via_pty`` (NOT the legacy
  ``_run_claude``).
- An empty/whitespace summary or a phase failure falls back to the original
  (bounded) content so the main ticket execution never loses guide/document
  context — preventing the cascading empty-response failures (Regression #1381).
"""

import sys
from types import SimpleNamespace

import pytest
from unittest.mock import AsyncMock, patch

import app.services.claude_service  # ensure the submodule is imported
from app.services.claude_service import ClaudeService

# app/services/__init__.py does `from .claude_service import claude_service`, which
# rebinds the name `claude_service` on the package to the SINGLETON instance and
# shadows the submodule. So `patch("app.services.claude_service._load_json_cache")`
# would resolve to the instance (which lacks that attribute) and fail. Grab the
# real module object from sys.modules and patch module-level helpers on it.
_claude_mod = sys.modules['app.services.claude_service']


@pytest.fixture
def claude_service():
    service = ClaudeService.__new__(ClaudeService)
    return service


def _pty_result(output_text="", status="success"):
    """Build a minimal PTYPhaseResult-like object for the summarization paths.

    Only the attributes read by the summarization code are populated.
    """
    return SimpleNamespace(
        session_id="test-session",
        phase_name="test-phase",
        status=status,
        output_text=output_text,
        raw_output_text=output_text,
        failure_reason=None,
        timed_out=False,
        idle_timed_out=False,
    )


class TestGuideSummarizationFallback:
    """Tests for analyze_and_summarize_guides empty response handling."""

    @pytest.mark.asyncio
    async def test_fallback_to_original_guides_when_cli_returns_empty(self, claude_service):
        """
        When the summarization phase returns an empty string, the guide's full
        (bounded) content is used as fallback rather than being dropped (#1381).
        """
        original_guides = "## Unit Test Guide\n- Write tests for all code"
        guide_names = ["unit_test_writing_guide"]

        with patch.object(claude_service, '_load_template', return_value=original_guides), \
             patch.object(_claude_mod, '_load_json_cache', return_value={}), \
             patch.object(_claude_mod, '_save_json_cache'), \
             patch.object(claude_service, '_run_phase_via_pty', new_callable=AsyncMock,
                          return_value=_pty_result(output_text="")):
            result = await claude_service.analyze_and_summarize_guides(
                full_guides=original_guides,
                guide_names=guide_names,
                ticket_title="Test ticket",
                ticket_description="Test description",
                ticket_type="web",
                ticket_category="spec"
            )

        # Empty summary -> original guide content is preserved as fallback
        assert original_guides in result

    @pytest.mark.asyncio
    async def test_fallback_to_original_guides_when_cli_returns_whitespace(self, claude_service):
        """
        When the summarization phase returns only whitespace, the guide's full
        content is used as fallback (#1381).
        """
        original_guides = "## Unit Test Guide\n- Write tests for all code"
        guide_names = ["unit_test_writing_guide"]

        with patch.object(claude_service, '_load_template', return_value=original_guides), \
             patch.object(_claude_mod, '_load_json_cache', return_value={}), \
             patch.object(_claude_mod, '_save_json_cache'), \
             patch.object(claude_service, '_run_phase_via_pty', new_callable=AsyncMock,
                          return_value=_pty_result(output_text="   \n  ")):
            result = await claude_service.analyze_and_summarize_guides(
                full_guides=original_guides,
                guide_names=guide_names,
                ticket_title="Test ticket",
                ticket_description="Test description",
                ticket_type="web",
                ticket_category="spec"
            )

        assert original_guides in result

    @pytest.mark.asyncio
    async def test_fallback_to_original_guides_on_exception(self, claude_service):
        """
        When the summarization phase raises an Exception, the guide's full
        content is used as fallback (the guide is never silently dropped).
        """
        original_guides = "## Unit Test Guide\n- Write tests for all code"
        guide_names = ["unit_test_writing_guide"]

        with patch.object(claude_service, '_load_template', return_value=original_guides), \
             patch.object(_claude_mod, '_load_json_cache', return_value={}), \
             patch.object(_claude_mod, '_save_json_cache'), \
             patch.object(claude_service, '_run_phase_via_pty', new_callable=AsyncMock,
                          side_effect=Exception("CLI error")):
            result = await claude_service.analyze_and_summarize_guides(
                full_guides=original_guides,
                guide_names=guide_names,
                ticket_title="Test ticket",
                ticket_description="Test description",
                ticket_type="web",
                ticket_category="spec"
            )

        assert original_guides in result

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_guides_provided(self, claude_service):
        """When full_guides is empty, returns empty string immediately."""
        result = await claude_service.analyze_and_summarize_guides(
            full_guides="",
            guide_names=[],
            ticket_title="Test",
            ticket_description="Desc",
            ticket_type="web",
            ticket_category="spec"
        )
        assert result == ""

    @pytest.mark.asyncio
    async def test_returns_summarized_when_cli_returns_content(self, claude_service):
        """When the summarization phase returns valid content, it is included."""
        # ⚠️ `GUIDE_RAW_INJECT_MAX` 위여야 요약 경로를 탄다 — 그 아래 가이드는 요약하지
        # 않고 원문을 그대로 넣는다(실제 가이드는 수만 자).
        original_guides = "## Full Guide\n" + ("- Lots of content here\n" * 200)
        summarized = "## Summary\n- Key points only"

        with patch.object(claude_service, '_load_template', return_value=original_guides), \
             patch.object(_claude_mod, '_load_json_cache', return_value={}), \
             patch.object(_claude_mod, '_save_json_cache'), \
             patch.object(claude_service, '_run_phase_via_pty', new_callable=AsyncMock,
                          return_value=_pty_result(output_text=summarized)):
            result = await claude_service.analyze_and_summarize_guides(
                full_guides=original_guides,
                guide_names=["test_guide"],
                ticket_title="Test ticket",
                ticket_description="Test description",
                ticket_type="web",
                ticket_category="spec"
            )

        assert summarized in result


class TestDocumentSummarizationFallback:
    """Tests for analyze_and_summarize_documents empty response handling."""

    @pytest.mark.asyncio
    async def test_fallback_to_original_documents_when_cli_returns_empty(self, claude_service):
        """
        When the summarization phase returns an empty string,
        analyze_and_summarize_documents falls back to the (bounded) original
        documents content (Regression #1381).
        """
        original_docs = "## API Spec\n- GET /api/users\n- POST /api/users"

        with patch.object(claude_service, '_run_phase_via_pty', new_callable=AsyncMock,
                          return_value=_pty_result(output_text="")):
            result = await claude_service.analyze_and_summarize_documents(
                documents_content=original_docs,
                ticket_title="Test ticket",
                ticket_description="Test description",
                ticket_type="web",
                ticket_category="spec"
            )

        # Empty summary falls back to original documents
        assert result == original_docs

    @pytest.mark.asyncio
    async def test_fallback_to_original_documents_when_cli_returns_whitespace(self, claude_service):
        """
        When the summarization phase returns only whitespace,
        analyze_and_summarize_documents falls back to the original documents
        content (Regression #1381).
        """
        original_docs = "## API Spec\n- GET /api/users"

        with patch.object(claude_service, '_run_phase_via_pty', new_callable=AsyncMock,
                          return_value=_pty_result(output_text="  \n  ")):
            result = await claude_service.analyze_and_summarize_documents(
                documents_content=original_docs,
                ticket_title="Test ticket",
                ticket_description="Test description",
                ticket_type="web",
                ticket_category="spec"
            )

        assert result == original_docs

    @pytest.mark.asyncio
    async def test_returns_empty_on_exception(self, claude_service):
        """
        When the summarization phase raises an Exception,
        analyze_and_summarize_documents returns an empty string.
        """
        original_docs = "## API Spec\n- GET /api/users"

        with patch.object(claude_service, '_run_phase_via_pty', new_callable=AsyncMock,
                          side_effect=Exception("CLI error")):
            result = await claude_service.analyze_and_summarize_documents(
                documents_content=original_docs,
                ticket_title="Test ticket",
                ticket_description="Test description",
                ticket_type="web",
                ticket_category="spec"
            )

        assert result == ""

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_documents_provided(self, claude_service):
        """When documents_content is empty, returns empty string immediately."""
        result = await claude_service.analyze_and_summarize_documents(
            documents_content="",
            ticket_title="Test",
            ticket_description="Desc",
            ticket_type="web",
            ticket_category="spec"
        )
        assert result == ""

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_relevant_documents(self, claude_service):
        """When the summary indicates no relevant documents, returns empty string."""
        original_docs = "## Unrelated Spec\n- Nothing useful"

        with patch.object(claude_service, '_run_phase_via_pty', new_callable=AsyncMock,
                          return_value=_pty_result(output_text="No relevant documents found")):
            result = await claude_service.analyze_and_summarize_documents(
                documents_content=original_docs,
                ticket_title="Test ticket",
                ticket_description="Test description",
                ticket_type="web",
                ticket_category="spec"
            )

        assert result == ""

    @pytest.mark.asyncio
    async def test_returns_summarized_when_cli_returns_content(self, claude_service):
        """When the summarization phase returns valid content, returns it."""
        original_docs = "## Full API Spec\n- Lots of endpoints"
        summarized = "## Related API\n- GET /api/users only"

        with patch.object(claude_service, '_run_phase_via_pty', new_callable=AsyncMock,
                          return_value=_pty_result(output_text=summarized)):
            result = await claude_service.analyze_and_summarize_documents(
                documents_content=original_docs,
                ticket_title="Test ticket",
                ticket_description="Test description",
                ticket_type="web",
                ticket_category="spec"
            )

        assert result == summarized
