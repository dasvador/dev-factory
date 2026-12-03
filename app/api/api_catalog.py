import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select, func, desc
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import get_db, ApiCatalog, ProjectApiKey, ApiCatalogUsageLog
from .schemas import (
    ApiCatalogCreate, ApiCatalogUpdate, ApiCatalogResponse,
    ApiCatalogUsageStatsResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/api-catalog", tags=["api-catalog"])


@router.get("/", response_model=List[ApiCatalogResponse])
async def get_api_catalogs(
    is_active: Optional[bool] = None,
    search: Optional[str] = Query(None, description="서비스명 검색"),
    db: AsyncSession = Depends(get_db)
):
    """API 카탈로그 목록 조회 (검색 지원)"""
    query = select(ApiCatalog).order_by(ApiCatalog.service_name)
    if is_active is not None:
        query = query.where(ApiCatalog.is_active == is_active)
    if search:
        query = query.where(ApiCatalog.service_name.ilike(f"%{search}%"))
    result = await db.execute(query)
    catalogs = result.scalars().all()

    # 사용 횟수 집계
    usage_counts = {}
    if catalogs:
        catalog_ids = [c.id for c in catalogs]
        usage_query = (
            select(
                ApiCatalogUsageLog.catalog_id,
                func.count(ApiCatalogUsageLog.id).label("cnt")
            )
            .where(ApiCatalogUsageLog.catalog_id.in_(catalog_ids))
            .group_by(ApiCatalogUsageLog.catalog_id)
        )
        usage_result = await db.execute(usage_query)
        for row in usage_result:
            usage_counts[row.catalog_id] = row.cnt

    for catalog in catalogs:
        catalog.usage_count = usage_counts.get(catalog.id, 0)

    return catalogs


@router.get("/usage-stats", response_model=List[ApiCatalogUsageStatsResponse])
async def get_usage_stats(
    catalog_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db)
):
    """API 카탈로그 사용 통계 조회"""
    from app.models import Project

    # 전체 또는 특정 카탈로그 사용 통계
    base_query = select(
        ApiCatalogUsageLog.catalog_id,
        func.count(ApiCatalogUsageLog.id).label("total_usage"),
        func.max(ApiCatalogUsageLog.used_at).label("last_used_at"),
    ).group_by(ApiCatalogUsageLog.catalog_id)

    if catalog_id is not None:
        base_query = base_query.where(ApiCatalogUsageLog.catalog_id == catalog_id)

    result = await db.execute(base_query)
    rows = result.all()

    stats = []
    for row in rows:
        cat_result = await db.execute(
            select(ApiCatalog).where(ApiCatalog.id == row.catalog_id)
        )
        catalog = cat_result.scalar_one_or_none()
        if not catalog:
            continue

        # 프로젝트별 사용 통계
        proj_query = (
            select(
                ApiCatalogUsageLog.project_id,
                func.count(ApiCatalogUsageLog.id).label("cnt")
            )
            .where(
                ApiCatalogUsageLog.catalog_id == row.catalog_id,
                ApiCatalogUsageLog.project_id.isnot(None),
            )
            .group_by(ApiCatalogUsageLog.project_id)
        )
        proj_result = await db.execute(proj_query)
        project_usage = []
        for pr in proj_result:
            p_result = await db.execute(
                select(Project).where(Project.id == pr.project_id)
            )
            project = p_result.scalar_one_or_none()
            project_usage.append({
                "project_id": pr.project_id,
                "project_name": project.name if project else f"Project #{pr.project_id}",
                "count": pr.cnt,
            })

        stats.append(ApiCatalogUsageStatsResponse(
            catalog_id=row.catalog_id,
            service_name=catalog.service_name,
            total_usage=row.total_usage,
            last_used_at=row.last_used_at,
            project_usage=project_usage,
        ))

    return stats


