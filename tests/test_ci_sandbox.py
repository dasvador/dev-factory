"""CI in a container (ci_sandbox.py) — no Docker needed; the real-Docker run is in the PR.

What these pin:
- backend selection: auto/container/local, Node-only, `container` fails loudly without Docker
- the factory's environment never crosses into model-written test code (it used to: the
  unit-test step passed `{**os.environ, "CI": "1"}`)
- the docker argv: no network for test/build, bridge + npm cache only for install,
  read-only root, caps dropped, exactly one workspace mounted
- the pipeline wiring: steps route by the per-run backend; nothing the install container
  wrote (jest, knip) executes on the host; "container required but unavailable" never falls
  back to the host; docker trouble is `infra_error`, not the project's bug
"""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services import ci_sandbox
from sdk_executor.container import ContainerConfig, ExecResult


def _run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ selection ----

class TestBackendSelection:
    def test_default_is_auto(self):
        assert ci_sandbox.configured_backend({}) == "auto"

    def test_unknown_value_falls_back_to_auto(self):
        assert ci_sandbox.configured_backend({"FACTORY_CI_BACKEND": "kubernetes"}) == "auto"

    @pytest.mark.parametrize("fw", ["python_api", "flutter", "unknown"])   # flutter: macOS host (2026-10-10)
    def test_non_node_frameworks_stay_on_host(self, fw):
        with patch("sdk_executor.container.docker_available", AsyncMock()) as probe:
            backend, _ = _run(ci_sandbox.resolve_backend(fw, {"FACTORY_CI_BACKEND": "container"}))
        assert backend == "local"
        probe.assert_not_called()

    def test_local_never_asks_docker(self):
        with patch("sdk_executor.container.docker_available", AsyncMock()) as probe:
            backend, _ = _run(ci_sandbox.resolve_backend("react", {"FACTORY_CI_BACKEND": "local"}))
        assert backend == "local"
        probe.assert_not_called()

    def test_auto_uses_container_when_docker_answers(self):
        with patch("sdk_executor.container.docker_available", AsyncMock(return_value=(True, "27.0"))), \
             patch.object(ci_sandbox, "image_present", AsyncMock(return_value=(True, ""))):
            backend, _ = _run(ci_sandbox.resolve_backend("react", {}))
        assert backend == "container"

    def test_missing_image_is_not_a_usable_container(self):
        """A daemon that answers but has no runner image fails every step with rc 125 —
        which used to read as the project's build failing."""
        missing = AsyncMock(return_value=(False, "runner image x not present"))
        with patch("sdk_executor.container.docker_available", AsyncMock(return_value=(True, "27.0"))), \
             patch.object(ci_sandbox, "image_present", missing):
            backend, reason = _run(ci_sandbox.resolve_backend("react", {}))
            assert backend == "local" and "not present" in reason
            with pytest.raises(RuntimeError, match="not present"):
                _run(ci_sandbox.resolve_backend("react", {"FACTORY_CI_BACKEND": "container"}))

    def test_auto_falls_back_to_host_without_docker(self):
        with patch("sdk_executor.container.docker_available", AsyncMock(return_value=(False, "daemon down"))):
            backend, reason = _run(ci_sandbox.resolve_backend("node_api", {}))
        assert backend == "local" and "daemon down" in reason

    def test_container_required_without_docker_raises(self):
        with patch("sdk_executor.container.docker_available", AsyncMock(return_value=(False, "daemon down"))):
            with pytest.raises(RuntimeError, match="FACTORY_CI_BACKEND=container"):
                _run(ci_sandbox.resolve_backend("react", {"FACTORY_CI_BACKEND": "container"}))


# ------------------------------------------------------------------ env ----

