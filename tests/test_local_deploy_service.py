"""Tests for LocalDeployService: _resolve_cmd, _build_env, and local deployments as host
services (the `local_deployments` table: port reservation, cross-instance stop, reconcile)."""
import os
import shutil
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.local_deploy_service import (
    _HostApp,
    LocalDeployService,
    _resolve_cmd,
    BASE_PORT,
    MAX_PORT,
)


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


class TestResolveCmd:
    """Test _resolve_cmd Windows compatibility helper."""

    def test_empty_list(self):
        """Empty list returns empty list."""
        assert _resolve_cmd([]) == []

    @patch("shutil.which", return_value="/usr/bin/npm")
    def test_resolves_found_command(self, mock_which):
        """When shutil.which finds the command, replaces first element with full path."""
        result = _resolve_cmd(["npm", "install"])
        assert result == ["/usr/bin/npm", "install"]
        mock_which.assert_called_once_with("npm")

    @patch("shutil.which", return_value=None)
    def test_returns_original_when_not_found(self, mock_which):
        """When shutil.which returns None, returns original list."""
        result = _resolve_cmd(["nonexistent", "arg1"])
        assert result == ["nonexistent", "arg1"]

    @patch("shutil.which", return_value="C:\\Program Files\\node\\npm.cmd")
    def test_windows_cmd_path(self, mock_which):
        """Resolves Windows .cmd paths correctly."""
        result = _resolve_cmd(["npm", "start"])
        assert result == ["C:\\Program Files\\node\\npm.cmd", "start"]

    def test_single_element_list(self):
        """Single element list works correctly."""
        with patch("shutil.which", return_value="/usr/bin/git"):
            result = _resolve_cmd(["git"])
            assert result == ["/usr/bin/git"]


class TestBuildEnv:
    """Test _build_env environment variable construction."""

    def test_no_extra_vars(self):
        """With no extra vars, returns copy of os.environ."""
        service = LocalDeployService()
        env = service._build_env(None)
        assert "PATH" in env  # Basic env var should exist
        # Should be a copy, not the same object
        assert env is not os.environ

    def test_with_extra_vars(self):
        """Extra vars are merged into environment."""
        service = LocalDeployService()
        env = service._build_env({"MY_VAR": "my_value", "ANOTHER": "123"})
        assert env["MY_VAR"] == "my_value"
        assert env["ANOTHER"] == "123"
        assert "PATH" in env

    def test_extra_vars_override_existing(self):
        """Extra vars can override existing env vars."""
        service = LocalDeployService()
        original_path = os.environ.get("PATH", "")
        env = service._build_env({"PATH": "/custom/path"})
        assert env["PATH"] == "/custom/path"
        # Original environ is not modified
        assert os.environ.get("PATH", "") == original_path

    def test_empty_extra_vars(self):
        """Empty dict extra vars returns env without additions."""
        service = LocalDeployService()
        env = service._build_env({})
        # Should still work, no extra vars added
        assert "PATH" in env


class _Table:
    """`local_deployments` on in-memory SQLite — the real unique (host, port) constraint."""

    def __init__(self):
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlalchemy.pool import StaticPool

        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                          connect_args={"check_same_thread": False})
        self.maker = async_sessionmaker(self.engine, expire_on_commit=False)

    async def create(self):
        from app.models.local_deployment import LocalDeployment

        async with self.engine.begin() as conn:
            await conn.run_sync(LocalDeployment.__table__.create)


@pytest.fixture
def table(monkeypatch):
    import asyncio

    import app.services.local_deploy_service as lds

    t = _Table()
    asyncio.run(t.create())
    monkeypatch.setattr(lds, "async_session_maker", t.maker)
    monkeypatch.setattr(lds, "_port_bindable", lambda port: True)
    return t


def _svc(host="host-a"):
    s = LocalDeployService()
    s.host = host
    return s


def _run(coro):
    import asyncio

    return asyncio.run(coro)


class TestPortReservation:
    """Two processes on one host must never hand out the same port — the table decides."""

    def test_first_port_when_nothing_is_deployed(self, table):
        assert _run(_svc()._reserve_port(1, "p1", "/d/1"))[0] == BASE_PORT

    def test_a_port_reserved_by_another_instance_is_skipped(self, table):
        a, b = _svc(), _svc()          # two instances, same host
        assert _run(a._reserve_port(1, "p1", "/d/1"))[0] == BASE_PORT
        assert _run(b._reserve_port(2, "p2", "/d/2"))[0] == BASE_PORT + 1

    def test_another_host_does_not_take_this_hosts_ports(self, table):
        assert _run(_svc("host-a")._reserve_port(1, "p1", "/d/1"))[0] == BASE_PORT
        assert _run(_svc("host-b")._reserve_port(2, "p2", "/d/2"))[0] == BASE_PORT

    def test_a_port_something_else_listens_on_is_skipped(self, table, monkeypatch):
        import app.services.local_deploy_service as lds

        monkeypatch.setattr(lds, "_port_bindable", lambda port: port != BASE_PORT)
        assert _run(_svc()._reserve_port(1, "p1", "/d/1"))[0] == BASE_PORT + 1

    def test_none_when_the_range_is_full(self, table, monkeypatch):
        import app.services.local_deploy_service as lds

        monkeypatch.setattr(lds, "_port_bindable", lambda port: False)
        port, _, err = _run(_svc()._reserve_port(1, "p1", "/d/1"))
        assert port is None and err == "No available ports"


