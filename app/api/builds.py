"""Build artifacts API - APK download endpoints"""

import json
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import get_db
from app.models.deployment import Deployment
from app.models.project import Project

router = APIRouter(prefix="/api/builds", tags=["builds"])


@router.get("/{project_id}/latest")
async def download_latest_apk(project_id: int, db: AsyncSession = Depends(get_db)):
    """Download the latest APK for a mobile project."""
    # Find latest SUCCEEDED deployment with APK
    result = await db.execute(
        select(Deployment)
        .where(Deployment.project_id == project_id)
        .where(Deployment.status == "SUCCEEDED")
        .order_by(Deployment.created_at.desc())
        .limit(1)
    )
    deployment = result.scalar_one_or_none()
    if not deployment:
        raise HTTPException(status_code=404, detail="No APK build found")

    payload = deployment.payload if isinstance(deployment.payload, dict) else {}
    apk_path = payload.get("apk_path")
    if not apk_path or payload.get("type") != "apk":
        raise HTTPException(status_code=404, detail="No APK build found")

    # Security: prevent directory traversal
    if ".." in apk_path:
        raise HTTPException(status_code=400, detail="Invalid path")

    apk_file = Path(apk_path)
    if not apk_file.exists():
        raise HTTPException(status_code=404, detail="APK file not found on disk")

    # Get project name for filename
    proj_result = await db.execute(select(Project).where(Project.id == project_id))
    project = proj_result.scalar_one_or_none()
    filename = f"{project.name}-latest.apk" if project else "app-latest.apk"

    return FileResponse(
        path=str(apk_file),
        filename=filename,
        media_type="application/vnd.android.package-archive",
    )


@router.get("/{project_id}/list")
async def list_apk_builds(project_id: int, db: AsyncSession = Depends(get_db)):
    """List available APK builds for a project."""
    result = await db.execute(
        select(Deployment)
        .where(Deployment.project_id == project_id)
        .where(Deployment.status == "SUCCEEDED")
        .order_by(Deployment.created_at.desc())
        .limit(20)
    )
    deployments = result.scalars().all()

    builds = []
    for dep in deployments:
        payload = dep.payload if isinstance(dep.payload, dict) else {}
        if payload.get("type") != "apk":
            continue
        apk_path = payload.get("apk_path", "")
        apk_file = Path(apk_path)
        builds.append({
            "id": dep.id,
            "commit_hash": dep.commit_hash,
            "created_at": dep.created_at.isoformat() if dep.created_at else None,
            "filename": apk_file.name if apk_file.name else None,
            "size_bytes": apk_file.stat().st_size if apk_file.exists() else None,
            "download_url": f"/api/builds/{project_id}/latest",
        })

    return builds
