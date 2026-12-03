"""lesson_archive (lessons step 3b): idle project candidates are archived; the merge batch revives them.

SQLite with the lesson tables and `tickets`; the embedder and judge of the merge batch are fakes.
"""
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Lesson, LessonEvidence, LessonPairJudgment, Project
from app.models.ticket import Ticket, TicketCategory, TicketStatus
from app.services import lesson_archive as la
from app.services import lesson_merge as lm

NOW = datetime(2027, 6, 1, 12, 0, 0)
OLD = NOW - timedelta(days=200)


@pytest_asyncio.fixture
async def maker():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        for t in (Lesson.__table__, LessonEvidence.__table__, LessonPairJudgment.__table__, Ticket.__table__,
                  Project.__table__):
            await conn.run_sync(t.create)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


_tid = [5000]


async def lesson(m, symptom="S", *, project_id=7, scope="project", status="candidate", created=OLD,
                 last_hit=None, hits=0, evidence=1, **kw):
    async with m() as db:
        l = Lesson(scope=scope, project_id=project_id, stack="nextjs", status=status, outcome="success",
                   symptom=symptom, extractor_version=1, hit_count=hits, last_hit_at=last_hit,
                   created_at=created, updated_at=created, **kw)
        db.add(l)
        await db.flush()
        for _ in range(evidence):
            _tid[0] += 1
            db.add(LessonEvidence(lesson_id=l.id, ticket_id=_tid[0], project_id=project_id, success=1))
        await db.commit()
        return l.id


async def tickets(m, n, *, project_id=7, after=OLD, status=TicketStatus.COMPLETED):
    async with m() as db:
        for i in range(n):
            db.add(Ticket(title=f"t{i}", description="d", project_id=project_id, category=TicketCategory.BUG,
                          status=status, created_time=after + timedelta(minutes=i + 1)))
        await db.commit()


async def get(m, lid):
    async with m() as db:
        return await db.get(Lesson, lid)


# ── archive ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_idle_for_both_tickets_and_days_is_archived_not_deleted(maker):
    lid = await lesson(maker)
    await tickets(maker, la.IDLE_TICKETS)
    rep = await la.run(sessionmaker=maker, now=NOW)
    l = await get(maker, lid)
    assert rep.archived == 1 and rep.ids == [lid]
    assert l.status == "archived" and l.archive_reason == "unused" and l.merged_into is None
    assert l.updated_at == OLD                                  # content did not change


@pytest.mark.asyncio
async def test_one_ticket_short_keeps_it(maker):
    lid = await lesson(maker)
    await tickets(maker, la.IDLE_TICKETS - 1)
    assert (await la.run(sessionmaker=maker, now=NOW)).archived == 0
    assert (await get(maker, lid)).status == "candidate"


@pytest.mark.asyncio
async def test_a_burst_of_tickets_inside_the_day_window_keeps_it(maker):
    """An import or bulk re-run must not archive a project's memory in a day."""
    recent = NOW - timedelta(days=la.IDLE_DAYS - 1)
    lid = await lesson(maker, created=recent)
    await tickets(maker, la.IDLE_TICKETS * 3, after=recent)
    assert (await la.run(sessionmaker=maker, now=NOW)).archived == 0
    assert (await get(maker, lid)).status == "candidate"


@pytest.mark.asyncio
async def test_a_quiet_project_keeps_its_lessons_however_old(maker):
    lid = await lesson(maker, created=NOW - timedelta(days=3000))
    await tickets(maker, la.IDLE_TICKETS, project_id=8)           # another project's activity
    assert (await la.run(sessionmaker=maker, now=NOW)).archived == 0
    assert (await get(maker, lid)).status == "candidate"


@pytest.mark.asyncio
async def test_only_tickets_created_after_the_last_serve_count(maker):
    hit = OLD + timedelta(days=10)
    lid = await lesson(maker, last_hit=hit, hits=4)
    await tickets(maker, la.IDLE_TICKETS, after=OLD)              # these started before the serve…
    await tickets(maker, la.IDLE_TICKETS - 1, after=hit)          # …and these after: one short
    assert (await la.run(sessionmaker=maker, now=NOW)).archived == 0
    await tickets(maker, 1, after=hit + timedelta(days=1))
    assert (await la.run(sessionmaker=maker, now=NOW)).archived == 1
    assert (await get(maker, lid)).status == "archived"