class TestHostServices:
    """Any instance on the host sees, stops and replaces any deployment on it."""

    def _deployed(self, svc, project_id, pid=4242, wd="/d/x"):
        port, token, err = _run(svc._reserve_port(project_id, f"p{project_id}", wd))
        assert port, err
        assert _run(svc._update_row(project_id, token, pid=pid, status="running", deployment_id=7))
        return token

    def test_listing_comes_from_the_table(self, table, monkeypatch):
        import app.services.local_deploy_service as lds

        monkeypatch.setattr(lds, "_group_alive", lambda pid: pid == 4242)
        self._deployed(_svc(), 1, pid=4242)
        self._deployed(_svc(), 2, pid=9999)
        services = _run(_svc().get_running_services())       # a third instance
        assert {s["project_id"]: s["alive"] for s in services} == {1: True, 2: False}
        assert services[0]["deploy_url"].startswith("http://localhost:")

    def test_another_instance_stops_it_by_the_recorded_group(self, table, tmp_path, monkeypatch):
        import app.services.local_deploy_service as lds

        wd = tmp_path / "project_1"
        wd.mkdir()
        self._deployed(_svc(), 1, pid=4242, wd=str(wd))
        monkeypatch.setattr(lds, "_group_in_dir", lambda pgid, d: pgid == 4242 and d == str(wd))
        with patch("os.killpg") as killpg:
            assert _run(_svc().stop(1)) is True
        killpg.assert_called_once()
        assert killpg.call_args.args[0] == 4242            # the group, not getpgid(leader)
        assert _run(_svc()._get_row(1)) is None and not wd.exists()

    def test_a_reused_pid_is_not_killed(self, table, tmp_path, monkeypatch):
        """The pid was recorded hours ago; if no process of that group runs in the
        deployment's directory, it is not ours."""
        import app.services.local_deploy_service as lds

        self._deployed(_svc(), 1, pid=4242, wd=str(tmp_path / "project_1"))
        monkeypatch.setattr(lds, "_group_in_dir", lambda pgid, d: False)
        with patch("os.killpg") as killpg:
            _run(_svc().stop(1))
        killpg.assert_not_called()

    def test_a_deployment_on_another_host_is_left_alone(self, table):
        self._deployed(_svc("host-b"), 1)
        with patch("os.killpg") as killpg:
            assert _run(_svc("host-a").stop(1)) is False
        killpg.assert_not_called()
        assert _run(_svc()._get_row(1)) is not None

    def test_stop_all_covers_every_instances_deployments_on_this_host(self, table, monkeypatch):
        import app.services.local_deploy_service as lds

        monkeypatch.setattr(lds, "_group_in_dir", lambda pgid, d: False)
        self._deployed(_svc(), 1, wd="/d/1")
        self._deployed(_svc(), 2, wd="/d/2")
        self._deployed(_svc("host-b"), 3, wd="/d/3")
        _run(_svc().stop_all())
        assert _run(_svc()._get_row(1)) is None and _run(_svc()._get_row(2)) is None
        assert _run(_svc()._get_row(3)) is not None

    def test_reconcile_drops_dead_reused_and_stale_rows(self, table, monkeypatch):
        import app.services.local_deploy_service as lds

        monkeypatch.setattr(lds, "_group_alive", lambda pid: pid in (1111, 3333))
        monkeypatch.setattr(lds, "_group_in_dir", lambda pgid, d: pgid == 1111)
        self._deployed(_svc(), 1, pid=1111)                 # alive, ours
        self._deployed(_svc(), 2, pid=2222)                 # process gone
        self._deployed(_svc(), 3, pid=3333)                 # alive but a reused pid elsewhere
        _run(_svc()._reserve_port(4, "p4", "/d/4"))         # starting, fresh
        assert _run(_svc().reconcile()) == 2
        assert {s["project_id"] for s in _run(_svc().get_running_services())} == {1, 4}


