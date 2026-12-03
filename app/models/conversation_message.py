"""
ConversationMessage Model

One message in a Conversation. role = 'user' | 'assistant'.
`attachments` mirrors the question feature's format (list of file dicts).
`tool_event` records server-side actions taken during the turn (e.g. a ticket
created from the conversation): {"ticket_id": N, "title": "..."}.
"""

from datetime import datetime
from sqlalchemy import Column, Integer, String, Text, DateTime, JSON, Index
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    """Get current time in KST timezone (naive datetime for DB compatibility)"""
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class ConversationMessage(Base):
    """A single user or assistant turn within a Conversation."""
    __tablename__ = "conversation_messages"
    __table_args__ = (
        Index("idx_conv_messages_conv", "conversation_id", "id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    conversation_id = Column(Integer, nullable=False)
    role = Column(String(16), nullable=False)  # "user" | "assistant"
    content = Column(Text, nullable=True)
    attachments = Column(JSON, nullable=True)   # [{filename, path, size, content_type}, ...]
    tool_event = Column(JSON, nullable=True)    # {"ticket_id": N, "title": "..."} or null
    rag_sources = Column(JSON, nullable=True)   # RAG 출처 카드: [{"n": 1, "origin": "...", "score": 0.42, "snippet": "..."}, ...]
    output_files = Column(JSON, nullable=True)  # code_mode 턴에서 Claude가 만든 다운로드 산출물: [{filename, display, size, content_type}, ...]
    created_time = Column(DateTime, default=get_kst_now)
