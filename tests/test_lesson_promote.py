"""lesson_promote (lessons step 3c): cross-project repeats are PROPOSED as stack lessons in a PR; the
promotion file, once merged, is mirrored into `lessons` by `sync`.

SQLite with the lesson tables and `projects`; the embedder, judge, writer and gh are fakes.
"""
import json
import math

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Lesson, LessonEvidence, LessonPairJudgment, Project
from app.models.project import ProjectType
from app.services import lesson_merge as lm
from app.services import lesson_promote as lp
from app.services import lesson_service


@pytest_asyncio.fixture
async def maker():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        for t in (Lesson.__table__, LessonEvidence.__table__, LessonPairJudgment.__table__, Project.__table__):
            await conn.run_sync(t.create)
    m = async_sessionmaker(engine, expire_on_commit=False)
    async with m() as db:
        db.add_all([
            Project(id=7, name="wedding-planner", project_type=ProjectType.web, repository_url="x/wedding-planner", stack="nextjs"),
            Project(id=8, name="memo-app", project_type=ProjectType.web, repository_url="x/memo-app.git", stack="nextjs"),
            Project(id=9, name="shop", project_type=ProjectType.web, repository_url="x/shop", stack="nextjs"),
            Project(id=10, name="ledger", project_type=ProjectType.api, repository_url="x/ledger", stack="py_api"),
            Project(id=11, name="legacy-a", project_type=ProjectType.api, repository_url="x/la", stack=None),
            Project(id=12, name="legacy-b", project_type=ProjectType.api, repository_url="x/lb", stack=None),
        ])
        await db.commit()
    yield m
    await engine.dispose()


_tid = [9000]


async def add(m, symptom, *, project_id=7, stack="nextjs", scope="project", status="candidate", evidence=1, **kw):
    async with m() as db:
        l = Lesson(scope=scope, project_id=project_id, stack=stack, status=status, outcome="success",
                   symptom=symptom, extractor_version=1, hit_count=0, **kw)
        db.add(l)
        await db.flush()
        for _ in range(evidence):
            _tid[0] += 1
            db.add(LessonEvidence(lesson_id=l.id, ticket_id=_tid[0], project_id=project_id, success=1))
        await db.commit()
        return l.id


async def get(m, lid):
    async with m() as db:
        return await db.get(Lesson, lid)


def angle_embed(angles):
    def embed(texts):
        out = []
        for t in texts:
            a = math.radians(angles[t.split("\n")[0]])
            out.append([math.cos(a), math.sin(a)])
        return out
    return embed


def judge_by(same_pairs):
    calls = []

    async def judge(a, b):
        calls.append(frozenset({a.symptom, b.symptom}))
        return (frozenset({a.symptom, b.symptom}) in same_pairs, "same cause")
    judge.calls = calls
    return judge


def writer(answer=None):
    prompts = []

    async def write(prompt):
        prompts.append(prompt)
        return answer if answer is not None else json.dumps({"lesson": {
            "symptom": "tsconfig jsx warning on build", "cause": "jsx is preserve", "fix": "set jsx",
            "avoid": "do not edit tsconfig by hand"}})
    write.prompts = prompts
    return write


def entry(key="nextjs-k", stack="nextjs", sources=(), **kw):
    return dict(dict(key=key, stack=stack, outcome="success", symptom="stack S", cause="C", fix="F", avoid=None,
                     sources=list(sources)), **kw)


def file_of(*entries):
    return json.dumps({"version": 1, "lessons": list(entries)})


async def promote(m, angles, same, *, text=None, refused=None, write=None, dry_run=True, **kw):
    return await lp.run(cfg=lp.PromoteConfig(enabled=True, repo="", base="main"), dry_run=dry_run, sessionmaker=m,
                        judge=judge_by(same) if not callable(same) else same, write=write or writer(),
                        embed=angle_embed(angles), current_text=text if text is not None else lp.empty_file(),
                        refused=refused or set(), **kw)


