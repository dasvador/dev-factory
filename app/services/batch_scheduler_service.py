"""배치 잡 스케줄러 서비스 — 비-AWS 부분 (감지 + 직접 실행).

팩토리가 배포된 앱의 cron 엔드포인트를 직접 HTTP 호출한다:
  - discover : GET  {base}/api/cron/manifest  → ps_batch_jobs 행 upsert + 엔드포인트 헬스
  - run_job  : POST {base}/api/cron/{job}       → 결과 저장. dev 성공 시 dev_verified_at 갱신

base_url:
  - dev : http://{dev_server_ip}:{3000 + project_id%300}  (browser_test와 동일 공식)
  - prod: https://...  (P2에서 EventBridge 승격과 함께 구현. 여기선 best-effort/None)

prod 스케줄(EventBridge → Lambda)은 P2. 이 서비스는 **dev 검증 + 수동 실행**을 담당한다.
인증은 (project, env)별 CRON_SECRET(Bearer) — project_settings가 발급·배포 주입한 값과 동일.
설계: infra/data-lifecycle-design.md
"""
import logging
import time
from typing import Optional, Tuple

import httpx

from app.models.ps_project_settings import get_kst_now
from app.project_settings import project_settings_service as svc
from app.services.coolify_service import CoolifyService
from app.services.file_storage_service import FileStorageService

logger = logging.getLogger(__name__)

_DISCOVER_TIMEOUT = 10.0
_RUN_TIMEOUT = 60.0   # 유계 배치 1회는 짧지만 여유


