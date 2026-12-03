"""Tests for auto-register error log validation and 24h duplicate prevention."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime, timedelta

from app.models import Ticket, TicketStatus, TicketCategory


# --- Helper: Build mock DB session ---

def _make_mock_project(project_id=1, name="Test Project", project_type="web", is_active=True):
    project = MagicMock()
    project.id = project_id
    project.name = name
    project.project_type = project_type
    project.is_active = is_active
    return project


def _build_mock_db(project=None):
    """Build a mock AsyncSession that returns the given project on select(Project),
    and None for the 24h duplicate check query."""
    db = AsyncMock()
    if project is None:
        project = _make_mock_project()

    project_result = MagicMock()
    project_result.scalar_one_or_none.return_value = project

    dup_result = MagicMock()
    dup_result.scalar_one_or_none.return_value = None  # no duplicate

    db.execute.side_effect = [project_result, dup_result]
    return db


# --- 1. Error Keyword Validation Tests ---

class TestErrorKeywordValidation:
    """free_text without error keywords should be rejected (400) when use_ai_analysis=false."""

    @pytest.mark.asyncio
    async def test_returns_400_when_no_error_keywords(self):
        """Normal server logs without error keywords should be rejected."""
        from app.api.tickets import auto_register_ticket
        from app.api.schemas import TicketAutoCreateRequest

        payload = TicketAutoCreateRequest(
            free_text="Server started successfully\nCompiled successfully\nListening on port 3000",
            project_id=1,
            use_ai_analysis=False,
        )
        project = _make_mock_project(project_id=1)
        db = _build_mock_db(project)

        from fastapi import HTTPException
        with pytest.raises(HTTPException) as exc_info:
            await auto_register_ticket(payload, db)
        assert exc_info.value.status_code == 400
        assert "에러 키워드" in exc_info.value.detail or "error keyword" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_accepts_free_text_with_error_keyword(self):
        """free_text containing ERROR keyword should pass validation."""
        from app.api.tickets import auto_register_ticket
        from app.api.schemas import TicketAutoCreateRequest

        payload = TicketAutoCreateRequest(
            free_text="2026-04-06 10:00:00 ERROR: NullPointerException at line 42",
            project_id=1,
            use_ai_analysis=False,
        )
        project = _make_mock_project(project_id=1)
        db = _build_mock_db(project)

        # Should not raise 400 — it passes keyword check.
        # It will start background task and return success.
        with patch("app.api.tickets.asyncio") as mock_asyncio:
            result = await auto_register_ticket(payload, db)
        assert result["status"] == "processing"

    @pytest.mark.asyncio
    async def test_accepts_free_text_with_traceback_keyword(self):
        """free_text containing Traceback should pass validation."""
        from app.api.tickets import auto_register_ticket
        from app.api.schemas import TicketAutoCreateRequest

        payload = TicketAutoCreateRequest(
            free_text="Traceback (most recent call last):\n  File 'main.py', line 10\nValueError: invalid",
            project_id=1,
            use_ai_analysis=False,
        )
        project = _make_mock_project(project_id=1)
        db = _build_mock_db(project)

        with patch("app.api.tickets.asyncio") as mock_asyncio:
            result = await auto_register_ticket(payload, db)
        assert result["status"] == "processing"

    @pytest.mark.asyncio
    async def test_accepts_free_text_with_korean_error_keyword(self):
        """free_text containing Korean error keywords (예외, 오류) should pass."""
        from app.api.tickets import auto_register_ticket
        from app.api.schemas import TicketAutoCreateRequest

        payload = TicketAutoCreateRequest(
            free_text="서버에서 오류가 발생했습니다. 데이터베이스 연결 실패",
            project_id=1,
            use_ai_analysis=False,
        )
        project = _make_mock_project(project_id=1)
        db = _build_mock_db(project)

        with patch("app.api.tickets.asyncio") as mock_asyncio:
            result = await auto_register_ticket(payload, db)
        assert result["status"] == "processing"

    @pytest.mark.asyncio
    async def test_skips_validation_when_ai_analysis_enabled(self):
        """When use_ai_analysis=True (default), skip error keyword validation."""
        from app.api.tickets import auto_register_ticket
        from app.api.schemas import TicketAutoCreateRequest

        payload = TicketAutoCreateRequest(
            free_text="로그인 기능을 추가해주세요",  # No error keywords, but AI analysis mode
            project_id=1,
            use_ai_analysis=True,
        )
        project = _make_mock_project(project_id=1)
        db = _build_mock_db(project)

        with patch("app.api.tickets.asyncio") as mock_asyncio:
            result = await auto_register_ticket(payload, db)
        assert result["status"] == "processing"

    @pytest.mark.asyncio
    async def test_case_insensitive_keyword_check(self):
        """Error keywords should be checked case-insensitively."""
        from app.api.tickets import auto_register_ticket
        from app.api.schemas import TicketAutoCreateRequest

        payload = TicketAutoCreateRequest(
            free_text="error: connection refused at port 5432",
            project_id=1,
            use_ai_analysis=False,
        )
        project = _make_mock_project(project_id=1)
        db = _build_mock_db(project)

        with patch("app.api.tickets.asyncio") as mock_asyncio:
            result = await auto_register_ticket(payload, db)
        assert result["status"] == "processing"

    @pytest.mark.asyncio
    async def test_accepts_exception_keyword(self):
        """free_text containing EXCEPTION should pass."""
        from app.api.tickets import auto_register_ticket
        from app.api.schemas import TicketAutoCreateRequest

        payload = TicketAutoCreateRequest(
            free_text="Unhandled EXCEPTION in request handler",
            project_id=1,
            use_ai_analysis=False,
        )
        project = _make_mock_project(project_id=1)
        db = _build_mock_db(project)

        with patch("app.api.tickets.asyncio") as mock_asyncio:
            result = await auto_register_ticket(payload, db)
        assert result["status"] == "processing"

    @pytest.mark.asyncio
    async def test_accepts_fatal_keyword(self):
        """free_text containing FATAL should pass."""
        from app.api.tickets import auto_register_ticket
        from app.api.schemas import TicketAutoCreateRequest

        payload = TicketAutoCreateRequest(
            free_text="FATAL: database connection failed",
            project_id=1,
            use_ai_analysis=False,
        )
        project = _make_mock_project(project_id=1)
        db = _build_mock_db(project)

        with patch("app.api.tickets.asyncio") as mock_asyncio:
            result = await auto_register_ticket(payload, db)
        assert result["status"] == "processing"

    @pytest.mark.asyncio
    async def test_accepts_failed_keyword(self):
        """free_text containing FAILED should pass."""
        from app.api.tickets import auto_register_ticket
        from app.api.schemas import TicketAutoCreateRequest

        payload = TicketAutoCreateRequest(
            free_text="Build FAILED: missing dependency xyz",
            project_id=1,
            use_ai_analysis=False,
        )
        project = _make_mock_project(project_id=1)
        db = _build_mock_db(project)

        with patch("app.api.tickets.asyncio") as mock_asyncio:
            result = await auto_register_ticket(payload, db)
        assert result["status"] == "processing"


# --- 2. 24-Hour Duplicate Prevention Tests ---

class TestDuplicatePrevention:
    """Duplicate error tickets within 24h for same project should be rejected (409)."""

    @pytest.mark.asyncio
    async def test_returns_409_when_duplicate_within_24h(self):
        """If a ticket with same title pattern exists within 24h, return 409."""
        from app.api.tickets import auto_register_ticket
        from app.api.schemas import TicketAutoCreateRequest

        payload = TicketAutoCreateRequest(
            free_text="ERROR: NullPointerException at line 42\nStack trace follows",
            project_id=1,
            use_ai_analysis=False,
        )
        project = _make_mock_project(project_id=1)

        # Mock DB: first call returns project, second call returns existing ticket count
        db = AsyncMock()
        project_result = MagicMock()
        project_result.scalar_one_or_none.return_value = project

        dup_result = MagicMock()
        dup_result.scalar_one_or_none.return_value = 1  # duplicate exists

        db.execute.side_effect = [project_result, dup_result]

        from fastapi import HTTPException
        with pytest.raises(HTTPException) as exc_info:
            await auto_register_ticket(payload, db)
        assert exc_info.value.status_code == 409
        assert "중복" in exc_info.value.detail or "duplicate" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_allows_ticket_when_no_duplicate(self):
        """If no duplicate within 24h, allow ticket creation."""
        from app.api.tickets import auto_register_ticket
        from app.api.schemas import TicketAutoCreateRequest

        payload = TicketAutoCreateRequest(
            free_text="ERROR: ConnectionTimeout at database service",
            project_id=1,
            use_ai_analysis=False,
        )
        project = _make_mock_project(project_id=1)

        db = AsyncMock()
        project_result = MagicMock()
        project_result.scalar_one_or_none.return_value = project

        dup_result = MagicMock()
        dup_result.scalar_one_or_none.return_value = None  # no duplicate

        db.execute.side_effect = [project_result, dup_result]

        with patch("app.api.tickets.asyncio") as mock_asyncio:
            result = await auto_register_ticket(payload, db)
        assert result["status"] == "processing"

    @pytest.mark.asyncio
    async def test_skips_dedup_when_ai_analysis_enabled(self):
        """When use_ai_analysis=True, skip 24h duplicate check."""
        from app.api.tickets import auto_register_ticket
        from app.api.schemas import TicketAutoCreateRequest

        payload = TicketAutoCreateRequest(
            free_text="로그인 기능 추가해주세요",
            project_id=1,
            use_ai_analysis=True,
        )
        project = _make_mock_project(project_id=1)
        db = _build_mock_db(project)

        # Should not query for duplicates at all
        with patch("app.api.tickets.asyncio") as mock_asyncio:
            result = await auto_register_ticket(payload, db)
        assert result["status"] == "processing"
        # Only one DB call (project validation), no dedup query
        assert db.execute.call_count == 1
