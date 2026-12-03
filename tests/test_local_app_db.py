"""Local mode's app database (local_app_db.py) — measured against the local MySQL on 2026-10-03:
the generated user could create/drop `p999_db` and `p999_t1_test`, and was denied the factory DB
(1142), `pxdb`/`p9db` (1044), `mysql.user` (1142) and CREATE USER (1227)."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services import local_app_db as lad


@pytest.fixture(autouse=True)
def _lifecycle_lock_held(monkeypatch):
    """deploy() takes the project's lifecycle lock and checks the project row (both real DB);
    these tests are about what happens inside — tests/test_project_lifecycle_lock.py covers those."""
    from contextlib import asynccontextmanager
    from app.services import local_deploy_service as _lds

    @asynccontextmanager
    async def held(project_id):
        yield True

    async def exists(project_id):
        return True
    monkeypatch.setattr(_lds, "project_lifecycle_lock", held)
    monkeypatch.setattr(_lds, "_project_exists", exists)


@pytest.fixture
def unmanaged(monkeypatch):
    monkeypatch.delenv("FACTORY_LOCAL_APP_DB_USER", raising=False)
    monkeypatch.delenv("FACTORY_LOCAL_APP_DB_PASSWORD", raising=False)


@pytest.fixture
def secrets_table():
    """`platform_secrets` on in-memory SQLite — the real primary key decides the race."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    from app.models.platform_secret import PlatformSecret

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})

    async def create():
        async with engine.begin() as conn:
            await conn.run_sync(PlatformSecret.__table__.create)

    asyncio.run(create())
    return async_sessionmaker(engine, expire_on_commit=False)


def test_grant_patterns_escape_the_underscore():
    """`p%` alone would also match performance_schema (SHOW DATABASES LIKE 'p%' did)."""
    grants = [s for s in lad.grant_statements() if s.startswith("GRANT")]
    assert grants == ["GRANT ALL PRIVILEGES ON `p%\\_db`.* TO 'factory_app'@'%'",
                      "GRANT ALL PRIVILEGES ON `p%\\_t%\\_test`.* TO 'factory_app'@'%'"]


def test_only_the_bound_statements_double_their_percent():
    """Executed with an argument the driver %-formats them; without, `%` stays literal."""
    for sql in lad.grant_statements():
        if "%(pw)s" in sql:
            assert "'%%'" in sql and (sql % {"pw": "'x'"}).count("'%'") == 1
        else:
            assert "%%" not in sql


def test_generated_passwords_satisfy_a_medium_policy():
    for _ in range(200):
        pw = lad._generate_password()
        assert len(pw) >= 8
        assert any(c.isupper() for c in pw) and any(c.islower() for c in pw)
        assert any(c.isdigit() for c in pw) and any(not c.isalnum() for c in pw)
        assert "'" not in pw and '"' not in pw and "\\" not in pw


def test_every_instance_gets_the_same_password_from_the_shared_db(secrets_table):
    """A per-checkout file let main and each worktree flip the ONE server-wide user's password
    on every start (review). The factory DB is shared by all of them."""
    first = asyncio.run(lad.shared_password(secrets_table))
    assert asyncio.run(lad.shared_password(secrets_table)) == first


def test_a_lost_insert_race_reads_the_winners_value(secrets_table, monkeypatch):
    from app.models.platform_secret import PlatformSecret

    async def race():
        async with secrets_table() as db:          # the other instance got there first
            db.add(PlatformSecret(name=lad.SECRET_NAME, value="winner"))
            await db.commit()

    asyncio.run(race())
    assert asyncio.run(lad.shared_password(secrets_table)) == "winner"


def test_config_uses_the_factory_server_and_the_app_user(unmanaged):
    with patch.object(lad, "_factory_db", return_value=("127.0.0.1", "3306")), \
         patch.object(lad, "shared_password", AsyncMock(return_value="shared")):
        cfg = asyncio.run(lad.local_app_db_config({}))
    assert cfg == {"DB_HOST": "127.0.0.1", "DB_PORT": "3306", "DB_USER": "factory_app", "DB_PASSWORD": "shared"}


def test_the_server_is_touched_only_when_the_shared_password_does_not_log_in(unmanaged):
    """Re-running ALTER USER on every start is what flipped passwords under running apps."""
    cfg = {"DB_HOST": "h", "DB_PORT": "3306", "DB_USER": "factory_app", "DB_PASSWORD": "pw"}
    with patch.object(lad, "_can_log_in", AsyncMock(return_value=True)), \
         patch("app.models.database.engine") as engine:
        assert asyncio.run(lad.ensure_app_user(cfg)) is True
    engine.connect.assert_not_called()


def test_a_failing_login_creates_and_grants(unmanaged):
    executed = []

    class Cur:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, sql, args=None):
            executed.append((sql, args))

    driver = MagicMock(cursor=lambda: Cur(), commit=AsyncMock())
    raw = MagicMock(driver_connection=driver)
    conn = MagicMock(get_raw_connection=AsyncMock(return_value=raw))
    cm = MagicMock(__aenter__=AsyncMock(return_value=conn), __aexit__=AsyncMock(return_value=False))
    engine = MagicMock(connect=MagicMock(return_value=cm))
    cfg = {"DB_HOST": "h", "DB_PORT": "3306", "DB_USER": "factory_app", "DB_PASSWORD": "pw"}
    with patch.object(lad, "_can_log_in", AsyncMock(return_value=False)), \
         patch("app.models.database.engine", engine):
        assert asyncio.run(lad.ensure_app_user(cfg)) is True
    assert [a for _, a in executed] == [{"pw": "pw"}, {"pw": "pw"}, None, None]
    assert executed[2][0].startswith("GRANT ALL PRIVILEGES ON `p%\\_db`")