class TestOneDeployPerProject:
    """A `starting` row is a deploy in progress somewhere: nobody stops it, nobody deploys over
    it. The first version did — a second deploy of the same project deleted the in-flight
    one's row and rmtree'd its directory under its build (live run 01:39:11/12/14)."""

    def test_a_deploy_in_progress_is_not_stopped(self, table, tmp_path):
        wd = tmp_path / "project_1"
        wd.mkdir()
        _run(_svc()._reserve_port(1, "p1", str(wd)))       # in flight elsewhere
        with patch("os.killpg") as killpg:
            assert _run(_svc().stop(1)) is False
        killpg.assert_not_called()
        assert wd.exists() and _run(_svc()._get_row(1))["status"] == "starting"

    def test_a_deploy_in_progress_is_not_deployed_over(self, table):
        _run(_svc()._reserve_port(1, "p1", "/d/1"))
        result = _run(_svc().deploy(1, "p1", "web", "repo", "abc"))
        assert result["success"] is False and "in progress" in result["error"]

    def test_a_stale_starting_row_is_replaceable(self, table, monkeypatch):
        import app.services.local_deploy_service as lds

        _run(_svc()._reserve_port(1, "p1", "/d/1"))
        monkeypatch.setattr(lds, "STARTING_STALE_SECONDS", -1)
        assert _run(_svc().stop(1)) is True
        assert _run(_svc()._get_row(1)) is None

    def test_a_project_conflict_is_not_reported_as_no_ports(self, table):
        """Two deploys racing past the in-progress check: the loser is told why."""
        _run(_svc()._reserve_port(1, "p1", "/d/1"))
        port, token, err = _run(_svc()._reserve_port(1, "p1", "/d/1"))
        assert port is None and "in progress" in err

    def test_writes_are_keyed_by_the_deploys_own_token(self, table):
        _, mine, _ = _run(_svc()._reserve_port(1, "p1", "/d/1"))
        assert _run(_svc()._update_row(1, "someone-elses-token", pid=1)) is False
        _run(_svc()._delete_row(1, "someone-elses-token"))
        assert _run(_svc()._get_row(1))["token"] == mine
        assert _run(_svc()._update_row(1, mine, pid=1)) is True

    def test_a_stale_handle_does_not_hide_the_live_deployment(self, table, tmp_path, monkeypatch):
        """w1 still holds a handle to the app w2 has since replaced: the row's process is the
        live one and must be the one killed."""
        import app.services.local_deploy_service as lds

        w1, w2 = _svc(), _svc()
        old = MagicMock(returncode=None, pid=1000)
        w1._running[1] = {"app": _HostApp(w1, old), "port": 4000, "working_dir": str(tmp_path / "p")}
        # w2 replaced it: the row now names w2's process
        _, token, _ = _run(w2._reserve_port(1, "p1", str(tmp_path / "p")))
        _run(w2._update_row(1, token, pid=2000, status="running"))
        monkeypatch.setattr(lds, "_group_in_dir", lambda pgid, d: pgid == 2000)
        w1._kill_process = MagicMock()
        with patch("os.killpg") as killpg:
            assert _run(w1.stop(1)) is True
        w1._kill_process.assert_not_called()
        assert killpg.call_args.args[0] == 2000


class TestDeployVerifiesItsOwnProcess:
    def _stub(self, svc, monkeypatch, process, healthy=True):
        monkeypatch.setattr(svc, "_create_deployment_record", MagicMock(side_effect=lambda **k: _value(9)))
        monkeypatch.setattr(svc, "_update_deployment_record", MagicMock(side_effect=lambda *a, **k: _noop()))
        monkeypatch.setattr(svc, "_clone_repo", MagicMock(side_effect=lambda *a, **k: _noop()))
        monkeypatch.setattr(svc, "_install_deps", MagicMock(side_effect=lambda *a, **k: _noop()))
        monkeypatch.setattr(svc, "_start_process", MagicMock(side_effect=lambda *a, **k: _value(process)))
        monkeypatch.setattr(svc, "_health_check", MagicMock(side_effect=lambda url: _value(healthy)))
        svc._kill_process = MagicMock()

    def test_a_health_check_answered_by_someone_else_is_a_failure(self, table, monkeypatch):
        """`next start` died with EADDRINUSE, the old app answered on the port — not a deploy."""
        import app.services.local_deploy_service as lds

        svc = _svc()
        self._stub(svc, monkeypatch, MagicMock(returncode=1, pid=5))
        monkeypatch.setattr(lds, "_group_alive", lambda pid: False)
        result = _run(svc.deploy(1, "p1", "web", "repo", "abc"))
        assert result["success"] is False
        assert _run(svc._get_row(1)) is None          # the reserved port is released

    def test_a_server_whose_leader_exited_still_counts(self, table, monkeypatch):
        """`start.sh` that backgrounds the server: the leader exits, the group serves."""
        import app.services.local_deploy_service as lds

        svc = _svc()
        self._stub(svc, monkeypatch, MagicMock(returncode=0, pid=5))
        monkeypatch.setattr(lds, "_group_alive", lambda pid: pid == 5)
        result = _run(svc.deploy(1, "p1", "web", "repo", "abc"))
        assert result["success"] is True
        row = _run(svc._get_row(1))
        assert row["status"] == "running" and row["pid"] == 5

    def test_the_pid_is_recorded_before_the_health_check(self, table, monkeypatch):
        svc = _svc()
        seen = {}

        async def health(url):
            seen["row"] = await svc._get_row(1)
            return False

        self._stub(svc, monkeypatch, MagicMock(returncode=None, pid=77))
        monkeypatch.setattr(svc, "_health_check", health)
        _run(svc.deploy(1, "p1", "web", "repo", "abc"))
        assert seen["row"]["pid"] == 77 and seen["row"]["status"] == "starting"


async def _noop():
    return None


async def _value(v):
    return v


class TestHostedCount:
    def test_counts_this_process_only(self):
        s = LocalDeployService()
        s._running = {1: {}, 2: {}}
        assert s.hosted_count() == 2