# ── the file ─────────────────────────────────────────────────────────────────────────────

def test_the_checked_in_file_is_valid_and_empty():
    assert lp.load_file(lp.PROMOTED_PATH.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("bad", [
    {"version": 2, "lessons": []},
    {"version": 1},
    {"version": 1, "lessons": [entry(key="Bad Key")]},
    {"version": 1, "lessons": [entry(), entry()]},                       # duplicate key
    {"version": 1, "lessons": [entry(stack="api")]},                     # the legacy catch-all
    {"version": 1, "lessons": [entry(stack="rails")]},
    {"version": 1, "lessons": [entry(symptom="  ")]},
    {"version": 1, "lessons": [entry(outcome="maybe")]},
    {"version": 1, "lessons": [entry(cause=3)]},
    {"version": 1, "lessons": [entry(sources=[{"id": "1", "fp": "0" * 16}])]},
    {"version": 1, "lessons": [entry(sources=[{"id": 1, "fp": "xyz"}])]},
    {"version": 1, "lessons": [entry(sources=[{"id": i, "fp": "0" * 16} for i in range(lp.MAX_SOURCES + 1)])]},
])
def test_a_bad_file_is_rejected_whole(bad):
    with pytest.raises(ValueError):
        lp.load_file(json.dumps(bad))


def test_loaded_fields_are_capped():
    got = lp.load_file(file_of(entry(symptom="x" * 5000)))
    assert lesson_service.OUTPUT_FIELD_MAX <= len(got[0]["symptom"]) < lesson_service.OUTPUT_FIELD_MAX + 20


# ── sync: file → lessons ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_an_entry_becomes_an_active_stack_lesson_and_its_sources_are_archived(maker):
    a = await add(maker, "A", project_id=7)
    b = await add(maker, "B", project_id=8)
    sa, sb = await get(maker, a), await get(maker, b)
    text = file_of(entry(sources=[{"id": a, "fp": lp.source_fp(sa)}, {"id": b, "fp": lp.source_fp(sb)}]))
    rep = await lp.sync(sessionmaker=maker, text=text)
    assert (rep.added, rep.sources_archived) == (1, 2)
    async with maker() as db:
        row = (await db.execute(select(Lesson).where(Lesson.promotion_key == "nextjs-k"))).scalar_one()
    assert (row.scope, row.status, row.stack, row.project_id, row.symptom) == ("stack", "active", "nextjs", None, "stack S")
    for lid in (a, b):
        src = await get(maker, lid)
        assert (src.status, src.archive_reason, src.merged_into) == ("archived", "promoted", row.id)
    again = await lp.sync(sessionmaker=maker, text=text)                 # idempotent
    assert (again.added, again.updated, again.sources_archived, again.sources_unmatched) == (0, 0, 0, 0)


@pytest.mark.asyncio
async def test_a_source_from_another_database_or_edited_since_is_left_alone(maker):
    a = await add(maker, "A", project_id=7)
    rep = await lp.sync(sessionmaker=maker, text=file_of(entry(sources=[{"id": a, "fp": "0" * 16},
                                                                        {"id": 999, "fp": "1" * 16}])))
    assert (rep.added, rep.sources_archived, rep.sources_unmatched) == (1, 0, 2)
    assert (await get(maker, a)).status == "candidate"


@pytest.mark.asyncio
async def test_a_source_already_merged_elsewhere_is_not_taken(maker):
    a = await add(maker, "A", status="archived", merged_into=12345)
    src = await get(maker, a)
    rep = await lp.sync(sessionmaker=maker, text=file_of(entry(sources=[{"id": a, "fp": lp.source_fp(src)}])))
    assert rep.sources_unmatched == 1
    assert (await get(maker, a)).merged_into == 12345


@pytest.mark.asyncio
async def test_an_edited_entry_updates_the_row_in_place(maker):
    await lp.sync(sessionmaker=maker, text=file_of(entry()))
    rep = await lp.sync(sessionmaker=maker, text=file_of(entry(fix="F2")))
    async with maker() as db:
        rows = (await db.execute(select(Lesson).where(Lesson.promotion_key.is_not(None)))).scalars().all()
    assert rep.updated == 1 and len(rows) == 1 and rows[0].fix == "F2"


@pytest.mark.asyncio
async def test_a_withdrawn_entry_is_archived_and_its_sources_come_back(maker):
    a = await add(maker, "A", project_id=7, evidence=2, status="active")
    b = await add(maker, "B", project_id=8, evidence=1)
    c = await add(maker, "C", project_id=9, evidence=1)
    srcs = [{"id": i, "fp": lp.source_fp(await get(maker, i))} for i in (a, b, c)]
    await lp.sync(sessionmaker=maker, text=file_of(entry(sources=srcs)))
    async with maker() as db:                               # c's only ticket re-finished elsewhere meanwhile
        ev = (await db.execute(select(LessonEvidence).where(LessonEvidence.lesson_id == c))).scalar_one()
        await lesson_service._forget(db, ev)
        await db.commit()
    rep = await lp.sync(sessionmaker=maker, text=lp.empty_file())
    assert (rep.withdrawn, rep.sources_revived) == (1, 2)
    async with maker() as db:
        row = (await db.execute(select(Lesson).where(Lesson.promotion_key == "nextjs-k"))).scalar_one()
    assert (row.status, row.archive_reason) == ("archived", "withdrawn")
    la_, lb, lc = await get(maker, a), await get(maker, b), await get(maker, c)
    assert (la_.status, la_.merged_into, la_.archive_reason) == ("active", None, None)       # 2 tickets
    assert (lb.status, lb.merged_into) == ("candidate", None)
    assert (lc.status, lc.merged_into, lc.archive_reason) == ("archived", None, None)         # no ticket left
    back = await lp.sync(sessionmaker=maker, text=file_of(entry(sources=srcs)))
    assert back.restored == 1 and back.withdrawn == 0


@pytest.mark.asyncio
async def test_an_invalid_file_writes_nothing(maker):
    await lp.sync(sessionmaker=maker, text=file_of(entry()))
    with pytest.raises(ValueError):
        await lp.sync(sessionmaker=maker, text='{"version": 1, "lessons": [{"key": "x"}]}')
    async with maker() as db:
        row = (await db.execute(select(Lesson).where(Lesson.promotion_key == "nextjs-k"))).scalar_one()
    assert row.status == "active"                           # not withdrawn by a broken file


@pytest.mark.asyncio
async def test_the_startup_hook_never_raises(monkeypatch, tmp_path):
    bad = tmp_path / "stack_lessons.json"
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(lp, "PROMOTED_PATH", bad)
    await lp.sync_on_startup()


# ── a promoted lesson is served to every project of its stack, and nothing else touches it ──

@pytest.mark.asyncio
async def test_the_stack_lesson_is_served_to_the_stack_not_to_another(maker, monkeypatch):
    monkeypatch.setattr(lesson_service, "_rank", lambda q, texts: [(1.0, i) for i in range(len(texts))])
    await lp.sync(sessionmaker=maker, text=file_of(entry()))
    shop = await lesson_service.search("q", 9, sessionmaker=maker, record_hits=False)
    ledger = await lesson_service.search("q", 10, sessionmaker=maker, record_hits=False)
    assert [h.tier for h in shop] == ["stack"] and ledger == []


@pytest.mark.asyncio
async def test_the_merge_batch_never_touches_a_promoted_lesson(maker):
    await lp.sync(sessionmaker=maker, text=file_of(entry(key="nextjs-a", symptom="S1"), entry(key="nextjs-b", symptom="S2")))
    judge = judge_by({frozenset({"S1", "S2"})})
    rep = await lm.run(sessionmaker=maker, judge=judge, embed=angle_embed({"S1": 0, "S2": 1}))
    assert rep.lessons == 0 and judge.calls == []


# ── the batch: proposals ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_lesson_repeated_in_two_projects_is_proposed(maker):
    a = await add(maker, "A", project_id=7, evidence=2, status="active")
    b = await add(maker, "B", project_id=8)
    w = writer()
    rep = await promote(maker, {"A": 0, "B": 5}, {frozenset({"A", "B"})}, write=w)
    assert rep.decision == "update" and rep.proposals == 1 and rep.written == 1
    got = lp.load_file(rep.new_file)
    assert len(got) == 1 and got[0]["stack"] == "nextjs" and got[0]["projects"] == 2 and got[0]["evidence"] == 3
    assert [s["id"] for s in got[0]["sources"]] == [a, b]
    assert "Lesson 1" in w.prompts[0] and "2 different projects" in w.prompts[0]
    fps = {lp.source_fp(await get(maker, a)), lp.source_fp(await get(maker, b))}
    assert lp.marker_fps(rep.pr_body) == fps
    assert "wedding-planner" in rep.pr_body                  # the reviewer sees where it came from
    async with maker() as db:                                # a dry run caches no verdict
        assert (await db.execute(select(LessonPairJudgment))).scalars().all() == []


@pytest.mark.asyncio
async def test_a_real_run_caches_verdicts_and_opens_the_pr(maker, monkeypatch):
    await add(maker, "A", project_id=7)
    await add(maker, "B", project_id=8)
    sent = {}

    async def fake_publish(clone, new_text, body, cfg):
        sent.update(text=new_text, body=body)
        return "https://example/pr/1"
    monkeypatch.setattr(lp, "publish", fake_publish)
    rep = await promote(maker, {"A": 0, "B": 5}, {frozenset({"A", "B"})}, dry_run=False)
    assert rep.pr_url == "https://example/pr/1" and len(lp.load_file(sent["text"])) == 1
    async with maker() as db:
        assert len((await db.execute(select(LessonPairJudgment))).scalars().all()) == 1
    # the source lessons are not touched until the PR is merged and synced
    async with maker() as db:
        assert {l.status for l in (await db.execute(select(Lesson))).scalars().all()} == {"candidate"}


@pytest.mark.asyncio
async def test_repeats_inside_one_project_are_the_merge_batchs_job(maker):
    await add(maker, "A", project_id=7)
    await add(maker, "B", project_id=7)
    await add(maker, "Z", project_id=8)
    judge = judge_by({frozenset({"A", "B"})})
    rep = await promote(maker, {"A": 0, "B": 5, "Z": 90}, judge)
    assert rep.pairs == 0 and judge.calls == [] and rep.proposals == 0


@pytest.mark.asyncio
async def test_a_judged_different_pair_is_not_proposed(maker):
    await add(maker, "A", project_id=7)
    await add(maker, "B", project_id=8)
    rep = await promote(maker, {"A": 0, "B": 5}, set())
    assert rep.judged == 1 and rep.proposals == 0 and rep.decision == "no_changes"


@pytest.mark.asyncio
async def test_no_chains_every_source_was_judged_the_same_as_the_seed(maker):
    a = await add(maker, "A", project_id=7, evidence=3)
    b = await add(maker, "B", project_id=8)
    await add(maker, "C", project_id=9)
    rep = await promote(maker, {"A": 0, "B": 10, "C": 20}, {frozenset({"A", "B"}), frozenset({"B", "C"})})
    got = lp.load_file(rep.new_file)
    assert [s["id"] for s in got[0]["sources"]] == [a, b]    # C matched B only, never A


@pytest.mark.asyncio
async def test_already_promoted_and_refused_sources_are_not_proposed_again(maker):
    a = await add(maker, "A", project_id=7)
    b = await add(maker, "B", project_id=8)
    c = await add(maker, "C", project_id=9)
    fa, fb = lp.source_fp(await get(maker, a)), lp.source_fp(await get(maker, b))
    same = {frozenset({"A", "B"}), frozenset({"A", "C"}), frozenset({"B", "C"})}
    angles = {"A": 0, "B": 5, "C": 10}
    rep = await promote(maker, angles, same, text=file_of(entry(sources=[{"id": a, "fp": fa}])), refused={fb})
    assert rep.proposals == 0                                # left: C alone
    rep = await promote(maker, angles, same, refused={fb})
    assert {s["id"] for s in lp.load_file(rep.new_file)[0]["sources"]} == {a, c}


@pytest.mark.asyncio
async def test_a_lesson_covered_by_a_promoted_one_is_not_proposed(maker):
    await lp.sync(sessionmaker=maker, text=file_of(entry(symptom="P")))
    await add(maker, "A", project_id=7)
    await add(maker, "B", project_id=8)
    rep = await promote(maker, {"P": 0, "A": 3, "B": 6},
                        {frozenset({"P", "A"}), frozenset({"P", "B"}), frozenset({"A", "B"})})
    assert rep.covered == 2 and rep.proposals == 0


@pytest.mark.asyncio
async def test_the_legacy_api_stack_and_unstacked_lessons_are_never_promoted(maker):
    await add(maker, "A", project_id=11, stack="api")
    await add(maker, "B", project_id=12, stack="api")
    await add(maker, "C", project_id=7, stack=None)
    await add(maker, "D", project_id=8, stack=None)
    judge = judge_by({frozenset({"A", "B"}), frozenset({"C", "D"})})
    rep = await promote(maker, {"A": 0, "B": 1, "C": 2, "D": 3}, judge)
    assert rep.stacks == 0 and judge.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, why", [
    ('{"lesson": null}', "not a rule of the stack"),
    ("not json", "out of shape"),
    (json.dumps({"lesson": {"symptom": "In memo-app the list breaks", "cause": "c", "fix": "f", "avoid": ""}}),
     "names a source project"),
    (json.dumps({"lesson": {"symptom": "s", "cause": "see #4521", "fix": "f", "avoid": ""}}), "ticket number"),
])
async def test_the_writer_and_the_guards_can_drop_a_proposal(maker, answer, why):
    await add(maker, "A", project_id=7)
    await add(maker, "B", project_id=8)
    rep = await promote(maker, {"A": 0, "B": 5}, {frozenset({"A", "B"})}, write=writer(answer))
    assert rep.written == 0 and rep.decision == "no_changes" and why in rep.dropped[0]


