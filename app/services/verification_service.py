"""
Post-Commit Verification Service

Deterministic checks on committed code BEFORE review.
Zero AI token cost — uses only subprocess and file system checks.
Catches hallucinations and empty diffs early.
"""

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

MAX_CHANGED_FILES = 50  # More than this is likely hallucination
VERIFY_TIMEOUT = 30  # seconds per check


@dataclass
class VerificationResult:
    passed: bool
    failed_checks: List[Tuple[str, str]] = field(default_factory=list)  # [(check_name, detail)]

    @property
    def summary(self) -> str:
        if self.passed:
            return "All verification checks passed"
        details = "; ".join(f"{name}: {detail}" for name, detail in self.failed_checks)
        return f"Verification FAILED: {details}"


class VerificationService:
    """Deterministic code verification — no AI, zero tokens."""

    async def verify(
        self,
        working_dir: str,
        commit_hash: str = None,
        execution_result: str = None,
    ) -> VerificationResult:
        """Run all verification checks on committed code.

        Args:
            working_dir: Git working directory with committed changes
            commit_hash: Commit to verify (default: HEAD)
            execution_result: Claude's stdout (for mentioned-file check)

        Returns:
            VerificationResult with pass/fail and details
        """
        failed = []

        # 1. Diff not empty
        changed_files = await self._get_changed_files(working_dir, commit_hash)
        if not changed_files:
            failed.append(("empty_diff", "No files changed in commit"))

        # 2. File count sanity
        if len(changed_files) > MAX_CHANGED_FILES:
            failed.append(("too_many_files", f"{len(changed_files)} files changed (max {MAX_CHANGED_FILES})"))

        # 3. Mentioned files exist (hallucination check)
        if execution_result:
            phantom_files = self._check_mentioned_files(execution_result, working_dir, changed_files)
            if phantom_files:
                failed.append(("phantom_files", f"Mentioned but don't exist: {', '.join(phantom_files[:5])}"))

        result = VerificationResult(
            passed=len(failed) == 0,
            failed_checks=failed,
        )

        if failed:
            logger.warning(f"[Verify] FAILED: {result.summary}")
        else:
            logger.info(f"[Verify] All checks passed ({len(changed_files)} files)")

        return result

    async def _get_changed_files(self, working_dir: str, commit_hash: str = None) -> List[str]:
        """Get list of files changed in the commit."""
        ref = commit_hash or "HEAD"
        try:
            proc = await asyncio.create_subprocess_exec(
                "git", "diff", "--name-only", f"{ref}~1", ref,
                cwd=working_dir,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=VERIFY_TIMEOUT)
            if proc.returncode == 0:
                return [f.strip() for f in stdout.decode().strip().split("\n") if f.strip()]
        except Exception as e:
            logger.warning(f"[Verify] Could not get changed files: {e}")
        return []

    def _check_mentioned_files(
        self, execution_result: str, working_dir: str, changed_files: List[str]
    ) -> List[str]:
        """Check if files mentioned in Claude's output actually exist."""
        # Extract file-like patterns from execution result
        file_pattern = re.compile(r'(?:created?|modified?|added?|updated?|wrote)\s+[`"]?(\S+\.\w{1,4})[`"]?', re.IGNORECASE)
        mentioned = set()
        for match in file_pattern.finditer(execution_result):
            filepath = match.group(1).strip("'\"`,.")
            if "/" in filepath or filepath.endswith((".py", ".js", ".ts", ".tsx", ".css", ".html", ".md")):
                mentioned.add(filepath)

        phantom = []
        for f in mentioned:
            full_path = os.path.join(working_dir, f)
            if not os.path.exists(full_path) and f not in changed_files:
                phantom.append(f)

        # Only flag if >30% are phantom (small % could be legitimate references)
        if mentioned and len(phantom) / len(mentioned) > 0.3:
            return phantom
        return []


# Singleton
verification_service = VerificationService()
