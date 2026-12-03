"""RAG 리트리벌 — **레퍼런스/검증용** (factory 측).

리트리벌 본체는 앱(minnanocare-jp)에서 TS로 구현하지만, 그 전에 factory에서 동일 알고리즘을
Python으로 돌려 ① 데이터가 제대로 검색되는지 ② TS 포팅이 맞는지(골든 출력 대조)를 확인한다.

알고리즘(앱 TS와 바이트 동일해야 하는 부분):
  1. 질의를 같은 임베딩 모델(text-embedding-3-small)로 임베딩 → 단위벡터
  2. repo_key의 활성 청크를 factory_rag에서 SELECT (is_enabled=1, 같은 embed_model)
  3. 단위벡터끼리 내적(=코사인) → 상위 k개
저장 벡터가 단위벡터라 내적=코사인. 소규모(수천 청크)는 인메모리 브루트포스로 <수백 ms.

팩토리 쪽 검색은 기본으로 Chroma 인덱스(`rag_vector_index`, MySQL 이 원본이고 검색할 때 동기화)를
거친다. 점수는 같은 코사인이고, Chroma 가 실패하거나 `FACTORY_RAG_VECTOR_STORE=mysql` 이면 위의
전수 비교로 돈다. 앱(TS)의 계약(MySQL 에서 읽기)은 바뀌지 않는다.

⚠️ 팩토리 쪽은 2026-10-28 부터 벡터 + 키워드(FULLTEXT ngram) **RRF 결합**이 기본이다(아래 절). 위
1~3 은 벡터 순위만의 정의라, 앱(TS)과 골든 출력을 대조할 땐 `FACTORY_RAG_HYBRID=off`
`FACTORY_RAG_VECTOR_STORE=mysql` 로 돌릴 것.
"""
import asyncio
import logging
import re
import struct
from typing import Optional

from app.services.rag_ingest_service import (
    _connect_rag, _embed_texts, _resolve_openai_key, _collection_ids_for_project,
    normalize_repo_key, EMBED_MODEL, EMBED_DIM, is_rag_enabled_for_project,
)
from app.services import rag_vector_index
from app.models import async_session_maker, Project
from sqlalchemy import select

logger = logging.getLogger(__name__)

# 무관한 청크가 답변을 오도하지 않게, 코사인(=내적) score가 이 값 미만인 청크는 컨텍스트에서 제외.
# 임계값의 실질 역할은 "KB에 답이 없는 out-of-domain 질의를 거절"하는 것(in-domain 정답과 noise는
# 점수가 겹쳐 임계값으로 분리 불가 → top-k+LLM에 맡김). 로컬 코퍼스 eval(일본어 in-domain 30 + OOD 6,
# measure_retrieval.py)에서 OOD top1 최고 0.256 ↔ in-domain 정답 최저 0.263으로 좁은 골이 확인됨:
# 0.30은 유효 정답(サザエさん 0.297 등)까지 잘라 과교정 → 0.27로 낮춰 OOD는 거절(마진 0.014)하되 재현율 회복.
# (cross-lingual: 한국어 질의는 정답도 ~0.25로 압축돼 단일 임계값이 불완전 — 실앱은 일본어라 일본어 기준.)
RETRIEVE_SCORE_THRESHOLD = 0.27
RETRIEVE_TOP_K = 6
_SNIPPET_CHARS = 200


def _unpack(blob: bytes) -> list:
    return list(struct.unpack(f"<{len(blob) // 4}f", blob))


def _dot(a: list, b: list) -> float:
    return sum(x * y for x, y in zip(a, b))


