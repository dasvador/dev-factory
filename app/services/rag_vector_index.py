"""RAG 벡터 검색 인덱스 — Chroma (HNSW, cosine).

MySQL `factory_rag` 는 그대로 **원본**이다(청크 본문·임베딩·출처·켜기/끄기·재색인, 그리고 앱(TS)이
읽는 계약). Chroma 는 그 위의 **검색 인덱스**일 뿐이라, 언제든 지우고 MySQL 에서 다시 만들 수 있다.

동기화는 검색할 때 한다(`_reconcile`): 이번 검색 범위(프로젝트가 참조하는 컬렉션)에서
MySQL 의 활성 청크 id 와 Chroma 의 id 를 비교해, 없는 것은 넣고 남는 것(삭제·비활성·재색인으로
바뀐 청크)은 뺀다. 그래서 적재·삭제·토글·재색인 코드를 건드리지 않아도 검색 결과는 항상 MySQL 과
같고, 다른 프로세스가 같은 디렉터리에 쓴 경우에도 upsert/delete 가 멱등이라 스스로 맞춰진다.
임베딩 BLOB 은 없는 청크만 읽는다.

⚠️ 청크가 늘어날 때를 위한 장치 둘 — 이게 없으면 이 인덱스가 전수 비교를 없애려다 검색마다
범위 전체의 id 를 두 곳에서 읽는 또 다른 전수 작업이 된다:
- **지문(`_fingerprint`)**: 범위의 (청크 수, MAX(id), SUM(id)) 를 SQL 집계 한 번으로 읽어, 이 프로세스가
  마지막으로 맞춘 지문과 같으면 id 비교를 건너뛴다. 추가·삭제·끄기/켜기·재색인(새 id)은 셋 중
  하나를 반드시 바꾼다.
- **기동 시 미리 데우기(`warm_up`)**: 모든 컬렉션을 백그라운드에서 맞춰 두어, 재시작이나 대량 적재
  뒤 첫 사용자 검색이 임베딩 적재를 떠안지 않게 한다.

메타데이터: repo_id·source_id·chunk_index·origin 에 더해 created_at(epoch 초)·origin_project_id 를
넣는다 — 날짜·업로드 프로젝트 필터를 Chroma `where` 로 바로 걸 수 있게. 조인은 안 되므로 필터에
쓸 값은 여기서 복사해 둬야 한다.

⚠️ 앱(TS)은 MySQL 전수 비교로 검색한다. 앱 구현과 결과를 대조(골든 출력)할 때는 근사 검색(HNSW)이
아닌 `FACTORY_RAG_VECTOR_STORE=mysql` 로 돌릴 것.

점수: 저장 벡터가 단위벡터이고 cosine 공간이라 `1 - distance` = 내적 = 기존 MySQL 경로의 점수.
그래서 `RETRIEVE_SCORE_THRESHOLD` 를 그대로 쓴다.

`FACTORY_RAG_VECTOR_STORE=mysql` 이면 쓰지 않는다(기존 전수 비교). 여기서 나는 어떤 예외든
호출자(`rag_retrieval_service.retrieve`)가 MySQL 전수 비교로 되돌린다.
"""
from __future__ import annotations

import asyncio
import logging
import os
import struct
import threading
from pathlib import Path
from typing import List

from app.services.rag_ingest_service import EMBED_DIM, EMBED_MODEL

logger = logging.getLogger(__name__)

FETCH_BATCH = 200   # 없는 청크의 임베딩을 MySQL 에서 읽어 올 때 한 번에 읽는 행 수

_lock = asyncio.Lock()          # 한 프로세스 안에서 동기화(쓰기)가 겹치지 않게
_client_guard = threading.Lock()
_client = None
_synced: dict = {}              # 범위(tuple of repo ids) -> 마지막으로 맞춘 지문
_warm_task = None


def enabled(environ=None) -> bool:
    e = os.environ if environ is None else environ
    return (e.get("FACTORY_RAG_VECTOR_STORE") or "chroma").strip().lower() != "mysql"


def _root() -> Path:
    from app.core import workspace_paths
    return Path(os.getenv("FACTORY_RAG_CHROMA_DIR") or (Path(workspace_paths.WORKSPACES_ROOT) / "rag_index"))


def _collection():
    global _client
    with _client_guard:
        if _client is None:
            import chromadb
            _root().mkdir(parents=True, exist_ok=True)
            _client = chromadb.PersistentClient(path=str(_root()))
        # 임베딩은 우리가 넣는다 — 기본 임베딩 함수(모델 다운로드)를 쓰지 않게 None
        return _client.get_or_create_collection(
            f"rag_{EMBED_MODEL}", embedding_function=None, metadata={"hnsw:space": "cosine"})


def _reset_client() -> None:
    """테스트용: 다른 디렉터리로 다시 열게 한다."""
    global _client
    with _client_guard:
        _client = None
        _synced.clear()


def _scope(collection_ids: List[int]) -> dict:
    return {"repo_id": {"$in": [int(i) for i in collection_ids]}}


async def _fingerprint(conn, collection_ids: List[int]) -> tuple:
    """범위의 활성 청크 (수, MAX(id), SUM(id)) — id 를 옮기지 않는 집계 한 번."""
    ph = ",".join(["%s"] * len(collection_ids))
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT COUNT(*), COALESCE(MAX(c.id), 0), COALESCE(SUM(c.id), 0) "
            "FROM rag_chunks c JOIN rag_sources s ON s.id = c.source_id "
            f"WHERE c.repo_id IN ({ph}) AND s.is_enabled=1 AND c.embed_model=%s",
            tuple(collection_ids) + (EMBED_MODEL,),
        )
        row = (await cur.fetchall())[0]
    return tuple(int(x) for x in row)


