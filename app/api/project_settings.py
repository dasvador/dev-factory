"""project_settings API 라우터.

결제(Stripe)/인증(OAuth) secret·config 관리 엔드포인트. service-direct-call 모델이라
런타임(checkout/sign-in/webhook) endpoint는 여기에 없다 — secret/config CRUD만 담당.

모든 secret·config는 (project_id, environment)로 격리된다. 환경은 각 엔드포인트의
`env` query 파라미터(dev/rc/prod, 기본 dev)로 지정한다.
secret 계열 값은 응답에서 항상 마스킹된다.
"""
import hmac
import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import get_db, Project
from app.models.ps_project_settings import get_kst_now
from app.project_settings import project_settings_service as svc
from app.services.batch_scheduler_service import batch_scheduler_service
from app.services.batch_promote_service import batch_promote_service
from app.project_settings.schemas import (
    ProjectSettingsUpdate, ProjectSettingsResponse,
    PaymentAccountUpdate, PaymentAccountResponse,
    OauthClientUpsert, OauthClientResponse,
    MailAccountUpdate, MailAccountResponse,
    StorageAccountUpdate, StorageAccountResponse,
    ProductResponse,
    BatchJobUpsert, BatchJobResponse, BatchRunResponse, BatchRunReport,
    AuditLogResponse, mask_secret, validate_env, validate_batch_env,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/project-settings", tags=["project-settings"])

# 모든 엔드포인트 공통 환경 파라미터
EnvQuery = Query("dev", description="환경: dev / rc / prod")


async def _ensure_project(db: AsyncSession, project_id: int) -> Project:
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if project is None:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    return project


# --------------------------------------------------------------------------
# Overview
# --------------------------------------------------------------------------
@router.get("/{project_id}", response_model=ProjectSettingsResponse)
async def get_settings(
    project_id: int, env: str = EnvQuery, db: AsyncSession = Depends(get_db)
):
    validate_env(env)
    await _ensure_project(db, project_id)
    s = await svc.get_or_create_settings(db, project_id, env)
    return _settings_response(s)


@router.put("/{project_id}", response_model=ProjectSettingsResponse)
async def update_settings(
    project_id: int, data: ProjectSettingsUpdate,
    env: str = EnvQuery, db: AsyncSession = Depends(get_db),
):
    validate_env(env)
    await _ensure_project(db, project_id)
    s = await svc.update_settings(db, project_id, env, data)
    return _settings_response(s)


def _settings_response(s) -> ProjectSettingsResponse:
    return ProjectSettingsResponse(
        project_id=s.project_id,
        environment=s.environment,
        enabled_auth_providers=s.enabled_auth_providers or [],
        allowed_origins=s.allowed_origins or [],
        webhook_url=s.webhook_url,
        status=s.status,
        created_time=s.created_time,
        updated_time=s.updated_time,
    )


# --------------------------------------------------------------------------
# 결제
# --------------------------------------------------------------------------
@router.get("/{project_id}/payment", response_model=Optional[PaymentAccountResponse])
async def get_payment(
    project_id: int, env: str = EnvQuery, provider: str = "stripe",
    db: AsyncSession = Depends(get_db),
):
    validate_env(env)
    await _ensure_project(db, project_id)
    a = await svc.get_payment_account(db, project_id, env, provider)
    return _payment_response(a) if a else None


@router.put("/{project_id}/payment", response_model=PaymentAccountResponse)
async def update_payment(
    project_id: int, data: PaymentAccountUpdate,
    env: str = EnvQuery, db: AsyncSession = Depends(get_db),
):
    validate_env(env)
    await _ensure_project(db, project_id)
    a = await svc.upsert_payment_account(db, project_id, env, data)
    return _payment_response(a)


def _payment_response(a) -> PaymentAccountResponse:
    return PaymentAccountResponse(
        project_id=a.project_id,
        environment=a.environment,
        provider=a.provider,
        publishable_key=a.publishable_key,
        secret_key_masked=mask_secret(a.secret_key),
        webhook_secret_masked=mask_secret(a.webhook_secret),
        has_secret_key=bool(a.secret_key),
        has_webhook_secret=bool(a.webhook_secret),
        account_id=a.account_id,
        status=a.status,
        updated_time=a.updated_time,
    )


# --------------------------------------------------------------------------
# 메일 (SMTP / Resend)
# --------------------------------------------------------------------------
@router.get("/{project_id}/mail", response_model=Optional[MailAccountResponse])
async def get_mail(
    project_id: int, env: str = EnvQuery, provider: str = "smtp",
    db: AsyncSession = Depends(get_db),
):
    validate_env(env)
    await _ensure_project(db, project_id)
    a = await svc.get_mail_account(db, project_id, env, provider)
    return _mail_response(a) if a else None


@router.put("/{project_id}/mail", response_model=MailAccountResponse)
async def update_mail(
    project_id: int, data: MailAccountUpdate,
    env: str = EnvQuery, db: AsyncSession = Depends(get_db),
):
    validate_env(env)
    await _ensure_project(db, project_id)
    a = await svc.upsert_mail_account(db, project_id, env, data)
    return _mail_response(a)


@router.delete("/{project_id}/mail")
async def delete_mail(
    project_id: int, env: str = EnvQuery, provider: str = "smtp",
    db: AsyncSession = Depends(get_db),
):
    validate_env(env)
    await _ensure_project(db, project_id)
    deleted = await svc.delete_mail_account(db, project_id, env, provider)
    if not deleted:
        raise HTTPException(status_code=404, detail="Mail account not found")
    return {"success": True}


@router.post("/{project_id}/mail/test-send")
async def test_mail_send(
    project_id: int, data: dict, env: str = EnvQuery, db: AsyncSession = Depends(get_db)
):
    validate_env(env)
    await _ensure_project(db, project_id)
    try:
        return await svc.test_mail_send(db, project_id, env, (data or {}).get("to", "").strip())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))


