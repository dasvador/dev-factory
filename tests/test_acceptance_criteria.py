"""Acceptance criteria — the request turned into checkable conditions (step 2 of the judge)."""
import asyncio
import json

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from unittest.mock import patch

from app.models import Ticket, TicketCategory
from app.services import acceptance_criteria as ac


@pytest_asyncio.fixture
async def sm():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        await conn.run_sync(Ticket.__table__.create)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _ticket(sm, **kw):
    async with sm() as db:
        t = Ticket(title=kw.pop("title", "태그 저장"), description=kw.pop("description", "plan"), project_id=1, **kw)
        db.add(t)
        await db.commit()
        return t.id


async def _criteria(sm, tid):
    async with sm() as db:
        t = await db.get(Ticket, tid)
        await db.refresh(t)
        c = t.acceptance_criteria
        return json.loads(c) if isinstance(c, str) else c


# ---- parsing --------------------------------------------------------------------------------

def test_parse_takes_the_list_and_cleans_it():
    answer = 'Here:\n{"criteria": ["1. 태그를 붙일 수 있다", "  태그를 붙일 수 있다", "- 태그로 검색된다", 3, ""]}'
    assert ac.parse(answer) == ["태그를 붙일 수 있다", "태그로 검색된다"]


@pytest.mark.parametrize("bad", [None, "", "no json", '{"criteria": "x"}', '{"criteria": []}', "{broken"])
def test_parse_gives_nothing_for_unusable_answers(bad):
    assert ac.parse(bad) is None


def test_the_list_is_capped():
    assert len(ac.clean([f"기준 {i}" for i in range(20)])) == ac.MAX_ITEMS
    assert len(ac.clean(["가" * 1000])[0]) == ac.MAX_ITEM_CHARS


def test_the_prompt_draws_from_the_request_and_only_scopes_with_the_plan():
    p = ac.build_prompt("메모에 태그를 달게 해 주세요", "태그 저장", "TagService 를 추가한다", attachments="지시서 본문")
    assert "<request>\n메모에 태그를 달게 해 주세요" in p and "지시서 본문" in p
    assert "어느 부분이 이 티켓의 몫인지" in p                      # the plan is for scoping only
    assert "구현 지시는 쓰지 않는다" in p
    assert "<attachments>\n" not in ac.build_prompt("r", "t", "d")  # none → no empty block


# ---- generation -----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_criteria_are_written_from_the_request(sm):
    tid = await _ticket(sm, request_text="메모에 태그를 달게 해 주세요", request_source="user")
    seen = {}

    async def ask(prompt, ticket_id, project_id):
        seen.update(prompt=prompt, ticket_id=ticket_id)
        return '{"criteria": ["태그를 붙일 수 있다", "기존 메모가 그대로 열린다"]}'
    with patch("app.models.async_session_maker", sm):
        assert await ac.generate(tid, ask=ask) == "stored"
    c = await _criteria(sm, tid)
    assert c["items"] == ["태그를 붙일 수 있다", "기존 메모가 그대로 열린다"]
    assert c["source"] == "auto" and c["model"] == ac.MODEL
    assert seen["ticket_id"] == tid and "메모에 태그를 달게" in seen["prompt"]


@pytest.mark.asyncio
async def test_a_persons_edit_is_never_overwritten(sm):
    """The person saved while the model was writing: the conditional UPDATE keeps theirs."""
    tid = await _ticket(sm, request_text="r", request_source="user")

    async def ask(prompt, ticket_id, project_id):
        async with sm() as db:                   # the edit lands mid-call
            t = await db.get(Ticket, tid)
            t.acceptance_criteria = ac.payload(["사람이 쓴 기준"], "user")
            await db.commit()
        return '{"criteria": ["모델이 쓴 기준"]}'
    with patch("app.models.async_session_maker", sm):
        assert await ac.generate(tid, ask=ask) == "already set"
    assert (await _criteria(sm, tid))["items"] == ["사람이 쓴 기준"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kw,why", [
    ({}, "no request"),                                                            # system-written
    ({"request_text": "SQL", "category": TicketCategory.DB_OPERATION}, "db operation"),
    ({"request_text": "r", "acceptance_criteria": {"items": ["x"], "source": "auto"}}, "already set"),
])
async def test_what_gets_no_criteria(sm, kw, why):
    tid = await _ticket(sm, **kw)

    async def ask(*a):
        raise AssertionError("must not call the model")
    with patch("app.models.async_session_maker", sm):
        assert await ac.generate(tid, ask=ask) == why