async def _ensure_synced(conn, col, collection_ids: List[int]) -> int:
    """지문이 마지막으로 맞춘 것과 같으면 비교를 건너뛴다. 반환: 범위 안 청크 수."""
    key = tuple(sorted(int(i) for i in collection_ids))
    fp = await _fingerprint(conn, list(key))
    if _synced.get(key) == fp:
        return fp[0]
    n = await _reconcile(conn, col, list(key))
    _synced[key] = fp
    return n


async def _reconcile(conn, col, collection_ids: List[int]) -> int:
    """범위 안의 Chroma 를 MySQL 의 활성 청크와 같게 만든다. 반환: 범위 안 청크 수."""
    ph = ",".join(["%s"] * len(collection_ids))
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT c.id FROM rag_chunks c JOIN rag_sources s ON s.id = c.source_id "
            f"WHERE c.repo_id IN ({ph}) AND s.is_enabled=1 AND c.embed_model=%s",
            tuple(collection_ids) + (EMBED_MODEL,),
        )
        want = {str(r[0]) for r in await cur.fetchall()}
    got = await asyncio.to_thread(col.get, where=_scope(collection_ids), include=[])
    have = set(got["ids"])

    extra = list(have - want)
    if extra:
        await asyncio.to_thread(col.delete, ids=extra)
    missing = sorted(want - have, key=int)
    for i in range(0, len(missing), FETCH_BATCH):
        batch = missing[i:i + FETCH_BATCH]
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT c.id, c.repo_id, c.source_id, c.chunk_index, c.content, c.embedding, s.origin, "
                "c.created_at, s.origin_project_id "
                "FROM rag_chunks c JOIN rag_sources s ON s.id = c.source_id "
                f"WHERE c.id IN ({','.join(['%s'] * len(batch))})",
                tuple(int(x) for x in batch),
            )
            rows = await cur.fetchall()
        ids, embs, docs, metas = [], [], [], []
        for cid, repo_id, source_id, chunk_index, content, blob, origin, created_at, origin_pid in rows:
            vec = list(struct.unpack(f"<{len(blob) // 4}f", blob))
            if len(vec) != EMBED_DIM:
                continue
            ids.append(str(cid))
            embs.append(vec)
            docs.append(content or "")
            meta = {"repo_id": int(repo_id), "source_id": int(source_id),
                    "chunk_index": int(chunk_index), "origin": origin or ""}
            if created_at is not None:   # Chroma 메타데이터는 None 을 못 받는다
                meta["created_at"] = int(created_at.timestamp())
            if origin_pid is not None:
                meta["origin_project_id"] = int(origin_pid)
            metas.append(meta)
        if ids:
            await asyncio.to_thread(col.upsert, ids=ids, embeddings=embs, documents=docs, metadatas=metas)
    if extra or missing:
        logger.info("[RAG-index] 동기화: 추가 %d · 삭제 %d (범위 %d청크)", len(missing), len(extra), len(want))
    return len(want)


async def warm_up() -> int:
    """모든 컬렉션을 하나씩 맞춘다(기동 시 백그라운드). 반환: 맞춘 컬렉션 수. 실패는 로그만 —
    검색할 때 다시 맞추므로 여기서 실패해도 결과는 틀리지 않고 첫 검색이 느려질 뿐이다."""
    from app.services.rag_ingest_service import _connect_rag
    try:
        col = await asyncio.to_thread(_collection)
        conn = await _connect_rag()
        try:
            async with conn.cursor() as cur:
                await cur.execute("SELECT id FROM rag_repos")
                repo_ids = [int(r[0]) for r in await cur.fetchall()]
            for rid in repo_ids:
                async with _lock:
                    await _ensure_synced(conn, col, [rid])
        finally:
            conn.close()
        logger.info("[RAG-index] 미리 데우기 완료: 컬렉션 %d개", len(repo_ids))
        return len(repo_ids)
    except Exception as e:  # noqa: BLE001
        logger.warning("[RAG-index] 미리 데우기 실패(첫 검색 때 맞춤): %s", e)
        return 0


def start_warm_up() -> None:
    """기동 경로에서 부른다 — 기다리지 않는다(색인 생성이 기동을 늦추지 않게)."""
    global _warm_task
    if enabled() and _warm_task is None:
        _warm_task = asyncio.get_running_loop().create_task(warm_up())


async def search(conn, collection_ids: List[int], qvec: List[float], k: int) -> list:
    """`retrieve` 와 같은 모양: [{source_id, origin, chunk_index, score, content}], score 내림차순."""
    if not collection_ids or k <= 0:
        return []
    col = await asyncio.to_thread(_collection)
    async with _lock:
        n = await _ensure_synced(conn, col, collection_ids)
    if n == 0:
        return []
    res = await asyncio.to_thread(
        col.query, query_embeddings=[qvec], n_results=min(k, n), where=_scope(collection_ids),
        include=["documents", "metadatas", "distances"],
    )
    hits = []
    for doc, meta, dist in zip(res["documents"][0], res["metadatas"][0], res["distances"][0]):
        hits.append({
            "source_id": meta["source_id"], "origin": meta.get("origin") or None,
            "chunk_index": meta["chunk_index"], "score": 1.0 - float(dist), "content": doc,
        })
    hits.sort(key=lambda h: h["score"], reverse=True)
    return hits
