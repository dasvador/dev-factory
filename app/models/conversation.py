"""
Conversation Model

A multi-turn AI chat thread, owned by one Google account (`google_sub`).
Messages live in `conversation_messages` (see conversation_message.py).
"""

from datetime import datetime
from sqlalchemy import Column, Integer, String, Text, DateTime, Index
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    """Get current time in KST timezone (naive datetime for DB compatibility)"""
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class Conversation(Base):
    """One chat thread, private to its owner (google_sub)."""
    __tablename__ = "conversations"
    __table_args__ = (
        Index("idx_conversations_owner", "google_sub", "updated_time"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    # Owner — stable Google account id (OIDC `sub`). Conversations are filtered by this.
    google_sub = Column(String(255), nullable=False)
    # Project this chat is scoped to (for context + ticket creation). Nullable = no project.
    project_id = Column(Integer, nullable=True)
    title = Column(String(255), nullable=True)
    # Rolling summary of turns that have scrolled out of the verbatim window
    # (short-term memory). `summarized_upto_id` = max message id folded in.
    summary = Column(Text, nullable=True)
    summarized_upto_id = Column(Integer, nullable=False, default=0)
    created_time = Column(DateTime, default=get_kst_now)
    updated_time = Column(DateTime, default=get_kst_now, onupdate=get_kst_now)