@pytest.mark.asyncio
async def test_a_useless_answer_stores_nothing(sm):
    tid = await _ticket(sm, request_text="r")

    async def ask(*a):
        return None                               # refused / failed / timed out
    with patch("app.models.async_session_maker", sm):
        assert await ac.generate(tid, ask=ask) == "no criteria"
    assert await _criteria(sm, tid) is None


def test_scheduling_is_off_by_switch_and_outside_a_loop():
    assert ac.schedule([1], environ={"FACTORY_ACCEPTANCE_CRITERIA": "off"}) == 0
    assert ac.schedule([1], environ={}) == 0     # no running loop: never raises


@pytest.mark.asyncio
async def test_scheduling_writes_in_the_background_and_drain_waits(sm, monkeypatch):
    tid = await _ticket(sm, request_text="r")

    async def fake_ask(prompt, ticket_id, project_id):
        await asyncio.sleep(0.01)
        return '{"criteria": ["된다"]}'
    monkeypatch.setattr(ac, "_ask", fake_ask)
    monkeypatch.setattr(ac, "_closed", False)
    with patch("app.models.async_session_maker", sm):
        assert ac.schedule([tid], environ={}) == 1
        assert await ac.drain(timeout=5) == 0     # finished within the wait, nothing cancelled
    assert (await _criteria(sm, tid))["items"] == ["된다"]
    monkeypatch.setattr(ac, "_closed", False)


# ---- the gateway attributes the call to the ticket ------------------------------------------

def test_oneshot_text_takes_the_ticket_id():
    import inspect
    from app.services import llm_gateway
    assert "ticket_id" in inspect.signature(llm_gateway.oneshot_text).parameters
    assert "ticket_id=ticket_id" in inspect.getsource(llm_gateway.oneshot_text)


def test_the_column_is_migrated():
    from app.models import database
    assert ("tickets", "acceptance_criteria", "JSON NULL") in database._COLUMN_MIGRATIONS


# ---- the edit / regenerate API --------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_person_edits_and_clears_the_list(sm):
    from app.api.schemas import AcceptanceCriteriaUpdate
    from app.api.tickets import update_acceptance_criteria
    tid = await _ticket(sm, request_text="r", acceptance_criteria=ac.payload(["자동"], "auto"))
    async with sm() as db:
        out = await update_acceptance_criteria(tid, AcceptanceCriteriaUpdate(items=["  첫째 ", "둘째", "둘째"]), db)
    assert out["acceptance_criteria"]["items"] == ["첫째", "둘째"] and out["acceptance_criteria"]["source"] == "user"
    async with sm() as db:
        out = await update_acceptance_criteria(tid, AcceptanceCriteriaUpdate(items=["   "]), db)
    assert out["acceptance_criteria"] is None


@pytest.mark.asyncio
async def test_regenerate_refuses_an_edited_list_and_a_system_ticket(sm):
    from fastapi import HTTPException
    from app.api.tickets import regenerate_acceptance_criteria
    edited = await _ticket(sm, request_text="r", acceptance_criteria=ac.payload(["사람"], "user"))
    system = await _ticket(sm)
    for tid, code in ((edited, 409), (system, 400)):
        async with sm() as db:
            with pytest.raises(HTTPException) as e:
                await regenerate_acceptance_criteria(tid, db)
        assert e.value.status_code == code


# ---- review fixes ---------------------------------------------------------------------------

def test_a_number_in_the_sentence_is_kept_only_list_markers_go():
    assert ac.clean(["3개 이상 붙일 수 있다", "2FA 로 로그인한다", "404 페이지가 보인다",
                     "1. 첫째", "2) 둘째", "- 셋째", "• 넷째"], limit=10) == [
        "3개 이상 붙일 수 있다", "2FA 로 로그인한다", "404 페이지가 보인다", "첫째", "둘째", "셋째", "넷째"]


def test_clearing_stores_sql_null_not_json_null():
    """Review: the default JSON type wrote 'null' for None; MySQL's `IS NULL` is false for it,
    so a cleared ticket was never filled again and every regenerate wasted a call."""
    assert Ticket.__table__.c.acceptance_criteria.type.none_as_null is True


