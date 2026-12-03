import subprocess
import logging
import shutil
import stat
import tempfile
import re
import os
import asyncio
from pathlib import Path
from typing import Optional, Tuple, List, Dict
from dataclasses import dataclass

from app.core import workspace_paths


def _rmtree_on_error(func, path, exc_info):
    """Best-effort recovery for rmtree failures (read-only files, Windows locks).

    Two things this MUST NOT do, both of which killed ticket #2688:

    1. **Never chmod to a bare ``stat.S_IWRITE`` (0o200).** That is a Windows
       idiom; on POSIX it *replaces* the mode, stripping r/x from a directory so
       nothing can ever descend into it again. rmtree then fails forever on that
       path — the workspace is permanently poisoned and every retry of the ticket
       dies in the same place. Always OR the wanted bits onto the existing mode.
    2. **Never call ``func(path)``.** On POSIX ``shutil.rmtree`` walks with file
       descriptors (``_rmtree_safe_fd``), so ``func`` may be ``os.open`` or
       ``os.scandir``, which need more than one argument — ``func(path)`` raises
       ``TypeError: open() missing required argument 'flags'``. That TypeError is
       not a ``PermissionError``, so it escaped the handler, escaped rmtree, and
       propagated all the way up to the ticket executor as a "System error".

    Cleanup is best effort by definition: anything left behind is swept on the
    next startup, so this swallows every exception rather than failing a ticket.
    """
    import time
    for attempt in range(2):
        try:
            if attempt:
                # File may be locked by another process (WinError 32) — brief wait
                time.sleep(0.5)
            mode = os.lstat(path).st_mode
            if stat.S_ISDIR(mode):
                # Need r+x to list/descend, w to unlink children
                os.chmod(path, mode | stat.S_IRWXU)
                shutil.rmtree(path, onerror=_rmtree_on_error)
            else:
                os.chmod(path, mode | stat.S_IWUSR)
                os.unlink(path)
            return
        except FileNotFoundError:
            return  # Already gone (concurrent delete) — nothing to do
        except Exception:
            continue
    logger.warning(f"rmtree: giving up on {path}, will be cleaned on next startup")

from app.core.config import settings

logger = logging.getLogger(__name__)


@dataclass
class IsolatedWorkspace:
    """Represents an isolated workspace for a ticket"""
    ticket_id: int
    base_dir: Path  # Temp directory root
    project_id: Optional[int] = None  # Project ID
    repo_dir: Optional[Path] = None  # Repository clone directory (main project)
    connected_project_id: Optional[int] = None  # Connected project ID
    connected_repo_dir: Optional[Path] = None  # Connected project clone directory (read-only)

    @property
    def working_dir(self) -> Optional[Path]:
        """Get the working directory (main project)"""
        return self.repo_dir

    @property
    def connected_working_dir(self) -> Optional[Path]:
        """Get the connected project working directory (read-only reference)"""
        return self.connected_repo_dir