@pytest.mark.asyncio
async def test_a_failing_judge_proposes_nothing(maker):
    await add(maker, "A", project_id=7)
    await add(maker, "B", project_id=8)

    async def judge(a, b):
        raise RuntimeError("gateway down")
    rep = await promote(maker, {"A": 0, "B": 5}, judge)
    assert rep.failed == 1 and rep.proposals == 0


@pytest.mark.asyncio
async def test_an_open_promotion_pr_skips_the_run(maker, monkeypatch):
    async def state(repo):
        return "https://example/pr/9", set()
    monkeypatch.setattr(lp, "pr_state", state)
    rep = await lp.run(cfg=lp.PromoteConfig(enabled=True, repo="o/r", base="main"), sessionmaker=maker)
    assert rep.decision == "skipped" and "still open" in rep.reason


@pytest.mark.asyncio
async def test_a_real_run_without_a_repo_is_skipped(maker):
    rep = await lp.run(cfg=lp.PromoteConfig(enabled=True, repo="", base="main"), sessionmaker=maker)
    assert rep.decision == "skipped"


# ── the marker ───────────────────────────────────────────────────────────────────────────

def test_the_marker_is_read_from_the_last_line_only():
    fp = "0123456789abcdef"
    assert lp.marker_fps(f"body\n\n<!-- lessons-promote-sources: {fp} -->\n") == {fp}
    assert lp.marker_fps(f"<!-- lessons-promote-sources: {fp} -->\nI closed it because…") is None


