"""Tests for server uptime endpoint and start time tracking."""
import time
from unittest.mock import patch

import pytest

from app.api.schemas import ServerUptimeResponse


class TestServerUptimeResponse:
    """Test ServerUptimeResponse schema."""

    def test_schema_accepts_valid_data(self):
        resp = ServerUptimeResponse(
            uptime_seconds=3661.5,
            uptime_formatted="1시간 1분 1초",
            started_at="2026-04-02T10:00:00+09:00",
        )
        assert resp.uptime_seconds == 3661.5
        assert resp.uptime_formatted == "1시간 1분 1초"
        assert resp.started_at == "2026-04-02T10:00:00+09:00"

    def test_schema_started_at_optional(self):
        resp = ServerUptimeResponse(
            uptime_seconds=0,
            uptime_formatted="0초",
        )
        assert resp.started_at is None


class TestGetServerStartTime:
    """Test the get_server_start_time function."""

    def test_returns_float(self):
        from app.main import get_server_start_time
        result = get_server_start_time()
        assert isinstance(result, float)


class TestUptimeFormatting:
    """Test the uptime formatting logic in the endpoint."""

    @pytest.mark.asyncio
    async def test_uptime_response_has_positive_seconds(self):
        """When server start time is set, uptime_seconds should be positive."""
        fake_start = time.time() - 90  # 90 seconds ago

        with patch("app.main.get_server_start_time", return_value=fake_start):
            from app.api.admin import get_server_uptime
            result = await get_server_uptime()

        assert result.uptime_seconds >= 89  # Allow small timing variance
        assert "분" in result.uptime_formatted or "초" in result.uptime_formatted
        assert result.started_at is not None

    @pytest.mark.asyncio
    async def test_uptime_format_days(self):
        """Uptime of over 1 day should include '일' in formatted string."""
        fake_start = time.time() - (86400 + 3661)  # 1 day 1 hour 1 minute 1 second

        with patch("app.main.get_server_start_time", return_value=fake_start):
            from app.api.admin import get_server_uptime
            result = await get_server_uptime()

        assert "1일" in result.uptime_formatted
        assert "1시간" in result.uptime_formatted

    @pytest.mark.asyncio
    async def test_uptime_zero_when_not_started(self):
        """When start time is 0, uptime should be reported as 0."""
        with patch("app.main.get_server_start_time", return_value=0):
            with patch("time.time", return_value=0):
                from app.api.admin import get_server_uptime
                result = await get_server_uptime()

        assert result.uptime_seconds == 0
        assert "0초" in result.uptime_formatted
        assert result.started_at is None

    @pytest.mark.asyncio
    async def test_uptime_started_at_is_kst(self):
        """started_at should contain +09:00 timezone offset (KST)."""
        fake_start = time.time() - 60

        with patch("app.main.get_server_start_time", return_value=fake_start):
            from app.api.admin import get_server_uptime
            result = await get_server_uptime()

        assert "+09:00" in result.started_at
