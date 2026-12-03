"""
Tests for guide and document summary caching in ClaudeService.

Verifies that:
- Cache hit skips AI summarization call
- Cache miss triggers AI call and saves result
- Cache is invalidated when file mtimes change
- File I/O failures are handled gracefully (warning logged, no crash)
- A CLI error string is NOT cached as a summary (regression: 1M-context poisoning)

Note: the summarizers call ``_run_text_phase_via_pty`` directly (not ``_run_claude``),
so tests patch that method. Guide summarization is per-guide, so ``_load_template`` is
patched to supply each guide's body.
"""

import json
import os
import sys
import tempfile
import pytest
from pathlib import Path
from unittest.mock import AsyncMock, patch, MagicMock

from app.services.claude_service import (
    ClaudeService,
    _load_json_cache,
    _save_json_cache,
    _get_file_mtimes,
    _is_cache_valid,
    _looks_like_summary_failure,
    GUIDE_SUMMARY_CACHE_PATH,
    CACHE_DIR,
    DOC_SUMMARY_CACHE_PATH_TEMPLATE,
)

# app.services.__init__.py re-exports a ClaudeService *instance* named
# ``claude_service``, which shadows the module in attribute lookups.
# ``@patch("app.services.claude_service._get_file_mtimes")`` therefore
# resolves to the instance (not the module) and fails with AttributeError.
# Use the real module object from sys.modules so patch.object works correctly.
_cs_module = sys.modules["app.services.claude_service"]

# 원문 주입 하한(GUIDE_RAW_INJECT_MAX) 위 — 실제 가이드는 수만 자다.
_BIG_GUIDE = ("GUIDE BODY LINE" + chr(10)) * 400



def _phase(text, status="success"):
    """Build the (response, phase_result) tuple that _run_text_phase_via_pty returns."""
    return (text, MagicMock(status=status, session_id="sess"))


def _phase_obj(text, status="success"):
    """Build the result object that _run_phase_via_pty returns (used by doc summarization)."""
    return MagicMock(
        output_text=text, raw_output_text=text, status=status,
        failure_reason=None, session_id="sess",
    )


class TestCacheHelpers:
    """Tests for cache helper functions."""

    def test_load_json_cache_nonexistent_file(self, tmp_path):
        """Loading from nonexistent path returns empty dict."""
        result = _load_json_cache(tmp_path / "nonexistent.json")
        assert result == {}

    def test_load_json_cache_valid_file(self, tmp_path):
        """Loading from valid JSON file returns parsed dict."""
        cache_file = tmp_path / "cache.json"
        data = {"key": {"summary": "test", "guide_mtimes": {}}}
        cache_file.write_text(json.dumps(data))
        result = _load_json_cache(cache_file)
        assert result == data

    def test_load_json_cache_invalid_json(self, tmp_path):
        """Loading from invalid JSON returns empty dict with warning."""
        cache_file = tmp_path / "bad.json"
        cache_file.write_text("not valid json {{{")
        result = _load_json_cache(cache_file)
        assert result == {}

    def test_save_json_cache_creates_file(self, tmp_path):
        """Saving cache creates file with correct content."""
        cache_file = tmp_path / "cache.json"
        data = {"key": "value"}
        _save_json_cache(cache_file, data)
        assert cache_file.exists()
        loaded = json.loads(cache_file.read_text())
        assert loaded == data

    def test_save_json_cache_creates_parent_dirs(self, tmp_path):
        """Saving cache creates parent directories if needed."""
        cache_file = tmp_path / "subdir" / "cache.json"
        _save_json_cache(cache_file, {"k": "v"})
        assert cache_file.exists()

    def test_get_file_mtimes_existing_files(self, tmp_path):
        """Returns mtimes for existing files."""
        f1 = tmp_path / "a.md"
        f2 = tmp_path / "b.md"
        f1.write_text("content1")
        f2.write_text("content2")
        mtimes = _get_file_mtimes([str(f1), str(f2)])
        assert str(f1) in mtimes
        assert str(f2) in mtimes
        assert len(mtimes) == 2

    def test_get_file_mtimes_nonexistent_files(self):
        """Nonexistent files are excluded from result."""
        mtimes = _get_file_mtimes(["/nonexistent/path.md"])
        assert mtimes == {}

    def test_is_cache_valid_matching(self):
        """Returns True when mtimes match exactly."""
        mtimes = {"/a.md": 1000.0, "/b.md": 2000.0}
        assert _is_cache_valid(mtimes, mtimes) is True

    def test_is_cache_valid_mismatch(self):
        """Returns False when mtimes differ."""
        old = {"/a.md": 1000.0}
        new = {"/a.md": 2000.0}
        assert _is_cache_valid(old, new) is False

    def test_is_cache_valid_different_files(self):
        """Returns False when file sets differ."""
        old = {"/a.md": 1000.0}
        new = {"/a.md": 1000.0, "/b.md": 2000.0}
        assert _is_cache_valid(old, new) is False

    def test_looks_like_summary_failure(self):
        """Detects CLI error strings, not real summaries that merely mention errors."""
        assert _looks_like_summary_failure("") is True
        assert _looks_like_summary_failure("   ") is True
        assert _looks_like_summary_failure(
            "API Error: Usage credits required for 1M context · turn on usage credits"
        ) is True
        assert _looks_like_summary_failure(
            "something usage credits required somewhere"
        ) is True
        # A real summary that talks about handling API errors must NOT be flagged.
        assert _looks_like_summary_failure(
            "### Code Writing Guidelines\n- handle API errors with try/catch and error.tsx"
        ) is False
        assert _looks_like_summary_failure(
            "### Mandatory Rules\n- always use data-testid"
        ) is False


