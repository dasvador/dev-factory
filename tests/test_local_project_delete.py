"""Deleting a project in local mode cleans up what it left behind (measured 2026-10-09 on a TS
end-to-end run: the running app, CI requests, deployment records and p{id}_db all stayed)."""
import asyncio
from types import SimpleNamespace

import pytest

from app.api import projects as api
from app.services import local_app_db


class _Result:
    def __init__(self, obj=None, rows=()):
        self.obj, self.rows = obj, rows

    def scalar_one_or_none(self):
        return self.obj

    def all(self):
        return list(self.rows)

    def scalars(self):
        return SimpleNamespace(all=lambda: [])


class _Session:
    def __init__(self, project):
        self.project, self.sql, self.deleted, self.n = project, [], [], 0

    async def execute(self, stmt, params=None):
        self.n += 1
        self.sql.append(str(stmt))
        if self.n == 1:
            return _Result(self.project)       # the project
        return _Result()                       # dependents / tickets / deletes

    async def delete(self, obj):
        self.deleted.append(obj)

    async def commit(self):
        pass


@pytest.fixture(autouse=True)
def _lifecycle_lock_held(monkeypatch):
    """The delete takes the project's lifecycle lock (real DB, fails closed) — covered by
    tests/test_project_lifecycle_lock.py; these tests are about what the delete does inside it."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def held(project_id):
        yield True
    monkeypatch.setattr("app.services.local_deploy_service.project_lifecycle_lock", held)


@pytest.fixture
def local(monkeypatch):
    calls = []
    monkeypatch.setattr("app.services.deploy_mode.coolify_enabled", lambda: False)
    state = {"row": {"project_id": 42}, "stops": True}

    async def get_row(pid):
        return state["row"]

    async def stop(pid):
        calls.append(("stop", pid))
        return state["stops"]

    async def reader(pid, forget_password=True):
        calls.append(("reader", pid))

    async def drop_db(pid):
        calls.append(("drop_db", pid))
        return True

    async def flutter_caches(pid):
        calls.append(("flutter_caches", pid))
    from app.services.local_deploy_service import local_deploy_service
    monkeypatch.setattr(local_deploy_service, "_get_row", get_row)
    monkeypatch.setattr(local_deploy_service, "stop", stop)
    monkeypatch.setattr(local_app_db, "drop_project_reader", reader)
    monkeypatch.setattr(local_app_db, "drop_project_db", drop_db)
    monkeypatch.setattr("app.services.flutter_host_ci.remove_flutter_caches", flutter_caches)
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def cache_lock(pid):
        yield state.get("cache_free", True)
    monkeypatch.setattr("app.services.flutter_host_ci.flutter_cache_lock", cache_lock)
    return calls, state


def test_local_delete_stops_the_app_and_removes_its_records_and_schema(local):
    calls, _ = local
    project = SimpleNamespace(id=42, name="p")
    db = _Session(project)
    asyncio.run(api.delete_project(42, db))
    assert calls[0] == ("stop", 42)                             # the app first
    assert ("drop_db", 42) in calls and ("reader", 42) in calls
    assert ("flutter_caches", 42) in calls                      # its Flutter CI caches
    sql = "\n".join(db.sql)
    for table in ("ci_test_results", "ci_test_request", "deployments"):
        assert f"DELETE FROM {table}" in sql, table
    assert project in db.deleted


def test_an_app_that_will_not_stop_blocks_the_delete(local):
    """Review: stop() returning False (deploy in progress, another host) was ignored — the DB went
    while the app kept serving and its row kept the port."""
    from fastapi import HTTPException
    calls, state = local
    state["stops"] = False
    project = SimpleNamespace(id=42, name="p")
    db = _Session(project)
    with pytest.raises(HTTPException) as e:
        asyncio.run(api.delete_project(42, db))
    assert e.value.status_code == 409
    assert ("drop_db", 42) not in calls and project not in db.deleted and not any("DELETE" in q for q in db.sql)


def test_a_project_never_deployed_is_deleted_without_a_stop(local):
    calls, state = local
    state["row"] = None
    asyncio.run(api.delete_project(42, _Session(SimpleNamespace(id=42, name="p"))))
    assert ("stop", 42) not in calls and ("drop_db", 42) in calls


def test_drop_project_db_names_one_schema_and_skips_coolify_mode(monkeypatch):
    assert local_app_db.project_db_name("42") == "p42_db"
    with pytest.raises(ValueError):
        local_app_db.project_db_name("42`; DROP DATABASE x; --")
    monkeypatch.setattr("app.services.deploy_mode.coolify_enabled", lambda: True)
    assert asyncio.run(local_app_db.drop_project_db(42)) is False


def test_drop_project_db_says_so_when_the_app_db_was_never_set_up(monkeypatch):
    monkeypatch.setattr("app.services.deploy_mode.coolify_enabled", lambda: False)
    monkeypatch.setattr(local_app_db, "_applied", {})
    assert asyncio.run(local_app_db.drop_project_db(7)) is False


def test_drop_project_db_runs_on_the_apps_db_server_with_test_schemas(monkeypatch):
    """Review: it dropped on the factory's own MySQL even when FACTORY_LOCAL_APP_DB_HOST points the
    apps elsewhere, and reported success."""
    seen = {}

    class Cur:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, sql, args=None):
            seen.setdefault("sql", []).append((sql, args))

        async def fetchall(self):
            return [("p7_t3_test",)]

    class Conn:
        def cursor(self):
            return Cur()

        async def commit(self):
            pass

        def close(self):
            seen["closed"] = True

    async def connect(**kw):
        seen["kw"] = kw
        return Conn()

    import aiomysql
    monkeypatch.setattr(aiomysql, "connect", connect)
    monkeypatch.setattr("app.services.deploy_mode.coolify_enabled", lambda: False)
    monkeypatch.setattr(local_app_db, "_applied", {"DB_HOST": "apps-db", "DB_PORT": "3307",
                                                   "DB_USER": "factory_app", "DB_PASSWORD": "x"})
    assert asyncio.run(local_app_db.drop_project_db(7)) is True
    assert seen["kw"]["host"] == "apps-db" and seen["kw"]["user"] == "factory_app"
    sqls = [s for s, _ in seen["sql"]]
    assert sqls[0].startswith("SHOW DATABASES LIKE") and seen["sql"][0][1] == (r"p7\_t%\_test",)
    assert sqls[1:] == ["DROP DATABASE IF EXISTS `p7_db`", "DROP DATABASE IF EXISTS `p7_t3_test`"]
    assert seen["closed"]


def test_the_delete_takes_the_projects_credentials_and_platform_config(local):
    """Measured 2026-10-09: 25 ps_project_settings rows and an API key of deleted projects."""
    db = _Session(SimpleNamespace(id=42, name="p"))
    asyncio.run(api.delete_project(42, db))
    sql = "\n".join(db.sql)
    for table in api.PROJECT_OWNED_CONFIG_TABLES:
        assert f"DELETE FROM {table} WHERE project_id" in sql, table
    assert "ps_audit_logs" not in sql                          # an audit trail stays


def test_every_project_scoped_platform_table_is_covered():
    """A new ps_* table with a project_id must be added to the delete (or to the kept list)."""
    from app.models.database import Base
    import app.models  # noqa: F401 — registers every model
    kept = {"ps_audit_logs"}
    scoped = {t.name for t in Base.metadata.sorted_tables
              if (t.name.startswith("ps_") or t.name == "project_api_keys") and "project_id" in t.c}
    assert scoped - kept == set(api.PROJECT_OWNED_CONFIG_TABLES)


def test_external_resources_are_logged_before_their_rows_go(local, caplog):
    """Review: the rows were the last record of an S3 bucket / IAM user / EventBridge schedule
    that nothing deprovisions — identifiers are logged (never keys) before the delete."""
    import logging

    class _S(_Session):
        async def execute(self, stmt, params=None):
            s = str(stmt)
            if "FROM ps_storage_accounts" in s and s.startswith("SELECT"):
                self.sql.append(s)
                return _Result(rows=[("prod", "s3", "factory-p42-bucket", "ap-northeast-2", "factory-p42")])
            if "FROM ps_batch_jobs" in s and s.startswith("SELECT"):
                self.sql.append(s)
                return _Result(rows=[("prod", "cleanup", "factory-p42-cleanup")])
            return await super().execute(stmt, params)
    db = _S(SimpleNamespace(id=42, name="p"))
    with caplog.at_level(logging.WARNING, logger="app.api.projects"):
        asyncio.run(api.delete_project(42, db))
    assert "factory-p42-bucket" in caplog.text and "factory-p42" in caplog.text and "factory-p42-cleanup" in caplog.text
    sql = "\n".join(db.sql)
    assert sql.index("FROM ps_storage_accounts WHERE project_id = :project_id AND") < \
        sql.index("DELETE FROM ps_storage_accounts")
    for q, _ in api._EXTERNAL_RESOURCE_QUERIES:
        assert "secret" not in q and "access_key" not in q


def test_a_flutter_cache_in_use_is_not_deleted_from_under_its_build(local):
    """Review: `docker volume rm` refused a volume in use; rmtree does not."""
    calls, state = local
    state["cache_free"] = False
    asyncio.run(api.delete_project(42, _Session(SimpleNamespace(id=42, name="p"))))
    assert ("flutter_caches", 42) not in calls
