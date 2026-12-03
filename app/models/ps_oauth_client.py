from datetime import datetime
from sqlalchemy import Column, Integer, String, DateTime, UniqueConstraint, Index
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class PsOauthClient(Base):
    """프로젝트별 OAuth provider 자격증명 (Google client_id/secret, LINE channel_id/secret, Kakao REST API 키/client_secret).

    jang2su-hub의 `oauth_clients`에 대응. (project_id, provider)당 1 row.
    service-direct-call 모델이라 OAuth callback URL은 서비스 도메인이며,
    여기서는 client 자격증명만 보관한다.
    """
    __tablename__ = "ps_oauth_clients"
    __table_args__ = (
        UniqueConstraint("project_id", "environment", "provider", name="uniq_ps_oauth_project_env_provider"),
        Index("idx_ps_oauth_project_env", "project_id", "environment"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False)
    environment = Column(String(16), nullable=False, default="dev")  # dev / staging / prod
    provider = Column(String(20), nullable=False)  # google / line / kakao
    client_id = Column(String(255), nullable=False)
    client_secret = Column(String(512), nullable=False)
    created_time = Column(DateTime, default=get_kst_now)
    updated_time = Column(DateTime, default=get_kst_now, onupdate=get_kst_now)

    def __repr__(self):
        return f"<PsOauthClient(id={self.id}, project_id={self.project_id}, provider={self.provider})>"