class TestHostId:
    def test_an_explicit_host_id_wins(self, monkeypatch):
        """macOS derives the hostname from the network when HostName is unset."""
        import app.services.local_deploy_service as lds

        monkeypatch.setenv("FACTORY_HOST_ID", "my-mac")
        assert lds._host_id() == "my-mac"


class TestKillProcess:
    """Test _kill_process subprocess termination."""

    @pytest.mark.skipif(os.name != "posix", reason="POSIX-only test")
    def test_kill_alive_process_posix(self):
        """Kills the process group: start_new_session made pgid == pid."""
        service = LocalDeployService()
        mock_process = MagicMock(returncode=None, pid=12345)
        with patch("os.killpg") as mock_killpg:
            service._kill_process(mock_process)
        mock_killpg.assert_called_once()
        assert mock_killpg.call_args.args[0] == 12345

    @pytest.mark.skipif(os.name != "nt", reason="Windows-only test")
    def test_kill_alive_process_windows(self):
        """Kills alive process on Windows using taskkill."""
        service = LocalDeployService()
        mock_process = MagicMock()
        mock_process.returncode = None
        mock_process.pid = 12345

        with patch("subprocess.run") as mock_run:
            service._kill_process(mock_process)
            mock_run.assert_called_once()
            call_args = mock_run.call_args[0][0]
            assert "taskkill" in call_args
            assert str(12345) in call_args

    @pytest.mark.skipif(os.name != "posix", reason="POSIX-only test")
    def test_an_exited_leader_still_gets_its_group_killed(self):
        """A `start.sh` that backgrounds the server exits; its session keeps serving."""
        service = LocalDeployService()
        with patch("os.killpg") as mock_killpg:
            service._kill_process(MagicMock(returncode=0, pid=4321))
        assert mock_killpg.call_args.args[0] == 4321

    def test_handles_process_lookup_error(self):
        """Gracefully handles ProcessLookupError on kill (never a real signal in a test)."""
        service = LocalDeployService()
        mock_process = MagicMock(returncode=None, pid=99999)
        if os.name == "nt":
            with patch("subprocess.run", side_effect=ProcessLookupError):
                service._kill_process(mock_process)  # Should not raise
        else:
            with patch("os.killpg", side_effect=ProcessLookupError):
                service._kill_process(mock_process)  # Should not raise


class TestStopService:
    """Test stop method."""

    def test_stop_removes_from_running(self, table):
        """stop() kills this process's own handle and removes the row."""
        service = _svc()
        mock_process = MagicMock(returncode=None, pid=111)
        _, token, _ = _run(service._reserve_port(1, "p1", "/tmp/test_deploy"))
        _run(service._update_row(1, token, pid=111, status="running"))
        service._running = {1: {"app": _HostApp(service, mock_process), "port": 4000, "working_dir": "/tmp/test_deploy"}}
        service._kill_process = MagicMock()

        with patch("pathlib.Path.exists", return_value=False):
            result = _run(service.stop(1))

        assert result is True
        assert 1 not in service._running
        service._kill_process.assert_called_once_with(mock_process)
        assert _run(service._get_row(1)) is None

    def test_stop_nonexistent_returns_false(self, table):
        """stop() returns False for a project nobody deployed."""
        assert _run(_svc().stop(999)) is False

    def test_stop_all(self, table, monkeypatch):
        """stop_all() stops this process's deployments too."""
        import app.services.local_deploy_service as lds

        monkeypatch.setattr(lds, "_group_in_dir", lambda pgid, d: False)
        service = _svc()
        for i in range(3):
            _, token, _ = _run(service._reserve_port(i, f"p{i}", f"/tmp/deploy_{i}"))
            _run(service._update_row(i, token, pid=500 + i, status="running"))
            service._running[i] = {"app": _HostApp(service, MagicMock(returncode=None, pid=500 + i)), "port": 4000 + i,
                                   "working_dir": f"/tmp/deploy_{i}"}
        service._kill_process = MagicMock()

        with patch("pathlib.Path.exists", return_value=False):
            _run(service.stop_all())

        assert len(service._running) == 0
        assert _run(service.get_running_services()) == []


class TestLocalDeployServiceInit:
    """Test LocalDeployService initialization."""

    def test_initial_state(self, table):
        """Service starts with no handles and an empty host listing."""
        service = _svc()
        assert service._running == {}
        assert _run(service.get_running_services()) == []


# ------------------------------------------------------------------ isolation (2026-10-03) ----

import app.services.local_deploy_service as lds  # noqa: E402
from sdk_executor.container import ContainerConfig, ExecResult  # noqa: E402

SECRETS = {"MYSQL_PASSWORD": "x", "GOOGLE_CLIENT_SECRET": "x", "SESSION_SECRET": "x", "RAG_DB_PASSWORD": "x",
           "ANTHROPIC_API_KEY": "x", "CLAUDE_CODE_OAUTH_TOKEN": "x", "AWS_SECRET_ACCESS_KEY": "x"}