@pytest.mark.asyncio
async def test_a_cleared_list_is_written_again(sm):
    from sqlalchemy import text
    from app.api.schemas import AcceptanceCriteriaUpdate
    from app.api.tickets import update_acceptance_criteria
    tid = await _ticket(sm, request_text="r", acceptance_criteria=ac.payload(["자동"], "auto"))
    async with sm() as db:
        await update_acceptance_criteria(tid, AcceptanceCriteriaUpdate(items=[]), db)
    async with sm() as db:
        raw = (await db.execute(text("SELECT acceptance_criteria FROM tickets WHERE id = :i"), {"i": tid})).scalar()
    assert raw is None                                         # SQL NULL, not the string 'null'

    async def ask(*a):
        return '{"criteria": ["다시 쓴 기준"]}'
    with patch("app.models.async_session_maker", sm):
        assert await ac.generate(tid, ask=ask) == "stored"
    assert (await _criteria(sm, tid))["items"] == ["다시 쓴 기준"]


@pytest.mark.asyncio
async def test_a_person_may_list_up_to_fifteen_and_more_is_refused_not_cut(sm):
    from fastapi import HTTPException
    from app.api.schemas import AcceptanceCriteriaUpdate
    from app.api.tickets import update_acceptance_criteria
    tid = await _ticket(sm, request_text="r")
    async with sm() as db:
        out = await update_acceptance_criteria(tid, AcceptanceCriteriaUpdate(items=[f"기준 {i}" for i in range(15)]), db)
    assert len(out["acceptance_criteria"]["items"]) == 15
    async with sm() as db:
        with pytest.raises(HTTPException) as e:
            await update_acceptance_criteria(tid, AcceptanceCriteriaUpdate(items=[f"기준 {i}" for i in range(16)]), db)
    assert e.value.status_code == 400


@pytest.mark.asyncio
async def test_one_writer_per_ticket(monkeypatch):
    """Review: regenerate clicked twice called sonnet twice for the same ticket."""
    calls = []
    gate = asyncio.Event()

    async def slow(ticket_id, attachment_ids):
        calls.append(ticket_id)
        await gate.wait()
        ac._in_flight.discard(ticket_id)
    monkeypatch.setattr(ac, "_generate_quietly", slow)
    monkeypatch.setattr(ac, "_closed", False)
    assert ac.schedule([5], environ={}) == 1
    assert ac.schedule([5], environ={}) == 0                     # already being written
    assert ac.in_flight(5)
    await asyncio.sleep(0)
    gate.set()
    await ac.drain(timeout=2)
    monkeypatch.setattr(ac, "_closed", False)
    assert calls == [5] and not ac.in_flight(5)


# ---- every path that creates a ticket from a person's request schedules it (review) ----------

def _spy(monkeypatch):
    seen = []

    def schedule(ids, attachment_ids=(), **k):
        seen.append((list(ids), tuple(attachment_ids or ())))
        return len(seen[-1][0])
    monkeypatch.setattr(ac, "schedule", schedule)
    return seen


@pytest.mark.asyncio
async def test_a_manual_ticket_schedules_its_criteria(sm, monkeypatch):
    from unittest.mock import MagicMock
    from app.api.schemas import TicketCreate
    from app.api.tickets import create_ticket
    seen = _spy(monkeypatch)
    async with sm() as db:
        real = db.execute

        async def execute(stmt, *a, **k):
            if "projects" in str(stmt):
                r = MagicMock()
                r.scalar_one_or_none.return_value = MagicMock()
                return r
            return await real(stmt, *a, **k)
        db.execute = execute
        t = await create_ticket(TicketCreate(title="t", description="d", project_id=1), db)
    assert seen == [([t.id], ())]


@pytest.mark.asyncio
async def test_a_chat_ticket_schedules_its_criteria(sm, monkeypatch):
    from unittest.mock import AsyncMock
    from app.services import conversation_service as cs
    from app.services.claude_service import claude_service
    seen = _spy(monkeypatch)
    gen = AsyncMock(return_value=[{"title": "t", "description": "p", "category": "spec"}])
    with patch.object(cs, "async_session_maker", sm), \
         patch.object(claude_service, "generate_tickets_from_prompt", gen):
        out = await cs._create_ticket(7, {"title": "다크모드", "description": "전역", "category": "spec"})
    assert seen == [([out[0]["id"]], ())]