@router.get("/{catalog_id}", response_model=ApiCatalogResponse)
async def get_api_catalog(catalog_id: int, db: AsyncSession = Depends(get_db)):
    """API 카탈로그 상세 조회"""
    result = await db.execute(select(ApiCatalog).where(ApiCatalog.id == catalog_id))
    catalog = result.scalar_one_or_none()
    if not catalog:
        raise HTTPException(status_code=404, detail="API 카탈로그를 찾을 수 없습니다")

    # 사용 횟수 집계
    usage_result = await db.execute(
        select(func.count(ApiCatalogUsageLog.id))
        .where(ApiCatalogUsageLog.catalog_id == catalog_id)
    )
    catalog.usage_count = usage_result.scalar() or 0

    return catalog


@router.get("/{catalog_id}/key")
async def get_api_catalog_key(catalog_id: int, db: AsyncSession = Depends(get_db)):
    """API 카탈로그의 공통 API 키 조회 (마스킹)"""
    result = await db.execute(select(ApiCatalog).where(ApiCatalog.id == catalog_id))
    catalog = result.scalar_one_or_none()
    if not catalog:
        raise HTTPException(status_code=404, detail="API 카탈로그를 찾을 수 없습니다")

    def mask(key):
        if not key:
            return None
        return key[:8] + "..." + key[-4:] if len(key) > 12 else "***"

    response = {"api_key": catalog.api_key, "masked_key": mask(catalog.api_key)}

    # OAuth 자격증명도 포함
    if catalog.auth_type == "oauth":
        response["client_id"] = catalog.client_id
        response["masked_client_id"] = mask(catalog.client_id)
        response["client_secret"] = catalog.client_secret
        response["masked_client_secret"] = mask(catalog.client_secret)

    return response


# ===== 프로젝트별 API 키 관리 =====
@router.get("/project-keys/{project_id}")
async def get_project_api_keys(project_id: int, db: AsyncSession = Depends(get_db)):
    """프로젝트에 저장된 API 키 목록 조회"""
    result = await db.execute(
        select(ProjectApiKey).where(ProjectApiKey.project_id == project_id)
    )
    keys = result.scalars().all()

    # OAuth 타입은 {client_id, client_secret} 구조, 일반은 api_key 문자열
    response = {}
    for pk in keys:
        if pk.client_id or pk.client_secret:
            response[pk.api_catalog_id] = {
                "api_key": pk.api_key,
                "client_id": pk.client_id,
                "client_secret": pk.client_secret,
            }
        else:
            response[pk.api_catalog_id] = pk.api_key
    return response


@router.put("/project-keys/{project_id}")
async def save_project_api_keys(project_id: int, data: dict, db: AsyncSession = Depends(get_db)):
    """프로젝트별 API 키 일괄 저장 (catalog_id -> api_key)"""
    keys_map = data.get("keys", {})  # {catalog_id: api_key_or_oauth_dict, ...}

    for catalog_id_str, key_value in keys_map.items():
        catalog_id = int(catalog_id_str)
        result = await db.execute(
            select(ProjectApiKey).where(
                ProjectApiKey.project_id == project_id,
                ProjectApiKey.api_catalog_id == catalog_id
            )
        )
        existing = result.scalar_one_or_none()

        # key_value can be a string (api_key) or dict (OAuth: {client_id, client_secret, api_key?})
        if isinstance(key_value, dict):
            api_key = key_value.get("api_key") or None
            client_id = key_value.get("client_id") or None
            client_secret = key_value.get("client_secret") or None
            has_any = api_key or client_id or client_secret
        else:
            api_key = key_value or None
            client_id = None
            client_secret = None
            has_any = bool(api_key)

        if has_any:
            if existing:
                existing.api_key = api_key
                existing.client_id = client_id
                existing.client_secret = client_secret
            else:
                db.add(ProjectApiKey(
                    project_id=project_id,
                    api_catalog_id=catalog_id,
                    api_key=api_key,
                    client_id=client_id,
                    client_secret=client_secret,
                ))
        elif existing:
            await db.delete(existing)

    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=500, detail="Database error")
    logger.info(f"Project API keys saved for project_id={project_id}: {len(keys_map)} entries")

    # === Autopilot: Check WAITING tickets that may be unblocked by this key update ===
    await _check_waiting_tickets_for_inputs(db)

    return {"message": "프로젝트 API 키가 저장되었습니다"}


