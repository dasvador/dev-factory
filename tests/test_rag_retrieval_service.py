"""RAG 리트리벌 컨텍스트 헬퍼(retrieve_for_context) 테스트.

질문/대화 답변에 주입되는 컨텍스트의 정확성이 critical하므로 고정한다:
- KB 비활성 프로젝트는 검색(임베딩) 자체를 스킵해야 한다(비용/지연 + 오염 게이트).
- 임계값 미만 청크는 컨텍스트에서 빠져야 한다(무관 자료가 답을 오도하지 않게).
- 같은 source_id 다중 청크는 출처 카드 1개로 묶이고 인용 번호 [n]이 1:1로 매핑돼야 한다.
- 어떤 실패든 ("", [])로 무음 폴백해 답변 핵심 경로를 깨지 않아야 한다.

DB/네트워크는 mock(retrieve / is_rag_enabled_for_project)으로 대체한다.
"""

import asyncio
from unittest.mock import patch, AsyncMock, MagicMock

import pytest

from app.services import rag_retrieval_service as rr


def _patch(monkeypatch, *, enabled=True, hits=None, raises=False, track=None, judge=None):
    """DB/네트워크/CLI를 모두 대체한다.

    judge=None이면 관련성 게이트가 검색된 자료를 전부 통과시킨 것으로 둔다(게이트 도입 전 동작).
    게이트 자체를 검증하는 테스트만 judge를 지정한다 — 지정하지 않으면 실제 claude CLI가 떠서
    단위 테스트가 느려지고 비결정적이 된다.
    """
    async def fake_enabled(project_id):
        return enabled

    async def fake_retrieve(project_id, query, k=6):
        if track is not None:
            track.append((project_id, query, k))
        if raises:
            raise RuntimeError("boom")
        return list(hits or [])

    async def fake_judge(query, by_source, order, project_id=None):
        return set(order) if judge is None else judge

    monkeypatch.setattr(rr, "is_rag_enabled_for_project", fake_enabled)
    monkeypatch.setattr(rr, "retrieve", fake_retrieve)
    monkeypatch.setattr(rr, "_judge_relevant", fake_judge)


def _hit(source_id, score, content, origin):
    return {"source_id": source_id, "chunk_index": 0, "score": score,
            "content": content, "origin": origin}


class TestGating:
    @pytest.mark.asyncio
    async def test_empty_query_returns_empty_without_search(self, monkeypatch):
        track = []
        _patch(monkeypatch, enabled=True, hits=[_hit(1, 0.9, "x", "a.pdf")], track=track)
        ctx, srcs = await rr.retrieve_for_context(80, "   ")
        assert ctx == "" and srcs == []
        assert track == []  # 빈 query → 검색(임베딩) 호출 안 됨

    @pytest.mark.asyncio
    async def test_disabled_project_skips_search(self, monkeypatch):
        track = []
        _patch(monkeypatch, enabled=False, hits=[_hit(1, 0.9, "x", "a.pdf")], track=track)
        ctx, srcs = await rr.retrieve_for_context(999, "질문")
        assert ctx == "" and srcs == []
        assert track == []  # 비활성 → retrieve(임베딩 포함) 자체를 부르지 않음

    @pytest.mark.asyncio
    async def test_no_hits_returns_empty(self, monkeypatch):
        _patch(monkeypatch, enabled=True, hits=[])
        ctx, srcs = await rr.retrieve_for_context(80, "질문")
        assert ctx == "" and srcs == []


class TestThreshold:
    @pytest.mark.asyncio
    async def test_filters_below_threshold(self, monkeypatch):
        hits = [
            _hit(1, 0.80, "관련 높은 내용", "high.pdf"),
            _hit(2, 0.10, "관련 낮은 내용", "low.pdf"),
        ]
        _patch(monkeypatch, enabled=True, hits=hits)
        ctx, srcs = await rr.retrieve_for_context(80, "질문", min_score=0.30)
        assert len(srcs) == 1
        assert srcs[0]["origin"] == "high.pdf"
        assert "high.pdf" in ctx and "low.pdf" not in ctx

    @pytest.mark.asyncio
    async def test_all_below_threshold_returns_empty(self, monkeypatch):
        hits = [_hit(1, 0.05, "a", "a.pdf"), _hit(2, 0.02, "b", "b.pdf")]
        _patch(monkeypatch, enabled=True, hits=hits)
        ctx, srcs = await rr.retrieve_for_context(80, "질문", min_score=0.30)
        assert ctx == "" and srcs == []