# --- 하이브리드(벡터 + 키워드) — RRF 결합 (2026-10-28) ---------------------------------------
# 키워드 순위는 rag_chunks 의 FULLTEXT(ngram) 인덱스 MATCH … AGAINST(NATURAL LANGUAGE MODE).
# 끝에서 끝까지 실측(청크 7,143 = 원래 289 + 후생노동성 공개 자료 6,854, 질의 150, 후보 → 하한 0.27 →
# haiku 판정 → 주입에 정답이 있나): 벡터만 k=6 89/150 → RRF k=6 117/150(서술형 36→46, 조문·용어형
# 35→47, 사람이 쓴 기존 30개 18→24). 질문 모양으로 키워드를 켜고 끄는 조건부(100/150)보다 항상 섞는 쪽이
# 나았다. 289청크일 땐 차이가 엇갈렸다 — 데이터가 늘수록 벡터만으로는 원래 문서가 묻힌다.
# 점수(score)는 계속 **벡터 코사인**이다 — 하한 0.27·출처 카드가 그 값을 쓴다. 순서만 RRF 다.
# `FACTORY_RAG_HYBRID=off` → 벡터만. 키워드 쪽이 실패하면 경고 후 벡터만(검색을 막지 않음).
RRF_K = 60                 # 1/(RRF_K + 순위), 순위는 1부터 — 실측과 같은 상수
HYBRID_POOL = 200          # 각 순위 목록에서 결합에 쓰는 후보 수 (실측과 같은 값)


def hybrid_enabled(environ=None) -> bool:
    import os
    e = os.environ if environ is None else environ
    return (e.get("FACTORY_RAG_HYBRID") or "rrf").strip().lower() != "off"


def _rrf_order(vector_keys: list, keyword_keys: list, k_const: int = RRF_K) -> list:
    """두 순위 목록(앞이 1위)을 RRF 로 합친 키 순서. 동점은 벡터 순위가 앞선 쪽."""
    score: dict = {}
    for rank, key in enumerate(vector_keys, start=1):
        score[key] = score.get(key, 0.0) + 1.0 / (k_const + rank)
    for rank, key in enumerate(keyword_keys, start=1):
        score[key] = score.get(key, 0.0) + 1.0 / (k_const + rank)
    vpos = {key: i for i, key in enumerate(vector_keys)}
    return sorted(score, key=lambda x: (-score[x], vpos.get(x, len(vpos))))


async def _vector_pool(conn, collection_ids: list, qvec: list, n: int) -> list:
    """벡터 상위 n개 (score 내림차순). Chroma 가 실패하거나 꺼져 있으면 MySQL 전수 비교."""
    if rag_vector_index.enabled():
        try:
            return await rag_vector_index.search(conn, collection_ids, qvec, n)
        except Exception as e:  # noqa: BLE001 — 인덱스 고장이 검색을 막지 않게 전수 비교로
            logger.warning("[RAG-retrieve] Chroma 검색 실패 → MySQL 전수 비교: %s", e)
    placeholders = ",".join(["%s"] * len(collection_ids))
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT c.source_id, c.chunk_index, c.content, c.embedding, s.origin "
            "FROM rag_chunks c JOIN rag_sources s ON s.id = c.source_id "
            f"WHERE c.repo_id IN ({placeholders}) AND s.is_enabled=1 AND c.embed_model=%s",
            tuple(collection_ids) + (EMBED_MODEL,),
        )
        rows = await cur.fetchall()
    scored = []
    for source_id, chunk_index, content, emb, origin in rows:
        vec = _unpack(emb)
        if len(vec) != EMBED_DIM:
            continue
        scored.append({
            "source_id": source_id, "origin": origin, "chunk_index": chunk_index,
            "score": _dot(qvec, vec), "content": content,
        })
    scored.sort(key=lambda r: r["score"], reverse=True)
    return scored[:n]


async def _keyword_ranked(conn, collection_ids: list, query: str, n: int) -> list:
    """FULLTEXT(ngram) 상위 n개의 (source_id, chunk_index) — 키워드 점수 내림차순."""
    placeholders = ",".join(["%s"] * len(collection_ids))
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT c.source_id, c.chunk_index, MATCH(c.content) AGAINST(%s IN NATURAL LANGUAGE MODE) AS ks "
            "FROM rag_chunks c JOIN rag_sources s ON s.id = c.source_id "
            f"WHERE c.repo_id IN ({placeholders}) AND s.is_enabled=1 AND c.embed_model=%s "
            "AND MATCH(c.content) AGAINST(%s IN NATURAL LANGUAGE MODE) "
            "ORDER BY ks DESC LIMIT %s",
            (query,) + tuple(collection_ids) + (EMBED_MODEL, query, int(n)),
        )
        return [(int(r[0]), int(r[1])) for r in await cur.fetchall()]


