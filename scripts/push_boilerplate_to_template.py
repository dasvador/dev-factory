#!/usr/bin/env python3
"""
Push pre-built boilerplate files to the jang2su-prototype template repository.

These files eliminate recurring bugs by providing canonical implementations
that AI can import instead of recreating from scratch every ticket.

Boilerplate source files are stored in scripts/boilerplate/ directory.

Usage:
    python3 scripts/push_boilerplate_to_template.py          # Execute
    python3 scripts/push_boilerplate_to_template.py --dry-run # Preview only
"""

import os
import subprocess
import sys
from pathlib import Path

# same variable + default as app/core/repo_defaults.py (not imported: this script runs without
# the app's DB config); tests/test_repo_defaults.py pins the two together
TEMPLATE_REPO_URL = (os.environ.get("FACTORY_TEMPLATE_REPO_URL")
                     or "https://github.com/dasvador/project-default").strip().rstrip("/")
TEMPLATE_BRANCH = "main"

SCRIPT_DIR = Path(__file__).parent.absolute()
BOILERPLATE_DIR = SCRIPT_DIR / "boilerplate"

# Files to push (relative paths within boilerplate directory)
BOILERPLATE_FILES = [
    ".gitignore",
    "src/utils/logger.ts",
    "src/lib/db.ts",
    "src/app/api/health/route.ts",  # public initDb warm-up/health endpoint (Fix B)
    "package.json",
    # Email/password auth — self-contained, project-agnostic utilities harvested
    # from the verified minnanocare #80 implementation. These bake in recurring-bug
    # fixes (scrypt Buffer salt #1848, fail-closed CSRF, HIBP fail-open #2169) so AI
    # imports them instead of regenerating from the guide each ticket. See
    # social_login_guide.md §11 (the coupled parts — db.ts ALTER, routes,
    # password-session, authOptions cookie — intentionally stay guide-only).
    "src/lib/password.ts",            # scrypt hash/verify (Buffer salt, #1848)
    "src/lib/auth/csrf.ts",           # assertSameOrigin, fail-closed
    "src/lib/auth/breached-password.ts",  # HIBP k-anonymity, fail-open (#2169)
]


def main():
    dry_run = "--dry-run" in sys.argv

    print("=" * 60)
    print("Push Boilerplate Files to Template Repository")
    print("=" * 60)
    print(f"  Repository: {TEMPLATE_REPO_URL}")
    print(f"  Branch: {TEMPLATE_BRANCH}")
    print(f"  Source: {BOILERPLATE_DIR}")
    print(f"  Dry run: {dry_run}")
    print(f"  Files: {len(BOILERPLATE_FILES)}")
    print()

    # Verify boilerplate files exist
    for rel_path in BOILERPLATE_FILES:
        src = BOILERPLATE_DIR / rel_path
        if not src.exists():
            print(f"  ERROR: Missing boilerplate file: {src}")
            sys.exit(1)

    if dry_run:
        for rel_path in BOILERPLATE_FILES:
            src = BOILERPLATE_DIR / rel_path
            print(f"  [DRY-RUN] Would push: {rel_path} ({src.stat().st_size} bytes)")
        print("\nDry run complete. No files were pushed.")
        return

    import tempfile
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        repo_path = temp_path / "repo"

        # 1. Clone template repo
        print("[1/4] Cloning template repository...")
        result = subprocess.run(
            ["git", "clone", "--depth", "1", "--branch", TEMPLATE_BRANCH,
             TEMPLATE_REPO_URL, str(repo_path)],
            capture_output=True, text=True, timeout=60
        )
        if result.returncode != 0:
            print(f"  ERROR: Clone failed: {result.stderr}")
            sys.exit(1)
        print("  Clone successful")

        # 2. Copy boilerplate files
        print(f"\n[2/4] Copying {len(BOILERPLATE_FILES)} boilerplate files...")
        for rel_path in BOILERPLATE_FILES:
            src = BOILERPLATE_DIR / rel_path
            dst = repo_path / rel_path
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(src.read_text())
            print(f"  Copied: {rel_path} ({src.stat().st_size} bytes)")

        # 3. Git commit
        print("\n[3/4] Committing changes...")
        subprocess.run(["git", "config", "user.name", "Dev Factory"],
                       cwd=repo_path, capture_output=True)
        subprocess.run(["git", "config", "user.email", "dev-factory@noreply.com"],
                       cwd=repo_path, capture_output=True)

        subprocess.run(["git", "add", "-A"], cwd=repo_path, capture_output=True, text=True)

        # Check if there are changes
        status = subprocess.run(["git", "status", "--porcelain"],
                                cwd=repo_path, capture_output=True, text=True)
        if not status.stdout.strip():
            print("  No changes to commit (files already up to date)")
            return

        result = subprocess.run(
            ["git", "commit", "-m", "Update pre-built boilerplate files\n\n"
             "- src/utils/logger.ts: Logger utility with ISO timestamps\n"
             "- src/lib/db.ts, src/app/api/health/route.ts: DB pool + warm-up endpoint\n"
             "- src/lib/password.ts: scrypt hash/verify (Buffer salt)\n"
             "- src/lib/auth/csrf.ts: same-origin guard (fail-closed)\n"
             "- src/lib/auth/breached-password.ts: HIBP k-anonymity (fail-open)\n"
             "- package.json / .gitignore: deps + standard Next.js ignores"],
            cwd=repo_path, capture_output=True, text=True
        )
        if result.returncode != 0:
            print(f"  ERROR: Commit failed: {result.stderr}")
            sys.exit(1)
        print("  Commit successful")

        # 4. Push
        print("\n[4/4] Pushing to remote...")
        result = subprocess.run(
            ["git", "push", "origin", TEMPLATE_BRANCH],
            cwd=repo_path, capture_output=True, text=True, timeout=60
        )
        if result.returncode != 0:
            print(f"  ERROR: Push failed: {result.stderr}")
            sys.exit(1)
        print("  Push successful")

    print("\n" + "=" * 60)
    print("Boilerplate files pushed to template repository!")
    print("=" * 60)


if __name__ == "__main__":
    main()
