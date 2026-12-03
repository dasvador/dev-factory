"""
dependency_prewarm_service 테스트.

배경: Ticket #375 (#3906/#3909) — 격리 워크스페이스에 `node_modules`가 없어
`base_ticket_execution.md`의 MANDATORY `npx tsc --noEmit` 자기검증이 실행 불가능했고,
배포 직전 `npm run build`에서야 처음 걸렸다. 이 서비스는 티켓 실행 전 `npm install`을
한 번 돌려 그 자기검증이 실제로 돌게 한다 — 실패해도 티켓을 막지 않는다.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.dependency_prewarm_service import prewarm_dependencies


@pytest.fixture(autouse=True)
def _mock_logger():
    with patch("app.services.dependency_prewarm_service.execution_logger") as mock_logger:
        mock_logger.log_ticket_info = AsyncMock()
        mock_logger.log_ticket_warning = AsyncMock()
        yield mock_logger


class TestPrewarmScopeGuards:
    """web + package.json 이 아니면 subprocess를 아예 띄우지 않는다."""

    @pytest.mark.asyncio
    async def test_skips_non_web_project_type(self, tmp_path):
        (tmp_path / "package.json").write_text("{}")
        with patch("app.services.dependency_prewarm_service.asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec:
            result = await prewarm_dependencies(1, str(tmp_path), "mobile")
        assert result is False
        mock_exec.assert_not_called()

    @pytest.mark.asyncio
    async def test_skips_api_project_type(self, tmp_path):
        (tmp_path / "package.json").write_text("{}")
        with patch("app.services.dependency_prewarm_service.asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec:
            result = await prewarm_dependencies(1, str(tmp_path), "api")
        assert result is False
        mock_exec.assert_not_called()

    @pytest.mark.asyncio
    async def test_skips_when_no_package_json(self, tmp_path):
        with patch("app.services.dependency_prewarm_service.asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec:
            result = await prewarm_dependencies(1, str(tmp_path), "web")
        assert result is False
        mock_exec.assert_not_called()


class TestPrewarmInstall:
    @pytest.mark.asyncio
    async def test_success_returns_true(self, tmp_path):
        (tmp_path / "package.json").write_text("{}")
        mock_process = MagicMock()
        mock_process.communicate = AsyncMock(return_value=(b"", b""))
        mock_process.returncode = 0

        with patch("app.services.dependency_prewarm_service.asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec:
            mock_exec.return_value = mock_process
            result = await prewarm_dependencies(1, str(tmp_path), "web")

        assert result is True
        mock_exec.assert_called_once()
        called_args = mock_exec.call_args[0]
        assert "install" in called_args
        assert mock_exec.call_args.kwargs["cwd"] == str(tmp_path)

    @pytest.mark.asyncio
    async def test_nonzero_exit_returns_false_without_raising(self, tmp_path):
        (tmp_path / "package.json").write_text("{}")
        mock_process = MagicMock()
        mock_process.communicate = AsyncMock(return_value=(b"", b"npm ERR!"))
        mock_process.returncode = 1

        with patch("app.services.dependency_prewarm_service.asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec:
            mock_exec.return_value = mock_process
            result = await prewarm_dependencies(1, str(tmp_path), "web")

        assert result is False

    @pytest.mark.asyncio
    async def test_timeout_kills_process_and_returns_false(self, tmp_path):
        (tmp_path / "package.json").write_text("{}")
        mock_process = MagicMock()
        mock_process.communicate = AsyncMock(side_effect=asyncio.TimeoutError())
        mock_process.kill = MagicMock()
        mock_process.wait = AsyncMock()

        with patch("app.services.dependency_prewarm_service.asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec, \
             patch("app.services.dependency_prewarm_service.INSTALL_TIMEOUT", 0.01):
            mock_exec.return_value = mock_process
            result = await prewarm_dependencies(1, str(tmp_path), "web")

        assert result is False
        mock_process.kill.assert_called_once()

    @pytest.mark.asyncio
    async def test_subprocess_exception_does_not_propagate(self, tmp_path):
        (tmp_path / "package.json").write_text("{}")
        with patch("app.services.dependency_prewarm_service.asyncio.create_subprocess_exec", side_effect=OSError("no npm")):
            result = await prewarm_dependencies(1, str(tmp_path), "web")
        assert result is False


# ---------------------------------------------------------------------------------------
# WHERE the install runs — the same place the model's tools run. `npm install` executes the
# repo's model-written postinstall; an isolated mode must never install on the host.
# ---------------------------------------------------------------------------------------

from app.services import dependency_prewarm_service as dps  # noqa: E402


def _location(environ, *, resolved=("container", "docker 29")):
    with patch("app.services.sdk_phase.resolve_backend", AsyncMock(return_value=resolved)):
        return asyncio.run(dps.install_location(environ))[0]


class TestInstallLocation:
    def test_cli_on_the_host_installs_on_the_host(self):
        assert _location({"FACTORY_EXECUTOR_MODE": "cli"}) == "host"

    def test_cli_sandbox_installs_in_a_container(self):
        assert _location({"FACTORY_EXECUTOR_MODE": "cli", "FACTORY_SANDBOX_MODE": "docker"}) == "container"

    def test_cli_sandbox_scoped_away_from_execute_installs_on_the_host(self):
        env = {"FACTORY_EXECUTOR_MODE": "cli", "FACTORY_SANDBOX_MODE": "docker", "FACTORY_SANDBOX_PHASES": "summary"}
        assert _location(env) == "host"

    def test_sdk_container_leaves_it_to_the_sdk_phase(self):
        assert _location({"FACTORY_EXECUTOR_MODE": "sdk"}) == "sdk-phase"

    def test_sdk_container_with_prep_off_never_falls_back_to_the_host(self):
        assert _location({"FACTORY_EXECUTOR_MODE": "sdk", "FACTORY_SDK_DEPS_PREP": "off"}) == "none"

    def test_sdk_auto_without_docker_follows_the_tools_to_the_host(self):
        """auto + Docker down resolves to local: the tools run here, so node_modules must
        be here too (it used to be skipped on the configured value)."""
        assert _location({"FACTORY_EXECUTOR_MODE": "sdk"}, resolved=("local", "docker unavailable")) == "host"

    def test_sdk_required_container_missing_installs_nowhere(self):
        with patch("app.services.sdk_phase.resolve_backend", AsyncMock(side_effect=RuntimeError("no docker"))):
            where, _ = asyncio.run(dps.install_location({"FACTORY_EXECUTOR_MODE": "sdk", "FACTORY_SDK_BACKEND": "container"}))
        assert where == "none"


class TestPrepareForTicket:
    def _run(self, where, tmp_path, project_type="web"):
        (tmp_path / "package.json").write_text("{}")
        host = AsyncMock(return_value=True)
        box = AsyncMock()
        box.return_value = MagicMock(ok=True, status="installed", reason="node_modules missing", seconds=1.0)
        with patch.object(dps, "install_location", AsyncMock(return_value=(where, "r"))), \
             patch.object(dps, "prewarm_dependencies", host), \
             patch("sdk_executor.deps.prepare_node_modules", box), \
             patch("app.services.dependency_prewarm_service.asyncio.create_subprocess_exec", AsyncMock()) as proc:
            got = asyncio.run(dps.prepare_for_ticket(1, str(tmp_path), project_type))
        return got, host, box, proc

    def test_container_location_never_spawns_a_host_install(self, tmp_path):
        got, host, box, proc = self._run("container", tmp_path)
        assert got == "container"
        host.assert_not_called()
        proc.assert_not_called()
        box.assert_awaited_once()
        assert box.call_args.args[0] == str(tmp_path)

    @pytest.mark.parametrize("where", ["sdk-phase", "none"])
    def test_other_isolated_locations_do_nothing_here(self, tmp_path, where):
        _, host, box, proc = self._run(where, tmp_path)
        host.assert_not_called()
        box.assert_not_called()
        proc.assert_not_called()

    def test_host_location_is_the_old_prewarm(self, tmp_path):
        _, host, box, _ = self._run("host", tmp_path)
        host.assert_awaited_once()
        box.assert_not_called()

    def test_container_install_respects_the_web_scope(self, tmp_path):
        _, _, box, _ = self._run("container", tmp_path, project_type="mobile")
        box.assert_not_called()

    def test_location_failure_does_not_block_the_ticket(self, tmp_path):
        with patch.object(dps, "install_location", AsyncMock(side_effect=RuntimeError("boom"))):
            assert asyncio.run(dps.prepare_for_ticket(1, str(tmp_path), "web")) == "none"


class TestCliSandboxDepsConfig:
    """The CLI-sandboxed install uses the CLI sandbox's settings, not the SDK executor's."""

    def test_image_docker_and_user_come_from_the_cli_sandbox(self, monkeypatch):
        env = {"FACTORY_SANDBOX_IMAGE": "cli-runner:7", "FACTORY_SANDBOX_DOCKER": "/usr/local/bin/docker",
               "FACTORY_SANDBOX_USER": "501:20", "FACTORY_SDK_SANDBOX_IMAGE": "sdk-runner:1",
               "FACTORY_SDK_SANDBOX_DOCKER": "/other/docker", "FACTORY_SDK_DEPS_NETWORK": "factory-sandbox"}
        cfg = dps.cli_sandbox_deps_config(env)
        assert cfg.image == "cli-runner:7"
        assert cfg.docker_cmd == "/usr/local/bin/docker"
        assert cfg.user == "501:20"
        assert cfg.network == "factory-sandbox"     # network stays the deps setting

    def test_linux_defaults_to_the_factory_uid(self, monkeypatch):
        from app.services import ci_sandbox

        monkeypatch.setattr(ci_sandbox.sys, "platform", "linux")
        monkeypatch.setattr(ci_sandbox.os, "getuid", lambda: 1001, raising=False)
        monkeypatch.setattr(ci_sandbox.os, "getgid", lambda: 1002, raising=False)
        assert dps.cli_sandbox_deps_config({}).user == "1001:1002"

    def test_the_container_install_is_given_that_config(self, tmp_path):
        (tmp_path / "package.json").write_text("{}")
        box = AsyncMock(return_value=MagicMock(ok=True, status="installed", reason="r", seconds=1.0))
        with patch("sdk_executor.deps.prepare_node_modules", box), \
             patch.dict("os.environ", {"FACTORY_SANDBOX_IMAGE": "cli-runner:7"}):
            asyncio.run(dps._prewarm_in_container(1, str(tmp_path), "web"))
        assert box.call_args.kwargs["config"].image == "cli-runner:7"
