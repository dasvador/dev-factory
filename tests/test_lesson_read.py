"""lesson_service read side (step 2): who may be shown which lesson, in what order.

Semantic search is off for the suite (conftest), so ranking here is BM25 — the tiering and the
isolation are what these tests pin; the hybrid mix is semantic_search's own tests.
"""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Lesson, LessonEvidence, Project, ProjectType
from app.services import lesson_service as ls


@pytest_asyncio.fixture
async def maker():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        for t in (Lesson.__table__, LessonEvidence.__table__, Project.__table__):
            await conn.run_sync(t.create)
    m = async_sessionmaker(engine, expire_on_commit=False)
    async with m() as db:
        db.add_all([
            Project(id=7, name="a", project_type=ProjectType.web, repository_url="x", stack="nextjs"),
            Project(id=8, name="b", project_type=ProjectType.web, repository_url="y", stack="nextjs"),
            Project(id=9, name="c", project_type=ProjectType.api, repository_url="z", stack="py_api"),
        ])
        await db.commit()
    yield m
    await engine.dispose()


async def add(m, **kw):
    base = dict(scope="project", project_id=7, stack="nextjs", status="candidate", outcome="success",
                symptom="s", extractor_version=1, hit_count=0)
    base.update(kw)
    async with m() as db:
        lesson = Lesson(**base)
        db.add(lesson)
        await db.commit()
        return lesson.id


async def get(m, lid):
    async with m() as db:
        return await db.get(Lesson, lid)


# ── isolation ───────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_another_projects_lesson_is_never_served(maker):
    mine = await add(maker, symptom="next/font build fails offline")
    await add(maker, project_id=8, symptom="next/font build fails offline — project b's ticket text")
    hits = await ls.search("next/font build fails", 7, sessionmaker=maker)
    assert [h.id for h in hits] == [mine]
    hits = await ls.search("next/font build fails", 9, sessionmaker=maker)     # a third project
    assert hits == []


@pytest.mark.asyncio
async def test_no_project_sees_only_global(maker):
    await add(maker, symptom="timezone off by one day")
    g = await add(maker, scope="global", project_id=None, stack=None, symptom="timezone off by one day (global)")
    assert [h.id for h in await ls.search("timezone off by one day", None, sessionmaker=maker)] == [g]


@pytest.mark.asyncio
async def test_stack_lessons_only_for_the_same_stack(maker):
    st = await add(maker, scope="stack", project_id=8, stack="nextjs", status="active",
                   symptom="hydration mismatch on date render")
    assert [h.id for h in await ls.search("hydration mismatch", 7, sessionmaker=maker)] == [st]
    assert await ls.search("hydration mismatch", 9, sessionmaker=maker) == []      # py_api project


@pytest.mark.asyncio
async def test_archived_is_never_served(maker):
    await add(maker, status="archived", symptom="webhook duplicate charge")
    assert await ls.search("webhook duplicate charge", 7, sessionmaker=maker) == []


# ── ordering ────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_tiers_come_in_order_even_against_a_stronger_match(maker):
    g = await add(maker, scope="global", project_id=None, stack=None,
                  symptom="cookie sameSite lax session expires login cookie sameSite")
    st = await add(maker, scope="stack", project_id=8, status="active",
                   symptom="cookie sameSite lax session expires login")
    mine = await add(maker, symptom="session expires")
    hits = await ls.search("cookie sameSite session expires login", 7, sessionmaker=maker, top_k=3)
    assert [(h.id, h.tier) for h in hits] == [(mine, "project"), (st, "stack"), (g, "global")]


@pytest.mark.asyncio
async def test_top_k_cuts_after_the_tiers(maker):
    a = await add(maker, symptom="pool timeout login")
    b = await add(maker, symptom="pool timeout")
    await add(maker, scope="global", project_id=None, stack=None, symptom="pool timeout login retry")
    hits = await ls.search("pool timeout login", 7, sessionmaker=maker, top_k=2)
    assert [h.id for h in hits] == [a, b]


@pytest.mark.asyncio
async def test_nothing_matching_is_not_served(maker):
    await add(maker, symptom="next/font build fails")
    assert await ls.search("zzz-unrelated-qqq", 7, sessionmaker=maker) == []
    assert await ls.search("   ", 7, sessionmaker=maker) == []


# ── usage stats ─────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_served_lessons_count_a_hit(maker):
    lid = await add(maker, symptom="pool timeout")
    await ls.search("pool timeout", 7, sessionmaker=maker)
    await ls.search("pool timeout", 7, sessionmaker=maker)
    lesson = await get(maker, lid)
    assert lesson.hit_count == 2 and lesson.last_hit_at is not None
    await ls.search("pool timeout", 7, sessionmaker=maker, record_hits=False)
    assert (await get(maker, lid)).hit_count == 2


