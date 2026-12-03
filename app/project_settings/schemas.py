"""project_settings Pydantic 스키마.

응답에서 secret(secret_key/webhook_secret/client_secret)은 절대 평문으로 내보내지
않는다. 대신 `has_*` 플래그와 마스킹된 미리보기만 제공한다.
"""
from datetime import datetime
from typing import List, Optional

from fastapi import HTTPException
from pydantic import BaseModel

from app.models.ps_project_settings import PS_ENVIRONMENTS
from app.models.ps_batch_jobs import BATCH_ENVIRONMENTS


def validate_env(env: str) -> str:
    """환경 값 검증. 허용: dev / rc / prod (구 'staging'→'rc')."""
    if env not in PS_ENVIRONMENTS:
        raise HTTPException(
            status_code=400,
            detail=f"invalid environment '{env}' (allowed: {', '.join(PS_ENVIRONMENTS)})",
        )
    return env


def validate_batch_env(env: str) -> str:
    """배치 환경 값 검증. 허용: dev / prod. rc는 prod DB 공유로 배치 승격 대상에서 제외."""
    if env not in BATCH_ENVIRONMENTS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"invalid batch environment '{env}' "
                f"(allowed: {', '.join(BATCH_ENVIRONMENTS)}; rc는 prod DB 공유로 배치 제외)"
            ),
        )
    return env


def mask_secret(value: Optional[str]) -> Optional[str]:
    """secret을 마스킹한다. 마지막 4자만 노출 (예: '••••••6789'). 값이 없으면 None."""
    if not value:
        return None
    tail = value[-4:] if len(value) >= 4 else value
    return f"••••{tail}"


# ---------------------------------------------------------------------------
# Overview (ps_project_settings)
# ---------------------------------------------------------------------------
class ProjectSettingsUpdate(BaseModel):
    enabled_auth_providers: Optional[List[str]] = None
    allowed_origins: Optional[List[str]] = None
    webhook_url: Optional[str] = None
    status: Optional[str] = None


class ProjectSettingsResponse(BaseModel):
    project_id: int
    environment: str
    enabled_auth_providers: List[str] = []
    allowed_origins: List[str] = []
    webhook_url: Optional[str] = None
    status: str = "active"
    created_time: Optional[datetime] = None
    updated_time: Optional[datetime] = None


# ---------------------------------------------------------------------------
# 결제 (ps_payment_accounts)
# ---------------------------------------------------------------------------
class PaymentAccountUpdate(BaseModel):
    provider: str = "stripe"
    publishable_key: Optional[str] = None
    secret_key: Optional[str] = None
    webhook_secret: Optional[str] = None
    account_id: Optional[str] = None
    status: Optional[str] = None


class PaymentAccountResponse(BaseModel):
    project_id: int
    environment: str
    provider: str
    publishable_key: Optional[str] = None  # publishable은 비밀이 아니므로 평문 노출
    secret_key_masked: Optional[str] = None
    webhook_secret_masked: Optional[str] = None
    has_secret_key: bool = False
    has_webhook_secret: bool = False
    account_id: Optional[str] = None
    status: str = "active"
    updated_time: Optional[datetime] = None


# ---------------------------------------------------------------------------
# 메일 (ps_mail_accounts)
# ---------------------------------------------------------------------------
class MailAccountUpdate(BaseModel):
    provider: str = "smtp"
    smtp_host: Optional[str] = None
    smtp_port: Optional[int] = None
    smtp_user: Optional[str] = None
    smtp_pass: Optional[str] = None   # secret — 비우면 기존 값 유지
    smtp_from: Optional[str] = None
    resend_api_key: Optional[str] = None  # secret — 캠페인(Broadcasts)용, 비우면 기존 값 유지
    campaign_from: Optional[str] = None   # 캠페인 발신 주소(비밀 아님, 빈 문자열 = 클리어)
    # CRM 안내메일 고정 푸터 (비밀 아님, 빈 문자열 = 클리어). 선택 입력이고 기본값이 없다.
    campaign_sender_address: Optional[str] = None    # 발신 사업자 주소(특정상거래법 표기)
    campaign_inquiry_contact: Optional[str] = None   # 문의 접수처(메일 주소 또는 URL)
    status: Optional[str] = None


class MailAccountResponse(BaseModel):
    project_id: int
    environment: str
    provider: str
    smtp_host: Optional[str] = None   # host/user/from은 비밀이 아니므로 평문 노출
    smtp_port: Optional[int] = None
    smtp_user: Optional[str] = None
    smtp_from: Optional[str] = None
    smtp_pass_masked: Optional[str] = None
    has_smtp_pass: bool = False
    resend_api_key_masked: Optional[str] = None
    has_resend_api_key: bool = False
    campaign_from: Optional[str] = None
    campaign_sender_address: Optional[str] = None
    campaign_inquiry_contact: Optional[str] = None
    status: str = "active"
    updated_time: Optional[datetime] = None