@router.post("/", response_model=ApiCatalogResponse)
async def create_api_catalog(
    data: ApiCatalogCreate,
    db: AsyncSession = Depends(get_db)
):
    """API 카탈로그 등록 (중복 서비스명 검증)"""
    # 중복 서비스명 검증
    existing_result = await db.execute(
        select(ApiCatalog).where(
            func.lower(ApiCatalog.service_name) == data.service_name.lower()
        )
    )
    if existing_result.scalar_one_or_none():
        raise HTTPException(
            status_code=409,
            detail=f"'{data.service_name}' 서비스명이 이미 존재합니다"
        )

    catalog = ApiCatalog(
        service_name=data.service_name,
        description=data.description,
        base_url=data.base_url,
        api_key=data.api_key,
        client_id=data.client_id,
        client_secret=data.client_secret,
        auth_type=data.auth_type,
        docs_url=data.docs_url,
        headers_template=data.headers_template,
        is_active=data.is_active,
    )
    db.add(catalog)
    try:
        await db.commit()
        await db.refresh(catalog)
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=500, detail="Database error")
    logger.info(f"API catalog created: {catalog.service_name} (id={catalog.id})")
    catalog.usage_count = 0
    return catalog


@router.put("/{catalog_id}", response_model=ApiCatalogResponse)
async def update_api_catalog(
    catalog_id: int,
    data: ApiCatalogUpdate,
    db: AsyncSession = Depends(get_db)
):
    """API 카탈로그 수정 (중복 서비스명 검증)"""
    result = await db.execute(select(ApiCatalog).where(ApiCatalog.id == catalog_id))
    catalog = result.scalar_one_or_none()
    if not catalog:
        raise HTTPException(status_code=404, detail="API 카탈로그를 찾을 수 없습니다")

    update_data = data.model_dump(exclude_unset=True)

    # 서비스명 변경 시 중복 검증
    if "service_name" in update_data and update_data["service_name"]:
        dup_result = await db.execute(
            select(ApiCatalog).where(
                func.lower(ApiCatalog.service_name) == update_data["service_name"].lower(),
                ApiCatalog.id != catalog_id,
            )
        )
        if dup_result.scalar_one_or_none():
            raise HTTPException(
                status_code=409,
                detail=f"'{update_data['service_name']}' 서비스명이 이미 존재합니다"
            )

    for field, value in update_data.items():
        setattr(catalog, field, value)

    try:
        await db.commit()
        await db.refresh(catalog)
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=500, detail="Database error")
    logger.info(f"API catalog updated: {catalog.service_name} (id={catalog.id})")

    # 사용 횟수 집계
    usage_result = await db.execute(
        select(func.count(ApiCatalogUsageLog.id))
        .where(ApiCatalogUsageLog.catalog_id == catalog_id)
    )
    catalog.usage_count = usage_result.scalar() or 0

    # === Autopilot: Check WAITING tickets that may be unblocked by this update ===
    await _check_waiting_tickets_for_inputs(db)

    return catalog


@router.delete("/{catalog_id}")
async def delete_api_catalog(catalog_id: int, db: AsyncSession = Depends(get_db)):
    """API 카탈로그 삭제 (관련 프로젝트 키, 사용 로그도 정리)"""
    result = await db.execute(select(ApiCatalog).where(ApiCatalog.id == catalog_id))
    catalog = result.scalar_one_or_none()
    if not catalog:
        raise HTTPException(status_code=404, detail="API 카탈로그를 찾을 수 없습니다")

    service_name = catalog.service_name

    # 관련 프로젝트 키 삭제
    proj_keys_result = await db.execute(
        select(ProjectApiKey).where(ProjectApiKey.api_catalog_id == catalog_id)
    )
    for pk in proj_keys_result.scalars().all():
        await db.delete(pk)

    # 관련 사용 로그 삭제
    usage_logs_result = await db.execute(
        select(ApiCatalogUsageLog).where(ApiCatalogUsageLog.catalog_id == catalog_id)
    )
    for log in usage_logs_result.scalars().all():
        await db.delete(log)

    await db.delete(catalog)
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=500, detail="Database error")
    logger.info(f"API catalog deleted: {service_name} (id={catalog_id})")
    return {"message": f"API 카탈로그 '{service_name}'이(가) 삭제되었습니다"}


