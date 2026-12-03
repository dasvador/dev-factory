"""P2-4: prod 승격 — EventBridge Scheduler 스케줄 생성(cron → jang2su-batch-runner Lambda).

승격하면 prod 잡이 **자율 스케줄**(팩토리 독립)로 돈다. 게이트:
  - dev 검증✅ (dev_verified_at) — 파괴적 잡 보호
  - prod 엔드포인트 live✅ (prod URL 해석 가능 = 배포됨)
  - cron(schedule_expr/suggested) 설정됨

boto3로 EventBridge Scheduler를 호출하므로 **팩토리에 AWS 권한(EC2 instance role)이 필요**하다
(현재 EC2엔 자격증명 없음 — P2 프로비저닝에서 instance role 부여).

설정(app_settings, 프로비저닝 후 채움):
  batch_lambda_arn          : jang2su-batch-runner Lambda ARN (스케줄 target)
  batch_scheduler_role_arn  : EventBridge Scheduler → Lambda invoke IAM role ARN
  factory_base_url          : Lambda가 결과를 보고할 팩토리 base (예: http://10.0.130.22:8888)
  batch_aws_region          : 기본 ap-northeast-1
"""
import asyncio
import json
import logging
import re

from app.project_settings import project_settings_service as svc
from app.services.batch_scheduler_service import batch_scheduler_service
from app.services.file_storage_service import FileStorageService

logger = logging.getLogger(__name__)

_REQUIRED_CONFIG = ("batch_lambda_arn", "batch_scheduler_role_arn", "factory_base_url")
_DEFAULT_REGION = "ap-northeast-1"


