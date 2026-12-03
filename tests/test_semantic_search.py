"""Semantic search beside BM25 (semantic_search.py): real Chroma in a tmp dir, a FAKE embedder
that puts synonyms on the same axis — the "same meaning, no shared word" case BM25 misses."""
import asyncio
import os
import subprocess
import sys
import textwrap

import pytest

from app.services import semantic_search as ss

from tests._semantic_fake import fake_embed  # noqa: E402


@pytest.fixture
def semantic(monkeypatch, tmp_path):
    monkeypatch.setenv("FACTORY_SEMANTIC_SEARCH", "on")
    monkeypatch.setenv("FACTORY_SEMANTIC_DIR", str(tmp_path / "sem"))
    calls = []

    def embed(texts):
        calls.append(list(texts))
        return fake_embed(texts)
    ss.reset_for_tests()
    monkeypatch.setattr(ss, "_embedder_override", embed)
    yield calls
    ss.reset_for_tests()


UNITS = {
    "auth": "## Session cookie after login\n로그인 후 세션 쿠키를 httpOnly 로 굽는다. 인증 미들웨어가 읽는다.",
    "tz": "## KST dates\n모든 날짜는 Asia/Seoul 시간대로 표시한다. 서버는 UTC 로 저장한다.",
    "pay": "## Refund idempotency\n결제 환불 요청은 멱등 키로 중복을 막는다.",
    "scroll": "## Mobile overflow\n모바일에서 가로 스크롤이 생기지 않게 한다. 반응형 레이아웃.",
}


def _sync(units=UNITS):
    return ss.sync(ss.GUIDES, {ss.unit_id(b): b for b in units.values()})


def test_chunks_lead_with_the_heading_and_stay_small():
    text = "## Heading line\n" + "\n\n".join(f"para {i} " + "x" * 200 for i in range(10))
    cs = ss.chunks(text, 350)
    assert len(cs) > 3 and all(c.startswith("## Heading line") for c in cs)
    assert all(len(c) <= 350 * 1.5 + 220 for c in cs)


def test_sync_embeds_only_what_changed(semantic):
    assert _sync() == (4, 0)
    semantic.clear()
    assert _sync() == (0, 0) and semantic == []                 # nothing changed → no embedding
    changed = {**UNITS, "tz": UNITS["tz"] + "\n표시 형식은 YYYY-MM-DD."}
    assert _sync(changed) == (1, 1)                              # the edited unit only
    assert sum(len(c) for c in semantic) == len(ss.chunks(changed["tz"]))
    # the old version's chunks are really gone — a stale chunk would keep matching old wording
    assert ss._collection(ss.GUIDES).count() == sum(len(ss.chunks(b)) for b in changed.values())


def test_the_same_meaning_in_other_words_is_found(semantic):
    """The point: no shared token with the unit, BM25 scores 0 — the hybrid still ranks it first."""
    _sync()
    bodies = list(UNITS.values())
    # "로그인" ≠ "로그인 후" token-wise for BM25's particle-blind tokenizer is not the point here —
    # BM25 is given 0 everywhere, as it scores a query that shares no word with any unit
    hybrid = ss.hybrid_rank(ss.GUIDES, "auth 가 자꾸 끊김", bodies, [0.0] * len(bodies))
    assert hybrid is not None and bodies[hybrid[0][1]] == UNITS["auth"]


def test_bm25_still_counts_in_the_mix(semantic):
    _sync()
    bodies = list(UNITS.values())
    bm25 = [0.0, 0.0, 9.0, 0.0]                                    # an exact-term hit on the refund rule
    hybrid = ss.hybrid_rank(ss.GUIDES, "멱등 키", bodies, bm25)
    assert bodies[hybrid[0][1]] == UNITS["pay"]


def test_fail_closed_when_disabled_unbuilt_or_partial(semantic, monkeypatch):
    bodies = list(UNITS.values())
    ids = [ss.unit_id(b) for b in bodies]
    assert ss.vector_scores(ss.GUIDES, "로그인", ids) is None      # nothing indexed yet
    ss.sync(ss.GUIDES, {ss.unit_id(bodies[0]): bodies[0]})
    assert ss.vector_scores(ss.GUIDES, "로그인", ids) is None      # 1 of 4 indexed < 90 %
    _sync()
    assert ss.vector_scores(ss.GUIDES, "로그인", ids) is not None
    monkeypatch.setenv("FACTORY_SEMANTIC_SEARCH", "off")
    assert ss.vector_scores(ss.GUIDES, "로그인", ids) is None