class TestHostEnvIsAllowlisted:
    """The app is model-written code; it used to get `os.environ.copy()`."""

    def test_factory_secrets_never_reach_the_app(self, monkeypatch):
        for k, v in SECRETS.items():
            monkeypatch.setenv(k, v)
        env = LocalDeployService()._build_env({"STRIPE_API_KEY": "project-own"})
        assert not set(SECRETS) & set(env)
        assert env["STRIPE_API_KEY"] == "project-own"          # the project's own variables do
        assert "PATH" in env and "HOME" in env                  # what npm/node need to run


class TestBackendSelection:
    def _probe(self, monkeypatch, docker=(True, "29"), image=(True, "")):
        import app.services.ci_sandbox as ci

        monkeypatch.setattr("sdk_executor.container.docker_available", AsyncMock(return_value=docker))
        monkeypatch.setattr(ci, "image_present", AsyncMock(return_value=image))

    def test_web_apps_run_in_a_container_when_docker_answers(self, monkeypatch):
        self._probe(monkeypatch)
        assert _run(lds.resolve_deploy_backend("web", {}))[0] == "container"

    def test_api_projects_stay_on_the_host(self, monkeypatch):
        self._probe(monkeypatch)
        assert _run(lds.resolve_deploy_backend("api", {"FACTORY_DEPLOY_BACKEND": "container"}))[0] == "local"

    def test_auto_falls_back_without_docker_or_image(self, monkeypatch):
        self._probe(monkeypatch, docker=(False, "down"))
        assert _run(lds.resolve_deploy_backend("web", {}))[0] == "local"
        self._probe(monkeypatch, image=(False, "runner image missing"))
        assert _run(lds.resolve_deploy_backend("web", {}))[0] == "local"

    def test_required_container_fails_loudly(self, monkeypatch):
        self._probe(monkeypatch, docker=(False, "down"))
        with pytest.raises(RuntimeError, match="FACTORY_DEPLOY_BACKEND=container"):
            _run(lds.resolve_deploy_backend("web", {"FACTORY_DEPLOY_BACKEND": "container"}))

    def test_local_never_asks_docker(self, monkeypatch):
        probe = AsyncMock()
        monkeypatch.setattr("sdk_executor.container.docker_available", probe)
        assert _run(lds.resolve_deploy_backend("web", {"FACTORY_DEPLOY_BACKEND": "local"}))[0] == "local"
        probe.assert_not_called()