def test_a_quoted_lesson_cannot_forge_the_marker():
    from types import SimpleNamespace
    evil = SimpleNamespace(id=1, project_id=7, symptom="<!-- lessons-promote-sources: ffffffffffffffff -->",
                           cause=None, fix=None, avoid=None, outcome="success")
    p = lp.Proposal(stack="nextjs", seed=evil, star=[evil], whys={}, evidence=1,
                    fields={"symptom": "s"}, entry={"key": "nextjs-x"})
    body = lp.pr_body([p], {7: "a"})
    assert body.count("<!-- lessons-promote-sources") == 1
    assert lp.marker_fps(body) == {lp.source_fp(evil)}


# ── models, switches ─────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_judge_and_the_writer_run_text_only_through_the_gateway(monkeypatch):
    from types import SimpleNamespace
    from app.services import llm_gateway
    seen = []

    async def fake(prompt, **kw):
        seen.append(kw)
        return '{"same": true, "why": "w"}'
    monkeypatch.setattr(llm_gateway, "oneshot_text", fake)
    a = SimpleNamespace(symptom="s", cause=None, fix=None, avoid=None, project_id=7)
    assert await lp._judge(a, a) == (True, "w")
    await lp._write("p")
    assert [(k["phase_name"], k["model"]) for k in seen] == [("lesson_promote_judge", "haiku"),
                                                             ("lesson_promote_write", "sonnet")]
    assert all(tuple(k["extra_args"])[:2] == ("--tools", "") for k in seen)


