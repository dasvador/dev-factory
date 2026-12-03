"""
AdminUser Model

Stores factory admin users identified by their Google account.
Minimal scope: Google's stable unique id (`sub`) + email.
Rows are upserted on a successful Google login (see app/api/auth.py).
"""

from datetime import datetime
from sqlalchemy import Column, Integer, String, DateTime
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    """Get current time in KST timezone (naive datetime for DB compatibility)"""
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class AdminUser(Base):
    """Factory admin user (one row per Google account that has logged in)."""
    __tablename__ = "admin_users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    # Google's stable unique account id (the OIDC `sub` claim).
    google_sub = Column(String(255), unique=True, nullable=False)
    email = Column(String(255), nullable=False)
    created_time = Column(DateTime, default=get_kst_now)