class TestDedupAndCitation:
    @pytest.mark.asyncio
    async def test_same_source_grouped_into_one_card(self, monkeypatch):
        hits = [
            _hit(7, 0.90, "첫 청크", "doc.pdf"),
            _hit(7, 0.70, "둘째 청크", "doc.pdf"),  # 같은 source_id
            _hit(9, 0.60, "다른 문서", "other.pdf"),
        ]
        _patch(monkeypatch, enabled=True, hits=hits)
        ctx, srcs = await rr.retrieve_for_context(80, "질문", min_score=0.30)
        # source 단위 dedup → 카드 2개
        assert [s["n"] for s in srcs] == [1, 2]
        assert srcs[0]["origin"] == "doc.pdf" and srcs[0]["score"] == pytest.approx(0.90)
        assert srcs[1]["origin"] == "other.pdf"
        # 같은 source의 두 청크 모두 [1] 블록에 포함
        assert "[1] 출처: doc.pdf" in ctx
        assert "첫 청크" in ctx and "둘째 청크" in ctx
        assert "[2] 출처: other.pdf" in ctx

    @pytest.mark.asyncio
    async def test_snippet_truncated(self, monkeypatch):
        long = "가" * 500
        _patch(monkeypatch, enabled=True, hits=[_hit(1, 0.9, long, "big.pdf")])
        _, srcs = await rr.retrieve_for_context(80, "질문")
        assert len(srcs[0]["snippet"]) == rr._SNIPPET_CHARS


class TestContextFormatAndFallback:
    @pytest.mark.asyncio
    async def test_context_has_header_and_guardrail(self, monkeypatch):
        _patch(monkeypatch, enabled=True, hits=[_hit(1, 0.9, "내용", "a.pdf")])
        ctx, _ = await rr.retrieve_for_context(80, "질문")
        assert "## RAG 지식베이스 (참고자료)" in ctx
        assert "[1]" in ctx and "출처:" in ctx
        assert "제공된 자료에 해당 정보가 없습니다" in ctx  # 도메인 가드레일

    @pytest.mark.asyncio
    async def test_silent_fallback_on_exception(self, monkeypatch):
        _patch(monkeypatch, enabled=True, raises=True)
        ctx, srcs = await rr.retrieve_for_context(80, "질문")
        assert ctx == "" and srcs == []  # 검색 실패가 답변을 막지 않음


# ---------- relevance gate: same-domain ≠ answers-the-question ----------

def _fake_judge_proc(stdout: bytes):
    proc = MagicMock()
    proc.communicate = AsyncMock(return_value=(stdout, b""))
    proc.returncode = 0
    return proc


@pytest.mark.asyncio
async def test_judge_keeps_only_sources_the_judge_picked():
    from app.services import rag_retrieval_service as rr
    by_source = {
        10: {"origin": "a.pdf", "best_score": 0.62, "chunks": ["개호 실무 산문"]},
        20: {"origin": "b.pdf", "best_score": 0.61, "chunks": ["인테이크 항목 정의"]},
    }
    with patch.object(asyncio, "create_subprocess_exec",
                      AsyncMock(return_value=_fake_judge_proc(b"[2]\n"))):
        keep = await rr._judge_relevant("인테이크 항목이 뭐야", by_source, [10, 20])
    assert keep == {20}


@pytest.mark.asyncio
async def test_judge_drops_everything_when_nothing_answers_the_question():
    # Ticket #334's shape: care-manual PDFs score 0.60+ against a code/DB question
    # but contain none of the answer. The gate must return nothing.
    from app.services import rag_retrieval_service as rr
    by_source = {1: {"origin": "케어마네업무핸드북.pdf", "best_score": 0.61, "chunks": ["과제분석 표준항목…"]}}
    with patch.object(asyncio, "create_subprocess_exec",
                      AsyncMock(return_value=_fake_judge_proc(b"[]"))):
        keep = await rr._judge_relevant("elderly_persons 테이블 컬럼 알려줘", by_source, [1])
    assert keep == set()


