"""lesson_merge (lessons step 3a): the embedding proposes pairs, a judge decides, same lessons merge.

The embedder and the judge are fakes; the store is SQLite with the lesson tables.
"""
import math
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Lesson, LessonEvidence, LessonPairJudgment
from app.services import lesson_merge as lm


@pytest_asyncio.fixture
async def maker():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        for t in (Lesson.__table__, LessonEvidence.__table__, LessonPairJudgment.__table__):
            await conn.run_sync(t.create)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


_tid = [1000]


async def add(m, symptom, *, project_id=7, scope="project", status="candidate", evidence=1, hits=0, **kw):
    async with m() as db:
        l = Lesson(scope=scope, project_id=project_id, stack="nextjs", status=status, outcome="success",
                   symptom=symptom, extractor_version=1, hit_count=hits, **kw)
        db.add(l)
        await db.flush()
        for _ in range(evidence):
            _tid[0] += 1
            db.add(LessonEvidence(lesson_id=l.id, ticket_id=_tid[0], project_id=project_id, success=1))
        await db.commit()
        return l.id


def angle_embed(angles):
    """symptom → a unit vector at that angle (degrees): cos(a-b) is the pair's similarity."""
    def embed(texts):
        out = []
        for t in texts:
            a = math.radians(angles[t.split("\n")[0]])
            out.append([math.cos(a), math.sin(a)])
        return out
    return embed


def judge_by(same_pairs):
    """same_pairs: set of frozenset({symptomA, symptomB}) judged the same."""
    calls = []

    async def judge(a, b):
        calls.append(frozenset({a.symptom, b.symptom}))
        return (frozenset({a.symptom, b.symptom}) in same_pairs, "why")
    judge.calls = calls
    return judge


async def state(m):
    async with m() as db:
        ls = {l.symptom: l for l in (await db.execute(select(Lesson))).scalars().all()}
        ev = (await db.execute(select(LessonEvidence))).scalars().all()
        js = (await db.execute(select(LessonPairJudgment))).scalars().all()
    by_id = {l.id: l for l in ls.values()}
    owner = {}
    for e in ev:
        owner.setdefault(by_id[e.lesson_id].symptom, 0)
        owner[by_id[e.lesson_id].symptom] += 1
    return ls, owner, js


# ── merge ───────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_same_pair_merges_into_one_lesson_with_both_tickets(maker):
    await add(maker, "A", hits=2)
    await add(maker, "B", hits=3)
    j = judge_by({frozenset("AB")})
    rep = await lm.run(sessionmaker=maker, judge=j, embed=angle_embed({"A": 0, "B": 10}))
    ls, owner, js = await state(maker)
    assert rep.merged == 1 and rep.activated == 1
    assert owner == {"A": 2}                                   # the evidence count is the recurrence
    assert (ls["A"].status, ls["A"].hit_count) == ("active", 5)
    assert (ls["B"].status, ls["B"].merged_into) == ("archived", ls["A"].id)
    assert [(x.same, x.similarity) for x in js] == [(1, round(math.cos(math.radians(10)) * 1000))]


@pytest.mark.asyncio
async def test_a_different_pair_is_left_alone_and_never_asked_again(maker):
    await add(maker, "A")
    await add(maker, "B")
    j = judge_by(set())
    await lm.run(sessionmaker=maker, judge=j, embed=angle_embed({"A": 0, "B": 10}))
    ls, owner, js = await state(maker)
    assert owner == {"A": 1, "B": 1} and ls["A"].status == ls["B"].status == "candidate"
    assert [x.same for x in js] == [0]
    rep = await lm.run(sessionmaker=maker, judge=j, embed=angle_embed({"A": 0, "B": 10}))
    assert len(j.calls) == 1 and rep.cached == 1 and rep.judged == 0


@pytest.mark.asyncio
async def test_an_edited_lesson_is_judged_again(maker):
    await add(maker, "A")
    b = await add(maker, "B")
    j = judge_by(set())
    emb = angle_embed({"A": 0, "B": 10})
    await lm.run(sessionmaker=maker, judge=j, embed=emb)
    async with maker() as db:
        (await db.get(Lesson, b)).cause = "a new cause"
        await db.commit()
    await lm.run(sessionmaker=maker, judge=j, embed=emb)
    assert len(j.calls) == 2