@pytest.mark.asyncio
async def test_a_served_candidate_is_archived_not_deleted_when_its_ticket_retracts(maker):
    """Step 2 serves candidates: one a ticket was already shown keeps its history."""
    import json

    async def ask_lesson(prompt, pid):
        return json.dumps({"lesson": {"symptom": "pool timeout"}})

    async def ask_none(prompt, pid):
        return '{"lesson": null}'

    snap = ls.TicketSnapshot(ticket_id=1, project_id=7, success=True, category="bug", title="t",
                             description="d", failure_reason="", solution="s")
    await ls.record(snap, sessionmaker=maker, ask=ask_lesson)
    await ls.search("pool timeout", 7, sessionmaker=maker)
    await ls.record(snap, sessionmaker=maker, ask=ask_none)
    async with maker() as db:
        rows = (await db.execute(select(Lesson))).scalars().all()
    assert [(r.status, r.hit_count) for r in rows] == [("archived", 1)]


# ── output ──────────────────────────────────────────────────────────────────────────────

def test_format_labels_outcome_and_tier():
    hits = [ls.LessonHit(id=1, tier="project", outcome="success", symptom="S1", cause="C1", fix="F1",
                         avoid=None, score=1.0),
            ls.LessonHit(id=2, tier="stack", outcome="failure", symptom="S2", cause=None, fix="F2",
                         avoid="A2", score=0.5)]
    text = ls.format_hits(hits)
    assert "[✅ worked · this project] symptom: S1" in text and "fix: F1" in text
    assert "[⚠️ failed · same stack] symptom: S2" in text and "tried: F2" in text and "avoid: A2" in text
    assert "cause: None" not in text


@pytest.mark.asyncio
async def test_similar_text_and_section(maker):
    assert "No similar lesson" in await ls.similar_text("pool timeout", 7, sessionmaker=maker)
    assert await ls.build_section("pool timeout", 7, sessionmaker=maker) == ""
    await add(maker, symptom="pool timeout", fix="raise pool size")
    text = await ls.similar_text("pool timeout", 7, sessionmaker=maker)
    assert "raise pool size" in text and "verify against the current code" in text
    section = await ls.build_section("pool timeout", 7, sessionmaker=maker)
    assert section.startswith("## 과거 티켓의 교훈") and "raise pool size" in section


@pytest.mark.asyncio
async def test_section_never_raises(maker):
    with patch.object(ls, "search", AsyncMock(side_effect=RuntimeError("db down"))):
        assert await ls.build_section("q", 7, sessionmaker=maker) == ""


@pytest.mark.asyncio
async def test_lesson_units_cover_served_lessons_only(maker):
    from app.services.semantic_search import unit_id
    await add(maker, symptom="S", cause="C")
    await add(maker, status="archived", symptom="gone")
    units = await ls.lesson_units(sessionmaker=maker)
    assert units == {unit_id("S\nC"): "S\nC"}


def test_read_switch():
    assert ls.read_enabled({}) is True and ls.read_enabled({"FACTORY_LESSONS_READ": "off"}) is False


# ── wiring ──────────────────────────────────────────────────────────────────────────────

def test_similar_cases_tool_serves_the_bound_projects_lessons(monkeypatch):
    from app.services import sdk_memory_tools as mt
    seen = {}

    async def fake_similar(query, project_id, *, top_k=3, sessionmaker=None):
        seen.update(query=query, project_id=project_id, top_k=top_k)
        return "LESSONS"

    monkeypatch.setattr(ls, "similar_text", fake_similar)
    tools = {t.name: t for t in mt.build_memory_tools(project_id=7)}
    out = asyncio.run(tools["similar_cases"].handler({"query": "pool timeout", "top_k": 99}))
    assert out["content"][0]["text"] == "LESSONS"
    assert seen == {"query": "pool timeout", "project_id": 7, "top_k": mt.MAX_TOP_K}
    # the model cannot pick the project: there is no such argument
    assert "project" not in str(tools["similar_cases"].input_schema)


def test_similar_cases_tool_answers_nothing_when_the_switch_is_off(monkeypatch):
    """The JSON cases it used to fall back to were retired — off means no past cases at all."""
    from app.services import sdk_memory_tools as mt
    monkeypatch.setenv("FACTORY_LESSONS_READ", "off")
    monkeypatch.setattr(ls, "similar_text", AsyncMock(side_effect=AssertionError("must not be called")))
    tools = {t.name: t for t in mt.build_memory_tools(project_id=7)}
    out = asyncio.run(tools["similar_cases"].handler({"query": "q"}))
    assert out["is_error"] is False and "turned off" in out["content"][0]["text"]


def test_sdk_phase_binds_the_tickets_project(monkeypatch):
    from app.services import sdk_memory_tools, sdk_phase
    monkeypatch.setattr(sdk_phase, "memory_tools_enabled", lambda *a, **k: True)
    seen = []
    monkeypatch.setattr(sdk_memory_tools, "build_memory_tools", lambda project_id=None: seen.append(project_id) or [])
    sdk_phase._memory_tools_and_prompt(42)
    assert seen == [42]
    src = open(sdk_phase.__file__, encoding="utf-8").read()
    assert '_memory_tools_and_prompt((metadata or {}).get("project_id"))' in src