def test_an_operator_managed_user_wins_and_is_not_created(monkeypatch):
    env = {"FACTORY_LOCAL_APP_DB_USER": "ops", "FACTORY_LOCAL_APP_DB_PASSWORD": "pw",
           "FACTORY_LOCAL_APP_DB_HOST": "db.local", "FACTORY_LOCAL_APP_DB_PORT": "3307"}
    with patch.object(lad, "_factory_db", return_value=("127.0.0.1", "3306")):
        cfg = asyncio.run(lad.local_app_db_config(env))
    assert cfg == {"DB_HOST": "db.local", "DB_PORT": "3307", "DB_USER": "ops", "DB_PASSWORD": "pw"}
    monkeypatch.setenv("FACTORY_LOCAL_APP_DB_USER", "ops")
    with patch("app.models.database.engine") as engine, patch.object(lad, "_can_log_in", AsyncMock()) as login:
        assert asyncio.run(lad.ensure_app_user(cfg)) is True
    engine.connect.assert_not_called()
    login.assert_not_called()


def test_applying_keeps_the_jwt_and_nextauth_secrets(monkeypatch):
    monkeypatch.setattr(lad, "_applied", {})      # module state must not leak to other tests
    from app.services.cd_client_service import CDClient

    before = dict(CDClient.ENV_CONFIG["dev"])
    try:
        lad.apply_to_env_config({"DB_HOST": "127.0.0.1", "DB_PORT": "3306", "DB_USER": "factory_app", "DB_PASSWORD": "p"})
        dev = CDClient.ENV_CONFIG["dev"]
        assert dev["DB_HOST"] == "127.0.0.1" and dev["DB_USER"] == "factory_app"
        assert dev["JWT_SECRET"] == before["JWT_SECRET"] and dev["NEXTAUTH_SECRET"] == before["NEXTAUTH_SECRET"]
        assert CDClient.ENV_CONFIG["prod"]["DB_HOST"] != "127.0.0.1"          # prod untouched
    finally:
        CDClient.ENV_CONFIG["dev"].clear()
        CDClient.ENV_CONFIG["dev"].update(before)


def test_setup_is_a_no_op_with_coolify(monkeypatch):
    monkeypatch.setenv("CD_MODE", "remote")
    with patch.object(lad, "ensure_app_user", AsyncMock()) as ensure:
        assert asyncio.run(lad.setup()) is None
    ensure.assert_not_called()


def test_app_env_is_empty_until_setup_applied_the_local_server(monkeypatch):
    """Never the dead RDS credentials (review)."""
    monkeypatch.setattr(lad, "_applied", {})
    assert asyncio.run(lad.app_env(245, 4001)) == {}


def test_app_env_matches_what_coolify_injects_for_dev(monkeypatch):
    monkeypatch.setattr(lad, "_applied", {})      # module state must not leak to other tests
    from app.services.cd_client_service import CDClient

    before = dict(CDClient.ENV_CONFIG["dev"])
    try:
        lad.apply_to_env_config({"DB_HOST": "127.0.0.1", "DB_PORT": "3306", "DB_USER": "factory_app", "DB_PASSWORD": "p"})
        env = asyncio.run(lad.app_env(245, 4001))
        assert env["DB_NAME"] == "p245_db" and env["DB_USER"] == "factory_app" and env["DB_HOST"] == "127.0.0.1"
        assert env["NEXTAUTH_URL"] == env["NEXT_PUBLIC_NEXTAUTH_URL"] == "http://localhost:4001"
        assert env["JWT_SECRET"] and env["NEXTAUTH_SECRET"] and env["TZ"] == "Asia/Seoul"
        assert "SOURCE_DB_NAME" not in env
        admin = asyncio.run(lad.app_env(300, 4002, db_source_project_id=245))
        assert admin["SOURCE_DB_NAME"] == "p245_db" and admin["SOURCE_DB_HOST"] == "127.0.0.1"
    finally:
        CDClient.ENV_CONFIG["dev"].clear()
        CDClient.ENV_CONFIG["dev"].update(before)


def test_inside_a_container_every_db_host_is_the_host_gateway():
    import app.services.local_deploy_service as lds

    env = lds._app_container_env({"DB_HOST": "127.0.0.1", "SOURCE_DB_HOST": "localhost",
                                  "RAG_DB_HOST": "rds.example.com"}, 4000)
    assert env["DB_HOST"] == env["SOURCE_DB_HOST"] == "host.docker.internal"
    assert env["RAG_DB_HOST"] == "rds.example.com"


def test_precedence_matches_coolify_project_variables_last(monkeypatch):
    """Coolify sets the platform env first and the project's variables after (a project-set
    NEXTAUTH_URL is respected) — the local deploy does the same."""
    import app.services.local_deploy_service as lds

    svc = lds.LocalDeployService()
    svc.host = "h"
    monkeypatch.setattr(lds, "_platform_env", AsyncMock(return_value={"DB_PASSWORD": "platform", "DB_NAME": "p1_db"}))
    monkeypatch.setattr(svc, "_get_row", AsyncMock(return_value=None))
    monkeypatch.setattr(svc, "stop", AsyncMock(return_value=False))
    monkeypatch.setattr(svc, "_reserve_port", AsyncMock(return_value=(4000, "tok", None)))
    monkeypatch.setattr(svc, "_create_deployment_record", AsyncMock(return_value=1))
    monkeypatch.setattr(svc, "_update_deployment_record", AsyncMock())
    monkeypatch.setattr(svc, "_delete_row", AsyncMock())

    async def clone(*a, **k):
        return None

    monkeypatch.setattr(svc, "_clone_repo", clone)
    install = AsyncMock()           # the merged env is what the install step receives
    monkeypatch.setattr(svc, "_install_deps", install)
    monkeypatch.setattr(lds, "resolve_deploy_backend", AsyncMock(return_value=("local", "t")))
    monkeypatch.setattr(svc, "_start_process", AsyncMock(side_effect=RuntimeError("stop here")))
    asyncio.run(svc.deploy(1, "p1", "web", "repo", "abc", env_vars={"DB_PASSWORD": "project", "X_API_KEY": "k"}))
    env = install.call_args.args[2]
    assert env["DB_PASSWORD"] == "project" and env["X_API_KEY"] == "k" and env["DB_NAME"] == "p1_db"