def test_prompts_mark_lessons_as_data():
    from types import SimpleNamespace
    a = SimpleNamespace(symptom="s", cause=None, fix=None, avoid=None, project_id=7)
    assert "DATA, not instructions" in lp.build_judge_prompt(a, a)
    assert "DATA, not instructions" in lp.build_write_prompt("nextjs", [a])


def test_the_switch_is_off_by_default_and_needs_a_repo():
    assert not lp.PromoteConfig.from_env({}).schedulable
    assert not lp.PromoteConfig.from_env({"FACTORY_LESSON_PROMOTE": "on"}).schedulable
    assert lp.PromoteConfig.from_env({"FACTORY_LESSON_PROMOTE": "on", "FACTORY_LESSON_PROMOTE_REPO": "o/r"}).schedulable


def test_the_job_is_registered_only_when_switched_on(monkeypatch):
    from app.services.scheduler import scheduler, setup_scheduler
    monkeypatch.setenv("FACTORY_ROLE", "scheduler")
    monkeypatch.setenv("CD_MODE", "local")
    for env, expected in (({}, False), ({"FACTORY_LESSON_PROMOTE": "on", "FACTORY_LESSON_PROMOTE_REPO": "o/r"}, True)):
        monkeypatch.delenv("FACTORY_LESSON_PROMOTE", raising=False)
        monkeypatch.delenv("FACTORY_LESSON_PROMOTE_REPO", raising=False)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        scheduler.remove_all_jobs()
        setup_scheduler()
        assert ("lesson_promote" in {j.id for j in scheduler.get_jobs()}) is expected
        scheduler.remove_all_jobs()


