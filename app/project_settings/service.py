"""project_settings 비즈니스 로직 (CRUD).

모든 secret·config는 (project_id, environment)로 격리된다. environment는
dev / rc / prod (배포 사다리와 동일). dev=Stripe sandbox, rc=실결제 검증용(live), prod=운영.

모든 메서드는 호출자가 제공한 AsyncSession을 받아 동작한다(라우터의
Depends(get_db) 세션 재사용). 커밋은 각 쓰기 메서드에서 수행한다.

secret 부분 업데이트 규칙: secret 계열 필드는 요청에 비어있지 않은 값이 들어온
경우에만 덮어쓴다. UI가 마스킹된/빈 값을 보내도 기존 secret이 지워지지 않게 한다.
"""
import json
import logging
import secrets
from typing import List, Optional

from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    PsProjectSettings, PsPaymentAccount, PsProduct, PsOauthClient, PsMailAccount,
    PsStorageAccount, PsAuditLog, PsBatchJob, PsBatchRun,
)
from app.models.ps_project_settings import get_kst_now, PS_ENVIRONMENTS
from .schemas import (
    ProjectSettingsUpdate, PaymentAccountUpdate, OauthClientUpsert, MailAccountUpdate,
    StorageAccountUpdate, BatchJobUpsert,
)

logger = logging.getLogger(__name__)


