from datetime import datetime
from sqlalchemy import Column, Integer, DateTime
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    """Get current time in KST timezone (naive datetime for DB compatibility)"""
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class ApiCatalogUsageLog(Base):
    """API 카탈로그 사용 이력 - 티켓 실행 시 API 카탈로그 사용 기록"""
    __tablename__ = "api_catalog_usage_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    catalog_id = Column(Integer, nullable=False)  # ApiCatalog.id
    ticket_id = Column(Integer, nullable=False)  # Ticket.id
    project_id = Column(Integer, nullable=True)  # Project.id
    used_at = Column(DateTime, default=get_kst_now)

    def __repr__(self):
        return f"<ApiCatalogUsageLog(catalog_id={self.catalog_id}, ticket_id={self.ticket_id})>"