@pytest.mark.asyncio
async def test_index_sync_hands_lessons_to_the_semantic_job(monkeypatch):
    from app.services import scheduler, semantic_search
    monkeypatch.setattr(ls, "lesson_units", AsyncMock(return_value={"u": "t"}))
    seen = []
    monkeypatch.setattr(semantic_search, "sync_all", lambda extra=None: seen.append(extra))
    await scheduler._semantic_index_sync()
    assert seen == [{semantic_search.LESSONS: {"u": "t"}}]
    monkeypatch.setenv("FACTORY_LESSONS_READ", "off")
    await scheduler._semantic_index_sync()
    assert seen[-1] == {}


def test_sync_all_syncs_extra_collections(monkeypatch):
    from app.services import semantic_search as ss
    monkeypatch.setattr(ss, "available", lambda: True)
    monkeypatch.setattr(ss, "drop_old_formats", lambda: [])
    monkeypatch.setattr(ss, "guide_units", lambda: {})
    synced = {}
    monkeypatch.setattr(ss, "sync", lambda name, units: synced.setdefault(name, units) and (0, 0) or (0, 0))
    ss.sync_all({ss.LESSONS: {"u": "t"}})
    assert synced[ss.LESSONS] == {"u": "t"}
    assert ss.LESSONS.startswith("lessons-")


@pytest.mark.asyncio
async def test_the_source_tickets_words_find_the_lesson(maker):
    """A new ticket shares words with the old ticket more than with the extracted lesson."""
    lid = await add(maker, symptom="500 on list endpoint", source_title="facility facets filter dropdown",
                    source_excerpt="prefecture facets do not load")
    assert [h.id for h in await ls.search("facets dropdown prefecture", 7, sessionmaker=maker)] == [lid]
    hit = (await ls.search("facets dropdown prefecture", 7, sessionmaker=maker))[0]
    assert "facets" not in ls.format_hits([hit])          # indexed, not shown


def test_lesson_text_puts_source_first():
    from types import SimpleNamespace
    l = SimpleNamespace(source_title="T", source_excerpt=None, symptom="S", cause=None, fix="F", avoid=None)
    assert ls.lesson_text(l) == "T\nS\nF"


def test_the_vector_half_is_restricted_to_the_candidates(monkeypatch):
    from app.services import semantic_search
    seen = {}

    def fake_hybrid(collection, query, bodies, bm25, min_similarity=0.5, restrict=False):
        seen.update(collection=collection, restrict=restrict, min_similarity=min_similarity)
        return None

    monkeypatch.setattr(semantic_search, "hybrid_rank", fake_hybrid)
    ls._rank("pool timeout", ["pool timeout"])
    assert seen == {"collection": semantic_search.LESSONS, "restrict": True,
                    "min_similarity": semantic_search.CASE_MIN_SIMILARITY}


@pytest.mark.asyncio
async def test_a_hit_does_not_touch_updated_at(maker):
    """updated_at means "content changed" — step 3 must not read every search as an edit."""
    import datetime as dt
    lid = await add(maker, symptom="pool timeout")
    old = dt.datetime(2026, 1, 1)
    async with maker() as db:
        (await db.get(Lesson, lid)).updated_at = old
        await db.commit()
    await ls.search("pool timeout", 7, sessionmaker=maker)
    lesson = await get(maker, lid)
    assert lesson.hit_count == 1 and lesson.updated_at == old


def test_every_caller_binds_the_tickets_project():
    """Review: the rule review and the constrained re-run passed no project — their memory tools
    then saw global lessons only. Source checks: these call sites have no cheap unit seam."""
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    pipe = (root / "app/services/post_commit_pipeline.py").read_text(encoding="utf-8")
    assert '"project_id": getattr(ticket, "project_id", None)}' in pipe[pipe.index("rule_review.review_ticket("):][:400]
    cs = (root / "app/services/claude_service.py").read_text(encoding="utf-8")
    i = cs.index('phase_name="execute_ticket_with_constraints"')
    assert '"project_id": ticket.project_id' in cs[i:i + 600]
    j = cs.index("=== 8.7 과거 유사 사례 주입")
    block = cs[j:j + 1600]
    assert "lesson_service.read_enabled()" in block and "lesson_service.build_section(" in block
    assert "project_id)" in block[block.index("lesson_service.build_section("):][:200]


def test_the_cli_injection_has_no_past_cases_when_the_switch_is_off():
    """JSON 사례 은퇴 — the CLI path's `else` (read off) injects nothing; it used to read the JSON cases.
    Source check: the 8.7 block sits inside the prompt assembly, which has no cheap unit seam."""
    import ast
    from pathlib import Path
    cs = (Path(__file__).resolve().parents[1] / "app/services/claude_service.py").read_text(encoding="utf-8")
    j = cs.index("=== 8.7 과거 유사 사례 주입")
    block = cs[j:j + 1600]
    branch = block[block.index("elif lesson_service.read_enabled():"):block.index("except Exception")]
    tail = branch[branch.index("else:") + len("else:"):]
    assert [ast.unparse(n) for n in ast.parse(tail.strip()).body] == ["ticket_knowledge_section = ''"]
    assert "ticket_knowledge_service" not in cs