class BatchSchedulerService:
    # ----- URL 해석 -----
    @staticmethod
    def _dev_base_url(project_id: int) -> Optional[str]:
        dev_ip = FileStorageService().get_setting("dev_server_ip")
        if not dev_ip:
            return None
        port = CoolifyService.dev_port(project_id)
        return f"http://{dev_ip}:{port}"

    @staticmethod
    async def _prod_base_url(project) -> Optional[str]:
        """prod 공개 URL 해석. prod 앱은 공개(`{name}.apps.jan2s.ai`)라 팩토리(VPN 내부)가
        직접 호출 가능 → Coolify FQDN에서 해석한다(`prod_coolify_app_uuid`). 미배포/실패 → None."""
        uuid = getattr(project, "prod_coolify_app_uuid", None)
        if not uuid:
            return None
        try:
            app = await CoolifyService().get_application(uuid)
            fqdn = (app or {}).get("fqdn") or ""
            url = fqdn.split(",")[0].strip()  # Coolify는 다중 FQDN을 콤마로 보관
            if not url:
                return None
            return url if url.startswith("http") else f"https://{url}"
        except Exception as e:  # noqa: BLE001 — 해석 실패가 호출자를 막지 않게 None 반환
            logger.warning("[batch] prod url 해석 실패 project=%s: %s", project.id, e)
            return None

    async def _base_url(self, project, environment: str) -> Optional[str]:
        if environment == "dev":
            return self._dev_base_url(project.id)
        if environment == "prod":
            return await self._prod_base_url(project)
        return None

    # ----- HTTP (테스트에서 모킹하기 쉽게 분리) -----
    async def _get_json(self, url: str, secret: str, timeout: float) -> Tuple[int, object]:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(url, headers={"Authorization": f"Bearer {secret}"})
            try:
                body = resp.json()
            except Exception:
                body = resp.text
            return resp.status_code, body

    async def _post_json(self, url: str, secret: str, payload: dict, timeout: float) -> Tuple[int, object]:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                url, headers={"Authorization": f"Bearer {secret}"}, json=payload
            )
            try:
                body = resp.json()
            except Exception:
                body = resp.text
            return resp.status_code, body

    # ----- 감지 (manifest) -----
    async def discover(self, db, project, environment: str) -> dict:
        """배포 앱의 /api/cron/manifest를 읽어 잡을 upsert. 운영값은 보존, 메타만 갱신."""
        base = await self._base_url(project, environment)
        if not base:
            return {"ok": False, "error": "base_url 없음 (dev_server_ip 미설정 또는 미배포)", "discovered": 0}
        secret = await svc.get_or_create_cron_secret(db, project.id, environment)
        url = f"{base}/api/cron/manifest"
        try:
            status, body = await self._get_json(url, secret, _DISCOVER_TIMEOUT)
        except Exception as e:
            logger.warning("[batch] discover 실패 project=%s env=%s: %s", project.id, environment, e)
            return {"ok": False, "error": f"엔드포인트 도달 실패: {e}", "discovered": 0}

        if status != 200 or not isinstance(body, list):
            return {"ok": False, "error": f"manifest 응답 비정상 (status={status})", "discovered": 0}

        jobs = []
        for entry in body:
            if not isinstance(entry, dict) or not entry.get("job"):
                continue
            job = str(entry["job"])
            await svc.upsert_batch_job_meta(
                db, project.id, environment, job,
                description=entry.get("desc") or entry.get("description"),
                destructive=bool(entry.get("destructive", False)),
                suggested_cron=entry.get("suggestedCron") or entry.get("suggested_cron"),
                endpoint_health="ok",
            )
            jobs.append(job)
        return {"ok": True, "discovered": len(jobs), "jobs": jobs}

    # ----- 실행 (dev 검증 / 수동) -----
    async def run_job(
        self, db, project, environment: str, job: str, dry_run: bool, trigger: str = "manual"
    ) -> dict:
        """{base}/api/cron/{job} POST. 결과를 last_result에 저장 + 실행 이력(ps_batch_runs)에 1행.
        dev 성공 시 dev_verified_at 갱신 (파괴적 잡은 실제 실행이어야 검증, aborted는 불인정)."""
        bj = await svc.get_batch_job(db, project.id, environment, job)
        if bj is None:
            return {"ok": False, "error": f"잡 '{job}' 미등록 ({environment}). 먼저 감지 필요"}
        base = await self._base_url(project, environment)
        if not base:
            return {"ok": False, "error": "base_url 없음 (dev_server_ip 미설정 또는 미배포)"}
        secret = await svc.get_or_create_cron_secret(db, project.id, environment)
        url = f"{base}/api/cron/{job}"
        payload = {"job": job, "dry_run": dry_run, "batch_size": bj.batch_size}

        started_at = get_kst_now()
        t0 = time.monotonic()
        try:
            status, body = await self._post_json(url, secret, payload, _RUN_TIMEOUT)
        except Exception as e:
            dur = int((time.monotonic() - t0) * 1000)
            logger.warning("[batch] run 실패 project=%s env=%s job=%s: %s", project.id, environment, job, e)
            await svc.record_batch_run_history(
                db, project.id, environment, job, trigger=trigger, dry_run=dry_run,
                status="fail", started_at=started_at, finished_at=get_kst_now(),
                duration_ms=dur, error=f"엔드포인트 도달 실패: {e}",
            )
            return {"ok": False, "error": f"엔드포인트 도달 실패: {e}"}

        dur = int((time.monotonic() - t0) * 1000)
        success = status == 200 and isinstance(body, dict)
        result = body if isinstance(body, dict) else {"status": status, "raw": body}
        result["_http_status"] = status
        result["_dry_run"] = dry_run
        aborted = isinstance(body, dict) and bool(body.get("aborted"))
        run_status = "aborted" if aborted else ("success" if success else "fail")

        # dev 검증: 성공 + 미중단 + (비파괴거나 실제실행) → dev_verified_at 갱신
        mark_dev_verified = (
            success and not aborted and environment == "dev"
            and ((not bj.destructive) or (not dry_run))
        )
        await svc.record_batch_run(
            db, project.id, environment, job, result, mark_dev_verified=mark_dev_verified
        )
        await svc.record_batch_run_history(
            db, project.id, environment, job, trigger=trigger, dry_run=dry_run,
            status=run_status, started_at=started_at, finished_at=get_kst_now(),
            duration_ms=dur, result=result, error=(None if success else f"http {status}"),
        )
        return {"ok": success, "status": status, "result": result, "dev_verified": mark_dev_verified}

    # ----- dev 자동 스케줄 (팩토리 APScheduler. prod는 EventBridge, 여기 무관) -----
    DEV_CRON_PREFIX = "devbatch:"

    async def sync_dev_schedules(self) -> int:
        """ps_batch_jobs의 `environment='dev' AND enabled=1` 잡들을 각자의 cron으로
        APScheduler에 (재)등록한다. enabled/schedule 변경 시 + 기동 시 호출.
        (prod는 EventBridge가 담당하므로 여기서 다루지 않는다.)"""
        from apscheduler.triggers.cron import CronTrigger
        from sqlalchemy import select
        from app.models import async_session_maker
        from app.models.ps_batch_jobs import PsBatchJob
        try:
            from app.services.scheduler import scheduler
        except Exception as e:  # noqa: BLE001
            logger.warning("[batch] dev 스케줄 동기화 불가(scheduler 미가용): %s", e)
            return 0
        # 기존 devbatch 잡 제거
        for j in list(scheduler.get_jobs()):
            if j.id and j.id.startswith(self.DEV_CRON_PREFIX):
                try:
                    scheduler.remove_job(j.id)
                except Exception:  # noqa: BLE001
                    pass
        try:
            async with async_session_maker() as db:
                rows = list((await db.execute(
                    select(PsBatchJob).where(
                        PsBatchJob.environment == "dev",
                        PsBatchJob.enabled == True,  # noqa: E712
                    )
                )).scalars().all())
        except Exception as e:  # noqa: BLE001
            logger.warning("[batch] dev 스케줄 로드 실패: %s", e)
            return 0
        n = 0
        for r in rows:
            expr = (r.schedule_expr or r.suggested_cron or "").strip()
            if not expr:
                continue
            try:
                trig = CronTrigger.from_crontab(expr, timezone=r.timezone or "Asia/Tokyo")
            except Exception as e:  # noqa: BLE001
                logger.warning("[batch] dev cron 파싱 실패 project=%s job=%s expr=%r: %s",
                               r.project_id, r.job, expr, e)
                continue
            scheduler.add_job(
                self._dev_cron_fire, trigger=trig,
                id=f"{self.DEV_CRON_PREFIX}{r.project_id}:{r.job}",
                args=[r.project_id, r.job], replace_existing=True,
                misfire_grace_time=300, coalesce=True, max_instances=1,
            )
            n += 1
        logger.info("[batch] dev 스케줄 동기화 완료: dev cron 잡 %d개 등록", n)
        return n

    async def _dev_cron_fire(self, project_id: int, job: str) -> None:
        """dev cron 발화 — dev 엔드포인트를 실제삭제 모드로 호출(정해진 시각 자동 실행)."""
        from sqlalchemy import select
        from app.models import async_session_maker, Project
        # 전역 일시정지(admin 락) 지원
        try:
            lock = FileStorageService().get_lock("batch_dev_cron")
            if lock and lock.get("is_locked"):
                logger.info("[batch] dev cron 잠금 — skip project=%s job=%s", project_id, job)
                return
        except Exception:  # noqa: BLE001
            pass
        try:
            async with async_session_maker() as db:
                project = (await db.execute(
                    select(Project).where(Project.id == project_id)
                )).scalar_one_or_none()
                if project is None:
                    return
                logger.info("[batch] dev cron 발화 project=%s job=%s", project_id, job)
                await self.run_job(db, project, "dev", job, dry_run=False, trigger="cron")
        except Exception as e:  # noqa: BLE001
            logger.warning("[batch] dev cron 실행 실패 project=%s job=%s: %s", project_id, job, e)


batch_scheduler_service = BatchSchedulerService()
