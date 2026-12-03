"""Project delete vs deploy (2026-10-09 review): one at a time per project, and a deploy only for
a project that still exists. Plus: the schema drop is retried, and the browser-test cleanup takes
the rows that point at what it deleted."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.services import local_app_db
from app.services import local_deploy_service as lds


def _lock(held: bool):
    @asynccontextmanager
    async def lock(project_id):
        yield held
    return lock


def _patched_deploy(monkeypatch, *, held=True, exists=True):
    calls = []

    async def _deploy(self, project_id, *a, **k):
        calls.append(project_id)
        return {"success": True}

    async def _exists(project_id):
        return exists
    monkeypatch.setattr(lds, "project_lifecycle_lock", _lock(held))
    monkeypatch.setattr(lds, "_project_exists", _exists)
    monkeypatch.setattr(lds.LocalDeployService, "_deploy", _deploy)
    return calls


def test_a_deploy_runs_under_the_lock_for_an_existing_project(monkeypatch):
    calls = _patched_deploy(monkeypatch)
    assert asyncio.run(lds.local_deploy_service.deploy(7, "p", "web", "r", "c"))["success"]
    assert calls == [7]


def test_a_deploy_while_a_delete_holds_the_lock_is_refused(monkeypatch):
    calls = _patched_deploy(monkeypatch, held=False)
    res = asyncio.run(lds.local_deploy_service.deploy(7, "p", "web", "r", "c"))
    assert not res["success"] and "in progress" in res["error"] and calls == []


def test_a_deploy_of_a_deleted_project_is_refused(monkeypatch):
    """The window the review found: the delete checked for a deployment, then a deploy began."""
    calls = _patched_deploy(monkeypatch, exists=False)
    res = asyncio.run(lds.local_deploy_service.deploy(7, "p", "web", "r", "c"))
    assert res == {"success": False, "error": "project deleted"} and calls == []


def test_the_delete_is_refused_while_a_deploy_holds_the_lock(monkeypatch):
    from fastapi import HTTPException
    from app.api import projects as api

    class _Db:
        n = 0

        async def execute(self, *a, **k):
            self.n += 1
            return SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(name="p"), all=lambda: [])

    reached = []

    async def locked(*a, **k):
        reached.append(1)
    monkeypatch.setattr(lds, "project_lifecycle_lock", _lock(False))
    monkeypatch.setattr(api, "_delete_project_locked", locked)
    with pytest.raises(HTTPException) as e:
        asyncio.run(api.delete_project(7, db=_Db()))
    assert e.value.status_code == 409 and not reached


def _real_mysql():
    """The suite points MYSQL_* at a fake password on purpose (conftest) — the two real-DB tests
    below run only with FACTORY_TEST_MYSQL_PASSWORD (and optional _HOST/_USER/_PORT) set."""
    import os
    pw = os.environ.get("FACTORY_TEST_MYSQL_PASSWORD")
    if not pw:
        pytest.skip("FACTORY_TEST_MYSQL_PASSWORD not set (real MySQL test)")
    return dict(host=os.environ.get("FACTORY_TEST_MYSQL_HOST", "127.0.0.1"),
                port=int(os.environ.get("FACTORY_TEST_MYSQL_PORT", "3306")),
                user=os.environ.get("FACTORY_TEST_MYSQL_USER", "root"), password=pw)


def test_the_mysql_lock_admits_one_holder_per_project(monkeypatch):
    """The real GET_LOCK, each holder on its own connection (ticket_claim.claim_lock)."""
    from urllib.parse import quote_plus
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    cfg = _real_mysql()

    async def run():
        engine = create_async_engine(
            f"mysql+aiomysql://{cfg['user']}:{quote_plus(cfg['password'])}@{cfg['host']}:{cfg['port']}/")
        monkeypatch.setattr(lds, "async_session_maker", async_sessionmaker(engine, class_=AsyncSession))
        try:
            async with lds.project_lifecycle_lock(990001) as first:
                async with lds.project_lifecycle_lock(990001) as second:
                    async with lds.project_lifecycle_lock(990002) as other:
                        inner = (first, second, other)
            async with lds.project_lifecycle_lock(990001) as again:       # released on exit
                return inner, again
        finally:
            await engine.dispose()
    assert asyncio.run(run()) == ((True, False, True), True)


def test_the_lock_fails_closed_when_the_db_is_unreachable(monkeypatch):
    """Review: claim_lock's "could not lock = go ahead" silently re-opened the race."""
    class _Engine:
        async def connect(self):
            raise OSError("pool exhausted")
    monkeypatch.setattr(lds, "async_session_maker", SimpleNamespace(kw={"bind": _Engine()}))

    async def run():
        async with lds.project_lifecycle_lock(7) as held:
            return held
    assert asyncio.run(run()) is False


