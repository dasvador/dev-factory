"""Kanban board + prod promotion (docs/architecture/branch-flow.md step 6)."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Project, get_db
from app.services import board

router = APIRouter(prefix="/api/board", tags=["board"])


@router.get("/{project_id}")
async def get_board(project_id: int, db: AsyncSession = Depends(get_db)):
    project = (await db.execute(select(Project).where(Project.id == project_id))).scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    data = await board.build(db, project_id)
    data["project"] = {"id": project.id, "name": project.name,
                       "prod_workflow": getattr(project, "prod_workflow", None)}
    return data


@router.post("/{project_id}/promote")
async def promote(project_id: int, db: AsyncSession = Depends(get_db)):
    project = (await db.execute(select(Project).where(Project.id == project_id))).scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        return await board.promote(db, project)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