def test_a_broken_store_falls_back_to_bm25(semantic, monkeypatch):
    _sync()

    def boom(name):
        raise RuntimeError("sqlite locked")
    monkeypatch.setattr(ss, "_use", boom)
    assert ss.hybrid_rank(ss.GUIDES, "로그인", list(UNITS.values()), [0.0] * 4) is None


def test_fuse_is_the_measured_mix():
    assert ss.fuse([0, 10], [0.2, 0.2]) == [0.0, ss.BM25_WEIGHT]
    assert ss.fuse([0, 0], [0.1, 0.9]) == [0.0, 1 - ss.BM25_WEIGHT]


# ---- the three call sites ---------------------------------------------------------------

def _hits(bodies):
    from app.services.sdk_memory_tools import GuidePartHit
    return [GuidePartHit(guide="web_dev_guide", header=b.split("\n", 1)[0], body=b, archived=False, score=0.0)
            for b in bodies]


def test_the_guide_search_tool_uses_it(semantic, monkeypatch):
    from app.services import sdk_memory_tools as m
    monkeypatch.setattr(m, "load_rule_parts", lambda guide=None, **kw: _hits(UNITS.values()))
    _sync()
    hits = m.search_guides("auth 가 자꾸 끊김", top_k=1)
    assert hits and hits[0].body == UNITS["auth"]
    monkeypatch.setenv("FACTORY_SEMANTIC_SEARCH", "off")
    assert m.search_guides("auth 가 자꾸 끊김", top_k=1) == []   # BM25 alone: no shared word


def test_guide_selection_uses_it_and_says_so(semantic):
    from app.services import guide_relevance
    from app.services.guide_parts import Part
    parts = [Part(index=i, header=b.split("\n", 1)[0], body=b, is_core=False) for i, b in enumerate(UNITS.values())]
    _sync()
    res = asyncio.run(guide_relevance.select_relevant_parts(parts, "auth 가 자꾸 끊김", ""))
    assert res.method == "hybrid" and res.selected_ids[0] == 0
    # only candidates (BM25 hits + close units), not every rule part (review: it filled the budget)
    assert len(res.selected_ids) < len(parts)
    # "bm25" means keyword-only (review: it ran the hybrid too)
    kw = asyncio.run(guide_relevance.select_relevant_parts(parts, "auth 가 자꾸 끊김", "", mode="bm25"))
    assert kw.method == "bm25" and kw.selected_ids == []


def test_the_sync_job_is_a_no_op_when_off(monkeypatch):
    monkeypatch.setenv("FACTORY_SEMANTIC_SEARCH", "off")
    assert ss.sync_all() == {}


# ---- review fixes -------------------------------------------------------------------------

def test_a_topic_no_guide_has_returns_nothing(semantic, monkeypatch):
    """review [high]: the tool returned top_k bodies for ANY query once semantic was on."""
    from app.services import sdk_memory_tools as m
    monkeypatch.setattr(m, "load_rule_parts", lambda guide=None, **kw: _hits(UNITS.values()))
    _sync()
    assert m.search_guides("고양이 사료 추천 브랜드", top_k=3) == []


def test_an_empty_source_never_wipes_the_index(semantic):
    _sync()
    assert ss.sync(ss.GUIDES, {}) == (0, 0)
    assert ss._collection(ss.GUIDES).count() == sum(len(ss.chunks(b)) for b in UNITS.values())


def test_a_mass_deletion_is_refused(semantic):
    many = {f"u{i}": f"## Rule {i}\n로그인 규칙 번호 {i} 내용" for i in range(60)}
    ss.sync(ss.GUIDES, {ss.unit_id(b): b for b in many.values()})
    few = dict(list(many.items())[:5])                              # a half-read source
    added, removed = ss.sync(ss.GUIDES, {ss.unit_id(b): b for b in few.values()})
    assert (added, removed) == (0, 0)
    assert ss._collection(ss.GUIDES).count() == sum(len(ss.chunks(b)) for b in many.values())


def test_a_unit_left_half_written_is_rebuilt(semantic):
    """review: a build killed at a batch boundary left a unit with some chunks for good."""
    long = "## Long rule\n" + "\n\n".join(f"로그인 단락 {i} " + "가" * 300 for i in range(6))
    uid = ss.unit_id(long)
    ss.sync(ss.GUIDES, {uid: long})
    col = ss._collection(ss.GUIDES)
    col.delete(ids=[f"{uid}:0"])                                     # the commit mark never got written
    assert ss.vector_scores(ss.GUIDES, "로그인", [uid]) is None      # not counted as indexed
    assert ss.sync(ss.GUIDES, {uid: long}) == (1, 0)                 # rebuilt
    assert col.count() == len(ss.chunks(long)) and ss.vector_scores(ss.GUIDES, "로그인", [uid])