class IsolatedGitService:
    """Service for managing isolated git workspaces per ticket"""

    # Base directory for all isolated workspaces. Lives OUTSIDE the factory repo so the
    # Claude CLI's ancestor-CLAUDE.md walk doesn't load the factory's own 154 KB memory
    # into every ticket — see app/core/workspace_paths.py for the measurement.
    ISOLATED_WORKSPACES_DIR = workspace_paths.ISOLATED_WORKSPACES_DIR

    def __init__(self):
        # Ensure base directory exists
        self.ISOLATED_WORKSPACES_DIR.mkdir(parents=True, exist_ok=True)

    def _run_git(self, working_dir: str, *args, timeout: int = 120) -> Tuple[bool, str]:
        """Run a git command and return success status and output"""
        try:
            # DEBUG: Log git command and cwd
            cmd_str = " ".join(["git"] + list(args))
            if "remote get-url" in cmd_str or "push" in cmd_str or "commit" in cmd_str:
                logger.info(f"[DEBUG] Running: {cmd_str} in cwd: {working_dir}")

            env = os.environ.copy()
            env["GIT_TERMINAL_PROMPT"] = "0"
            env["LANG"] = "en_US.UTF-8"
            result = subprocess.run(
                ["git"] + list(args),
                cwd=working_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env
            )
            if result.returncode == 0:
                return True, result.stdout.strip()
            else:
                logger.error(f"Git error: {result.stderr}")
                return False, result.stderr.strip()
        except subprocess.TimeoutExpired:
            logger.error("Git command timeout")
            return False, "Git command timeout"
        except Exception as e:
            logger.error(f"Git error: {e}")
            return False, str(e)

    def _clone_repo(self, repo_url: str, target_dir: Path, branch: Optional[str] = None) -> bool:
        """Clone a repository to the target directory"""
        try:
            cmd = ["git", "clone", "--depth", "1"]  # Shallow clone for speed
            if branch:
                cmd.extend(["--branch", branch])
            cmd.extend([repo_url, str(target_dir)])

            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=300  # 5 minutes timeout for clone
            )

            if result.returncode == 0:
                logger.info(f"Successfully cloned {repo_url} to {target_dir}")
                return True
            else:
                logger.error(f"Failed to clone {repo_url}: {result.stderr}")
                return False
        except subprocess.TimeoutExpired:
            logger.error(f"Clone timeout for {repo_url}")
            return False
        except Exception as e:
            logger.error(f"Clone error for {repo_url}: {e}")
            return False

    def list_branches(self, repo_url: str) -> Tuple[bool, List[str], str]:
        """
        List all branches in the remote repository.

        Args:
            repo_url: Repository URL

        Returns:
            Tuple of (success, list_of_branches, error_message)
        """
        try:
            result = subprocess.run(
                ["git", "ls-remote", "--heads", repo_url],
                capture_output=True,
                text=True,
                timeout=30
            )

            if result.returncode == 0:
                branches = []
                for line in result.stdout.strip().split('\n'):
                    if line:
                        # Format: "hash\trefs/heads/branch-name"
                        parts = line.split('\t')
                        if len(parts) == 2 and parts[1].startswith('refs/heads/'):
                            branch_name = parts[1].replace('refs/heads/', '')
                            branches.append(branch_name)

                logger.info(f"Found {len(branches)} branches in {repo_url}")
                return True, branches, ""
            else:
                error_msg = result.stderr.strip()
                logger.error(f"Failed to list branches: {error_msg}")
                return False, [], f"Failed to list branches: {error_msg}"

        except subprocess.TimeoutExpired:
            logger.error(f"Branch listing timeout for {repo_url}")
            return False, [], "Timeout while listing branches"
        except Exception as e:
            logger.error(f"Branch listing error: {e}")
            return False, [], f"Error listing branches: {str(e)}"

    def validate_branch(self, repo_url: str, branch: str) -> Tuple[bool, str]:
        """
        Validate if a branch exists in the remote repository.

        Args:
            repo_url: Repository URL
            branch: Branch name to validate

        Returns:
            Tuple of (is_valid, message)
        """
        if not branch or not branch.strip():
            return True, "No branch specified, will use default"

        try:
            result = subprocess.run(
                ["git", "ls-remote", "--heads", repo_url, f"refs/heads/{branch}"],
                capture_output=True,
                text=True,
                timeout=30
            )

            if result.returncode == 0:
                if result.stdout.strip():
                    logger.info(f"Branch '{branch}' exists in {repo_url}")
                    return True, f"Branch '{branch}' exists"
                else:
                    logger.warning(f"Branch '{branch}' not found in {repo_url}")
                    return False, f"Branch '{branch}' does not exist in the repository"
            else:
                error_msg = result.stderr.strip()
                logger.error(f"Failed to validate branch: {error_msg}")
                return False, f"Failed to check branch: {error_msg}"

        except subprocess.TimeoutExpired:
            logger.error(f"Branch validation timeout for {repo_url}")
            return False, "Timeout while checking branch"
        except Exception as e:
            logger.error(f"Branch validation error: {e}")
            return False, f"Error checking branch: {str(e)}"

    def _unshallow_repo(self, working_dir: Path) -> bool:
        """Convert shallow clone to full clone for proper git operations"""
        success, _ = self._run_git(str(working_dir), "fetch", "--unshallow", timeout=300)
        return success

    async def _run_conflict_resolution_phase(
        self,
        *,
        phase_name: str,
        prompt: str,
        working_dir: str,
        session_key: str,
        ticket_id: int,
        metadata: Optional[Dict[str, object]] = None,
    ) -> Optional[str]:
        from .claude_service import claude_service

        response, phase_result = await claude_service._run_text_phase_via_pty(
            phase_name=phase_name,
            prompt=prompt,
            model=settings.claude_model if settings.claude_model != "default" else "sonnet",
            cwd=working_dir,
            session_key=session_key,
            ticket_id=ticket_id,
            metadata=metadata or {},
            empty_fallback="",
        )

        if phase_result.status != "success" or not response:
            logger.error(
                "AI conflict resolution phase failed (phase=%s, session=%s, status=%s, reason=%s)",
                phase_name,
                phase_result.session_id,
                phase_result.status,
                phase_result.failure_reason,
            )
            return None

        return response.strip()

    async def create_isolated_workspace(
        self,
        ticket_id: int,
        project: Optional['Project'] = None,
        connected_project: Optional['Project'] = None,
        branch: Optional[str] = None,
    ) -> Optional[IsolatedWorkspace]:
        """
        Create an isolated workspace for a ticket by cloning the repository.

        Args:
            ticket_id: The ticket ID
            project: Main project model (read-write)
            connected_project: Connected project model (read-only, optional)
            branch: clone this branch instead of the project's (a branch-flow ticket's existing
                work branch — ticket_branch.plan_clone)

        Returns:
            IsolatedWorkspace object or None if creation failed
        """
        # Create ticket-specific directory
        workspace_dir = self.ISOLATED_WORKSPACES_DIR / f"ticket_{ticket_id}"

        # Clean up if exists (from previous failed attempt). Best effort: a leftover
        # we cannot fully remove must NOT fail the ticket — this sits outside the
        # try block below, so an escaping exception here surfaces as a bare
        # "System error" with no retry (ticket #2688).
        if workspace_dir.exists():
            try:
                shutil.rmtree(workspace_dir, onerror=_rmtree_on_error)
            except Exception as e:
                logger.warning(f"Leftover workspace for ticket {ticket_id} not fully removed: {e}")

        workspace_dir.mkdir(parents=True, exist_ok=True)

        workspace = IsolatedWorkspace(
            ticket_id=ticket_id,
            base_dir=workspace_dir,
            project_id=project.id if project else None
        )

        try:
            if not project:
                logger.error("No project provided for workspace creation")
                self.cleanup_workspace(workspace)
                return None

            # Clone main project repository to 'main/' directory
            repo_dir = workspace_dir / "main"
            branch = branch or (project.repository_branch if project.repository_branch else None)
            if not self._clone_repo(project.repository_url, repo_dir, branch):
                logger.error(f"Failed to clone main project {project.id}")
                self.cleanup_workspace(workspace)
                return None
            workspace.repo_dir = repo_dir
            workspace.project_id = project.id
            logger.info(f"Cloned main project {project.id} ({project.name}) to {repo_dir}")

            # Clone connected project repository to 'connected/' directory (if provided)
            if connected_project:
                connected_dir = workspace_dir / "connected"
                connected_branch = connected_project.repository_branch if connected_project.repository_branch else None

                if not self._clone_repo(connected_project.repository_url, connected_dir, connected_branch):
                    # Log warning but DO NOT fail - connected project is optional
                    logger.warning(
                        f"Failed to clone connected project {connected_project.id} ({connected_project.name}). "
                        f"Proceeding with main project only."
                    )
                else:
                    workspace.connected_repo_dir = connected_dir
                    workspace.connected_project_id = connected_project.id
                    logger.info(
                        f"Cloned connected project {connected_project.id} ({connected_project.name}) "
                        f"to {connected_dir} (READ-ONLY)"
                    )

            logger.info(f"Created isolated workspace for ticket {ticket_id} at {workspace_dir}")
            return workspace

        except Exception as e:
            logger.error(f"Failed to create isolated workspace for ticket {ticket_id}: {e}")
            self.cleanup_workspace(workspace)
            return None

    def has_changes(self, working_dir: str) -> bool:
        """Check if there are uncommitted changes"""
        success, output = self._run_git(working_dir, "status", "--porcelain")
        return success and bool(output.strip())

    def get_github_repo_info(self, working_dir: str) -> Optional[Tuple[str, str]]:
        """Extract owner and repo name from remote URL"""
        success, remote_url = self._run_git(working_dir, "remote", "get-url", "origin")
        if not success or not remote_url:
            return None

        # Handle SSH format: git@github.com:owner/repo.git
        ssh_match = re.match(r"git@github\.com:([^/]+)/(.+?)(?:\.git)?$", remote_url)
        if ssh_match:
            return ssh_match.group(1), ssh_match.group(2)

        # Handle HTTPS format: https://github.com/owner/repo.git
        https_match = re.match(r"https://github\.com/([^/]+)/(.+?)(?:\.git)?$", remote_url)
        if https_match:
            return https_match.group(1), https_match.group(2)

        return None

    # Binary file extensions that cannot be text-merged
    BINARY_EXTENSIONS = {
        '.db', '.sqlite', '.sqlite3',
        '.png', '.jpg', '.jpeg', '.gif', '.bmp', '.ico', '.webp', '.svg',
        '.woff', '.woff2', '.ttf', '.eot', '.otf',
        '.zip', '.tar', '.gz', '.jar', '.war',
        '.pdf', '.doc', '.docx', '.xls', '.xlsx',
        '.so', '.dylib', '.dll', '.exe',
        '.pyc', '.pyo', '.class',
    }

    # 팩토리가 티켓마다 자동 생성해서 커밋하는 파일 — 사람이 쓴 내용이 아니다.
    # 같은 프로젝트에서 티켓이 둘 이상 돌면 코드가 전혀 안 겹쳐도 여기서 반드시 충돌한다.
    GENERATED_FILES = {'project_structure.md'}

    def _is_generated_file(self, filepath: str) -> bool:
        return filepath.replace('\\', '/').lstrip('./') in self.GENERATED_FILES

    def _auto_resolve_generated_conflicts(
        self, working_dir: str, conflict_files: List[str], ticket_id: int
    ) -> List[str]:
        """생성 파일 충돌을 AI 없이 즉시 해결한다. 해결된 파일 목록을 돌려준다.

        `project_structure.md`는 티켓이 끝날 때마다 AI가 다시 만들어 커밋하는 캐시다. 그래서
        같은 프로젝트의 티켓 두 개가 겹치면 **소스가 하나도 안 겹쳐도** 이 파일에서 충돌한다.
        실측(최근 7일 merge conflict 20건): 9건이 이 파일 때문이었고, 그 중 6건은 **이 파일이
        유일한 충돌**이었다. 티켓 #3105는 40분짜리 작업을 두 번 완주하고도 이 파일 하나 때문에
        두 번 다 폐기됐다(1차 45분 + 2차 36분).

        AI에게 병합시키는 것은 의미가 없다 — 어느 쪽을 고르든 다음 티켓이 어차피 다시 만든다.
        실제로 AI는 66초를 쓰고 두 번 다 실패했다. 그래서 판단 없이 한쪽을 취한다.

        ⚠️ `--ours`의 의미는 모드에 따라 뒤집힌다(rebase 중에는 upstream=원격, merge 중에는
        내 브랜치). **여기서는 그게 문제가 되지 않는다** — 어느 쪽이 이겨도 곧 재생성되는
        파일이므로, 모드별 분기 대신 결정적인 한 가지 규칙을 쓴다.
        """
        targets = [f for f in conflict_files if self._is_generated_file(f)]
        if not targets:
            return []

        resolved = []
        for f in targets:
            ok, out = self._run_git(working_dir, "checkout", "--ours", "--", f)
            if not ok:
                logger.warning(f"Generated-file auto-resolve failed (checkout) for {f}: {out}")
                continue
            ok, out = self._run_git(working_dir, "add", "--", f)
            if not ok:
                logger.warning(f"Generated-file auto-resolve failed (add) for {f}: {out}")
                continue
            resolved.append(f)

        if resolved:
            logger.info(
                f"Auto-resolved generated-file conflicts for ticket {ticket_id} without AI: {resolved}"
            )
        return resolved

    def _get_conflict_files(self, working_dir: str) -> List[str]:
        """Get list of files with merge conflicts"""
        success, output = self._run_git(working_dir, "diff", "--name-only", "--diff-filter=U")
        if not success or not output.strip():
            return []
        return [f.strip() for f in output.strip().split('\n') if f.strip()]

    def _is_binary_file(self, filepath: str) -> bool:
        """Check if a file is binary based on extension"""
        _, ext = os.path.splitext(filepath.lower())
        return ext in self.BINARY_EXTENSIONS

    def _separate_binary_conflicts(self, conflict_files: List[str]) -> Tuple[List[str], List[str]]:
        """
        Separate conflict files into text files and binary files.
        Binary files cannot be text-merged - choosing either side causes data loss.

        Returns:
            Tuple of (text_conflict_files, binary_conflict_files)
        """
        text_files = []
        binary_files = []
        for f in conflict_files:
            if self._is_binary_file(f):
                binary_files.append(f)
            else:
                text_files.append(f)
        return text_files, binary_files

    def _read_conflict_content(self, working_dir: str, conflict_files: List[str]) -> str:
        """Read the content of conflict files to provide context to AI"""
        contents = []
        for f in conflict_files:
            filepath = os.path.join(working_dir, f)
            try:
                with open(filepath, 'r', encoding='utf-8', errors='replace') as fh:
                    content = fh.read()
                    # Limit per file to avoid token explosion
                    if len(content) > 5000:
                        content = content[:5000] + "\n... (truncated)"
                    contents.append(f"### File: {f}\n```\n{content}\n```")
            except Exception as e:
                contents.append(f"### File: {f}\n(Could not read: {e})")
        return '\n\n'.join(contents)

    async def _attempt_conflict_resolution(self, working_dir: str, ticket_id: int, is_rebase: bool = True) -> bool:
        """
        Attempt to resolve merge conflicts using AI.
        Returns True if conflicts were successfully resolved, False otherwise.

        Steps:
        1. Auto-resolve binary file conflicts (accept remote version)
        2. Read conflict file contents and send to AI with detailed instructions
        3. For rebase: loop through rebase --continue until all steps are resolved
        """
        conflict_files = self._get_conflict_files(working_dir)

        if not conflict_files:
            logger.warning(f"No conflict files detected in {working_dir}")
            return False

        logger.info(f"Attempting conflict resolution for ticket {ticket_id}, conflicts in: {conflict_files}")

        # Step 1: Check for binary file conflicts - these cannot be merged
        text_conflict_files, binary_conflict_files = self._separate_binary_conflicts(conflict_files)

        if binary_conflict_files:
            logger.warning(
                f"Binary file conflicts detected for ticket {ticket_id}, "
                f"cannot auto-resolve without data loss: {binary_conflict_files}"
            )
            return False

        # Step 1.5: 생성 파일은 AI에 보내지 않고 즉시 해결한다.
        # 이것만 충돌했다면 아래 AI 호출 자체가 생략되고 바로 rebase 마무리로 넘어간다.
        auto_resolved = self._auto_resolve_generated_conflicts(
            working_dir, text_conflict_files, ticket_id
        )
        if auto_resolved:
            text_conflict_files = [f for f in text_conflict_files if f not in auto_resolved]

        # Step 2: Read conflict file contents for AI context
        conflict_content = self._read_conflict_content(working_dir, text_conflict_files)
        conflict_files_str = '\n'.join(text_conflict_files)

        prompt = f"""There are merge conflicts that need to be resolved in this repository.

## Conflict Files
{conflict_files_str}

## Conflict File Contents (with conflict markers)
{conflict_content}

## Resolution Instructions

1. **Read each conflict file** and find all conflict markers (`<<<<<<< HEAD`, `=======`, `>>>>>>>`)
2. **Understand both sides**:
   - The `<<<<<<< HEAD` side contains changes already pushed to remote by other tickets
   - The `>>>>>>>` side contains THIS ticket's changes
3. **Merge both changes together** whenever possible:
   - If both sides add different imports → keep ALL imports
   - If both sides add different functions/components → keep ALL of them
   - If both sides modify the same line differently → combine the intent of both changes
4. **Remove ALL conflict markers** (`<<<<<<<`, `=======`, `>>>>>>>`) from the files
5. After editing, run `git add <filename>` for each resolved file
6. **Do NOT run** `git rebase --continue` or `git merge --continue`

## Important
- You MUST actually edit the files to remove conflict markers
- The goal is to keep BOTH sets of changes working together
- If imports conflict, include all unique imports
- If database schemas conflict, include all columns/tables from both sides
- Respond with "RESOLVED" when done, or "CANNOT_RESOLVE" if truly impossible"""

        try:
            if text_conflict_files:
                response = await self._run_conflict_resolution_phase(
                    phase_name="resolve_merge_conflicts",
                    prompt=prompt,
                    working_dir=working_dir,
                    session_key=f"{ticket_id}_merge_conflicts",
                    ticket_id=ticket_id,
                    metadata={"is_rebase": is_rebase, "conflict_files": text_conflict_files},
                )
                if not response:
                    return False
                response = response.upper()

                # Check if AI indicated it cannot resolve
                if "CANNOT_RESOLVE" in response:
                    logger.warning(f"AI determined conflicts require human judgment for ticket {ticket_id}")
                    return False
            else:
                # 생성 파일만 충돌했다 — 판단할 것이 없으므로 AI를 부르지 않는다.
                logger.info(
                    f"Only generated-file conflicts for ticket {ticket_id}; skipping AI resolution"
                )

            # Verify conflicts are actually resolved
            remaining_conflicts = self._get_conflict_files(working_dir)
            if remaining_conflicts:
                logger.warning(f"Conflicts still remain after AI attempt: {remaining_conflicts}")
                return False

            # Stage all resolved files
            success, output = self._run_git(working_dir, "add", "-A")
            if not success:
                logger.error(f"Failed to stage resolved files: {output}")
                return False

            if is_rebase:
                # Loop through rebase steps - each step may have new conflicts
                max_rebase_steps = 10  # Safety limit
                for step in range(max_rebase_steps):
                    success, output = self._run_git(working_dir, "rebase", "--continue")
                    if success:
                        logger.info(f"Successfully resolved conflicts for ticket {ticket_id} (rebase step {step + 1})")
                        return True

                    # Check if new conflicts appeared in the next rebase step
                    if "conflict" in output.lower():
                        logger.info(f"New conflicts in rebase step {step + 2} for ticket {ticket_id}")
                        new_conflicts = self._get_conflict_files(working_dir)
                        if not new_conflicts:
                            logger.error(f"Rebase reports conflict but no conflict files found")
                            return False

                        # Check for binary conflicts
                        new_text_conflicts, new_binary_conflicts = self._separate_binary_conflicts(new_conflicts)

                        if new_binary_conflicts:
                            logger.warning(
                                f"Binary file conflicts at rebase step {step + 2} for ticket {ticket_id}: "
                                f"{new_binary_conflicts}"
                            )
                            return False

                        # 이 단계에서 새로 난 충돌도 생성 파일이면 AI 없이 해결하고 다음 단계로.
                        step_auto = self._auto_resolve_generated_conflicts(
                            working_dir, new_text_conflicts, ticket_id
                        )
                        if step_auto:
                            new_text_conflicts = [
                                f for f in new_text_conflicts if f not in step_auto
                            ]
                            if not new_text_conflicts:
                                continue  # 다음 rebase --continue 로

                        # Need AI for text conflicts in this step
                        new_content = self._read_conflict_content(working_dir, new_text_conflicts)
                        new_files_str = '\n'.join(new_text_conflicts)

                        step_prompt = f"""Continue resolving merge conflicts (rebase step {step + 2}).

## New Conflict Files
{new_files_str}

## Conflict File Contents
{new_content}

## Instructions
Same as before:
1. Read each file, find conflict markers (<<<<<<< HEAD, =======, >>>>>>>)
2. Merge BOTH sides together - keep all changes from both
3. Remove ALL conflict markers
4. Run `git add <filename>` for each resolved file
5. Do NOT run `git rebase --continue`
6. Respond with "RESOLVED" or "CANNOT_RESOLVE"."""

                        step_response = await self._run_conflict_resolution_phase(
                            phase_name="resolve_rebase_conflicts_step",
                            prompt=step_prompt,
                            working_dir=working_dir,
                            session_key=f"{ticket_id}_rebase_conflicts_{step + 2}",
                            ticket_id=ticket_id,
                            metadata={
                                "rebase_step": step + 2,
                                "conflict_files": new_text_conflicts,
                            },
                        )
                        if not step_response:
                            return False
                        step_response = step_response.upper()
                        if "CANNOT_RESOLVE" in step_response:
                            logger.warning(f"AI cannot resolve conflicts at rebase step {step + 2}")
                            return False

                        remaining = self._get_conflict_files(working_dir)
                        if remaining:
                            logger.warning(f"Conflicts still remain at rebase step {step + 2}: {remaining}")
                            return False

                        self._run_git(working_dir, "add", "-A")
                        # Loop will continue with rebase --continue
                    else:
                        logger.error(f"Rebase --continue failed (non-conflict): {output}")
                        return False

                logger.error(f"Exceeded max rebase steps ({max_rebase_steps}) for ticket {ticket_id}")
                return False

            logger.info(f"Successfully resolved merge conflicts for ticket {ticket_id}")
            return True

        except Exception as e:
            logger.error(f"Error during AI conflict resolution for ticket {ticket_id}: {e}")
            return False

    async def commit_only(
        self,
        working_dir: str,
        commit_message: str,
        ticket_id: int,
        expected_repo_url: Optional[str] = None,
        expected_branch: Optional[str] = None
    ) -> Tuple[bool, Optional[str], Optional[str]]:
        """
        Stage all changes and commit locally (NO push).
        Returns: (success, commit_hash, error_reason)

        Use this when you need to review code before pushing.
        Follow up with pull_and_push() after review passes.
        """
        # Safety check
        safety_result = self._safety_check(working_dir, expected_repo_url, expected_branch)
        if safety_result:
            return False, None, safety_result

        if not self.has_changes(working_dir):
            logger.info(f"No changes to commit in {working_dir}")
            return True, None, None

        # Stage all changes
        success, output = self._run_git(working_dir, "add", "-A")
        if not success:
            logger.error(f"Failed to stage changes: {output}")
            return False, None, None

        # Commit
        full_message = f"{commit_message}\n\nTicket #{ticket_id}"
        success, output = self._run_git(working_dir, "commit", "-m", full_message)
        if not success:
            logger.error(f"Failed to commit: {output}")
            return False, None, None

        # Get commit hash
        success, commit_hash = self._run_git(working_dir, "rev-parse", "HEAD")
        if not success:
            return False, None, None

        logger.info(f"Committed locally: {commit_hash.strip()}")
        return True, commit_hash.strip(), None

    def detect_ticket_self_commit(self, working_dir: str, ticket_id: int,
                                  since_clone_only: bool = False) -> Optional[str]:
        """
        Detect a commit the AI made itself for this ticket, violating the
        "never run git commit/push" rule.

        When the AI runs `git commit` (and often `git push`) during execution, the
        working tree is left clean, so commit_only() finds nothing and returns no
        hash. The executor would then wrongly fail the ticket as `no_code_change`
        even though the work is fully committed (and possibly already pushed) — the
        false-negative seen on Ticket #2612 (commit cc1441b was live on dev while
        the ticket was marked FAILED).

        Returns the hash of the newest such commit, or None. Two signals, in order:

        1. A commit whose message carries the literal marker "[Ticket #{ticket_id}]".
        2. Fallback — HEAD moved since the clone (see `_commit_made_since_clone`).
           Message matching alone is not enough: the AI writes whatever message it
           likes, and Ticket #2798 was failed as `no_code_change` while its fix was
           already live on dev because the AI titled it "Fix: … (#2798)" instead of
           using the marker.
        """
        try:
            marker = f"[Ticket #{ticket_id}]"
            # `since_clone_only` (branch flow): the clone may BE this ticket's work branch from an
            # earlier run, whose HEAD already carries the marker — that commit is the previous
            # run's, not this run's. Only commits after the clone point count.
            log_range = []
            if since_clone_only:
                ok, reflog = self._run_git(working_dir, "reflog", "show", "HEAD", "--format=%H")
                points = [ln.strip() for ln in reflog.splitlines() if ln.strip()] if ok else []
                if points:
                    log_range = [f"{points[-1]}..HEAD"]
            success, output = self._run_git(
                working_dir, "log", "-n", "30", *log_range,
                "--fixed-strings", f"--grep={marker}",
                "--format=%H",
            )
            if success and output.strip():
                return output.strip().splitlines()[0].strip()

            return self._commit_made_since_clone(working_dir)
        except Exception as e:
            logger.error(f"detect_ticket_self_commit failed for ticket {ticket_id}: {e}")
            return None

    def _commit_made_since_clone(self, working_dir: str) -> Optional[str]:
        """
        HEAD, if it has moved since this workspace was cloned — else None.

        The workspace is a fresh single-ticket clone, so a HEAD that differs from
        the clone point was necessarily moved during THIS run, whatever the commit
        message says.

        The clone point is read from HEAD's **reflog** (its oldest entry is git's
        own "clone: from …"), NOT from the remote-tracking ref: `git push` updates
        `origin/{branch}` locally, so an `@{u}..HEAD` range is empty in precisely
        the case that matters most — the AI committed *and* pushed (Ticket #2798).
        A repo with reflogs disabled yields no entries and returns None, leaving
        the previous behavior untouched.
        """
        success, output = self._run_git(
            working_dir, "reflog", "show", "HEAD", "--format=%H"
        )
        entries = [line.strip() for line in output.splitlines() if line.strip()] if success else []
        if len(entries) < 2:
            return None

        head, clone_point = entries[0], entries[-1]
        return head if head != clone_point else None

    async def pull_and_push(
        self,
        working_dir: str,
        ticket_id: int = 0,
        before_push=None,
    ) -> Tuple[bool, Optional[str], Optional[str], Optional[str]]:
        """
        Pull latest and push already-committed changes to remote.
        Returns: (success, commit_hash, commit_url, error_reason)

        Call after commit_only() + review passes.

        `before_push(sha)` (async) runs after the pull — so with the exact HEAD that is
        about to be pushed, rebase/merge already applied — and right before the push. The
        executor uses it to check its claim is still current and to journal "about to push
        <sha>" (run_fence); it may raise to abort the push.
        """
        # Check if we have a remote tracking branch
        success, tracking_branch = self._run_git(working_dir, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        has_upstream = success and tracking_branch.strip()

        if has_upstream:
            logger.info(f"Pulling latest changes before push in {working_dir}")
            success, output = self._run_git(working_dir, "pull", "--no-rebase")
            if not success:
                if "conflict" in output.lower() or "merge conflict" in output.lower():
                    resolved = await self._attempt_conflict_resolution(working_dir, ticket_id, is_rebase=False)
                    if not resolved:
                        self._run_git(working_dir, "merge", "--abort")
                        success, output = self._run_git(working_dir, "pull", "--rebase")
                        if not success:
                            if "conflict" in output.lower():
                                resolved = await self._attempt_conflict_resolution(working_dir, ticket_id, is_rebase=True)
                                if not resolved:
                                    self._run_git(working_dir, "rebase", "--abort")
                                    return False, None, None, "merge_conflict"
                            else:
                                self._run_git(working_dir, "rebase", "--abort")
                                return False, None, None, "merge_conflict"
                    else:
                        self._run_git(working_dir, "commit", "--no-edit")
                else:
                    success, output = self._run_git(working_dir, "pull", "--rebase")
                    if not success:
                        if "conflict" in output.lower():
                            resolved = await self._attempt_conflict_resolution(working_dir, ticket_id, is_rebase=True)
                            if not resolved:
                                self._run_git(working_dir, "rebase", "--abort")
                                return False, None, None, "merge_conflict"
                        else:
                            return False, None, None, None
        else:
            logger.info(f"No upstream branch, skipping pull in {working_dir}")

        success, commit_hash = self._run_git(working_dir, "rev-parse", "HEAD")
        if not success:
            return False, None, None, None

        if before_push is not None:
            await before_push(commit_hash.strip())

        success, output = self._run_git(working_dir, "push")
        if not success:
            success, output = self._run_git(working_dir, "push", "-u", "origin", "HEAD")
            if not success:
                return False, commit_hash, None, None

        repo_info = self.get_github_repo_info(working_dir)
        commit_url = None
        if repo_info:
            owner, repo = repo_info
            commit_url = f"https://github.com/{owner}/{repo}/commit/{commit_hash}"

        logger.info(f"Successfully pushed: {commit_hash}")
        return True, commit_hash, commit_url, None

    def _safety_check(self, working_dir, expected_repo_url, expected_branch):
        """Check repo URL and branch match. Returns error_reason or None."""
        if expected_repo_url:
            success, actual_remote_url = self._run_git(working_dir, "remote", "get-url", "origin")
            if success and actual_remote_url:
                actual_remote_url = actual_remote_url.strip()
                expected_normalized = expected_repo_url.replace('.git', '').lower()
                actual_normalized = actual_remote_url.replace('.git', '').lower()
                if actual_normalized.startswith('git@github.com:'):
                    actual_normalized = actual_normalized.replace('git@github.com:', 'https://github.com/')
                if expected_normalized.startswith('git@github.com:'):
                    expected_normalized = expected_normalized.replace('git@github.com:', 'https://github.com/')
                if expected_normalized not in actual_normalized and actual_normalized not in expected_normalized:
                    logger.error(f"🚨 SAFETY CHECK FAILED: Repository mismatch! Expected: {expected_repo_url}, Actual: {actual_remote_url}")
                    self._run_git(working_dir, "reset", "--hard", "HEAD")
                    return "safety_check_failed"

        if expected_branch:
            success, actual_branch = self._run_git(working_dir, "rev-parse", "--abbrev-ref", "HEAD")
            if success and actual_branch:
                if actual_branch.strip() != expected_branch:
                    logger.error(f"🚨 SAFETY CHECK FAILED: Branch mismatch! Expected: {expected_branch}, Actual: {actual_branch.strip()}")
                    self._run_git(working_dir, "reset", "--hard", "HEAD")
                    return "safety_check_failed"
        return None

    async def commit_and_push(
        self,
        working_dir: str,
        commit_message: str,
        ticket_id: int,
        expected_repo_url: Optional[str] = None,
        expected_branch: Optional[str] = None
    ) -> Tuple[bool, Optional[str], Optional[str], Optional[str]]:
        """
        Stage all changes, commit, and push to remote. (Backward compatible)
        Returns: (success, commit_hash, commit_url, error_reason)

        For new code, prefer commit_only() + pull_and_push() for review-before-push flow.
        """
        # Step 1: Commit only
        commit_ok, commit_hash, commit_error = await self.commit_only(
            working_dir, commit_message, ticket_id, expected_repo_url, expected_branch
        )
        if not commit_ok:
            return False, None, None, commit_error
        if not commit_hash:
            # No changes to commit
            return True, None, None, None

        # Step 2: Pull and push
        push_ok, final_hash, commit_url, push_error = await self.pull_and_push(
            working_dir, ticket_id
        )
        if not push_ok:
            return False, final_hash or commit_hash, commit_url, push_error

        return True, final_hash or commit_hash, commit_url, None
    def cleanup_workspace(self, workspace: IsolatedWorkspace) -> bool:
        """Clean up an isolated workspace after ticket processing"""
        try:
            if workspace.base_dir and workspace.base_dir.exists():
                # On Windows, kill any git processes that may hold file locks
                if os.name == "nt":
                    self._kill_git_processes(workspace.base_dir)
                    import time
                    time.sleep(1)
                shutil.rmtree(workspace.base_dir, onerror=_rmtree_on_error)
                logger.info(f"Cleaned up workspace for ticket {workspace.ticket_id}")
            return True
        except Exception as e:
            logger.error(f"Failed to cleanup workspace for ticket {workspace.ticket_id}: {e}")
            return False

    @staticmethod
    def _kill_git_processes(workspace_dir: Path):
        """Kill git processes that may hold locks on workspace files (Windows only)."""
        try:
            import subprocess
            result = subprocess.run(
                ["wmic", "process", "where",
                 f"commandline like '%{workspace_dir.name}%' and name='git.exe'",
                 "get", "processid"],
                capture_output=True, text=True, timeout=10
            )
            for line in result.stdout.strip().split("\n"):
                line = line.strip()
                if line.isdigit():
                    subprocess.run(["taskkill", "/F", "/PID", line],
                                   capture_output=True, timeout=5)
        except Exception:
            pass  # Best effort

    def cleanup_all_workspaces(self, skip_ticket_ids: Optional[set] = None) -> int:
        """Clean up all isolated workspaces (for maintenance/startup).

        Args:
            skip_ticket_ids: ticket IDs whose workspace must be left alone because
                the ticket is still executing. Deleting a live workspace races the
                subprocesses writing into it (a `npm install` mid-flight is what
                started ticket #2688's failure) and leaves half-deleted trees
                behind. Callers pass this at *shutdown*; startup passes nothing,
                since anything left over then is genuinely orphaned.
        """
        skip = {f"ticket_{tid}" for tid in (skip_ticket_ids or ())}
        count = 0
        try:
            if self.ISOLATED_WORKSPACES_DIR.exists():
                for item in self.ISOLATED_WORKSPACES_DIR.iterdir():
                    # ticket_* = per-ticket execution; chat_* = per-conversation code-mode
                    # clones (conversation_service.ensure_conversation_clone); spec_verify_* =
                    # per-project clones used to check the spec against the real code
                    # (spec_code_verifier.ensure_spec_clone).
                    if item.is_dir() and item.name.startswith(("ticket_", "chat_", "spec_verify_")):
                        if item.name in skip:
                            logger.info(f"Skipping cleanup of in-flight workspace {item.name}")
                            continue
                        try:
                            shutil.rmtree(item, onerror=_rmtree_on_error)
                            count += 1
                        except Exception as e:
                            # One stubborn workspace must not abort the whole sweep
                            logger.warning(f"Failed to clean workspace {item.name}: {e}")
                logger.info(f"Cleaned up {count} isolated workspaces")
        except Exception as e:
            logger.error(f"Error cleaning up workspaces: {e}")
        return count

    def cleanup_legacy_workspaces(self) -> int:
        """Remove clones left in the PRE-MOVE in-repo roots.

        Startup-only, and deliberately NOT folded into ``cleanup_all_workspaces``: that
        method is monkeypatched to a tmp dir in tests, so a second hard-coded root inside
        it would have tests deleting a developer's real ``<repo>/isolated_workspaces``.

        Nothing writes to these paths any more (see app/core/workspace_paths.py), so
        anything found is orphaned by definition — but left alone it sits inside the repo
        forever, dirtying `git status` and getting picked up by repo-wide globs.
        """
        count = 0
        for legacy in (workspace_paths.LEGACY_ISOLATED_WORKSPACES_DIR,
                       workspace_paths.LEGACY_CI_WORKSPACE_DIR):
            # An override (FACTORY_WORKSPACES_ROOT) could point back at a legacy path; never
            # delete the root we are actively using.
            if legacy in (self.ISOLATED_WORKSPACES_DIR, workspace_paths.CI_WORKSPACE_DIR):
                continue
            try:
                if not legacy.exists():
                    continue
                for item in legacy.iterdir():
                    if item.is_dir() and item.name.startswith(
                        ("ticket_", "chat_", "spec_verify_", "ci_request_")
                    ):
                        try:
                            shutil.rmtree(item, onerror=_rmtree_on_error)
                            count += 1
                        except Exception as e:
                            logger.warning(f"Failed to clean legacy workspace {item}: {e}")
            except Exception as e:
                logger.error(f"Error cleaning legacy workspaces under {legacy}: {e}")
        if count:
            logger.info(f"Cleaned up {count} leftover workspaces from the pre-move in-repo roots")
        return count

    def get_active_workspaces(self) -> list:
        """Get list of active workspace directories"""
        workspaces = []
        try:
            if self.ISOLATED_WORKSPACES_DIR.exists():
                for item in self.ISOLATED_WORKSPACES_DIR.iterdir():
                    if item.is_dir() and item.name.startswith("ticket_"):
                        workspaces.append(item.name)
        except Exception as e:
            logger.error(f"Error listing workspaces: {e}")
        return workspaces

    def get_project_structure(self, working_dir: str) -> Optional[str]:
        """
        Get project structure from git repository.

        Args:
            working_dir: Working directory path (git repository)

        Returns:
            Structure content from project_structure.md or None if doesn't exist
        """
        cache_path = Path(working_dir) / "project_structure.md"
        try:
            if cache_path.exists():
                with open(cache_path, 'r', encoding='utf-8') as f:
                    content = f.read()
                logger.info(f"Loaded project structure from {cache_path}")
                return content
            else:
                logger.info(f"No project structure found at {cache_path}")
                return None
        except Exception as e:
            logger.error(f"Failed to read project structure from {cache_path}: {e}")
            return None

    def save_project_structure(self, working_dir: str, structure_content: str) -> bool:
        """
        Save project structure to git repository.

        Args:
            working_dir: Working directory path (git repository)
            structure_content: Project structure content to save

        Returns:
            True if saved successfully, False otherwise
        """
        cache_path = Path(working_dir) / "project_structure.md"
        try:
            with open(cache_path, 'w', encoding='utf-8') as f:
                f.write(structure_content)
            logger.info(f"Saved project structure to {cache_path}")
            return True
        except Exception as e:
            logger.error(f"Failed to save project structure to {cache_path}: {e}")
            return False

    def get_documents(self, working_dir: str) -> Optional[Dict[str, str]]:
        """
        Get all documents from documents/ directory in git repository.

        Args:
            working_dir: Working directory path (git repository)

        Returns:
            Dict of {filename: content} or None if directory doesn't exist
        """
        from typing import Dict
        documents_dir = Path(working_dir) / "documents"

        try:
            if not documents_dir.exists() or not documents_dir.is_dir():
                logger.info(f"No documents directory found at {documents_dir}")
                return None

            documents = {}
            for ext in ['.md', '.txt', '.rst']:
                for doc_file in documents_dir.rglob(f'*{ext}'):
                    try:
                        relative_path = doc_file.relative_to(documents_dir)
                        with open(doc_file, 'r', encoding='utf-8') as f:
                            content = f.read()
                        documents[str(relative_path)] = content
                    except Exception as e:
                        logger.warning(f"Failed to read document {doc_file}: {e}")

            if documents:
                logger.info(f"Loaded {len(documents)} documents from {documents_dir}")
                return documents
            else:
                logger.info(f"No documents found in {documents_dir}")
                return None

        except Exception as e:
            logger.error(f"Failed to read documents from {documents_dir}: {e}")
            return None

    def save_documents(self, working_dir: str, documents: Dict[str, str]) -> bool:
        """
        Save documents to documents/ directory in git repository.

        Args:
            working_dir: Working directory path (git repository)
            documents: Dict of {filename: content} to save

        Returns:
            True if saved successfully, False otherwise
        """
        from typing import Dict
        documents_dir = Path(working_dir) / "documents"

        try:
            # Create documents directory if it doesn't exist
            documents_dir.mkdir(parents=True, exist_ok=True)

            for filename, content in documents.items():
                file_path = documents_dir / filename
                # Create parent directories if needed
                file_path.parent.mkdir(parents=True, exist_ok=True)

                with open(file_path, 'w', encoding='utf-8') as f:
                    f.write(content)
                logger.info(f"Saved document to {file_path}")

            logger.info(f"Saved {len(documents)} documents to {documents_dir}")
            return True

        except Exception as e:
            logger.error(f"Failed to save documents to {documents_dir}: {e}")
            return False


isolated_git_service = IsolatedGitService()