class TestGuideSummaryCaching:
    """Tests for per-guide summary caching in analyze_and_summarize_guides."""

    @pytest.fixture
    def service(self):
        with patch("shutil.which", return_value="/usr/bin/claude"):
            return ClaudeService()

    @pytest.mark.asyncio
    @patch.object(_cs_module, "_save_json_cache")
    @patch.object(_cs_module, "_load_json_cache")
    @patch.object(_cs_module, "_get_file_mtimes")
    async def test_cache_hit_skips_ai_call(
        self, mock_mtimes, mock_load, mock_save, service
    ):
        """When the per-guide cache is valid, AI summarization is not called."""
        mock_mtimes.return_value = {"/guides/a.md": 1000.0}
        # Key is content-addressed and ticket-free (see _guide_cache_key).
        ck = _cs_module._guide_cache_key("a.md", _BIG_GUIDE)
        mock_load.return_value = {"per_guide": {ck: "cached summary"}}

        with patch.object(service, "_load_template", return_value=_BIG_GUIDE), \
             patch.object(service, "_run_text_phase_via_pty", new_callable=AsyncMock) as mock_run, \
             patch.object(service, "_get_guide_file_paths", return_value=["/guides/a.md"]):
            result = await service.analyze_and_summarize_guides(
                full_guides="full guide content",
                guide_names=["a.md"],
                ticket_title="Test",
                ticket_description="Desc",
                ticket_type="api",
                ticket_category="spec",
            )

            mock_run.assert_not_called()
            assert "cached summary" in result

    @pytest.mark.asyncio
    @patch.object(_cs_module, "_save_json_cache")
    @patch.object(_cs_module, "_load_json_cache")
    @patch.object(_cs_module, "_get_file_mtimes")
    async def test_cache_miss_calls_ai_and_saves(
        self, mock_mtimes, mock_load, mock_save, service
    ):
        """On cache miss, AI is called per guide and a clean result is saved."""
        mock_mtimes.return_value = {"/guides/a.md": 1000.0}
        mock_load.return_value = {}  # Empty cache

        with patch.object(service, "_load_template", return_value=_BIG_GUIDE), \
             patch.object(service, "_run_text_phase_via_pty", new_callable=AsyncMock,
                          return_value=_phase("AI summary")) as mock_run, \
             patch.object(service, "_get_guide_file_paths", return_value=["/guides/a.md"]):
            result = await service.analyze_and_summarize_guides(
                full_guides="full guide content",
                guide_names=["a.md"],
                ticket_title="Test",
                ticket_description="Desc",
                ticket_type="api",
                ticket_category="spec",
            )

            mock_run.assert_called_once()  # one guide -> one summarization call
            assert "AI summary" in result
            mock_save.assert_called_once()
            saved_data = mock_save.call_args[0][1]
            assert "per_guide" in saved_data
            ck = _cs_module._guide_cache_key("a.md", _BIG_GUIDE)
            assert saved_data["per_guide"][ck] == "AI summary"

    @pytest.mark.asyncio
    @patch.object(_cs_module, "_save_json_cache")
    @patch.object(_cs_module, "_load_json_cache")
    @patch.object(_cs_module, "_get_file_mtimes")
    async def test_cache_invalidation_on_mtime_change(
        self, mock_mtimes, mock_load, mock_save, service
    ):
        """When guide file mtime changes, cache should miss and AI called."""
        mock_mtimes.return_value = {"/guides/a.md": 2000.0}  # New mtime
        mock_load.return_value = {
            "api:spec": {"summary": "old summary", "guide_mtimes": {"/guides/a.md": 1000.0}}
        }

        with patch.object(service, "_load_template", return_value=_BIG_GUIDE), \
             patch.object(service, "_run_text_phase_via_pty", new_callable=AsyncMock,
                          return_value=_phase("new summary")) as mock_run, \
             patch.object(service, "_get_guide_file_paths", return_value=["/guides/a.md"]):
            result = await service.analyze_and_summarize_guides(
                full_guides="updated guide content",
                guide_names=["a.md"],
                ticket_title="Test",
                ticket_description="Desc",
                ticket_type="api",
                ticket_category="spec",
            )

            mock_run.assert_called_once()
            assert "new summary" in result

    @pytest.mark.asyncio
    async def test_empty_guides_returns_empty(self, service):
        """Empty guides input returns empty string without cache check."""
        result = await service.analyze_and_summarize_guides(
            full_guides="",
            guide_names=[],
            ticket_title="Test",
            ticket_description="Desc",
            ticket_type="api",
            ticket_category="spec",
        )
        assert result == ""

    @pytest.mark.asyncio
    @patch.object(_cs_module, "_save_json_cache")
    @patch.object(_cs_module, "_load_json_cache")
    @patch.object(_cs_module, "_get_file_mtimes")
    async def test_empty_ai_response_falls_back_to_full_content(
        self, mock_mtimes, mock_load, mock_save, service
    ):
        """Empty AI response per guide falls back to that guide's full content, not cached."""
        mock_mtimes.return_value = {"/guides/a.md": 1000.0}
        mock_load.return_value = {}

        with patch.object(service, "_load_template", return_value="ORIGINAL GUIDE BODY"), \
             patch.object(service, "_run_text_phase_via_pty", new_callable=AsyncMock,
                          return_value=_phase("")), \
             patch.object(service, "_get_guide_file_paths", return_value=["/guides/a.md"]):
            result = await service.analyze_and_summarize_guides(
                full_guides="original guides",
                guide_names=["a.md"],
                ticket_title="Test",
                ticket_description="Desc",
                ticket_type="api",
                ticket_category="spec",
            )

            assert "ORIGINAL GUIDE BODY" in result  # fell back to full content
            mock_save.assert_not_called()           # degraded result is never cached

    @pytest.mark.asyncio
    @patch.object(_cs_module, "_save_json_cache")
    @patch.object(_cs_module, "_load_json_cache")
    @patch.object(_cs_module, "_get_file_mtimes")
    async def test_cli_error_response_not_cached(
        self, mock_mtimes, mock_load, mock_save, service
    ):
        """Regression: a CLI error string (e.g. 1M-context credits) must NOT be cached as a
        summary, and must fall back to full guide content so the guide isn't lost."""
        mock_mtimes.return_value = {"/guides/a.md": 1000.0}
        mock_load.return_value = {}
        error_text = ("API Error: Usage credits required for 1M context · "
                      "turn on usage credits at claude.ai/settings/usage")

        with patch.object(service, "_load_template", return_value="REAL GUIDE BODY"), \
             patch.object(service, "_run_text_phase_via_pty", new_callable=AsyncMock,
                          return_value=_phase(error_text, status="success")), \
             patch.object(service, "_get_guide_file_paths", return_value=["/guides/a.md"]):
            result = await service.analyze_and_summarize_guides(
                full_guides="full guide content",
                guide_names=["a.md"],
                ticket_title="Test",
                ticket_description="Desc",
                ticket_type="web",
                ticket_category="spec",
            )

            assert "Usage credits required" not in result   # error not passed through
            assert "REAL GUIDE BODY" in result              # fell back to full content
            mock_save.assert_not_called()                   # NOT cached -> no poisoning