async def _fetch_hits(conn, keys: list, qvec: list) -> dict:
    """키워드로만 올라온 청크의 본문·출처·벡터 점수 — 결합 상위 k개에 든 것만 읽는다."""
    if not keys:
        return {}
    cond = " OR ".join(["(c.source_id=%s AND c.chunk_index=%s)"] * len(keys))
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT c.source_id, c.chunk_index, c.content, c.embedding, s.origin "
            f"FROM rag_chunks c JOIN rag_sources s ON s.id = c.source_id WHERE c.embed_model=%s AND ({cond})",
            (EMBED_MODEL,) + tuple(x for key in keys for x in key),
        )
        rows = await cur.fetchall()
    out = {}
    for source_id, chunk_index, content, emb, origin in rows:
        vec = _unpack(emb)
        if len(vec) != EMBED_DIM:
            continue
        out[(int(source_id), int(chunk_index))] = {
            "source_id": source_id, "origin": origin, "chunk_index": chunk_index,
            "score": _dot(qvec, vec), "content": content,
        }
    return out


async def retrieve(project_id: int, query: str, k: int = 6) -> list:
    """project_id의 repo_key KB에서 query와 가장 가까운 청크 top-k.

    반환: [{source_id, origin, chunk_index, score, content}]. 하이브리드면 RRF 순서, 아니면 score 내림차순
    (score 는 어느 쪽이든 벡터 코사인). 데이터/키 없음·임베딩 실패 시 빈 리스트.
    """
    query = (query or "").strip()
    if not query:
        return []
    key = await _resolve_openai_key(project_id)
    if not key:
        logger.warning("[RAG-retrieve] OpenAI 키 없음 project=%s", project_id)
        return []
    qvec = (await _embed_texts([query], key))[0]  # 단위벡터

    conn = await _connect_rag()
    try:
        collection_ids = await _collection_ids_for_project(conn, project_id)
        if not collection_ids:
            return []
        if not hybrid_enabled():
            return await _vector_pool(conn, collection_ids, qvec, k)
        vec_hits = await _vector_pool(conn, collection_ids, qvec, HYBRID_POOL)
        try:
            kw_keys = await _keyword_ranked(conn, collection_ids, query, HYBRID_POOL)
        except Exception as e:  # noqa: BLE001 — 키워드 쪽 고장이 검색을 막지 않게 벡터만
            logger.warning("[RAG-retrieve] 키워드 검색 실패 → 벡터만: %s", e)
            return vec_hits[:k]
        by_key = {(int(h["source_id"]), int(h["chunk_index"])): h for h in vec_hits}
        top = _rrf_order(list(by_key), kw_keys)[:k]
        by_key.update(await _fetch_hits(conn, [x for x in top if x not in by_key], qvec))
        return [by_key[x] for x in top if x in by_key]
    finally:
        conn.close()


_JUDGE_TIMEOUT = 60
# 판정기는 출처마다 **검색된 청크 전부**를 본다. 예전엔 첫 청크 앞 700자만 넘겼는데, 청크가
# ~1,800자라 정답이 700자 뒤나 같은 출처의 두 번째 청크에 있으면 판정기가 못 본 채 탈락시켰다
# (2026-10-28 실측, 일본어 질의 30: 후보에 정답이 있던 24건 중 13건은 판정 입력에 정답이 없었고,
#  판정이 정답 7건을 버렸다 — 24 → 17). 후보가 top-k(6)라 입력은 최대 ~12K자로 haiku 에 충분히 작다.
_JUDGE_CHUNK_CHARS = 2000


def _parse_judge_picks(text: str) -> Optional[set]:
    """판정 답 → 고른 자료 번호 집합. 알아볼 수 없으면 None(호출자가 fail-open).

    `["S1", "S3"]` 가 정식. 따옴표 없는 숫자 배열 `[1, 3]` 도 번호로 받는다. 따옴표 붙은 숫자
    `["001"]` 는 파일명일 수 있어 번호로 읽지 않는다 — 다른 게 없으면 None.
    """
    m = re.search(r"\[[^\[\]]*\]", text or "")
    if not m:
        return None
    inner = m.group(0)[1:-1]
    if not inner.strip():
        return set()
    labels = re.findall(r"[Ss](\d+)", inner)
    if labels:
        return {int(x) for x in labels}
    if '"' not in inner and "'" not in inner and re.fullmatch(r"[\d,\s]+", inner):
        return {int(x) for x in re.findall(r"\d+", inner)}
    return None