CHILD = textwrap.dedent("""
    import sys
    sys.path.insert(0, {root!r})
    from app.services import semantic_search as ss
    from tests._semantic_fake import fake_embed
    ss._embedder_override = fake_embed
    body = {body!r}
    print(ss.sync(ss.GUIDES, {{ss.unit_id(b): b for b in {units!r} + [body]}}))
""")


def test_a_reader_sees_what_another_process_wrote(semantic):
    """review [high]: a reader that opened Chroma before the writer changed the index kept
    answering from the old chunks. The writer here is a separate process."""
    _sync()
    bodies = list(UNITS.values())
    assert ss.vector_scores(ss.GUIDES, "결제", [ss.unit_id(b) for b in bodies])   # reader's client is open
    newbody = "## Webhook retry\n결제 웹훅은 재시도된다. payment 이벤트 중복 처리."
    root = os.getcwd()
    out = subprocess.run([sys.executable, "-c", CHILD.format(root=root, body=newbody, units=bodies)],
                         capture_output=True, text=True, env=dict(os.environ), cwd=root, timeout=120)
    assert out.returncode == 0, out.stderr[-500:]
    ids = [ss.unit_id(b) for b in bodies + [newbody]]
    got = ss.vector_scores(ss.GUIDES, "payment webhook", ids)
    assert got is not None and ss.unit_id(newbody) in got
    assert got[ss.unit_id(newbody)] > ss.GUIDE_MIN_SIMILARITY       # really embedded and searchable


def test_a_build_killed_mid_unit_never_counts_that_unit(semantic, monkeypatch):
    """Chunk 0 is the commit mark, written last: a crash between batches leaves the unit
    uncounted (→ BM25 for it) and the next sync embeds it again."""
    big = "## Big rule\n" + "\n\n".join(f"로그인 단락 {i} " + "가" * 330 for i in range(300))
    uid = ss.unit_id(big)
    n = len(ss.chunks(big))
    assert n > ss.WRITE_BATCH                                        # spans two write batches
    calls = {"n": 0}

    def dies_on_second_batch(texts):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("killed")
        return fake_embed(texts)
    monkeypatch.setattr(ss, "_embedder_override", dies_on_second_batch)
    with pytest.raises(RuntimeError):
        ss.sync(ss.GUIDES, {uid: big})
    assert 0 < ss._collection(ss.GUIDES).count() < n                 # half written
    assert ss.vector_scores(ss.GUIDES, "로그인", [uid]) is None      # …and not counted
    monkeypatch.setattr(ss, "_embedder_override", fake_embed)
    assert ss.sync(ss.GUIDES, {uid: big}) == (1, 0)
    assert ss._collection(ss.GUIDES).count() == n


# ---- re-review fixes ------------------------------------------------------------------------

def test_the_ranking_filler_never_passes_the_floor(semantic, monkeypatch):
    """review [high]: units outside the nearest chunks got the lowest retrieved similarity as a
    filler, and that filler was compared with the floor — when it was ≥ 0.5, every unit became a
    candidate again."""
    _sync()
    monkeypatch.setattr(ss, "QUERY_CHUNKS", 1)                       # only the single nearest chunk comes back
    bodies = list(UNITS.values())
    hybrid = ss.hybrid_rank(ss.GUIDES, "auth 가 자꾸 끊김", bodies, [0.0] * len(bodies))
    assert [bodies[i] for _, i in hybrid] == [UNITS["auth"]]       # filler (= that chunk's 0.9+) ignored


def test_an_empty_unit_does_not_break_the_sync(semantic):
    assert ss.sync(ss.GUIDES, {ss.unit_id(""): "", **{ss.unit_id(b): b for b in UNITS.values()}}) == (4, 0)


def test_a_half_written_unit_whose_source_changed_is_cleaned_up(semantic):
    old = "## Old\n로그인 " + "\n\n".join("가" * 330 for _ in range(4))
    ss.sync(ss.GUIDES, {ss.unit_id(old): old})
    ss._collection(ss.GUIDES).delete(ids=[f"{ss.unit_id(old)}:0"])   # never completed …
    _sync()                                                          # … and the source moved on
    leftover = [c for c in ss._collection(ss.GUIDES).get(include=[])["ids"] if c.startswith(ss.unit_id(old))]
    assert leftover == []