@pytest.mark.asyncio
async def test_judge_fails_open_on_error_or_garbage():
    """A broken gate must never strip material from an answer — inject everything."""
    from app.services import rag_retrieval_service as rr
    by_source = {1: {"origin": "a.pdf", "best_score": 0.6, "chunks": ["x"]}}
    with patch.object(asyncio, "create_subprocess_exec", AsyncMock(side_effect=RuntimeError("no cli"))):
        assert await rr._judge_relevant("q", by_source, [1]) == {1}
    with patch.object(asyncio, "create_subprocess_exec",
                      AsyncMock(return_value=_fake_judge_proc("판단 불가합니다".encode()))):
        assert await rr._judge_relevant("q", by_source, [1]) == {1}


@pytest.mark.asyncio
async def test_judge_sees_every_retrieved_chunk_not_just_the_first_700_chars():
    """정답이 첫 청크 700자 뒤나 두 번째 청크에 있어도 판정기 입력에 들어가야 한다
    (2026-10-28 실측: 후보에 정답이 있던 24건 중 13건은 판정기가 정답을 못 봤다)."""
    from app.services import rag_retrieval_service as rr
    first = "前置き" * 400 + "第25条"          # 정답이 1,200자 뒤
    by_source = {7: {"origin": "001.pdf", "best_score": 0.5, "chunks": [first, "週間サービス計画表"]}}
    seen = {}

    async def fake_oneshot(prompt, **kw):
        seen["prompt"] = prompt
        return '["S1"]'

    with patch("app.services.llm_gateway.oneshot_text", fake_oneshot):
        assert await rr._judge_relevant("質問", by_source, [7]) == {7}
    assert "第25条" in seen["prompt"] and "週間サービス計画表" in seen["prompt"]
    assert "[S1]" in seen["prompt"]


@pytest.mark.parametrize("answer,picks", [
    ('["S1", "S3"]', {1, 3}),
    ("[S2]", {2}),
    ("[1, 3]", {1, 3}),            # 따옴표 없는 숫자는 번호
    ("[]", set()),
    ('결과: ["s2"]', {2}),
    ('["001", "015"]', None),      # 실측: 파일명(001.pdf)을 답함 → 번호로 읽으면 엉뚱한 자료를 고른다
    ("판단 불가", None),
])
def test_parse_judge_picks(answer, picks):
    from app.services import rag_retrieval_service as rr
    assert rr._parse_judge_picks(answer) == picks


@pytest.mark.asyncio
async def test_retrieve_for_context_injects_nothing_when_gate_rejects_all():
    from app.services import rag_retrieval_service as rr
    hits = [{"source_id": 1, "origin": "핸드북.pdf", "chunk_index": 0, "score": 0.61, "content": "개호 산문"}]
    with patch.object(rr, "is_rag_enabled_for_project", AsyncMock(return_value=True)), \
         patch.object(rr, "retrieve", AsyncMock(return_value=hits)), \
         patch.object(rr, "_judge_relevant", AsyncMock(return_value=set())):
        ctx, srcs = await rr.retrieve_for_context(80, "elderly_persons 컬럼?")
    assert ctx == "" and srcs == []  # no context injected, no misleading source cards


@pytest.mark.asyncio
async def test_retrieve_for_context_keeps_gate_approved_sources():
    from app.services import rag_retrieval_service as rr
    hits = [
        {"source_id": 1, "origin": "무관.pdf", "chunk_index": 0, "score": 0.62, "content": "잡음"},
        {"source_id": 2, "origin": "관련.pdf", "chunk_index": 0, "score": 0.61, "content": "정답 내용"},
    ]
    with patch.object(rr, "is_rag_enabled_for_project", AsyncMock(return_value=True)), \
         patch.object(rr, "retrieve", AsyncMock(return_value=hits)), \
         patch.object(rr, "_judge_relevant", AsyncMock(return_value={2})):
        ctx, srcs = await rr.retrieve_for_context(80, "질문")
    # the surviving source is renumbered [1] so the card matches the citation in the prompt
    assert [s["origin"] for s in srcs] == ["관련.pdf"] and srcs[0]["n"] == 1
    assert "관련.pdf" in ctx and "무관.pdf" not in ctx


# --- 하이브리드(RRF) ------------------------------------------------------------------------

