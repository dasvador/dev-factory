"""배치 스케줄러 서비스 P1-2b: dev URL 해석 · manifest 감지 · dev 직접 실행/검증.

HTTP는 _get_json/_post_json을 모킹(실제 httpx 미사용). svc(project_settings) DB 호출은
monkeypatch로 대체. 핵심 검증:
  - dev base url = http://{ip}:{3000+id%300}
  - discover가 manifest 각 항목을 upsert(메타만), job 없는 항목은 무시
  - dev 검증 규칙: 비파괴=dry-run도 검증 / 파괴적=실제실행만 검증 / 실패는 검증 안 함
"""
import pytest
from unittest.mock import AsyncMock, MagicMock

from app.services.batch_scheduler_service import BatchSchedulerService
from app.models.ps_batch_jobs import PsBatchJob
from app.models.ps_batch_runs import PsBatchRun
from app.project_settings import project_settings_service


class TestDevBaseUrl:
    def test_builds_url_from_ip_and_port(self, monkeypatch):
        from app.services import batch_scheduler_service as mod
        fs = MagicMock()
        fs.get_setting.return_value = "10.0.142.111"
        monkeypatch.setattr(mod, "FileStorageService", lambda: fs)
        # project_id=80 → port 3000 + 80%300 = 3080
        assert BatchSchedulerService._dev_base_url(80) == "http://10.0.142.111:3080"

    def test_none_when_no_ip(self, monkeypatch):
        from app.services import batch_scheduler_service as mod
        fs = MagicMock()
        fs.get_setting.return_value = None
        monkeypatch.setattr(mod, "FileStorageService", lambda: fs)
        assert BatchSchedulerService._dev_base_url(80) is None


class TestDiscover:
    @pytest.mark.asyncio
    async def test_upserts_each_manifest_entry(self, monkeypatch):
        bss = BatchSchedulerService()
        bss._base_url = AsyncMock(return_value="http://x:3080")
        bss._get_json = AsyncMock(return_value=(200, [
            {"job": "data-purge", "desc": "삭제", "destructive": True, "suggestedCron": "0 4 * * *"},
            {"job": "log-retention", "destructive": False},
            {"bad": "no job"},  # job 없음 → 무시
        ]))
        monkeypatch.setattr(project_settings_service, "get_or_create_cron_secret",
                            AsyncMock(return_value="sek"))
        upsert = AsyncMock()
        monkeypatch.setattr(project_settings_service, "upsert_batch_job_meta", upsert)
        project = MagicMock(); project.id = 80

        out = await bss.discover(MagicMock(), project, "dev")
        assert out["ok"] is True
        assert out["discovered"] == 2
        assert upsert.await_count == 2
        args, kwargs = upsert.await_args_list[0]
        assert args[3] == "data-purge"
        assert kwargs["destructive"] is True
        assert kwargs["endpoint_health"] == "ok"

    @pytest.mark.asyncio
    async def test_no_base_url(self):
        bss = BatchSchedulerService()
        bss._base_url = AsyncMock(return_value=None)
        project = MagicMock(); project.id = 80
        out = await bss.discover(MagicMock(), project, "dev")
        assert out["ok"] is False
        assert out["discovered"] == 0

    @pytest.mark.asyncio
    async def test_non_list_manifest(self, monkeypatch):
        bss = BatchSchedulerService()
        bss._base_url = AsyncMock(return_value="http://x:3080")
        bss._get_json = AsyncMock(return_value=(200, {"unexpected": "shape"}))
        monkeypatch.setattr(project_settings_service, "get_or_create_cron_secret",
                            AsyncMock(return_value="sek"))
        project = MagicMock(); project.id = 80
        out = await bss.discover(MagicMock(), project, "dev")
        assert out["ok"] is False