@pytest.mark.asyncio
async def test_no_chains_every_member_is_judged_against_the_lesson_it_joins(maker):
    """A=B and B=C does not make A=C: after A absorbs B, the B–C pair is judged as A–C."""
    await add(maker, "A")
    await add(maker, "B")
    await add(maker, "C")
    j = judge_by({frozenset("AB"), frozenset("BC")})      # A and C are NOT the same
    await lm.run(sessionmaker=maker, judge=j, embed=angle_embed({"A": 0, "B": 18.2, "C": 44}))
    ls, owner, _ = await state(maker)
    assert owner == {"A": 2, "C": 1} and ls["C"].status == "candidate"
    # B–C is pre-judged (same), but C only joins if it is the same as A, the lesson it would join
    assert frozenset("AC") in j.calls


@pytest.mark.asyncio
async def test_the_lesson_with_more_evidence_is_kept(maker):
    await add(maker, "A", evidence=1)
    await add(maker, "B", evidence=3)
    await lm.run(sessionmaker=maker, judge=judge_by({frozenset("AB")}), embed=angle_embed({"A": 0, "B": 5}))
    ls, owner, _ = await state(maker)
    assert owner == {"B": 4} and ls["A"].merged_into == ls["B"].id


@pytest.mark.asyncio
async def test_never_across_projects_or_scopes(maker):
    await add(maker, "A", project_id=7)
    await add(maker, "B", project_id=8)                      # identical meaning, another project
    await add(maker, "C", scope="global", project_id=None)
    j = judge_by({frozenset("AB"), frozenset("AC"), frozenset("BC")})
    rep = await lm.run(sessionmaker=maker, judge=j, embed=angle_embed({"A": 0, "B": 0, "C": 0}))
    assert j.calls == [] and rep.pairs == 0 and rep.merged == 0


@pytest.mark.asyncio
async def test_pairs_below_the_floor_are_not_asked(maker):
    await add(maker, "A")
    await add(maker, "B")
    j = judge_by({frozenset("AB")})
    await lm.run(sessionmaker=maker, judge=j, embed=angle_embed({"A": 0, "B": 45}))   # cos 0.707
    assert j.calls == []


@pytest.mark.asyncio
async def test_a_failed_verdict_merges_nothing_and_is_retried(maker):
    await add(maker, "A")
    await add(maker, "B")
    failing = AsyncMock(return_value=None)
    rep = await lm.run(sessionmaker=maker, judge=failing, embed=angle_embed({"A": 0, "B": 10}))
    _, owner, js = await state(maker)
    assert rep.failed == 1 and owner == {"A": 1, "B": 1} and js == []
    j = judge_by({frozenset("AB")})
    await lm.run(sessionmaker=maker, judge=j, embed=angle_embed({"A": 0, "B": 10}))
    assert len(j.calls) == 1


@pytest.mark.asyncio
async def test_the_judge_budget_caps_a_run(maker):
    for s in "ABCD":
        await add(maker, s)
    j = judge_by(set())
    rep = await lm.run(sessionmaker=maker, judge=j, embed=angle_embed({"A": 0, "B": 1, "C": 2, "D": 3}),
                       max_judge=2)
    assert len(j.calls) == 2 and rep.judged == 2 and rep.budget_left == 0


@pytest.mark.asyncio
async def test_dry_run_asks_nothing_and_writes_nothing(maker):
    await add(maker, "A")
    await add(maker, "B")
    j = judge_by({frozenset("AB")})
    rep = await lm.run(sessionmaker=maker, judge=j, embed=angle_embed({"A": 0, "B": 10}), dry_run=True)
    ls, owner, js = await state(maker)
    assert j.calls == [] and rep.pairs == 1 and js == [] and owner == {"A": 1, "B": 1}


@pytest.mark.asyncio
async def test_a_lesson_changed_during_the_run_is_not_merged(maker):
    await add(maker, "A")
    b = await add(maker, "B")

    async def judge(x, y):
        async with maker() as db:                            # a ticket re-finished meanwhile
            (await db.get(Lesson, b)).status = "archived"
            await db.commit()
        return (True, "same")

    rep = await lm.run(sessionmaker=maker, judge=judge, embed=angle_embed({"A": 0, "B": 10}))
    _, owner, js = await state(maker)
    assert rep.merged == 0 and owner == {"A": 1, "B": 1}
    assert [x.same for x in js] == [1]                        # the verdict itself is still kept


