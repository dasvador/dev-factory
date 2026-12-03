"""Phase 1.5 — admin 스키마 동기화 (참조-스코프 + 변경분류).

- schema_registry_service.snapshot_text/snapshot_struct: 결정적 스냅샷
- schema_registry_service.changed_tables: 변경 분류(파괴형 vs 추가형)
- schema_registry_service.referenced_source_identifiers: 어드민 참조 테이블 판정(+fail-safe)
- post_commit_pipeline._propagate_schema_change_to_admins:
  (파괴형 변경) AND (어드민 참조) 일 때만 [Admin Sync] 티켓 생성.
  추가형/미참조/순서·인덱스 변경은 무티켓. 중복/체인/무변경/coalesce 방지.
"""

import pytest
import pytest_asyncio
from types import SimpleNamespace
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.project import Project, ProjectType
from app.models.ticket import Ticket, TicketStatus
from app.services import schema_registry_service as srs
from app.services import post_commit_pipeline as pcp


@pytest_asyncio.fixture
async def sm():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        await conn.run_sync(Project.__table__.create)
        await conn.run_sync(Ticket.__table__.create)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    yield maker
    await engine.dispose()


# ---------- snapshot_text (기존, 보존) ----------

@pytest.mark.asyncio
async def test_snapshot_text_is_deterministic(monkeypatch):
    async def fake_cols(pid):
        return {"b_table": ["id int [PK]"], "a_table": ["x int", "y varchar(10)"]}
    monkeypatch.setattr(srs, "_fetch_schema_cols", fake_cols)
    snap = await srs.snapshot_text(80)
    assert snap == "a_table: x int, y varchar(10)\nb_table: id int [PK]"


@pytest.mark.asyncio
async def test_snapshot_text_empty_on_failure(monkeypatch):
    async def boom(pid):
        raise RuntimeError("no db")
    monkeypatch.setattr(srs, "_fetch_schema_cols", boom)
    assert await srs.snapshot_text(80) == ""


# ---------- changed_tables (순수 함수, 변경 분류) ----------

def test_changed_tables_added_table_is_additive():
    base = {"users": {"id": "int"}}
    cur = {"users": {"id": "int"}, "logs": {"id": "int"}}
    ch = srs.changed_tables(base, cur)
    assert set(ch) == {"logs"}
    assert ch["logs"]["breaking"] is False


def test_changed_tables_dropped_table_is_breaking():
    base = {"users": {"id": "int"}, "logs": {"id": "int"}}
    cur = {"users": {"id": "int"}}
    ch = srs.changed_tables(base, cur)
    assert ch["logs"]["breaking"] is True


def test_changed_tables_added_column_is_additive():
    base = {"users": {"id": "int"}}
    cur = {"users": {"id": "int", "email": "varchar(255)"}}
    ch = srs.changed_tables(base, cur)
    assert ch["users"]["breaking"] is False


def test_changed_tables_dropped_column_is_breaking():
    base = {"users": {"id": "int", "email": "varchar(255)"}}
    cur = {"users": {"id": "int"}}
    ch = srs.changed_tables(base, cur)
    assert ch["users"]["breaking"] is True


def test_changed_tables_type_change_is_breaking():
    base = {"users": {"id": "int", "age": "int"}}
    cur = {"users": {"id": "int", "age": "varchar(10)"}}
    ch = srs.changed_tables(base, cur)
    assert ch["users"]["breaking"] is True


def test_changed_tables_breaking_ids_are_column_names():
    """파괴형 항목은 **컬럼명**에 매달린다(트리거가 grep할 식별자)."""
    base = {"users": {"id": "int", "email": "varchar(255)", "age": "int"}}
    cur = {"users": {"id": "int", "age": "varchar(10)", "nick": "varchar(20)"}}
    ch = srs.changed_tables(base, cur)["users"]
    assert ch["breaking"] is True
    # email 삭제 + age 타입변경만 파괴형. nick 추가는 담기지 않는다.
    assert set(ch["breaking_ids"]) == {"email", "age"}
    assert "컬럼 삭제" in ch["breaking_ids"]["email"]
    assert "컬럼 타입 변경" in ch["breaking_ids"]["age"]


def test_changed_tables_breaking_ids_for_dropped_table_is_table_name():
    ch = srs.changed_tables({"legacy": {"id": "int"}}, {})["legacy"]
    assert set(ch["breaking_ids"]) == {"legacy"}


def test_changed_tables_additive_has_no_breaking_ids():
    ch = srs.changed_tables({"users": {"id": "int"}},
                            {"users": {"id": "int", "email": "varchar(255)"}})["users"]
    assert ch["breaking"] is False
    assert ch["breaking_ids"] == {}


