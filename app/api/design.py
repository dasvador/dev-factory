"""Design Generation API Router"""

import logging
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.services.design_service import design_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/design", tags=["design"])


class DesignRequest(BaseModel):
    spec_content: str
    design_prompt: Optional[str] = None
    spec_generation_id: Optional[int] = None
    project_id: Optional[int] = None


class DesignGenResponse(BaseModel):
    id: int
    spec_generation_id: Optional[int] = None
    project_id: Optional[int] = None
    status: str
    design_count: int = 0
    output_dir: Optional[str] = None
    failure_reason: Optional[str] = None

    class Config:
        from_attributes = True


@router.post("/generate", response_model=DesignGenResponse)
async def generate_design(req: DesignRequest):
    """기획서에서 디자인 생성"""
    result = await design_service.generate(
        spec_content=req.spec_content,
        design_prompt=req.design_prompt,
        spec_generation_id=req.spec_generation_id,
        project_id=req.project_id,
    )
    return result


@router.get("/list", response_model=list[DesignGenResponse])
async def list_designs(project_id: Optional[int] = None):
    """디자인 생성 목록"""
    designs = await design_service.list_designs(project_id)
    return designs


@router.get("/{design_id}", response_model=DesignGenResponse)
async def get_design(design_id: int):
    """디자인 생성 상세"""
    design = await design_service.get_design(design_id)
    if not design:
        raise HTTPException(status_code=404, detail="Design generation not found")
    return design