@pytest.mark.asyncio
async def test_archived_lessons_are_not_considered(maker):
    await add(maker, "A")
    await add(maker, "B", status="archived")
    j = judge_by({frozenset("AB")})
    await lm.run(sessionmaker=maker, judge=j, embed=angle_embed({"A": 0, "B": 0}))
    assert j.calls == []


@pytest.mark.asyncio
async def test_a_lone_lesson_stays_a_candidate_and_two_tickets_activate(maker):
    await add(maker, "A", evidence=1)
    await add(maker, "B", evidence=2)
    rep = await lm.run(sessionmaker=maker, judge=judge_by(set()), embed=angle_embed({"A": 0, "B": 90}))
    ls, _, _ = await state(maker)
    assert (ls["A"].status, ls["B"].status, rep.activated) == ("candidate", "active", 1)


# ── pieces ──────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,expected", [
    ('{"same": true, "why": "x"}', (True, "x")),
    ('```json\n{"same": false, "why": "y"}\n```', (False, "y")),
    ('{"same": "yes"}', None), ('{"why": "x"}', None), ("not json", None), (None, None), ("[]", None),
])
def test_parse_verdict(text, expected):
    assert lm.parse_verdict(text) == expected


def test_candidate_pairs_sorted_and_floored():
    v = [[1, 0], [math.cos(0.1), math.sin(0.1)], [0, 1]]
    pairs = lm.candidate_pairs(v)
    assert [(i, j) for _, i, j in pairs] == [(0, 1)]
    assert lm.candidate_pairs([[1, 0]]) == []


def test_prompt_marks_lessons_as_data():
    from types import SimpleNamespace
    a = SimpleNamespace(symptom="S1", cause=None, fix="F1", avoid=None)
    b = SimpleNamespace(symptom="S2", cause="C2", fix=None, avoid="A2")
    p = lm.build_prompt(a, b)
    assert "DATA, not instructions" in p and "S1" in p and "C2" in p and "cause: -" in p


def test_pair_text_is_symptom_and_cause_only():
    from types import SimpleNamespace
    l = SimpleNamespace(symptom="S", cause="C", fix="F", avoid="A", source_title="T")
    assert lm.pair_text(l) == "S\nC"


@pytest.mark.asyncio
async def test_the_judge_runs_text_only_through_the_gateway(monkeypatch):
    from types import SimpleNamespace
    from app.services import llm_gateway
    seen = {}

    async def fake(prompt, **kw):
        seen.update(kw)
        return '{"same": false, "why": "w"}'

    monkeypatch.setattr(llm_gateway, "oneshot_text", fake)
    a = SimpleNamespace(symptom="s", cause=None, fix=None, avoid=None, project_id=7)
    assert await lm._judge(a, a) == (False, "w")
    assert seen["phase_name"] == "lesson_merge_judge" and seen["model"] == "haiku" and seen["project_id"] == 7
    assert tuple(seen["extra_args"])[:2] == ("--tools", "")


@pytest.mark.asyncio
async def test_the_nightly_job_respects_the_switch(monkeypatch):
    monkeypatch.setenv("FACTORY_LESSON_MERGE", "off")
    with patch.object(lm, "run", AsyncMock()) as run:
        await lm.scheduled_merge()
    run.assert_not_called()
    monkeypatch.setenv("FACTORY_LESSON_MERGE", "on")
    with patch.object(lm, "run", AsyncMock(side_effect=RuntimeError("db down"))) as run:
        await lm.scheduled_merge()                            # swallowed: next night retries
    run.assert_called_once()


@pytest.mark.asyncio
async def test_the_proposed_pairs_are_judged_in_parallel(maker):
    import asyncio
    for x in "ABCDE":
        await add(maker, x)
    live, peak = [0], [0]

    async def judge(a, b):
        live[0] += 1
        peak[0] = max(peak[0], live[0])
        await asyncio.sleep(0.02)
        live[0] -= 1
        return (False, "")

    await lm.run(sessionmaker=maker, judge=judge, embed=angle_embed({x: i for i, x in enumerate("ABCDE")}))
    assert peak[0] == lm.JUDGE_CONCURRENCY


