"""project_settings 스토리지(S3) provider: 모델 · 네이밍 · 스코프 정책 · 배포 env 주입.

핵심 검증:
- 버킷 네이밍 `factory-{slug}-{env}-uploads` (이름 기반 + factory- 보안 네임스페이스, 종류중립 suffix)
- IAM 정책이 자기 버킷에만 스코프
- rc는 prod 버킷을 공유(get_storage_account가 prod row로 해석)
- build_deploy_env_vars()가 active 행을 S3_* env 계약으로 정확히 변환 (배포 앱의 유일한 통로)
"""
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.ps_storage_account import PsStorageAccount
from app.project_settings.service import ProjectSettingsService
from app.project_settings.schemas import StorageAccountResponse
from app.services.storage_provisioning_service import StorageProvisioningService


class TestPsStorageAccountModel:
    def test_fields(self):
        a = PsStorageAccount(
            id=1, project_id=80, environment="dev", purpose="uploads", provider="s3",
            bucket="factory-minnanocare-jp-dev-uploads", region="ap-northeast-1",
            access_key="AKIAX", secret_key="sekret", status="active",
        )
        assert a.bucket == "factory-minnanocare-jp-dev-uploads"
        assert a.region == "ap-northeast-1"
        assert a.status == "active"

    def test_repr_has_project_id(self):
        a = PsStorageAccount(id=1, project_id=80, bucket="b")
        assert "80" in repr(a)


class TestBucketNaming:
    def test_name_is_project_slug_based_not_db_id(self):
        # 이름 기반(가독성) + factory- 네임스페이스(IAM 와일드카드용) + 종류중립 suffix
        assert StorageProvisioningService.bucket_name("minnanocare-jp", "dev") == \
            "factory-minnanocare-jp-dev-uploads"
        assert StorageProvisioningService.bucket_name("minnanocare-jp", "prod") == \
            "factory-minnanocare-jp-prod-uploads"

    def test_public_purpose_suffix(self):
        assert StorageProvisioningService.bucket_name("foo", "prod", "public") == \
            "factory-foo-prod-public"

    def test_keeps_full_project_name_so_env_projects_stay_distinct(self):
        # 팩토리는 env별로 프로젝트가 분리됨: #80 name="minnanocare-jp-dev", #70 name="minnanocare-jp".
        # 프로젝트명을 그대로 둬야 #80/#70 버킷이 분리된다(중복처럼 보여도 의도된 것).
        assert StorageProvisioningService.bucket_name("minnanocare-jp-dev", "dev") == \
            "factory-minnanocare-jp-dev-dev-uploads"   # #80 dev (앞 -dev=프로젝트명, 뒤 -dev=env)
        assert StorageProvisioningService.bucket_name("minnanocare-jp", "dev") == \
            "factory-minnanocare-jp-dev-uploads"        # #70 dev — #80과 분리됨
        assert StorageProvisioningService.bucket_name("minnanocare-jp", "prod") == \
            "factory-minnanocare-jp-prod-uploads"


class TestScopedPolicy:
    def test_policy_is_scoped_to_own_bucket(self):
        doc = StorageProvisioningService._scoped_policy_doc("factory-minnanocare-jp-dev-uploads")
        resources = [r for s in doc["Statement"] for r in (
            s["Resource"] if isinstance(s["Resource"], list) else [s["Resource"]])]
        # 모든 Resource가 자기 버킷 ARN으로만 한정 (타 버킷 접근 불가)
        assert all("factory-minnanocare-jp-dev-uploads" in r for r in resources)
        # 와일드카드 전역(s3:::* 같은) 없음
        assert not any(r == "*" or r == "arn:aws:s3:::*" for r in resources)


class TestRcSharesProd:
    def test_storage_env_resolves_rc_to_prod(self):
        svc = ProjectSettingsService()
        assert svc._storage_env("rc") == "prod"
        assert svc._storage_env("dev") == "dev"
        assert svc._storage_env("prod") == "prod"


def _svc_with(storage_account):
    """OAuth/결제/메일은 비우고 스토리지만 주입한 ProjectSettingsService."""
    svc = ProjectSettingsService()
    svc.list_oauth_clients = AsyncMock(return_value=[])
    svc.get_payment_account = AsyncMock(return_value=None)
    svc.get_mail_account = AsyncMock(return_value=None)
    svc.get_or_create_cron_secret = AsyncMock(return_value="test-cron")
    svc.get_storage_account = AsyncMock(return_value=storage_account)
    return svc


class TestStorageEnvInjection:
    @pytest.mark.asyncio
    async def test_injects_s3_contract_when_active(self):
        svc = _svc_with(PsStorageAccount(
            project_id=80, environment="dev", purpose="uploads", provider="s3",
            bucket="factory-minnanocare-jp-dev-uploads", region="ap-northeast-1",
            prefix="", access_key="AKIAX", secret_key="sekret", status="active",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 80, "dev")
        assert env["S3_BUCKET"] == "factory-minnanocare-jp-dev-uploads"
        assert env["S3_REGION"] == "ap-northeast-1"
        assert env["AWS_ACCESS_KEY_ID"] == "AKIAX"
        assert env["AWS_SECRET_ACCESS_KEY"] == "sekret"
        assert "S3_PREFIX" not in env  # 빈 prefix는 생략

    @pytest.mark.asyncio
    async def test_prefix_injected_when_set(self):
        svc = _svc_with(PsStorageAccount(
            project_id=80, environment="dev", bucket="b", region="ap-northeast-1",
            prefix="media", access_key="AKIAX", secret_key="sekret", status="active",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 80, "dev")
        assert env["S3_PREFIX"] == "media"

    @pytest.mark.asyncio
    async def test_omitted_when_no_account(self):
        svc = _svc_with(None)
        env = await svc.build_deploy_env_vars(MagicMock(), 80, "dev")
        assert "S3_BUCKET" not in env  # 미설정 → 생략(앱은 파일첨부만 graceful-off)

    @pytest.mark.asyncio
    async def test_omitted_when_not_active(self):
        svc = _svc_with(PsStorageAccount(
            project_id=80, environment="dev", bucket="b", region="ap-northeast-1",
            access_key="AKIAX", secret_key="sekret", status="provisioning",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 80, "dev")
        assert "S3_BUCKET" not in env  # active 아니면 미주입

    @pytest.mark.asyncio
    async def test_omitted_when_creds_missing(self):
        svc = _svc_with(PsStorageAccount(
            project_id=80, environment="dev", bucket="b", region="ap-northeast-1",
            access_key=None, secret_key=None, status="active",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 80, "dev")
        assert "S3_BUCKET" not in env  # 자격증명 없으면 미주입


class TestStorageResponseShape:
    def test_shared_from_prod_flag(self):
        r = StorageAccountResponse(
            project_id=80, environment="rc", bucket="factory-minnanocare-jp-prod-uploads",
            status="active", has_credentials=True, shared_from_prod=True,
        )
        assert r.shared_from_prod is True
        assert r.environment == "rc"