@pytest.mark.asyncio
async def test_unfinished_tickets_are_not_activity(maker):
    await lesson(maker)
    await tickets(maker, la.IDLE_TICKETS, status=TicketStatus.REGISTERED)
    await tickets(maker, la.IDLE_TICKETS, status=TicketStatus.CANCELED)
    assert (await la.run(sessionmaker=maker, now=NOW)).archived == 0
    await tickets(maker, la.IDLE_TICKETS, status=TicketStatus.FAILED)
    assert (await la.run(sessionmaker=maker, now=NOW)).archived == 1


@pytest.mark.asyncio
async def test_active_stack_and_member_holding_lessons_are_kept(maker):
    active = await lesson(maker, "A", status="active", evidence=2)
    stack = await lesson(maker, "B", scope="stack")
    holder = await lesson(maker, "C")
    await lesson(maker, "D", status="archived", merged_into=holder, evidence=0)
    plain = await lesson(maker, "E")
    await tickets(maker, la.IDLE_TICKETS)
    rep = await la.run(sessionmaker=maker, now=NOW)
    assert rep.ids == [plain]
    assert rep.considered == 1 and rep.changed_under_us == 0     # excluded at the scan, not by luck
    assert [(await get(maker, i)).status for i in (active, stack, holder)] == ["active", "candidate", "candidate"]


@pytest.mark.asyncio
async def test_a_lesson_served_between_the_scan_and_the_write_stays(maker, monkeypatch):
    lid = await lesson(maker)
    await tickets(maker, la.IDLE_TICKETS)
    from app.services import lesson_service as ls
    real_lock = ls._lock

    def lock_after_a_serve():
        async def serve():
            async with maker() as db:
                await db.execute(update(Lesson).where(Lesson.id == lid)
                                 .values(hit_count=Lesson.hit_count + 1, last_hit_at=NOW))
                await db.commit()
        return _ServeThenLock(serve, real_lock())

    monkeypatch.setattr(ls, "_lock", lock_after_a_serve)
    rep = await la.run(sessionmaker=maker, now=NOW)
    assert rep.archived == 0 and rep.changed_under_us == 1
    assert (await get(maker, lid)).status == "candidate"


class _ServeThenLock:
    def __init__(self, serve, lock):
        self.serve, self.lock = serve, lock

    async def __aenter__(self):
        await self.serve()
        return await self.lock.__aenter__()

    async def __aexit__(self, *a):
        return await self.lock.__aexit__(*a)


@pytest.mark.asyncio
async def test_dry_run_writes_nothing(maker):
    lid = await lesson(maker)
    await tickets(maker, la.IDLE_TICKETS)
    rep = await la.run(sessionmaker=maker, now=NOW, dry_run=True)
    assert rep.ids == [lid] and (await get(maker, lid)).status == "candidate"


@pytest.mark.asyncio
async def test_an_archived_lesson_is_not_served(maker):
    from app.services import lesson_service as ls
    lid = await lesson(maker, "pool timeout on login")
    await tickets(maker, la.IDLE_TICKETS)
    assert [h.id for h in await ls.search("pool timeout login", 7, sessionmaker=maker, record_hits=False)] == [lid]
    await la.run(sessionmaker=maker, now=NOW)
    assert await ls.search("pool timeout login", 7, sessionmaker=maker, record_hits=False) == []


@pytest.mark.asyncio
async def test_the_nightly_job_respects_the_switch(monkeypatch):
    called = []

    async def fake_run(**kw):
        called.append(kw)
        return la.Report()
    monkeypatch.setattr(la, "run", fake_run)
    monkeypatch.setenv("FACTORY_LESSON_ARCHIVE", "off")
    await la.scheduled_archive()
    assert called == []
    monkeypatch.delenv("FACTORY_LESSON_ARCHIVE")
    await la.scheduled_archive()
    assert called == [{}]


