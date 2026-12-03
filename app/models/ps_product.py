from datetime import datetime
from sqlalchemy import Column, Integer, BigInteger, String, DateTime, Index
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class PsProduct(Base):
    """프로젝트별 Stripe Product/Price.

    dev-factory UI에서 Stripe API(`stripe.Product.create`, `stripe.Price.create`)로
    생성한 결과를 보관한다. minnanocare 월구독(¥1,500) 같은 구독 상품은
    billing_interval='month'로 표현. Single Account 모델이라 서비스 구분은
    Product 기준.
    """
    __tablename__ = "ps_products"
    __table_args__ = (
        Index("idx_ps_product_project_env", "project_id", "environment"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False)
    environment = Column(String(16), nullable=False, default="dev")  # dev / staging / prod
    stripe_product_id = Column(String(255), nullable=True)
    stripe_price_id = Column(String(255), nullable=True)
    name = Column(String(255), nullable=False)
    amount = Column(BigInteger, nullable=True)             # 최소 화폐 단위 (JPY는 정수)
    currency = Column(String(3), default="jpy")
    billing_interval = Column(String(20), default="one_time")  # one_time / month / year
    # 구독 등급(tier). plan_key=식별자(basic/pro...), level=접근 등급(무료=0, 높을수록 상위).
    # 같은 tier의 월/연 가격은 같은 level을 갖는다. STRIPE_PLANS env로 주입돼 앱이 접근판정에 사용.
    plan_key = Column(String(40), nullable=True)
    level = Column(Integer, nullable=False, default=1)
    status = Column(String(20), default="active")          # active / archived
    created_time = Column(DateTime, default=get_kst_now)
    updated_time = Column(DateTime, default=get_kst_now, onupdate=get_kst_now)

    def __repr__(self):
        return f"<PsProduct(id={self.id}, project_id={self.project_id}, name={self.name})>"