class ProjectSettingsService:
    # ----- Overview (ps_project_settings) -----
    async def get_or_create_settings(
        self, db: AsyncSession, project_id: int, environment: str
    ) -> PsProjectSettings:
        result = await db.execute(
            select(PsProjectSettings).where(
                PsProjectSettings.project_id == project_id,
                PsProjectSettings.environment == environment,
            )
        )
        settings = result.scalar_one_or_none()
        if settings is None:
            settings = PsProjectSettings(
                project_id=project_id,
                environment=environment,
                enabled_auth_providers=[],
                allowed_origins=[],
                status="active",
            )
            db.add(settings)
            await db.commit()
            await db.refresh(settings)
        return settings

    async def update_settings(
        self, db: AsyncSession, project_id: int, environment: str, data: ProjectSettingsUpdate
    ) -> PsProjectSettings:
        settings = await self.get_or_create_settings(db, project_id, environment)
        if data.enabled_auth_providers is not None:
            settings.enabled_auth_providers = data.enabled_auth_providers
        if data.allowed_origins is not None:
            settings.allowed_origins = data.allowed_origins
        if data.webhook_url is not None:
            settings.webhook_url = data.webhook_url
        if data.status is not None:
            settings.status = data.status
        await db.commit()
        await db.refresh(settings)
        await self.log_audit(db, project_id, "project_settings.updated", environment=environment)
        return settings

    # ----- 결제 (ps_payment_accounts) -----
    async def get_payment_account(
        self, db: AsyncSession, project_id: int, environment: str, provider: str = "stripe"
    ) -> Optional[PsPaymentAccount]:
        result = await db.execute(
            select(PsPaymentAccount).where(
                PsPaymentAccount.project_id == project_id,
                PsPaymentAccount.environment == environment,
                PsPaymentAccount.provider == provider,
            )
        )
        return result.scalar_one_or_none()

    async def upsert_payment_account(
        self, db: AsyncSession, project_id: int, environment: str, data: PaymentAccountUpdate
    ) -> PsPaymentAccount:
        account = await self.get_payment_account(db, project_id, environment, data.provider)
        if account is None:
            account = PsPaymentAccount(
                project_id=project_id, environment=environment, provider=data.provider
            )
            db.add(account)

        # publishable_key / account_id / status: 일반 필드 (빈 문자열도 명시적 클리어 허용)
        if data.publishable_key is not None:
            account.publishable_key = data.publishable_key or None
        if data.account_id is not None:
            account.account_id = data.account_id or None
        if data.status is not None:
            account.status = data.status
        # secret 계열: 비어있지 않은 값이 올 때만 덮어쓴다
        if data.secret_key:
            account.secret_key = data.secret_key
        if data.webhook_secret:
            account.webhook_secret = data.webhook_secret

        await db.commit()
        await db.refresh(account)
        await self.log_audit(
            db, project_id, "payment_account.updated",
            environment=environment, payload={"provider": data.provider},
        )
        return account

    # ----- 인증 (ps_oauth_clients) -----
    async def list_oauth_clients(
        self, db: AsyncSession, project_id: int, environment: str
    ) -> List[PsOauthClient]:
        result = await db.execute(
            select(PsOauthClient).where(
                PsOauthClient.project_id == project_id,
                PsOauthClient.environment == environment,
            ).order_by(PsOauthClient.provider)
        )
        return list(result.scalars().all())

    async def upsert_oauth_client(
        self, db: AsyncSession, project_id: int, environment: str, data: OauthClientUpsert
    ) -> PsOauthClient:
        result = await db.execute(
            select(PsOauthClient).where(
                PsOauthClient.project_id == project_id,
                PsOauthClient.environment == environment,
                PsOauthClient.provider == data.provider,
            )
        )
        client = result.scalar_one_or_none()
        if client is None:
            # 신규 등록은 ID/secret 둘 다 필요
            if not data.client_id or not data.client_secret:
                raise ValueError("새 OAuth client는 ID와 secret이 모두 필요합니다.")
            client = PsOauthClient(
                project_id=project_id, environment=environment, provider=data.provider,
                client_id=data.client_id, client_secret=data.client_secret,
            )
            db.add(client)
        else:
            # 기존 등록 회전: 비어있지 않은 값만 갱신 (둘 다 비우면 변화 없음)
            if data.client_id:
                client.client_id = data.client_id
            if data.client_secret:
                client.client_secret = data.client_secret
        await db.commit()
        await db.refresh(client)
        await self._sync_enabled_providers(db, project_id, environment)
        await self.log_audit(
            db, project_id, "oauth_client.updated",
            environment=environment, payload={"provider": data.provider},
        )
        return client

    async def _sync_enabled_providers(
        self, db: AsyncSession, project_id: int, environment: str
    ) -> None:
        """enabled_auth_providers를 '자격증명이 등록된 provider 집합'으로 동기화.
        활성 여부 = client 등록 여부 (별도 토글 없음)."""
        clients = await self.list_oauth_clients(db, project_id, environment)
        providers = sorted({c.provider for c in clients})
        settings = await self.get_or_create_settings(db, project_id, environment)
        settings.enabled_auth_providers = providers
        await db.commit()

    async def delete_oauth_client(
        self, db: AsyncSession, project_id: int, environment: str, provider: str
    ) -> bool:
        result = await db.execute(
            delete(PsOauthClient).where(
                PsOauthClient.project_id == project_id,
                PsOauthClient.environment == environment,
                PsOauthClient.provider == provider,
            )
        )
        await db.commit()
        deleted = result.rowcount > 0
        if deleted:
            await self._sync_enabled_providers(db, project_id, environment)
            await self.log_audit(
                db, project_id, "oauth_client.deleted",
                environment=environment, payload={"provider": provider},
            )
        return deleted

    # ----- 메일 (ps_mail_accounts) -----
    async def get_mail_account(
        self, db: AsyncSession, project_id: int, environment: str, provider: str = "smtp"
    ) -> Optional[PsMailAccount]:
        result = await db.execute(
            select(PsMailAccount).where(
                PsMailAccount.project_id == project_id,
                PsMailAccount.environment == environment,
                PsMailAccount.provider == provider,
            )
        )
        return result.scalar_one_or_none()

    async def upsert_mail_account(
        self, db: AsyncSession, project_id: int, environment: str, data: MailAccountUpdate
    ) -> PsMailAccount:
        account = await self.get_mail_account(db, project_id, environment, data.provider)
        if account is None:
            account = PsMailAccount(
                project_id=project_id, environment=environment, provider=data.provider
            )
            db.add(account)

        # ⚠️ 어느 필드가 실제로 바뀌었는지 모으는 이유: 탭에 저장 폼이 둘(SMTP·캠페인)이라
        # 감사 로그에 smtp_host만 남기면 캠페인 키만 저장한 건이 `smtp_host: null` 로 찍혀
        # "누가 언제 키를 넣었나"를 사후에 구분할 수 없다. 값은 절대 싣지 않는다(이름만).
        changed: list = []

        # 일반 필드 (빈 문자열도 명시적 클리어 허용)
        if data.smtp_host is not None:
            account.smtp_host = data.smtp_host or None
            changed.append("smtp_host")
        if data.smtp_port is not None:
            account.smtp_port = data.smtp_port
            changed.append("smtp_port")
        if data.smtp_user is not None:
            account.smtp_user = data.smtp_user or None
            changed.append("smtp_user")
        if data.smtp_from is not None:
            account.smtp_from = data.smtp_from or None
            changed.append("smtp_from")
        if data.campaign_from is not None:
            account.campaign_from = data.campaign_from or None
            changed.append("campaign_from")
        if data.campaign_sender_address is not None:
            account.campaign_sender_address = data.campaign_sender_address or None
            changed.append("campaign_sender_address")
        if data.campaign_inquiry_contact is not None:
            account.campaign_inquiry_contact = data.campaign_inquiry_contact or None
            changed.append("campaign_inquiry_contact")
        if data.status is not None:
            account.status = data.status
            changed.append("status")
        # secret 계열: 비어있지 않은 값이 올 때만 덮어쓴다 (마스킹/빈 값으로 기존 secret 보존)
        if data.smtp_pass:
            account.smtp_pass = data.smtp_pass
            changed.append("smtp_pass")
        if data.resend_api_key:
            account.resend_api_key = data.resend_api_key
            changed.append("resend_api_key")

        await db.commit()
        await db.refresh(account)
        await self.log_audit(
            db, project_id, "mail_account.updated",
            environment=environment,
            payload={"provider": data.provider, "smtp_host": account.smtp_host, "changed": changed},
        )
        return account

    async def delete_mail_account(
        self, db: AsyncSession, project_id: int, environment: str, provider: str = "smtp"
    ) -> bool:
        result = await db.execute(
            delete(PsMailAccount).where(
                PsMailAccount.project_id == project_id,
                PsMailAccount.environment == environment,
                PsMailAccount.provider == provider,
            )
        )
        await db.commit()
        deleted = result.rowcount > 0
        if deleted:
            await self.log_audit(
                db, project_id, "mail_account.deleted",
                environment=environment, payload={"provider": provider},
            )
        return deleted

    # ----- 스토리지 (ps_storage_accounts) — S3 -----
    @staticmethod
    def _storage_env(environment: str) -> str:
        """rc는 prod 버킷을 공유하므로 prod row로 해석한다(RC=prod DB 모델과 일관)."""
        return "prod" if environment == "rc" else environment

    async def get_storage_account(
        self, db: AsyncSession, project_id: int, environment: str, purpose: str = "uploads"
    ) -> Optional[PsStorageAccount]:
        eff = self._storage_env(environment)
        result = await db.execute(
            select(PsStorageAccount).where(
                PsStorageAccount.project_id == project_id,
                PsStorageAccount.environment == eff,
                PsStorageAccount.purpose == purpose,
            )
        )
        return result.scalar_one_or_none()

    async def update_storage_account(
        self, db: AsyncSession, project_id: int, environment: str,
        data: StorageAccountUpdate, purpose: str = "uploads",
    ) -> Optional[PsStorageAccount]:
        account = await self.get_storage_account(db, project_id, environment, purpose)
        if account is None:
            return None
        if data.prefix is not None:
            account.prefix = data.prefix.strip().strip("/")
        if data.status is not None:
            account.status = data.status
        await db.commit()
        await db.refresh(account)
        await self.log_audit(
            db, project_id, "storage_account.updated",
            environment=self._storage_env(environment), payload={"purpose": purpose},
        )
        return account

    async def provision_storage(
        self, db: AsyncSession, project_id: int, environment: str,
        project_name: Optional[str] = None, purpose: str = "uploads",
    ) -> PsStorageAccount:
        """버킷 + 스코프된 IAM 키를 풀 자동 생성하고 active row를 반환.

        rc는 prod 버킷을 공유하므로 직접 프로비저닝을 막는다(prod에서 생성). 이미 active면
        멱등하게 그대로 반환. boto3는 blocking이라 asyncio.to_thread로 감싼다.
        실패 시 status='error' + last_error를 남기고 RuntimeError를 올린다(UI에 표출)."""
        import asyncio
        from app.services.cd_client_service import _normalize_subdomain_label
        from app.services.storage_provisioning_service import storage_provisioning_service

        if environment == "rc":
            raise ValueError("rc는 prod 버킷을 공유합니다. prod 환경에서 생성하세요.")

        eff = self._storage_env(environment)
        result = await db.execute(
            select(PsStorageAccount).where(
                PsStorageAccount.project_id == project_id,
                PsStorageAccount.environment == eff,
                PsStorageAccount.purpose == purpose,
            )
        )
        account = result.scalar_one_or_none()
        if account is None:
            account = PsStorageAccount(
                project_id=project_id, environment=eff, purpose=purpose,
                provider="s3", status="provisioning",
            )
            db.add(account)
            await db.commit()
            await db.refresh(account)

        # 이미 활성 + 자격증명 있으면 멱등 반환 (secret 재회수 불가하므로 재생성 안 함)
        if account.status == "active" and account.access_key and account.secret_key:
            return account

        slug = _normalize_subdomain_label(project_name or f"p{project_id}")
        account.status = "provisioning"
        await db.commit()
        try:
            creds = await asyncio.to_thread(
                storage_provisioning_service.provision_sync, slug, eff, purpose
            )
        except Exception as e:  # noqa: BLE001 — 실패를 행에 기록하고 UI로 올린다
            account.status = "error"
            account.last_error = str(e)[:500]
            await db.commit()
            await self.log_audit(
                db, project_id, "storage_account.provision_failed",
                environment=eff, payload={"purpose": purpose, "error": str(e)[:200]},
            )
            raise RuntimeError(f"S3 프로비저닝 실패: {e}")

        account.bucket = creds["bucket"]
        account.region = creds["region"]
        account.iam_user = creds["iam_user"]
        account.access_key = creds["access_key"]
        account.secret_key = creds["secret_key"]
        account.status = "active"
        account.last_error = None
        await db.commit()
        await db.refresh(account)
        await self.log_audit(
            db, project_id, "storage_account.provisioned",
            environment=eff, payload={"purpose": purpose, "bucket": creds["bucket"]},
        )
        return account

    async def test_mail_send(
        self, db: AsyncSession, project_id: int, environment: str, to: str
    ) -> dict:
        """저장된 SMTP 자격증명으로 테스트 메일 1통 실발송 → 키·도메인·딜리버러빌리티 검증.

        가이드 §11.4의 transport 규칙과 동일: 465=implicit TLS, 그 외=STARTTLS.
        실패 메시지에서 rate-limit을 구분해 [RATE_LIMIT] 마커를 남긴다(§11.4 탐지 2층).
        """
        import aiosmtplib
        from email.mime.text import MIMEText
        from email.mime.multipart import MIMEMultipart

        account = await self.get_mail_account(db, project_id, environment, "smtp")
        if account is None or not (account.smtp_host and account.smtp_port):
            raise ValueError(f"[{environment}] SMTP host/port가 없습니다. 메일 키를 먼저 저장하세요.")
        if not (to and "@" in to):
            raise ValueError("수신 이메일 주소를 입력하세요.")
        sender = account.smtp_from or account.smtp_user
        if not sender:
            raise ValueError("발신 주소(smtp_from)가 없습니다.")

        msg = MIMEMultipart("alternative")
        msg["Subject"] = "[FACTORY] 메일 발송 테스트"
        msg["From"] = sender
        msg["To"] = to
        msg.attach(MIMEText(
            "<p>Dev Factory project_settings 메일 테스트입니다.</p>"
            f"<p>environment: <b>{environment}</b> / host: {account.smtp_host}</p>",
            "html", "utf-8",
        ))

        port = int(account.smtp_port)
        kwargs = {"hostname": account.smtp_host, "port": port}
        if account.smtp_user and account.smtp_pass:
            kwargs["username"] = account.smtp_user
            kwargs["password"] = account.smtp_pass
        if port == 465:
            kwargs["use_tls"] = True          # implicit TLS
        else:
            kwargs["start_tls"] = True        # STARTTLS (587 등)
        try:
            await aiosmtplib.send(msg, **kwargs)
        except Exception as e:
            detail = str(e)
            rate_limited = any(k in detail.lower() for k in ("rate", "quota", "429", "too many", "limit"))
            logger.error(f"[EMAIL_SEND_FAILED]{'[RATE_LIMIT]' if rate_limited else ''} test send to {to}: {detail}")
            raise RuntimeError(f"발송 실패: {detail}")
        await self.log_audit(db, project_id, "test.mail_sent", environment=environment,
                             payload={"to": to, "smtp_host": account.smtp_host})
        return {"sent": True, "to": to, "from": sender}

    # ----- 상품 (ps_products) -----
    async def list_products(
        self, db: AsyncSession, project_id: int, environment: str
    ) -> List[PsProduct]:
        result = await db.execute(
            select(PsProduct).where(
                PsProduct.project_id == project_id,
                PsProduct.environment == environment,
            ).order_by(PsProduct.created_time.desc())
        )
        return list(result.scalars().all())

    async def list_stripe_products(
        self, db: AsyncSession, project_id: int, environment: str
    ) -> list:
        """해당 환경 키로 Stripe 라이브 상품 목록 조회 (import picker용)."""
        from .stripe_service import stripe_service
        account = await self.get_payment_account(db, project_id, environment, "stripe")
        if account is None or not account.secret_key:
            raise ValueError(f"[{environment}] Stripe secret_key가 없습니다. 결제 키를 먼저 저장하세요.")
        return await stripe_service.list_products(account.secret_key)

    async def import_product(
        self, db: AsyncSession, project_id: int, environment: str, price_id: str,
        plan_key: Optional[str] = None, level: Optional[int] = None,
    ) -> PsProduct:
        """Stripe 가격(price_id)을 이 프로젝트에 연결(import). Stripe가 단일 출처이므로
        우리는 참조 + 표시용 스냅샷만 저장한다. 같은 price가 이미 연결돼 있으면 갱신.
        plan_key/level은 구독 등급(tier) 태깅 — STRIPE_PLANS로 주입돼 앱 접근판정에 쓰인다."""
        from .stripe_service import stripe_service
        if not price_id:
            raise ValueError("price_id가 필요합니다.")
        account = await self.get_payment_account(db, project_id, environment, "stripe")
        if account is None or not account.secret_key:
            raise ValueError(f"[{environment}] Stripe secret_key가 없습니다.")
        info = await stripe_service.retrieve_price(account.secret_key, price_id)

        result = await db.execute(
            select(PsProduct).where(
                PsProduct.project_id == project_id,
                PsProduct.environment == environment,
                PsProduct.stripe_price_id == price_id,
            )
        )
        product = result.scalar_one_or_none()
        if product is None:
            product = PsProduct(project_id=project_id, environment=environment, status="active")
            db.add(product)
        # Stripe 스냅샷 반영(표시/런타임용). 출처는 항상 Stripe.
        product.name = info.get("name") or "(unnamed)"
        product.amount = info.get("amount")
        product.currency = info.get("currency") or "jpy"
        product.billing_interval = info.get("interval") or "one_time"
        product.stripe_product_id = info.get("product_id")
        product.stripe_price_id = info.get("price_id")
        if plan_key is not None:
            product.plan_key = plan_key.strip() or None
        if level is not None:
            product.level = level
        await db.commit()
        await db.refresh(product)
        await self.log_audit(
            db, project_id, "product.imported",
            environment=environment,
            payload={"stripe_price_id": product.stripe_price_id, "stripe_product_id": product.stripe_product_id,
                     "plan_key": product.plan_key, "level": product.level},
        )
        return product

    async def update_product_plan(
        self, db: AsyncSession, project_id: int, environment: str, product_id: int,
        plan_key: Optional[str], level: Optional[int],
    ) -> Optional[PsProduct]:
        """연결된 상품의 등급(tier) 태깅만 수정한다."""
        result = await db.execute(
            select(PsProduct).where(
                PsProduct.id == product_id,
                PsProduct.project_id == project_id,
                PsProduct.environment == environment,
            )
        )
        product = result.scalar_one_or_none()
        if product is None:
            return None
        if plan_key is not None:
            product.plan_key = plan_key.strip() or None
        if level is not None:
            product.level = level
        await db.commit()
        await db.refresh(product)
        await self.log_audit(
            db, project_id, "product.plan_updated",
            environment=environment,
            payload={"product_id": product_id, "plan_key": product.plan_key, "level": product.level},
        )
        return product

    async def delete_product(
        self, db: AsyncSession, project_id: int, environment: str, product_id: int
    ) -> bool:
        """연결 해제 — 우리 DB 참조만 제거한다. Stripe 상품은 그대로(단일 출처)."""
        result = await db.execute(
            select(PsProduct).where(
                PsProduct.id == product_id,
                PsProduct.project_id == project_id,
                PsProduct.environment == environment,
            )
        )
        product = result.scalar_one_or_none()
        if product is None:
            return False
        await db.delete(product)
        await db.commit()
        await self.log_audit(
            db, project_id, "product.unlinked",
            environment=environment, payload={"product_id": product_id},
        )
        return True

    # ----- e2e 테스트 도구 (저장된 secret으로 provider 실호출 검증) -----
    async def _first_allowed_origin(self, db: AsyncSession, project_id: int, environment: str) -> Optional[str]:
        settings = await self.get_or_create_settings(db, project_id, environment)
        origins = settings.allowed_origins or []
        return origins[0].rstrip("/") if origins else None

    async def test_payment_key(self, db: AsyncSession, project_id: int, environment: str) -> dict:
        """저장된 Stripe sk로 account 조회 → 키 유효성 검증."""
        from .stripe_service import stripe_service
        account = await self.get_payment_account(db, project_id, environment, "stripe")
        if account is None or not account.secret_key:
            raise ValueError(f"[{environment}] Stripe secret_key가 없습니다. 결제 키를 먼저 저장하세요.")
        result = await stripe_service.verify_key(account.secret_key)
        await self.log_audit(db, project_id, "test.payment_key_verified", environment=environment,
                             payload={"livemode": result.get("livemode")})
        return result

    async def test_checkout(
        self, db: AsyncSession, project_id: int, environment: str, mode: str = "payment"
    ) -> dict:
        """테스트 checkout 세션 생성. mode='payment'(단건)/'subscription'(정기).
        모드에 맞는 연동 상품(price)이 있으면 사용, 없으면 ad-hoc 가격으로 생성.
        recurring price는 subscription, one_time price는 payment 모드여야 한다."""
        from .stripe_service import stripe_service
        if mode not in ("payment", "subscription"):
            raise ValueError(f"invalid mode '{mode}'")
        account = await self.get_payment_account(db, project_id, environment, "stripe")
        if account is None or not account.secret_key:
            raise ValueError(f"[{environment}] Stripe secret_key가 없습니다. 결제 키를 먼저 저장하세요.")

        products = await self.list_products(db, project_id, environment)
        if mode == "subscription":
            priced = next((p for p in products if p.stripe_price_id and p.billing_interval in ("month", "year")), None)
            amount, interval = 1500, (priced.billing_interval if priced else "month")
        else:
            priced = next((p for p in products if p.stripe_price_id and p.billing_interval == "one_time"), None)
            amount, interval = 100, "month"
        currency = priced.currency if priced else "jpy"
        origin = await self._first_allowed_origin(db, project_id, environment) or "https://example.com"
        result = await stripe_service.create_test_checkout(
            secret_key=account.secret_key, mode=mode,
            currency=currency, amount=amount, interval=interval,
            success_url=f"{origin}/?checkout=success",
            cancel_url=f"{origin}/?checkout=cancel",
            price_id=priced.stripe_price_id if priced else None,
        )
        await self.log_audit(
            db, project_id,
            "test.subscription_created" if mode == "subscription" else "test.checkout_created",
            environment=environment, payload={"session_id": result.get("id")},
        )
        return result

    async def test_refund(self, db: AsyncSession, project_id: int, environment: str, payment_intent: str) -> dict:
        """주어진 PaymentIntent를 환불 → refund 권한/키 검증."""
        from .stripe_service import stripe_service
        account = await self.get_payment_account(db, project_id, environment, "stripe")
        if account is None or not account.secret_key:
            raise ValueError(f"[{environment}] Stripe secret_key가 없습니다.")
        if not payment_intent:
            raise ValueError("PaymentIntent ID를 입력하세요.")
        result = await stripe_service.create_refund(account.secret_key, payment_intent)
        await self.log_audit(db, project_id, "test.refund_executed", environment=environment,
                             payload={"payment_intent": payment_intent, "refund_id": result.get("id")})
        return result

    async def build_oauth_authorize_url(
        self, db: AsyncSession, project_id: int, environment: str, provider: str
    ) -> str:
        """저장된 client_id + allowed_origin 콜백으로 provider OAuth authorize URL 생성.
        operator가 열어 consent 화면이 뜨면 client_id 유효 (sign-in 테스트)."""
        import secrets as _secrets
        from urllib.parse import urlencode

        result = await db.execute(
            select(PsOauthClient).where(
                PsOauthClient.project_id == project_id,
                PsOauthClient.environment == environment,
                PsOauthClient.provider == provider,
            )
        )
        client = result.scalar_one_or_none()
        if client is None or not client.client_id:
            raise ValueError(f"{provider} client_id가 없습니다. 먼저 등록하세요.")
        origin = await self._first_allowed_origin(db, project_id, environment)
        if not origin:
            raise ValueError("Allowed Origins가 비어 있습니다. Settings 탭에서 먼저 등록하세요.")
        # NextAuth 고정 콜백 컨벤션과 일치 (social_login_guide.md 표준)
        redirect_uri = f"{origin}/api/auth/callback/{provider}"
        state = _secrets.token_urlsafe(16)

        if provider == "google":
            base = "https://accounts.google.com/o/oauth2/v2/auth"
            params = {
                "client_id": client.client_id, "redirect_uri": redirect_uri,
                "response_type": "code", "scope": "openid email profile",
                "access_type": "offline", "prompt": "consent", "state": state,
            }
        elif provider == "line":
            base = "https://access.line.me/oauth2/v2.1/authorize"
            params = {
                "client_id": client.client_id, "redirect_uri": redirect_uri,
                "response_type": "code", "scope": "profile openid", "state": state,
            }
        elif provider == "kakao":
            # Kakao의 client_id = REST API 키. account_email은 비즈앱 동의항목이라
            # 없을 수 있으나(profile_nickname만 뜰 수 있음) consent 화면 자체는 뜬다.
            base = "https://kauth.kakao.com/oauth/authorize"
            params = {
                "client_id": client.client_id, "redirect_uri": redirect_uri,
                "response_type": "code", "scope": "profile_nickname account_email",
                "state": state,
            }
        else:
            raise ValueError(f"지원하지 않는 provider: {provider}")

        await self.log_audit(db, project_id, "test.sign_in_initiated", environment=environment,
                             payload={"provider": provider})
        return f"{base}?{urlencode(params)}"

    # ----- 배치/cron 공통 Bearer -----
    async def get_or_create_cron_secret(
        self, db: AsyncSession, project_id: int, environment: str
    ) -> str:
        """배치/cron 엔드포인트 공통 Bearer. (project_id, environment)당 1개, 없으면 생성·저장.
        배포 시 CRON_SECRET으로 주입되며, 기존 휴면 cron(billing-reconcile)도 이 값을 공유한다."""
        settings = await self.get_or_create_settings(db, project_id, environment)
        if not settings.cron_secret:
            settings.cron_secret = secrets.token_urlsafe(32)
            await db.commit()
            await db.refresh(settings)
        return settings.cron_secret

    async def get_cron_secret(
        self, db: AsyncSession, project_id: int, environment: str
    ) -> Optional[str]:
        """이미 발급된 Bearer 만 읽는다 — 없으면 None, 아무것도 만들지 않는다.
        인증 전에 부르는 외부 진입점(배치 결과 보고)용: get_or_create 를 쓰면 지운
        프로젝트나 없는 id 로 온 요청 하나가 ps_project_settings 행을 되살린다."""
        result = await db.execute(
            select(PsProjectSettings.cron_secret).where(
                PsProjectSettings.project_id == project_id,
                PsProjectSettings.environment == environment,
            )
        )
        return result.scalar_one_or_none() or None

    # ----- 배포 env 주입 (service-direct-call) -----
    async def build_deploy_env_vars(
        self, db: AsyncSession, project_id: int, environment: str
    ) -> dict:
        """project_settings에 저장된 secret을 배포 서비스용 env var dict로 변환.

        가이드(social_login_guide / payment_integration_guide)의 env 계약을 따른다:
        google → GOOGLE_CLIENT_ID/SECRET, line → LINE_CLIENT_ID/SECRET, kakao → KAKAO_CLIENT_ID/SECRET,
        stripe → STRIPE_SECRET_KEY / NEXT_PUBLIC_STRIPE_PUBLISHABLE_KEY /
        STRIPE_WEBHOOK_SECRET / STRIPE_PLANS(JSON 플랜 카탈로그).

        자격증명이 없는 provider/결제는 단순히 생략된다(경고+스킵 정책 — 하드 블록 아님).
        secret 평문을 다루므로 내부(DB 직접 읽기)에서만 호출하고 API로는 노출하지 않는다.
        """
        env: dict = {}

        # 배포 환경 식별자. 결제 가이드가 Stripe metadata.env로 스탬프 → 공유 live 계정(rc+prod)의
        # webhook을 환경별로 라우팅/필터하는 데 쓰인다.
        env["APP_ENV"] = environment

        # 배치/cron 공통 Bearer. 배치 잡(data-purge 등)뿐 아니라 기존 휴면 cron
        # (billing-reconcile, CRON_SECRET 미주입이라 503이던)도 이 주입으로 비로소 가동된다.
        env["CRON_SECRET"] = await self.get_or_create_cron_secret(db, project_id, environment)

        # OAuth provider (google / line / kakao)
        oauth_present = False
        for c in await self.list_oauth_clients(db, project_id, environment):
            if not (c.client_id and c.client_secret):
                continue
            prefix = c.provider.upper()  # GOOGLE / LINE / KAKAO
            env[f"{prefix}_CLIENT_ID"] = c.client_id
            env[f"{prefix}_CLIENT_SECRET"] = c.client_secret
            oauth_present = True

        # NEXTAUTH_URL = 앱의 정규 origin(allowed_origins[0]). NextAuth가 OAuth 콜백
        # URL을 이 origin 기준으로 만들기 때문에 https dev/prod 도메인을 여기 둬야 한다.
        # (provider 콘솔에 등록하는 redirect_uri도 이 origin + /api/auth/callback/{provider})
        # OAuth가 설정된 경우에만 주입하고, 미설정 시 cd_client가 dev ip:port / prod FQDN으로
        # fallback. read-only 조회(배포 중 행 생성 side-effect 방지).
        if oauth_present:
            res = await db.execute(
                select(PsProjectSettings).where(
                    PsProjectSettings.project_id == project_id,
                    PsProjectSettings.environment == environment,
                )
            )
            s = res.scalar_one_or_none()
            if s and s.allowed_origins:
                env["NEXTAUTH_URL"] = s.allowed_origins[0].rstrip("/")

        # 결제 (stripe)
        pa = await self.get_payment_account(db, project_id, environment, "stripe")
        if pa and pa.secret_key:
            env["STRIPE_SECRET_KEY"] = pa.secret_key
            if pa.publishable_key:
                env["NEXT_PUBLIC_STRIPE_PUBLISHABLE_KEY"] = pa.publishable_key
            if pa.webhook_secret:
                env["STRIPE_WEBHOOK_SECRET"] = pa.webhook_secret
            # 구독 플랜 카탈로그를 STRIPE_PLANS(JSON)로 주입. 앱이 가격표·checkout·접근판정에 사용.
            # 단일 플랜 프로젝트는 1개짜리 배열. price_id 없는(미동기화) 상품은 제외.
            plans = [
                {
                    "key": p.plan_key or (p.name or "plan"),
                    "priceId": p.stripe_price_id,
                    "name": p.name,
                    "amount": p.amount,
                    "currency": p.currency,
                    "interval": p.billing_interval,
                    "level": p.level if p.level is not None else 1,
                }
                for p in await self.list_products(db, project_id, environment)
                if p.stripe_price_id
            ]
            if plans:
                # level 오름차순 정렬(가격표 표시 일관성). 동률은 amount 기준.
                plans.sort(key=lambda x: (x["level"], x["amount"] or 0))
                env["STRIPE_PLANS"] = json.dumps(plans, ensure_ascii=False)

        # 메일 — 한 row 안에 Resend의 두 경로가 있고, 주입은 서로 **독립**이다.
        #  ① 트랜잭션(SMTP): 가이드 §11.4 env 계약(SMTP_HOST/PORT/USER/PASS/FROM/SECURE).
        #     미설정 시 생략 → 앱의 lib/email.ts가 graceful-disable(인증/재설정 메일만 스킵, 로그인은 정상).
        #  ② 캠페인(REST API): RESEND_API_KEY. Broadcasts/Audiences는 SMTP로 못 하고
        #     api.resend.com을 직접 호출한다.
        # ⚠️ ②를 ①의 `if ma.smtp_host:` 안에 넣으면 안 된다 — 어드민(#71)처럼 트랜잭션 메일을
        #    보내지 않는 앱은 smtp_host가 비어 있어서 캠페인 키까지 함께 빠진다.
        ma = await self.get_mail_account(db, project_id, environment, "smtp")
        if ma and ma.smtp_host:
            env["SMTP_HOST"] = ma.smtp_host
            if ma.smtp_port is not None:
                env["SMTP_PORT"] = str(ma.smtp_port)
                # 465=implicit TLS(secure) / 587 등=STARTTLS. transport가 추론에 기대지 않도록
                # 명시 주입한다. (Resend 465인데 secure=false면 TLS 핸드셰이크 실패 → 발송 throw).
                env["SMTP_SECURE"] = "true" if int(ma.smtp_port) == 465 else "false"
            if ma.smtp_user:
                env["SMTP_USER"] = ma.smtp_user
            if ma.smtp_pass:
                env["SMTP_PASS"] = ma.smtp_pass
            if ma.smtp_from:
                env["SMTP_FROM"] = ma.smtp_from
        if ma and ma.resend_api_key:
            env["RESEND_API_KEY"] = ma.resend_api_key
            # 발신 주소가 없으면 캠페인은 **키가 있어도 못 보낸다**(Resend REST 는 from 필수).
            # 앱은 주소를 지어내지 않고 `mail_from_missing` 으로 죽는 게 맞으므로, 여기서
            # 조용히 기본값을 만들지 않는다 — 없으면 안 넣고, 앱이 미설정으로 표시한다.
            campaign_from = ma.campaign_from or ma.smtp_from
            if campaign_from:
                env["CRM_MAIL_FROM"] = campaign_from
            # CRM 안내메일 고정 푸터. 앱(`crmTemplate.ts::resolveCrmFooterConfig`)이 읽는 두 값이고,
            # 여태 넣을 자리가 없어서 **빈 채로 발송됐다** — 발신 사업자 주소(특정상거래법 표기)와
            # 문의 접수처가 공란인 메일이 나갔다.
            # ⚠️ `CRM_MAIL_FROM` 과 같은 규약: **값이 있을 때만** 넣고 기본값을 지어내지 않는다.
            #    사업자 주소는 법적 표기라 틀린 값이 빈 값보다 나쁘고, 앱은 미설정이어도 행을
            #    남겨 운영자가 화면에서 알아채도록 일부러 그렇게 만들어져 있다.
            # ⚠️ 여기(=캠페인 키 블록 안)에 두는 것이 맞다 — 푸터는 캠페인 메일에만 붙으므로
            #    키가 없는 앱(트랜잭션 전용 #70)에는 나갈 이유가 없다.
            if ma.campaign_sender_address:
                env["CRM_SENDER_ADDRESS"] = ma.campaign_sender_address
            if ma.campaign_inquiry_contact:
                env["CRM_INQUIRY_CONTACT"] = ma.campaign_inquiry_contact

        # 스토리지 (s3) — 비공개 업로드 버킷. rc는 prod 버킷을 공유(get_storage_account가
        # rc→prod 해석). 미설정/미활성 시 생략 → 앱은 파일첨부 기능만 graceful-off.
        sa = await self.get_storage_account(db, project_id, environment)
        if sa and sa.status == "active" and sa.bucket and sa.access_key and sa.secret_key:
            env["S3_BUCKET"] = sa.bucket
            env["S3_REGION"] = sa.region
            if sa.prefix:
                env["S3_PREFIX"] = sa.prefix
            env["AWS_ACCESS_KEY_ID"] = sa.access_key
            env["AWS_SECRET_ACCESS_KEY"] = sa.secret_key

        return env

    # ----- 감사 로그 (ps_audit_logs) -----
    async def list_audit_logs(
        self, db: AsyncSession, project_id: int, limit: int = 100,
        environment: Optional[str] = None,
    ) -> List[PsAuditLog]:
        query = select(PsAuditLog).where(PsAuditLog.project_id == project_id)
        if environment is not None:
            query = query.where(PsAuditLog.environment == environment)
        query = query.order_by(PsAuditLog.created_time.desc()).limit(limit)
        result = await db.execute(query)
        return list(result.scalars().all())

    async def log_audit(
        self,
        db: AsyncSession,
        project_id: Optional[int],
        event_type: str,
        actor: Optional[str] = None,
        payload: Optional[dict] = None,
        ip: Optional[str] = None,
        environment: Optional[str] = None,
    ) -> None:
        """감사 로그 1건 기록. payload에는 민감값(secret 평문)을 넣지 않는다.
        실패해도 본 작업을 막지 않도록 예외를 삼킨다."""
        try:
            db.add(PsAuditLog(
                project_id=project_id,
                environment=environment,
                event_type=event_type,
                actor=actor,
                payload=payload,
                ip=ip,
            ))
            await db.commit()
        except Exception as e:  # pragma: no cover - 감사 로그 실패는 비치명적
            logger.warning(f"[project_settings] audit log failed ({event_type}): {e}")

    # ----- 배치 잡 (ps_batch_jobs) -----
    async def list_batch_jobs(
        self, db: AsyncSession, project_id: int, environment: str
    ) -> List[PsBatchJob]:
        result = await db.execute(
            select(PsBatchJob)
            .where(
                PsBatchJob.project_id == project_id,
                PsBatchJob.environment == environment,
            )
            .order_by(PsBatchJob.job)
        )
        return list(result.scalars().all())

    async def get_batch_job(
        self, db: AsyncSession, project_id: int, environment: str, job: str
    ) -> Optional[PsBatchJob]:
        result = await db.execute(
            select(PsBatchJob).where(
                PsBatchJob.project_id == project_id,
                PsBatchJob.environment == environment,
                PsBatchJob.job == job,
            )
        )
        return result.scalar_one_or_none()

    async def update_batch_job(
        self, db: AsyncSession, project_id: int, environment: str, job: str,
        data: BatchJobUpsert,
    ) -> Optional[PsBatchJob]:
        """운영값(스케줄/배치크기/상한/활성) 부분 업데이트. 잡이 없으면 None(라우터 404).
        정책값(보관/grace/로그일수)은 배포 env 주입이라 여기서 다루지 않는다."""
        bj = await self.get_batch_job(db, project_id, environment, job)
        if bj is None:
            return None
        if data.schedule_expr is not None:
            bj.schedule_expr = data.schedule_expr
        if data.batch_size is not None:
            bj.batch_size = data.batch_size
        if data.max_delete is not None:
            bj.max_delete = data.max_delete
        if data.enabled is not None:
            bj.enabled = data.enabled
        await db.commit()
        await db.refresh(bj)
        await self.log_audit(
            db, project_id, "batch_job.updated", environment=environment, payload={"job": job}
        )
        return bj

    async def upsert_batch_job_meta(
        self, db: AsyncSession, project_id: int, environment: str, job: str, *,
        description: Optional[str] = None, destructive: Optional[bool] = None,
        suggested_cron: Optional[str] = None, endpoint_health: Optional[str] = None,
    ) -> PsBatchJob:
        """manifest 감지 결과로 메타 필드만 upsert. 운영값(schedule/batch/enabled)은 보존한다."""
        bj = await self.get_batch_job(db, project_id, environment, job)
        if bj is None:
            bj = PsBatchJob(
                project_id=project_id, environment=environment, job=job, status="detected"
            )
            db.add(bj)
        if description is not None:
            bj.description = description
        if destructive is not None:
            bj.destructive = destructive
        if suggested_cron is not None:
            bj.suggested_cron = suggested_cron
        if endpoint_health is not None:
            bj.endpoint_health = endpoint_health
        await db.commit()
        await db.refresh(bj)
        return bj

    async def record_batch_run(
        self, db: AsyncSession, project_id: int, environment: str, job: str,
        last_result: dict, *, mark_dev_verified: bool = False,
    ) -> Optional[PsBatchJob]:
        """실행 결과 기록(last_run_at/last_result). dev 검증 성공 시 dev_verified_at 갱신."""
        bj = await self.get_batch_job(db, project_id, environment, job)
        if bj is None:
            return None
        bj.last_run_at = get_kst_now()
        bj.last_result = last_result
        if mark_dev_verified and environment == "dev":
            bj.dev_verified_at = get_kst_now()
            if bj.status == "detected":
                bj.status = "verified"
        await db.commit()
        await db.refresh(bj)
        return bj

    # ----- prod 승격 (P2: EventBridge 스케줄 등록 후 상태 반영) -----
    async def mark_promoted(
        self, db: AsyncSession, project_id: int, job: str, *,
        schedule_name: str, schedule_expr: str,
    ) -> Optional[PsBatchJob]:
        """prod 잡을 승격 상태로(활성+스케줄명/expr 기록). EventBridge 생성 성공 후 호출."""
        bj = await self.get_batch_job(db, project_id, "prod", job)
        if bj is None:
            return None
        bj.enabled = True
        bj.prod_promoted_at = get_kst_now()
        bj.schedule_name = schedule_name
        bj.schedule_expr = schedule_expr
        bj.status = "active"
        await db.commit()
        await db.refresh(bj)
        return bj

    async def mark_unpromoted(
        self, db: AsyncSession, project_id: int, job: str,
    ) -> Optional[PsBatchJob]:
        """prod 승격 해제(비활성+스케줄명 제거). EventBridge 삭제 후 호출."""
        bj = await self.get_batch_job(db, project_id, "prod", job)
        if bj is None:
            return None
        bj.enabled = False
        bj.prod_promoted_at = None
        bj.schedule_name = None
        if bj.status == "active":
            bj.status = "detected"
        await db.commit()
        await db.refresh(bj)
        return bj

    async def set_prod_enabled(
        self, db: AsyncSession, project_id: int, job: str, enabled: bool,
    ) -> Optional[PsBatchJob]:
        """prod 스케줄 일시중지/재개(EventBridge State 변경과 동기)."""
        bj = await self.get_batch_job(db, project_id, "prod", job)
        if bj is None:
            return None
        bj.enabled = enabled
        await db.commit()
        await db.refresh(bj)
        return bj

    # ----- 배치 실행 이력 (ps_batch_runs) -----
    async def record_batch_run_history(
        self, db: AsyncSession, project_id: int, environment: str, job: str, *,
        trigger: str = "manual", dry_run: bool = False, status: str = "success",
        started_at=None, finished_at=None, duration_ms: Optional[int] = None,
        result: Optional[dict] = None, error: Optional[str] = None,
    ) -> PsBatchRun:
        """실행 1회를 이력에 기록(관측성). ps_batch_jobs.last_result와 별개로 N건 보관."""
        run = PsBatchRun(
            project_id=project_id, environment=environment, job=job,
            trigger=trigger, dry_run=dry_run, status=status,
            started_at=started_at, finished_at=finished_at, duration_ms=duration_ms,
            result=result, error=error,
        )
        db.add(run)
        await db.commit()
        await db.refresh(run)
        return run

    async def list_batch_runs(
        self, db: AsyncSession, project_id: int, environment: str, job: str, limit: int = 20
    ) -> List[PsBatchRun]:
        result = await db.execute(
            select(PsBatchRun)
            .where(
                PsBatchRun.project_id == project_id,
                PsBatchRun.environment == environment,
                PsBatchRun.job == job,
            )
            .order_by(PsBatchRun.started_at.desc(), PsBatchRun.id.desc())
            .limit(limit)
        )
        return list(result.scalars().all())


project_settings_service = ProjectSettingsService()


async def build_settings_env_vars(project_id: int, deploy_env: str) -> dict:
    """배포 파이프라인용 헬퍼 — deploy_env(dev/rc/prod)를 project_settings environment로
    매핑하고, 저장된 secret을 env var dict로 반환한다. cd_client 등 라우터 밖 호출자용으로
    자체 세션을 연다. 실패해도 배포를 막지 않도록 fail-open(빈 dict 반환)한다.

    rc는 자체 환경 행(live Stripe·rc OAuth·APP_ENV=rc)을 읽는다 — dev로 폴백하면
    RC가 dev TEST 키로 떠서 실결제(live) 검증이 불가능하기 때문. 알 수 없는 값만 dev로 폴백."""
    settings_env = deploy_env if deploy_env in PS_ENVIRONMENTS else "dev"
    try:
        from app.models import async_session_maker
        async with async_session_maker() as db:
            return await project_settings_service.build_deploy_env_vars(db, project_id, settings_env)
    except Exception as e:  # pragma: no cover - 배포 비차단
        logger.warning(
            f"[project_settings] build_settings_env_vars failed "
            f"(project={project_id}, deploy_env={deploy_env}): {e}"
        )
        return {}