async def _judge_relevant(query: str, by_source: dict, order: list,
                          project_id: Optional[int] = None) -> set:
    """검색된 자료 중 **질문에 실제로 답하는** 것들의 source_id 집합.

    벡터 점수는 "같은 도메인 문서인가"는 잘 재지만 "이 질문에 답할 내용을 담았나"는 못 잰다.
    그 판정만 haiku(싸고 빠름, 요약 헬퍼와 같은 등급)에게 맡긴다.

    **fail-open**: 판정 실패/타임아웃/파싱 불가 시 전부 관련 있음으로 간주한다 —
    게이트 오작동이 답변에서 자료를 뺏는 것보다, 무관한 자료가 한 번 더 들어가는 편이 낫다.
    """
    if not order:
        return set()
    # 자료 번호는 S1, S2… — 출처 파일명이 "001.pdf" 같은 숫자면 haiku 가 번호 대신 파일명을
    # ["001", "015"] 로 답한 일이 있었다(실측). 숫자만으로는 둘을 구분할 수 없다.
    listing = "\n\n".join(
        f"[S{n}] 출처: {by_source[sid]['origin']}\n"
        + "\n…\n".join(" ".join((c or "")[:_JUDGE_CHUNK_CHARS].split()) for c in by_source[sid]["chunks"])
        for n, sid in enumerate(order, start=1)
    )
    prompt = (
        "다음 질문에 답하는 데 **실제로 도움이 되는 자료의 번호만** 고르세요.\n"
        "기준: 그 자료가 질문이 요구하는 정보를 담고 있어야 합니다. 같은 분야·비슷한 주제라는 "
        "이유만으로 고르지 마세요. 예를 들어 코드/DB 구조를 묻는 질문에 일반 업무 안내 문서는 "
        "도움이 되지 않습니다.\n"
        "자료 번호는 S1, S2 … 입니다(파일 이름이 아님). 출력은 JSON 배열 하나만, 예: [\"S1\", \"S3\"]. "
        "도움이 되는 자료가 없으면 [] 를 출력하세요. 설명 금지.\n\n"
        f"[질문]\n{query[:2000]}\n\n[자료]\n{listing}\n\n[출력]"
    )
    from app.services import llm_gateway

    try:
        text = await llm_gateway.oneshot_text(
            prompt, phase_name="rag_judge", model="haiku", project_id=project_id, timeout=_JUDGE_TIMEOUT
        )
        if text is None:
            logger.warning("[RAG-judge] 판정 호출 실패/거절 → 전부 주입(fail-open)")
            return set(order)
        picked = _parse_judge_picks(text)
        if picked is None:
            logger.warning("[RAG-judge] 판정 결과 파싱 실패 → 전부 주입(fail-open): %r", text[:120])
            return set(order)
        keep = {sid for n, sid in enumerate(order, start=1) if n in picked}
        logger.info("[RAG-judge] 후보 %d건 중 관련 %d건 (%s)",
                    len(order), len(keep),
                    [by_source[sid]["origin"] for sid in order if sid in keep])
        return keep
    except Exception as e:  # noqa: BLE001 — 게이트 실패가 답변 품질을 떨어뜨리면 안 된다
        logger.warning("[RAG-judge] 판정 실패 → 전부 주입(fail-open): %s", e)
        return set(order)