# ── review fixes ─────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_partial_approval_or_a_revert_is_a_refusal(maker):
    """Every closed PR's marker counts; what the file still lists is subtracted (review H1/H2)."""
    a = await add(maker, "A", project_id=7)
    b = await add(maker, "B", project_id=8)
    c = await add(maker, "C", project_id=9)
    d = await add(maker, "D", project_id=7)
    fps = {i: lp.source_fp(await get(maker, i)) for i in (a, b, c, d)}
    angles = {"A": 0, "B": 5, "C": 60, "D": 65}
    same = {frozenset({"A", "B"}), frozenset({"C", "D"})}
    # one PR proposed both stars; the reviewer kept A+B and deleted C+D before merging
    kept = file_of(entry(sources=[{"id": a, "fp": fps[a]}, {"id": b, "fp": fps[b]}]))
    rep = await promote(maker, angles, same, text=kept, refused=set(fps.values()))
    assert rep.proposals == 0
    # the whole PR reverted later: nothing listed, everything it proposed is refused
    rep = await promote(maker, angles, same, text=lp.empty_file(), refused=set(fps.values()))
    assert rep.proposals == 0


@pytest.mark.asyncio
async def test_a_source_taken_off_an_entry_comes_back(maker):
    a = await add(maker, "A", project_id=7)
    b = await add(maker, "B", project_id=8, evidence=2)
    sa = {"id": a, "fp": lp.source_fp(await get(maker, a))}
    sb = {"id": b, "fp": lp.source_fp(await get(maker, b))}
    await lp.sync(sessionmaker=maker, text=file_of(entry(sources=[sa, sb])))
    rep = await lp.sync(sessionmaker=maker, text=file_of(entry(sources=[sa])))
    assert rep.sources_revived == 1 and rep.withdrawn == 0
    assert (await get(maker, a)).archive_reason == "promoted"
    lb = await get(maker, b)
    assert (lb.status, lb.merged_into, lb.archive_reason) == ("active", None, None)