# ------------------------------------------------------------------ chat / Q&A read-only access ----

from types import SimpleNamespace  # noqa: E402

APP_CFG = {"DB_HOST": "127.0.0.1", "DB_PORT": "3306", "DB_USER": "factory_app", "DB_PASSWORD": "app"}


def test_a_project_reader_is_granted_exactly_its_own_schema():
    grants = [s for s in lad.grant_statements(lad.reader_user(246), lad.RO_PRIVILEGES, (lad.reader_pattern(246),))
              if s.startswith("GRANT")]
    assert grants == ["GRANT SELECT, SHOW VIEW ON `p246\\_db`.* TO 'factory_ro_p246'@'%'"]
    assert lad.reader_secret(246) == "local_app_db_ro_password_p246"
    assert len(lad.reader_user(10**9)) <= 32                       # MySQL user-name limit


def test_setup_makes_no_account_it_only_enables_per_project_readers(unmanaged, monkeypatch):
    monkeypatch.setattr(lad, "_applied_ro", {})
    monkeypatch.setattr(lad, "_reader_base", {})
    monkeypatch.delenv("FACTORY_LOCAL_RO_DB_USER", raising=False)
    with patch.object(lad, "ensure_app_user", AsyncMock()) as ensure, \
         patch.object(lad, "shared_password", AsyncMock()) as pw:
        asyncio.run(lad._setup_read_only(APP_CFG))
    ensure.assert_not_called()
    pw.assert_not_called()
    assert lad._reader_base == {"DB_HOST": "127.0.0.1", "DB_PORT": "3306"} and lad._applied_ro == {}


def test_a_project_reader_is_made_with_its_own_secret_and_pattern(monkeypatch):
    monkeypatch.setattr(lad, "_reader_base", {"DB_HOST": "h", "DB_PORT": "3306"})
    ensure = AsyncMock(return_value=True)
    enforce = AsyncMock(return_value=True)
    with patch.object(lad, "shared_password", AsyncMock(return_value="p-pw")) as pw, \
         patch.object(lad, "ensure_app_user", ensure), patch.object(lad, "_enforce_read_only", enforce):
        cfg = asyncio.run(lad.ensure_project_reader(246))
    assert pw.call_args.kwargs["name"] == "local_app_db_ro_password_p246"
    assert ensure.call_args.kwargs == {"privileges": "SELECT, SHOW VIEW", "patterns": (r"p246\_db",), "managed": False}
    assert enforce.call_args.args[1] == (r"p246\_db",)
    assert cfg == {"DB_HOST": "h", "DB_PORT": "3306", "DB_USER": "factory_ro_p246", "DB_PASSWORD": "p-pw"}


def test_a_reader_that_cannot_be_verified_gives_no_db(monkeypatch):
    monkeypatch.setattr(lad, "_reader_base", {"DB_HOST": "h", "DB_PORT": "3306"})
    with patch.object(lad, "shared_password", AsyncMock(return_value="p-pw")), \
         patch.object(lad, "ensure_app_user", AsyncMock(return_value=True)), \
         patch.object(lad, "_enforce_read_only", AsyncMock(return_value=False)):
        assert asyncio.run(lad.ensure_project_reader(246)) is None
    monkeypatch.setattr(lad, "_reader_base", {})
    assert asyncio.run(lad.ensure_project_reader(246)) is None      # readers not enabled


def test_a_reader_with_another_projects_schema_fails_its_check():
    own = ["GRANT USAGE ON *.* TO `factory_ro_p246`@`%`",
           "GRANT SELECT, SHOW VIEW ON `p246\\_db`.* TO `factory_ro_p246`@`%`"]
    pat = (lad.reader_pattern(246),)
    assert lad.read_only_grants_ok(own, pat)
    assert not lad.read_only_grants_ok(own + ["GRANT SELECT ON `p245\\_db`.* TO `factory_ro_p246`@`%`"], pat)
    assert not lad.read_only_grants_ok(own + ["GRANT SELECT ON `p%\\_db`.* TO `factory_ro_p246`@`%`"], pat)
    # p2460_db must not be covered by p246 — the shared pattern would, the exact one does not
    assert not lad.read_only_grants_ok(["GRANT SELECT ON `p%\\_db`.* TO `x`@`%`"], pat)


def test_an_operator_managed_app_user_without_a_read_only_one_gives_the_chat_no_db(monkeypatch):
    monkeypatch.setattr(lad, "_applied_ro", {"stale": "x"})
    monkeypatch.setenv("FACTORY_LOCAL_APP_DB_USER", "ops")
    monkeypatch.delenv("FACTORY_LOCAL_RO_DB_USER", raising=False)
    asyncio.run(lad._setup_read_only(APP_CFG))
    assert lad._applied_ro == {}


def test_an_operator_provided_read_only_account_is_used_as_is(monkeypatch):
    monkeypatch.setattr(lad, "_applied_ro", {})
    monkeypatch.setenv("FACTORY_LOCAL_RO_DB_USER", "reader")
    monkeypatch.setenv("FACTORY_LOCAL_RO_DB_PASSWORD", "r")
    with patch.object(lad, "ensure_app_user", AsyncMock()) as ensure, \
         patch.object(lad, "_enforce_read_only", AsyncMock()) as enforce, \
         patch.object(lad, "_own_grants", AsyncMock(return_value=RO_GRANTS)):
        asyncio.run(lad._setup_read_only(APP_CFG))
    ensure.assert_not_called()
    enforce.assert_not_called()                         # an operator's account is never repaired
    assert lad._applied_ro["DB_USER"] == "reader"


