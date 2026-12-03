"""#2521 의 두 DB 경로 — 지금까지 가드·파싱만 테스트되고 실제 동작은 비어 있던 곳.

1. `_detect_misplaced_admin_tables` (사후 감지): 어드민 자기 DB 에 새로 생긴 테이블을 부모 repo 가
   참조하면 `[Admin] ⚠️ 데이터 소유권 점검` 티켓. 기준선·전진·dedup·실패 시 표시 안 함.
2. `create_source_table_tickets` (사전 선언 Stage 2): 어드민 티켓 출력의 needs-source-table 블록 →
   부모에 `[Source Schema]` 티켓(DDL 포함). 열린 티켓 dedup, 부모 없음.
"""
import json
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models.project import Project, ProjectType
from app.models.ticket import Ticket, TicketCategory, TicketStatus
from app.services import post_commit_pipeline as pcp
from app.services import schema_registry_service as srs
from app.services.source_table_request_service import create_source_table_tickets


@pytest_asyncio.fixture
async def sm(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        await conn.run_sync(Project.__table__.create)
        await conn.run_sync(Ticket.__table__.create)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    # 두 경로 모두 자체 세션(async_session_maker)을 연다
    monkeypatch.setattr("app.models.database.async_session_maker", maker)
    yield maker
    await engine.dispose()


async def _seed(maker, *, parent_repo="https://x/parent"):
    async with maker() as db:
        parent = Project(name="parent", project_type=ProjectType.web, repository_url=parent_repo,
                         repository_branch="main", is_active=True)
        db.add(parent)
        await db.commit()
        await db.refresh(parent)
        admin = Project(name="admin", project_type=ProjectType.web, repository_url="https://x/admin",
                        is_active=True, db_source_project_id=parent.id)
        db.add(admin)
        await db.commit()
        await db.refresh(admin)
        return parent, admin


async def _tickets(maker, project_id):
    async with maker() as db:
        return (await db.execute(
            select(Ticket).where(Ticket.project_id == project_id).order_by(Ticket.id)
        )).scalars().all()


# ------------------------------------------------------------------ 1. 사후 감지 ----

class Env:
    """어드민 자기 DB 스냅샷과 부모 repo 참조 판정을 바꿔 가며 감지기를 돌린다."""

    def __init__(self, monkeypatch, tmp_path):
        self.tables = {}
        self.parent_refs = set()
        self.ref_calls = []
        self.tmp = tmp_path
        monkeypatch.setattr(pcp, "_SCHEMA_SNAPSHOT_DIR", str(tmp_path))

        async def snapshot(pid):
            return {t: {"id": "int"} for t in self.tables}

        async def refs(url, branch, names):
            self.ref_calls.append((url, branch, list(names)))
            return {n for n in names if n in self.parent_refs}

        monkeypatch.setattr(srs, "snapshot_struct", snapshot)
        monkeypatch.setattr(srs, "repo_references_tables", refs)

    def baseline(self, admin_id):
        p = self.tmp / f"admin_own_p{admin_id}.json"
        return sorted(json.loads(p.read_text())) if p.exists() else None


async def _detect(admin, title="관리 화면 추가"):
    await pcp.PostCommitPipeline()._detect_misplaced_admin_tables(SimpleNamespace(title=title), admin)


@pytest.mark.asyncio
async def test_first_run_only_sets_the_baseline(sm, monkeypatch, tmp_path):
    env = Env(monkeypatch, tmp_path)
    _, admin = await _seed(sm)
    env.tables = {"admins", "legal_docs"}
    env.parent_refs = {"legal_docs"}
    await _detect(admin)
    assert await _tickets(sm, admin.id) == []
    assert env.baseline(admin.id) == ["admins", "legal_docs"]       # 기존 테이블은 오배치로 보지 않음
    assert env.ref_calls == []


@pytest.mark.asyncio
async def test_a_new_table_the_parent_reads_raises_one_check_ticket(sm, monkeypatch, tmp_path):
    env = Env(monkeypatch, tmp_path)
    parent, admin = await _seed(sm)
    env.tables = {"admins"}
    await _detect(admin)                                             # 기준선
    env.tables = {"admins", "legal_docs", "admin_audit"}
    env.parent_refs = {"legal_docs"}
    await _detect(admin)

    ts = await _tickets(sm, admin.id)
    assert len(ts) == 1
    t = ts[0]
    assert t.title == f"[Admin] ⚠️ 데이터 소유권 점검: `legal_docs` (부모 #{parent.id}가 참조)"
    assert t.status == TicketStatus.REGISTERED and t.category == TicketCategory.SPEC
    assert "getSourcePool" in t.description and "DROP TABLE IF EXISTS" in t.description
    assert env.ref_calls[-1] == ("https://x/parent", "main", ["admin_audit", "legal_docs"])
    assert await _tickets(sm, parent.id) == []                       # 부모에는 아무것도 만들지 않음


@pytest.mark.asyncio
async def test_while_misplaced_the_baseline_holds_and_the_open_ticket_dedups(sm, monkeypatch, tmp_path):
    env = Env(monkeypatch, tmp_path)
    _, admin = await _seed(sm)
    env.tables = {"admins"}
    await _detect(admin)
    env.tables = {"admins", "legal_docs"}
    env.parent_refs = {"legal_docs"}
    await _detect(admin)
    await _detect(admin)                                             # 다음 파이프라인
    assert len(await _tickets(sm, admin.id)) == 1                    # 열린 점검 티켓 → 중복 없음
    assert env.baseline(admin.id) == ["admins"]                      # 고쳐질 때까지 전진 안 함

    async with sm() as db:                                           # 점검 티켓이 끝났는데
        t = (await db.execute(select(Ticket).where(Ticket.project_id == admin.id))).scalar_one()
        t.status = TicketStatus.COMPLETED
        await db.commit()
    await _detect(admin)                                             # 테이블이 아직 남아 있으면
    assert len(await _tickets(sm, admin.id)) == 2                    # 다시 알린다

    env.tables = {"admins"}                                          # 어드민 DB 에서 DROP 됨
    await _detect(admin)
    assert env.baseline(admin.id) == ["admins"] and len(await _tickets(sm, admin.id)) == 2


@pytest.mark.asyncio
async def test_a_new_table_only_the_admin_uses_advances_the_baseline(sm, monkeypatch, tmp_path):
    env = Env(monkeypatch, tmp_path)
    _, admin = await _seed(sm)
    env.tables = {"admins"}
    await _detect(admin)
    env.tables = {"admins", "admin_audit"}
    env.parent_refs = set()
    await _detect(admin)
    assert await _tickets(sm, admin.id) == []
    assert env.baseline(admin.id) == ["admin_audit", "admins"]


@pytest.mark.asyncio
async def test_a_failed_clone_or_grep_flags_nothing(sm, monkeypatch, tmp_path):
    """repo_references_tables 는 실패하면 빈 set — 잘못된 점검 티켓을 만들지 않는 쪽(실제 함수로)."""
    from app.services.isolated_git_service import IsolatedGitService
    monkeypatch.setattr(pcp, "_SCHEMA_SNAPSHOT_DIR", str(tmp_path))
    monkeypatch.setattr(IsolatedGitService, "_clone_repo", lambda self, url, d, b=None: False)
    tables = {"admins": {}}

    async def snapshot(pid):
        return dict(tables)
    monkeypatch.setattr(srs, "snapshot_struct", snapshot)

    _, admin = await _seed(sm)
    await _detect(admin)                                             # 기준선
    tables["legal_docs"] = {}
    await _detect(admin)
    assert await _tickets(sm, admin.id) == []
    base = json.loads((tmp_path / f"admin_own_p{admin.id}.json").read_text())
    assert sorted(base) == ["admins", "legal_docs"]                  # 미참조로 보고 전진


@pytest.mark.asyncio
async def test_non_admins_and_chain_tickets_are_skipped(sm, monkeypatch, tmp_path):
    env = Env(monkeypatch, tmp_path)
    parent, admin = await _seed(sm)
    env.tables = {"admins"}
    await pcp.PostCommitPipeline()._detect_misplaced_admin_tables(SimpleNamespace(title="x"), parent)
    assert env.baseline(parent.id) is None                           # 어드민 아님 → 아무것도 안 함
    for title in ("[Source Schema] t", "[Admin Sync] t", "[Admin] ⚠️ 데이터 소유권 점검: `t`"):
        await _detect(admin, title=title)
    assert env.baseline(admin.id) is None                            # 체인 티켓 → 아무것도 안 함


# ------------------------------------------------------------------ 2. [Source Schema] 생성 ----

_DDL = "CREATE TABLE IF NOT EXISTS legal_docs (id BIGINT PRIMARY KEY, body TEXT)"


def _output(*tables):
    blocks = "".join(
        '```needs-source-table\n' + json.dumps({"table": t, "ddl": _DDL if t == "legal_docs" else "",
                                                 "reason": "홈페이지 노출"}) + '\n```\n'
        for t in tables)
    return "관리 화면을 만들었습니다.\n\n" + blocks


@pytest.mark.asyncio
async def test_parent_gets_a_source_schema_ticket_with_the_ddl(sm):
    parent, admin = await _seed(sm)
    admin_ticket = SimpleNamespace(id=42, title="[Admin] 특상법 표기 관리")
    ids = await create_source_table_tickets(admin_ticket, admin, _output("legal_docs"))

    ts = await _tickets(sm, parent.id)
    assert [t.id for t in ts] == ids and len(ts) == 1
    t = ts[0]
    assert t.title == f"[Source Schema] `legal_docs` 테이블 추가 (어드민 #{admin.id} 요청)"
    assert t.status == TicketStatus.REGISTERED and t.category == TicketCategory.SPEC
    assert _DDL in t.description and "홈페이지 노출" in t.description
    assert await _tickets(sm, admin.id) == []                        # 어드민 쪽엔 만들지 않음


@pytest.mark.asyncio
async def test_each_table_gets_its_own_ticket_and_a_missing_ddl_asks_to_design(sm):
    parent, admin = await _seed(sm)
    await create_source_table_tickets(SimpleNamespace(id=1, title="x"), admin,
                                      _output("legal_docs", "faq_items"))
    ts = await _tickets(sm, parent.id)
    assert sorted(t.title.split("`")[1] for t in ts) == ["faq_items", "legal_docs"]
    faq = next(t for t in ts if "faq_items" in t.title)
    assert _DDL not in faq.description                               # DDL 없으면 설계하라는 문구로


@pytest.mark.asyncio
async def test_an_open_source_schema_ticket_for_the_table_dedups(sm):
    parent, admin = await _seed(sm)
    out = _output("legal_docs")
    first = await create_source_table_tickets(SimpleNamespace(id=1, title="x"), admin, out)
    again = await create_source_table_tickets(SimpleNamespace(id=2, title="y"), admin, out)
    assert len(first) == 1 and again == [] and len(await _tickets(sm, parent.id)) == 1

    async with sm() as db:                                           # 끝난 뒤 다시 요청하면 새로
        t = (await db.execute(select(Ticket).where(Ticket.id == first[0]))).scalar_one()
        t.status = TicketStatus.COMPLETED
        await db.commit()
    assert len(await create_source_table_tickets(SimpleNamespace(id=3, title="z"), admin, out)) == 1


@pytest.mark.asyncio
async def test_a_missing_parent_creates_nothing(sm):
    _, admin = await _seed(sm)
    ghost = SimpleNamespace(id=admin.id, db_source_project_id=9999)
    assert await create_source_table_tickets(SimpleNamespace(id=1, title="x"), ghost,
                                             _output("legal_docs")) == []
