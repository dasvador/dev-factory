from datetime import datetime
from sqlalchemy import Column, Integer, String, DateTime, UniqueConstraint, Index
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class PsMailAccount(Base):
    """프로젝트별 메일 자격증명 보관 — 같은 Resend 계정의 **두 경로**가 한 row에 산다.

    ① **트랜잭션(SMTP)** — 이메일/비번 인증(가이드 §11)의 인증·비번재설정 메일.
       Resend는 SMTP 호환(`smtp.resend.com:465`, user=`resend`, pass=API키)이라
       provider-agnostic SMTP 한 가지로 충분하다. → SMTP_HOST/PORT/SECURE/USER/PASS/FROM.
    ② **캠페인(REST API)** — Broadcasts/Audiences. SMTP로는 불가능하고 `api.resend.com`을
       직접 호출해야 하며, 키도 **Full access**여야 한다(Sending access로는 연락처·세그먼트·
       브로드캐스트를 만들 수 없다 — 실측 `401 restricted_api_key`). → RESEND_API_KEY.

    ⚠️ 두 경로는 Resend에서 **쿼터가 완전히 별개**다(트랜잭션 3,000통/월·100통/일 vs
    마케팅 연락처 1,000명·발송 무제한). 그래서 한쪽만 쓰는 앱이 정상이다 — 어드민(#71)은
    ②만, 부모 앱(#70)은 ①만 쓴다. `build_deploy_env_vars()`의 두 주입이 서로 독립인
    이유가 이것이다: smtp_host를 게이트로 쓰면 ②만 쓰는 앱이 키를 못 받는다.

    (project_id, environment, provider)당 1 row. OAuth/결제(`ps_oauth_client`/
    `ps_payment_account`)와 동일하게 프로젝트별·환경별로 격리한다.
    """
    __tablename__ = "ps_mail_accounts"
    __table_args__ = (
        UniqueConstraint("project_id", "environment", "provider", name="uniq_ps_mail_project_env_provider"),
        Index("idx_ps_mail_project_env", "project_id", "environment"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False)
    environment = Column(String(16), nullable=False, default="dev")  # dev / staging / prod
    provider = Column(String(20), nullable=False, default="smtp")    # smtp (Resend·SES·기타 SMTP)
    smtp_host = Column(String(255), nullable=True)   # 예: smtp.resend.com
    smtp_port = Column(Integer, nullable=True)       # 465(implicit TLS) / 587(STARTTLS)
    smtp_user = Column(String(255), nullable=True)   # Resend는 고정값 'resend'
    smtp_pass = Column(String(512), nullable=True)   # secret (Resend API 키)
    smtp_from = Column(String(255), nullable=True)   # 발신 주소 (인증 도메인이어야 함)
    # 캠페인(Broadcasts) REST API 키. secret. SMTP 키와 다른 값일 수 있고 권한 요구도
    # 다르다(Full access). 비어 있으면 그 앱은 캠페인 기능만 off 된다.
    resend_api_key = Column(String(512), nullable=True)
    # 캠페인 발신 주소. 비어 있으면 `smtp_from` 으로 폴백한다 — 대개 같은 주소이므로
    # 두 번 적게 하지 않는다. ⚠️ 컬럼을 따로 두는 이유는 **캠페인만 쓰는 앱**(어드민 #71)이
    # 있기 때문이다. 그런 앱은 smtp_host 가 비어 있어서 SMTP 카드를 채울 이유가 없는데,
    # 발신 주소만 거기 있으면 「캠페인을 쓰려고 SMTP 를 채운다」는 앞뒤 안 맞는 절차가 된다.
    campaign_from = Column(String(255), nullable=True)
    # CRM 안내메일의 **고정 푸터** 두 값. 앱(`crmTemplate.ts::resolveCrmFooterConfig`)이
    # `CRM_SENDER_ADDRESS`/`CRM_INQUIRY_CONTACT` env 로 읽고, 미설정이어도 행은 남긴다
    # (운영자가 화면에서 미설정을 알아채야 하고 수신거부 링크는 어떤 경우에도 빠지면 안 된다).
    # ⚠️ 둘 다 **선택 입력이고 기본값을 지어내지 않는다** — 사업자 주소는 특정상거래법 표기라
    # **틀린 값이 빈 값보다 나쁘다**. 무엇을 넣을지는 사업 판단이므로 사람이 정한다.
    campaign_sender_address = Column(String(255), nullable=True)   # 발신 사업자 주소(법적 표기)
    campaign_inquiry_contact = Column(String(255), nullable=True)  # 문의 접수처(메일 주소 또는 URL)
    status = Column(String(20), default="active")    # active / suspended
    created_time = Column(DateTime, default=get_kst_now)
    updated_time = Column(DateTime, default=get_kst_now, onupdate=get_kst_now)

    def __repr__(self):
        return f"<PsMailAccount(id={self.id}, project_id={self.project_id}, provider={self.provider})>"