def test_changed_tables_reorder_no_change():
    # 같은 컬럼·타입(dict는 순서 무관) → 변경으로 잡히지 않음
    base = {"users": {"id": "int", "email": "varchar(255)"}}
    cur = {"users": {"email": "varchar(255)", "id": "int"}}
    assert srs.changed_tables(base, cur) == {}


# ---------- referenced_source_identifiers (fail-safe / 위어어링) ----------

def _fake_clone_ok(monkeypatch):
    from app.services.isolated_git_service import IsolatedGitService
    monkeypatch.setattr(IsolatedGitService, "_clone_repo", lambda self, url, d, b=None: True)


def _fake_grep(monkeypatch, stdout, returncode):
    from types import SimpleNamespace as NS
    def fake_run(cmd, capture_output=True, text=True, timeout=None):
        return NS(stdout=stdout, stderr="", returncode=returncode)
    monkeypatch.setattr(srs.subprocess, "run", fake_run)


@pytest.mark.asyncio
async def test_referenced_source_identifiers_failsafe_on_clone_fail(monkeypatch):
    from app.services.isolated_git_service import IsolatedGitService
    monkeypatch.setattr(IsolatedGitService, "_clone_repo", lambda self, url, d, b=None: False)
    admin = SimpleNamespace(id=81, repository_url="u", repository_branch="dev")
    out = await srs.referenced_source_identifiers(admin, {"users", "logs"})
    assert out == {"users", "logs"}  # clone 실패 → fail-safe 전체 참조


@pytest.mark.asyncio
async def test_referenced_source_identifiers_grep_found_some(monkeypatch):
    _fake_clone_ok(monkeypatch)
    _fake_grep(monkeypatch, stdout="users\nusers\n", returncode=0)  # grep 찾음
    admin = SimpleNamespace(id=81, repository_url="u", repository_branch="dev")
    out = await srs.referenced_source_identifiers(admin, {"users", "logs"})
    assert out == {"users"}  # 찾은 것만, logs는 제외


@pytest.mark.asyncio
async def test_referenced_source_identifiers_grep_found_none_is_unreferenced(monkeypatch):
    # ★ 회귀 방지: grep 정상 실행(rc=1) + 빈 결과 → 빈 set(미참조). 전체 참조로 보면 안 됨.
    _fake_clone_ok(monkeypatch)
    _fake_grep(monkeypatch, stdout="", returncode=1)  # grep 못 찾음(정상)
    admin = SimpleNamespace(id=81, repository_url="u", repository_branch="dev")
    out = await srs.referenced_source_identifiers(admin, {"orders"})
    assert out == set()  # 미참조 → 빈 set (버그였다면 {"orders"} 반환)


@pytest.mark.asyncio
async def test_referenced_source_identifiers_failsafe_on_grep_error(monkeypatch):
    _fake_clone_ok(monkeypatch)
    _fake_grep(monkeypatch, stdout="", returncode=2)  # grep 실행 오류
    admin = SimpleNamespace(id=81, repository_url="u", repository_branch="dev")
    out = await srs.referenced_source_identifiers(admin, {"users", "logs"})
    assert out == {"users", "logs"}  # grep 오류 → fail-safe 전체 참조


@pytest.mark.asyncio
async def test_referenced_source_identifiers_empty_input():
    out = await srs.referenced_source_identifiers(SimpleNamespace(id=1), set())
    assert out == set()


# ---------- _propagate_schema_change_to_admins ----------

async def _seed(maker, owner_admin=False):
    async with maker() as db:
        owner = Project(name="src", project_type=ProjectType.web, repository_url="u",
                        is_active=True, db_source_project_id=(999 if owner_admin else None))
        db.add(owner)
        await db.commit()
        await db.refresh(owner)
        admin = Project(name="adm", project_type=ProjectType.web, repository_url="u",
                        repository_branch="dev", is_active=True, db_source_project_id=owner.id)
        db.add(admin)
        await db.commit()
        await db.refresh(admin)
        return owner.id, admin.id


async def _count_sync(maker, admin_id):
    async with maker() as db:
        r = await db.execute(
            select(func.count(Ticket.id))
            .where(Ticket.project_id == admin_id)
            .where(Ticket.title.like("[Admin Sync]%"))
        )
        return r.scalar()


