import subprocess
import logging
import re
from typing import Optional, Tuple, List

logger = logging.getLogger(__name__)


class GitService:
    """Service for git operations"""

    def _run_git(self, working_dir: str, *args) -> Tuple[bool, str]:
        """Run a git command and return success status and output"""
        try:
            result = subprocess.run(
                ["git"] + list(args),
                cwd=working_dir,
                capture_output=True,
                text=True,
                timeout=60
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

    def has_changes(self, working_dir: str) -> bool:
        """Check if there are uncommitted changes"""
        success, output = self._run_git(working_dir, "status", "--porcelain")
        return success and bool(output.strip())

    def get_remote_url(self, working_dir: str) -> Optional[str]:
        """Get the remote origin URL"""
        success, output = self._run_git(working_dir, "remote", "get-url", "origin")
        if success:
            return output
        return None

    def get_github_repo_info(self, working_dir: str) -> Optional[Tuple[str, str]]:
        """Extract owner and repo name from remote URL"""
        remote_url = self.get_remote_url(working_dir)
        if not remote_url:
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

    def commit_and_push(
        self,
        working_dir: str,
        commit_message: str,
        ticket_id: Optional[int] = None,
        files_to_add: Optional[List[str]] = None
    ) -> Tuple[bool, Optional[str], Optional[str]]:
        """
        Stage changes, commit, and push to remote.

        Args:
            working_dir: Git repository path
            commit_message: Commit message
            ticket_id: Optional ticket ID to append to commit message
            files_to_add: Optional list of specific files to add (default: all changes with -A)

        Returns: (success, commit_hash, commit_url)
        """
        # Check for changes first
        if not self.has_changes(working_dir):
            logger.info(f"No changes to commit in {working_dir}")
            return True, None, None

        # Stage changes
        if files_to_add:
            # Stage specific files
            for file_path in files_to_add:
                success, output = self._run_git(working_dir, "add", file_path)
                if not success:
                    logger.error(f"Failed to stage file {file_path}: {output}")
                    return False, None, None
        else:
            # Stage all changes
            success, output = self._run_git(working_dir, "add", "-A")
            if not success:
                logger.error(f"Failed to stage changes: {output}")
                return False, None, None

        # Commit
        full_message = f"{commit_message}\n\nTicket #{ticket_id}" if ticket_id else commit_message
        success, output = self._run_git(working_dir, "commit", "-m", full_message)
        if not success:
            logger.error(f"Failed to commit: {output}")
            return False, None, None

        # Get commit hash
        success, commit_hash = self._run_git(working_dir, "rev-parse", "HEAD")
        if not success:
            logger.error(f"Failed to get commit hash: {commit_hash}")
            return False, None, None

        # Push to remote
        success, output = self._run_git(working_dir, "push")
        if not success:
            logger.error(f"Failed to push: {output}")
            # Try to push with upstream if not set
            success, output = self._run_git(working_dir, "push", "-u", "origin", "HEAD")
            if not success:
                logger.error(f"Failed to push with upstream: {output}")
                return False, commit_hash, None

        # Generate commit URL
        repo_info = self.get_github_repo_info(working_dir)
        commit_url = None
        if repo_info:
            owner, repo = repo_info
            commit_url = f"https://github.com/{owner}/{repo}/commit/{commit_hash}"

        logger.info(f"Successfully committed and pushed: {commit_hash}")
        return True, commit_hash, commit_url

    def get_current_branch(self, working_dir: str) -> Optional[str]:
        """Get the current branch name"""
        success, output = self._run_git(working_dir, "rev-parse", "--abbrev-ref", "HEAD")
        if success:
            return output
        return None

    def pull(self, working_dir: str) -> bool:
        """Pull latest changes from remote"""
        success, _ = self._run_git(working_dir, "pull")
        return success


git_service = GitService()