class TestDocumentSummaryCaching:
    """Tests for document summary caching in analyze_and_summarize_documents."""

    @pytest.fixture
    def service(self):
        with patch("shutil.which", return_value="/usr/bin/claude"):
            return ClaudeService()

    @pytest.mark.asyncio
    @patch.object(_cs_module, "_save_json_cache")
    @patch.object(_cs_module, "_load_json_cache")
    @patch.object(_cs_module, "_get_file_mtimes")
    async def test_cache_hit_skips_ai_call(
        self, mock_mtimes, mock_load, mock_save, service
    ):
        """When doc cache is valid, AI summarization should not be called."""
        current_mtimes = {"/docs/api.md": 1000.0}
        mock_mtimes.return_value = current_mtimes
        mock_load.return_value = {
            "summary": "cached doc summary",
            "doc_mtimes": current_mtimes,
        }

        with patch.object(service, "_run_phase_via_pty", new_callable=AsyncMock) as mock_run:
            result = await service.analyze_and_summarize_documents(
                documents_content="doc content",
                ticket_title="Test",
                ticket_description="Desc",
                ticket_type="api",
                ticket_category="spec",
                project_id=42,
                doc_file_paths=["/docs/api.md"],
            )

            mock_run.assert_not_called()
            assert result == "cached doc summary"

    @pytest.mark.asyncio
    @patch.object(_cs_module, "_save_json_cache")
    @patch.object(_cs_module, "_load_json_cache")
    @patch.object(_cs_module, "_get_file_mtimes")
    async def test_cache_miss_calls_ai_and_saves(
        self, mock_mtimes, mock_load, mock_save, service
    ):
        """On cache miss, AI should be called and result saved."""
        mock_mtimes.return_value = {"/docs/api.md": 1000.0}
        mock_load.return_value = {}

        with patch.object(service, "_run_phase_via_pty", new_callable=AsyncMock,
                          return_value=_phase_obj("AI doc summary")):
            result = await service.analyze_and_summarize_documents(
                documents_content="doc content",
                ticket_title="Test",
                ticket_description="Desc",
                ticket_type="api",
                ticket_category="spec",
                project_id=42,
                doc_file_paths=["/docs/api.md"],
            )

            assert result == "AI doc summary"
            mock_save.assert_called_once()
            saved_data = mock_save.call_args[0][1]
            assert saved_data["summary"] == "AI doc summary"

    @pytest.mark.asyncio
    @patch.object(_cs_module, "_save_json_cache")
    @patch.object(_cs_module, "_load_json_cache")
    @patch.object(_cs_module, "_get_file_mtimes")
    async def test_cache_invalidation_on_doc_change(
        self, mock_mtimes, mock_load, mock_save, service
    ):
        """When doc file mtime changes, cache should be invalidated."""
        mock_mtimes.return_value = {"/docs/api.md": 2000.0}
        mock_load.return_value = {
            "summary": "old summary",
            "doc_mtimes": {"/docs/api.md": 1000.0},
        }

        with patch.object(service, "_run_phase_via_pty", new_callable=AsyncMock,
                          return_value=_phase_obj("new doc summary")) as mock_run:
            result = await service.analyze_and_summarize_documents(
                documents_content="updated doc content",
                ticket_title="Test",
                ticket_description="Desc",
                ticket_type="api",
                ticket_category="spec",
                project_id=42,
                doc_file_paths=["/docs/api.md"],
            )

            mock_run.assert_called_once()
            assert result == "new doc summary"

    @pytest.mark.asyncio
    async def test_no_project_id_skips_cache(self, service):
        """Without project_id, caching is skipped entirely."""
        with patch.object(service, "_run_phase_via_pty", new_callable=AsyncMock,
                          return_value=_phase_obj("AI summary")) as mock_run:
            result = await service.analyze_and_summarize_documents(
                documents_content="doc content",
                ticket_title="Test",
                ticket_description="Desc",
                ticket_type="api",
                ticket_category="spec",
                # no project_id or doc_file_paths
            )

            mock_run.assert_called_once()
            assert result == "AI summary"

    @pytest.mark.asyncio
    async def test_empty_documents_returns_empty(self, service):
        """Empty documents input returns empty string."""
        result = await service.analyze_and_summarize_documents(
            documents_content="",
            ticket_title="Test",
            ticket_description="Desc",
            ticket_type="api",
            ticket_category="spec",
            project_id=42,
            doc_file_paths=["/docs/api.md"],
        )
        assert result == ""

    @pytest.mark.asyncio
    @patch.object(_cs_module, "_save_json_cache")
    @patch.object(_cs_module, "_load_json_cache")
    @patch.object(_cs_module, "_get_file_mtimes")
    async def test_no_relevant_docs_not_cached(
        self, mock_mtimes, mock_load, mock_save, service
    ):
        """'No relevant documents' response should not be cached."""
        mock_mtimes.return_value = {"/docs/api.md": 1000.0}
        mock_load.return_value = {}

        with patch.object(service, "_run_phase_via_pty", new_callable=AsyncMock,
                          return_value=_phase_obj("No relevant documents")):
            result = await service.analyze_and_summarize_documents(
                documents_content="doc content",
                ticket_title="Test",
                ticket_description="Desc",
                ticket_type="api",
                ticket_category="spec",
                project_id=42,
                doc_file_paths=["/docs/api.md"],
            )

            assert result == ""
            mock_save.assert_not_called()