class TestAppContainer:
    def test_env_is_the_projects_plus_what_next_needs(self, monkeypatch):
        for k, v in SECRETS.items():
            monkeypatch.setenv(k, v)
        env = lds._app_container_env({"STRIPE_API_KEY": "s", "DB_HOST": "localhost"}, 4001)
        assert not set(SECRETS) & set(env)
        assert env["STRIPE_API_KEY"] == "s" and env["PORT"] == "4001" and env["HOSTNAME"] == "0.0.0.0"
        assert env["DB_HOST"] == "host.docker.internal"        # the host's DB, seen from inside

    def test_run_args(self, tmp_path):
        wd = str(tmp_path / "project_7")
        a = lds._app_container_args(name="factory-deploy-p7-abc", project_id=7, working_dir=wd, port=4003,
                                    env={"PORT": "4003"}, config=ContainerConfig())
        assert a[a.index("run") + 1] == "-d"
        assert a[a.index("-p") + 1] == "127.0.0.1:4003:4003"     # loopback only
        assert "--read-only" in a and a[a.index("--cap-drop") + 1] == "ALL"
        assert f"{lds.DEPLOY_LABEL}.project=7" in a
        mounts = [a[i + 1] for i, x in enumerate(a) if x == "-v"]
        assert mounts == [f"{wd}:{wd}"]          # NOT the log dir: the app could plant symlinks there
        assert a[-7:] == [ContainerConfig().image, "npx", "next", "start", "-p", "4003", "-H", "0.0.0.0"][-7:]
        assert not any(">>" in x for x in a)       # output goes to `docker logs`, not a host path

    def _exec(self, monkeypatch, label="7", running="true"):
        calls = []

        async def fake(argv, **kw):
            calls.append(list(argv))
            if "inspect" in argv and "{{.State.Running}}" in argv:
                return ExecResult(0, running, "")
            if "inspect" in argv:
                return ExecResult(0 if label is not None else 1, label or "", "")
            return ExecResult(0, "", "")

        monkeypatch.setattr("sdk_executor.container.docker_exec", fake)
        return calls

    def test_remove_checks_the_project_label_first(self, monkeypatch):
        calls = self._exec(monkeypatch, label="7")
        assert _run(lds._remove_container("factory-deploy-p7-abc", 7)) is True
        assert calls[-1][-3:] == ["rm", "-f", "factory-deploy-p7-abc"]

    def test_a_container_of_another_project_is_not_removed(self, monkeypatch):
        calls = self._exec(monkeypatch, label="8")
        assert _run(lds._remove_container("factory-deploy-p7-abc", 7)) is False
        assert not any("rm" in c for c in calls)

    def test_another_instance_stops_a_container_deployment_by_its_row(self, table, monkeypatch):
        calls = self._exec(monkeypatch, label="1")
        _, token, _ = _run(_svc()._reserve_port(1, "p1", "/d/1"))
        _run(_svc()._update_row(1, token, container="factory-deploy-p1-x", status="running"))
        with patch("os.killpg") as killpg:
            assert _run(_svc().stop(1)) is True
        killpg.assert_not_called()
        assert ["rm", "-f", "factory-deploy-p1-x"] == calls[-1][-3:]
        assert _run(_svc()._get_row(1)) is None

    def test_reconcile_removes_a_container_that_is_not_running(self, table, monkeypatch):
        self._exec(monkeypatch, label="1", running="false")
        _, token, _ = _run(_svc()._reserve_port(1, "p1", "/d/1"))
        _run(_svc()._update_row(1, token, container="factory-deploy-p1-x", status="running"))
        assert _run(_svc().reconcile()) == 1

    def test_listing_reports_the_backend_and_container_liveness(self, table, monkeypatch):
        self._exec(monkeypatch, label="1", running="true")
        _, token, _ = _run(_svc()._reserve_port(1, "p1", "/d/1"))
        _run(_svc()._update_row(1, token, container="factory-deploy-p1-x", status="running"))
        s = _run(_svc().get_running_services())[0]
        assert s["backend"] == "container" and s["alive"] is True

    def test_deploy_takes_the_container_path(self, table, monkeypatch):
        svc = _svc()
        monkeypatch.setattr(lds, "resolve_deploy_backend", AsyncMock(return_value=("container", "test")))
        app = lds._ContainerApp("factory-deploy-p1-x", 1)
        app.alive = AsyncMock(return_value=True)
        up = AsyncMock(return_value=app)
        monkeypatch.setattr(svc, "_container_up", up)
        monkeypatch.setattr(svc, "_create_deployment_record", MagicMock(side_effect=lambda **k: _value(9)))
        monkeypatch.setattr(svc, "_update_deployment_record", MagicMock(side_effect=lambda *a, **k: _noop()))
        monkeypatch.setattr(svc, "_clone_repo", MagicMock(side_effect=lambda *a, **k: _noop()))
        monkeypatch.setattr(svc, "_health_check", MagicMock(side_effect=lambda url: _value(True)))
        host_start = MagicMock()
        monkeypatch.setattr(svc, "_start_process", host_start)
        result = _run(svc.deploy(1, "p1", "web", "repo", "abc", env_vars={"K": "v"}))
        assert result["success"] is True
        host_start.assert_not_called()
        row = _run(svc._get_row(1))
        assert row["container"] == "factory-deploy-p1-x" and row["pid"] is None and row["status"] == "running"
        assert up.call_args.args[-1] == {"K": "v"}

    def test_a_stale_container_handle_does_not_hide_the_live_one(self, table, monkeypatch):
        calls = self._exec(monkeypatch, label="1")
        w1, w2 = _svc(), _svc()
        old = lds._ContainerApp("factory-deploy-p1-old", 1)
        old.kill = AsyncMock()
        w1._running[1] = {"app": old, "port": 4000, "working_dir": "/d/1"}
        _, token, _ = _run(w2._reserve_port(1, "p1", "/d/1"))
        _run(w2._update_row(1, token, container="factory-deploy-p1-new", status="running"))
        assert _run(w1.stop(1)) is True
        old.kill.assert_not_called()
        assert calls[-1][-1] == "factory-deploy-p1-new"


# ------------------------------------------------------------------ review follow-ups ----

