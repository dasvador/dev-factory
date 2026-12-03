from datetime import datetime
from sqlalchemy import Column, Integer, String, DateTime, UniqueConstraint, Index
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class PsPaymentAccount(Base):
    """프로젝트별 결제 PG 자격증명 보관.

    Stripe Single Account 모델: FACTORY 단일 account의 키(pk/sk/whsec)를
    프로젝트별로 보관한다. jang2su-hub의 `branch_api_keys` + `payment_accounts`에
    대응. (project_id, provider)당 1 row.
    """
    __tablename__ = "ps_payment_accounts"
    __table_args__ = (
        UniqueConstraint("project_id", "environment", "provider", name="uniq_ps_payment_project_env_provider"),
        Index("idx_ps_payment_project_env", "project_id", "environment"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False)
    environment = Column(String(16), nullable=False, default="dev")  # dev / staging / prod
    provider = Column(String(20), nullable=False, default="stripe")  # stripe / toss / ...
    publishable_key = Column(String(255), nullable=True)   # pk_live / pk_test
    secret_key = Column(String(255), nullable=True)        # sk_live / sk_test
    webhook_secret = Column(String(255), nullable=True)    # whsec_...
    account_id = Column(String(255), nullable=True)        # acct_... (single-account에선 보통 미사용)
    status = Column(String(20), default="active")          # active / suspended
    created_time = Column(DateTime, default=get_kst_now)
    updated_time = Column(DateTime, default=get_kst_now, onupdate=get_kst_now)

    def __repr__(self):
        return f"<PsPaymentAccount(id={self.id}, project_id={self.project_id}, provider={self.provider})>"