def _mail_response(a) -> MailAccountResponse:
    return MailAccountResponse(
        project_id=a.project_id,
        environment=a.environment,
        provider=a.provider,
        smtp_host=a.smtp_host,
        smtp_port=a.smtp_port,
        smtp_user=a.smtp_user,
        smtp_from=a.smtp_from,
        smtp_pass_masked=mask_secret(a.smtp_pass),
        has_smtp_pass=bool(a.smtp_pass),
        resend_api_key_masked=mask_secret(a.resend_api_key),
        has_resend_api_key=bool(a.resend_api_key),
        campaign_from=a.campaign_from,
        campaign_sender_address=a.campaign_sender_address,
        campaign_inquiry_contact=a.campaign_inquiry_contact,
        status=a.status,
        updated_time=a.updated_time,
    )


# --------------------------------------------------------------------------
# 스토리지 (S3) — 비공개 업로드 버킷 자동 프로비저닝
# --------------------------------------------------------------------------
@router.get("/{project_id}/storage", response_model=Optional[StorageAccountResponse])
async def get_storage(
    project_id: int, env: str = EnvQuery, db: AsyncSession = Depends(get_db)
):
    validate_env(env)
    await _ensure_project(db, project_id)
    a = await svc.get_storage_account(db, project_id, env)
    return _storage_response(a, env) if a else None


