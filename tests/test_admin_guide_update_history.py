"""Tests for guide_update_history endpoint JSON parsing error handling."""
import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.admin import _safe_parse_json_list


class TestSafeParseJsonList:
    """Unit tests for _safe_parse_json_list helper."""

    def test_valid_json_list(self):
        result = _safe_parse_json_list('["file1.md", "file2.md"]')
        assert result == ["file1.md", "file2.md"]

    def test_empty_json_list(self):
        result = _safe_parse_json_list("[]")
        assert result == []

    def test_none_value(self):
        result = _safe_parse_json_list(None)
        assert result == []

    def test_empty_string(self):
        result = _safe_parse_json_list("")
        assert result == []

    def test_malformed_json_returns_empty_list(self, caplog):
        with caplog.at_level(logging.WARNING, logger="app.api.admin"):
            result = _safe_parse_json_list("{broken json")
        assert result == []
        assert any("Failed to parse modified_files JSON" in r.message for r in caplog.records)

    def test_non_string_type_returns_empty_list(self, caplog):
        with caplog.at_level(logging.WARNING, logger="app.api.admin"):
            result = _safe_parse_json_list(12345)
        assert result == []

    def test_valid_json_object_still_returned(self):
        """Even if the JSON is an object (not a list), it should still be returned."""
        result = _safe_parse_json_list('{"key": "value"}')
        assert result == {"key": "value"}


class TestGuideUpdateHistoryEndpoint:
    """Integration-style tests for the guide_update_history endpoint."""

    @pytest.mark.asyncio
    async def test_malformed_json_does_not_crash_endpoint(self):
        """Endpoint should return results even when modified_files has malformed JSON."""
        from app.api.admin import get_guide_update_history

        from datetime import datetime

        mock_row = (
            1,                          # id
            datetime(2026, 1, 1),       # updated_at
            "{malformed json!!!",       # modified_files (malformed)
            "some summary",             # summary
            "abc123",                   # commit_hash
            datetime(2026, 1, 1),       # created_at
        )

        mock_result = MagicMock()
        mock_result.fetchall.return_value = [mock_row]

        mock_db = AsyncMock()
        mock_db.execute.return_value = mock_result

        history = await get_guide_update_history(db=mock_db)

        assert len(history) == 1
        assert history[0]["id"] == 1
        assert history[0]["modified_files"] == []
        assert history[0]["summary"] == "some summary"

    @pytest.mark.asyncio
    async def test_valid_json_parses_correctly(self):
        """Endpoint should correctly parse valid JSON in modified_files."""
        from app.api.admin import get_guide_update_history

        from datetime import datetime

        mock_row = (
            2,
            datetime(2026, 2, 1),
            '["guide_a.md", "guide_b.md"]',
            "updated guides",
            "def456",
            datetime(2026, 2, 1),
        )

        mock_result = MagicMock()
        mock_result.fetchall.return_value = [mock_row]

        mock_db = AsyncMock()
        mock_db.execute.return_value = mock_result

        history = await get_guide_update_history(db=mock_db)

        assert len(history) == 1
        assert history[0]["modified_files"] == ["guide_a.md", "guide_b.md"]
