from datetime import datetime
from sqlalchemy import Column, Integer, String, DateTime, UniqueConstraint
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    """Get current time in KST timezone (naive datetime for DB compatibility)"""
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class ProjectApiKey(Base):
    """프로젝트별 API 키 관리 - 프로젝트마다 다른 API 키 사용 가능"""
    __tablename__ = "project_api_keys"
    __table_args__ = (
        UniqueConstraint('project_id', 'api_catalog_id', name='uq_project_catalog'),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False)
    api_catalog_id = Column(Integer, nullable=False)
    api_key = Column(String(1024), nullable=True)  # 프로젝트 전용 API 키
    client_id = Column(String(1024), nullable=True)  # 프로젝트 전용 OAuth client_id
    client_secret = Column(String(1024), nullable=True)  # 프로젝트 전용 OAuth client_secret
    created_time = Column(DateTime, default=get_kst_now)
    updated_time = Column(DateTime, default=get_kst_now, onupdate=get_kst_now)

    def __repr__(self):
        return f"<ProjectApiKey(project_id={self.project_id}, catalog_id={self.api_catalog_id})>"
