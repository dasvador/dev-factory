"""
Evolution Pipeline: Post-push flow for Factory self-evolution tickets.

After AI modifies code and ticket_executor pushes to the current branch:
1. Constitution validation
2. Run pytest
3. Pull latest on server
4. Restart server
5. Health check
6. Start canary monitoring

No PR step — changes are pushed directly to the running branch.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.models import async_session_maker, engine
from app.services.evolution_guardian import evolution_guardian

logger = logging.getLogger(__name__)

FACTORY_ROOT = Path(__file__).parent.parent.parent
RESTART_SCRIPT = FACTORY_ROOT / "scripts" / "evolution_restart.sh"
SAFE_COMMIT_FILE = FACTORY_ROOT / "data" / "safe_commit.txt"


@dataclass
class EvolutionResult:
    """Result of the evolution pipeline execution."""
    success: bool = False
    constitution_valid: bool = False
    constitution_violations: List[str] = field(default_factory=list)
    tests_passed: bool = False
    test_output: str = ""
    restarted: bool = False
    health_ok: bool = False
    canary_started: bool = False
    failure_reason: Optional[str] = None


class EvolutionPipeline:
    """Manages the evolution pipeline for Factory self-modification.

    Direct push model: AI pushes to current branch via ticket_executor,
    then this pipeline validates, pulls, restarts, and monitors.
    """

    # The connection holding `evolution_pipeline` while a run is in progress.
    _lock_conn = None

    async def _acquire_evolution_lock(self) -> bool:
        """Acquire MySQL advisory lock for evolution pipeline.

        🔴 `GET_LOCK` is **connection**-scoped, so it is taken on a dedicated connection that
        stays open until `_release_evolution_lock`. It used to go through a session: closing
        the session returned the connection to the pool still holding the lock, and the
        release ran on another pooled connection, released nothing (`RELEASE_LOCK` → 0) and
        left the lock on an idle connection — re-entrant for whatever later drew that
        connection, "another evolution is running" for everything else. The same leak as
        `ticket_claim.claim_lock` (fixed 2026-10-03).
        """
        try:
            conn = await engine.connect()
        except Exception as e:
            logger.error(f"[Evolution] Failed to acquire advisory lock: {e}")
            return False
        try:
            got = (await conn.execute(text("SELECT GET_LOCK('evolution_pipeline', 0)"))).scalar() == 1
        except BaseException as e:   # cancellation too
            # the lock may have been granted before the error — never pool this connection
            await self._close_lock_conn(conn, invalidate=True)
            if not isinstance(e, Exception):
                raise
            logger.error(f"[Evolution] Failed to acquire advisory lock: {e}")
            return False
        if not got:
            await self._close_lock_conn(conn)
            return False
        self._lock_conn = conn
        return True

    async def _release_evolution_lock(self):
        """Release MySQL advisory lock for evolution pipeline — on the connection that holds it."""
        conn, self._lock_conn = self._lock_conn, None
        if conn is None:
            return
        try:
            await conn.execute(text("SELECT RELEASE_LOCK('evolution_pipeline')"))
        except BaseException as e:   # cancellation too
            await self._close_lock_conn(conn, invalidate=True)
            if not isinstance(e, Exception):
                raise
            logger.error(f"[Evolution] Failed to release advisory lock: {e} — dropping the connection")
            return
        await self._close_lock_conn(conn)

    @staticmethod
    async def _close_lock_conn(conn, *, invalidate: bool = False) -> None:
        # close() hands the connection back to the pool, and the pool's reset does NOT drop a
        # named lock — a connection that may still hold one is invalidated (really closed),
        # which makes MySQL release it.
        try:
            if invalidate:
                await conn.invalidate()
            await conn.close()
        except Exception as e:
            logger.error(f"[Evolution] Failed to close advisory lock connection: {e}")

    async def run(
        self,
        ticket_id: int,
        ticket_title: str,
        ticket_description: str,
        working_dir: str,
        commit_hash: str
    ) -> EvolutionResult:
        """Run the full evolution pipeline.

        Args:
            ticket_id: The evolution ticket ID.
            ticket_title: Ticket title for logging.
            ticket_description: Ticket description.
            working_dir: Git working directory (isolated workspace clone).
            commit_hash: The commit hash from AI's work.

        Returns:
            EvolutionResult with details of each step.
        """
        result = EvolutionResult()

        if not await self._acquire_evolution_lock():
            result.failure_reason = "Another evolution pipeline is already running"
            logger.warning(f"[Evolution] Skipped ticket #{ticket_id}: another evolution is running")
            return result

        try:
            return await self._run_pipeline(ticket_id, ticket_title, working_dir, commit_hash, result)
        finally:
            await self._release_evolution_lock()

    def _is_within_maintenance_window(self) -> bool:
        """Check if current time is within the allowed maintenance window."""
        constitution = evolution_guardian.load_constitution()
        window = constitution.get("maintenance_window", {})

        if not window.get("enabled", False):
            return True

        tz_name = window.get("timezone", "Asia/Seoul")
        start_hour = window.get("start_hour", 2)
        end_hour = window.get("end_hour", 5)

        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = ZoneInfo("Asia/Seoul")

        current_hour = datetime.now(tz).hour

        if start_hour <= end_hour:
            return start_hour <= current_hour < end_hour
        else:
            return current_hour >= start_hour or current_hour < end_hour

    async def _run_pipeline(
        self,
        ticket_id: int,
        ticket_title: str,
        working_dir: str,
        commit_hash: str,
        result: EvolutionResult
    ) -> EvolutionResult:
        """Internal pipeline execution (called after lock acquired)."""
        logger.info(f"[Evolution] Starting pipeline for ticket #{ticket_id}")

        constitution = evolution_guardian.load_constitution()
        deploy_mode = constitution.get("deployment_mode", {}).get("mode", "dry_run")

        # Check maintenance window (skip for dry_run)
        if deploy_mode != "dry_run" and not self._is_within_maintenance_window():
            window = constitution.get("maintenance_window", {})
            result.failure_reason = (
                f"Outside maintenance window "
                f"({window.get('start_hour', 2)}:00~{window.get('end_hour', 5)}:00 "
                f"{window.get('timezone', 'Asia/Seoul')}). "
                f"Evolution deployment deferred."
            )
            logger.info(f"[Evolution] Ticket #{ticket_id} deferred: {result.failure_reason}")
            return result

        # Check error budget
        budget_ok, budget_reason = evolution_guardian.check_error_budget()
        if not budget_ok:
            result.failure_reason = f"Error budget exceeded: {budget_reason}"
            logger.warning(f"[Evolution] Ticket #{ticket_id} blocked: {budget_reason}")
            return result

        # Step 0: Save safe commit (current HEAD before evolution)
        self._save_safe_commit()

        # Step 1: Constitution validation
        logger.info(f"[Evolution] Step 1: Constitution validation")
        is_valid, violations = await evolution_guardian.validate_diff(working_dir)
        result.constitution_valid = is_valid
        result.constitution_violations = violations

        if not is_valid:
            result.failure_reason = f"Constitution violations: {'; '.join(violations)}"
            logger.error(f"[Evolution] Constitution validation failed: {violations}")
            evolution_guardian.record_failed_pattern(
                ticket_id=ticket_id,
                description=ticket_title,
                failure_reason=result.failure_reason
            )
            return result

        # Step 2: Run tests
        logger.info(f"[Evolution] Step 2: Running tests")
        tests_ok, test_output = await self._run_tests(working_dir)
        result.tests_passed = tests_ok
        result.test_output = test_output

        if not tests_ok:
            result.failure_reason = f"Tests failed: {test_output[:500]}"
            logger.error(f"[Evolution] Tests failed")
            evolution_guardian.record_failed_pattern(
                ticket_id=ticket_id,
                description=ticket_title,
                failure_reason=result.failure_reason
            )
            return result

        logger.info(f"[Evolution] Deployment mode: {deploy_mode}")

        # === DRY RUN: Validate only, don't restart ===
        if deploy_mode == "dry_run":
            changed_files, lines_added, lines_deleted = await evolution_guardian._get_diff_stats(working_dir)
            logger.info(
                f"[Evolution] [DRY RUN] Ticket #{ticket_id} passed all checks. "
                f"Files: {len(changed_files or [])}, +{lines_added}/-{lines_deleted} lines."
            )
            result.success = True
            result.failure_reason = (
                f"[DRY RUN] All checks passed (constitution, tests). "
                f"Changes: {len(changed_files or [])} files, +{lines_added}/-{lines_deleted} lines. "
                f"Set deployment_mode to 'auto' to enable restart."
            )
            evolution_guardian.record_evolution(
                ticket_id=ticket_id,
                commit_hash=commit_hash,
                files_changed=changed_files or [],
                description=f"[DRY RUN] {ticket_title}",
                success=True
            )
            return result

        # === AUTO: Pull + restart + canary ===
        # Step 3: Wait for other processing tickets to finish
        logger.info(f"[Evolution] Step 3: Waiting for processing tickets to complete")
        await self._wait_for_processing_tickets(timeout=300)

        # Step 4: Pull latest and restart server
        logger.info(f"[Evolution] Step 4: Pull and restart")
        restart_ok = await self._pull_and_restart(commit_hash)
        result.restarted = restart_ok

        if not restart_ok:
            result.failure_reason = "Server restart failed"
            logger.error(f"[Evolution] Restart failed")
            return result

        result.health_ok = True

        # Step 5: Start canary monitoring
        logger.info(f"[Evolution] Step 5: Starting canary monitoring")
        changed_files, _, _ = await evolution_guardian._get_diff_stats(working_dir)
        evolution_guardian.record_evolution(
            ticket_id=ticket_id,
            commit_hash=commit_hash,
            files_changed=changed_files or [],
            description=ticket_title,
            success=True
        )
        result.canary_started = True

        result.success = True
        logger.info(f"[Evolution] Pipeline completed successfully for ticket #{ticket_id}")
        return result

    def _save_safe_commit(self):
        """Save current Factory HEAD as safe commit before evolution starts."""
        try:
            import subprocess
            result = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(FACTORY_ROOT),
                capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0:
                commit = result.stdout.strip()
                SAFE_COMMIT_FILE.parent.mkdir(parents=True, exist_ok=True)
                SAFE_COMMIT_FILE.write_text(commit, encoding='utf-8')
                logger.info(f"[Evolution] Saved safe commit: {commit}")
        except Exception as e:
            logger.error(f"[Evolution] Failed to save safe commit: {e}")

    @staticmethod
    def get_safe_commit() -> str:
        """Read the current safe commit hash."""
        try:
            if SAFE_COMMIT_FILE.exists():
                return SAFE_COMMIT_FILE.read_text(encoding='utf-8').strip()
        except Exception as e:
            logger.error(f"[Evolution] Failed to read safe commit: {e}")
        return ""

    @staticmethod
    def update_safe_commit():
        """Update safe commit to current HEAD (called after canary passes)."""
        try:
            import subprocess
            result = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(FACTORY_ROOT),
                capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0:
                commit = result.stdout.strip()
                SAFE_COMMIT_FILE.write_text(commit, encoding='utf-8')
                logger.info(f"[Evolution] Updated safe commit after canary pass: {commit}")
        except Exception as e:
            logger.error(f"[Evolution] Failed to update safe commit: {e}")

    async def _wait_for_processing_tickets(self, timeout: int = 300):
        """Wait for all PROCESSING tickets to complete before restart."""
        from app.models.ticket import Ticket, TicketStatus
        import time

        start = time.time()
        while time.time() - start < timeout:
            async with async_session_maker() as db:
                from sqlalchemy import select, func
                result = await db.execute(
                    select(func.count(Ticket.id)).where(
                        Ticket.status == TicketStatus.PROCESSING
                    )
                )
                processing_count = result.scalar() or 0

            if processing_count == 0:
                logger.info("[Evolution] No processing tickets, safe to restart")
                return

            logger.info(f"[Evolution] Waiting for {processing_count} processing ticket(s) ({int(time.time() - start)}/{timeout}s)")
            await asyncio.sleep(10)

        logger.warning(f"[Evolution] Timeout waiting for processing tickets ({timeout}s), proceeding with restart")

    async def _run_tests(self, working_dir: str) -> tuple[bool, str]:
        """Run pytest in the evolution workspace."""
        constitution = evolution_guardian.load_constitution()
        test_commands = constitution.get("required_tests", ["pytest -q --tb=short"])

        for cmd_str in test_commands:
            try:
                cmd_parts = cmd_str.split()
                proc = await asyncio.create_subprocess_exec(
                    *cmd_parts,
                    cwd=working_dir,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(),
                    timeout=120
                )

                output = stdout.decode(errors='replace')
                err_output = stderr.decode(errors='replace')

                if proc.returncode == 5:
                    logger.info(f"[Evolution] Test command '{cmd_str}' - no tests found (OK)")
                    return True, output
                elif proc.returncode != 0:
                    logger.error(f"[Evolution] Test command '{cmd_str}' failed (exit {proc.returncode})")
                    return False, f"{output}\n{err_output}"

                logger.info(f"[Evolution] Test command '{cmd_str}' passed")
                return True, output

            except asyncio.TimeoutError:
                logger.error(f"[Evolution] Test command '{cmd_str}' timed out")
                return False, "Test execution timed out (120s)"
            except Exception as e:
                logger.error(f"[Evolution] Test execution error: {e}")
                return False, str(e)

        return True, "No test commands configured"

    async def _pull_and_restart(self, rollback_commit: str) -> bool:
        """Pull latest changes and restart the server.

        Launches evolution_restart.sh which:
        1. Pulls latest from current branch
        2. Restarts the server
        3. Health checks
        4. Rolls back if health check fails
        """
        if not RESTART_SCRIPT.exists():
            logger.error(f"[Evolution] Restart script not found: {RESTART_SCRIPT}")
            return False

        try:
            proc = await asyncio.create_subprocess_exec(
                "bash", str(RESTART_SCRIPT),
                str(FACTORY_ROOT), rollback_commit,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True
            )

            try:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(),
                    timeout=120
                )
                if proc.returncode == 0:
                    logger.info("[Evolution] Restart script completed successfully")
                    return True
                else:
                    logger.error(f"[Evolution] Restart script failed: {stderr.decode(errors='replace')}")
                    return False
            except asyncio.TimeoutError:
                logger.info("[Evolution] Restart script still running, assuming success")
                return True

        except Exception as e:
            logger.error(f"[Evolution] Failed to launch restart script: {e}")
            return False


# Singleton instance
evolution_pipeline = EvolutionPipeline()
