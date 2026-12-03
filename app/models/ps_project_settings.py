from datetime import datetime
from sqlalchemy import Column, Integer, String, JSON, DateTime, UniqueConstraint, Index
from zoneinfo import ZoneInfo

from .database import Base

# 환경 구분(배포 사다리와 동일 용어 dev→rc→prod). dev=Stripe sandbox(실결제 불가),
# rc=실결제 검증용(live, 구 'staging'), prod=운영. 모든 secret·config는 (project_id, environment)로 격리.
# 'staging'→'rc' 데이터 마이그레이션은 database._ensure_data_migrations 참고.
PS_ENVIRONMENTS = ("dev", "rc", "prod")


def get_kst_now():
    """Get current time in KST timezone (naive datetime for DB compatibility)"""
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class PsProjectSettings(Base):
    """프로젝트별 결제/인증 설정 루트 (project_settings 모듈).

    dev-factory의 기존 `projects.id`에 1:1로 매핑된다. jang2su-hub의 `branches`
    테이블에 대응하지만, dev-factory는 env마다 project row가 분리되어 있으므로
    branch 개념 없이 project_id를 격리 단위로 사용한다.

    service-direct-call 모델: 여기에는 secret/config만 저장하고, 런타임
    (checkout/sign-in/webhook)은 배포된 서비스가 직접 처리한다.
    """
    __tablename__ = "ps_project_settings"
    __table_args__ = (
        UniqueConstraint("project_id", "environment", name="uniq_ps_settings_project_env"),
        Index("idx_ps_settings_project", "project_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False)
    environment = Column(String(16), nullable=False, default="dev")  # dev / staging / prod
    # 활성화된 OAuth provider 목록 (예: ["google", "line"])
    enabled_auth_providers = Column(JSON, nullable=True)
    # 서비스 도메인 화이트리스트 (예: ["https://www.minnanocare.jp"])
    allowed_origins = Column(JSON, nullable=True)
    # 서비스 측 webhook 수신 URL (Stripe webhook 등록용 참조값)
    webhook_url = Column(String(512), nullable=True)
    status = Column(String(20), default="active")  # active / suspended
    # 배치/cron 엔드포인트 공통 Bearer (자동 생성·배포 시 CRON_SECRET으로 주입). 휴면 cron
    # (billing-reconcile)도 이 값을 공유한다. 컬럼 보강은 database._COLUMN_MIGRATIONS 참조.
    cron_secret = Column(String(64), nullable=True)
    created_time = Column(DateTime, default=get_kst_now)
    updated_time = Column(DateTime, default=get_kst_now, onupdate=get_kst_now)

    def __repr__(self):
        return f"<PsProjectSettings(id={self.id}, project_id={self.project_id})>"