# ---------------------------------------------------------------------------
# 스토리지 (ps_storage_accounts) — S3 오브젝트 스토리지
# ---------------------------------------------------------------------------
class StorageAccountUpdate(BaseModel):
    """운영값 부분 수정. 버킷/키는 프로비저닝으로만 생성되므로 여기선 못 바꾼다 —
    prefix(버킷 내 공통 접두사)와 status만 조정."""
    prefix: Optional[str] = None
    status: Optional[str] = None


class StorageAccountResponse(BaseModel):
    project_id: int
    environment: str
    purpose: str = "uploads"
    provider: str = "s3"
    bucket: Optional[str] = None
    region: str = "ap-northeast-1"
    prefix: str = ""
    iam_user: Optional[str] = None
    access_key_masked: Optional[str] = None  # access key id는 비밀이 아니나 일관성 위해 마스킹
    has_credentials: bool = False
    status: str = "none"        # none/provisioning/active/error
    last_error: Optional[str] = None
    shared_from_prod: bool = False  # 요청 env=rc → prod 버킷 공유임을 UI에 알림
    updated_time: Optional[datetime] = None


# ---------------------------------------------------------------------------
# 인증 (ps_oauth_clients)
# ---------------------------------------------------------------------------
class OauthClientUpsert(BaseModel):
    provider: str  # google / line / kakao
    # 신규 등록 시 둘 다 필수. 기존 등록 회전 시 비우면 기존 값 유지.
    client_id: Optional[str] = None
    client_secret: Optional[str] = None


class OauthClientResponse(BaseModel):
    id: int
    project_id: int
    environment: str
    provider: str
    client_id: str
    client_secret_masked: Optional[str] = None
    updated_time: Optional[datetime] = None


# ---------------------------------------------------------------------------
# 상품 (ps_products)
# ---------------------------------------------------------------------------
class ProductImport(BaseModel):
    price_id: str  # Stripe price를 이 프로젝트에 연결
    plan_key: Optional[str] = None  # 구독 등급 식별자 (basic / pro ...)
    level: Optional[int] = None     # 접근 등급 (무료=0, 높을수록 상위). 미지정 시 1


class ProductPlanUpdate(BaseModel):
    """연결된 상품의 등급(tier) 태깅 수정."""
    plan_key: Optional[str] = None
    level: Optional[int] = None


class ProductResponse(BaseModel):
    id: int
    project_id: int
    environment: str
    name: str
    amount: Optional[int] = None
    currency: str
    billing_interval: str
    plan_key: Optional[str] = None
    level: int = 1
    stripe_product_id: Optional[str] = None
    stripe_price_id: Optional[str] = None
    status: str
    created_time: Optional[datetime] = None


# ---------------------------------------------------------------------------
# 배치 잡 (ps_batch_jobs)
# ---------------------------------------------------------------------------
class BatchJobUpsert(BaseModel):
    """운영값(UI 편집) 부분 업데이트. 정책값(보관/grace/로그일수)은 배포 env라 여기 없음."""
    schedule_expr: Optional[str] = None
    batch_size: Optional[int] = None
    max_delete: Optional[int] = None
    enabled: Optional[bool] = None


class BatchRunReport(BaseModel):
    """외부 실행자(P2: EventBridge→Lambda)가 prod 실행 결과를 팩토리에 보고하는 페이로드.
    Lambda가 prod 앱 `/api/cron/{job}` 호출 결과를 그대로 전달 → ps_batch_runs 기록(통합 이력).
    인증은 헤더 `Authorization: Bearer {CRON_SECRET}` (프로젝트×환경 시크릿)."""
    trigger: str = "schedule"
    dry_run: bool = False
    http_status: int = 200
    result: Optional[dict] = None
    error: Optional[str] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    duration_ms: Optional[int] = None


class BatchRunResponse(BaseModel):
    id: int
    project_id: int
    environment: str
    job: str
    trigger: str
    dry_run: bool = False
    status: str
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    duration_ms: Optional[int] = None
    result: Optional[dict] = None
    error: Optional[str] = None
    created_time: Optional[datetime] = None


class BatchJobResponse(BaseModel):
    id: int
    project_id: int
    environment: str
    job: str
    description: Optional[str] = None
    destructive: bool = False
    enabled: bool = False
    schedule_expr: Optional[str] = None
    suggested_cron: Optional[str] = None
    timezone: str = "Asia/Tokyo"
    batch_size: int = 100
    max_delete: int = 1000
    status: str = "detected"
    endpoint_health: str = "unknown"
    dev_verified_at: Optional[datetime] = None
    prod_promoted_at: Optional[datetime] = None
    schedule_name: Optional[str] = None
    last_run_at: Optional[datetime] = None
    last_result: Optional[dict] = None
    created_time: Optional[datetime] = None
    updated_time: Optional[datetime] = None


# ---------------------------------------------------------------------------
# 감사 로그 (ps_audit_logs)
# ---------------------------------------------------------------------------
class AuditLogResponse(BaseModel):
    id: int
    project_id: Optional[int] = None
    environment: Optional[str] = None
    event_type: str
    actor: Optional[str] = None
    payload: Optional[dict] = None
    ip: Optional[str] = None
    created_time: Optional[datetime] = None