async def retrieve_for_context(
    project_id: int,
    query: str,
    k: int = RETRIEVE_TOP_K,
    min_score: float = RETRIEVE_SCORE_THRESHOLD,
) -> tuple:
    """질문/대화 답변에 주입할 RAG 컨텍스트 블록 + 출처 카드 리스트를 만든다.

    반환: ``(context_markdown, sources)``.
      - context_markdown: 프롬프트에 그대로 끼워넣을 ``## RAG 지식베이스 (참고자료)`` 섹션(없으면 "").
      - sources: 출처 카드용 ``[{n, origin, score, snippet}, ...]`` (source_id 단위 dedup, n은 인용번호).

    RAG 비활성 프로젝트 / 빈 query / 검색 0건 / 임계값 미달 시 ``("", [])``.
    **어떤 예외든 ``("", [])``로 무음 폴백** — 질문/대화의 핵심 답변 경로를 절대 깨지 않는다.
    검색이 매번 OpenAI 임베딩 1회를 부르므로, 비활성 프로젝트는 게이트에서 먼저 차단한다.
    """
    query = (query or "").strip()
    if not query:
        return "", []
    try:
        if not await is_rag_enabled_for_project(project_id):
            return "", []
        hits = await retrieve(project_id, query, k)
        if not hits:
            return "", []
        kept = [h for h in hits if h.get("score", 0.0) >= min_score]
        # 임계값 튜닝 근거: 상위 score 분포를 남긴다.
        logger.info(
            "[RAG-retrieve] project=%s q=%r hits=%d kept=%d top=%s",
            project_id, query[:60], len(hits), len(kept),
            [round(h.get("score", 0.0), 3) for h in hits[:5]],
        )
        if not kept:
            return "", []

        # source_id 단위로 묶어 인용 번호를 매긴다 → 답변의 [n] ↔ 출처 카드가 1:1로 대응.
        order = []        # source_id 등장 순서(=score 내림차순 첫 등장 순)
        by_source = {}    # source_id -> {origin, best_score, chunks: [content, ...]}
        for h in kept:
            sid = h.get("source_id")
            if sid not in by_source:
                by_source[sid] = {
                    "origin": h.get("origin") or "(출처 미상)",
                    "best_score": h.get("score", 0.0),
                    "chunks": [],
                }
                order.append(sid)
            by_source[sid]["chunks"].append(h.get("content") or "")
            if h.get("score", 0.0) > by_source[sid]["best_score"]:
                by_source[sid]["best_score"] = h.get("score", 0.0)

        # 관련성 게이트: 점수만으로는 "질문에 답할 내용을 담았는지"를 못 가린다.
        # (측정: 질문 #334 — 코드/DB 구조 질문에 개호 실무 PDF 5건이 0.60~0.62로 통과했고,
        #  답변은 그 자료를 한 건도 인용하지 않았다. 긴 지시서형 질의는 유사도가 전반적으로
        #  높게 나와 임계값 상향으로도 못 거른다.) 검색된 자료가 질문에 실제로 답하는지
        #  haiku로 판정해, 답하지 않는 자료는 주입도 카드 표시도 하지 않는다.
        relevant = await _judge_relevant(query, by_source, order, project_id=project_id)
        order = [sid for sid in order if sid in relevant]
        if not order:
            logger.info("[RAG-retrieve] project=%s: 검색 %d건 모두 질문과 무관 → 주입 안 함",
                        project_id, len(kept))
            return "", []

        sources = []
        blocks = []
        for n, sid in enumerate(order, start=1):
            info = by_source[sid]
            first = info["chunks"][0] if info["chunks"] else ""
            sources.append({
                "n": n,
                "origin": info["origin"],
                "score": round(info["best_score"], 4),
                "snippet": first[:_SNIPPET_CHARS],
            })
            blocks.append(f"[{n}] 출처: {info['origin']}\n" + "\n\n".join(info["chunks"]))

        context = (
            "## RAG 지식베이스 (참고자료)\n"
            "아래는 이 프로젝트 지식베이스에서 질문과 관련해 검색된 자료입니다. "
            "이 자료에 근거해 답하고, 사용한 자료의 출처를 본문에 `[n]`(예: `[1]`)으로 표기하세요. "
            "자료에 없는 내용은 추측하거나 지어내지 말고 "
            "'제공된 자료에 해당 정보가 없습니다'라고 답하세요.\n\n"
            + "\n\n".join(blocks)
            + "\n\n---\n"
        )
        return context, sources
    except Exception as e:  # noqa: BLE001 — 검색 실패가 답변을 막지 않게 무음 폴백
        logger.warning("[RAG-retrieve] retrieve_for_context 실패 project=%s: %s", project_id, e)
        return "", []


async def repo_key_for_project(project_id: int) -> Optional[str]:
    async with async_session_maker() as db:
        p = (await db.execute(select(Project).where(Project.id == project_id))).scalars().first()
    return normalize_repo_key(p.repository_url) if p and p.repository_url else None