def test_a_delete_during_a_real_deploy_lock_is_refused(monkeypatch):
    """End to end on the real GET_LOCK: a deploy holds it (another connection), the delete 409s."""
    from urllib.parse import quote_plus
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.api import projects as api

    cfg = _real_mysql()

    class _Db:
        async def execute(self, *a, **k):
            return SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(name="p"), all=lambda: [])

    reached = []

    async def locked(*a, **k):
        reached.append(1)
    monkeypatch.setattr(api, "_delete_project_locked", locked)

    async def run():
        engine = create_async_engine(
            f"mysql+aiomysql://{cfg['user']}:{quote_plus(cfg['password'])}@{cfg['host']}:{cfg['port']}/")
        monkeypatch.setattr(lds, "async_session_maker", async_sessionmaker(engine, class_=AsyncSession))
        try:
            async with lds.project_lifecycle_lock(990003) as deploying:
                assert deploying
                try:
                    await api.delete_project(990003, db=_Db())
                except HTTPException as e:
                    during = e.status_code
            await api.delete_project(990003, db=_Db())          # after the deploy: goes through
            return during
        finally:
            await engine.dispose()
    assert asyncio.run(run()) == 409 and reached == [1]


# ---------------------------------------------------------------- schema drop retry ----

def test_the_schema_drop_is_retried(monkeypatch):
    monkeypatch.setenv("CD_MODE", "local")
    monkeypatch.delenv("FACTORY_COOLIFY_ENABLED", raising=False)
    monkeypatch.setattr(local_app_db, "_applied", {"DB_HOST": "h", "DB_PORT": "3306", "DB_USER": "u", "DB_PASSWORD": "p"})
    monkeypatch.setattr(local_app_db, "DROP_RETRY_DELAYS", (0, 0))
    attempts, dropped = [], []

    class _Cur:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, sql, params=None):
            if sql.startswith("DROP"):
                dropped.append(sql)

        async def fetchall(self):
            return []

    class _Conn:
        def cursor(self):
            return _Cur()

        async def commit(self):
            pass

        def close(self):
            pass

    async def connect(**k):
        attempts.append(1)
        if len(attempts) < 3:
            raise OSError("connection reset")
        return _Conn()
    import aiomysql
    monkeypatch.setattr(aiomysql, "connect", connect)
    assert asyncio.run(local_app_db.drop_project_db(42)) is True
    assert len(attempts) == 3 and dropped == ["DROP DATABASE IF EXISTS `p42_db`"]


def test_the_schema_drop_gives_up_after_three_attempts(monkeypatch, caplog):
    monkeypatch.setenv("CD_MODE", "local")
    monkeypatch.delenv("FACTORY_COOLIFY_ENABLED", raising=False)
    monkeypatch.setattr(local_app_db, "_applied", {"DB_HOST": "h", "DB_PORT": "3306", "DB_USER": "u", "DB_PASSWORD": "p"})
    monkeypatch.setattr(local_app_db, "DROP_RETRY_DELAYS", (0, 0))
    attempts = []

    async def connect(**k):
        attempts.append(1)
        raise OSError("down")
    import aiomysql
    monkeypatch.setattr(aiomysql, "connect", connect)
    assert asyncio.run(local_app_db.drop_project_db(42)) is False
    assert len(attempts) == 3 and "drop it by hand" in caplog.text


# ---------------------------------------------------------------- browser-test child rows ----

def test_child_column_names():
    from app.services.browser_test_service import BrowserTestService as B
    assert {"memo_id", "memoId"} <= set(B._child_column_names("memos"))
    assert "category_id" in B._child_column_names("categories")
    assert "order_item_id" in B._child_column_names("order_items")
    assert "orderItemId" in B._child_column_names("order_items")
    assert "box_id" in B._child_column_names("boxes")


_SCHEMA = "factory_test_child_cleanup"


