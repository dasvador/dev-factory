"""CI Worker Service - 테스트 자동 실행"""

import asyncio
import logging
import os
import shutil
from datetime import datetime
from typing import Optional, Set

from sqlalchemy import select, and_

from app.core import workspace_paths
from app.services import ci_claim
from app.services.ticket_claim import claim_lock, renew_interval_seconds
from app.models import async_session_maker, CITestRequest, CITestResult, Project, Ticket, TicketStatus
from app.models.deployment import Deployment

logger = logging.getLogger(__name__)

# Was `os.path.abspath("ci_workspace")` — i.e. CWD-relative, which in practice put the
# CI clones inside the factory repo, so the post-commit pipeline's Claude calls paid the
# same ancestor-CLAUDE.md tax as ticket execution (app/core/workspace_paths.py).
CI_WORKSPACE_DIR = str(workspace_paths.CI_WORKSPACE_DIR)
os.makedirs(CI_WORKSPACE_DIR, exist_ok=True)

# How many post-commit pipelines may be IN FLIGHT at once.
#
# `_process_pending_requests` claims up to 5 PENDING rows per poll and fires each into
# its own task, with nothing bounding how many run concurrently. Each one is a clone +
# `npm install` + a full test run, so the peak was `5 x (install + jest workers)` on a
# 4 vCPU / 16 GiB host with **no swap**. That ceiling was theoretical until the Unit
# Test step actually started executing (PR #167 — before it, every run reported SKIP,
# so the cost of a pipeline was much lower and this was never exercised).
#
# The 5-row batch is deliberately left alone: claiming work and running it are separate
# concerns, and the queue should keep draining in order. The semaphore is what makes the
# extra claims *wait* instead of piling on. Paired with post_commit_pipeline's
# JEST_MAX_WORKERS; either one alone still permits the bad case.
PIPELINE_CONCURRENCY = 2