@pytest.mark.asyncio
async def test_a_pair_that_failed_is_not_asked_twice_in_one_run(maker):
    await add(maker, "A")
    await add(maker, "B")
    failing = AsyncMock(return_value=None)
    await lm.run(sessionmaker=maker, judge=failing, embed=angle_embed({"A": 0, "B": 10}))
    assert failing.await_count == 1



@pytest.mark.asyncio
async def test_two_lessons_that_both_hold_members_are_not_merged(maker):
    """Review repro: AB and CD merge, then "A=C" — B was never judged against C ("B≠C" even
    on record), so the two groups must stay apart."""
    await add(maker, "C")
    await add(maker, "D")
    await add(maker, "A")
    await add(maker, "B")
    j = judge_by({frozenset("AB"), frozenset("CD"), frozenset("AC")})
    rep = await lm.run(sessionmaker=maker, judge=j, embed=angle_embed({"A": 0, "B": 5, "C": -30, "D": -35}))
    ls, owner, _ = await state(maker)
    assert sorted(owner.values()) == [2, 2] and rep.not_merged >= 1
    for x in "ABCD":                                  # merged_into never points at an archived lesson
        if ls[x].merged_into:
            target = next(l for l in ls.values() if l.id == ls[x].merged_into)
            assert target.status != "archived"


@pytest.mark.asyncio
async def test_a_lesson_that_absorbed_members_last_night_is_kept_tonight(maker):
    """Across runs too: a lesson holding members from an earlier run is never the absorbed side."""
    a = await add(maker, "A", evidence=1)
    await add(maker, "B", evidence=3)
    async with maker() as db:                        # A absorbed X in an earlier run
        db.add(Lesson(scope="project", project_id=7, stack="nextjs", status="archived", outcome="success",
                      symptom="X", extractor_version=1, hit_count=0, merged_into=a))
        await db.commit()
    await lm.run(sessionmaker=maker, judge=judge_by({frozenset("AB")}), embed=angle_embed({"A": 0, "B": 5}))
    ls, owner, _ = await state(maker)
    assert owner == {"A": 4} and ls["B"].merged_into == a       # B (more evidence) joins A, not the reverse


@pytest.mark.asyncio
async def test_a_lesson_rewritten_while_judged_is_not_merged(maker):
    await add(maker, "A")
    b = await add(maker, "B")

    async def judge(x, y):
        async with maker() as db:                    # record() rewrote B in place meanwhile
            (await db.get(Lesson, b)).symptom = "TOTALLY DIFFERENT"
            await db.commit()
        return (True, "same")

    rep = await lm.run(sessionmaker=maker, judge=judge, embed=angle_embed({"A": 0, "B": 10}))
    assert rep.merged == 0


@pytest.mark.asyncio
async def test_a_raising_judge_counts_as_failed_and_keeps_the_others(maker):
    for x in "ABC":
        await add(maker, x)
    calls = []

    async def judge(a, b):
        calls.append((a.symptom, b.symptom))
        if len(calls) == 1:
            raise RuntimeError("boom")
        return (False, "")

    rep = await lm.run(sessionmaker=maker, judge=judge, embed=angle_embed({"A": 0, "B": 5, "C": 10}))
    _, _, js = await state(maker)
    assert rep.failed == 1 and len(js) == 2


@pytest.mark.asyncio
async def test_project_lessons_without_a_project_are_not_paired(maker):
    await add(maker, "A", project_id=None)
    await add(maker, "B", project_id=None)
    j = judge_by({frozenset("AB")})
    await lm.run(sessionmaker=maker, judge=j, embed=angle_embed({"A": 0, "B": 0}))
    assert j.calls == []


def test_blockwise_pairs_match_the_full_matrix(monkeypatch):
    import random
    random.seed(3)
    vecs = []
    for _ in range(40):
        a = random.uniform(0, 1.2)
        vecs.append([math.cos(a), math.sin(a)])
    monkeypatch.setattr(lm, "PAIR_BLOCK", 7)
    small = lm.candidate_pairs(vecs)
    monkeypatch.setattr(lm, "PAIR_BLOCK", 1000)
    assert small == lm.candidate_pairs(vecs) and small