@pytest.fixture
def scratch_db():
    """A throwaway schema on the local MySQL — the cleanup runs real information_schema queries."""
    import aiomysql

    cfg = _real_mysql()

    async def setup():
        conn = await aiomysql.connect(**cfg, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute(f"DROP DATABASE IF EXISTS `{_SCHEMA}`")
            await cur.execute(f"CREATE DATABASE `{_SCHEMA}`")
            await cur.execute(f"USE `{_SCHEMA}`")
            await cur.execute("CREATE TABLE users (id INT PRIMARY KEY, email VARCHAR(100), memo_id INT)")
            await cur.execute("CREATE TABLE memos (id INT PRIMARY KEY, title VARCHAR(100))")
            # convention-only reference (no FK — what the guides produce)
            await cur.execute("CREATE TABLE memo_tags (id INT PRIMARY KEY, memo_id INT, tag VARCHAR(20))")
            # with an owner column
            await cur.execute("CREATE TABLE comments (id INT PRIMARY KEY, memo_id INT, user_id INT)")
            # declared FK under another name
            await cur.execute("CREATE TABLE attachments (id INT PRIMARY KEY, owner_memo INT, "
                              "FOREIGN KEY (owner_memo) REFERENCES memos(id))")
            await cur.execute("CREATE TABLE tag_votes (id INT PRIMARY KEY, memo_tag_id INT)")   # grandchild
            await cur.execute("CREATE TABLE memo_links (memo_id INT, url VARCHAR(50))")          # no id
            await cur.execute("CREATE TABLE m_memo_kinds (id INT PRIMARY KEY, memo_id INT)")     # master
            await cur.execute("INSERT INTO users VALUES (1,'e2e@x',2),(2,'b@x',NULL)")
            await cur.execute("INSERT INTO memos VALUES (1,'real'),(2,'Test e2eabc'),(3,'Test e2eabc')")
            # 10: real, on the real memo. 11: real and OLDER than the snapshot, moved onto a marked
            # memo by an UPDATE (review). 12, 13: made by the run
            await cur.execute("INSERT INTO memo_tags VALUES (10,1,'r'),(11,2,'r'),(12,2,'t'),(13,3,'t')")
            # 50: the E2E account's comment. 51: another user's, on the marked memo, during the run
            await cur.execute("INSERT INTO comments VALUES (50,2,1),(51,2,2)")
            await cur.execute("INSERT INTO attachments VALUES (20,1),(21,2)")
            await cur.execute("INSERT INTO tag_votes VALUES (30,10),(31,12)")
            await cur.execute("INSERT INTO memo_links VALUES (1,'r'),(2,'t')")
            await cur.execute("INSERT INTO m_memo_kinds VALUES (40,2)")
        conn.close()

    asyncio.run(setup())

    async def connect(project_id):
        return await aiomysql.connect(**cfg, db=_SCHEMA)

    yield connect, cfg

    async def teardown():
        conn = await aiomysql.connect(**cfg, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute(f"DROP DATABASE IF EXISTS `{_SCHEMA}`")
        conn.close()
    asyncio.run(teardown())


def test_the_cleanup_takes_rows_pointing_at_what_it_deleted(scratch_db, monkeypatch):
    import aiomysql
    from app.services.browser_test_service import BrowserTestService

    connect, cfg = scratch_db
    monkeypatch.setattr("app.services.db_ops_service.DbOpsService._connect", connect)
    snapshot = {"max_ids": {"memos": 1, "memo_tags": 11, "comments": 49, "attachments": 20, "tag_votes": 30,
                            "m_memo_kinds": 39},
                "owner_columns": {"comments": "user_id"}, "owner_account_table": {"comments": "users"},
                "account_ids": {"users": 1}, "text_columns": {"memos": ["title"]}, "marker": "e2eabc"}
    asyncio.run(BrowserTestService()._cleanup_test_data(1, snapshot))

    async def left():
        conn = await aiomysql.connect(**cfg, db=_SCHEMA)
        out = {}
        async with conn.cursor() as cur:
            for t, key in (("users", "id"), ("memos", "id"), ("memo_tags", "id"), ("comments", "id"), ("attachments", "id"),
                           ("tag_votes", "id"), ("memo_links", "memo_id"), ("m_memo_kinds", "id")):
                await cur.execute(f"SELECT {key} FROM {t} ORDER BY 1")
                out[t] = [r[0] for r in await cur.fetchall()]
        conn.close()
        return out
    assert asyncio.run(left()) == {
        "users": [1, 2],              # account table: never touched (users.memo_id points at a memo)
        "memos": [1],                 # the marked rows went
        "memo_tags": [10, 11],        # 12, 13 by the memo_id convention; 11 is older than the snapshot
        "comments": [51],             # the E2E account's went; another user's stays
        "attachments": [20],          # by the declared FK
        "tag_votes": [30],            # grandchild via memo_tag_id
        "memo_links": [1, 2],         # no id: cannot be told apart, stays
        "m_memo_kinds": [40],         # master table: never touched
    }
