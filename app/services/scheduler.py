import logging
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.cron import CronTrigger

from app.core.config import settings
from .instance_role import describe, runs_queue_jobs, runs_singleton_jobs
from .ticket_executor import ticket_executor
from .claude_service import claude_service
from .ci_worker_service import ci_worker

logger = logging.getLogger(__name__)

scheduler = AsyncIOScheduler(timezone="Asia/Seoul")


def setup_scheduler():
    """Register the jobs this instance's role is responsible for.

    ⚠️ Read `instance_role.py` before moving a job between the two groups. The split is
    not about load: the singleton jobs FILE TICKETS and RUN BUILDS, so a second instance
    firing them produces duplicate tickets and duplicate deploys, while the queue pump
    must run on every worker or that worker never picks up a ticket.
    """
    logger.info("Scheduler role: %s", describe())

    # --- queue: every worker instance ------------------------------------------
    if not runs_queue_jobs():
        logger.info("Ticket Executor NOT scheduled: role does not run the ticket queue")
    else:
        _add_queue_jobs()
    _add_local_jobs()
    if not runs_singleton_jobs():
        logger.info("Singleton jobs NOT scheduled (health check, browser test, code review, "
                    "monitors, cleanups): another instance owns them")
        return
    _add_singleton_jobs()


def _add_local_jobs():
    """This machine's own housekeeping — every instance sweeps its OWN scratch, so this
    group is not gated by the role. Leaving it to the scheduler instance would let each
    worker's temp dir grow forever (~800MB/day of jest caches, measured)."""
    scheduler.add_job(
        _subprocess_tmp_cleanup,
        trigger=CronTrigger(hour=3, minute=15),  # 03:15 KST — staggered from the two above
        id="subprocess_tmp_cleanup",
        name="Subprocess Temp Cleanup",
        replace_existing=True
    )
    logger.info("Subprocess Temp Cleanup scheduled daily at 03:15 KST")

    # Fleet heartbeat — every instance reports itself and its load, and reads back the
    # drain flag (worker_registry.py). Local by nature: it is THIS process's liveness.
    from .worker_registry import heartbeat, heartbeat_seconds
    scheduler.add_job(
        heartbeat,
        trigger=IntervalTrigger(seconds=heartbeat_seconds()),
        id="fleet_heartbeat",
        name="Fleet Heartbeat",
        replace_existing=True,
        coalesce=True,
    )
    logger.info("Fleet heartbeat scheduled every %d seconds", heartbeat_seconds())

    # CI containers a dead process on THIS host left running — a worker's are on its own
    # Docker daemon, so the scheduler instance alone could not reach them (ci_sandbox) — and
    # the host CI steps (Flutter) a dead process left running (host_ci_steps)
    from .ci_sandbox import sweep_interval_seconds
    from . import ci_sandbox, host_ci_steps, sdk_phase

    async def _sweep_ci_orphans():
        await ci_sandbox.sweep_orphans_periodic()
        await host_ci_steps.sweep_orphans()
        # and the SDK tool containers of a run whose process died (same lease race)
        await sdk_phase.sweep_orphan_tool_containers()
        # and the ledger rows such a process left `running` (llm_gateway.release_dead_owners)
        from . import llm_gateway
        await llm_gateway.release_dead_owners()
    scheduler.add_job(
        _sweep_ci_orphans,
        trigger=IntervalTrigger(seconds=sweep_interval_seconds()),
        id="ci_orphan_sweep",
        name="CI Orphan Container Sweep",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    logger.info("CI orphan container sweep scheduled every %d seconds", sweep_interval_seconds())


def _add_queue_jobs():
    # Ticket Executor - processes pending tickets
    scheduler.add_job(
        ticket_executor.process_pending_tickets,
        trigger=IntervalTrigger(seconds=settings.ticket_executor_interval),
        id="ticket_executor",
        name="Ticket Executor",
        replace_existing=True
    )
    logger.info(f"Ticket Executor scheduled every {settings.ticket_executor_interval} seconds")

    # CI Worker — claims PENDING CI requests (conditional UPDATE + lease, see ci_claim.py),
    # so it belongs to the queue group: pipelines spread across every worker.
    scheduler.add_job(
        ci_worker.check_and_process,
        trigger=IntervalTrigger(seconds=10),
        id="ci_worker",
        name="CI Worker",
        replace_existing=True
    )
    logger.info("CI Worker scheduled every 10 seconds")



def _add_singleton_jobs():
    # Autoscaler — queue length → worker count (autoscaler.py). A singleton: two of them
    # would each launch the missing workers. Off unless FACTORY_AUTOSCALE=on.
    from .autoscaler import AutoscaleConfig, autoscale_tick
    _as = AutoscaleConfig.from_env()
    if _as.enabled:
        scheduler.add_job(
            autoscale_tick,
            trigger=IntervalTrigger(seconds=_as.interval_seconds),
            id="autoscaler",
            name="Autoscaler",
            replace_existing=True,
            coalesce=True,
        )
        logger.info("Autoscaler scheduled every %ds (workers %d..%d, scale down after %ds idle)",
                    _as.interval_seconds, _as.min_workers, _as.max_workers, _as.scale_down_after_seconds)
    else:
        logger.info("Autoscaler NOT scheduled: FACTORY_AUTOSCALE is off")

    # Claude CLI Health Check - runs every hour on the hour
    scheduler.add_job(
        _claude_health_check_and_recover,
        trigger=CronTrigger(minute=1),
        id="claude_health_check",
        name="Claude CLI Health Check",
        replace_existing=True,
        # Run a missed hour on wake instead of skipping it: with the default 1 s grace, more
        # than half the hourly runs were dropped on the local Mac ("was missed by 0:14:01" —
        # 18 missed / 6 run on 10-31), so recovery (and an expired login) waited hours.
        misfire_grace_time=None,
        coalesce=True,
    )
    logger.info("Claude CLI Health Check scheduled every hour (minute=1)")

    # L5 Immune System Monitor - checks system health every 30 minutes
    scheduler.add_job(
        _immune_system_check,
        trigger=IntervalTrigger(minutes=30),
        id="immune_system",
        name="Immune System Monitor",
        replace_existing=True
    )
    logger.info("Immune System Monitor scheduled every 30 minutes")

    # Browser Test - automated E2E verification every 10 minutes. Local mode tests the
    # local deployments (deploy_mode.browser_test_target), so it runs there too.
    from .deploy_mode import browser_test_target, coolify_enabled, disabled_reason
    from .browser_test_service import browser_test_service
    if browser_test_target():
        scheduler.add_job(
            browser_test_service.run_once,
            trigger=IntervalTrigger(minutes=10),
            id="browser_test",
            name="Browser Test",
            replace_existing=True
        )
        logger.info("Browser Test scheduled every 10 minutes")
    else:
        logger.info("Browser Test NOT scheduled: %s", disabled_reason())

    # Code Review — reviews verified-but-unreviewed web projects on their CURRENT diff
    # and files [CODE REVIEW] tickets, but ONLY during the off-peak KST window and
    # drip-paced by free executor slots (so fixes don't compete with daytime work and
    # findings are never stale). Keyed off last_reviewed_commit != last_tested_commit.
    from .code_review_service import code_review_service
    scheduler.add_job(
        code_review_service.run_scheduled_review,
        trigger=IntervalTrigger(minutes=20),
        id="code_review",
        name="Code Review",
        replace_existing=True
    )
    logger.info("Code Review scheduled every 20 minutes (acts only during 00:00-03:00 KST)")

    # Review retrospective — learns from [CODE REVIEW] findings the fixer disputed and opens a
    # PR that changes only code_review_learned.md (review_retro_service). A singleton: two would
    # open two PRs. Off unless FACTORY_REVIEW_RETRO=on and FACTORY_REVIEW_RETRO_REPO is set.
    from .review_retro_service import RetroConfig, scheduled_review_retro
    _rr = RetroConfig.from_env()
    if _rr.schedulable:
        scheduler.add_job(
            scheduled_review_retro,
            trigger=CronTrigger(hour=4, minute=23),  # 04:23 KST — after the 00-03 review window
            id="review_retro",
            name="Review Retrospective",
            replace_existing=True,
            coalesce=True,
        )
        logger.info("Review Retrospective scheduled daily at 04:23 KST (repo %s, last %d days)", _rr.repo, _rr.days)
    else:
        logger.info("Review Retrospective NOT scheduled: FACTORY_REVIEW_RETRO is off or FACTORY_REVIEW_RETRO_REPO unset")

    # Lessons merge (lesson_merge.py, step 3a): pairs the embedding proposes, haiku judges, same
    # lessons are merged so the evidence count is the recurrence count. A singleton: two would judge
    # the same pairs twice. FACTORY_LESSON_MERGE=off.
    from . import lesson_merge
    if lesson_merge.enabled():
        scheduler.add_job(
            lesson_merge.scheduled_merge,
            trigger=CronTrigger(hour=4, minute=47),  # 04:47 KST — after the review retrospective
            id="lesson_merge",
            name="Lessons Merge",
            replace_existing=True,
            coalesce=True,
        )
        logger.info("Lessons Merge scheduled daily at 04:47 KST")
    else:
        logger.info("Lessons Merge NOT scheduled: FACTORY_LESSON_MERGE is off")

    # Lessons archive (lesson_archive.py, step 3b): a project candidate idle for 300 of its
    # project's tickets AND 90 days is archived (never deleted; the merge batch revives it).
    # After the merge, so tonight's merges count first. A singleton. FACTORY_LESSON_ARCHIVE=off.
    from . import lesson_archive
    if lesson_archive.enabled():
        scheduler.add_job(
            lesson_archive.scheduled_archive,
            trigger=CronTrigger(hour=5, minute=17),  # 05:17 KST — after the merge batch
            id="lesson_archive",
            name="Lessons Archive",
            replace_existing=True,
            coalesce=True,
        )
        logger.info("Lessons Archive scheduled daily at 05:17 KST")
    else:
        logger.info("Lessons Archive NOT scheduled: FACTORY_LESSON_ARCHIVE is off")

    # Lessons promotion (lesson_promote.py, step 3c): a lesson judged the same in different projects
    # of one stack is proposed as a stack lesson in a PR that changes only the promotion file — a
    # person approves by merging. A singleton: two would open two PRs. Off unless
    # FACTORY_LESSON_PROMOTE=on and FACTORY_LESSON_PROMOTE_REPO is set.
    from .lesson_promote import PromoteConfig, scheduled_promote
    _lp = PromoteConfig.from_env()
    if _lp.schedulable:
        scheduler.add_job(
            scheduled_promote,
            trigger=CronTrigger(hour=5, minute=37),  # 05:37 KST — after the merge and the archive
            id="lesson_promote",
            name="Lessons Promote",
            replace_existing=True,
            coalesce=True,
        )
        logger.info("Lessons Promote scheduled daily at 05:37 KST (repo %s)", _lp.repo)
    else:
        logger.info("Lessons Promote NOT scheduled: FACTORY_LESSON_PROMOTE is off or FACTORY_LESSON_PROMOTE_REPO unset")

    # Factory PR verification — tests / boot / review of an open factory PR in an isolated
    # container + throwaway DB, reported as a PR comment (factory_verify.py). A singleton: two
    # would verify and comment twice. Does nothing until FACTORY_PROJECT_ID is set.
    from .factory_verify import enabled as _factory_verify_enabled, run_once as _factory_verify_once
    if _factory_verify_enabled():
        scheduler.add_job(
            _factory_verify_once,
            trigger=IntervalTrigger(minutes=5),
            id="factory_verify",
            name="Factory PR Verification",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        logger.info("Factory PR Verification scheduled every 5 minutes")
    else:
        logger.info("Factory PR Verification NOT scheduled: FACTORY_VERIFY is off")

    # Applying merged factory PRs (factory_apply.py) — drains the fleet, restarts the factory on
    # the merged code through scripts/factory_apply.sh, rolls back if it comes up unhealthy. It
    # replaced the evolution canary monitor (its rollback `git reset --hard`ed a commit nothing
    # produced any more). A singleton: two would each restart the server. The first tick, a
    # minute after start, reports what the previous apply did.
    from . import factory_apply as _factory_apply
    if _factory_apply.enabled():
        from datetime import datetime, timedelta
        _factory_apply.note_boot_head()
        scheduler.add_job(
            _factory_apply.run_once,
            trigger=IntervalTrigger(minutes=2),
            next_run_time=datetime.now() + timedelta(seconds=60),
            id="factory_apply",
            name="Factory PR Apply",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        logger.info("Factory PR Apply scheduled every 2 minutes")
    else:
        logger.info("Factory PR Apply NOT scheduled: FACTORY_APPLY is off")

    # Ticket PRs of branch-flow projects (ticket_pr_watch.py, branch-flow.md step 2): the
    # repository's checks decide → fix ticket on the same branch / merge. A singleton: two would
    # each file the same fix ticket. Off with TICKET_PR_WATCH=off.
    from . import ticket_pr_watch as _pr_watch
    if _pr_watch.enabled():
        scheduler.add_job(
            _pr_watch.run_once,
            trigger=IntervalTrigger(minutes=2),
            id="ticket_pr_watch",
            name="Ticket PR Watch",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        logger.info("Ticket PR Watch scheduled every 2 minutes")

    # Semantic search index (semantic_search.py) — re-embeds only guide units / lessons whose
    # text changed. A singleton: Chroma's SQLite store takes ONE writer; every process reads.
    # First run a minute after start (a first build is hours with bge-m3, 2 threads), then every 10 min.
    from . import semantic_search as _semantic
    if _semantic.enabled():
        from datetime import datetime, timedelta
        scheduler.add_job(
            _semantic_index_sync,
            trigger=IntervalTrigger(minutes=10),
            id="semantic_index_sync",
            name="Semantic Index Sync",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now() + timedelta(seconds=60),
        )
        logger.info("Semantic Index Sync scheduled every 10 minutes (first run in 60 s)")
    else:
        logger.info("Semantic Index Sync NOT scheduled: FACTORY_SEMANTIC_SEARCH is off")

    # Question Attachment Cleanup - daily, deletes files older than 30 days
    scheduler.add_job(
        _question_attachment_cleanup,
        trigger=CronTrigger(hour=3, minute=7),  # 03:07 KST — off-peak, not :00/:30
        id="question_attachment_cleanup",
        name="Question Attachment Cleanup",
        replace_existing=True
    )
    logger.info("Question Attachment Cleanup scheduled daily at 03:07 KST")

    # Snapshot ref sweep — hourly: delete refs/factory/* no run can use any more (ticket_resume).
    # Not gated on FACTORY_TICKET_RESUME: refs pushed while it was on must still go.
    scheduler.add_job(
        _snapshot_ref_sweep,
        trigger=CronTrigger(minute=23),  # hourly at :23 — away from the :01 health check
        id="snapshot_ref_sweep",
        name="Snapshot Ref Sweep",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    logger.info("Snapshot Ref Sweep scheduled hourly at :23")

    # Chat (대화하기) Attachment Cleanup - daily, deletes files older than 30 days
    scheduler.add_job(
        _chat_attachment_cleanup,
        trigger=CronTrigger(hour=3, minute=11),  # 03:11 KST — off-peak, staggered from question cleanup
        id="chat_attachment_cleanup",
        name="Chat Attachment Cleanup",
        replace_existing=True
    )
    logger.info("Chat Attachment Cleanup scheduled daily at 03:11 KST")

    # Question Watchdog - fail questions stuck in PROCESSING beyond any legitimate runtime
    scheduler.add_job(
        _question_watchdog,
        trigger=IntervalTrigger(minutes=15),
        id="question_watchdog",
        name="Question Watchdog",
        replace_existing=True
    )
    logger.info("Question Watchdog scheduled every 15 minutes")

    # Prod Health Monitor — prod 앱 생존 확인, 상태가 바뀔 때만 텔레그램 알림.
    # 감시 대상(prod 박스) 밖인 팩토리에서 도는 것이 핵심이다 — 대상이 통째로 멈추는 유형의
    # 장애(2026-08-14, 21분 23초 무인지)는 대상 안의 감시로는 잡히지 않는다.
    from .prod_health_monitor import prod_health_monitor
    if coolify_enabled():
        scheduler.add_job(
            prod_health_monitor.run_once,
            trigger=IntervalTrigger(minutes=1),
            id="prod_health_monitor",
            name="Prod Health Monitor",
            replace_existing=True,
            # 확인은 asyncio.gather 로 동시에 돌지만, 느린 주기가 다음 주기를 통째로 스킵시키지
            # 않도록 여유를 둔다(기본 max_instances=1 이면 겹치는 순간 "Execution … skipped").
            max_instances=2,
            coalesce=True,
        )
        logger.info("Prod Health Monitor scheduled every 1 minute")
    else:
        logger.info("Prod Health Monitor NOT scheduled: %s", disabled_reason())


async def _semantic_index_sync():
    """Embedding is CPU work: run it off the event loop."""
    import asyncio
    from . import semantic_search
    extra = {}
    try:
        from . import lesson_service
        if lesson_service.read_enabled():
            extra[semantic_search.LESSONS] = await lesson_service.lesson_units()
    except Exception as e:  # noqa: BLE001 — guides still sync; lessons fall back to BM25
        logger.warning("[Semantic] could not load lessons for the index: %s", e)
    await asyncio.to_thread(semantic_search.sync_all, extra)


async def _question_watchdog():
    """Periodic sweep: fail questions stuck in PROCESSING beyond any legitimate runtime.

    Startup recovery (`recover_stuck_questions`) only covers server restarts; this covers
    a background task dying while the server keeps running (e.g. GC-destroyed task —
    Question #400), which would otherwise leave the row PROCESSING forever."""
    try:
        from app.api.questions import fail_stale_processing_questions
        await fail_stale_processing_questions(max_age_minutes=60)
    except Exception as e:
        logger.error(f"[QuestionWatchdog] Failed: {e}")


async def _chat_attachment_cleanup():
    """Daily cleanup: delete chat attachment files older than 30 days (by mtime).
    Conversation/message rows are preserved — only the persisted files are removed."""
    try:
        from app.services import conversation_service
        summary = await conversation_service.cleanup_old_attachments(older_than_days=30)
        if summary["deleted_files"] > 0:
            logger.info(
                f"[ChatCleanup] Deleted {summary['deleted_files']} file(s), "
                f"{summary['freed_mb']} MB freed, {summary['removed_dirs']} empty dir(s) removed"
            )
    except Exception as e:
        logger.error(f"[ChatCleanup] Failed: {e}")


async def _snapshot_ref_sweep():
    try:
        from app.services import ticket_resume
        await ticket_resume.sweep_refs()
    except Exception as e:  # noqa: BLE001
        logger.error(f"[Resume] snapshot ref sweep failed: {e}")


async def _question_attachment_cleanup():
    """Daily cleanup: delete attachment files from questions older than 30 days.
    The DB row is preserved — only files and the `attachments` field are cleared."""
    try:
        from app.services.question_attachment_storage import cleanup_old_attachments
        summary = await cleanup_old_attachments(older_than_days=30)
        if summary["cleaned_questions"] > 0:
            logger.info(
                f"[QuestionCleanup] Cleaned {summary['cleaned_questions']} question(s), "
                f"{summary['deleted_files']} file(s), {summary['freed_mb']} MB freed"
            )
    except Exception as e:
        logger.error(f"[QuestionCleanup] Failed: {e}")


async def _claude_health_check_and_recover():
    """Ping Claude CLI and recover FAILED tickets if healthy. An expired login pauses the
    fleet and alerts once (`cli_auth_watch`)."""
    try:
        from app.services import cli_auth_watch
        ok = (await cli_auth_watch.check(claude_service.ping_check)).ok
        if ok:
            count = await ticket_executor.recover_failed_tickets()
            if count > 0:
                logger.info(f"[HEALTH] Health check passed, recovered {count} failed ticket(s)")
            else:
                logger.info("[HEALTH] Health check passed, no failed tickets to recover")
        else:
            logger.warning("[HEALTH] Health check failed, skipping ticket recovery (will retry next hour)")
    except Exception as e:
        logger.error(f"[HEALTH] Health check error: {e}")


async def _subprocess_tmp_cleanup():
    """파이프라인 자식 프로세스의 임시물을 나이로 쓸어낸다.

    `TMPDIR` 을 디스크로 돌린 것(`post_commit_pipeline._child_env`)만으로는 RAM 문제만
    풀리고 **증가는 그대로**다 — jest 는 클론 경로마다 새 캐시를 만들고 아무도 치우지
    않는다(하루 약 800MB). 옮기기만 하면 tmpfs 7.8GB 대신 디스크 47GB 를 같은 속도로
    채울 뿐이라, 같은 병이 느리게 재발한다.

    ⚠️ **`SUBPROCESS_TMP_DIR` 안만 건드린다.** `/tmp` 를 쓸면 안 된다 — 거기엔 살아
    있는 캐시와 남의 산출물이 섞여 있다.
    """
    try:
        from app.core import workspace_paths

        removed = workspace_paths.cleanup_stale_subprocess_tmp()
        if removed:
            logger.info(f"[Cleanup] Removed {removed} stale subprocess temp entries")
    except Exception as e:
        logger.error(f"[Cleanup] Subprocess temp cleanup error: {e}")


async def _immune_system_check():
    """L5 Immune System: 이상징후를 감시해 **사람에게 알린다**(자동 수정 아님).

    ⚠️ 예전에는 여기서 evolution 프로젝트에 opus 티켓을 만들어 자가치유를 시도했다.
    폐기 근거는 `evolution_immune.send_anomaly_alert` 의 주석에 실측과 함께 있다.
    """
    try:
        from app.services.evolution_immune import evolution_immune

        metrics = await evolution_immune.collect_metrics()
        anomalies = await evolution_immune.detect_anomalies(metrics)

        if not anomalies:
            # ⚠️ 이 갈래에서 그냥 return 하면 **해소 통보가 영영 안 나간다** —
            #    발화만 있고 해소가 없으면 받는 쪽은 언제 끝났는지 모른다.
            await evolution_immune.clear_anomaly_alert(metrics)
            return

        logger.info(f"[IMMUNE] Detected {len(anomalies)} anomalies")

        if await evolution_immune.should_alert(anomalies):
            await evolution_immune.send_anomaly_alert(anomalies, metrics)

    except Exception as e:
        logger.error(f"[IMMUNE] Immune system check error: {e}")


def start_scheduler():
    """Start the scheduler"""
    if not scheduler.running:
        scheduler.start()
        logger.info("Scheduler started")


def stop_scheduler():
    """Stop the scheduler"""
    if scheduler.running:
        scheduler.shutdown()
        logger.info("Scheduler stopped")


def get_scheduler_status():
    """Get current scheduler status"""
    jobs = scheduler.get_jobs()
    return {
        "running": scheduler.running,
        "intervals": {
            "ticket_executor": settings.ticket_executor_interval
        },
        "executors": {
            "max_concurrent": settings.max_concurrent_executors,
            "active_count": ticket_executor.get_active_executor_count()
        },
        "jobs": [
            {
                "id": job.id,
                "name": job.name,
                "next_run_time": str(job.next_run_time) if job.next_run_time else None
            }
            for job in jobs
        ]
    }


def update_executor_interval(executor_type: str, interval: int):
    """Update the interval for a specific executor"""
    if interval < 1:
        raise ValueError("Interval must be at least 1 second")

    job_map = {
        "ticket": "ticket_executor",
        "ci": "ci_worker",
    }

    if executor_type not in job_map:
        raise ValueError(f"Invalid executor type: {executor_type}")

    job_id = job_map[executor_type]

    # Update settings
    if executor_type == "ticket":
        settings.ticket_executor_interval = interval

    # Reschedule the job
    scheduler.reschedule_job(
        job_id,
        trigger=IntervalTrigger(seconds=interval)
    )
    logger.info(f"{executor_type} executor interval updated to {interval} seconds")


def pause_ticket_executor():
    """Pause the ticket executor job (stops scheduled triggers)"""
    try:
        scheduler.pause_job("ticket_executor")
        logger.info("Ticket Executor job paused")
    except Exception as e:
        logger.error(f"Failed to pause Ticket Executor job: {e}")
        raise


def resume_ticket_executor():
    """Resume the ticket executor job (restarts scheduled triggers)"""
    try:
        scheduler.resume_job("ticket_executor")
        logger.info("Ticket Executor job resumed")
    except Exception as e:
        logger.error(f"Failed to resume Ticket Executor job: {e}")
        raise


def apply_initial_lock_state():
    """
    Apply initial lock state from file storage on server startup.
    If ticket_executor is locked, pause the scheduler job.
    Evolution restart locks are auto-cleared on startup to prevent stuck executor.
    """
    from app.services.file_storage_service import file_storage_service

    try:
        lock_data = file_storage_service.get_lock("ticket_executor")
        is_locked = lock_data.get("is_locked", False)
        reason = lock_data.get("locked_reason") or ""

        # Auto-clear evolution restart locks on startup
        # (evolution restart sets this lock, but server restart means evolution is complete)
        if is_locked and "evolution" in reason.lower():
            file_storage_service.set_lock("ticket_executor", False, None)
            logger.info("Applied initial lock state: Evolution lock auto-cleared on startup, Ticket Executor is unlocked, job active")
        elif is_locked:
            pause_ticket_executor()
            logger.info("Applied initial lock state: Ticket Executor is locked, job paused")
        else:
            logger.info("Applied initial lock state: Ticket Executor is unlocked, job active")
    except Exception as e:
        logger.error(f"Failed to apply initial lock state: {e}")
