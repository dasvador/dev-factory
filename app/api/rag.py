"""RAG 지식베이스(KB) API — URL 인제스트 + 경량 관리(목록/삭제/활성토글).

파일 인제스트는 "대화하기" 첨부 토글을 통해 들어온다(app/api/conversations.py).
여기서는 별도 URL 입력 UI(요구사항 D3)와 KB 관리 패널을 위한 엔드포인트만 제공.

저장소는 Prod RDS의 공유 스키마 `factory_rag` (rag_ingest_service 참조).
write는 factory 단독, 리트리벌(read)은 나중에 minnanocare-jp 앱에서 직접 SELECT.
"""

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select

from app.api.auth import current_user
from app.models import async_session_maker
from app.models.project import Project
from app.services import rag_ingest_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/rag", tags=["rag"])


class RagConfigUpdate(BaseModel):
    rag_collection_keys: list  # 이 프로젝트가 참조할 KB 컬렉션 kb_key 리스트(다중). 비면 RAG off.


class UrlIngestRequest(BaseModel):
    project_id: int
    url: str
    category: Optional[str] = None
    collection_key: Optional[str] = None


class EnabledRequest(BaseModel):
    is_enabled: bool


class PresignRequest(BaseModel):
    project_id: int
    filename: str
    content_type: Optional[str] = None
    collection_key: Optional[str] = None


class IngestS3Request(BaseModel):
    project_id: int
    s3_key: str
    filename: str
    content_type: Optional[str] = None
    category: Optional[str] = None
    collection_key: Optional[str] = None


class SearchRequest(BaseModel):
    project_id: int
    query: str
    k: Optional[int] = 6