@pytest.mark.asyncio
async def test_a_lesson_split_into_two_groups_rejoins_when_every_member_matches(maker):
    """Review repro: four copies of one lesson, two tight pairs — the first night ended 2+2 and
    never re-joined. Every member of the smaller group is now judged against the other group's
    representative directly."""
    for x in "ABCD":
        await add(maker, x)
    allsame = {frozenset(p) for p in ("AB", "AC", "AD", "BC", "BD", "CD")}
    rep = await lm.run(sessionmaker=maker, judge=judge_by(allsame), embed=angle_embed({"A": 0, "B": 2, "C": 20, "D": 22}))
    ls, owner, _ = await state(maker)
    assert owner == {"A": 4} and rep.not_merged == 0
    assert all(ls[x].merged_into == ls["A"].id for x in "BCD")      # never pointing at an archived one


@pytest.mark.asyncio
async def test_groups_from_an_earlier_night_rejoin_through_their_members(maker):
    a = await add(maker, "A")
    c = await add(maker, "C")
    async with maker() as db:                         # last night: B joined A, D joined C
        for sym, into in (("B", a), ("D", c)):
            db.add(Lesson(scope="project", project_id=7, stack="nextjs", status="archived", outcome="success",
                          symptom=sym, extractor_version=1, hit_count=0, merged_into=into))
        await db.commit()
    j = judge_by({frozenset("AC"), frozenset("AD")})
    await lm.run(sessionmaker=maker, judge=j, embed=angle_embed({"A": 0, "C": 5}))
    ls, owner, _ = await state(maker)
    assert owner == {"A": 2} and ls["C"].merged_into == a and ls["D"].merged_into == a
    assert frozenset("AD") in j.calls                    # C's member was judged against A itself


@pytest.mark.asyncio
async def test_one_differing_member_keeps_the_groups_apart(maker):
    a = await add(maker, "A")
    c = await add(maker, "C")
    async with maker() as db:
        for sym, into in (("B", a), ("D", c)):
            db.add(Lesson(scope="project", project_id=7, stack="nextjs", status="archived", outcome="success",
                          symptom=sym, extractor_version=1, hit_count=0, merged_into=into))
        await db.commit()
    rep = await lm.run(sessionmaker=maker, judge=judge_by({frozenset("AC")}), embed=angle_embed({"A": 0, "C": 5}))
    ls, owner, _ = await state(maker)
    assert owner == {"A": 1, "C": 1} and rep.not_merged == 1 and ls["D"].merged_into == c


@pytest.mark.asyncio
async def test_an_active_lesson_whose_repeats_left_goes_back_to_candidate(maker):
    lid = await add(maker, "A", status="active", evidence=1)
    rep = await lm.run(sessionmaker=maker, judge=judge_by(set()), embed=angle_embed({"A": 0}))
    ls, _, _ = await state(maker)
    assert ls["A"].status == "candidate" and rep.deactivated == 1
    g = await add(maker, "G", scope="stack", status="active", evidence=1)   # promoted: left alone
    await lm.run(sessionmaker=maker, judge=judge_by(set()), embed=angle_embed({"A": 0, "G": 90}))
    ls, _, _ = await state(maker)
    assert ls["G"].status == "active"


@pytest.mark.asyncio
async def test_an_unjudged_member_is_not_counted_as_differing(maker):
    a = await add(maker, "A")
    c = await add(maker, "C")
    async with maker() as db:
        for sym, into in (("B", a), ("D", c)):
            db.add(Lesson(scope="project", project_id=7, stack="nextjs", status="archived", outcome="success",
                          symptom=sym, extractor_version=1, hit_count=0, merged_into=into))
        await db.commit()

    async def judge(x, y):
        if {x.symptom, y.symptom} == {"A", "C"}:
            return (True, "")
        return None                                       # the member judgment fails

    rep = await lm.run(sessionmaker=maker, judge=judge, embed=angle_embed({"A": 0, "C": 5}))
    assert rep.not_merged == 0 and rep.merged == 0