class BatchPromoteService:
    # ----- 설정 -----
    @staticmethod
    def _config() -> dict:
        fs = FileStorageService()
        return {k: fs.get_setting(k) for k in (
            "batch_lambda_arn", "batch_scheduler_role_arn", "factory_base_url", "batch_aws_region",
        )}

    # ----- cron 변환 (unix 5필드 → EventBridge cron) -----
    @staticmethod
    def eb_cron(expr5: str) -> str:
        """unix cron(분 시 일 월 요일) → EventBridge `cron(분 시 일 월 요일 연도)`.
        EventBridge는 일(DoM)·요일(DoW) 중 정확히 하나가 `?`여야 한다. unix는 둘 다 `*` 허용.
        요일 지정 시 unix(0-6, 0=일) → AWS(1-7, 1=일)로 +1 변환."""
        p = expr5.strip().split()
        if len(p) != 5:
            raise ValueError(f"cron은 5필드여야 함: {expr5!r}")
        minute, hour, dom, mon, dow = p
        if dow in ("*", "?"):
            # 요일 와일드카드 → DoW를 ?로, DoM은 그대로
            return f"cron({minute} {hour} {dom} {mon} ? *)"
        # 요일 지정 → DoM은 ?, DoW는 AWS 인덱스로 변환
        dow_aws = re.sub(r"\d+", lambda m: str((int(m.group()) % 7) + 1), dow)
        return f"cron({minute} {hour} ? {mon} {dow_aws} *)"

    @staticmethod
    def schedule_name(project_id: int, job: str) -> str:
        safe = re.sub(r"[^a-zA-Z0-9-]", "-", job)[:48]
        return f"jang2su-batch-{project_id}-{safe}"

    # ----- boto3 (동기) — asyncio.to_thread로 호출 -----
    def _upsert_schedule(self, cfg: dict, name: str, eb_cron: str, payload: dict) -> None:
        import boto3
        client = boto3.client("scheduler", region_name=cfg.get("batch_aws_region") or _DEFAULT_REGION)
        args = dict(
            Name=name,
            ScheduleExpression=eb_cron,
            ScheduleExpressionTimezone="Asia/Seoul",
            FlexibleTimeWindow={"Mode": "OFF"},
            Target={
                "Arn": cfg["batch_lambda_arn"],
                "RoleArn": cfg["batch_scheduler_role_arn"],
                "Input": json.dumps(payload),
            },
            State="ENABLED",
        )
        try:
            client.create_schedule(**args)
        except client.exceptions.ConflictException:
            client.update_schedule(**args)  # 이미 있으면 갱신(멱등)

    def _delete_schedule(self, cfg: dict, name: str) -> None:
        import boto3
        client = boto3.client("scheduler", region_name=cfg.get("batch_aws_region") or _DEFAULT_REGION)
        try:
            client.delete_schedule(Name=name)
        except client.exceptions.ResourceNotFoundException:
            pass  # 이미 없음 — 멱등

    def _set_state(self, cfg: dict, name: str, state: str) -> None:
        import boto3
        client = boto3.client("scheduler", region_name=cfg.get("batch_aws_region") or _DEFAULT_REGION)
        sched = client.get_schedule(Name=name)
        client.update_schedule(
            Name=name,
            ScheduleExpression=sched["ScheduleExpression"],
            ScheduleExpressionTimezone=sched.get("ScheduleExpressionTimezone", "Asia/Seoul"),
            FlexibleTimeWindow=sched["FlexibleTimeWindow"],
            Target=sched["Target"],
            State=state,
        )

    # ----- 공개 API -----
    async def promote(self, db, project, job: str) -> dict:
        cfg = self._config()
        missing = [k for k in _REQUIRED_CONFIG if not cfg.get(k)]
        if missing:
            return {"ok": False, "error": f"AWS 설정 미완료: {', '.join(missing)} (프로비저닝 후 app_settings 등록)"}

        bj = await svc.get_batch_job(db, project.id, "prod", job)
        if bj is None:
            return {"ok": False, "error": f"prod 잡 '{job}' 미등록 — prod 배포 후 감지 필요"}
        dev = await svc.get_batch_job(db, project.id, "dev", job)
        if not (dev and dev.dev_verified_at):
            return {"ok": False, "error": "dev 검증 필요 (dev-verified 게이트)"}

        expr = (bj.schedule_expr or bj.suggested_cron
                or (dev.schedule_expr if dev else None) or (dev.suggested_cron if dev else None))
        if not expr:
            return {"ok": False, "error": "cron 미설정 — '스케줄 설정' 후 승격"}
        prod_url = await batch_scheduler_service._prod_base_url(project)
        if not prod_url:
            return {"ok": False, "error": "prod URL 해석 불가 (prod 미배포)"}
        try:
            ebc = self.eb_cron(expr)
        except Exception as e:
            return {"ok": False, "error": f"cron 변환 실패: {e}"}

        secret = await svc.get_or_create_cron_secret(db, project.id, "prod")
        name = self.schedule_name(project.id, job)
        payload = {
            "factory_base": cfg["factory_base_url"], "project_id": project.id, "job": job,
            "prod_url": prod_url, "cron_secret": secret, "dry_run": False, "batch_size": bj.batch_size,
        }
        try:
            await asyncio.to_thread(self._upsert_schedule, cfg, name, ebc, payload)
        except Exception as e:  # noqa: BLE001
            logger.warning("[promote] 스케줄 생성 실패 project=%s job=%s: %s", project.id, job, e)
            return {"ok": False, "error": f"EventBridge 스케줄 생성 실패: {e}"}

        await svc.mark_promoted(db, project.id, job, schedule_name=name, schedule_expr=expr)
        logger.info("[promote] prod 승격 완료 project=%s job=%s schedule=%s (%s)", project.id, job, name, ebc)
        return {"ok": True, "schedule_name": name, "eb_cron": ebc}

    async def unpromote(self, db, project, job: str) -> dict:
        cfg = self._config()
        name = self.schedule_name(project.id, job)
        try:
            await asyncio.to_thread(self._delete_schedule, cfg, name)
        except Exception as e:  # noqa: BLE001
            logger.warning("[promote] 스케줄 삭제 실패 project=%s job=%s: %s", project.id, job, e)
            return {"ok": False, "error": f"EventBridge 스케줄 삭제 실패: {e}"}
        await svc.mark_unpromoted(db, project.id, job)
        return {"ok": True}

    async def set_enabled(self, db, project, job: str, enabled: bool) -> dict:
        cfg = self._config()
        name = self.schedule_name(project.id, job)
        try:
            await asyncio.to_thread(self._set_state, cfg, name, "ENABLED" if enabled else "DISABLED")
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"EventBridge 상태 변경 실패: {e}"}
        await svc.set_prod_enabled(db, project.id, job, enabled)
        return {"ok": True, "enabled": enabled}


batch_promote_service = BatchPromoteService()