class CIWorker:
    """CI Worker - 테스트 자동 실행"""

    def __init__(self, poll_interval: int = 10):
        self.poll_interval = poll_interval
        self.running = False
        self._task: Optional[asyncio.Task] = None
        self._processing_requests: Set[int] = set()
        # Created lazily: a Semaphore binds to the running loop, and CIWorker is
        # constructed at import time (module-level singleton) — before the app's loop
        # exists. Building it here would bind it to the wrong loop, or none at all.
        self._pipeline_sem: Optional[asyncio.Semaphore] = None
        # (project_id, failed_ticket_id) pairs already warned about, so a persistent
        # deploy-hold is logged once per blocking ticket instead of every poll cycle.
        self._deploy_hold_warned: Set = set()
        # Who this instance is when it claims a CI request (same id the ticket claim uses).
        from app.services.ticket_claim import worker_id as _worker_id
        self.worker_id: str = _worker_id()

    @staticmethod
    def _blocking_failure(latest_completed, failed_tickets):
        """Return the FAILED ticket that should hold the deploy, or None.

        A deploy is held ONLY when a FAILED ticket is NEWER than the latest
        completed ticket — i.e. the project's most recent state is a failure.
        An older/unrelated failure that the latest completion supersedes must
        NOT block deploying the newer, successfully-completed work.

        ``failed_tickets`` is expected newest-first; the newest blocking failure
        is returned.

        ⚠️ 판정 본체는 ``app/services/failure_gate.blocking_failure`` 로 옮겼다. 이 규칙이
        옳다는 것은 여기서 먼저 증명됐지만(PR #118), 같은 "FAILED 면 무조건 차단" 로직이
        브라우저 테스트·코드 리뷰·대시보드에 그대로 남아 프로젝트를 잠그고 있었다. 규칙이
        네 곳에서 갈라지지 않도록 한 곳에 두고 여기서는 위임만 한다(동작 동일).
        """
        from app.services.failure_gate import blocking_failure
        return blocking_failure(latest_completed, failed_tickets)

    async def start(self):
        """Start CI worker"""
        self.running = True
        await self._recover_stuck_requests()
        logger.info("CI Worker started")

    async def _renew_ci_lease_until_done(self, request_id: int) -> None:
        """Hold the claim while the pipeline runs (clone + install + test + build can take
        many minutes). If this loop stops, the lease expires and another instance requeues
        the request — which is the point."""
        interval = renew_interval_seconds()
        try:
            while True:
                await asyncio.sleep(interval)
                async with async_session_maker() as db:
                    held = await ci_claim.renew_lease(db, request_id, owner=self.worker_id)
                if not held:
                    logger.info(f"[CI] request {request_id}: lease no longer held by {self.worker_id} — stopping renewal")
                    return
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — a renewal failure must not kill the pipeline
            logger.warning(f"[CI] request {request_id}: lease renewal stopped on error: {e}")

    async def _recover_stuck_requests(self):
        """Reset CI requests stuck in TESTING back to PENDING (e.g. after a restart).

        ⚠️ Only rows this instance may speak for: its own claims, rows from before the
        claim columns existed, and expired leases. A `TESTING` row held by ANOTHER live
        instance is a running pipeline — resetting it hands the same commit to a second one.
        """
        try:
            async with async_session_maker() as db:
                result = await db.execute(
                    select(CITestRequest).where(CITestRequest.status == "TESTING")
                )
                all_testing = result.scalars().all()
                now = datetime.now()
                stuck = [r for r in all_testing
                         if ci_claim.recoverable_on_startup(r, owner=self.worker_id, now=now)]
                skipped = len(all_testing) - len(stuck)
                if skipped:
                    logger.info("[CI] left %d TESTING request(s) alone: claimed by another live instance", skipped)
                if not stuck:
                    return
                for req in stuck:
                    req.status = "PENDING"
                    req.executor_owner = None
                    req.lease_expires_at = None
                    logger.info(f"[CI] Recovered stuck CI request #{req.id} (project {req.project_id}) from TESTING to PENDING")
                await db.commit()
                logger.info(f"[CI] Recovered {len(stuck)} stuck CI request(s)")
        except Exception as e:
            logger.error(f"[CI] Failed to recover stuck requests: {e}")

    async def stop(self):
        """Stop CI worker"""
        self.running = False
        if self._task:
            self._task.cancel()
        logger.info("CI Worker stopped")

    async def check_and_process(self):
        """Check for pending CI requests and process them"""
        if not self.running:
            return

        try:
            # A worker that died mid-pipeline left its request in TESTING; the lease
            # expiring is the only safe signal that nobody is running it (ci_claim.py).
            async with async_session_maker() as db:
                await ci_claim.reclaim_expired(db)
            await self._check_ticket_completion()
            await self._process_pending_requests()
        except Exception as e:
            logger.error(f"CI Worker error: {e}")

    async def _check_ticket_completion(self):
        """Check if tickets are completed and auto-create CI requests"""
        async with async_session_maker() as db:
            # ⚠️ "does this project already have an active request?" is read-then-insert:
            # two instances would each create one for the same commit and the pipeline would
            # run twice. This lock makes the DECISION exclusive and is held for the scan only,
            # never for a pipeline (same shape as the ticket selection lock).
            async with claim_lock(db, name=ci_claim.CREATE_LOCK_NAME) as held:
                if not held:
                    logger.debug("[CI] another instance is creating CI requests — skipping this tick")
                    return
                # Find active projects with completed tickets and no pending CI
                projects_result = await db.execute(
                    select(Project).where(Project.is_active == True)
                )
                projects = projects_result.scalars().all()

                from app.core.identity import is_factory_project
                for project in projects:
                    # 🔴 The factory's own tickets end at a PR branch; this pipeline clones the
                    # project's branch, so it would test (and deploy) code without the change.
                    # Verification of a factory PR belongs to the PR, not here.
                    if is_factory_project(project.id):
                        continue
                    # Same for a branch-flow project (ticket_branch.py): its tickets end on their
                    # own branches + PRs, and the repository's own CI checks the PR.
                    if getattr(project, "branch_flow", False) is True:
                        continue
                    # Check if there are active CI requests
                    ci_result = await db.execute(
                        select(CITestRequest).where(
                            and_(
                                CITestRequest.project_id == project.id,
                                CITestRequest.status.in_(["PENDING", "TESTING"])
                            )
                        )
                    )
                    if ci_result.scalars().first():
                        continue

                    # ⚠️ **There is deliberately no "the queue is busy → skip" gate here.**
                    # There used to be one (any PROCESSING/REGISTERED ticket on this project
                    # meant no CI request at all), and it was **a deploy rule policing the
                    # tests**. Deploy is batched — that part is correct and unchanged — but the
                    # rule lives in `post_commit_pipeline.run`, which re-reads the pending
                    # tickets in a **fresh session** and defers the deploy step by itself
                    # (`_pending_ticket_ids` / `deferral_message`). The copy here added nothing
                    # to deploy and silently took the unit test and the build down with it.
                    #
                    # What it cost, measured 2026-08-23..30: the pipeline ran for **77% of
                    # p70's committed tickets and 56% of p71's** — under continuous
                    # registration the queue never empties, so commits went in unmeasured and
                    # the next run that did happen inherited all of them. One p71 run covered
                    # **11 tickets** (`#3655..#3665`) and charged its 4 new failing suites to
                    # `#3665`. The auto-bugs then name the real culprit in their own solution
                    # text (`#3724` → `#3721`/`#3722`, `#3794` → `#3787`) while being filed
                    # against the ticket that merely ran next.
                    #
                    # ⚠️ Removing it does **not** raise peak load: `PIPELINE_CONCURRENCY` (2)
                    # is what bounds concurrent jest runs, and that is untouched. What rises is
                    # the duty cycle — the run count moves toward one per committed ticket,
                    # which is the point.

                    # Check for newly completed tickets since last CI
                    last_ci = await db.execute(
                        select(CITestRequest).where(
                            CITestRequest.project_id == project.id
                        ).order_by(CITestRequest.created_at.desc()).limit(1)
                    )
                    last_ci_req = last_ci.scalars().first()
                    last_ci_time = last_ci_req.created_at if last_ci_req else datetime.min

                    new_completed = await db.execute(
                        select(Ticket).where(
                            and_(
                                Ticket.project_id == project.id,
                                Ticket.status == TicketStatus.COMPLETED,
                                Ticket.updated_time > last_ci_time,
                            )
                        ).order_by(Ticket.updated_time.desc())
                    )
                    covered = new_completed.scalars().all()
                    latest_completed = covered[0] if covered else None
                    if not latest_completed:
                        continue

                    # Check for failed tickets. A FAILED ticket only holds the deploy if it
                    # is NEWER than the latest completed ticket — i.e. the project's most
                    # recent state is a failure. An older/unrelated failure that the latest
                    # completion supersedes must NOT block deploying the newer, successfully
                    # completed work. (Previously ANY failure since the last CI blocked the
                    # deploy, silently stranding good commits — e.g. a loop-dismissed bug
                    # ticket held back an unrelated fix that had already completed & pushed.)
                    failed_result = await db.execute(
                        select(Ticket).where(
                            and_(
                                Ticket.project_id == project.id,
                                Ticket.status == TicketStatus.FAILED,
                                Ticket.updated_time > last_ci_time,
                            )
                        ).order_by(Ticket.updated_time.desc())
                    )
                    failed_tickets = failed_result.scalars().all()
                    blocking = self._blocking_failure(latest_completed, failed_tickets)
                    if blocking is not None:
                        warn_key = (project.id, blocking.id)
                        if warn_key not in self._deploy_hold_warned:
                            self._deploy_hold_warned.add(warn_key)
                            logger.warning(
                                f"[CI] Deploy held for project {project.name} (id={project.id}): "
                                f"unresolved FAILED ticket #{blocking.id} is newer than the latest "
                                f"completed ticket #{latest_completed.id}. Cancel/resolve #{blocking.id} "
                                f"to allow the deploy to proceed."
                            )
                        continue
                    # A deploy is proceeding for this project — clear any stale hold-warnings
                    # so a future block re-warns instead of being silently suppressed.
                    self._deploy_hold_warned = {
                        k for k in self._deploy_hold_warned if k[0] != project.id
                    }

                    # Create CI request with actual commit info from the latest completed ticket
                    ci_request = CITestRequest(
                        project_id=project.id,
                        commit_hash=latest_completed.commit_hash or "HEAD",
                        commit_url=latest_completed.commit_url,
                        status="PENDING",
                    )
                    db.add(ci_request)
                    await db.commit()
                    # ⚠️ **Say how many tickets this run answers for, and name them.** One run
                    # covering N tickets is exactly the condition under which a bug ticket gets
                    # filed against the wrong one, and until now nothing recorded it — the
                    # 2026-08-30 investigation had to reconstruct it by joining log timestamps
                    # against `tickets.commit_hash`. A count alone would not have been enough
                    # (that is the lesson `deferral_message` already carries): the ids are what
                    # let a later reader check whether the attribution was right.
                    # ⚠️ 목록에 상한을 둔다. 직전 CI 요청이 없으면 `last_ci_time` 이
                    # `datetime.min` 이라 `covered` 가 그 프로젝트의 **완료 티켓 전량**이 된다
                    # (지금 노출은 없다 — 활성 프로젝트가 전부 CI 이력을 갖고 있다). 상한이
                    # 없으면 신규 프로젝트의 첫 요청 한 줄이 로그를 통째로 먹는다.
                    # `_extract_diff` 의 파일 목록과 같은 관용구다: 앞부분 + 「외 N개」.
                    _LIST_MAX = 20
                    shown = list(reversed(covered))[:_LIST_MAX]
                    logger.info(
                        "[CI] Auto-created CI request for project %s (id=%d) covering %d "
                        "completed ticket(s): %s",
                        project.name, project.id, len(covered),
                        ", ".join("#%d" % t.id for t in shown)
                        + (" … 외 %d개" % (len(covered) - _LIST_MAX)
                           if len(covered) > _LIST_MAX else ""),
                    )

    async def _process_pending_requests(self):
        """Process pending CI requests"""
        from app.services import worker_registry
        if worker_registry.is_draining():
            return      # draining: claim nothing new (worker_registry.py)
        async with async_session_maker() as db:
            result = await db.execute(
                select(CITestRequest).where(
                    CITestRequest.status == "PENDING"
                ).order_by(CITestRequest.created_at).limit(5)
            )
            pending = result.scalars().all()

        for request in pending:
            if request.id in self._processing_requests:
                continue
            self._processing_requests.add(request.id)
            asyncio.create_task(self._run_pipeline_guarded(request.id))

    async def _run_pipeline_guarded(self, request_id: int):
        """Run one pipeline, waiting for a free slot first (see PIPELINE_CONCURRENCY).

        The request stays in `_processing_requests` while it waits, so the next poll
        does not re-claim it and the queue does not grow a duplicate task per cycle.
        """
        if self._pipeline_sem is None:
            self._pipeline_sem = asyncio.Semaphore(PIPELINE_CONCURRENCY)
        if self._pipeline_sem.locked():
            logger.info(
                f"CI request {request_id} waiting for a pipeline slot "
                f"(limit {PIPELINE_CONCURRENCY})"
            )
        async with self._pipeline_sem:
            await self._process_single_request(request_id)

    async def _process_single_request(self, request_id: int):
        """Process a single CI request using PostCommitPipeline.

        Workflow: Unit Test → Build → Code Review → Deploy
        """
        from app.services.post_commit_pipeline import post_commit_pipeline

        workspace_dir = None
        lease_task = None
        from app.services import worker_registry
        if worker_registry.is_draining():
            # queued in memory before the drain started — leave it PENDING for a sibling
            self._processing_requests.discard(request_id)
            return
        try:
            # The claim is a CONDITIONAL UPDATE, so the database decides who runs this
            # request. The old SELECT-then-write here was labelled "Atomic claim" but was
            # not: between the two statements another instance could claim the same row and
            # build the same commit twice (ci_claim.py).
            async with async_session_maker() as db:
                if not await ci_claim.claim_request(db, request_id, owner=self.worker_id):
                    logger.info(f"[CI] request {request_id} claim lost (another instance, or no longer PENDING)")
                    return
                result = await db.execute(
                    select(CITestRequest).where(CITestRequest.id == request_id)
                )
                request = result.scalar_one_or_none()
                if not request:
                    return
                lease_task = asyncio.create_task(self._renew_ci_lease_until_done(request_id))

                # Get project info
                proj_result = await db.execute(
                    select(Project).where(Project.id == request.project_id)
                )
                project = proj_result.scalar_one_or_none()
                if not project:
                    request.status = "COMPLETED"
                    request.escalation_reason = "Project not found"
                    await db.commit()
                    return

                # Find the latest completed ticket for this project
                ticket_result = await db.execute(
                    select(Ticket).where(
                        and_(
                            Ticket.project_id == project.id,
                            Ticket.status == TicketStatus.COMPLETED,
                        )
                    ).order_by(Ticket.updated_time.desc()).limit(1)
                )
                ticket = ticket_result.scalar_one_or_none()
                if not ticket:
                    request.status = "COMPLETED"
                    request.escalation_reason = "No completed ticket found"
                    await db.commit()
                    return

            # Clone repository
            workspace_dir = os.path.join(CI_WORKSPACE_DIR, f"ci_request_{request_id}")
            if os.path.exists(workspace_dir):
                shutil.rmtree(workspace_dir, ignore_errors=True)
            os.makedirs(workspace_dir, exist_ok=True)

            # ⚠️ **Depth is what the attribution guard can see, not just clone cost.**
            # `find_foreign_commits` walks this history to the commit the previous run
            # measured; an anchor below the floor is `None` = "can't tell", and the volume
            # cap then lets anything under 10 through — i.e. the bug ticket is filed on a
            # guess. At 10 the guard could not reach the very batch this feature exists for:
            # the p71 run of 2026-08-27 that covered 11 tickets is **18 commits**
            # (`66a350d6..5fbf40f7`, `ahead_by=18`) — 11 ticket commits plus 7
            # `Update development documents` ones, which the AI pushes separately.
            #
            # 30 from the measured distribution, not taste. Replaying every batch of 3+
            # tickets over 2026-08-23~30 (16 of them): 3 tickets → 3~6 commits, 4 → 5~7,
            # 5 → 7, and the 11-ticket outlier → 18. **Normal maximum is 7**, so 10 left
            # 3 commits of headroom; 30 leaves 20 and covers the outlier with room over.
            # Keep `_recent_commits`' `-n` at or above this — a window wider than the
            # clone is harmless, one narrower silently re-creates the blind spot.
            clone_proc = await asyncio.create_subprocess_exec(
                "git", "clone", "--depth=30",
                *(["--branch", project.repository_branch] if project.repository_branch else []),
                project.repository_url, workspace_dir,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(clone_proc.communicate(), timeout=60)

            if clone_proc.returncode != 0:
                raise Exception(f"Git clone failed: {stderr.decode()}")

            # Get commit hash
            hash_proc = await asyncio.create_subprocess_exec(
                "git", "rev-parse", "HEAD",
                cwd=workspace_dir,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            hash_out, _ = await hash_proc.communicate()
            commit_hash = hash_out.decode().strip()

            # Run full pipeline: Unit Test → Build → Code Review → Deploy
            async with async_session_maker() as db:
                # Re-fetch ticket and project within this session
                ticket = (await db.execute(select(Ticket).where(Ticket.id == ticket.id))).scalar_one()
                project = (await db.execute(select(Project).where(Project.id == project.id))).scalar_one()

                pipeline_result = await post_commit_pipeline.run(
                    ticket=ticket,
                    project=project,
                    working_dir=workspace_dir,
                    commit_hash=commit_hash,
                    commit_url=None,
                    db=db,
                )

                # Save CI test results to database
                step_mappings = [
                    ("unit", pipeline_result.test_result),
                    ("build", pipeline_result.build_result),
                    ("review", pipeline_result.review_result),
                    ("deploy", pipeline_result.deploy_result),
                ]
                for test_type, step_result in step_mappings:
                    if step_result is None:
                        continue
                    if step_result.skipped:
                        status = "SKIPPED"
                    elif step_result.success:
                        status = "PASSED"
                    else:
                        status = "FAILED"
                    ci_result = CITestResult(
                        request_id=request_id,
                        test_type=test_type,
                        status=status,
                        error_message=step_result.output if not step_result.success else None,
                        raw_output=step_result.output or None,
                        commit_hash=commit_hash,
                    )
                    db.add(ci_result)

                # Update CI request status
                req = (await db.execute(
                    select(CITestRequest).where(CITestRequest.id == request_id)
                )).scalar_one()

                has_failures = any(
                    r and not r.success and not r.skipped
                    for r in [pipeline_result.test_result, pipeline_result.build_result]
                )

                if has_failures:
                    req.status = "ESCALATED"
                    req.escalation_reason = pipeline_result.summary
                else:
                    req.status = "COMPLETED"

                # Create Deployment record for mobile APK builds — or refresh the commit's existing
                # one: a DB with the out-of-model UNIQUE (project_id, commit_hash) index rejects a
                # second insert (a CI re-run of the same commit), and that 1062 would also roll back
                # the request's status above, leaving it to be re-run again (local_deploy_service
                # `_create_deployment_record` for the same rule).
                if pipeline_result.apk_path:
                    apk = dict(
                        ticket_id=ticket.id,
                        status="SUCCEEDED",
                        deploy_url=f"/api/builds/{project.id}/latest",
                        payload={"apk_path": pipeline_result.apk_path, "type": "apk"},
                    )
                    existing = (await db.execute(
                        select(Deployment).where(Deployment.project_id == project.id,
                                                 Deployment.commit_hash == commit_hash)
                        .order_by(Deployment.id.desc()).limit(1)
                    )).scalar_one_or_none()
                    if existing is not None:
                        for k, v in apk.items():
                            setattr(existing, k, v)
                    else:
                        db.add(Deployment(project_id=project.id, commit_hash=commit_hash, **apk))

                req.updated_at = datetime.utcnow()
                await db.commit()

                logger.info(
                    f"CI request {request_id} pipeline completed: status={req.status}\n"
                    f"{pipeline_result.summary}"
                )

        except Exception as e:
            logger.error(f"CI processing error for request {request_id}: {e}")
            async with async_session_maker() as db:
                result = await db.execute(
                    select(CITestRequest).where(CITestRequest.id == request_id)
                )
                req = result.scalar_one_or_none()
                if req:
                    req.status = "ESCALATED"
                    req.escalation_reason = str(e)
                    req.updated_at = datetime.utcnow()
                    await db.commit()
        finally:
            if lease_task and not lease_task.done():
                lease_task.cancel()
            self._processing_requests.discard(request_id)
            if workspace_dir and os.path.exists(workspace_dir):
                try:
                    shutil.rmtree(workspace_dir, ignore_errors=True)
                except Exception:
                    pass


ci_worker = CIWorker()