def test_an_operator_account_that_can_write_gives_the_chat_no_db(monkeypatch):
    # e.g. FACTORY_LOCAL_RO_DB_USER=factory_app by mistake
    monkeypatch.setattr(lad, "_applied_ro", {})
    monkeypatch.setenv("FACTORY_LOCAL_RO_DB_USER", "factory_app")
    monkeypatch.setenv("FACTORY_LOCAL_RO_DB_PASSWORD", "app")
    with patch.object(lad, "_own_grants", AsyncMock(return_value=APP_GRANTS)):
        asyncio.run(lad._setup_read_only(APP_CFG))
    assert lad._applied_ro == {}


# SHOW GRANTS, as the server prints them (values, not the mysql client's escaped display)
RO_GRANTS = ["GRANT USAGE ON *.* TO `factory_ro`@`%`",
             "GRANT SELECT, SHOW VIEW ON `p%\\_db`.* TO `factory_ro`@`%`"]
APP_GRANTS = ["GRANT USAGE ON *.* TO `factory_app`@`%`",
              "GRANT ALL PRIVILEGES ON `p%\\_db`.* TO `factory_app`@`%`"]


@pytest.mark.parametrize("extra", [
    "GRANT INSERT ON `p%\\_db`.* TO `factory_ro`@`%`",                       # a write privilege
    "GRANT SELECT ON `dev_factory`.* TO `factory_ro`@`%`",                    # the factory DB
    "GRANT SELECT ON *.* TO `factory_ro`@`%`",                                 # everything
    "GRANT SELECT ON `p%`.* TO `factory_ro`@`%`",                              # unescaped: performance_schema
    "GRANT SELECT ON `p%\\_db`.* TO `factory_ro`@`%` WITH GRANT OPTION",
    "GRANT `app_role`@`%` TO `factory_ro`@`%`",                                # a role
    "GRANT PROXY ON ``@`` TO `factory_ro`@`%`",
])
def test_anything_beyond_read_only_fails_the_check(extra):
    assert lad.read_only_grants_ok(RO_GRANTS)
    assert not lad.read_only_grants_ok(RO_GRANTS + [extra])


def test_unreadable_grants_fail_the_check():
    assert not lad.read_only_grants_ok(None) and not lad.read_only_grants_ok([])
    assert not lad.read_only_grants_ok(APP_GRANTS)


def _web(pid=246):
    return SimpleNamespace(id=pid, project_type="web")


def test_per_project_chat_access_makes_no_reader_for_an_undeployed_project(monkeypatch):
    monkeypatch.setattr(lad, "_applied_ro", {})
    monkeypatch.setattr(lad, "_reader_base", {"DB_HOST": "h", "DB_PORT": "3306"})
    reader = {"DB_HOST": "h", "DB_PORT": "3306", "DB_USER": "factory_ro_p246", "DB_PASSWORD": "p"}
    with patch.object(lad, "_schema_exists_admin", AsyncMock(return_value=False)), \
         patch.object(lad, "ensure_project_reader", AsyncMock(return_value=reader)) as ensure:
        assert asyncio.run(lad.chat_db_access(_web())) is None
    ensure.assert_not_called()
    with patch.object(lad, "_schema_exists_admin", AsyncMock(return_value=True)), \
         patch.object(lad, "_project_is_live", AsyncMock(return_value=True)), \
         patch.object(lad, "ensure_project_reader", AsyncMock(return_value=reader)):
        info = asyncio.run(lad.chat_db_access(_web()))
    assert (info["user"], info["database"]) == ("factory_ro_p246", "p246_db")
    with patch.object(lad, "_schema_exists_admin", AsyncMock(return_value=True)), \
         patch.object(lad, "_project_is_live", AsyncMock(return_value=True)), \
         patch.object(lad, "ensure_project_reader", AsyncMock(return_value=None)):
        assert asyncio.run(lad.chat_db_access(_web())) is None        # fail-closed


def test_chat_access_needs_web_the_account_and_the_schema(monkeypatch):
    # the operator-provided shared reader path
    ro = {**APP_CFG, "DB_USER": "factory_ro", "DB_PASSWORD": "ro"}
    monkeypatch.setattr(lad, "_reader_base", {})
    monkeypatch.setattr(lad, "_applied_ro", ro)
    with patch.object(lad, "_schema_exists", AsyncMock(return_value=True)):
        info = asyncio.run(lad.chat_db_access(_web()))
        assert info == {"host": "127.0.0.1", "port": "3306", "user": "factory_ro", "password": "ro",
                        "database": "p246_db"}
        assert asyncio.run(lad.chat_db_access(SimpleNamespace(id=1, project_type="mobile"))) is None
        assert asyncio.run(lad.chat_db_access(None)) is None
    with patch.object(lad, "_schema_exists", AsyncMock(return_value=False)):
        assert asyncio.run(lad.chat_db_access(_web())) is None        # never deployed: source-only
    monkeypatch.setattr(lad, "_applied_ro", {})
    assert asyncio.run(lad.chat_db_access(_web())) is None            # no read-only account


def test_the_chat_gets_its_projects_reader_not_the_app_user(unmanaged, monkeypatch):
    # end to end through setup(): the app user is applied to ENV_CONFIG, the chat sees only factory_ro_p246
    monkeypatch.setattr(lad, "_applied_ro", {})
    monkeypatch.setattr(lad, "_reader_base", {})
    monkeypatch.delenv("FACTORY_LOCAL_RO_DB_USER", raising=False)
    monkeypatch.setenv("CD_MODE", "local")
    monkeypatch.delenv("FACTORY_COOLIFY_ENABLED", raising=False)
    pw = {lad.SECRET_NAME: "app-pw", lad.reader_secret(246): "ro-pw"}
    with patch.object(lad, "local_app_db_config", AsyncMock(return_value={**APP_CFG, "DB_PASSWORD": "app-pw"})), \
         patch.object(lad, "ensure_app_user", AsyncMock(return_value=True)), \
         patch.object(lad, "apply_to_env_config"), \
         patch.object(lad, "shared_password", AsyncMock(side_effect=lambda name=lad.SECRET_NAME, **_: pw[name])), \
         patch.object(lad, "_enforce_read_only", AsyncMock(return_value=True)), \
         patch.object(lad, "_schema_exists_admin", AsyncMock(return_value=True)), \
         patch.object(lad, "_project_is_live", AsyncMock(return_value=True)):
        asyncio.run(lad.setup())
        info = asyncio.run(lad.chat_db_access(_web()))
    assert (info["user"], info["password"]) == ("factory_ro_p246", "ro-pw")


