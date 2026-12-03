"""RAG Chroma 인덱스(rag_vector_index) 테스트 — 실제 Chroma(임시 디렉터리) + 가짜 MySQL.

고정하는 것:
- 결과(순서·점수)가 기존 MySQL 전수 비교(내적)와 같다 → 임계값 0.27 을 그대로 쓸 수 있다.
- 검색 범위는 프로젝트가 참조하는 컬렉션뿐이다.
- MySQL 이 원본이다: 삭제·비활성·새 적재가 다음 검색에서 Chroma 에 반영된다.
- Chroma 가 실패하거나 꺼져 있으면 retrieve 는 MySQL 전수 비교로 돈다.
"""
import math
import random
import struct
from datetime import datetime

import pytest

from app.services import rag_retrieval_service as rr
from app.services import rag_vector_index as rvi
from app.services.rag_ingest_service import EMBED_DIM, EMBED_MODEL


def _unit(seed):
    r = random.Random(seed)
    v = [r.uniform(-1, 1) for _ in range(EMBED_DIM)]
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v]


def _blob(v):
    return struct.pack(f"<{len(v)}f", *v)


class FakeDB:
    """rag_chunks/rag_sources 를 흉내 내는 aiomysql 연결. SQL 문 모양으로 응답을 고른다."""

    def __init__(self):
        self.chunks = {}    # id -> dict(repo_id, source_id, chunk_index, content, vec)
        self.sources = {}   # source_id -> dict(origin, enabled)
        self.blob_reads = 0
        self.id_scans = 0   # 범위 전체 id 를 읽은 횟수

    def add(self, cid, repo_id, source_id, seed, content=None):
        self.sources.setdefault(source_id, {"origin": f"doc{source_id}.pdf", "enabled": True,
                                            "origin_project_id": 218})
        self.chunks[cid] = {"repo_id": repo_id, "source_id": source_id, "chunk_index": cid,
                            "content": content or f"chunk {cid}", "vec": _unit(seed)}

    def cursor(self):
        return _Cur(self)

    def close(self):
        pass


class _Cur:
    def __init__(self, db):
        self.db, self.rows = db, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, sql, params=()):
        db = self.db
        if sql.startswith("SELECT id FROM rag_repos"):
            self.rows = [(r,) for r in sorted({c["repo_id"] for c in db.chunks.values()})]
        elif sql.startswith("SELECT COUNT(*)"):
            *repos, model = params
            ids = [cid for cid, c in db.chunks.items()
                   if c["repo_id"] in repos and db.sources[c["source_id"]]["enabled"]]
            self.rows = [(len(ids), max(ids, default=0), sum(ids))]
        elif sql.startswith("SELECT c.id FROM"):
            db.id_scans += 1
            *repos, model = params
            self.rows = [(cid,) for cid, c in db.chunks.items()
                         if c["repo_id"] in repos and db.sources[c["source_id"]]["enabled"] and model == EMBED_MODEL]
        elif "c.embedding, s.origin" in sql and "c.id IN" in sql:
            db.blob_reads += len(params)
            self.rows = [(cid, c["repo_id"], c["source_id"], c["chunk_index"], c["content"], _blob(c["vec"]),
                          db.sources[c["source_id"]]["origin"], datetime(2026, 10, 1, 9, 0, cid % 60),
                          db.sources[c["source_id"]]["origin_project_id"])
                         for cid, c in db.chunks.items() if cid in params]
        elif "c.embedding, s.origin" in sql:   # MySQL 전수 비교 경로
            *repos, model = params
            self.rows = [(c["source_id"], c["chunk_index"], c["content"], _blob(c["vec"]),
                          db.sources[c["source_id"]]["origin"])
                         for c in db.chunks.values()
                         if c["repo_id"] in repos and db.sources[c["source_id"]]["enabled"]]
        else:
            raise AssertionError(sql)

    async def fetchall(self):
        return self.rows