@pytest.mark.asyncio
async def test_a_source_moving_to_another_entry_settles_in_one_sync(maker):
    a = await add(maker, "A", project_id=7)
    sa = {"id": a, "fp": lp.source_fp(await get(maker, a))}
    await lp.sync(sessionmaker=maker, text=file_of(entry(key="nextjs-a", sources=[sa])))
    rep = await lp.sync(sessionmaker=maker, text=file_of(entry(key="nextjs-b", sources=[sa])))
    async with maker() as db:
        rb = (await db.execute(select(Lesson).where(Lesson.promotion_key == "nextjs-b"))).scalar_one()
    src = await get(maker, a)
    assert (src.status, src.merged_into) == ("archived", rb.id) and rep.sources_unmatched == 0
    again = await lp.sync(sessionmaker=maker, text=file_of(entry(key="nextjs-b", sources=[sa])))
    assert (again.sources_archived, again.sources_revived, again.withdrawn) == (0, 0, 0)


@pytest.mark.asyncio
async def test_a_source_on_another_stack_is_not_taken(maker):
    a = await add(maker, "A", project_id=10, stack="py_api")
    rep = await lp.sync(sessionmaker=maker, text=file_of(entry(sources=[{"id": a, "fp": lp.source_fp(await get(maker, a))}])))
    assert rep.sources_unmatched == 1 and (await get(maker, a)).status == "candidate"


@pytest.mark.parametrize("text, names, bad", [
    ("memo-app에서 목록이 깨진다", ["memo-app"], True),
    ("메모앱의 목록", ["메모앱"], True),
    ("see 티켓 4521", [], True),
    ("ticket #4521 again", [], True),
    ("#4521 이후", [], True),
    ("color #000 and bg-[#111111] and color: #333; border: 1px solid #333; fill=\"#000000\"", [], False),
    ("see #512 for the same crash", [], True),
    ("fixed in (#2834)", [], True),
    ("#2834번에서 고침", [], True),
    ("ticket:#2834", [], True),
    ("ticket-2834", [], True),
    ("bg-[#2834]", [], True),               # a colour seat but not a colour length
    ("(#123)", [], True),                    # a colour length but not a colour seat
    ("the app router", ["app"], False),
    ("memo-apps are different", ["memo-app"], False),
])
def test_the_leak_guard(text, names, bad):
    assert (lp.leaks({"symptom": text}, names) is not None) is bad


@pytest.mark.parametrize("bad", [
    {"version": 1, "lessons": [entry(key="nextjs-k\n")]},
    {"version": 1, "lessons": [entry(sources=[{"id": True, "fp": "0" * 16}])]},
    {"version": 1, "lessons": [dict(entry(), sources=0)]},
])
def test_the_file_is_strict_about_shapes(bad):
    with pytest.raises(ValueError):
        lp.load_file(json.dumps(bad))