def test_a_lessons_change_does_not_reopen_the_guide_client(semantic):
    _sync()
    ss.vector_scores(ss.GUIDES, "로그인", [ss.unit_id(b) for b in UNITS.values()])
    client = ss._state["client"]
    ss.sync(ss.LESSONS, {ss.unit_id("결제 환불"): "결제 환불"})     # bumps only the lessons version
    ss.vector_scores(ss.GUIDES, "로그인", [ss.unit_id(b) for b in UNITS.values()])
    assert ss._state["client"] is client


def test_haiku_picks_come_before_semantic_only_candidates(semantic, monkeypatch):
    from app.services import guide_relevance
    from app.services.guide_parts import Part
    monkeypatch.setattr(guide_relevance, "MAX_RULE_PARTS", 1)
    parts = [Part(index=i, header=b.split("\n", 1)[0], body=b, is_core=False) for i, b in enumerate(UNITS.values())]
    parts.append(Part(index=9, header="## Unrelated", body="## Unrelated\n결제 환불 정책 refund", is_core=False))
    ss.sync(ss.GUIDES, {ss.unit_id(p.body): p.body for p in parts})

    async def runner(prompt):
        return "[9]"
    res = asyncio.run(guide_relevance.select_relevant_parts(parts, "auth 가 자꾸 끊김", "", runner=runner))
    assert res.method == "hybrid+haiku" and 9 in res.selected_ids     # not cut off by the cap


def test_a_reopen_never_closes_a_client_another_thread_is_using(semantic):
    """review (round 3): a version change closed the shared client under a running sync."""
    _sync()
    ids = [ss.unit_id(b) for b in UNITS.values()]
    with ss._use(ss.GUIDES) as busy:                                 # another thread mid-operation
        ss._bump_version(ss.GUIDES)                                  # "another process changed it"
        ss._state["versions"][ss.GUIDES] = "stale"                    # this process saw an older one
        assert ss.vector_scores(ss.GUIDES, "로그인", ids) is not None  # answered, did not block
        assert busy.count() > 0                                      # …and the busy handle still works
    assert ss.vector_scores(ss.GUIDES, "로그인", ids) is not None    # now free → reopened and fine


def test_the_writer_does_not_reopen_after_its_own_change(semantic):
    _sync()
    client = ss._state["client"]
    ss.sync(ss.GUIDES, {ss.unit_id(b): b for b in list(UNITS.values())[:3]})   # a change by this process
    ss.vector_scores(ss.GUIDES, "로그인", [ss.unit_id(b) for b in list(UNITS.values())[:3]])
    assert ss._state["client"] is client