class TestRunJob:
    def _bj(self, destructive):
        return PsBatchJob(project_id=80, environment="dev", job="data-purge",
                          destructive=destructive, batch_size=100)

    async def _run(self, monkeypatch, *, destructive, dry_run, status=200, body=None):
        bss = BatchSchedulerService()
        bss._base_url = AsyncMock(return_value="http://x:3080")
        bss._post_json = AsyncMock(return_value=(
            status, body if body is not None else {"deleted": 7, "has_more": False}
        ))
        monkeypatch.setattr(project_settings_service, "get_batch_job",
                            AsyncMock(return_value=self._bj(destructive)))
        monkeypatch.setattr(project_settings_service, "get_or_create_cron_secret",
                            AsyncMock(return_value="sek"))
        rec = AsyncMock()
        monkeypatch.setattr(project_settings_service, "record_batch_run", rec)
        hist = AsyncMock()
        monkeypatch.setattr(project_settings_service, "record_batch_run_history", hist)
        project = MagicMock(); project.id = 80
        out = await bss.run_job(MagicMock(), project, "dev", "data-purge", dry_run, trigger="dev")
        return out, rec, hist

    @pytest.mark.asyncio
    async def test_nondestructive_dryrun_verifies(self, monkeypatch):
        out, rec, hist = await self._run(monkeypatch, destructive=False, dry_run=True)
        assert out["ok"] is True and out["dev_verified"] is True
        assert rec.await_args.kwargs["mark_dev_verified"] is True
        assert hist.await_args.kwargs["status"] == "success"   # 이력 기록됨
        assert hist.await_args.kwargs["trigger"] == "dev"

    @pytest.mark.asyncio
    async def test_destructive_dryrun_does_not_verify(self, monkeypatch):
        out, rec, hist = await self._run(monkeypatch, destructive=True, dry_run=True)
        assert out["dev_verified"] is False
        assert rec.await_args.kwargs["mark_dev_verified"] is False

    @pytest.mark.asyncio
    async def test_destructive_realrun_verifies(self, monkeypatch):
        out, rec, hist = await self._run(monkeypatch, destructive=True, dry_run=False)
        assert out["dev_verified"] is True
        assert hist.await_args.kwargs["status"] == "success"

    @pytest.mark.asyncio
    async def test_failure_status_not_verified(self, monkeypatch):
        out, rec, hist = await self._run(monkeypatch, destructive=False, dry_run=True,
                                         status=503, body={"error": "not configured"})
        assert out["ok"] is False
        assert rec.await_args.kwargs["mark_dev_verified"] is False  # 실패는 검증 아님
        assert hist.await_args.kwargs["status"] == "fail"

    @pytest.mark.asyncio
    async def test_aborted_not_verified(self, monkeypatch):
        out, rec, hist = await self._run(monkeypatch, destructive=True, dry_run=False,
                                         status=200, body={"aborted": True, "candidates": 1500})
        assert out["dev_verified"] is False   # 서킷브레이커 중단은 검증 아님
        assert hist.await_args.kwargs["status"] == "aborted"

    @pytest.mark.asyncio
    async def test_missing_job(self, monkeypatch):
        bss = BatchSchedulerService()
        monkeypatch.setattr(project_settings_service, "get_batch_job",
                            AsyncMock(return_value=None))
        project = MagicMock(); project.id = 80
        out = await bss.run_job(MagicMock(), project, "dev", "ghost", True)
        assert out["ok"] is False


class TestBatchRunModel:
    def test_fields(self):
        r = PsBatchRun(id=1, project_id=80, environment="dev", job="data-purge",
                       trigger="dev", dry_run=True, status="success", duration_ms=42)
        assert r.job == "data-purge" and r.trigger == "dev" and r.status == "success"
        assert r.dry_run is True and r.duration_ms == 42

    def test_repr(self):
        r = PsBatchRun(id=1, project_id=80, environment="dev", job="data-purge", status="fail")
        assert "data-purge" in repr(r) and "fail" in repr(r)