class TestReviewFollowUps:
    def test_a_log_path_turned_into_a_symlink_is_not_followed(self, tmp_path):
        """Review repro: the app replaced project_<n>.log with a link to a host file and the
        host appended npm output to it."""
        import errno

        victim = tmp_path / "victim.txt"
        victim.write_text("untouched")
        link = tmp_path / "project_7.log"
        link.symlink_to(victim)
        for mode in ("a", "w"):
            with pytest.raises(OSError) as e:
                lds._open_log(link, mode)
            assert e.value.errno == errno.ELOOP
        assert victim.read_text() == "untouched"

    def test_a_failed_docker_run_leaves_no_container(self, table, tmp_path, monkeypatch):
        import app.services.ci_sandbox as ci

        monkeypatch.setattr(ci, "run", AsyncMock(return_value=ci.RunResult(0, "", "")))
        calls = []

        async def fake(argv, **kw):
            calls.append(list(argv))
            if "run" in argv and "-d" in argv:
                return ExecResult(125, "", "port is already allocated")
            if "inspect" in argv:
                return ExecResult(0, "1", "")
            return ExecResult(0, "", "")

        monkeypatch.setattr("sdk_executor.container.docker_exec", fake)
        with pytest.raises(RuntimeError, match="container start failed"):
            _run(_svc()._container_up(1, "tok12345", str(tmp_path), 4000, tmp_path / "p1.log", {}))
        assert any(c[-3:-1] == ["rm", "-f"] for c in calls)

    def test_an_app_that_dies_at_once_fails_fast_with_its_logs(self, table, tmp_path, monkeypatch):
        import app.services.ci_sandbox as ci

        monkeypatch.setattr(ci, "run", AsyncMock(return_value=ci.RunResult(0, "", "")))
        monkeypatch.setattr(lds.asyncio, "sleep", AsyncMock())

        async def fake(argv, **kw):
            if "logs" in argv:
                return ExecResult(0, "Error: Cannot find module 'next'", "")
            if "{{.State.Running}}" in argv:
                return ExecResult(0, "false", "")
            if "inspect" in argv:
                return ExecResult(0, "1", "")
            return ExecResult(0, "cid", "")

        monkeypatch.setattr("sdk_executor.container.docker_exec", fake)
        log = tmp_path / "p1.log"
        with pytest.raises(RuntimeError, match="exited right after starting"):
            _run(_svc()._container_up(1, "tok12345", str(tmp_path), 4000, log, {}))
        assert "Cannot find module 'next'" in log.read_text()

    def _docker_error(self, monkeypatch):
        async def fake(argv, **kw):
            return ExecResult(1, "", "Cannot connect to the Docker daemon")
        monkeypatch.setattr("sdk_executor.container.docker_exec", fake)

    def test_a_docker_error_is_unknown_not_gone(self, monkeypatch):
        self._docker_error(monkeypatch)
        assert _run(lds._container_state("x")) == "unknown"
        assert _run(lds._remove_container("x", 1)) is None

    def test_stop_keeps_the_row_on_a_docker_error(self, table, tmp_path, monkeypatch):
        wd = tmp_path / "project_1"
        wd.mkdir()
        _, token, _ = _run(_svc()._reserve_port(1, "p1", str(wd)))
        _run(_svc()._update_row(1, token, container="factory-deploy-p1-x", status="running"))
        self._docker_error(monkeypatch)
        assert _run(_svc().stop(1)) is False
        assert _run(_svc()._get_row(1)) is not None and wd.exists()

    def test_reconcile_keeps_rows_on_a_docker_error(self, table, monkeypatch):
        _, token, _ = _run(_svc()._reserve_port(1, "p1", "/d/1"))
        _run(_svc()._update_row(1, token, container="factory-deploy-p1-x", status="running"))
        self._docker_error(monkeypatch)
        assert _run(_svc().reconcile()) == 0

    def test_an_absent_container_counts_as_gone(self, monkeypatch):
        async def fake(argv, **kw):
            return ExecResult(1, "", "Error: No such object: x")
        monkeypatch.setattr("sdk_executor.container.docker_exec", fake)
        assert _run(lds._container_state("x")) == "absent"
        assert _run(lds._remove_container("x", 1)) is True

    def test_proxies_and_cas_pass_npm_credentials_do_not(self, monkeypatch):
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy:3128")
        monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/etc/ca.pem")
        monkeypatch.setenv("npm_config_registry", "https://npm.corp")
        monkeypatch.setenv("npm_config__authToken", "secret")
        monkeypatch.setenv("NPM_CONFIG_PASSWORD", "secret")
        env = LocalDeployService()._build_env({})
        assert env["HTTPS_PROXY"] == "http://proxy:3128" and env["NODE_EXTRA_CA_CERTS"] == "/etc/ca.pem"
        assert env["npm_config_registry"] == "https://npm.corp"
        assert "npm_config__authToken" not in env and "NPM_CONFIG_PASSWORD" not in env

    def test_a_localhost_url_points_at_the_host_from_inside(self):
        env = lds._app_container_env({"SIBLING_BASE_URL": "http://localhost:4001/api",
                                      "OTHER_BASE_URL": "https://127.0.0.1",
                                      "REMOTE_BASE_URL": "https://localhost.example.com"}, 4000)
        assert env["SIBLING_BASE_URL"] == "http://host.docker.internal:4001/api"
        assert env["OTHER_BASE_URL"] == "https://host.docker.internal"
        assert env["REMOTE_BASE_URL"] == "https://localhost.example.com"      # not this host


# ------------------------------------------------------------------ redeploying a commit ----