# ── revival through the merge batch ─────────────────────────────────────────────────────

def _embed(angles):
    import math

    def embed(texts):
        return [[math.cos(math.radians(angles[t.split("\n")[0]])), math.sin(math.radians(angles[t.split("\n")[0]]))]
                for t in texts]
    return embed


def _judge(same):
    calls = []

    async def judge(a, b):
        calls.append(frozenset({a.symptom, b.symptom}))
        return (frozenset({a.symptom, b.symptom}) in same, "why")
    judge.calls = calls
    return judge


@pytest.mark.asyncio
async def test_a_live_lesson_judged_the_same_revives_the_dormant_one(maker):
    dormant = await lesson(maker, "D", status="archived", archive_reason="unused", evidence=2)
    live = await lesson(maker, "L")
    rep = await lm.run(sessionmaker=maker, judge=_judge({frozenset("DL")}), embed=_embed({"D": 0, "L": 5}))
    d, l = await get(maker, dormant), await get(maker, live)
    assert rep.revived == 1 and rep.merged == 1
    assert d.status == "active" and d.archive_reason is None          # 3 tickets now: recurring
    assert l.status == "archived" and l.merged_into == dormant and l.archive_reason is None
    async with maker() as db:
        n = len((await db.execute(select(LessonEvidence).where(LessonEvidence.lesson_id == dormant))).scalars().all())
    assert n == 3                                                      # its old tickets still count


@pytest.mark.asyncio
async def test_a_dormant_lesson_absorbed_by_a_live_one_is_merged_not_revived(maker):
    live = await lesson(maker, "L", evidence=2, status="active")
    dormant = await lesson(maker, "D", status="archived", archive_reason="unused")
    rep = await lm.run(sessionmaker=maker, judge=_judge({frozenset("DL")}), embed=_embed({"D": 0, "L": 5}))
    d = await get(maker, dormant)
    assert rep.revived == 0 and rep.merged == 1
    assert d.status == "archived" and d.merged_into == live and d.archive_reason is None


@pytest.mark.asyncio
async def test_two_dormant_lessons_are_never_paired(maker):
    await lesson(maker, "D1", status="archived", archive_reason="unused")
    await lesson(maker, "D2", status="archived", archive_reason="unused")
    j = _judge({frozenset({"D1", "D2"})})
    rep = await lm.run(sessionmaker=maker, judge=j, embed=_embed({"D1": 0, "D2": 1}))
    assert j.calls == [] and rep.pairs == 0 and rep.merged == 0


@pytest.mark.asyncio
async def test_other_archived_lessons_are_not_revivable(maker):
    """Merged-away, emptied (no evidence) or archived for another reason: not in the pool."""
    keep = await lesson(maker, "K", evidence=2, status="active")
    await lesson(maker, "M", status="archived", archive_reason="unused", merged_into=keep)
    await lesson(maker, "E", status="archived", archive_reason="unused", evidence=0)
    await lesson(maker, "X", status="archived")
    live = await lesson(maker, "L")
    j = _judge({frozenset(p) for p in ("ML", "EL", "XL")})
    rep = await lm.run(sessionmaker=maker, judge=j, embed=_embed({"K": 90, "M": 0, "E": 1, "X": 2, "L": 3}))
    assert rep.merged == 0 and rep.revived == 0
    assert (await get(maker, live)).status == "candidate"


@pytest.mark.asyncio
async def test_a_revived_lesson_can_absorb_another_dormant_one_the_same_night(maker):
    d1 = await lesson(maker, "D1", status="archived", archive_reason="unused", evidence=3)
    d2 = await lesson(maker, "D2", status="archived", archive_reason="unused")
    await lesson(maker, "L")
    same = {frozenset({"D1", "L"}), frozenset({"D1", "D2"}), frozenset({"D2", "L"})}
    rep = await lm.run(sessionmaker=maker, judge=_judge(same), embed=_embed({"D1": 0, "L": 2, "D2": 4}))
    assert rep.revived == 1 and rep.merged == 2
    assert (await get(maker, d1)).status == "active"
    assert (await get(maker, d2)).merged_into == d1


