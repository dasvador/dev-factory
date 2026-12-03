from datetime import datetime
from sqlalchemy import Column, Integer, String, JSON, DateTime, Index
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class PsAuditLog(Base):
    """project_settings 운영 변경 감사 로그.

    jang2su-hub의 `audit_logs`에 대응. 결제/인증 secret 변경 등 민감 작업의
    변경 이력을 남긴다. payload에는 민감값(secret 평문)을 저장하지 않는다.
    """
    __tablename__ = "ps_audit_logs"
    __table_args__ = (
        Index("idx_ps_audit_project_time", "project_id", "created_time"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=True)
    environment = Column(String(16), nullable=True)   # dev / staging / prod (해당 시)
    event_type = Column(String(64), nullable=False)   # 예: payment_account.updated
    actor = Column(String(255), nullable=True)
    payload = Column(JSON, nullable=True)              # 민감값 제외한 변경 메타
    ip = Column(String(45), nullable=True)
    created_time = Column(DateTime, default=get_kst_now)

    def __repr__(self):
        return f"<PsAuditLog(id={self.id}, project_id={self.project_id}, event={self.event_type})>"