@router.post("/{project_id}/storage/provision", response_model=StorageAccountResponse)
async def provision_storage(
    project_id: int, env: str = EnvQuery, db: AsyncSession = Depends(get_db)
):
    """버킷 + 스코프된 IAM 키를 풀 자동 생성. rc는 prod 공유라 거부(prod에서 생성)."""
    validate_env(env)
    project = await _ensure_project(db, project_id)
    try:
        a = await svc.provision_storage(db, project_id, env, project_name=project.name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return _storage_response(a, env)


@router.put("/{project_id}/storage", response_model=StorageAccountResponse)
async def update_storage(
    project_id: int, data: StorageAccountUpdate,
    env: str = EnvQuery, db: AsyncSession = Depends(get_db),
):
    """운영값(prefix 등) 수정. 버킷/키는 프로비저닝으로만 생성된다."""
    validate_env(env)
    await _ensure_project(db, project_id)
    a = await svc.update_storage_account(db, project_id, env, data)
    if a is None:
        raise HTTPException(status_code=404, detail="Storage account not found (provision first)")
    return _storage_response(a, env)


def _storage_response(a, requested_env: str) -> StorageAccountResponse:
    return StorageAccountResponse(
        project_id=a.project_id,
        environment=requested_env,  # 요청 env 그대로 표시(rc면 prod 공유를 flag로 알림)
        purpose=a.purpose,
        provider=a.provider,
        bucket=a.bucket,
        region=a.region,
        prefix=a.prefix or "",
        iam_user=a.iam_user,
        access_key_masked=mask_secret(a.access_key),
        has_credentials=bool(a.access_key and a.secret_key),
        status=a.status,
        last_error=a.last_error,
        shared_from_prod=(requested_env == "rc"),
        updated_time=a.updated_time,
    )


# --------------------------------------------------------------------------
# 인증
# --------------------------------------------------------------------------
@router.get("/{project_id}/oauth", response_model=List[OauthClientResponse])
async def list_oauth(
    project_id: int, env: str = EnvQuery, db: AsyncSession = Depends(get_db)
):
    validate_env(env)
    await _ensure_project(db, project_id)
    clients = await svc.list_oauth_clients(db, project_id, env)
    return [_oauth_response(c) for c in clients]


@router.put("/{project_id}/oauth", response_model=OauthClientResponse)
async def upsert_oauth(
    project_id: int, data: OauthClientUpsert,
    env: str = EnvQuery, db: AsyncSession = Depends(get_db),
):
    validate_env(env)
    await _ensure_project(db, project_id)
    try:
        c = await svc.upsert_oauth_client(db, project_id, env, data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _oauth_response(c)


@router.delete("/{project_id}/oauth/{provider}")
async def delete_oauth(
    project_id: int, provider: str,
    env: str = EnvQuery, db: AsyncSession = Depends(get_db),
):
    validate_env(env)
    await _ensure_project(db, project_id)
    deleted = await svc.delete_oauth_client(db, project_id, env, provider)
    if not deleted:
        raise HTTPException(status_code=404, detail="OAuth client not found")
    return {"success": True}


def _oauth_response(c) -> OauthClientResponse:
    return OauthClientResponse(
        id=c.id,
        project_id=c.project_id,
        environment=c.environment,
        provider=c.provider,
        client_id=c.client_id,
        client_secret_masked=mask_secret(c.client_secret),
        updated_time=c.updated_time,
    )


# --------------------------------------------------------------------------
# 상품
# --------------------------------------------------------------------------
@router.get("/{project_id}/products", response_model=List[ProductResponse])
async def list_products(
    project_id: int, env: str = EnvQuery, db: AsyncSession = Depends(get_db)
):
    validate_env(env)
    await _ensure_project(db, project_id)
    return await svc.list_products(db, project_id, env)


@router.get("/{project_id}/stripe/products")
async def list_stripe_products(
    project_id: int, env: str = EnvQuery, db: AsyncSession = Depends(get_db)
):
    """Stripe 라이브 상품 목록 (import picker용). 단일 출처=Stripe."""
    validate_env(env)
    await _ensure_project(db, project_id)
    try:
        return await svc.list_stripe_products(db, project_id, env)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/{project_id}/products/import", response_model=ProductResponse)
async def import_product(
    project_id: int, data: dict,
    env: str = EnvQuery, db: AsyncSession = Depends(get_db),
):
    """Stripe 가격(price_id)을 이 프로젝트에 연결. plan_key/level로 구독 등급 태깅."""
    validate_env(env)
    await _ensure_project(db, project_id)
    body = data or {}
    raw_level = body.get("level")
    try:
        level = int(raw_level) if raw_level not in (None, "") else None
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="level은 정수여야 합니다.")
    try:
        return await svc.import_product(
            db, project_id, env, body.get("price_id", "").strip(),
            plan_key=body.get("plan_key"), level=level,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.put("/{project_id}/products/{product_id}/plan", response_model=ProductResponse)
async def update_product_plan(
    project_id: int, product_id: int, data: dict,
    env: str = EnvQuery, db: AsyncSession = Depends(get_db),
):
    """연결된 상품의 등급(plan_key/level) 태깅 수정."""
    validate_env(env)
    await _ensure_project(db, project_id)
    body = data or {}
    raw_level = body.get("level")
    try:
        level = int(raw_level) if raw_level not in (None, "") else None
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="level은 정수여야 합니다.")
    product = await svc.update_product_plan(
        db, project_id, env, product_id, plan_key=body.get("plan_key"), level=level,
    )
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found")
    return product


@router.delete("/{project_id}/products/{product_id}")
async def delete_product(
    project_id: int, product_id: int,
    env: str = EnvQuery, db: AsyncSession = Depends(get_db),
):
    """연결 해제 — 우리 DB 참조만 제거(Stripe 상품은 그대로)."""
    validate_env(env)
    await _ensure_project(db, project_id)
    deleted = await svc.delete_product(db, project_id, env, product_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Product not found")
    return {"success": True}


# --------------------------------------------------------------------------
# e2e 테스트 도구
# --------------------------------------------------------------------------
@router.post("/{project_id}/payment/test-key")
async def test_payment_key(project_id: int, env: str = EnvQuery, db: AsyncSession = Depends(get_db)):
    validate_env(env); await _ensure_project(db, project_id)
    try:
        return await svc.test_payment_key(db, project_id, env)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/{project_id}/payment/test-checkout")
async def test_checkout(
    project_id: int, env: str = EnvQuery, mode: str = "payment",
    db: AsyncSession = Depends(get_db),
):
    validate_env(env); await _ensure_project(db, project_id)
    try:
        return await svc.test_checkout(db, project_id, env, mode)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/{project_id}/payment/test-refund")
async def test_refund(project_id: int, data: dict, env: str = EnvQuery, db: AsyncSession = Depends(get_db)):
    validate_env(env); await _ensure_project(db, project_id)
    try:
        return await svc.test_refund(db, project_id, env, (data or {}).get("payment_intent", "").strip())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/{project_id}/auth/{provider}/authorize-url")
async def auth_authorize_url(project_id: int, provider: str, env: str = EnvQuery, db: AsyncSession = Depends(get_db)):
    validate_env(env); await _ensure_project(db, project_id)
    try:
        url = await svc.build_oauth_authorize_url(db, project_id, env, provider)
        return {"url": url}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# --------------------------------------------------------------------------
# 감사 로그
# --------------------------------------------------------------------------
@router.get("/{project_id}/audit-logs", response_model=List[AuditLogResponse])
async def list_audit_logs(
    project_id: int, limit: int = 100,
    env: Optional[str] = Query(None, description="환경 필터 (생략 시 전체)"),
    db: AsyncSession = Depends(get_db),
):
    if env is not None:
        validate_env(env)
    await _ensure_project(db, project_id)
    return await svc.list_audit_logs(db, project_id, limit, environment=env)


# --------------------------------------------------------------------------
# 배치 잡 (Scheduled Jobs) — 감시/제어판
# 가동 모델: 티켓 → dev 자동 → dev 검증 → prod 배포 → prod 승격(수동) → prod 가동.
# 환경은 dev(검증)/prod(운영)만. rc는 prod DB 공유로 제외(validate_batch_env).
# --------------------------------------------------------------------------
BatchEnvQuery = Query("dev", description="배치 환경: dev(검증) / prod(운영)")


def _batch_response(bj) -> BatchJobResponse:
    return BatchJobResponse(
        id=bj.id,
        project_id=bj.project_id,
        environment=bj.environment,
        job=bj.job,
        description=bj.description,
        destructive=bj.destructive,
        enabled=bj.enabled,
        schedule_expr=bj.schedule_expr,
        suggested_cron=bj.suggested_cron,
        timezone=bj.timezone,
        batch_size=bj.batch_size,
        max_delete=bj.max_delete,
        status=bj.status,
        endpoint_health=bj.endpoint_health,
        dev_verified_at=bj.dev_verified_at,
        prod_promoted_at=bj.prod_promoted_at,
        schedule_name=bj.schedule_name,
        last_run_at=bj.last_run_at,
        last_result=bj.last_result,
        created_time=bj.created_time,
        updated_time=bj.updated_time,
    )


@router.get("/{project_id}/batch", response_model=List[BatchJobResponse])
async def list_batch_jobs(
    project_id: int, env: str = BatchEnvQuery, db: AsyncSession = Depends(get_db)
):
    validate_batch_env(env)
    await _ensure_project(db, project_id)
    jobs = await svc.list_batch_jobs(db, project_id, env)
    return [_batch_response(j) for j in jobs]


@router.get("/{project_id}/batch/{job}", response_model=BatchJobResponse)
async def get_batch_job(
    project_id: int, job: str, env: str = BatchEnvQuery, db: AsyncSession = Depends(get_db)
):
    validate_batch_env(env)
    await _ensure_project(db, project_id)
    bj = await svc.get_batch_job(db, project_id, env, job)
    if bj is None:
        raise HTTPException(status_code=404, detail=f"batch job '{job}' not found in {env}")
    return _batch_response(bj)


@router.put("/{project_id}/batch/{job}", response_model=BatchJobResponse)
async def update_batch_job(
    project_id: int, job: str, data: BatchJobUpsert,
    env: str = BatchEnvQuery, db: AsyncSession = Depends(get_db),
):
    """운영값(스케줄/배치크기/상한/활성) 수정. 정책값은 배포 env라 여기서 못 바꿈."""
    validate_batch_env(env)
    await _ensure_project(db, project_id)
    bj = await svc.update_batch_job(db, project_id, env, job, data)
    if bj is None:
        raise HTTPException(status_code=404, detail=f"batch job '{job}' not found in {env}")
    # dev 잡의 enabled/schedule이 바뀌면 팩토리 스케줄러를 즉시 재동기화
    if env == "dev":
        try:
            await batch_scheduler_service.sync_dev_schedules()
        except Exception:  # noqa: BLE001
            pass
    return _batch_response(bj)


@router.post("/{project_id}/batch/discover")
async def discover_batch_jobs(
    project_id: int, env: str = BatchEnvQuery, db: AsyncSession = Depends(get_db)
):
    """배포 앱의 /api/cron/_manifest를 읽어 잡을 감지·upsert(운영값 보존, 메타만 갱신)."""
    validate_batch_env(env)
    project = await _ensure_project(db, project_id)
    return await batch_scheduler_service.discover(db, project, env)


@router.post("/{project_id}/batch/{job}/dev-run")
async def dev_run_batch_job(
    project_id: int, job: str, dry_run: bool = True, db: AsyncSession = Depends(get_db)
):
    """dev 앱 엔드포인트를 직접 호출해 검증(dry-run/실제). 성공 시 dev_verified_at 기록."""
    project = await _ensure_project(db, project_id)
    return await batch_scheduler_service.run_job(db, project, "dev", job, dry_run, trigger="dev")


@router.post("/{project_id}/batch/{job}/run")
async def run_batch_job(
    project_id: int, job: str, env: str = BatchEnvQuery, dry_run: bool = True,
    db: AsyncSession = Depends(get_db),
):
    """수동 실행(팩토리가 엔드포인트 직접 호출). dev/prod 공통."""
    validate_batch_env(env)
    project = await _ensure_project(db, project_id)
    return await batch_scheduler_service.run_job(db, project, env, job, dry_run, trigger="manual")


@router.post("/{project_id}/batch/{job}/report")
async def report_batch_run(
    project_id: int, job: str, payload: BatchRunReport, request: Request,
    env: str = BatchEnvQuery, db: AsyncSession = Depends(get_db),
):
    """외부 실행자(P2: EventBridge→Lambda)가 prod 실행 결과를 보고 → ps_batch_runs 기록.
    팩토리 미경유 자율 실행의 통합 이력 확보용. 인증=Bearer CRON_SECRET(프로젝트×환경).
    기록 전용(여기서 잡을 실행하지 않는다). prod 자율실행이므로 dev_verified는 갱신 안 함."""
    validate_batch_env(env)
    # 인증: Authorization: Bearer {cron_secret} — 타이밍 안전 비교
    # 읽기 전용 — 인증 전 요청이 설정 행을 만들면 지운 프로젝트의 고아 행이 되살아난다.
    # 발급된 비밀이 없으면(없는 프로젝트·지운 프로젝트 포함) 401 로 같게 응답한다.
    secret = await svc.get_cron_secret(db, project_id, env)
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    if not secret or not token or not hmac.compare_digest(token, secret):
        raise HTTPException(status_code=401, detail="invalid cron secret")
    bj = await svc.get_batch_job(db, project_id, env, job)
    if bj is None:
        raise HTTPException(status_code=404, detail=f"batch job '{job}' not found in {env}")

    result = dict(payload.result) if isinstance(payload.result, dict) else {}
    success = payload.http_status == 200 and isinstance(payload.result, dict)
    aborted = bool(result.get("aborted"))
    run_status = "aborted" if aborted else ("success" if success else "fail")
    result["_http_status"] = payload.http_status
    result["_dry_run"] = payload.dry_run

    await svc.record_batch_run(db, project_id, env, job, result)  # last_result (dev_verified 미갱신)
    run = await svc.record_batch_run_history(
        db, project_id, env, job,
        trigger=payload.trigger or "schedule", dry_run=payload.dry_run, status=run_status,
        started_at=payload.started_at or get_kst_now(),
        finished_at=payload.finished_at or get_kst_now(),
        duration_ms=payload.duration_ms,
        result=result, error=(payload.error or (None if success else f"http {payload.http_status}")),
    )
    return {"ok": success, "status": run_status, "run_id": run.id}


@router.get("/{project_id}/batch/{job}/runs", response_model=List[BatchRunResponse])
async def list_batch_runs(
    project_id: int, job: str, env: str = BatchEnvQuery, limit: int = 20,
    db: AsyncSession = Depends(get_db),
):
    """잡 실행 이력(최신순). 관측성 — 대시보드 '실행 이력'."""
    validate_batch_env(env)
    await _ensure_project(db, project_id)
    runs = await svc.list_batch_runs(db, project_id, env, job, limit)
    return [_batch_run_response(r) for r in runs]


def _batch_run_response(r) -> BatchRunResponse:
    return BatchRunResponse(
        id=r.id, project_id=r.project_id, environment=r.environment, job=r.job,
        trigger=r.trigger, dry_run=r.dry_run, status=r.status,
        started_at=r.started_at, finished_at=r.finished_at, duration_ms=r.duration_ms,
        result=r.result, error=r.error, created_time=r.created_time,
    )


# ----- prod 승격 (P2-4: EventBridge Scheduler) -----
@router.post("/{project_id}/batch/{job}/promote")
async def promote_batch_job(project_id: int, job: str, db: AsyncSession = Depends(get_db)):
    """prod 승격: dev검증✅ + prod엔드포인트 live✅ + cron✅ 게이트 → EventBridge 스케줄 생성.
    승격하면 prod 잡이 자율 스케줄(팩토리 독립)로 돈다. 결과는 report 엔드포인트로 통합 이력 기록."""
    project = await _ensure_project(db, project_id)
    result = await batch_promote_service.promote(db, project, job)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "승격 실패"))
    return result


@router.delete("/{project_id}/batch/{job}/promote")
async def unpromote_batch_job(project_id: int, job: str, db: AsyncSession = Depends(get_db)):
    """prod 승격 해제 — EventBridge 스케줄 삭제 + 상태 비활성. (DB 데이터는 건드리지 않음)"""
    project = await _ensure_project(db, project_id)
    result = await batch_promote_service.unpromote(db, project, job)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "승격 해제 실패"))
    return result


@router.post("/{project_id}/batch/{job}/schedule-state")
async def set_batch_schedule_state(
    project_id: int, job: str, enabled: bool, db: AsyncSession = Depends(get_db)
):
    """승격된 prod 스케줄 일시중지/재개 (EventBridge State ENABLED/DISABLED 동기)."""
    project = await _ensure_project(db, project_id)
    result = await batch_promote_service.set_enabled(db, project, job, enabled)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "상태 변경 실패"))
    return result
