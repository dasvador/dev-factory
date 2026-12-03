"""
Tests for EmailNotificationService - SMTP failure logging behavior.
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.email_notification_service import (
    EmailNotificationService,
    SMTP_HOST,
    SMTP_PORT,
)


@pytest.fixture
def service():
    return EmailNotificationService()


@pytest.fixture
def mock_ticket():
    ticket = MagicMock()
    ticket.id = 42
    ticket.title = "Test ticket"
    ticket.failure_reason = "Some error"
    ticket.project = MagicMock()
    ticket.project.name = "TestProject"
    return ticket


@pytest.mark.asyncio
async def test_smtp_failure_logs_host_and_port(service, mock_ticket, caplog):
    """Regression: SMTP failure log must include host and port, never password."""
    with patch.object(service, "_get_active_emails", new_callable=AsyncMock, return_value=["test@example.com"]):
        with patch("app.services.email_notification_service.aiosmtplib.send", side_effect=Exception("Connection refused")):
            with caplog.at_level(logging.WARNING):
                await service.send_failure_notification(mock_ticket)

    warning_records = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warning_records) == 1
    message = warning_records[0].message
    assert SMTP_HOST in message
    assert str(SMTP_PORT) in message
    assert "Connection refused" in message
    # Ensure password never appears in log
    assert "password" not in message.lower()
    assert "qwwd" not in message
    assert "nyln" not in message


@pytest.mark.asyncio
async def test_smtp_failure_uses_warning_not_error(service, mock_ticket, caplog):
    """SMTP failure is an infrastructure issue — must use logger.warning, not logger.error."""
    with patch.object(service, "_get_active_emails", new_callable=AsyncMock, return_value=["test@example.com"]):
        with patch("app.services.email_notification_service.aiosmtplib.send", side_effect=Exception("Timeout")):
            with caplog.at_level(logging.DEBUG):
                await service.send_failure_notification(mock_ticket)

    error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(error_records) == 0, "SMTP failure should use logger.warning, not logger.error"

    warning_records = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warning_records) == 1