class TestContainerEnv:
    HOST_ENV = {
        "CI": "1", "PATH": "/usr/bin", "HOME": "/Users/someone",
        "MYSQL_PASSWORD": "x", "ANTHROPIC_API_KEY": "x", "CLAUDE_CODE_OAUTH_TOKEN": "x",
        "GOOGLE_CLIENT_SECRET": "x", "AWS_PROFILE": "factory", "AWS_SECRET_ACCESS_KEY": "x",
        "NODE_OPTIONS": "--max-old-space-size=4096", "JEST_WORKERS": "2",
    }

    def test_secrets_never_cross(self):
        out = ci_sandbox.container_env(self.HOST_ENV)
        for k in ("MYSQL_PASSWORD", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
                  "GOOGLE_CLIENT_SECRET", "AWS_PROFILE", "AWS_SECRET_ACCESS_KEY", "PATH"):
            assert k not in out, k

    def test_allowlist_and_prefixes_cross(self):
        out = ci_sandbox.container_env(self.HOST_ENV)
        assert out["NODE_OPTIONS"] == "--max-old-space-size=4096"
        assert out["JEST_WORKERS"] == "2"

    def test_home_is_the_containers_not_the_hosts(self):
        out = ci_sandbox.container_env(self.HOST_ENV)
        assert out["HOME"] == "/home/node" and out["CI"] == "1"

    def test_none_env_is_fine(self):
        assert ci_sandbox.container_env(None)["CI"] == "1"


# ------------------------------------------------------------------ argv ----

class TestArgv:
    def test_host_absolute_command_becomes_image_path_lookup(self):
        assert ci_sandbox.container_command(["/Users/x/.nvm/versions/node/v20/bin/npm", "test"]) == ["npm", "test"]
        assert ci_sandbox.container_command(["npx", "next", "build"]) == ["npx", "next", "build"]

    def _args(self, network="none", cache=None, user="", mount_root="/w/ci_request_1",
              cwd="/w/ci_request_1/repo", **cfg_kw):
        cfg = ContainerConfig(**cfg_kw)
        return ci_sandbox.build_run_args(
            cfg, name="factory-ci-test", mount_root=mount_root, cwd=cwd,
            cmd=["/abs/npm", "test"], network=network, timeout_seconds=120,
            env={"CI": "1"}, cache_volume=cache, user=user)

    def test_git_dir_is_mounted_read_only(self, tmp_path):
        """The host runs `git diff` in this workspace afterwards; a writable .git would let
        the container plant core.fsmonitor / hooks for it."""
        repo = tmp_path / "ci_request_3" / "repo"
        (repo / ".git").mkdir(parents=True)
        a = self._args(mount_root=str(tmp_path / "ci_request_3"), cwd=str(repo))
        mounts = [a[i + 1] for i, x in enumerate(a) if x == "-v"]
        git = str((repo / ".git").resolve())
        assert f"{git}:{git}:ro" in mounts
        # and after the workspace mount, so it overrides it
        assert mounts.index(f"{git}:{git}:ro") > 0

    def test_db_host_seen_from_a_container(self):
        assert ci_sandbox.container_host("localhost") == (
            "host.docker.internal", ["--add-host", "host.docker.internal:host-gateway"])
        assert ci_sandbox.container_host("db.example.rds.amazonaws.com") == ("db.example.rds.amazonaws.com", [])

    def test_linux_defaults_to_the_factory_uid(self, monkeypatch):
        monkeypatch.setattr(ci_sandbox.sys, "platform", "linux")
        monkeypatch.setattr(ci_sandbox.os, "getuid", lambda: 1001, raising=False)
        monkeypatch.setattr(ci_sandbox.os, "getgid", lambda: 1002, raising=False)
        assert ci_sandbox.default_user(ContainerConfig()) == "1001:1002"
        assert ci_sandbox.default_user(ContainerConfig(user="5:5")) == "5:5"
        monkeypatch.setattr(ci_sandbox.sys, "platform", "darwin")
        assert ci_sandbox.default_user(ContainerConfig()) == ""

    def test_test_and_build_have_no_network(self):
        a = self._args()
        assert a[a.index("--network") + 1] == "none"

    def test_hardening_flags(self):
        a = self._args()
        assert "--read-only" in a and "--rm" in a
        assert a[a.index("--cap-drop") + 1] == "ALL"
        assert "no-new-privileges" in a
        assert f"{ci_sandbox.CI_LABEL}=1" in a

    def test_read_only_follows_the_shared_switch(self):
        assert "--read-only" not in self._args(read_only=False)

    def test_exactly_one_workspace_mount(self):
        a = self._args()
        mounts = [a[i + 1] for i, x in enumerate(a) if x == "-v"]
        assert mounts == ["/w/ci_request_1:/w/ci_request_1"]
        assert a[a.index("-w") + 1] == "/w/ci_request_1/repo"

    def test_install_gets_the_npm_cache_volume(self):
        a = self._args(network="bridge", cache="factory-npm-cache")
        assert a[a.index("--network") + 1] == "bridge"
        assert "factory-npm-cache:/home/node/.npm" in a

    def test_command_is_wrapped_in_an_in_container_kill_timeout(self):
        a = self._args()
        i = a.index(ContainerConfig().image)
        assert a[i + 1:] == ["timeout", "-s", "KILL", "120", "npm", "test"]

    def test_runtime_and_user_are_passed(self):
        a = self._args(runtime="runsc", user="1000:1000")
        assert "--user" not in self._args()
        assert a[a.index("--runtime") + 1] == "runsc"
        assert a[a.index("--user") + 1] == "1000:1000"

    def test_mount_root_is_the_top_workspace_dir(self, tmp_path, monkeypatch):
        from app.core import workspace_paths

        monkeypatch.setattr(workspace_paths, "CI_WORKSPACE_DIR", tmp_path / "ci")
        monkeypatch.setattr(workspace_paths, "ISOLATED_WORKSPACES_DIR", tmp_path / "iso")
        deep = tmp_path / "ci" / "ci_request_7" / "repo" / "web"
        deep.mkdir(parents=True)
        assert ci_sandbox.mount_root_for(str(deep)) == str((tmp_path / "ci" / "ci_request_7").resolve())
        other = tmp_path / "elsewhere"
        other.mkdir()
        assert ci_sandbox.mount_root_for(str(other)) == str(other.resolve())


