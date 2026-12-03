from datetime import datetime
from sqlalchemy import Column, Integer, String, Text, DateTime
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class DesignGeneration(Base):
    __tablename__ = "design_generations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    spec_generation_id = Column(Integer, nullable=True)
    project_id = Column(Integer, nullable=True)
    spec_content = Column(Text, nullable=False)
    design_prompt = Column(Text, nullable=True)
    status = Column(String(20), nullable=False, default="pending")  # pending, generating, completed, failed
    design_count = Column(Integer, default=0)
    output_dir = Column(String(512), nullable=True)
    failure_reason = Column(Text, nullable=True)
    created_time = Column(DateTime, default=get_kst_now)
    updated_time = Column(DateTime, default=get_kst_now, onupdate=get_kst_now)

    def __repr__(self):
        return f"<DesignGeneration(id={self.id}, status={self.status})>"
