"""
Review Before Push Service

Runs committee review on committed (but unpushed) code.
On rejection, reverts commit, re-implements with constraints, and retries.
Maximum 3 retries before falling back to push + auto-bug.

This replaces the old flow where code was pushed first and reviewed later.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from typing import List, Optional

logger = logging.getLogger(__name__)

MAX_REVIEW_RETRIES = 2


@dataclass
class ReviewRetryResult:
    approved: bool
    final_commit_hash: Optional[str] = None
    attempts: int = 0
    rejection_history: List[List[str]] = field(default_factory=list)


class ReviewBeforePushService:
    """Reviews committed code before push. Retries on rejection."""

    async def review_and_retry(
        self,
        ticket,
        working_dir: str,
        commit_hash: str,
        project,
        provider_service,
        execution_context: dict = None,
    ) -> ReviewRetryResult:
        """Run committee review on committed code. Retry on rejection.

        Args:
            ticket: Ticket object
            working_dir: Isolated workspace path
            commit_hash: Current commit hash (local, not pushed)
            project: Project object
            provider_service: Claude service instance
            execution_context: Reusable context from original execution
                (guides, docs, structure - avoid re-summarization)

        Returns:
            ReviewRetryResult with approval status and final commit hash.
        """
        from app.services.committee_review_service import committee_review_service
        from app.services.execution_logger import execution_logger

        rejection_constraints = []

        for attempt in range(MAX_REVIEW_RETRIES):
            # 0. Deterministic verification first (syntax, diff, hallucination — 0 tokens)
            try:
                from app.services.verification_service import verification_service
                verification = await verification_service.verify(working_dir, commit_hash)
                if not verification.passed:
                    await execution_logger.log_ticket_warning(
                        ticket.id,
                        f"Verification FAILED (attempt {attempt + 1}): {verification.summary}",
                        {"failed_checks": [c[0] for c in verification.failed_checks]}
                    )
                    # Verification failure = skip review, treat as rejection
                    new_constraints = [f"[검증실패] {c[0]}: {c[1]}" for c in verification.failed_checks]
                    rejection_constraints.append(new_constraints)

                    if attempt == MAX_REVIEW_RETRIES - 1:
                        break

                    await self._git_reset(working_dir)
                    try:
                        await provider_service.execute_ticket_with_constraints(
                            working_directory=working_dir,
                            ticket=ticket,
                            rejection_constraints=rejection_constraints,
                            attempt=attempt + 2,
                            execution_context=execution_context,
                        )
                    except Exception:
                        break
                    commit_hash = await self._recommit(working_dir, ticket)
                    if not commit_hash:
                        break
                    continue  # Re-verify after retry
            except Exception as e:
                logger.warning(f"[ReviewRetry] Verification error (continuing to review): {e}")

            # 1. Run committee review on committed (unpushed) code
            await execution_logger.log_ticket_info(
                ticket.id,
                f"Pre-push review (attempt {attempt + 1}/{MAX_REVIEW_RETRIES})",
                {"commit_hash": commit_hash}
            )

            review = await committee_review_service.run_committee_review(
                ticket, working_dir, commit_hash
            )

            if review.approved:
                await execution_logger.log_ticket_info(
                    ticket.id,
                    f"Pre-push review APPROVED (attempt {attempt + 1})",
                    {"summary": review.summary}
                )
                return ReviewRetryResult(
                    approved=True,
                    final_commit_hash=commit_hash,
                    attempts=attempt + 1,
                    rejection_history=rejection_constraints,
                )

            # 2. Review rejected — extract constraints
            new_constraints = self._extract_constraints(review)
            rejection_constraints.append(new_constraints)

            await execution_logger.log_ticket_warning(
                ticket.id,
                f"Pre-push review REJECTED (attempt {attempt + 1}/{MAX_REVIEW_RETRIES})",
                {"constraints": new_constraints[:3]}  # Log first 3 for brevity
            )

            # Last attempt — don't retry, just report failure
            if attempt == MAX_REVIEW_RETRIES - 1:
                break

            # 3. Revert commit (local only, not pushed — safe)
            await self._git_reset(working_dir)

            # 4. Re-implement with constraints
            try:
                new_result = await provider_service.execute_ticket_with_constraints(
                    working_directory=working_dir,
                    ticket=ticket,
                    rejection_constraints=rejection_constraints,
                    attempt=attempt + 2,
                    execution_context=execution_context,
                )

                if not new_result:
                    await execution_logger.log_ticket_warning(
                        ticket.id, "Re-implementation returned empty result", {}
                    )
                    break
            except Exception as e:
                logger.error(f"[ReviewRetry] Re-implementation failed: {e}")
                break

            # 5. Re-commit
            commit_hash = await self._recommit(working_dir, ticket)
            if not commit_hash:
                await execution_logger.log_ticket_warning(
                    ticket.id, "Re-commit failed (no changes)", {}
                )
                break

        # All retries exhausted — return failure (caller will push anyway + auto-bug)
        return ReviewRetryResult(
            approved=False,
            final_commit_hash=commit_hash,
            attempts=MAX_REVIEW_RETRIES,
            rejection_history=rejection_constraints,
        )

    def _extract_constraints(self, review) -> List[str]:
        """Extract rejection reasons as constraint list for re-implementation."""
        constraints = []
        for v in review.verdicts:
            if v.decision == "REJECT":
                constraints.append(f"[{v.role}] {v.reasoning}")
                for issue in v.issues:
                    file_path = issue.get("file", "")
                    line_num = issue.get("line", "")
                    desc = issue.get("description", "")
                    loc = f"{file_path}:{line_num}" if line_num else file_path
                    if loc or desc:
                        constraints.append(f"  - {loc} {desc}".strip())
        return constraints

    async def _git_reset(self, working_dir: str):
        """Revert last commit (local only, safe since not pushed)."""
        proc = await asyncio.create_subprocess_exec(
            "git", "reset", "--hard", "HEAD~1",
            cwd=working_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode == 0:
            logger.info(f"[ReviewRetry] Reverted commit in {working_dir}")
        else:
            logger.error(f"[ReviewRetry] git reset failed: {stderr.decode()}")

    async def _recommit(self, working_dir: str, ticket) -> Optional[str]:
        """Stage and commit changes after re-implementation."""
        # git add -A
        proc = await asyncio.create_subprocess_exec(
            "git", "add", "-A",
            cwd=working_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await proc.communicate()

        # Check if there are changes to commit
        proc = await asyncio.create_subprocess_exec(
            "git", "diff", "--cached", "--quiet",
            cwd=working_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await proc.communicate()
        if proc.returncode == 0:
            # No changes staged
            return None

        # git commit
        msg = f"[Ticket #{ticket.id}] {ticket.title} (retry)"
        proc = await asyncio.create_subprocess_exec(
            "git", "commit", "-m", msg,
            cwd=working_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await proc.communicate()

        # Get new hash
        proc = await asyncio.create_subprocess_exec(
            "git", "rev-parse", "HEAD",
            cwd=working_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        new_hash = stdout.decode().strip()
        logger.info(f"[ReviewRetry] Re-committed: {new_hash}")
        return new_hash


# Singleton
review_before_push_service = ReviewBeforePushService()
