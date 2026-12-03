"""배치 잡(ps_batch_jobs) P1-1: 모델 · 환경 가드 · 정책/운영 분리 · 부분수정 로직.

핵심 검증:
  1. rc/staging은 배치 환경에서 거부된다(validate_batch_env) — prod DB 보호의 시스템 가드.
  2. BatchJobUpsert는 운영값만(정책값=배포 env는 제외) — UI 오편집 방지.
  3. update_batch_job은 제공된 필드만 부분수정하고, 잡이 없으면 None(라우터 404).
  4. _batch_response가 모델 전 필드를 응답으로 매핑한다.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.models.ps_batch_jobs import PsBatchJob, BATCH_ENVIRONMENTS
from app.models.ps_project_settings import PsProjectSettings
from app.project_settings.service import ProjectSettingsService
from app.project_settings.schemas import (
    validate_batch_env, BatchJobUpsert, BatchJobResponse, BatchRunReport,
)
from app.api.project_settings import _batch_response, report_batch_run
from app.services.batch_scheduler_service import BatchSchedulerService


class TestBatchJobModel:
    def test_fields(self):
        j = PsBatchJob(
            id=1, project_id=80, environment="prod", job="data-purge",
            destructive=True, enabled=True, schedule_expr="cron(20 4 * * ? *)",
            batch_size=100, max_delete=1000, status="active",
        )
        assert j.job == "data-purge"
        assert j.destructive is True
        assert j.environment == "prod"
        assert j.batch_size == 100

    def test_repr_has_project_and_job(self):
        j = PsBatchJob(id=1, project_id=80, environment="prod", job="data-purge")
        r = repr(j)
        assert "80" in r and "data-purge" in r

    def test_environments_exclude_rc_and_staging(self):
        # rc=prod DB 공유, staging=배치 비대상 → 둘 다 허용 목록에 없어야 함
        assert BATCH_ENVIRONMENTS == ("dev", "prod")
        assert "rc" not in BATCH_ENVIRONMENTS
        assert "staging" not in BATCH_ENVIRONMENTS


class TestValidateBatchEnv:
    @pytest.mark.parametrize("env", ["dev", "prod"])
    def test_allows_dev_prod(self, env):
        assert validate_batch_env(env) == env

    @pytest.mark.parametrize("env", ["rc", "staging", "production", ""])
    def test_rejects_others(self, env):
        with pytest.raises(HTTPException) as ei:
            validate_batch_env(env)
        assert ei.value.status_code == 400

    def test_rc_rejection_message_mentions_prod_db(self):
        with pytest.raises(HTTPException) as ei:
            validate_batch_env("rc")
        # 다른 개발자가 이유를 바로 알도록 메시지에 근거가 있어야 함
        assert "prod DB" in str(ei.value.detail)


class TestProdBaseUrl:
    """P2-1: prod 공개 URL 해석(Coolify fqdn). 미배포 → None, 다중 fqdn → 첫번째."""

    def test_no_prod_uuid_returns_none(self):
        proj = MagicMock(id=80, prod_coolify_app_uuid=None)
        assert asyncio.run(BatchSchedulerService._prod_base_url(proj)) is None

    def test_resolves_first_fqdn(self):
        proj = MagicMock(id=80, prod_coolify_app_uuid="uuid-1")
        with patch("app.services.batch_scheduler_service.CoolifyService") as C:
            C.return_value.get_application = AsyncMock(
                return_value={"fqdn": "https://foo.apps.jan2s.ai,https://other"}
            )
            assert asyncio.run(BatchSchedulerService._prod_base_url(proj)) == "https://foo.apps.jan2s.ai"

    def test_adds_https_when_scheme_missing(self):
        proj = MagicMock(id=80, prod_coolify_app_uuid="uuid-1")
        with patch("app.services.batch_scheduler_service.CoolifyService") as C:
            C.return_value.get_application = AsyncMock(return_value={"fqdn": "foo.apps.jan2s.ai"})
            assert asyncio.run(BatchSchedulerService._prod_base_url(proj)) == "https://foo.apps.jan2s.ai"

    def test_coolify_failure_returns_none(self):
        proj = MagicMock(id=80, prod_coolify_app_uuid="uuid-1")
        with patch("app.services.batch_scheduler_service.CoolifyService") as C:
            C.return_value.get_application = AsyncMock(side_effect=RuntimeError("boom"))
            assert asyncio.run(BatchSchedulerService._prod_base_url(proj)) is None


class TestReportEndpoint:
    """P2-2: 외부(Lambda) 결과 보고 → ps_batch_runs 기록. 인증=Bearer CRON_SECRET."""

    @staticmethod
    def _req(header_value: str):
        r = MagicMock()
        r.headers.get.return_value = header_value
        return r

    def test_wrong_secret_rejected_401(self):
        with patch("app.api.project_settings.svc") as s:
            s.get_cron_secret = AsyncMock(return_value="right-secret")
            with pytest.raises(HTTPException) as ei:
                asyncio.run(report_batch_run(
                    80, "data-purge", BatchRunReport(), self._req("Bearer wrong"),
                    env="prod", db=AsyncMock(),
                ))
            assert ei.value.status_code == 401

    def test_missing_header_rejected_401(self):
        with patch("app.api.project_settings.svc") as s:
            s.get_cron_secret = AsyncMock(return_value="tok")
            with pytest.raises(HTTPException) as ei:
                asyncio.run(report_batch_run(
                    80, "data-purge", BatchRunReport(), self._req(""),
                    env="prod", db=AsyncMock(),
                ))
            assert ei.value.status_code == 401

    def test_success_records_run(self):
        with patch("app.api.project_settings.svc") as s:
            s.get_cron_secret = AsyncMock(return_value="tok")
            s.get_batch_job = AsyncMock(return_value=MagicMock())
            s.record_batch_run = AsyncMock()
            s.record_batch_run_history = AsyncMock(return_value=MagicMock(id=7))
            payload = BatchRunReport(http_status=200, dry_run=False, result={"deleted": 3})
            out = asyncio.run(report_batch_run(
                80, "data-purge", payload, self._req("Bearer tok"), env="prod", db=AsyncMock(),
            ))
            assert out["ok"] is True and out["status"] == "success" and out["run_id"] == 7
            s.record_batch_run_history.assert_awaited_once()

    def test_aborted_result_recorded_as_aborted(self):
        with patch("app.api.project_settings.svc") as s:
            s.get_cron_secret = AsyncMock(return_value="tok")
            s.get_batch_job = AsyncMock(return_value=MagicMock())
            s.record_batch_run = AsyncMock()
            s.record_batch_run_history = AsyncMock(return_value=MagicMock(id=9))
            payload = BatchRunReport(http_status=200, result={"aborted": True})
            out = asyncio.run(report_batch_run(
                80, "data-purge", payload, self._req("Bearer tok"), env="prod", db=AsyncMock(),
            ))
            assert out["status"] == "aborted"

    def test_no_issued_secret_rejected_401_without_writing(self):
        # 지운 프로젝트·없는 id: 비밀이 없다 → 401, 그리고 설정 행을 만들지 않는다
        with patch("app.api.project_settings.svc") as s:
            s.get_cron_secret = AsyncMock(return_value=None)
            s.get_batch_job = AsyncMock(return_value=MagicMock())
            with pytest.raises(HTTPException) as ei:
                asyncio.run(report_batch_run(
                    999, "data-purge", BatchRunReport(), self._req("Bearer guess"),
                    env="prod", db=AsyncMock(),
                ))
            assert ei.value.status_code == 401
            s.get_or_create_cron_secret.assert_not_called()
            s.get_or_create_settings.assert_not_called()
            s.get_batch_job.assert_not_called()

    def test_get_cron_secret_never_inserts(self):
        db = MagicMock()
        res = MagicMock()
        res.scalar_one_or_none.return_value = None
        db.execute = AsyncMock(return_value=res)
        db.commit = AsyncMock()
        out = asyncio.run(ProjectSettingsService().get_cron_secret(db, 999, "prod"))
        assert out is None
        db.add.assert_not_called()
        db.commit.assert_not_called()

    def test_get_cron_secret_returns_issued_value(self):
        db = MagicMock()
        res = MagicMock()
        res.scalar_one_or_none.return_value = "tok"
        db.execute = AsyncMock(return_value=res)
        assert asyncio.run(ProjectSettingsService().get_cron_secret(db, 80, "prod")) == "tok"

    def test_rejects_rc_env(self):
        # rc는 배치 환경 가드에서 거부(prod DB 공유)
        with pytest.raises(HTTPException) as ei:
            asyncio.run(report_batch_run(
                80, "data-purge", BatchRunReport(), self._req("Bearer x"),
                env="rc", db=AsyncMock(),
            ))
        assert ei.value.status_code == 400


class TestPolicyOperationalSeparation:
    def test_upsert_has_only_operational_fields(self):
        fields = set(getattr(BatchJobUpsert, "model_fields", None
                             ).keys() if hasattr(BatchJobUpsert, "model_fields")
                     else BatchJobUpsert.__fields__.keys())
        assert fields == {"schedule_expr", "batch_size", "max_delete", "enabled"}
        # 정책값(배포 env 주입)은 운영 수정 대상이 아님
        for policy in ("retention_days", "grace_days", "log_retention_days"):
            assert policy not in fields


class TestUpdateBatchJob:
    def _svc(self, existing):
        svc = ProjectSettingsService()
        svc.get_batch_job = AsyncMock(return_value=existing)
        svc.log_audit = AsyncMock()
        return svc

    @pytest.mark.asyncio
    async def test_returns_none_when_missing(self):
        svc = self._svc(None)
        db = MagicMock()
        db.commit = AsyncMock()
        out = await svc.update_batch_job(db, 80, "prod", "ghost", BatchJobUpsert(enabled=True))
        assert out is None
        db.commit.assert_not_called()  # 없는 잡은 커밋하지 않음

    @pytest.mark.asyncio
    async def test_partial_update_only_changes_provided_fields(self):
        bj = PsBatchJob(
            project_id=80, environment="prod", job="data-purge",
            enabled=False, schedule_expr=None, batch_size=100, max_delete=1000,
        )
        svc = self._svc(bj)
        db = MagicMock()
        db.commit = AsyncMock()
        db.refresh = AsyncMock()

        out = await svc.update_batch_job(
            db, 80, "prod", "data-purge", BatchJobUpsert(batch_size=200, enabled=True)
        )
        assert out is bj
        assert bj.batch_size == 200      # 변경됨
        assert bj.enabled is True        # 변경됨
        assert bj.max_delete == 1000     # 미제공 → 그대로
        assert bj.schedule_expr is None  # 미제공 → 그대로
        db.commit.assert_awaited_once()
        svc.log_audit.assert_awaited_once()


class TestCronSecret:
    @pytest.mark.asyncio
    async def test_generates_and_persists_when_missing(self):
        settings = PsProjectSettings(project_id=1, environment="dev", cron_secret=None)
        svc = ProjectSettingsService()
        svc.get_or_create_settings = AsyncMock(return_value=settings)
        db = MagicMock()
        db.commit = AsyncMock()
        db.refresh = AsyncMock()

        secret = await svc.get_or_create_cron_secret(db, 1, "dev")
        assert secret and len(secret) >= 16
        assert settings.cron_secret == secret   # 저장됨
        db.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_idempotent_returns_existing(self):
        settings = PsProjectSettings(project_id=1, environment="dev", cron_secret="existing-secret")
        svc = ProjectSettingsService()
        svc.get_or_create_settings = AsyncMock(return_value=settings)
        db = MagicMock()
        db.commit = AsyncMock()

        secret = await svc.get_or_create_cron_secret(db, 1, "dev")
        assert secret == "existing-secret"
        db.commit.assert_not_called()           # 재생성 안 함

    @pytest.mark.asyncio
    async def test_build_deploy_injects_cron_secret(self):
        svc = ProjectSettingsService()
        svc.list_oauth_clients = AsyncMock(return_value=[])
        svc.get_payment_account = AsyncMock(return_value=None)
        svc.get_mail_account = AsyncMock(return_value=None)
        svc.get_or_create_cron_secret = AsyncMock(return_value="sek123")
        svc.get_storage_account = AsyncMock(return_value=None)  # build_deploy_env_vars 신규 의존성

        env = await svc.build_deploy_env_vars(MagicMock(), 1, "dev")
        assert env["CRON_SECRET"] == "sek123"   # billing-reconcile/배치가 비로소 가동
        assert env["APP_ENV"] == "dev"


class TestBatchResponseMapping:
    def test_maps_model_to_response(self):
        bj = PsBatchJob(
            id=5, project_id=80, environment="prod", job="data-purge",
            description="유예 만료 회원 하드삭제", destructive=True, enabled=True,
            schedule_expr="cron(20 4 * * ? *)", suggested_cron="0 4 * * *",
            timezone="Asia/Tokyo", batch_size=100, max_delete=1000,
            status="active", endpoint_health="ok",
        )
        r = _batch_response(bj)
        assert isinstance(r, BatchJobResponse)
        assert r.job == "data-purge"
        assert r.destructive is True
        assert r.environment == "prod"
        assert r.endpoint_health == "ok"
        assert r.schedule_expr == "cron(20 4 * * ? *)"