async def _close_sync_tickets(maker, admin_id):
    async with maker() as db:
        rows = (await db.execute(
            select(Ticket).where(Ticket.project_id == admin_id)
            .where(Ticket.title.like("[Admin Sync]%"))
        )).scalars().all()
        for t in rows:
            t.status = TicketStatus.COMPLETED
        await db.commit()


async def _run(maker, pipeline, owner_id, ticket, monkeypatch):
    # 메서드가 자체 세션(async_session_maker)을 열므로 인메모리 maker로 패치
    monkeypatch.setattr("app.models.database.async_session_maker", maker)
    async with maker() as db:
        owner = (await db.execute(select(Project).where(Project.id == owner_id))).scalar_one()
    await pipeline._propagate_schema_change_to_admins(ticket, owner)


def _patch_snapshot(monkeypatch, holder):
    async def fake_struct(pid):
        return holder["v"]
    monkeypatch.setattr(srs, "snapshot_struct", fake_struct)


def _patch_referenced(monkeypatch, refset):
    """refset = 어드민이 참조하는 **식별자**(컬럼명 / 삭제된 테이블명) 집합."""
    async def fake_ref(admin, identifiers):
        return {i for i in identifiers if i in refset}
    monkeypatch.setattr(srs, "referenced_source_identifiers", fake_ref)


@pytest.mark.asyncio
async def test_breaking_referenced_change_creates_ticket(sm, tmp_path, monkeypatch):
    monkeypatch.setattr(pcp, "_SCHEMA_SNAPSHOT_DIR", str(tmp_path))
    owner_id, admin_id = await _seed(sm)
    pipeline = pcp.PostCommitPipeline()
    cur = {"v": {"users": {"id": "int", "email": "varchar(255)"}}}
    _patch_snapshot(monkeypatch, cur)
    _patch_referenced(monkeypatch, {"email"})  # 삭제될 컬럼을 어드민이 참조

    # 1) 첫 실행 → 베이스라인만, 0
    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)
    assert await _count_sync(sm, admin_id) == 0

    # 2) 컬럼 삭제(파괴형) + 참조됨 → 1
    cur["v"] = {"users": {"id": "int"}}
    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)
    assert await _count_sync(sm, admin_id) == 1


@pytest.mark.asyncio
async def test_additive_change_no_ticket(sm, tmp_path, monkeypatch):
    monkeypatch.setattr(pcp, "_SCHEMA_SNAPSHOT_DIR", str(tmp_path))
    owner_id, admin_id = await _seed(sm)
    pipeline = pcp.PostCommitPipeline()
    cur = {"v": {"users": {"id": "int"}}}
    _patch_snapshot(monkeypatch, cur)
    _patch_referenced(monkeypatch, {"email"})  # 참조해도 추가형이면 무티켓

    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)  # baseline
    cur["v"] = {"users": {"id": "int", "email": "varchar(255)"}}  # 컬럼 추가
    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)
    assert await _count_sync(sm, admin_id) == 0


@pytest.mark.asyncio
async def test_new_table_no_ticket(sm, tmp_path, monkeypatch):
    monkeypatch.setattr(pcp, "_SCHEMA_SNAPSHOT_DIR", str(tmp_path))
    owner_id, admin_id = await _seed(sm)
    pipeline = pcp.PostCommitPipeline()
    cur = {"v": {"users": {"id": "int"}}}
    _patch_snapshot(monkeypatch, cur)
    _patch_referenced(monkeypatch, {"users", "logs"})

    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)  # baseline
    cur["v"] = {"users": {"id": "int"}, "logs": {"id": "int"}}  # 신규 테이블
    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)
    assert await _count_sync(sm, admin_id) == 0


@pytest.mark.asyncio
async def test_breaking_unreferenced_change_no_ticket(sm, tmp_path, monkeypatch):
    monkeypatch.setattr(pcp, "_SCHEMA_SNAPSHOT_DIR", str(tmp_path))
    owner_id, admin_id = await _seed(sm)
    pipeline = pcp.PostCommitPipeline()
    cur = {"v": {"orders": {"id": "int", "amount": "int"}}}
    _patch_snapshot(monkeypatch, cur)
    _patch_referenced(monkeypatch, set())  # 어드민이 orders를 참조하지 않음

    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)  # baseline
    cur["v"] = {"orders": {"id": "int"}}  # amount 삭제(파괴형)지만 미참조
    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)
    assert await _count_sync(sm, admin_id) == 0