class _RecordingCursor:
    def __init__(self, sink):
        self.sink = sink

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, sql, *a):
        self.sink.append(sql)


def _recording_engine(sink):
    raw = SimpleNamespace(driver_connection=SimpleNamespace(
        cursor=lambda: _RecordingCursor(sink), commit=AsyncMock()))

    class _Conn:
        async def __aenter__(self):
            return SimpleNamespace(get_raw_connection=AsyncMock(return_value=raw))

        async def __aexit__(self, *a):
            return False

    return SimpleNamespace(connect=lambda: _Conn())


@pytest.mark.parametrize("mode, dropped", [("remote", False), ("local", True)])
def test_drop_project_reader_drops_only_outside_coolify(monkeypatch, mode, dropped):
    # it must not merely "not raise" — under Coolify no DROP may reach the server at all
    monkeypatch.setenv("CD_MODE", mode)
    monkeypatch.delenv("FACTORY_COOLIFY_ENABLED", raising=False)
    sql = []
    with patch("app.models.database.engine", _recording_engine(sql)), \
         patch("app.models.async_session_maker", MagicMock(side_effect=RuntimeError("no db"))):
        asyncio.run(lad.drop_project_reader(246))
    assert (sql == ["DROP USER IF EXISTS 'factory_ro_p246'@'%'"]) is dropped
    if not dropped:
        assert sql == []


def test_a_changed_admin_source_drops_the_reader_but_keeps_its_password(monkeypatch):
    monkeypatch.setenv("CD_MODE", "local")
    monkeypatch.delenv("FACTORY_COOLIFY_ENABLED", raising=False)
    sql, sessions = [], MagicMock(side_effect=AssertionError("password must survive"))
    with patch("app.models.database.engine", _recording_engine(sql)), \
         patch("app.models.async_session_maker", sessions):
        asyncio.run(lad.drop_project_reader(246, forget_password=False))
    assert sql == ["DROP USER IF EXISTS 'factory_ro_p246'@'%'"]
    sessions.assert_not_called()


@pytest.mark.parametrize("old, sent, validated, dropped", [
    (None, 5, 5, True),        # becomes an admin
    (5, 6, 6, True),           # parent changed
    (5, 0, None, True),        # admin link removed
    (5, 5, 5, False),          # same parent re-saved
    (None, 0, None, False),    # was not an admin, still is not
])
def test_update_project_drops_the_reader_when_the_source_changes(old, sent, validated, dropped):
    # a real update_project call (PR #36 re-review: the old test only grepped the source)
    from app.api import projects
    from app.api.schemas import ProjectUpdate

    project = SimpleNamespace(id=7, name="p", project_type="web", repository_branch="main",
                              repository_url="u", connected_project_id=None, db_source_project_id=old)
    order = []

    class _Result:
        def scalar_one_or_none(self):
            return project

    class _Db:
        async def execute(self, *a, **k):
            return _Result()

        async def commit(self):
            order.append("commit")

        async def refresh(self, obj):
            pass

    async def fake_drop(pid, forget_password=True):
        order.append(("drop", pid, forget_password))

    with patch.object(projects, "_validate_db_source", AsyncMock(return_value=validated)), \
         patch.object(lad, "drop_project_reader", fake_drop):
        asyncio.run(projects.update_project(7, ProjectUpdate(db_source_project_id=sent), db=_Db()))
    assert project.db_source_project_id == validated
    if dropped:
        assert order == ["commit", ("drop", 7, False)]        # after the change lands; keeps the password
    else:
        assert order == ["commit"]


def test_both_entry_points_pick_the_mode(monkeypatch):
    from app.api import questions
    from app.services import conversation_service as cs

    info = {"host": "h", "port": "3306", "user": "factory_ro", "password": "ro", "database": "p246_db"}
    project = SimpleNamespace(id=246, project_type="web", dev_coolify_app_uuid=None)
    monkeypatch.delenv("FACTORY_COOLIFY_ENABLED", raising=False)
    monkeypatch.setenv("CD_MODE", "local")
    with patch.object(lad, "chat_db_access", AsyncMock(return_value=info)):
        assert asyncio.run(questions._resolve_deployed_db_info(project)) == info
        assert asyncio.run(cs.resolve_db_env(project)) == {
            "DB_HOST": "h", "DB_PORT": "3306", "DB_USER": "factory_ro", "DB_PASSWORD": "ro", "DB_NAME": "p246_db"}
    monkeypatch.setenv("CD_MODE", "coolify")
    with patch.object(lad, "chat_db_access", AsyncMock()) as local:
        assert asyncio.run(questions._resolve_deployed_db_info(project)) is None   # no dev app: as before
        assert asyncio.run(cs.resolve_db_env(project)) is None
    local.assert_not_called()



# ------------------------------------------------------------------ the model CLI env ----