@router.post("/{catalog_id}/duplicate", response_model=ApiCatalogResponse)
async def duplicate_api_catalog(catalog_id: int, db: AsyncSession = Depends(get_db)):
    """API 카탈로그 복제"""
    result = await db.execute(select(ApiCatalog).where(ApiCatalog.id == catalog_id))
    original = result.scalar_one_or_none()
    if not original:
        raise HTTPException(status_code=404, detail="API 카탈로그를 찾을 수 없습니다")

    # 복제 이름 생성 (중복 방지)
    copy_name = f"{original.service_name} (복사)"
    suffix = 1
    while True:
        dup_result = await db.execute(
            select(ApiCatalog).where(ApiCatalog.service_name == copy_name)
        )
        if not dup_result.scalar_one_or_none():
            break
        suffix += 1
        copy_name = f"{original.service_name} (복사 {suffix})"

    new_catalog = ApiCatalog(
        service_name=copy_name,
        description=original.description,
        base_url=original.base_url,
        api_key=original.api_key,
        client_id=original.client_id,
        client_secret=original.client_secret,
        auth_type=original.auth_type,
        docs_url=original.docs_url,
        headers_template=original.headers_template,
        is_active=False,  # 복제본은 비활성화 상태로 생성
    )
    db.add(new_catalog)
    try:
        await db.commit()
        await db.refresh(new_catalog)
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=500, detail="Database error")
    logger.info(f"API catalog duplicated: {original.service_name} -> {copy_name} (id={new_catalog.id})")
    new_catalog.usage_count = 0
    return new_catalog


async def _check_waiting_tickets_for_inputs(db: AsyncSession):
    """Check WAITING tickets with required_inputs and unblock if all inputs are now filled.

    Called after API catalog key updates to provide instant feedback
    instead of waiting for the next scheduler cycle.
    """
    from app.models.ticket import Ticket, TicketStatus

    try:
        result = await db.execute(
            select(Ticket).where(
                Ticket.status == TicketStatus.WAITING,
                Ticket.required_inputs.isnot(None)
            )
        )
        waiting_tickets = result.scalars().all()

        for ticket in waiting_tickets:
            # Check if blocker is still pending
            if ticket.blocked_by_ticket_id:
                blocker_result = await db.execute(
                    select(Ticket).where(Ticket.id == ticket.blocked_by_ticket_id)
                )
                blocker = blocker_result.scalar_one_or_none()
                if blocker and blocker.status not in (TicketStatus.COMPLETED,):
                    continue  # Blocker not done yet

            # Check required inputs
            all_filled = True
            for input_req in ticket.required_inputs:
                catalog_id = input_req.get("catalog_id")
                if not catalog_id:
                    continue

                # Check project key
                proj_key_result = await db.execute(
                    select(ProjectApiKey).where(
                        ProjectApiKey.project_id == ticket.project_id,
                        ProjectApiKey.api_catalog_id == catalog_id
                    )
                )
                proj_key = proj_key_result.scalar_one_or_none()

                # Check catalog key
                cat_result = await db.execute(
                    select(ApiCatalog).where(ApiCatalog.id == catalog_id)
                )
                catalog = cat_result.scalar_one_or_none()

                has_proj_key = proj_key and (proj_key.api_key or (proj_key.client_id and proj_key.client_secret))
                has_cat_key = catalog and catalog.has_credentials if catalog else False

                if not (has_proj_key or has_cat_key):
                    all_filled = False
                    break

            if all_filled:
                ticket.status = TicketStatus.REGISTERED
                logger.info(f"[Autopilot] Ticket #{ticket.id} unblocked: all required inputs filled")

        try:
            await db.commit()
        except Exception:
            await db.rollback()
            logger.warning("[Autopilot] Failed to commit ticket status changes")

    except Exception as e:
        logger.warning(f"[Autopilot] Error checking waiting tickets: {e}")