# ── review (3b): withdrawn / rewritten / raced ──────────────────────────────────────────

def _snap(tid):
    from app.services import lesson_service as ls
    return ls.TicketSnapshot(ticket_id=tid, project_id=7, success=True, category="bug", title="t",
                             description="d", failure_reason="", solution="s")


async def _only_ticket(m, lid):
    async with m() as db:
        return (await db.execute(select(LessonEvidence.ticket_id).where(LessonEvidence.lesson_id == lid))).scalar_one()


async def _answer(text):
    return text


@pytest.mark.asyncio
async def test_a_dormant_lesson_with_one_ticket_is_revived_and_recurs(maker):
    """The usual case: a dormant lesson has one ticket; tie on evidence → the older is kept."""
    d = await lesson(maker, "D", status="archived", archive_reason="unused")
    await lesson(maker, "L")
    rep = await lm.run(sessionmaker=maker, judge=_judge({frozenset("DL")}), embed=_embed({"D": 0, "L": 5}))
    assert rep.revived == 1 and (await get(maker, d)).status == "active"


@pytest.mark.asyncio
async def test_a_dormant_lesson_its_ticket_withdrew_during_the_run_is_not_revived(maker):
    """Review repro: its only ticket re-finished as "no lesson" while the pair was being judged."""
    from app.services import lesson_service as ls
    d = await lesson(maker, "D", status="archived", archive_reason="unused", hits=3)
    await lesson(maker, "L")
    tid = await _only_ticket(maker, d)

    async def judge(a, b):
        await ls.record(_snap(tid), sessionmaker=maker, ask=lambda p, pid: _answer('{"lesson": null}'))
        return (True, "same")
    rep = await lm.run(sessionmaker=maker, judge=judge, embed=_embed({"D": 0, "L": 5}))
    dd = await get(maker, d)
    assert rep.revived == 0 and rep.merged == 0
    assert dd.status == "archived" and dd.archive_reason is None      # no longer revivable


@pytest.mark.asyncio
async def test_a_dormant_lesson_losing_its_ticket_is_deleted_if_never_served(maker):
    from app.services import lesson_service as ls
    never = await lesson(maker, "N", status="archived", archive_reason="unused", hits=0)
    shown = await lesson(maker, "S", status="archived", archive_reason="unused", hits=2)
    for lid in (never, shown):
        await ls.record(_snap(await _only_ticket(maker, lid)), sessionmaker=maker,
                        ask=lambda p, pid: _answer('{"lesson": null}'))
    assert await get(maker, never) is None
    s = await get(maker, shown)
    assert s.status == "archived" and s.archive_reason is None


@pytest.mark.asyncio
async def test_a_rewrite_in_place_restarts_the_idle_clock(maker):
    """Review repro: rewritten today, archived tonight by its old created_at."""
    from app.services import lesson_service as ls
    lid = await lesson(maker, "S")
    await tickets(maker, la.IDLE_TICKETS)
    tid = await _only_ticket(maker, lid)
    ans = '{"lesson": {"symptom": "new", "cause": "c", "fix": "f", "avoid": "a"}}'
    assert await ls.record(_snap(tid), sessionmaker=maker, ask=lambda p, pid: _answer(ans)) == "updated"
    async with maker() as db:                       # the rewrite happened "now" in the test's clock
        await db.execute(update(Lesson).where(Lesson.id == lid).values(updated_at=NOW - timedelta(days=1)))
        await db.commit()
    assert (await la.run(sessionmaker=maker, now=NOW)).archived == 0