def test_the_model_cli_env_keeps_only_what_the_cli_needs():
    from app.services.claude_pty_runtime import model_cli_env

    host = {"PATH": "/bin", "HOME": "/h", "ANTHROPIC_API_KEY": "a", "CLAUDE_CODE_OAUTH_TOKEN": "t",
            "MYSQL_PASSWORD": "root-pw", "FACTORY_LOCAL_APP_DB_PASSWORD": "app-pw", "AWS_SECRET_ACCESS_KEY": "s",
            "AWS_ACCESS_KEY_ID": "k", "TELEGRAM_BOT_TOKEN": "b", "GITHUB_TOKEN": "g", "CLAUDECODE": "1",
            "DB_PASSWORD": "leftover"}
    env = model_cli_env({"DB_USER": "factory_ro_p246", "DB_PASSWORD": "ro"}, base_env=host)
    assert env["PATH"] == "/bin" and env["HOME"] == "/h"
    assert env["ANTHROPIC_API_KEY"] == "a" and env["CLAUDE_CODE_OAUTH_TOKEN"] == "t"
    for secret in ("MYSQL_PASSWORD", "FACTORY_LOCAL_APP_DB_PASSWORD", "AWS_SECRET_ACCESS_KEY", "AWS_ACCESS_KEY_ID",
                   "TELEGRAM_BOT_TOKEN", "GITHUB_TOKEN", "CLAUDECODE"):
        assert secret not in env, secret
    assert env["DB_PASSWORD"] == "ro"                        # only the reader's, never a leftover
    assert model_cli_env(base_env={})["NO_COLOR"] == "1"    # empty base is NOT "inherit everything"
    assert "MYSQL_PASSWORD" not in model_cli_env(base_env={})


def test_the_question_phase_runs_with_the_allowlisted_env(monkeypatch):
    from app.services import claude_service as cs_mod
    from app.services.claude_service import claude_service

    monkeypatch.setenv("MYSQL_PASSWORD", "root-pw")
    monkeypatch.setenv("FACTORY_LOCAL_APP_DB_PASSWORD", "app-pw")
    seen = {}

    class FakeSession:
        def __init__(self, request):
            seen["env"] = request.env

        async def run(self):
            raise RuntimeError("stop")

    with patch.object(cs_mod, "PTYPhaseSession", FakeSession):
        with pytest.raises(RuntimeError):
            asyncio.run(claude_service._run_phase_via_pty(
                phase_name="answer_project_question", prompt="q", model="sonnet", cwd=".",
                session_key="k", extra_env={"DB_NAME": "p246_db"}))
    assert "MYSQL_PASSWORD" not in seen["env"] and "FACTORY_LOCAL_APP_DB_PASSWORD" not in seen["env"]
    assert seen["env"]["DB_NAME"] == "p246_db"
    # other phases are untouched by this change
    with patch.object(cs_mod, "PTYPhaseSession", FakeSession):
        with pytest.raises(RuntimeError):
            asyncio.run(claude_service._run_phase_via_pty(
                phase_name="execute_ticket", prompt="q", model="sonnet", cwd=".", session_key="k2"))
    assert seen["env"].get("MYSQL_PASSWORD") == "root-pw"


def test_the_chat_turn_runs_with_the_allowlisted_env(monkeypatch):
    from app.services import conversation_service as cs

    monkeypatch.setenv("MYSQL_PASSWORD", "root-pw")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "s")
    spawn = AsyncMock(side_effect=RuntimeError("no cli"))
    for code_mode, db_env in ((False, None), (True, {"DB_USER": "factory_ro_p246", "DB_PASSWORD": "ro"})):
        with patch.object(cs, "_referenced_tickets_section", AsyncMock(return_value="")), \
             patch.object(cs, "_build_system_context", AsyncMock(return_value="SYS")), \
             patch.object(cs, "_list_untracked", lambda *a, **kw: set()), \
             patch("app.services.rag_retrieval_service.retrieve_for_context", AsyncMock(return_value=("", []))), \
             patch.object(asyncio, "create_subprocess_exec", spawn):
            async def drain():
                return [ev async for ev in cs.stream_turn(project_id=7, history=[], user_text="q", image_rel_paths=[],
                                                          cwd=".", code_mode=code_mode, db_env=db_env)]
            asyncio.run(drain())
        env = spawn.call_args.kwargs["env"]
        assert env is not None and "MYSQL_PASSWORD" not in env and "AWS_SECRET_ACCESS_KEY" not in env
        assert ("DB_USER" in env) == code_mode


def test_bedrock_style_setups_name_their_extra_env_explicitly():
    from app.services.claude_pty_runtime import model_cli_env

    host = {"PATH": "/bin", "AWS_ACCESS_KEY_ID": "k", "AWS_SECRET_ACCESS_KEY": "s", "AWS_REGION": "r",
            "MYSQL_PASSWORD": "root-pw", "FACTORY_MODEL_ENV_EXTRA": "AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY,AWS_REGION"}
    env = model_cli_env(base_env=host)
    assert (env["AWS_ACCESS_KEY_ID"], env["AWS_SECRET_ACCESS_KEY"], env["AWS_REGION"]) == ("k", "s", "r")
    assert "MYSQL_PASSWORD" not in env


# ------------------------------------------------------------------ PR #33 review follow-ups ----

OWN = "GRANT SELECT, SHOW VIEW ON `p246\\_db`.* TO `factory_ro_p246`@`%`"
USAGE = "GRANT USAGE ON *.* TO `factory_ro_p246`@`%`"
PAT = (r"p246\_db",)


def test_an_account_missing_its_select_is_not_ready():
    # USAGE only: logs in, fails every query with 1142 — the old subset check passed it
    assert lad.read_only_grants_ok([USAGE], PAT)                 # the operator-path check (unchanged)
    assert not lad.reader_grants_exact([USAGE], PAT)
    assert lad.grant_plan([USAGE], PAT)["missing"] == [r"p246\_db"]
    assert not lad.reader_grants_exact([USAGE, "GRANT SELECT ON `p246\\_db`.* TO `factory_ro_p246`@`%`"], PAT)
    assert lad.reader_grants_exact([USAGE, OWN], PAT)
    assert lad.grant_plan(None, PAT) is None


