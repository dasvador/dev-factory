from datetime import datetime
from sqlalchemy import Column, Integer, String, Text, DateTime
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class SpecGeneration(Base):
    __tablename__ = "spec_generations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=True)
    idea_text = Column(Text, nullable=False)
    service_name = Column(String(255), nullable=True)
    spec_summary = Column(Text, nullable=True)
    dev_summary = Column(Text, nullable=True)
    review_summary = Column(Text, nullable=True)
    output_dir = Column(String(512), nullable=True)
    status = Column(String(20), nullable=False, default="pending")  # pending, generating, completed, failed
    failure_reason = Column(Text, nullable=True)
    created_time = Column(DateTime, default=get_kst_now)
    updated_time = Column(DateTime, default=get_kst_now, onupdate=get_kst_now)

    def __repr__(self):
        return f"<SpecGeneration(id={self.id}, status={self.status})>"
