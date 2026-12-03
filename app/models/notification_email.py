"""
NotificationEmail Model

Stores email addresses for ticket failure notifications.
"""

from datetime import datetime
from sqlalchemy import Column, Integer, String, Boolean, DateTime
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    """Get current time in KST timezone (naive datetime for DB compatibility)"""
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class NotificationEmail(Base):
    """Notification email model for ticket failure alerts"""
    __tablename__ = "notification_emails"

    id = Column(Integer, primary_key=True, autoincrement=True)
    email = Column(String(255), unique=True, nullable=False)
    is_active = Column(Boolean, nullable=False, default=True)
    created_time = Column(DateTime, default=get_kst_now)