@pytest.mark.asyncio
async def test_dropped_table_referenced_creates_ticket(sm, tmp_path, monkeypatch):
    monkeypatch.setattr(pcp, "_SCHEMA_SNAPSHOT_DIR", str(tmp_path))
    owner_id, admin_id = await _seed(sm)
    pipeline = pcp.PostCommitPipeline()
    cur = {"v": {"users": {"id": "int"}, "legacy": {"id": "int"}}}
    _patch_snapshot(monkeypatch, cur)
    _patch_referenced(monkeypatch, {"legacy"})

    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)  # baseline
    cur["v"] = {"users": {"id": "int"}}  # legacy 테이블 삭제(파괴형)+참조
    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)
    assert await _count_sync(sm, admin_id) == 1


@pytest.mark.asyncio
async def test_lifecycle_coalesce_with_breaking(sm, tmp_path, monkeypatch):
    monkeypatch.setattr(pcp, "_SCHEMA_SNAPSHOT_DIR", str(tmp_path))
    owner_id, admin_id = await _seed(sm)
    pipeline = pcp.PostCommitPipeline()
    cur = {"v": {"users": {"id": "int", "email": "varchar(255)", "name": "varchar(50)"}}}
    _patch_snapshot(monkeypatch, cur)
    _patch_referenced(monkeypatch, {"email", "name"})

    # 1) baseline
    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)
    assert await _count_sync(sm, admin_id) == 0

    # 2) email 삭제(파괴형) → 1
    cur["v"] = {"users": {"id": "int", "name": "varchar(50)"}}
    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)
    assert await _count_sync(sm, admin_id) == 1

    # 3) 무변경 → 1
    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)
    assert await _count_sync(sm, admin_id) == 1

    # 4) name 삭제(또 파괴형)지만 열린 sync 있음 → 보류, baseline 미전진
    cur["v"] = {"users": {"id": "int"}}
    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)
    assert await _count_sync(sm, admin_id) == 1

    # 5) 열린 sync 닫고 재실행(추가 변경 없음) → 보류됐던 변경분이 새 티켓으로 → 2
    await _close_sync_tickets(sm, admin_id)
    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)
    assert await _count_sync(sm, admin_id) == 2


@pytest.mark.asyncio
async def test_chain_prevention_admin_sync_ticket(sm, tmp_path, monkeypatch):
    monkeypatch.setattr(pcp, "_SCHEMA_SNAPSHOT_DIR", str(tmp_path))
    owner_id, admin_id = await _seed(sm)
    pipeline = pcp.PostCommitPipeline()
    calls = {"n": 0}
    async def fake_struct(pid):
        calls["n"] += 1
        return {"x": {"id": "int"}}
    monkeypatch.setattr(srs, "snapshot_struct", fake_struct)

    await _run(sm, pipeline, owner_id, SimpleNamespace(title="[Admin Sync] #1 변경"), monkeypatch)
    assert calls["n"] == 0
    assert await _count_sync(sm, admin_id) == 0


@pytest.mark.asyncio
async def test_skip_when_owner_is_admin(sm, tmp_path, monkeypatch):
    monkeypatch.setattr(pcp, "_SCHEMA_SNAPSHOT_DIR", str(tmp_path))
    owner_id, admin_id = await _seed(sm, owner_admin=True)
    pipeline = pcp.PostCommitPipeline()
    calls = {"n": 0}
    async def fake_struct(pid):
        calls["n"] += 1
        return {"x": {"id": "int"}}
    monkeypatch.setattr(srs, "snapshot_struct", fake_struct)

    await _run(sm, pipeline, owner_id, SimpleNamespace(title="일반"), monkeypatch)
    assert calls["n"] == 0


@pytest.mark.asyncio
async def test_no_dependents_short_circuits(sm, tmp_path, monkeypatch):
    monkeypatch.setattr(pcp, "_SCHEMA_SNAPSHOT_DIR", str(tmp_path))
    pipeline = pcp.PostCommitPipeline()
    async with sm() as db:
        plain = Project(name="plain", project_type=ProjectType.web, repository_url="u", is_active=True)
        db.add(plain)
        await db.commit()
        await db.refresh(plain)
        plain_id = plain.id

    calls = {"n": 0}
    async def fake_struct(pid):
        calls["n"] += 1
        return {"x": {"id": "int"}}
    monkeypatch.setattr(srs, "snapshot_struct", fake_struct)

    await _run(sm, pipeline, plain_id, SimpleNamespace(title="일반"), monkeypatch)
    assert calls["n"] == 0  # 의존 어드민 없음 → introspection 비용도 없음


# ---------- 회귀: 판정 단위는 테이블이 아니라 컬럼 (#3378·#3381·#3385) ----------

