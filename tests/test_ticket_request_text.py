"""`tickets.request_text` — the person's own words, kept apart from the generated plan.

The auto-register generator rewrites a request into an implementation plan (`description`), and
the user's text was dropped. Judging "did the result meet the request?" against that plan would
grade the model against itself, so every path where a person wrote the request stores it, and
system-written tickets leave it NULL."""
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from unittest.mock import AsyncMock, MagicMock, patch

from app.models import Ticket


@pytest_asyncio.fixture
async def sm():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        await conn.run_sync(Ticket.__table__.create)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def test_the_columns_are_migrated_on_startup():
    from app.models import database
    assert ("tickets", "request_text", "MEDIUMTEXT NULL") in database._COLUMN_MIGRATIONS
    assert ("tickets", "request_source", "VARCHAR(16) NULL") in database._COLUMN_MIGRATIONS
    assert {"request_text", "request_source"} <= set(Ticket.__table__.columns.keys())


def test_a_long_request_fits_on_mysql():
    """Review: TEXT (64 KB) under STRICT mode refused a long free_text with 1406 — and with it
    the whole registration. MEDIUMTEXT on MySQL, like the migration."""
    from sqlalchemy.dialects import mysql
    assert Ticket.__table__.c.request_text.type.compile(dialect=mysql.dialect()) == "MEDIUMTEXT"


def test_the_api_returns_it():
    from app.api.schemas import TicketResponse
    assert "request_text" in TicketResponse.model_fields


@pytest.mark.asyncio
async def test_a_manual_ticket_stores_what_the_person_typed(sm):
    from app.api.schemas import TicketCreate
    from app.api.tickets import create_ticket

    project = MagicMock()
    async with sm() as db:
        real_execute = db.execute

        async def execute(stmt, *a, **k):            # the project lookup → a stub project
            if "projects" in str(stmt):
                r = MagicMock()
                r.scalar_one_or_none.return_value = project
                return r
            return await real_execute(stmt, *a, **k)
        db.execute = execute
        with patch("app.api.tickets.TicketResponse", MagicMock()):
            try:
                await create_ticket(TicketCreate(title="로그인 추가", description="구글 로그인", project_id=1), db)
            except Exception:  # noqa: BLE001 — the response assembly after the insert is not under test
                pass
    async with sm() as db:
        t = (await db.execute(select(Ticket))).scalars().one()
    assert t.request_text == "로그인 추가\n\n구글 로그인" and t.request_source == "user"


@pytest.mark.asyncio
async def test_a_chat_ticket_stores_the_agreed_request_not_the_generated_plan(sm):
    from app.services import conversation_service as cs
    from app.services.claude_service import claude_service

    gen = AsyncMock(return_value=[{"title": "구조화된 제목", "description": "기존 구조 기반 구현 계획",
                                   "category": "spec", "recommended_model": "opus"}])
    with patch.object(cs, "async_session_maker", sm), \
         patch.object(claude_service, "generate_tickets_from_prompt", gen):
        out = await cs._create_ticket(7, {"title": "다크모드", "description": "전역 다크모드", "category": "spec"})
    async with sm() as db:
        t = (await db.execute(select(Ticket).where(Ticket.id == out[0]["id"]))).scalars().one()
    assert t.request_text == "다크모드\n\n전역 다크모드"
    assert t.request_source == "chat"                                # the chat model wrote it
    assert t.description.startswith("기존 구조 기반 구현 계획")      # the plan stays where it was


def _auto_register_db(project):
    added = []
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = project
    result.scalars.return_value.all.return_value = []
    db.execute.return_value = result
    db.add = lambda obj: added.append(obj)

    class _SM:
        def __call__(self):
            return self

        async def __aenter__(self):
            return db

        async def __aexit__(self, *a):
            return False
    return _SM(), added


def _project():
    project = MagicMock(id=93, connected_project_id=None, db_source_project_id=None)
    project.name = "memo"
    project.project_type = MagicMock(value="web")
    return project


async def _auto_register(request, **kw):
    from app.api import tickets as tickets_api
    sm, added = _auto_register_db(_project())
    gen = AsyncMock(return_value=[
        {"title": "태그 저장", "description": "plan A", "category": "spec", "recommended_model": "sonnet"},
        {"title": "태그 검색", "description": "plan B", "category": "spec", "recommended_model": "sonnet"},
    ])
    intent = AsyncMock(return_value={"is_evolution": False, "confidence": 0.0})
    with patch("app.models.async_session_maker", sm), \
         patch.object(tickets_api.settings, "ai_primary_provider", "claude"), \
         patch.object(tickets_api.settings, "ai_fallback_provider", ""), \
         patch.object(tickets_api.claude_service, "generate_tickets_from_prompt", gen), \
         patch.object(tickets_api.claude_service, "classify_evolution_intent", intent):
        await tickets_api._process_auto_register_background(free_text=request, project_id=93, **kw)
    return [o for o in added if isinstance(o, Ticket)]