def test_no_chunk_is_just_the_heading():
    """Live first build: "## C. 잡 레시피\n## C. 잡 레시피" chunks — heading twice, nothing else —
    matched every query (a near-empty text embeds near the centre)."""
    head = "## C. 잡 레시피"
    text = f"{head}\n{head}\n\n짧은 줄\n\n" + "\n\n".join("가" * 300 for _ in range(4)) + "\n\n끝"
    cs = ss.chunks(text, 350)
    assert all(c.startswith(head + "\n") and not c[len(head) + 1:].startswith(head) for c in cs)
    assert all(len(c) - len(head) - 1 >= 350 // 4 for c in cs)              # no near-empty chunk
    assert "짧은 줄" in cs[0] and "끝" in cs[-1]                             # nothing lost
    assert ss.chunks(head) == [] and ss.chunks(f"{head}\n{head}") == []     # heading only → not indexed
    # …but a plain one-line text (a past case) is indexed — dropping it emptied the cases index
    assert ss.chunks("결제 환불 중복 refund 멱등 키") == ["결제 환불 중복 refund 멱등 키"]


def test_a_short_paragraph_is_never_flushed_alone():
    head = "## Rule"
    text = f"{head}\n\n짧은 줄\n\n" + "나" * 349 + "\n\n" + "다" * 349
    cs = ss.chunks(text, 350)
    assert "짧은 줄" in cs[0] and len(cs[0]) > len(head) + 100        # merged into a real chunk
    assert all(len(c) - len(head) - 1 >= 350 // 4 for c in cs)


# ---- chunking-fix review ------------------------------------------------------------------

def test_a_new_chunk_format_builds_a_fresh_collection_and_drops_the_old(semantic, monkeypatch):
    """review: unit ids are text hashes, so a changed chunker never re-embedded complete units —
    the live index kept the old heading-twice chunks. The format is in the collection name."""
    _sync()
    old_name = ss.GUIDES
    monkeypatch.setattr(ss, "GUIDES", f"guide_units-{ss.index_format(version=ss.CHUNKER_VERSION + 1)}")
    assert ss.GUIDES != old_name
    assert _sync() == (4, 0)                                         # everything embedded again
    dropped = ss.drop_old_formats()
    assert old_name in dropped
    names = [getattr(c, "name", c) for c in ss._state["client"].list_collections()]
    assert old_name not in names and ss.GUIDES in names


def test_the_legacy_unversioned_collection_is_dropped_too(semantic):
    with ss._use(ss.GUIDES):
        ss._state["client"].get_or_create_collection("guide_units")
    assert "guide_units" in ss.drop_old_formats()


def test_restrict_scores_the_candidates_even_when_others_crowd_the_nearest_chunks(semantic, monkeypatch):
    """Lessons of every project share one collection; a project's own must not be crowded out of
    the nearest QUERY_CHUNKS by other projects' lessons (review repro)."""
    others = {f"o{i}": f"로그인 세션 인증 실패 사례 {i}" for i in range(6)}      # all close to the query
    mine = "결제 환불 로그인 이후 처리"                                         # less close, but a candidate
    ss.sync(ss.LESSONS, {**{ss.unit_id(b): b for b in others.values()}, ss.unit_id(mine): mine})
    monkeypatch.setattr(ss, "QUERY_CHUNKS", 3)
    q, mid = "로그인 세션", ss.unit_id(mine)
    plain = ss.vector_scores(ss.LESSONS, q, [mid])
    assert plain is not None and mid not in plain.retrieved             # crowded out without the filter
    scoped = ss.vector_scores(ss.LESSONS, q, [mid], restrict=True)
    assert mid in scoped.retrieved and scoped[mid] == scoped.retrieved[mid]
    # and through hybrid_rank: the candidate keeps its measured similarity and survives the floor
    seen = {}
    real = ss.vector_scores
    monkeypatch.setattr(ss, "vector_scores", lambda *a, **k: seen.update(k) or real(*a, **k))
    ss.hybrid_rank(ss.LESSONS, q, [mine], [0.0], min_similarity=0.0, restrict=True)
    assert seen.get("restrict") is True


def test_an_old_format_lessons_collection_is_dropped_and_the_current_kept(semantic):
    with ss._use(ss.GUIDES):
        client = ss._state["client"]
        client.get_or_create_collection("lessons-00000000")
        client.get_or_create_collection(ss.LESSONS)
    dropped = ss.drop_old_formats()
    names = [getattr(c, "name", c) for c in ss._state["client"].list_collections()]
    assert "lessons-00000000" in dropped and ss.LESSONS in names


def test_the_retired_past_cases_collection_is_dropped_in_every_format(semantic):
    """JSON 사례 은퇴 — its collection (current and legacy names) leaves the index on the next sync."""
    current_cases = f"ticket_cases-{ss.index_format()}"
    with ss._use(ss.GUIDES):
        client = ss._state["client"]
        for name in (current_cases, "ticket_cases", ss.LESSONS):
            client.get_or_create_collection(name)
    dropped = ss.drop_old_formats()
    names = [getattr(c, "name", c) for c in ss._state["client"].list_collections()]
    assert {current_cases, "ticket_cases"} <= set(dropped) and ss.LESSONS in names
    assert not hasattr(ss, "CASES") and not hasattr(ss, "case_units")


def test_units_that_cannot_be_indexed_do_not_count_as_missing(semantic):
    """review: heading-only units are deliberately not indexed, but the 90 % guard counted them
    as missing — four guides fell under it for good (e.g. 1 of 4 units in tech_stack_guide)."""
    bodies = list(UNITS.values())[:3] + ["## Only a heading"]
    ss.sync(ss.GUIDES, {ss.unit_id(b): b for b in bodies})
    assert ss.hybrid_rank(ss.GUIDES, "auth 가 자꾸 끊김", bodies, [0.0] * 4) is not None


def test_a_one_line_case_starting_with_a_hash_is_indexed():
    assert ss.chunks("#123 결제 실패 환불 안 됨") == ["#123 결제 실패 환불 안 됨"]
    assert ss.chunks("## Heading only") == [] and ss.chunks("# H") == []


def test_the_collection_name_carries_model_chunk_size_and_chunker_version():
    assert ss.GUIDES == f"guide_units-{ss.index_format()}" and ss.LESSONS == f"lessons-{ss.index_format()}"
    base = ss.index_format()
    assert len({base, ss.index_format(model="other"), ss.index_format(size=900),
                ss.index_format(version=ss.CHUNKER_VERSION + 1)}) == 4


# Bump CHUNKER_VERSION and add its hash here whenever chunks() output changes: the version is in
# the collection name, so forgetting it leaves every live index on the old chunking for good.
# The samples hit each boundary: duplicated heading, short first paragraph, a paragraph right at the
# flush limit, an over-long paragraph, tails of several sizes, one-liners (plain, "#123", heading).
CHUNK_SAMPLES = (
    ["## Rule\n## Rule\n\n짧은 줄\n\n" + "\n\n".join(("가" * 120 + " ") * 3 for _ in range(5)) + "\n\n끝",
     "## A\n\n" + "나" * 349 + "\n\n" + "다" * 349 + "\n\n" + "라" * 60,
     "## B\n\n" + "마" * 900 + "\n\n" + "바" * 30,
     "## C\n\n" + "\n\n".join("사" * k for k in (100, 170, 180, 90, 45, 10)),
     "## E\n\n" + "아" * 150 + "\n\n" + "자" * 300,                     # flush only at ≥ half a chunk
     "plain one line " * 40, "#123 결제 실패", "## Heading only", "## D\n## D"]
)
CHUNKS_GOLDEN = {2: "2a33f165c15d"}


def _chunks_hash():
    import hashlib
    import json
    return hashlib.sha1(json.dumps([ss.chunks(t) for t in CHUNK_SAMPLES], ensure_ascii=False).encode()).hexdigest()[:12]


def test_a_chunker_change_must_bump_the_version():
    got = _chunks_hash()
    assert got == CHUNKS_GOLDEN.get(ss.CHUNKER_VERSION), (
        f"chunks() output changed ({got}) — bump CHUNKER_VERSION and record the new hash")


# ---- bge-m3 (2026-10-17) ----------------------------------------------------------------------

def test_bge_m3_is_registered_from_its_own_onnx_export(monkeypatch):
    """review [low]: nothing ran `_register_model` — a wrong pooling or file list would only show
    up as a model that fails to load on the server (→ BM25 for hours)."""
    import fastembed
    seen = []

    class FakeTE:
        @staticmethod
        def list_supported_models():
            return [{"model": "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"}] + [
                {"model": m} for m, _ in seen]

        @staticmethod
        def add_custom_model(model, **kw):
            seen.append((model, kw))
    monkeypatch.setattr(fastembed, "TextEmbedding", FakeTE)
    monkeypatch.setattr(ss, "MODEL_NAME", "BAAI/bge-m3")
    ss._register_model()
    ss._register_model()                                             # idempotent
    assert len(seen) == 1
    model, kw = seen[0]
    assert model == "BAAI/bge-m3" and kw["pooling"].name == "CLS" and kw["normalization"] is True
    assert kw["dim"] == 1024 and kw["model_file"] == "onnx/model.onnx"
    assert {"onnx/model.onnx_data", "onnx/Constant_7_attr__value"} <= set(kw["additional_files"])
    assert kw["sources"].hf == "BAAI/bge-m3"
    monkeypatch.setattr(ss, "MODEL_NAME", "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
    ss._register_model()                                             # built in → nothing to register
    assert len(seen) == 1


def test_the_query_is_capped_and_not_embedded_while_the_index_is_incomplete(semantic):
    """review [high]: bge-m3 reads 8,192 tokens, and callers pass whole ticket descriptions (a
    9,400-char one took 27.9 s). [medium]: the coverage check ran after the query embedding."""
    _sync()
    ids = [ss.unit_id(b) for b in UNITS.values()]
    semantic.clear()
    assert ss.vector_scores(ss.GUIDES, "결제 " * 2000, ids) is not None
    assert [len(t) for c in semantic for t in c] == [ss.QUERY_MAX_CHARS]
    semantic.clear()
    missing = ids + [ss.unit_id(f"## New {i}\n본문 {i}") for i in range(10)]   # 4 of 14 indexed
    assert ss.vector_scores(ss.GUIDES, "결제", missing) is None
    assert semantic == []                                            # no embedding paid for nothing