@pytest.fixture(autouse=True)
def _tmp_index(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_RAG_CHROMA_DIR", str(tmp_path / "rag_index"))
    monkeypatch.delenv("FACTORY_RAG_VECTOR_STORE", raising=False)
    rvi._reset_client()
    yield
    rvi._reset_client()


def _brute(db, repos, q, k):
    scored = [(sum(a * b for a, b in zip(q, c["vec"])), cid) for cid, c in db.chunks.items()
              if c["repo_id"] in repos and db.sources[c["source_id"]]["enabled"]]
    return sorted(scored, reverse=True)[:k]


@pytest.mark.asyncio
async def test_same_order_and_scores_as_the_mysql_dot_product():
    db = FakeDB()
    for cid in range(1, 41):
        db.add(cid, repo_id=1, source_id=cid % 5 + 1, seed=cid)
    q = _unit(999)
    hits = await rvi.search(db, [1], q, 6)
    want = _brute(db, [1], q, 6)
    assert [h["content"] for h in hits] == [f"chunk {cid}" for _, cid in want]
    for h, (score, _) in zip(hits, want):
        assert h["score"] == pytest.approx(score, abs=1e-4)
    assert set(hits[0]) == {"source_id", "origin", "chunk_index", "score", "content"}


@pytest.mark.asyncio
async def test_only_the_projects_collections_are_searched():
    db = FakeDB()
    db.add(1, repo_id=1, source_id=1, seed=1)
    db.add(2, repo_id=2, source_id=2, seed=2)
    q = list(db.chunks[2]["vec"])          # 다른 컬렉션의 청크와 똑같은 질의
    hits = await rvi.search(db, [1], q, 6)
    assert [h["content"] for h in hits] == ["chunk 1"]


@pytest.mark.asyncio
async def test_mysql_is_the_source_of_truth_on_the_next_search():
    db = FakeDB()
    for cid in (1, 2, 3):
        db.add(cid, repo_id=1, source_id=cid, seed=cid)
    q = list(db.chunks[3]["vec"])
    assert (await rvi.search(db, [1], q, 1))[0]["content"] == "chunk 3"

    db.sources[3]["enabled"] = False                       # 출처 끄기
    assert "chunk 3" not in [h["content"] for h in await rvi.search(db, [1], q, 6)]
    db.sources[3]["enabled"] = True                        # 다시 켜기
    assert (await rvi.search(db, [1], q, 1))[0]["content"] == "chunk 3"

    del db.chunks[3]                                       # 삭제 / 재색인으로 사라진 청크
    db.add(4, repo_id=1, source_id=4, seed=3, content="reindexed")   # 새로 적재된 청크
    hits = await rvi.search(db, [1], q, 6)
    assert hits[0]["content"] == "reindexed"
    assert "chunk 3" not in [h["content"] for h in hits]


@pytest.mark.asyncio
async def test_unchanged_index_reads_no_embeddings_again():
    db = FakeDB()
    for cid in range(1, 11):
        db.add(cid, repo_id=1, source_id=1, seed=cid)
    await rvi.search(db, [1], _unit(5), 3)
    assert db.blob_reads == 10 and db.id_scans == 1
    await rvi.search(db, [1], _unit(6), 3)
    # 지문이 같으면 임베딩도, 범위 전체 id 도 다시 읽지 않는다 (청크가 늘어날 때의 핵심)
    assert db.blob_reads == 10 and db.id_scans == 1


@pytest.mark.asyncio
async def test_any_change_moves_the_fingerprint():
    db = FakeDB()
    for cid in (1, 2, 3):
        db.add(cid, repo_id=1, source_id=cid, seed=cid)
    q = list(db.chunks[2]["vec"])
    await rvi.search(db, [1], q, 3)
    scans = db.id_scans
    db.sources[2]["enabled"] = False
    assert "chunk 2" not in [h["content"] for h in await rvi.search(db, [1], q, 3)]
    db.sources[2]["enabled"] = True
    assert (await rvi.search(db, [1], q, 1))[0]["content"] == "chunk 2"
    del db.chunks[2]
    db.add(9, repo_id=1, source_id=2, seed=2, content="new id")   # 재색인 = 새 id
    assert (await rvi.search(db, [1], q, 1))[0]["content"] == "new id"
    assert db.id_scans == scans + 3


@pytest.mark.asyncio
async def test_warm_up_builds_every_collection_before_the_first_search(monkeypatch):
    db = FakeDB()
    for cid in range(1, 7):
        db.add(cid, repo_id=cid % 2 + 1, source_id=cid, seed=cid)

    async def connect():
        return db

    import app.services.rag_ingest_service as ris
    monkeypatch.setattr(ris, "_connect_rag", connect)
    assert await rvi.warm_up() == 2
    assert db.blob_reads == 6
    await rvi.search(db, [1, 2], _unit(3), 3)
    assert db.blob_reads == 6                            # 첫 검색이 임베딩 적재를 떠안지 않는다


@pytest.mark.asyncio
async def test_filter_metadata_is_stored():
    db = FakeDB()
    db.add(1, repo_id=1, source_id=1, seed=1)
    await rvi.search(db, [1], _unit(1), 1)
    meta = rvi._collection().get(ids=["1"], include=["metadatas"])["metadatas"][0]
    assert meta["origin_project_id"] == 218 and isinstance(meta["created_at"], int)


@pytest.mark.asyncio
async def test_empty_scope_returns_nothing():
    assert await rvi.search(FakeDB(), [1], _unit(1), 6) == []


def _patch_retrieve(monkeypatch, db):
    async def key(pid):
        return "k"

    async def embed(texts, key):
        return [_unit(999)]

    async def connect():
        return db

    async def ids(conn, pid):
        return [1]

    monkeypatch.setattr(rr, "_resolve_openai_key", key)
    monkeypatch.setattr(rr, "_embed_texts", embed)
    monkeypatch.setattr(rr, "_connect_rag", connect)
    monkeypatch.setattr(rr, "_collection_ids_for_project", ids)


@pytest.mark.asyncio
async def test_retrieve_uses_chroma_by_default(monkeypatch):
    db = FakeDB()
    for cid in range(1, 21):
        db.add(cid, repo_id=1, source_id=cid, seed=cid)
    _patch_retrieve(monkeypatch, db)
    called = []
    real = rvi.search

    async def spy(*a, **kw):
        called.append(1)
        return await real(*a, **kw)

    monkeypatch.setattr(rvi, "search", spy)
    hits = await rr.retrieve(1, "질문", 5)
    assert called and [h["content"] for h in hits] == [f"chunk {c}" for _, c in _brute(db, [1], _unit(999), 5)]


@pytest.mark.asyncio
async def test_retrieve_falls_back_to_mysql_when_chroma_fails(monkeypatch):
    db = FakeDB()
    for cid in range(1, 21):
        db.add(cid, repo_id=1, source_id=cid, seed=cid)
    _patch_retrieve(monkeypatch, db)

    async def boom(*a, **kw):
        raise RuntimeError("chroma down")

    monkeypatch.setattr(rvi, "search", boom)
    hits = await rr.retrieve(1, "질문", 5)
    assert [h["content"] for h in hits] == [f"chunk {c}" for _, c in _brute(db, [1], _unit(999), 5)]


@pytest.mark.asyncio
async def test_switch_off_keeps_the_mysql_path(monkeypatch):
    db = FakeDB()
    db.add(1, repo_id=1, source_id=1, seed=1)
    _patch_retrieve(monkeypatch, db)
    monkeypatch.setenv("FACTORY_RAG_VECTOR_STORE", "mysql")

    async def never(*a, **kw):
        raise AssertionError("chroma must not be used")

    monkeypatch.setattr(rvi, "search", never)
    assert [h["content"] for h in await rr.retrieve(1, "질문", 5)] == ["chunk 1"]
