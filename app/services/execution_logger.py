"""Execution logger - writes execution logs to file instead of database."""
import json
import logging
from typing import Optional
from enum import Enum


class LogType(str, Enum):
    """Log type enum for compatibility."""
    TICKET = "TICKET"
    SYSTEM = "SYSTEM"


class LogLevel(str, Enum):
    """Log level enum for compatibility."""
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"


# Get logger for execution events
logger = logging.getLogger("execution")


class ExecutionLogger:
    """Service for logging execution details to file."""

    async def log(
        self,
        log_type: LogType,
        level: LogLevel,
        message: str,
        ticket_id: Optional[int] = None,
        details: Optional[dict] = None
    ):
        """Write a log entry to file."""
        try:
            # Build log message
            prefix = f"[{log_type.value}]"
            if ticket_id is not None:
                prefix += f"[Ticket#{ticket_id}]"

            log_message = f"{prefix} {message}"
            if details:
                log_message += f" | Details: {json.dumps(details, ensure_ascii=False)}"

            # Log with appropriate level
            if level == LogLevel.DEBUG:
                logger.debug(log_message)
            elif level == LogLevel.INFO:
                logger.info(log_message)
            elif level == LogLevel.WARNING:
                logger.warning(log_message)
            elif level == LogLevel.ERROR:
                logger.error(log_message)
            else:
                logger.info(log_message)
        except Exception as e:
            logger.error(f"Failed to write execution log: {e}")

    async def log_ticket_info(self, ticket_id: int, message: str, details: Optional[dict] = None):
        """Log info level message for ticket processing."""
        await self.log(LogType.TICKET, LogLevel.INFO, message, ticket_id=ticket_id, details=details)

    async def log_ticket_error(self, ticket_id: int, message: str, details: Optional[dict] = None):
        """Log error level message for ticket processing."""
        await self.log(LogType.TICKET, LogLevel.ERROR, message, ticket_id=ticket_id, details=details)

    async def log_ticket_warning(self, ticket_id: int, message: str, details: Optional[dict] = None):
        """Log warning level message for ticket processing."""
        await self.log(LogType.TICKET, LogLevel.WARNING, message, ticket_id=ticket_id, details=details)

    async def log_system_info(self, message: str, details: Optional[dict] = None):
        """Log system level info message."""
        await self.log(LogType.SYSTEM, LogLevel.INFO, message, details=details)

    async def log_system_error(self, message: str, details: Optional[dict] = None):
        """Log system level error message."""
        await self.log(LogType.SYSTEM, LogLevel.ERROR, message, details=details)

    async def log_system_warning(self, message: str, details: Optional[dict] = None):
        """Log system level warning message."""
        await self.log(LogType.SYSTEM, LogLevel.WARNING, message, details=details)


execution_logger = ExecutionLogger()
