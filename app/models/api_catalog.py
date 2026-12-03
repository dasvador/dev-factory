from datetime import datetime
from sqlalchemy import Column, Integer, String, Boolean, DateTime, Text
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    """Get current time in KST timezone (naive datetime for DB compatibility)"""
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class ApiCatalog(Base):
    """API 카탈로그 - 외부 연동 서비스 API 관리"""
    __tablename__ = "api_catalogs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    service_name = Column(String(255), nullable=False)  # 서비스명 (예: OpenAI, Stripe, Slack)
    description = Column(Text, nullable=True)  # 서비스 설명
    base_url = Column(String(512), nullable=True)  # API Base URL
    api_key = Column(String(1024), nullable=True)  # 카탈로그 공통 API 키
    client_id = Column(String(1024), nullable=True)  # OAuth client_id
    client_secret = Column(String(1024), nullable=True)  # OAuth client_secret
    auth_type = Column(String(50), nullable=True)  # 인증 방식 (bearer, api_key, basic, custom, oauth)
    docs_url = Column(String(512), nullable=True)  # API 문서 URL
    headers_template = Column(Text, nullable=True)  # 요청 헤더 템플릿 (JSON string)
    is_active = Column(Boolean, default=True)
    created_time = Column(DateTime, default=get_kst_now)
    updated_time = Column(DateTime, default=get_kst_now, onupdate=get_kst_now)

    def __repr__(self):
        return f"<ApiCatalog(id={self.id}, service_name={self.service_name})>"

    @property
    def has_api_key(self):
        """카탈로그에 공통 API 키가 등록되어 있는지 여부"""
        return bool(self.api_key and self.api_key.strip())

    @property
    def has_oauth_credentials(self):
        """OAuth client_id와 client_secret이 모두 등록되어 있는지 여부"""
        return bool(
            self.client_id and self.client_id.strip()
            and self.client_secret and self.client_secret.strip()
        )

    @property
    def has_credentials(self):
        """인증 정보가 등록되어 있는지 여부 (API 키 또는 OAuth)"""
        if self.auth_type == "oauth":
            return self.has_oauth_credentials
        return self.has_api_key

    @property
    def usage_count(self):
        """사용 횟수 (관계 기반 - 별도 쿼리로 채움)"""
        return getattr(self, '_usage_count', 0)

    @usage_count.setter
    def usage_count(self, value):
        self._usage_count = value