class TestCacheFileIOFailure:
    """Tests for graceful handling of cache file I/O errors."""

    @pytest.fixture
    def service(self):
        with patch("shutil.which", return_value="/usr/bin/claude"):
            return ClaudeService()

    @pytest.mark.asyncio
    @patch.object(_cs_module, "_save_json_cache")
    @patch.object(_cs_module, "_load_json_cache")
    @patch.object(_cs_module, "_get_file_mtimes")
    async def test_save_failure_does_not_crash(
        self, mock_mtimes, mock_load, mock_save, service
    ):
        """Cache save failure should log warning but not crash."""
        mock_mtimes.return_value = {"/guides/a.md": 1000.0}
        mock_load.return_value = {}
        mock_save.side_effect = OSError("Permission denied")

        with patch.object(service, "_load_template", return_value=_BIG_GUIDE), \
             patch.object(service, "_run_text_phase_via_pty", new_callable=AsyncMock,
                          return_value=_phase("summary")), \
             patch.object(service, "_get_guide_file_paths", return_value=["/guides/a.md"]):
            # Should not raise despite save failure
            result = await service.analyze_and_summarize_guides(
                full_guides="guide content",
                guide_names=["a.md"],
                ticket_title="Test",
                ticket_description="Desc",
                ticket_type="api",
                ticket_category="spec",
            )
            assert "summary" in result

    def test_save_json_cache_permission_error(self, tmp_path):
        """_save_json_cache handles permission errors gracefully."""
        # Use a path that will fail (read-only dir)
        readonly_dir = tmp_path / "readonly"
        readonly_dir.mkdir()
        cache_file = readonly_dir / "cache.json"

        # First, write works
        _save_json_cache(cache_file, {"key": "value"})
        assert cache_file.exists()

        # Make dir read-only
        os.chmod(str(readonly_dir), 0o444)
        try:
            # This should not raise, just log a warning
            _save_json_cache(cache_file, {"key": "new_value"})
        finally:
            # Restore permissions for cleanup
            os.chmod(str(readonly_dir), 0o755)
