"""P2-4 prod 승격(batch_promote_service): cron 변환 · 스케줄명 · 게이트 · 승격 플로우.

boto3/EventBridge는 모킹(실 AWS 호출 없음). 검증:
  1. unix cron → EventBridge cron (DoM/DoW 하나가 ?, 요일 인덱스 +1).
  2. 승격 게이트: AWS설정 미완 / prod잡 없음 / dev미검증 / cron없음 / prodURL없음 → 거부.
  3. 게이트 통과 시 EventBridge 스케줄 생성(_upsert_schedule) + mark_promoted 호출.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.batch_promote_service import BatchPromoteService

FULL_CFG = {
    "batch_lambda_arn": "arn:aws:lambda:ap-northeast-1:411659464653:function:jang2su-batch-runner",
    "batch_scheduler_role_arn": "arn:aws:iam::411659464653:role/jang2su-batch-scheduler",
    "factory_base_url": "http://10.0.130.22:8888",
    "batch_aws_region": "ap-northeast-1",
}


class TestEbCron:
    def test_daily(self):
        assert BatchPromoteService.eb_cron("0 4 * * *") == "cron(0 4 * * ? *)"

    def test_interval(self):
        assert BatchPromoteService.eb_cron("*/30 * * * *") == "cron(*/30 * * * ? *)"

    def test_day_of_month(self):
        assert BatchPromoteService.eb_cron("0 5 1 * *") == "cron(0 5 1 * ? *)"

    def test_weekday_monday_maps_to_aws_2(self):
        # unix 월=1 → AWS 월=2 (AWS는 1=일). DoM은 ?로.
        assert BatchPromoteService.eb_cron("0 4 * * 1") == "cron(0 4 ? * 2 *)"

    def test_weekday_sunday_maps_to_aws_1(self):
        # unix 일=0 → AWS 일=1
        assert BatchPromoteService.eb_cron("30 9 * * 0") == "cron(30 9 ? * 1 *)"

    def test_invalid_field_count(self):
        with pytest.raises(ValueError):
            BatchPromoteService.eb_cron("0 4 * *")


class TestScheduleName:
    def test_basic(self):
        assert BatchPromoteService.schedule_name(80, "data-purge") == "jang2su-batch-80-data-purge"

    def test_sanitizes_unsafe_chars(self):
        n = BatchPromoteService.schedule_name(80, "weird/job name!")
        assert n == "jang2su-batch-80-weird-job-name-"
        assert all(c.isalnum() or c == "-" for c in n)


class TestPromoteGates:
    def _svc_patch(self):
        return patch("app.services.batch_promote_service.svc")

    def test_missing_aws_config_rejected(self):
        bps = BatchPromoteService()
        with patch.object(bps, "_config", return_value={k: None for k in FULL_CFG}):
            out = asyncio.run(bps.promote(AsyncMock(), MagicMock(id=80), "data-purge"))
        assert out["ok"] is False and "AWS 설정" in out["error"]

    def test_no_prod_job_rejected(self):
        bps = BatchPromoteService()
        with patch.object(bps, "_config", return_value=FULL_CFG), self._svc_patch() as s:
            s.get_batch_job = AsyncMock(return_value=None)
            out = asyncio.run(bps.promote(AsyncMock(), MagicMock(id=80), "data-purge"))
        assert out["ok"] is False and "미등록" in out["error"]

    def test_dev_not_verified_rejected(self):
        bps = BatchPromoteService()
        prod_bj = MagicMock(schedule_expr="0 4 * * *", suggested_cron=None, batch_size=100)
        dev_bj = MagicMock(dev_verified_at=None)
        with patch.object(bps, "_config", return_value=FULL_CFG), self._svc_patch() as s:
            s.get_batch_job = AsyncMock(side_effect=lambda db, pid, env, job: prod_bj if env == "prod" else dev_bj)
            out = asyncio.run(bps.promote(AsyncMock(), MagicMock(id=80), "data-purge"))
        assert out["ok"] is False and "dev 검증" in out["error"]

    def test_no_cron_rejected(self):
        bps = BatchPromoteService()
        prod_bj = MagicMock(schedule_expr=None, suggested_cron=None, batch_size=100)
        dev_bj = MagicMock(dev_verified_at="2026-06-11", schedule_expr=None, suggested_cron=None)
        with patch.object(bps, "_config", return_value=FULL_CFG), self._svc_patch() as s:
            s.get_batch_job = AsyncMock(side_effect=lambda db, pid, env, job: prod_bj if env == "prod" else dev_bj)
            out = asyncio.run(bps.promote(AsyncMock(), MagicMock(id=80), "data-purge"))
        assert out["ok"] is False and "cron" in out["error"]

    def test_no_prod_url_rejected(self):
        bps = BatchPromoteService()
        prod_bj = MagicMock(schedule_expr="0 4 * * *", suggested_cron=None, batch_size=100)
        dev_bj = MagicMock(dev_verified_at="2026-06-11")
        with patch.object(bps, "_config", return_value=FULL_CFG), self._svc_patch() as s, \
             patch("app.services.batch_promote_service.batch_scheduler_service") as bss:
            s.get_batch_job = AsyncMock(side_effect=lambda db, pid, env, job: prod_bj if env == "prod" else dev_bj)
            bss._prod_base_url = AsyncMock(return_value=None)
            out = asyncio.run(bps.promote(AsyncMock(), MagicMock(id=80), "data-purge"))
        assert out["ok"] is False and "prod URL" in out["error"]

    def test_success_creates_schedule_and_marks_promoted(self):
        bps = BatchPromoteService()
        prod_bj = MagicMock(schedule_expr="0 4 * * *", suggested_cron=None, batch_size=100)
        dev_bj = MagicMock(dev_verified_at="2026-06-11")
        with patch.object(bps, "_config", return_value=FULL_CFG), \
             patch.object(bps, "_upsert_schedule") as upsert, \
             self._svc_patch() as s, \
             patch("app.services.batch_promote_service.batch_scheduler_service") as bss:
            s.get_batch_job = AsyncMock(side_effect=lambda db, pid, env, job: prod_bj if env == "prod" else dev_bj)
            s.get_or_create_cron_secret = AsyncMock(return_value="secret-xyz")
            s.mark_promoted = AsyncMock(return_value=prod_bj)
            bss._prod_base_url = AsyncMock(return_value="https://foo.apps.jan2s.ai")
            out = asyncio.run(bps.promote(AsyncMock(), MagicMock(id=80), "data-purge"))
        assert out["ok"] is True
        assert out["schedule_name"] == "jang2su-batch-80-data-purge"
        assert out["eb_cron"] == "cron(0 4 * * ? *)"
        upsert.assert_called_once()
        # Target Input에 prod_url·cron_secret·factory_base가 들어갔는지
        _, name, ebc, payload = upsert.call_args[0]
        assert payload["prod_url"] == "https://foo.apps.jan2s.ai"
        assert payload["cron_secret"] == "secret-xyz"
        assert payload["factory_base"] == "http://10.0.130.22:8888"
        s.mark_promoted.assert_awaited_once()


class TestUnpromote:
    def test_success_deletes_and_marks(self):
        bps = BatchPromoteService()
        with patch.object(bps, "_config", return_value=FULL_CFG), \
             patch.object(bps, "_delete_schedule") as dele, \
             patch("app.services.batch_promote_service.svc") as s:
            s.mark_unpromoted = AsyncMock(return_value=MagicMock())
            out = asyncio.run(bps.unpromote(AsyncMock(), MagicMock(id=80), "data-purge"))
        assert out["ok"] is True
        dele.assert_called_once()
        s.mark_unpromoted.assert_awaited_once()