@pytest.mark.asyncio
async def test_two_dormant_lessons_never_merge_when_the_live_bridge_changes_under_us(maker):
    """Review repro: L bridged D1 and D2; L was rewritten while D1/D2 was judged, so the L merge is
    skipped at apply time — the D1/D2 merge must not then join (and revive) two dormant lessons."""
    d1 = await lesson(maker, "D1", status="archived", archive_reason="unused", evidence=3)
    d2 = await lesson(maker, "D2", status="archived", archive_reason="unused")
    l = await lesson(maker, "L")
    same = {frozenset({"D1", "L"}), frozenset({"D1", "D2"}), frozenset({"D2", "L"})}

    async def judge(a, b):
        if {a.symptom, b.symptom} == {"D1", "D2"}:
            async with maker() as db:
                await db.execute(update(Lesson).where(Lesson.id == l).values(cause="rewritten"))
                await db.commit()
        return (frozenset({a.symptom, b.symptom}) in same, "why")
    rep = await lm.run(sessionmaker=maker, judge=judge, embed=_embed({"D1": 0, "L": 2, "D2": 4}))
    assert rep.revived == 0 and rep.merged == 0
    assert (await get(maker, d1)).status == "archived" and (await get(maker, d2)).merged_into is None


@pytest.mark.asyncio
async def test_a_lesson_that_gained_members_since_the_scan_is_not_archived(maker, monkeypatch):
    lid = await lesson(maker)
    await tickets(maker, la.IDLE_TICKETS)
    from app.services import lesson_service as ls
    real_lock = ls._lock

    async def gain_member():
        async with maker() as db:
            db.add(Lesson(scope="project", project_id=7, stack="nextjs", status="archived", outcome="success",
                          symptom="M", extractor_version=1, hit_count=0, merged_into=lid))
            await db.commit()
    monkeypatch.setattr(ls, "_lock", lambda: _ServeThenLock(gain_member, real_lock()))
    rep = await la.run(sessionmaker=maker, now=NOW)
    assert rep.archived == 0 and rep.changed_under_us == 1
    assert (await get(maker, lid)).status == "candidate"


@pytest.mark.asyncio
async def test_note_relevance_records_what_would_be_injected(maker):
    from app.services import lesson_service as ls
    lid = await lesson(maker, "pool timeout on login")
    await ls.note_relevance("pool timeout login", 7, sessionmaker=maker)
    l = await get(maker, lid)
    assert l.last_hit_at is not None and l.updated_at == OLD


def test_the_sdk_path_records_relevance_without_injecting():
    """Source check: the 8.7 block of the prompt assembly has no cheap unit seam."""
    from pathlib import Path
    cs = (Path(__file__).resolve().parents[1] / "app/services/claude_service.py").read_text(encoding="utf-8")
    block = cs[cs.index("=== 8.7 과거 유사 사례 주입"):]
    sdk = block[block.index("if sdk_phase.memory_tools_enabled():"):block.index("elif lesson_service.read_enabled():")]
    assert 'ticket_knowledge_section = ""' in sdk and "lesson_service.note_relevance(" in sdk
    assert "project_id)" in sdk[sdk.index("note_relevance("):]


@pytest.mark.asyncio
async def test_relevance_moves_the_clock_but_not_the_shown_count(maker):
    """Review: hit_count means "shown to a model" (`_forget` deletes only never-shown lessons)."""
    from app.services import lesson_service as ls
    lid = await lesson(maker, "pool timeout on login")
    await ls.note_relevance("pool timeout login", 7, sessionmaker=maker)
    l = await get(maker, lid)
    assert l.hit_count == 0 and l.last_hit_at is not None


@pytest.mark.asyncio
async def test_note_relevance_never_raises(maker, monkeypatch):
    from app.services import lesson_service as ls

    async def boom(*a, **k):
        raise RuntimeError("index gone")
    monkeypatch.setattr(ls, "search", boom)
    await ls.note_relevance("q", 7, sessionmaker=maker)                  # must not raise


@pytest.mark.asyncio
async def test_a_lesson_found_relevant_between_the_scan_and_the_write_stays(maker, monkeypatch):
    lid = await lesson(maker)
    await tickets(maker, la.IDLE_TICKETS)
    from app.services import lesson_service as ls
    real_lock = ls._lock

    async def relevant():
        async with maker() as db:
            await db.execute(update(Lesson).where(Lesson.id == lid).values(last_hit_at=NOW))
            await db.commit()
    monkeypatch.setattr(ls, "_lock", lambda: _ServeThenLock(relevant, real_lock()))
    rep = await la.run(sessionmaker=maker, now=NOW)
    assert rep.archived == 0 and (await get(maker, lid)).status == "candidate"