@pytest.mark.asyncio
async def test_a_db_operation_ticket_stores_the_request():
    tickets = await _auto_register("지난주 가입자 지워줘\n```sql\nDELETE FROM users WHERE id=1\n```",
                                   category="db_operation")
    assert len(tickets) == 1 and tickets[0].request_text.startswith("지난주 가입자 지워줘")
    assert tickets[0].request_source == "user"


@pytest.mark.asyncio
async def test_a_request_the_caller_generated_itself_is_not_stored():
    """Project creation from documents posts a hard-coded sentence — not a person's request."""
    tickets = await _auto_register("documents 디렉토리의 개발 문서를 참고해서 모든 기능을 구현해줘",
                                   request_source="system")
    assert tickets and all(t.request_text is None and t.request_source is None for t in tickets)


def test_the_documents_path_says_its_text_is_its_own():
    import inspect
    from app.api import projects
    assert '"request_source": "system"' in inspect.getsource(projects)


def _request_writers():
    """(file, function) of every place that WRITES request_text/request_source on a ticket:
    `Ticket(request_text=…)`, `<x>.request_text = …`, `<dict>["request_text"] = …`."""
    import ast
    from pathlib import Path
    names = {"request_text", "request_source"}
    out = set()
    for path in Path("app").rglob("*.py"):
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                hit = False
                if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Ticket":
                    hit = any(k.arg in names for k in node.keywords)
                elif isinstance(node, ast.Assign):
                    for t in node.targets:
                        if isinstance(t, ast.Attribute) and t.attr in names:
                            hit = True
                        if isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant) \
                                and t.slice.value in names:
                            hit = True
                if hit:
                    out.add((str(path), fn.name))
    return out


def test_only_the_human_paths_write_a_request():
    """Only the paths where a person (or the confirmed chat action) wrote the request set it;
    system-written tickets ([Auto-Bug], [Browser Test], RCA …) never do. And the factory
    direct-edit and DB-op constructors in auto-register do set it (review: deleting either went
    unnoticed)."""
    import inspect
    assert _request_writers() == {("app/api/tickets.py", "create_ticket"),
                                  ("app/api/tickets.py", "_process_auto_register_background"),
                                  ("app/services/conversation_service.py", "_create_ticket")}
    from app.api import tickets as tickets_api
    src = inspect.getsource(tickets_api._process_auto_register_background)
    assert src.count("request_text=human_request") == 2          # DB-op + factory direct edit
    assert 'ticket_data["request_text"] = human_request' in src  # generated tickets


@pytest.mark.asyncio
async def test_every_ticket_split_from_one_auto_register_request_keeps_the_whole_request():
    from app.api import tickets as tickets_api

    project = MagicMock(id=93, connected_project_id=None, db_source_project_id=None)
    project.name = "memo"
    project.project_type = MagicMock(value="web")
    added = []
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = project
    result.scalars.return_value.all.return_value = []
    db.execute.return_value = result
    db.add = lambda obj: added.append(obj)

    class _SM:
        def __call__(self):
            return self

        async def __aenter__(self):
            return db

        async def __aexit__(self, *a):
            return False

    request = "메모에 태그를 달 수 있게 해 주세요. 태그로 검색도요."
    gen = AsyncMock(return_value=[
        {"title": "태그 저장", "description": "plan A", "category": "spec", "recommended_model": "sonnet"},
        {"title": "태그 검색", "description": "plan B", "category": "spec", "recommended_model": "sonnet"},
    ])
    intent = AsyncMock(return_value={"is_evolution": False, "confidence": 0.0})
    with patch("app.models.async_session_maker", _SM()), \
         patch.object(tickets_api.settings, "ai_primary_provider", "claude"), \
         patch.object(tickets_api.settings, "ai_fallback_provider", ""), \
         patch.object(tickets_api.claude_service, "generate_tickets_from_prompt", gen), \
         patch.object(tickets_api.claude_service, "classify_evolution_intent", intent):
        await tickets_api._process_auto_register_background(free_text=request, project_id=93)
    tickets = [o for o in added if isinstance(o, Ticket)]
    assert [t.title for t in tickets] == ["태그 저장", "태그 검색"]
    assert all(t.request_text == request for t in tickets)
    assert [t.description for t in tickets] == ["plan A", "plan B"]


def test_system_written_tickets_leave_it_empty():
    """[Auto-Bug] / [Browser Test] / RCA … : their description IS the requirement."""
    assert Ticket(title="[Auto-Bug] x", description="y").request_text is None