@pytest.mark.asyncio
async def test_unreferenced_column_on_referenced_table_no_ticket(sm, tmp_path, monkeypatch):
    """어드민이 그 **테이블**은 쓰지만 바뀐 **컬럼**은 안 쓰면 티켓을 만들지 않는다.

    실측 재현(2026-08-16~17): p71 은 `elderly_persons` 에서 조인키만 읽는데
    무관한 컬럼 변경으로 [Admin Sync] 3건이 발화해 전부 '고칠 것 없음'으로 끝났다.
    """
    monkeypatch.setattr(pcp, "_SCHEMA_SNAPSHOT_DIR", str(tmp_path))
    owner_id, admin_id = await _seed(sm)
    pipeline = pcp.PostCommitPipeline()
    cur = {"v": {"elderly_persons": {"id": "int", "assigned_user_id": "int",
                                     "intake_memo": "text"}}}
    _patch_snapshot(monkeypatch, cur)
    # 어드민은 테이블명과 조인키만 참조한다(intake_memo 는 코드 어디에도 없다).
    _patch_referenced(monkeypatch, {"elderly_persons", "assigned_user_id", "id"})

    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)  # baseline
    cur["v"] = {"elderly_persons": {"id": "int", "assigned_user_id": "int"}}  # intake_memo 삭제
    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)
    assert await _count_sync(sm, admin_id) == 0

    # 반대로 조인키가 사라지면 그대로 발화해야 한다(안전망은 살아 있다).
    cur["v"] = {"elderly_persons": {"id": "int"}}
    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)
    assert await _count_sync(sm, admin_id) == 1


@pytest.mark.asyncio
async def test_ticket_body_lists_only_referenced_identifiers(sm, tmp_path, monkeypatch):
    """한 테이블에서 여러 컬럼이 깨져도 **참조되는 줄만** 티켓 본문에 실린다."""
    monkeypatch.setattr(pcp, "_SCHEMA_SNAPSHOT_DIR", str(tmp_path))
    owner_id, admin_id = await _seed(sm)
    pipeline = pcp.PostCommitPipeline()
    cur = {"v": {"users": {"id": "int", "email": "varchar(255)",
                           "memo": "text", "note": "text"}}}
    _patch_snapshot(monkeypatch, cur)
    _patch_referenced(monkeypatch, {"email"})

    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)  # baseline
    cur["v"] = {"users": {"id": "int"}}  # email/memo/note 3개 삭제
    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)

    async with sm() as db:
        t = (await db.execute(
            select(Ticket).where(Ticket.project_id == admin_id)
            .where(Ticket.title.like("[Admin Sync]%"))
        )).scalars().one()
    assert "email" in t.description
    assert "memo" not in t.description
    assert "note" not in t.description


@pytest.mark.asyncio
async def test_breaking_without_ids_falls_back_to_table_and_keeps_summary(sm, tmp_path, monkeypatch):
    """파괴형인데 식별자가 비면 테이블명으로 폴백하되 **변경 내용은 유지**한다.

    현재 `changed_tables` 로는 도달 불가능한 방어 경로다. 여기서 조용히 건너뛰면 진짜
    파괴형 변경이 소리 없이 사라지고(이 기능이 막으려는 것 자체), 폴백 줄을 자체 문구로
    쓰면 티켓에서 '무엇이 바뀌었는지'가 사라진다(리뷰 #219 M4).
    """
    monkeypatch.setattr(pcp, "_SCHEMA_SNAPSHOT_DIR", str(tmp_path))
    owner_id, admin_id = await _seed(sm)
    pipeline = pcp.PostCommitPipeline()
    cur = {"v": {"legacy": {"id": "int"}, "keep": {"id": "int"}}}
    _patch_snapshot(monkeypatch, cur)
    _patch_referenced(monkeypatch, {"legacy"})

    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)  # baseline

    # breaking=True 인데 breaking_ids 가 빈 응답을 강제한다.
    monkeypatch.setattr(srs, "changed_tables", lambda b, c: {
        "legacy": {"breaking": True,
                   "summary": ["테이블 삭제: `legacy`"],
                   "breaking_ids": {}},
    })
    cur["v"] = {"keep": {"id": "int"}}  # 빈 스냅샷은 조회 실패로 간주돼 조기 return 된다
    await _run(sm, pipeline, owner_id, SimpleNamespace(title="기능"), monkeypatch)

    async with sm() as db:
        t = (await db.execute(
            select(Ticket).where(Ticket.project_id == admin_id)
            .where(Ticket.title.like("[Admin Sync]%"))
        )).scalars().one()
    assert "테이블 삭제: `legacy`" in t.description