def test_rrf_order_rewards_items_ranked_by_both():
    from app.services import rag_retrieval_service as rr
    order = rr._rrf_order(["a", "b", "c", "d"], ["d", "x", "b"])
    # b(벡터 2위 + 키워드 3위)와 d(벡터 4위 + 키워드 1위)가 한쪽에만 있는 a 보다 앞선다
    assert order.index("b") < order.index("a") and order.index("d") < order.index("a")
    assert "x" in order                                  # 키워드에만 있는 것도 후보가 된다
    assert rr._rrf_order(["a", "b"], []) == ["a", "b"]   # 키워드가 비면 벡터 순서 그대로


def _patch_hybrid(monkeypatch, *, vec, kw, fetched, kw_raises=False):
    from app.services import rag_retrieval_service as rr
    calls = {}

    async def key(pid):
        return "k"

    async def embed(texts, key):
        return [[1.0, 0.0]]

    class _Conn:
        def close(self):
            pass

    async def connect():
        return _Conn()

    async def ids(conn, pid):
        return [1]

    async def vector_pool(conn, cids, qvec, n):
        calls["pool_n"] = n
        return vec[:n]

    async def keyword(conn, cids, query, n):
        if kw_raises:
            raise RuntimeError("fulltext down")
        return kw

    async def fetch(conn, keys, qvec):
        calls["fetched"] = list(keys)
        return {kk: fetched[kk] for kk in keys if kk in fetched}

    for name, fn in (("_resolve_openai_key", key), ("_embed_texts", embed), ("_connect_rag", connect),
                     ("_collection_ids_for_project", ids), ("_vector_pool", vector_pool),
                     ("_keyword_ranked", keyword), ("_fetch_hits", fetch)):
        monkeypatch.setattr(rr, name, fn)
    return calls


def _vh(sid, ci, score):
    return {"source_id": sid, "chunk_index": ci, "score": score, "content": f"{sid}-{ci}", "origin": f"{sid}.pdf"}


@pytest.mark.asyncio
async def test_retrieve_hybrid_brings_in_keyword_only_chunk_with_its_vector_score(monkeypatch):
    from app.services import rag_retrieval_service as rr
    monkeypatch.delenv("FACTORY_RAG_HYBRID", raising=False)
    vec = [_vh(1, i, 0.6 - i * 0.01) for i in range(10)]
    calls = _patch_hybrid(monkeypatch, vec=vec, kw=[(9, 0), (1, 5)], fetched={(9, 0): _vh(9, 0, 0.31)})
    hits = await rr.retrieve(218, "第25条", 3)
    keys = [(h["source_id"], h["chunk_index"]) for h in hits]
    assert (9, 0) in keys and (1, 5) in keys          # 키워드가 끌어올린 청크
    assert calls["pool_n"] == rr.HYBRID_POOL
    assert calls["fetched"] == [(9, 0)]               # 벡터 풀에 없던 것만 따로 읽는다
    assert next(h for h in hits if h["source_id"] == 9)["score"] == 0.31   # 점수는 벡터 코사인


@pytest.mark.asyncio
async def test_retrieve_hybrid_off_is_vector_only(monkeypatch):
    from app.services import rag_retrieval_service as rr
    monkeypatch.setenv("FACTORY_RAG_HYBRID", "off")
    vec = [_vh(1, i, 0.6 - i * 0.01) for i in range(10)]
    _patch_hybrid(monkeypatch, vec=vec, kw=[(9, 0)], fetched={(9, 0): _vh(9, 0, 0.31)})
    hits = await rr.retrieve(218, "q", 3)
    assert [(h["source_id"], h["chunk_index"]) for h in hits] == [(1, 0), (1, 1), (1, 2)]


@pytest.mark.asyncio
async def test_retrieve_keyword_failure_falls_back_to_vector(monkeypatch):
    from app.services import rag_retrieval_service as rr
    monkeypatch.delenv("FACTORY_RAG_HYBRID", raising=False)
    vec = [_vh(1, i, 0.6 - i * 0.01) for i in range(10)]
    _patch_hybrid(monkeypatch, vec=vec, kw=[], fetched={}, kw_raises=True)
    hits = await rr.retrieve(218, "q", 3)
    assert [(h["source_id"], h["chunk_index"]) for h in hits] == [(1, 0), (1, 1), (1, 2)]