@pytest.mark.asyncio
async def test_auto_registered_tickets_schedule_with_the_request_attachments(monkeypatch):
    """…and still when assigning the attachments then fails (review)."""
    from unittest.mock import AsyncMock, MagicMock
    from app.api import tickets as tickets_api
    seen = _spy(monkeypatch)
    project = MagicMock(id=93, connected_project_id=None, db_source_project_id=None)
    project.name = "memo"
    project.project_type = MagicMock(value="web")
    added = []
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = project
    result.scalars.return_value.all.return_value = []
    db.execute.return_value = result

    def add(obj):
        obj.id = 100 + len(added)
        added.append(obj)
    db.add = add

    class _SM:
        def __call__(self):
            return self

        async def __aenter__(self):
            return db

        async def __aexit__(self, *a):
            return False
    gen = AsyncMock(return_value=[{"title": "a", "description": "p", "category": "spec"},
                                  {"title": "b", "description": "q", "category": "spec"}])
    intent = AsyncMock(return_value={"is_evolution": False, "confidence": 0.0})
    with patch("app.models.async_session_maker", _SM()), \
         patch.object(tickets_api.settings, "ai_primary_provider", "claude"), \
         patch.object(tickets_api.settings, "ai_fallback_provider", ""), \
         patch.object(tickets_api.claude_service, "generate_tickets_from_prompt", gen), \
         patch.object(tickets_api.claude_service, "classify_evolution_intent", intent), \
         patch.object(tickets_api, "load_attachment_texts", AsyncMock(return_value=[])), \
         patch("app.api.attachments.assign_attachments_to_ticket", AsyncMock(side_effect=RuntimeError("boom"))):
        await tickets_api._process_auto_register_background(free_text="요청", project_id=93, attachment_ids=[7])
    assert seen == [([100, 101], (7,))]


@pytest.mark.asyncio
async def test_a_chat_tickets_criteria_get_the_conversation_attachments(sm, monkeypatch):
    """Re-review: the copy ran after scheduling and no ids went along — the first write saw no
    attachments, a later regenerate did. Also scheduled when the copy fails."""
    from unittest.mock import AsyncMock
    from app.services import conversation_service as cs
    from app.services.claude_service import claude_service
    gen = AsyncMock(return_value=[{"title": "t", "description": "p", "category": "spec"}])
    action = {"title": "가져오기", "description": "이 CSV 로", "category": "spec", "attachments": ["a.csv"]}
    for copy, expect in ((AsyncMock(return_value=["a.csv"]), (9,)),
                         (AsyncMock(side_effect=RuntimeError("disk")), ())):
        seen = _spy(monkeypatch)
        with patch.object(cs, "async_session_maker", sm), \
             patch.object(claude_service, "generate_tickets_from_prompt", gen), \
             patch.object(cs, "_copy_attachments_to_ticket", copy), \
             patch.object(cs, "_ticket_attachment_ids", AsyncMock(return_value=[9])):
            await cs._create_ticket(7, action, conversation_id=3)
        assert len(seen) == 1 and seen[0][1] == expect


@pytest.mark.asyncio
async def test_regenerate_clears_and_writes_again_with_the_tickets_attachments(sm, monkeypatch):
    from app.api.tickets import regenerate_acceptance_criteria
    from app.models import TicketAttachment
    async with sm() as db:
        await db.run_sync(lambda s: TicketAttachment.__table__.create(s.connection()))
    tid = await _ticket(sm, request_text="r", acceptance_criteria=ac.payload(["옛 기준"], "auto"))
    async with sm() as db:
        db.add(TicketAttachment(ticket_id=tid, original_filename="spec.md", storage_path="x",
                                file_size=1, content_type="text/markdown"))
        await db.commit()
        att_id = (await db.execute(__import__("sqlalchemy").select(TicketAttachment.id))).scalar()
    seen = _spy(monkeypatch)
    async with sm() as db:
        assert await regenerate_acceptance_criteria(tid, db) == {"scheduled": True}
    assert seen == [([tid], (att_id,))]
    assert await _criteria(sm, tid) is None                     # cleared to SQL NULL for the writer


@pytest.mark.asyncio
async def test_regenerate_while_being_written_is_refused(sm, monkeypatch):
    from fastapi import HTTPException
    from app.api.tickets import regenerate_acceptance_criteria
    tid = await _ticket(sm, request_text="r")
    monkeypatch.setattr(ac, "_in_flight", {tid})
    async with sm() as db:
        with pytest.raises(HTTPException) as e:
            await regenerate_acceptance_criteria(tid, db)
    assert e.value.status_code == 409


def test_a_bullet_glued_to_a_word_is_not_a_marker():
    assert ac.clean(["-1도 이하에서도 저장된다", "- 저장된다"], limit=5) == ["-1도 이하에서도 저장된다", "저장된다"]


def test_the_factory_direct_edit_schedules_its_criteria():
    import inspect
    from app.api import tickets as tickets_api
    assert "acceptance_criteria.schedule([prereq.id]" in inspect.getsource(tickets_api._process_auto_register_background)