def test_the_plan_revokes_only_the_extras_and_resets_only_what_it_cannot_split():
    plan = lad.grant_plan([USAGE, "GRANT SELECT, INSERT, SHOW VIEW ON `p246\\_db`.* TO `factory_ro_p246`@`%`",
                           "GRANT SELECT ON `p245\\_db`.* TO `factory_ro_p246`@`%`"], PAT)
    assert plan == {"missing": [], "revoke": [("INSERT", "`p246\\_db`.*"), ("SELECT", "`p245\\_db`.*")],
                    "reset": False}
    assert lad.grant_plan([USAGE, "GRANT ALL PRIVILEGES ON `p246\\_db`.* TO `factory_ro_p246`@`%`"], PAT)["reset"]
    assert lad.grant_plan([USAGE, OWN + " WITH GRANT OPTION"], PAT)["reset"]
    assert lad.grant_plan([USAGE, "GRANT `r`@`%` TO `factory_ro_p246`@`%`"], PAT)["reset"]
    # column privileges: "SELECT (`a`, `b`), UPDATE (`a`)" split on commas made a 1064 REVOKE
    # that never self-healed (PR #36 review) — they go to reset, which REVOKE ALL covers
    cols = lad.grant_plan([USAGE, OWN, "GRANT SELECT (`a`, `b`), UPDATE (`a`) ON `p9_db`.`t` TO `factory_ro_p246`@`%`"], PAT)
    assert cols["reset"] and not [r for r in cols["revoke"] if "(" in r[0]]


class _Cur:
    def __init__(self, log):
        self.log = log

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, sql, args=None):
        self.log.append(sql)


def _fake_engine(log):
    class _Raw:
        def __init__(self):
            self.driver_connection = self

        def cursor(self):
            return _Cur(log)

        async def commit(self):
            log.append("COMMIT")

    class _Conn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get_raw_connection(self):
            return _Raw()

    return SimpleNamespace(connect=lambda: _Conn())


def _run_enforce(before, after, patterns=PAT):
    log = []
    grants = AsyncMock(side_effect=[before, after])
    with patch.object(lad, "_own_grants", grants), patch("app.models.database.engine", _fake_engine(log)):
        ok = asyncio.run(lad._enforce_read_only({"DB_USER": "factory_ro_p246"}, patterns))
    return ok, [x for x in log if x != "COMMIT"]


def test_a_missing_select_is_granted_back():
    ok, sql = _run_enforce([USAGE], [USAGE, OWN])
    assert ok and sql == ["GRANT SELECT, SHOW VIEW ON `p246\\_db`.* TO 'factory_ro_p246'@'%'"]


def test_extras_are_revoked_one_by_one_after_the_grant_never_revoke_all():
    before = [USAGE, "GRANT SELECT, INSERT, SHOW VIEW ON `p246\\_db`.* TO `factory_ro_p246`@`%`",
              "GRANT SELECT ON `p245\\_db`.* TO `factory_ro_p246`@`%`"]
    ok, sql = _run_enforce(before, [USAGE, OWN])
    assert ok and not any("REVOKE ALL" in s for s in sql)
    assert sql == ["REVOKE INSERT ON `p246\\_db`.* FROM 'factory_ro_p246'@'%'",
                   "REVOKE SELECT ON `p245\\_db`.* FROM 'factory_ro_p246'@'%'"]


def test_a_repair_that_does_not_take_fails_closed():
    ok, _ = _run_enforce([USAGE], [USAGE])
    assert ok is False


def test_an_admin_projects_reader_also_reads_its_source():
    assert lad.reader_patterns(246, 76) == (r"p246\_db", r"p76\_db")
    assert lad.reader_patterns(246, None) == (r"p246\_db",) == lad.reader_patterns(246, 246)


def _admin(pid=246, src=76):
    return SimpleNamespace(id=pid, project_type="web", db_source_project_id=src)


def test_chat_access_for_an_admin_project_names_the_source_schema(monkeypatch):
    monkeypatch.setattr(lad, "_applied_ro", {})
    monkeypatch.setattr(lad, "_reader_base", {"DB_HOST": "h", "DB_PORT": "3306"})
    reader = {"DB_HOST": "h", "DB_PORT": "3306", "DB_USER": "factory_ro_p246", "DB_PASSWORD": "p"}
    ensure = AsyncMock(return_value=reader)
    with patch.object(lad, "_schema_exists_admin", AsyncMock(return_value=True)), \
         patch.object(lad, "_project_is_live", AsyncMock(return_value=True)), \
         patch.object(lad, "ensure_project_reader", ensure):
        info = asyncio.run(lad.chat_db_access(_admin()))
    assert ensure.call_args.args == (246, 76)
    assert (info["database"], info["source_database"]) == ("p246_db", "p76_db")
    # a source that was never deployed: no name handed out
    with patch.object(lad, "_schema_exists_admin", AsyncMock(side_effect=lambda d: d == "p246_db")), \
         patch.object(lad, "_project_is_live", AsyncMock(return_value=True)), \
         patch.object(lad, "ensure_project_reader", AsyncMock(return_value=reader)):
        assert "source_database" not in asyncio.run(lad.chat_db_access(_admin()))


def test_a_deleted_or_inactive_project_gets_no_reader_made(monkeypatch):
    monkeypatch.setattr(lad, "_applied_ro", {})
    monkeypatch.setattr(lad, "_reader_base", {"DB_HOST": "h", "DB_PORT": "3306"})
    ensure = AsyncMock()
    with patch.object(lad, "_schema_exists_admin", AsyncMock(return_value=True)), \
         patch.object(lad, "_project_is_live", AsyncMock(return_value=False)), \
         patch.object(lad, "ensure_project_reader", ensure):
        assert asyncio.run(lad.chat_db_access(_admin())) is None
    ensure.assert_not_called()


