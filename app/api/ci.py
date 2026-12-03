"""CI API Router"""

import logging
from datetime import datetime
from typing import Optional, List

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, and_

from app.models import async_session_maker, CITestRequest, CITestResult

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/ci", tags=["ci"])


class CIRequestCreate(BaseModel):
    project_id: int
    commit_hash: str = "HEAD"
    working_dir: Optional[str] = "."


class CIRequestResponse(BaseModel):
    id: int
    project_id: int
    commit_hash: str
    commit_url: Optional[str] = None
    status: str
    escalation_reason: Optional[str] = None
    bug_ticket_content: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class CIResultResponse(BaseModel):
    id: int
    request_id: int
    test_type: str
    status: str
    total_tests: int = 0
    passed_tests: int = 0
    failed_tests: int = 0
    line_coverage: Optional[float] = None
    branch_coverage: Optional[float] = None
    function_coverage: Optional[float] = None
    error_message: Optional[str] = None

    class Config:
        from_attributes = True


@router.get("/requests", response_model=List[CIRequestResponse])
async def list_ci_requests(
    status: Optional[str] = None,
    project_id: Optional[int] = None,
):
    """CI 요청 목록"""
    async with async_session_maker() as db:
        query = select(CITestRequest).order_by(CITestRequest.created_at.desc())
        if status:
            query = query.where(CITestRequest.status == status)
        if project_id:
            query = query.where(CITestRequest.project_id == project_id)
        result = await db.execute(query.limit(100))
        return result.scalars().all()


@router.get("/requests/{request_id}", response_model=CIRequestResponse)
async def get_ci_request(request_id: int):
    """CI 요청 상세"""
    async with async_session_maker() as db:
        result = await db.execute(
            select(CITestRequest).where(CITestRequest.id == request_id)
        )
        req = result.scalar_one_or_none()
        if not req:
            raise HTTPException(status_code=404, detail="CI request not found")
        return req


@router.post("/requests", response_model=CIRequestResponse)
async def create_ci_request(req: CIRequestCreate):
    """CI 요청 생성"""
    async with async_session_maker() as db:
        ci_request = CITestRequest(
            project_id=req.project_id,
            commit_hash=req.commit_hash,
            status="PENDING",
            working_dir=req.working_dir,
        )
        db.add(ci_request)
        await db.commit()
        await db.refresh(ci_request)
        return ci_request


@router.get("/requests/{request_id}/results", response_model=List[CIResultResponse])
async def get_ci_results(request_id: int):
    """CI 결과 목록"""
    async with async_session_maker() as db:
        result = await db.execute(
            select(CITestResult).where(
                CITestResult.request_id == request_id
            ).order_by(CITestResult.created_at.desc())
        )
        return result.scalars().all()


@router.get("/results/{result_id}", response_model=CIResultResponse)
async def get_ci_result(result_id: int):
    """CI 결과 상세"""
    async with async_session_maker() as db:
        result = await db.execute(
            select(CITestResult).where(CITestResult.id == result_id)
        )
        ci_result = result.scalar_one_or_none()
        if not ci_result:
            raise HTTPException(status_code=404, detail="CI result not found")
        return ci_result


@router.delete("/requests/{request_id}")
async def delete_ci_request(request_id: int):
    """CI 요청 삭제"""
    async with async_session_maker() as db:
        # Delete results first
        result = await db.execute(
            select(CITestResult).where(CITestResult.request_id == request_id)
        )
        for ci_result in result.scalars().all():
            await db.delete(ci_result)

        # Delete request
        result = await db.execute(
            select(CITestRequest).where(CITestRequest.id == request_id)
        )
        req = result.scalar_one_or_none()
        if not req:
            raise HTTPException(status_code=404, detail="CI request not found")
        await db.delete(req)
        await db.commit()
        return {"message": "Deleted"}


@router.get("/requests/{request_id}/bug-ticket")
async def get_bug_ticket(request_id: int):
    """CI 실패시 버그 티켓 내용 조회"""
    async with async_session_maker() as db:
        result = await db.execute(
            select(CITestRequest).where(CITestRequest.id == request_id)
        )
        req = result.scalar_one_or_none()
        if not req:
            raise HTTPException(status_code=404, detail="CI request not found")
        return {
            "request_id": request_id,
            "status": req.status,
            "bug_ticket_content": req.bug_ticket_content,
        }
