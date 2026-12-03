"""
GitHub API Service for repository operations
"""
import logging
import os
import subprocess
import json
import shutil
import tempfile
from pathlib import Path
from typing import Callable, Optional, Tuple

logger = logging.getLogger(__name__)


from app.core.repo_defaults import template_repo_url as _template_repo_url


def strip_web_screens(repo: Path) -> str:
    """ts_api (API 만): the TypeScript template minus its `web/` workspace. Returns the commit
    message. The lockfile goes too — it pins the web packages, so `npm ci` would refuse it; the
    first install regenerates it."""
    shutil.rmtree(repo / "web")
    pkg_path = repo / "package.json"
    pkg = json.loads(pkg_path.read_text())
    pkg["workspaces"] = [w for w in pkg.get("workspaces", []) if w != "web"]
    pkg["scripts"] = {k: v for k, v in pkg.get("scripts", {}).items() if "-w web" not in v}
    pkg_path.write_text(json.dumps(pkg, indent=2, ensure_ascii=False) + "\n")
    (repo / "package-lock.json").unlink(missing_ok=True)
    return "API 전용으로 생성 — 웹 화면(web/) 제외"


class GitHubService:
    """Service for GitHub repository operations"""

    # app/core/repo_defaults.py — the WooDangTT org is gone; FACTORY_TEMPLATE_REPO_URL overrides
    TEMPLATE_REPO_URL = _template_repo_url()
    TEMPLATE_BRANCH = "main"

    def __init__(self):
        self.github_token = os.getenv("GITHUB_TOKEN")

    def create_branch_from_template(
        self, new_branch_name: str, template_url: Optional[str] = None,
        prepare: Optional[Callable[[Path], str]] = None,
    ) -> Tuple[bool, str, str]:
        """
        Create a new branch from template repository's main branch

        Args:
            new_branch_name: Name of the new branch (e.g., "project_123")
            template_url: the template to branch from (default: the Next.js template;
                `repo_defaults.template_for_stack` picks it per stack)
            prepare: edits the fresh branch before the push (e.g. `strip_web_screens`) and
                returns the commit message

        Returns:
            Tuple[bool, str, str]: (success, branch_name, error_message)
        """
        try:
            # Create temporary directory for git operations
            with tempfile.TemporaryDirectory() as temp_dir:
                temp_path = Path(temp_dir)

                # Clone the template repository (shallow clone for speed)
                template_url = template_url or self.TEMPLATE_REPO_URL
                logger.info(f"Cloning template repository: {template_url}")
                clone_cmd = [
                    "git", "clone",
                    "--depth", "1",
                    "--branch", self.TEMPLATE_BRANCH,
                    template_url,
                    str(temp_path / "repo")
                ]

                result = subprocess.run(
                    clone_cmd,
                    capture_output=True,
                    text=True,
                    timeout=60
                )

                if result.returncode != 0:
                    error_msg = f"Failed to clone repository: {result.stderr}"
                    logger.error(error_msg)
                    return False, "", error_msg

                repo_path = temp_path / "repo"

                # Create and checkout new branch
                logger.info(f"Creating new branch: {new_branch_name}")
                checkout_cmd = ["git", "checkout", "-b", new_branch_name]
                result = subprocess.run(
                    checkout_cmd,
                    cwd=repo_path,
                    capture_output=True,
                    text=True,
                    timeout=30
                )

                if result.returncode != 0:
                    error_msg = f"Failed to create branch: {result.stderr}"
                    logger.error(error_msg)
                    return False, "", error_msg

                if prepare is not None:
                    message = prepare(repo_path)
                    for cmd in (["git", "add", "-A"],
                                ["git", "-c", "user.name=Dev Factory", "-c", "user.email=dev-factory@noreply.com",
                                 "commit", "-q", "-m", message]):
                        result = subprocess.run(cmd, cwd=repo_path, capture_output=True, text=True, timeout=30)
                        if result.returncode != 0:
                            error_msg = f"Failed to prepare branch ({' '.join(cmd[:2])}): {result.stderr}"
                            logger.error(error_msg)
                            return False, "", error_msg

                # Configure git credentials if token is available
                if self.github_token:
                    # Set up credential helper for this repository
                    credential_cmd = [
                        "git", "config", "--local",
                        "credential.helper",
                        f"!f() {{ echo 'username=git'; echo 'password={self.github_token}'; }}; f"
                    ]
                    subprocess.run(credential_cmd, cwd=repo_path, capture_output=True)

                # Push new branch to remote
                logger.info(f"Pushing new branch to remote: {new_branch_name}")
                push_cmd = ["git", "push", "origin", new_branch_name]
                result = subprocess.run(
                    push_cmd,
                    cwd=repo_path,
                    capture_output=True,
                    text=True,
                    timeout=60
                )

                if result.returncode != 0:
                    error_msg = f"Failed to push branch: {result.stderr}"
                    logger.error(error_msg)

                    # Check if it's an authentication error
                    if "Authentication failed" in result.stderr or "could not read Username" in result.stderr:
                        return False, "", "GitHub authentication failed: please set the GITHUB_TOKEN environment variable"

                    return False, "", error_msg

                logger.info(f"Successfully created branch: {new_branch_name}")
                return True, new_branch_name, ""

        except subprocess.TimeoutExpired:
            error_msg = "Git operation timed out"
            logger.error(error_msg)
            return False, "", error_msg
        except Exception as e:
            error_msg = f"Unexpected error: {str(e)}"
            logger.error(error_msg)
            return False, "", error_msg

    def verify_branch_exists(self, branch_name: str, repository_url: str = None) -> bool:
        """
        Verify if a branch exists in the remote repository

        Args:
            branch_name: Name of the branch to verify
            repository_url: Repository URL (defaults to template repository)

        Returns:
            bool: True if branch exists, False otherwise
        """
        repo_url = repository_url or self.TEMPLATE_REPO_URL

        try:
            # Use git ls-remote to check if branch exists
            cmd = ["git", "ls-remote", "--heads", repo_url, f"refs/heads/{branch_name}"]
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30
            )

            if result.returncode != 0:
                logger.error(f"Failed to verify branch: {result.stderr}")
                return False

            # If output is empty, branch doesn't exist
            if not result.stdout.strip():
                logger.error(f"Branch {branch_name} not found in remote repository")
                return False

            logger.info(f"Verified branch exists: {branch_name}")
            return True

        except subprocess.TimeoutExpired:
            logger.error("Branch verification timed out")
            return False
        except Exception as e:
            logger.error(f"Error verifying branch: {str(e)}")
            return False

    def verify_documents_uploaded(
        self,
        branch_name: str,
        expected_filenames: list,
        repository_url: str = None
    ) -> Tuple[bool, str]:
        """
        Verify that document files were successfully uploaded to the branch

        Args:
            branch_name: Name of the branch to check
            expected_filenames: List of filenames that should exist in documents/ directory
            repository_url: Repository URL (defaults to template repository)

        Returns:
            Tuple[bool, str]: (success, error_message)
        """
        if not expected_filenames:
            return True, ""

        repo_url = repository_url or self.TEMPLATE_REPO_URL

        try:
            # Create temporary directory for git operations
            with tempfile.TemporaryDirectory() as temp_dir:
                temp_path = Path(temp_dir)

                # Clone the repository with the specific branch
                logger.info(f"Verifying documents in branch {branch_name}")
                clone_cmd = [
                    "git", "clone",
                    "--depth", "1",
                    "--branch", branch_name,
                    repo_url,
                    str(temp_path / "repo")
                ]

                result = subprocess.run(
                    clone_cmd,
                    capture_output=True,
                    text=True,
                    timeout=60
                )

                if result.returncode != 0:
                    error_msg = f"Failed to clone repository for verification: {result.stderr}"
                    logger.error(error_msg)
                    return False, error_msg

                repo_path = temp_path / "repo"
                documents_dir = repo_path / "documents"

                # Check if documents directory exists
                if not documents_dir.exists():
                    error_msg = "documents/ directory does not exist"
                    logger.error(error_msg)
                    return False, error_msg

                # Check if all expected files exist
                missing_files = []
                for filename in expected_filenames:
                    file_path = documents_dir / filename
                    if not file_path.exists():
                        missing_files.append(filename)

                if missing_files:
                    error_msg = f"Files not uploaded: {', '.join(missing_files)}"
                    logger.error(error_msg)
                    return False, error_msg

                logger.info(f"All {len(expected_filenames)} documents verified successfully")
                return True, ""

        except subprocess.TimeoutExpired:
            error_msg = "Document verification timed out"
            logger.error(error_msg)
            return False, error_msg
        except Exception as e:
            error_msg = f"Error verifying documents: {str(e)}"
            logger.error(error_msg)
            return False, error_msg

    def get_template_info(self, stack: Optional[str] = None) -> dict:
        """Get template repository information (per stack — app/core/stacks.py)"""
        from app.core.repo_defaults import template_for_stack
        return {
            "repository_url": template_for_stack(stack) if stack else self.TEMPLATE_REPO_URL,
            "branch": self.TEMPLATE_BRANCH
        }

    def add_documents_to_branch(
        self,
        branch_name: str,
        documents: list,
        repository_url: str = None
    ) -> Tuple[bool, str]:
        """
        Add document files to documents/ directory in the branch and push

        Args:
            branch_name: Name of the branch to add documents to
            documents: List of tuples (filename, content_bytes)
            repository_url: Repository URL (defaults to template repository)

        Returns:
            Tuple[bool, str]: (success, error_message)
        """
        if not documents:
            return True, ""

        repo_url = repository_url or self.TEMPLATE_REPO_URL

        try:
            # Create temporary directory for git operations
            with tempfile.TemporaryDirectory() as temp_dir:
                temp_path = Path(temp_dir)

                # Clone the repository with the specific branch
                logger.info(f"Cloning repository branch {branch_name}: {repo_url}")
                clone_cmd = [
                    "git", "clone",
                    "--depth", "1",
                    "--branch", branch_name,
                    repo_url,
                    str(temp_path / "repo")
                ]

                result = subprocess.run(
                    clone_cmd,
                    capture_output=True,
                    text=True,
                    timeout=60
                )

                if result.returncode != 0:
                    error_msg = f"Failed to clone repository: {result.stderr}"
                    logger.error(error_msg)
                    return False, error_msg

                repo_path = temp_path / "repo"
                documents_dir = repo_path / "documents"

                # Create documents directory if it doesn't exist
                documents_dir.mkdir(parents=True, exist_ok=True)

                # Write all document files
                for filename, content_bytes in documents:
                    file_path = documents_dir / filename
                    with open(file_path, 'wb') as f:
                        f.write(content_bytes)
                    logger.info(f"Added document: {filename}")

                # Configure git user (required for commit)
                subprocess.run(
                    ["git", "config", "user.name", "Dev Factory"],
                    cwd=repo_path,
                    capture_output=True
                )
                subprocess.run(
                    ["git", "config", "user.email", "dev-factory@noreply.com"],
                    cwd=repo_path,
                    capture_output=True
                )

                # Add all files in documents directory
                add_cmd = ["git", "add", "documents/"]
                result = subprocess.run(
                    add_cmd,
                    cwd=repo_path,
                    capture_output=True,
                    text=True,
                    timeout=30
                )

                if result.returncode != 0:
                    error_msg = f"Failed to add documents: {result.stderr}"
                    logger.error(error_msg)
                    return False, error_msg

                # Commit changes
                commit_message = f"Add project documents ({len(documents)} files)"
                commit_cmd = ["git", "commit", "-m", commit_message]
                result = subprocess.run(
                    commit_cmd,
                    cwd=repo_path,
                    capture_output=True,
                    text=True,
                    timeout=30
                )

                if result.returncode != 0:
                    error_msg = f"Failed to commit documents: {result.stderr}"
                    logger.error(error_msg)
                    return False, error_msg

                # Configure git credentials if token is available
                if self.github_token:
                    credential_cmd = [
                        "git", "config", "--local",
                        "credential.helper",
                        f"!f() {{ echo 'username=git'; echo 'password={self.github_token}'; }}; f"
                    ]
                    subprocess.run(credential_cmd, cwd=repo_path, capture_output=True)

                # Push changes to remote
                logger.info(f"Pushing documents to branch: {branch_name}")
                push_cmd = ["git", "push", "origin", branch_name]
                result = subprocess.run(
                    push_cmd,
                    cwd=repo_path,
                    capture_output=True,
                    text=True,
                    timeout=60
                )

                if result.returncode != 0:
                    error_msg = f"Failed to push documents: {result.stderr}"
                    logger.error(error_msg)

                    if "Authentication failed" in result.stderr or "could not read Username" in result.stderr:
                        return False, "GitHub authentication failed: please set the GITHUB_TOKEN environment variable"

                    return False, error_msg

                logger.info(f"Successfully added {len(documents)} documents to branch: {branch_name}")
                return True, ""

        except subprocess.TimeoutExpired:
            error_msg = "Git operation timed out"
            logger.error(error_msg)
            return False, error_msg
        except Exception as e:
            error_msg = f"Unexpected error: {str(e)}"
            logger.error(error_msg)
            return False, error_msg


# Singleton instance
github_service = GitHubService()