@router.post("/sources/url")
async def ingest_url(req: UrlIngestRequest, request: Request):
    """URL을 KB에 적재. 즉시 pending source_id 반환 후 백그라운드 처리."""
    user = current_user(request)  # 로그인 필수(구글). 신원은 감사 기록에 사용.
    url = (req.url or "").strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        raise HTTPException(status_code=400, detail="유효한 http(s) URL이 아닙니다.")
    try:
        source_id = await rag_ingest_service.enqueue_url(
            project_id=req.project_id, url=url, category=req.category,
            uploaded_by=user.get("google_sub"), uploaded_email=user.get("email"),
            collection_key=req.collection_key,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        logger.error(f"[RAG] URL 인제스트 실패 project={req.project_id}: {e}")
        raise HTTPException(status_code=500, detail="URL 인제스트를 시작하지 못했습니다.")
    return {"source_id": source_id, "status": "pending"}


@router.post("/presign")
async def presign_upload(req: PresignRequest, request: Request):
    """대용량(>500MB) KB 파일용 presigned PUT URL 발급. 브라우저가 S3에 직접 업로드한다."""
    user = current_user(request)  # 로그인 필수
    info = await rag_ingest_service.generate_presigned_upload(
        project_id=req.project_id, filename=req.filename, content_type=req.content_type,
        collection_key=req.collection_key,
    )
    if info is None:
        raise HTTPException(status_code=400, detail="presigned URL 발급에 실패했습니다.")
    return info


@router.post("/sources/s3")
async def ingest_s3(req: IngestS3Request, request: Request):
    """presigned로 S3에 직접 업로드된 대용량 원본을 컬렉션에 인제스트(백그라운드)."""
    user = current_user(request)

    async def _run():
        try:
            await rag_ingest_service.ingest_s3_object(
                project_id=req.project_id, s3_key=req.s3_key, filename=req.filename,
                content_type=req.content_type, uploaded_by=user.get("google_sub"),
                uploaded_email=user.get("email"), category=req.category,
                collection_key=req.collection_key,
            )
        except Exception as e:  # noqa: BLE001
            logger.error(f"[RAG] ingest_s3 실패 project={req.project_id} key={req.s3_key}: {e}")

    rag_ingest_service.spawn_background(_run())
    return {"status": "processing"}


@router.get("/enabled")
async def rag_enabled(project_id: int, request: Request):
    """이 프로젝트(=repo)에서 RAG 지식베이스가 활성화돼 있는지. 프론트 토글/버튼 게이트용."""
    current_user(request)
    return {"enabled": await rag_ingest_service.is_rag_enabled_for_project(project_id)}


@router.get("/collections")
async def list_collections(request: Request):
    """모든 KB 컬렉션 목록(설정화면 다중선택용). [{kb_key, display_name, owner_project_id, source_count, chunk_count}]."""
    current_user(request)
    return await rag_ingest_service.list_collections()


@router.get("/suggest-key")
async def suggest_key(project_id: int, child: str = "", request: Request = None):
    """업로드 자동분류 제안 kb_key = {프로젝트명}-{child}."""
    current_user(request)
    return {"collection_key": await rag_ingest_service.suggest_collection_key(project_id, child)}


@router.get("/config/{project_id}")
async def get_rag_config(project_id: int, request: Request):
    """프로젝트별 KB 설정(설정화면 KB 탭): 참조 컬렉션 + 전체 컬렉션 목록 + 업로드 제안 키."""
    current_user(request)
    async with async_session_maker() as db:
        me = (await db.execute(select(Project).where(Project.id == project_id))).scalars().first()
        if not me:
            raise HTTPException(status_code=404, detail="프로젝트를 찾을 수 없습니다.")
    selected = await rag_ingest_service._project_collection_keys(project_id)
    return {
        "project_id": project_id,
        "project_name": me.name,
        "rag_collection_keys": selected,
        "enabled": len(selected) > 0,
        "collections": await rag_ingest_service.list_collections(),
        "suggested_key": await rag_ingest_service.suggest_collection_key(project_id),
    }


@router.put("/config/{project_id}")
async def update_rag_config(project_id: int, req: RagConfigUpdate, request: Request):
    """KB 설정 저장: 이 프로젝트가 참조할 컬렉션(kb_key) 리스트(다중). 비면 RAG off."""
    current_user(request)
    keys = [str(k).strip() for k in (req.rag_collection_keys or []) if str(k).strip()]
    # 중복 제거(입력 순서 유지)
    seen = set()
    keys = [k for k in keys if not (k in seen or seen.add(k))]
    async with async_session_maker() as db:
        me = (await db.execute(select(Project).where(Project.id == project_id))).scalars().first()
        if not me:
            raise HTTPException(status_code=404, detail="프로젝트를 찾을 수 없습니다.")
        me.rag_collection_keys = keys
        await db.commit()
    return {"ok": True, "rag_collection_keys": keys, "enabled": len(keys) > 0}


@router.post("/search")
async def search(req: SearchRequest, request: Request):
    """배포 전 검색 테스트 — 질의 임베딩 → factory_rag 내적 top-k(레퍼런스 알고리즘)."""
    current_user(request)
    from app.services import rag_retrieval_service
    hits = await rag_retrieval_service.retrieve(req.project_id, req.query, min(max(req.k or 6, 1), 20))
    return {"hits": hits}


@router.get("/sources")
async def list_sources(project_id: int, request: Request):
    """이 프로젝트(=repo) KB의 소스 목록(상태 포함). 관리 패널·폴링용."""
    current_user(request)
    return await rag_ingest_service.list_sources(project_id)


@router.delete("/sources/{source_id}")
async def delete_source(source_id: int, request: Request):
    """소스 + 청크 삭제."""
    current_user(request)
    ok = await rag_ingest_service.delete_source(source_id)
    if not ok:
        raise HTTPException(status_code=404, detail="소스를 찾을 수 없습니다.")
    return {"ok": True}


@router.post("/sources/{source_id}/enabled")
async def set_enabled(source_id: int, req: EnabledRequest, request: Request):
    """소스 검색 활성/비활성 토글(오염 대응). 비활성은 리트리벌에서 제외."""
    current_user(request)
    ok = await rag_ingest_service.set_source_enabled(source_id, req.is_enabled)
    if not ok:
        raise HTTPException(status_code=404, detail="소스를 찾을 수 없습니다.")
    return {"ok": True, "is_enabled": req.is_enabled}