def test_the_source_schema_reaches_both_model_envs(monkeypatch):
    from app.services import conversation_service as cs

    info = {"host": "h", "port": "3306", "user": "factory_ro_p246", "password": "p", "database": "p246_db",
            "source_database": "p76_db"}
    monkeypatch.delenv("FACTORY_COOLIFY_ENABLED", raising=False)
    monkeypatch.setenv("CD_MODE", "local")
    with patch.object(lad, "chat_db_access", AsyncMock(return_value=info)):
        assert asyncio.run(cs.resolve_db_env(_admin()))["SOURCE_DB_NAME"] == "p76_db"


def test_drop_runs_in_local_mode_even_without_readers_enabled(monkeypatch):
    # a reader made earlier must not outlive its project because this process is in operator mode
    monkeypatch.setattr(lad, "_reader_base", {})
    monkeypatch.setenv("CD_MODE", "local")
    monkeypatch.delenv("FACTORY_COOLIFY_ENABLED", raising=False)
    log = []

    class _Sess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, *a, **k):
            log.append("secret-delete")

        async def commit(self):
            pass

    with patch("app.models.database.engine", _fake_engine(log)), \
         patch("app.models.async_session_maker", lambda: _Sess()):
        asyncio.run(lad.drop_project_reader(246))
    assert "DROP USER IF EXISTS 'factory_ro_p246'@'%'" in log and "secret-delete" in log


def test_the_model_env_carries_no_parent_session_identity():
    from app.services.claude_pty_runtime import model_cli_env

    host = {"PATH": "/bin", "CLAUDE_CODE_OAUTH_TOKEN": "t", "CLAUDE_CODE_USE_BEDROCK": "1",
            "CLAUDE_CODE_SESSION_ID": "s", "CLAUDE_CODE_SESSION_ATTENDED": "1",
            "CLAUDE_CODE_MESSAGING_TOKEN": "m", "CLAUDE_CODE_MESSAGING_SOCKET": "/x",
            "CLAUDE_CODE_CHILD_SESSION": "1", "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_EXECPATH": "/c",
            # PR #36 review: ten more that slipped past the deny list (names from the CLI binary)
            "CLAUDE_CODE_REMOTE_SESSION_ID": "r", "CLAUDE_CODE_HOST_SESSION_ID": "h",
            "CLAUDE_CODE_BRIDGE_SESSION_ID": "b", "CLAUDE_CODE_TMUX_SESSION": "t",
            "CLAUDE_CODE_RESUME_FROM_SESSION": "x", "CLAUDE_CODE_TOOL_USE_ID": "u",
            "CLAUDE_CODE_TASK_LIST_ID": "l", "CLAUDE_CODE_MCP_SERVE_AUTH_TOKEN": "a",
            "CLAUDE_CODE_REMOTE": "1", "CLAUDE_CODE_COORDINATOR_MODE": "1",
            "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
            "CLAUDE_CODE_SOME_FUTURE_SESSION_THING": "f"}
    env = model_cli_env(base_env=host)
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "t" and env["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert not [k for k in env if k.startswith("CLAUDE_CODE_") and k not in
                ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK")]


# auth / backend / proxy names the CLI reads — dropping one silently changes how it authenticates
# (PR #36 re-review: ten were missing from the first allowlist)
_AUTH_NAMES = (
    "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
    "CLAUDE_CODE_USE_GATEWAY", "CLAUDE_CODE_GATEWAY_TOKEN",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS", "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD", "CLAUDE_CODE_USE_MANTLE",
    "CLAUDE_CODE_SKIP_ANTHROPIC_AWS_AUTH", "CLAUDE_CODE_SKIP_ANTHROPIC_GOOGLE_CLOUD_AUTH",
    "CLAUDE_CODE_SKIP_MANTLE_AUTH", "CLAUDE_CODE_CERT_STORE", "CLAUDE_CODE_HTTPS_PROXY",
    "CLAUDE_CODE_HTTP_PROXY", "CLAUDE_CODE_PROXY_URL", "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS",
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_BEDROCK_BASE_URL",
    "ANTHROPIC_VERTEX_PROJECT_ID", "ANTHROPIC_FOUNDRY_API_KEY", "ANTHROPIC_IDENTITY_TOKEN", "ANTHROPIC_MODEL",
)
_SESSION_SECRETS = ("ANTHROPIC_SESSION_ID", "ANTHROPIC_WORK_ID", "ANTHROPIC_WORK_SECRET",
                    "ANTHROPIC_WEBHOOK_SIGNING_KEY", "ANTHROPIC_ENVIRONMENT_KEY",
                    "ANTHROPIC_SECRET_PLACEHOLDER_X")


def test_the_model_env_keeps_every_auth_name_and_drops_session_secrets():
    from app.services.claude_pty_runtime import model_cli_env

    env = model_cli_env(base_env={n: "v" for n in _AUTH_NAMES + _SESSION_SECRETS})
    assert sorted(n for n in _AUTH_NAMES if n not in env) == []
    assert sorted(n for n in _SESSION_SECRETS if n in env) == []


def test_the_allowlisted_claude_code_names_exist_in_the_installed_cli():
    # a typo in the allowlist would silently drop that setting — check against the real binary
    import os
    import re
    import shutil

    from app.services.claude_pty_runtime import _MODEL_ENV_CLAUDE_CODE

    exe = shutil.which("claude")
    if not exe:
        pytest.skip("no claude CLI on this machine")
    path = os.path.realpath(exe)
    try:
        data = open(path, "rb").read()
    except OSError:
        pytest.skip("CLI binary unreadable")
    if b"CLAUDE_CODE_OAUTH_TOKEN" not in data:
        pytest.skip("CLI is a wrapper script, not the binary")
    known = set(re.findall(rb"CLAUDE_CODE_[A-Z0-9_]+", data))
    assert sorted(n for n in _MODEL_ENV_CLAUDE_CODE if n.encode() not in known) == []
