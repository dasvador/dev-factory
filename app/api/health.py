"""Health check API for evolution pipeline verification."""

import asyncio
import logging
import shutil
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter
from sqlalchemy import text

from app.models import async_session_maker

logger = logging.getLogger(__name__)
router = APIRouter(tags=["health"])

DATA_DIR = Path(__file__).parent.parent.parent / "data"


async def _check_mysql() -> dict:
    """Check MySQL connectivity."""
    try:
        async with async_session_maker() as session:
            result = await asyncio.wait_for(
                session.execute(text("SELECT 1")),
                timeout=5.0
            )
            result.scalar()
            return {"status": "healthy"}
    except asyncio.TimeoutError:
        return {"status": "unhealthy", "error": "timeout after 5s"}
    except Exception as e:
        return {"status": "unhealthy", "error": str(e)}


async def _check_claude_cli() -> dict:
    """Check if Claude CLI is available."""
    claude_cmd = shutil.which("claude")
    if not claude_cmd:
        return {"status": "unhealthy", "error": "claude CLI not found in PATH"}

    try:
        proc = await asyncio.create_subprocess_exec(
            claude_cmd, "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10.0)
        if proc.returncode == 0:
            return {"status": "healthy", "version": stdout.decode().strip()}
        return {"status": "unhealthy", "error": f"exit code {proc.returncode}"}
    except asyncio.TimeoutError:
        return {"status": "unhealthy", "error": "timeout after 10s"}
    except Exception as e:
        return {"status": "unhealthy", "error": str(e)}


def _check_required_files() -> dict:
    """Check if required data files exist."""
    # NOT evolution_constitution.json: it has never existed (evolution_guide.md — its absence is
    # the documented "no immutable paths" state), so listing it kept every instance "degraded"
    required = [
        DATA_DIR / "app_settings.json",
        DATA_DIR / "admin_locks.json",
    ]
    missing = [str(f.name) for f in required if not f.exists()]
    if missing:
        return {"status": "unhealthy", "missing": missing}
    return {"status": "healthy"}


async def _check_scheduler() -> dict:
    """Check if scheduler and key jobs are running."""
    try:
        from app.services.scheduler import scheduler
        if not scheduler.running:
            return {"status": "unhealthy", "error": "scheduler not running"}

        jobs = scheduler.get_jobs()
        job_ids = [j.id for j in jobs]

        required_jobs = ["ticket_executor", "claude_health_check"]
        missing_jobs = [j for j in required_jobs if j not in job_ids]
        if missing_jobs:
            return {"status": "unhealthy", "missing_jobs": missing_jobs}

        return {"status": "healthy", "job_count": len(jobs)}
    except Exception as e:
        return {"status": "unhealthy", "error": str(e)}


async def _check_api_endpoints() -> dict:
    """Check if critical API endpoints respond."""
    try:
        import httpx
        async with httpx.AsyncClient(base_url="http://localhost:8888", timeout=5.0) as client:
            # Check tickets API
            r = await client.get("/api/tickets/?page=1&page_size=1")
            if r.status_code != 200:
                return {"status": "unhealthy", "error": f"/api/tickets returned {r.status_code}"}

            # Check projects API
            r = await client.get("/api/projects/?is_active=true")
            if r.status_code != 200:
                return {"status": "unhealthy", "error": f"/api/projects returned {r.status_code}"}

        return {"status": "healthy"}
    except Exception as e:
        return {"status": "unhealthy", "error": str(e)}


@router.get("/health")
async def health_check():
    """Comprehensive health check for evolution pipeline verification.

    Checks: MySQL, Claude CLI, required files, scheduler, API endpoints.
    Returns 200 with detailed status.
    """
    db_check, cli_check = await asyncio.gather(
        _check_mysql(),
        _check_claude_cli()
    )
    files_check = _check_required_files()
    scheduler_check = await _check_scheduler()
    api_check = await _check_api_endpoints()

    checks = {
        "database": db_check,
        "claude_cli": cli_check,
        "required_files": files_check,
        "scheduler": scheduler_check,
        "api_endpoints": api_check,
    }

    all_healthy = all(c["status"] == "healthy" for c in checks.values())

    return {
        "status": "healthy" if all_healthy else "degraded",
        "timestamp": datetime.now().isoformat(),
        "checks": checks
    }
