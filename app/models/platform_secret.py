"""Secrets every factory instance must agree on — kept in the factory DB they all share.

See app/services/local_app_db.py: a per-checkout file let main and each worktree generate
their own password for the ONE server-wide MySQL user and flip it on every start.
"""
from sqlalchemy import Column, DateTime, String, Text
from sqlalchemy.sql import func

from app.models.database import Base


class PlatformSecret(Base):
    __tablename__ = "platform_secrets"

    name = Column(String(64), primary_key=True)
    value = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
