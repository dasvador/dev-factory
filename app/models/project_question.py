from datetime import datetime
from enum import Enum
from sqlalchemy import Column, Integer, String, Text, DateTime, JSON
from sqlalchemy.orm import relationship
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    """Get current time in KST timezone (naive datetime for SQLite compatibility)"""
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class ProjectQuestionStatus(str, Enum):
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class ProjectQuestion(Base):
    __tablename__ = "project_questions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False)
    question_text = Column(Text, nullable=False)
    answer_text = Column(Text, nullable=True)
    status = Column(String(20), nullable=False, default=ProjectQuestionStatus.PROCESSING.value)
    failure_reason = Column(Text, nullable=True)
    attachments = Column(JSON, nullable=True)  # [{"filename": "img.png", "path": "question_attachments/123/img.png", "size": 12345, "content_type": "image/png"}, ...]
    output_files = Column(JSON, nullable=True)  # AI 생성 다운로드 산출물: [{"filename": "schema.xlsx", "size": 12345, "content_type": "..."}, ...]
    rag_sources = Column(JSON, nullable=True)  # RAG 출처 카드: [{"n": 1, "origin": "...", "score": 0.42, "snippet": "..."}, ...]
    created_time = Column(DateTime, default=get_kst_now)
    updated_time = Column(DateTime, default=get_kst_now, onupdate=get_kst_now)

    project = relationship(
        "Project",
        primaryjoin="ProjectQuestion.project_id == Project.id",
        foreign_keys="[ProjectQuestion.project_id]",
        viewonly=True
    )