# ------------------------------------------------------------------ run ----

class TestRun:
    def test_offline_step_skips_cache_init(self, tmp_path):
        calls = []

        async def fake_exec(argv, **kw):
            calls.append(list(argv))
            return ExecResult(0, "ok", "")

        with patch("sdk_executor.container.docker_exec", fake_exec):
            r = _run(ci_sandbox.run(["npm", "test"], cwd=str(tmp_path), timeout_seconds=60,
                                    env={"MYSQL_PASSWORD": "x"}, config=ContainerConfig()))
        assert r.returncode == 0 and not r.timed_out
        assert len(calls) == 1
        assert not any("MYSQL_PASSWORD" in x for x in calls[0])

    def _calls(self, tmp_path, results, **run_kw):
        calls = []

        async def fake_exec(argv, **kw):
            calls.append(list(argv))
            return results[min(len(calls), len(results)) - 1]

        with patch("sdk_executor.container.docker_exec", fake_exec):
            r = _run(ci_sandbox.run(cwd=str(tmp_path), config=ContainerConfig(), **run_kw))
        return r, calls

    def test_install_inits_the_cache_volume_first(self, tmp_path, monkeypatch):
        monkeypatch.delenv("FACTORY_SDK_DEPS_NETWORK", raising=False)
        monkeypatch.delenv("FACTORY_SDK_DEPS_PROXY", raising=False)
        _, calls = self._calls(tmp_path, [ExecResult(0, "", "")], cmd=["npm", "install"],
                               timeout_seconds=60, network=ci_sandbox.DEPS_NETWORK)
        assert len(calls) == 2
        assert "0:0" in calls[0]          # the chown container
        assert calls[1][calls[1].index("--network") + 1] == "bridge"

    def test_install_follows_the_executor_install_proxy(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FACTORY_SDK_DEPS_NETWORK", "factory-egress")
        monkeypatch.setenv("FACTORY_SDK_DEPS_PROXY", "http://proxy:3128")
        _, calls = self._calls(tmp_path, [ExecResult(0, "", "")], cmd=["npm", "install"],
                               timeout_seconds=60, network=ci_sandbox.DEPS_NETWORK)
        run = calls[1]
        assert run[run.index("--network") + 1] == "factory-egress"
        assert "HTTPS_PROXY=http://proxy:3128" in run

    def test_pass_env_is_forwarded_verbatim(self, tmp_path):
        _, calls = self._calls(tmp_path, [ExecResult(0, "", "")], cmd=["npx", "jest"], timeout_seconds=60,
                               env={"MYSQL_PASSWORD": "factory"}, pass_env={"MYSQL_PASSWORD": "devdb"},
                               network="bridge")
        assert "MYSQL_PASSWORD=devdb" in calls[0]
        assert "MYSQL_PASSWORD=factory" not in calls[0]

    def test_timeout_removes_the_container(self, tmp_path):
        r, calls = self._calls(tmp_path, [ExecResult(-1, "", "", timed_out=True), ExecResult(0, "", "")],
                               cmd=["npm", "test"], timeout_seconds=5)
        assert r.timed_out
        assert calls[1][-3:-1] == ["rm", "-f"]

    def test_fast_137_is_out_of_memory_not_a_timeout(self, tmp_path):
        """137 = SIGKILL: the in-container timeout OR the OOM killer. A build that died of
        memory in 10s must not be reported as 'timed out after 300s'."""
        r, _ = self._calls(tmp_path, [ExecResult(137, "", "")], cmd=["npm", "run", "build"], timeout_seconds=300)
        assert not r.timed_out and r.returncode == 137
        assert "out of memory" in r.stderr

    def test_slow_137_is_the_timeout(self, tmp_path, monkeypatch):
        clock = iter([0.0, 300.0])
        monkeypatch.setattr(ci_sandbox, "_clock", lambda: next(clock))
        r, calls = self._calls(tmp_path, [ExecResult(137, "", ""), ExecResult(0, "", "")],
                               cmd=["npm", "test"], timeout_seconds=300)
        assert r.timed_out and calls[1][-3:-1] == ["rm", "-f"]

    def test_docker_run_error_is_an_infra_error(self, tmp_path):
        r, _ = self._calls(tmp_path, [ExecResult(125, "", "Unable to find image")],
                           cmd=["npm", "test"], timeout_seconds=60)
        assert r.infra_error


# ------------------------------------------------------------------ pipeline wiring ----

def _logger():
    return MagicMock(log_ticket_info=AsyncMock(), log_ticket_warning=AsyncMock(),
                     log_ticket_error=AsyncMock())


def _in_backend(backend, coro_fn):
    """Run `coro_fn()` in a fresh context with the pipeline's per-run backend set."""
    import app.services.post_commit_pipeline as pcp

    async def go():
        pcp._CI_BACKEND.set(backend)
        return await coro_fn()

    return asyncio.run(go())


class TestPipelineWiring:
    def test_default_backend_is_host(self):
        import app.services.post_commit_pipeline as pcp

        assert pcp._CI_BACKEND.get()[0] == "local"

    def test_container_backend_routes_step_through_the_sandbox(self):
        import app.services.post_commit_pipeline as pcp

        fake = AsyncMock(return_value=ci_sandbox.RunResult(0, "all good", ""))
        with patch.object(pcp.ci_sandbox, "run", fake), \
             patch.object(pcp.asyncio, "create_subprocess_exec", AsyncMock()) as host, \
             patch.object(pcp, "execution_logger", _logger()):
            r = _in_backend(("container", "t"), lambda: pcp.PostCommitPipeline()._run_step(
                1, "/tmp", "Unit Test", ["npm", "test"], 60, env={"CI": "1", "MYSQL_PASSWORD": "x"}))
        assert r.success
        host.assert_not_called()
        assert fake.call_args.kwargs["network"] == "none"

    def test_container_failure_keeps_the_failure_output(self):
        import app.services.post_commit_pipeline as pcp

        fake = AsyncMock(return_value=ci_sandbox.RunResult(1, "FAIL src/test/memo-page.test.tsx", ""))
        with patch.object(pcp.ci_sandbox, "run", fake), patch.object(pcp, "execution_logger", _logger()):
            r = _in_backend(("container", "t"), lambda: pcp.PostCommitPipeline()._run_step(
                1, "/tmp", "Unit Test", ["npm", "test"], 60))
        assert not r.success and "memo-page.test.tsx" in r.output

    def test_container_timeout_is_a_timeout(self):
        import app.services.post_commit_pipeline as pcp

        fake = AsyncMock(return_value=ci_sandbox.RunResult(124, "", "", timed_out=True))
        with patch.object(pcp.ci_sandbox, "run", fake), patch.object(pcp, "execution_logger", _logger()):
            r = _in_backend(("container", "t"), lambda: pcp.PostCommitPipeline()._run_step(
                1, "/tmp", "Build", ["npm", "run", "build"], 60))
        assert not r.success and "timed out" in r.output

    def test_docker_error_is_infra_not_a_code_failure(self):
        import app.services.post_commit_pipeline as pcp

        fake = AsyncMock(return_value=ci_sandbox.RunResult(125, "", "Unable to find image", infra_error=True))
        with patch.object(pcp.ci_sandbox, "run", fake), patch.object(pcp, "execution_logger", _logger()):
            r = _in_backend(("container", "t"), lambda: pcp.PostCommitPipeline()._run_step(
                1, "/tmp", "Build", ["npm", "run", "build"], 60))
        assert not r.success and r.infra_error

    def test_unavailable_fails_instead_of_running_on_the_host(self):
        import app.services.post_commit_pipeline as pcp

        with patch.object(pcp.asyncio, "create_subprocess_exec", AsyncMock()) as host, \
             patch.object(pcp, "execution_logger", _logger()):
            r = _in_backend(("unavailable", "docker down"), lambda: pcp.PostCommitPipeline()._run_step(
                1, "/tmp", "Unit Test", ["npm", "test"], 60))
        assert not r.success and "docker down" in r.output and r.infra_error
        host.assert_not_called()

    def _e2e_workspace(self, tmp_path):
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "purge.e2e.test.ts").write_text("test('x', () => {})\n")
        (tmp_path / "node_modules" / ".bin").mkdir(parents=True)
        (tmp_path / "node_modules" / ".bin" / "jest").write_text("")
        return str(tmp_path)

    def test_batch_e2e_runs_in_the_container_with_only_db_vars(self, tmp_path, monkeypatch):
        """jest comes from node_modules the install container wrote — so it never runs on
        the host, and it gets the dev DB variables, not the factory environment."""
        import app.services.post_commit_pipeline as pcp

        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-factory")
        ws = self._e2e_workspace(tmp_path)
        fake = AsyncMock(return_value=ci_sandbox.RunResult(0, "ok", ""))
        pipe = pcp.PostCommitPipeline()
        with patch.object(pcp.ci_sandbox, "run", fake), \
             patch.object(pcp.asyncio, "create_subprocess_exec", AsyncMock()) as host, \
             patch.object(pipe, "_drop_test_schema", AsyncMock()), \
             patch.object(pcp, "execution_logger", _logger()):
            r = _in_backend(("container", "t"), lambda: pipe._run_batch_e2e(7, ws, "web", 3))
        assert r.success
        host.assert_not_called()
        kw = fake.call_args.kwargs
        assert kw["network"] == "bridge"
        assert kw["pass_env"]["MYSQL_DATABASE"] == "p3_t7_test"
        assert "ANTHROPIC_API_KEY" not in kw["pass_env"]
        assert not kw.get("env")

    def test_batch_e2e_local_db_is_reached_through_the_host_gateway(self, tmp_path, monkeypatch):
        import app.services.post_commit_pipeline as pcp

        dev = dict(pcp.CDClient.ENV_CONFIG["dev"], DB_HOST="127.0.0.1")
        monkeypatch.setitem(pcp.CDClient.ENV_CONFIG, "dev", dev)
        ws = self._e2e_workspace(tmp_path)
        fake = AsyncMock(return_value=ci_sandbox.RunResult(0, "ok", ""))
        pipe = pcp.PostCommitPipeline()
        with patch.object(pcp.ci_sandbox, "run", fake), \
             patch.object(pipe, "_drop_test_schema", AsyncMock()), \
             patch.object(pcp, "execution_logger", _logger()):
            _in_backend(("container", "t"), lambda: pipe._run_batch_e2e(7, ws, "web", 3))
        kw = fake.call_args.kwargs
        assert kw["pass_env"]["MYSQL_HOST"] == "host.docker.internal"
        assert "host.docker.internal:host-gateway" in kw["extra_args"]

    def test_knip_runs_in_the_container(self, tmp_path):
        """npx prefers node_modules/.bin/knip — a file the install container could write."""
        import app.services.post_commit_pipeline as pcp

        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "a.ts").write_text("export const a = 1\n")
        fake = AsyncMock(return_value=ci_sandbox.RunResult(0, "", ""))
        pipe = pcp.PostCommitPipeline()

        async def capture(wd, cmd, timeout):
            assert cmd[0] == "git", f"host ran {cmd}"
            return 0, "src/a.ts\n", ""

        with patch.object(pcp.ci_sandbox, "run", fake), \
             patch.object(pipe, "_run_capture", side_effect=capture), \
             patch.object(pcp, "execution_logger", _logger()):
            _in_backend(("container", "t"), lambda: pipe._check_code_hygiene(1, str(tmp_path), "abc", 3))
        cmd = fake.call_args.args[0]
        assert cmd[:3] == ["npx", "--yes", "knip"]
        assert fake.call_args.kwargs["network"] == ci_sandbox.DEPS_NETWORK

    def test_container_required_never_installs_on_the_host(self):
        import app.services.post_commit_pipeline as pcp

        with patch.object(pcp.ci_sandbox, "run", AsyncMock()) as box, \
             patch.object(pcp.asyncio, "create_subprocess_exec", AsyncMock()) as host, \
             patch.object(pcp, "execution_logger", _logger()):
            _in_backend(("unavailable", "docker down"), lambda: pcp.PostCommitPipeline()._install_dependencies(
                1, "/tmp", {"install": ["npm", "install"]}))
        host.assert_not_called()
        box.assert_not_called()

    def test_container_install_uses_deps_network_and_no_host_env(self):
        import app.services.post_commit_pipeline as pcp

        fake = AsyncMock(return_value=ci_sandbox.RunResult(0, "", ""))
        with patch.object(pcp.ci_sandbox, "run", fake), \
             patch.object(pcp.asyncio, "create_subprocess_exec", AsyncMock()) as host, \
             patch.object(pcp, "execution_logger", _logger()):
            _in_backend(("container", "t"), lambda: pcp.PostCommitPipeline()._install_dependencies(
                1, "/tmp", {"install": ["npm", "install"]}))
        host.assert_not_called()
        assert fake.call_args.kwargs["network"] == ci_sandbox.DEPS_NETWORK
        assert fake.call_args.kwargs["env"] == {"CI": "1"}

    def test_container_install_docker_error_does_not_escape(self):
        import app.services.post_commit_pipeline as pcp

        log = _logger()
        with patch.object(pcp.ci_sandbox, "run", AsyncMock(side_effect=OSError("no docker"))), \
             patch.object(pcp, "execution_logger", log):
            _in_backend(("container", "t"), lambda: pcp.PostCommitPipeline()._install_dependencies(
                1, "/tmp", {"install": ["npm", "install"]}))
        assert any("no docker" in str(c) for c in log.log_ticket_warning.call_args_list)