def _deployments_table(unique: bool):
    """`deployments` on in-memory SQLite — with or without the UNIQUE (project_id, commit_hash)
    index some databases carry outside the model (the local one: uniq_deployments_project_commit)."""
    from sqlalchemy import text as _t
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})

    async def create():
        async with engine.begin() as conn:
            # the model's BIGINT id does not autoincrement on SQLite — same columns, SQLite DDL
            await conn.execute(_t(
                "CREATE TABLE deployments (id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id BIGINT, "
                "project_id BIGINT, commit_hash VARCHAR(255), commit_url TEXT, status VARCHAR(32) NOT NULL, "
                "payload JSON, deploy_url TEXT, error_message TEXT, log_path TEXT, "
                "queued_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, started_at TIMESTAMP, finished_at TIMESTAMP, "
                "created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                "updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)"))
            if unique:
                await conn.execute(_t("CREATE UNIQUE INDEX uniq_deployments_project_commit "
                                      "ON deployments (project_id, commit_hash)"))

    _run(create())
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.mark.parametrize("unique", [True, False])
def test_redeploying_a_commit_reuses_its_record(monkeypatch, unique):
    """Every redeploy of a commit (CI re-run, manual redeploy, manual HEAD) used to die on
    `Duplicate entry '245-…' for key uniq_deployments_project_commit`."""
    import app.services.local_deploy_service as lds_mod
    from sqlalchemy import func, select

    from app.models.deployment import Deployment

    maker = _deployments_table(unique)
    monkeypatch.setattr(lds_mod, "async_session_maker", maker)
    svc = LocalDeployService()
    first = _run(svc._create_deployment_record(ticket_id=1, project_id=245, commit_hash="abc", status="RUNNING"))
    _run(svc._update_deployment_record(first, status="FAILED", error_message="boom"))
    again = _run(svc._create_deployment_record(ticket_id=2, project_id=245, commit_hash="abc", status="RUNNING"))
    assert again == first

    async def check():
        async with maker() as db:
            n = (await db.execute(select(func.count()).select_from(Deployment))).scalar()
            row = await db.get(Deployment, first)
            return n, row

    n, row = _run(check())
    assert n == 1
    assert row.status == "RUNNING" and row.error_message is None and row.ticket_id == 2
    other = _run(svc._create_deployment_record(ticket_id=3, project_id=245, commit_hash="def", status="RUNNING"))
    assert other != first


def test_head_resolves_to_the_branch_tip(tmp_path):
    import subprocess

    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "f").write_text("x")
    subprocess.run(["git", "-C", str(repo), "add", "f"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "c"],
                   check=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    svc = LocalDeployService()
    assert _run(svc._resolve_commit(str(repo), "HEAD", "main")) == sha
    assert _run(svc._resolve_commit(str(repo), "HEAD", None)) == sha
    assert _run(svc._resolve_commit(str(repo), "abc123", "main")) == "abc123"        # explicit: as is
    assert _run(svc._resolve_commit(str(tmp_path / "nope"), "HEAD", "main")) == "HEAD"  # unresolvable


def test_a_non_race_integrity_error_surfaces_its_real_cause(monkeypatch):
    """Retrying hid the cause behind a generic message; the original error is re-raised."""
    import app.services.local_deploy_service as lds_mod
    from sqlalchemy import text as _t
    from sqlalchemy.exc import IntegrityError

    maker = _deployments_table(False)

    async def strict():
        async with maker() as db:
            await db.execute(_t("CREATE TRIGGER no_insert BEFORE INSERT ON deployments "
                                "BEGIN SELECT RAISE(ABORT, 'NOT NULL constraint failed: deployments.x'); END"))
            await db.commit()

    _run(strict())
    monkeypatch.setattr(lds_mod, "async_session_maker", maker)
    with pytest.raises(IntegrityError, match="NOT NULL"):
        _run(LocalDeployService()._create_deployment_record(ticket_id=1, project_id=1, commit_hash="a", status="RUNNING"))


def test_a_stale_attempt_does_not_overwrite_a_newer_attempts_result(monkeypatch):
    """Attempt A of commit X stalls; attempt B reuses the row and succeeds; A wakes up and
    fails — B's SUCCEEDED must stand (review)."""
    from datetime import datetime, timedelta

    import app.services.local_deploy_service as lds_mod
    from app.models.deployment import Deployment

    maker = _deployments_table(True)
    monkeypatch.setattr(lds_mod, "async_session_maker", maker)
    svc = LocalDeployService()
    t_a = datetime(2026, 10, 3, 9, 0, 0)
    t_b = t_a + timedelta(minutes=31)
    rid = _run(svc._create_deployment_record(ticket_id=1, project_id=1, commit_hash="x", status="RUNNING",
                                             attempt_at=t_a))
    assert _run(svc._create_deployment_record(ticket_id=2, project_id=1, commit_hash="x", status="RUNNING",
                                              attempt_at=t_b)) == rid
    _run(svc._update_deployment_record(rid, status="SUCCEEDED", attempt_at=t_b))
    _run(svc._update_deployment_record(rid, status="FAILED", error_message="deployment row lost", attempt_at=t_a))

    async def row():
        async with maker() as db:
            return await db.get(Deployment, rid)

    r = _run(row())
    assert r.status == "SUCCEEDED" and r.error_message is None and r.ticket_id == 2
    assert r.queued_at == t_b and r.started_at == t_b          # this attempt's times


def test_ls_remote_never_prompts_and_is_killed_on_timeout(monkeypatch):
    import asyncio as _asyncio

    import app.services.local_deploy_service as lds_mod

    seen = {}
    real_exec = _asyncio.create_subprocess_exec

    async def spawn(*argv, **kw):
        seen["env"] = kw.get("env") or {}
        proc = await real_exec("sleep", "60", stdout=kw.get("stdout"), stderr=kw.get("stderr"))
        seen["proc"] = proc
        return proc

    async def instant_timeout(aw, timeout):
        aw.close()
        raise _asyncio.TimeoutError()

    monkeypatch.setattr(lds_mod.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(lds_mod.asyncio, "wait_for", instant_timeout)
    assert _run(LocalDeployService()._resolve_commit("https://example.invalid/r.git", "HEAD", "main")) == "HEAD"
    assert seen["env"].get("GIT_TERMINAL_PROMPT") == "0"
    assert seen["proc"].returncode is not None                  # killed, not left behind