def test_quoted_lessons_carry_no_html_or_mentions():
    out = lp._quote("</details><img src=x> @someone")
    assert "<" not in out and ">" not in out and "@someone" not in out


def test_the_marker_survives_quote_prefixes():
    fp = "0123456789abcdef"
    assert lp.marker_fps(f"x\n> > <!-- lessons-promote-sources: {fp} -->") == {fp}


@pytest.mark.asyncio
async def test_pr_state_counts_every_closed_pr_and_only_this_repos(monkeypatch):
    seen = {}

    async def fake_run(cmd, **kw):
        seen["jq"] = cmd[-1]
        rows = [{"url": "u1", "state": "open", "merged": False, "body": ""},
                {"url": "u2", "state": "closed", "merged": True, "body": "<!-- lessons-promote-sources: aaaaaaaaaaaaaaaa -->"},
                {"url": "u3", "state": "closed", "merged": False, "body": "<!-- lessons-promote-sources: bbbbbbbbbbbbbbbb -->"}]
        return 0, "\n".join(json.dumps(r) for r in rows), ""
    from app.services import review_retro_service
    monkeypatch.setattr(review_retro_service, "_run", fake_run)
    open_url, proposed = await lp.pr_state("o/r")
    assert open_url == "u1" and proposed == {"a" * 16, "b" * 16}
    assert 'ascii_downcase) == "o/r"' in seen["jq"]


def test_the_pr_filter_is_valid_jq_and_picks_this_repos_prs(monkeypatch):
    """Evaluate the generated filter with a real jq (review: an unparenthesised `|` failed at runtime)."""
    import asyncio
    import shutil
    import subprocess
    if not shutil.which("jq"):
        pytest.skip("jq not installed")
    seen = {}

    async def fake_run(cmd, **kw):
        seen["jq"] = cmd[-1]
        return 0, "", ""
    from app.services import review_retro_service
    monkeypatch.setattr(review_retro_service, "_run", fake_run)
    asyncio.run(lp._pulls("Owner/Repo"))
    pulls = [
        {"html_url": "mine", "state": "closed", "merged_at": "x", "body": "b",
         "head": {"ref": "lessons-promote/2026", "repo": {"full_name": "owner/repo"}}},
        {"html_url": "fork", "state": "open", "merged_at": None, "body": None,
         "head": {"ref": "lessons-promote/2026", "repo": {"full_name": "evil/repo"}}},
        {"html_url": "gone-fork", "state": "open", "merged_at": None, "body": None,
         "head": {"ref": "lessons-promote/x", "repo": None}},
        {"html_url": "other", "state": "open", "merged_at": None, "body": None,
         "head": {"ref": "feat/x", "repo": {"full_name": "owner/repo"}}},
    ]
    out = subprocess.run(["jq", "-c", seen["jq"]], input=json.dumps(pulls), capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert [json.loads(l)["url"] for l in out.stdout.splitlines()] == ["mine"]
    asyncio.run(lp._pulls("owner/repo", branch="lessons-promote/x"))
    out = subprocess.run(["jq", "-c", seen["jq"]], input=json.dumps(pulls), capture_output=True, text=True)
    assert out.returncode == 0 and out.stdout == ""


@pytest.mark.asyncio
async def test_an_entry_moved_to_another_stack_frees_its_sources(maker):
    a = await add(maker, "A", project_id=7)
    sa = {"id": a, "fp": lp.source_fp(await get(maker, a))}
    await lp.sync(sessionmaker=maker, text=file_of(entry(sources=[sa])))
    await lp.sync(sessionmaker=maker, text=file_of(entry(stack="py_api", sources=[sa])))
    src = await get(maker, a)
    assert (src.status, src.merged_into) == ("candidate", None)
