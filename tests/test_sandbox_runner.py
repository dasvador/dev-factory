"""Docker sandbox for CLI phases (app/services/sandbox_runner.py).

`wrap_phase` is a pure rewrite of (command, cwd, env), so most of this is argv
inspection. The one transport test drives the real phase runtime through a fake
`docker` script, so "the prompt still arrives on stdin and the JSON envelope still
comes back" is exercised for real — only docker (and the model) is fake.
"""
import asyncio
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from app.core import workspace_paths
from app.services import sandbox_runner
from app.services.claude_pty_runtime import (
    CLAUDE_PRINT_JSON_ARGS,
    PTYPhaseRequest,
    PTYPhaseSession,
    PhaseWatchdogConfig,
    build_runtime_env,
)
from app.services.sandbox_runner import SandboxConfig, mount_root_for, wrap_phase

HOST_CLAUDE = "/Users/someone/.local/bin/claude"
BASE_CMD = [HOST_CLAUDE, *CLAUDE_PRINT_JSON_ARGS, "--dangerously-skip-permissions", "--model", "claude-sonnet-5"]


def _docker_cfg(**over):
    # auth_file="": never read the developer's real ~/.factory token into a test
    base = dict(mode="docker", auth_file="")
    base.update(over)
    return SandboxConfig(**base)


def _after_image(command, image):
    idx = command.index(image)
    return command[:idx], command[idx + 1:]


@pytest.fixture
def ticket_ws(tmp_path, monkeypatch):
    root = tmp_path / "factory-workspaces" / "isolated_workspaces"
    monkeypatch.setattr(workspace_paths, "ISOLATED_WORKSPACES_DIR", root)
    ws = root / "ticket_1234"
    (ws / "my-repo").mkdir(parents=True)
    (ws / "connected-repo").mkdir()
    return ws


# ---------------------------------------------------------------- off / scope ----

def test_off_by_default_returns_inputs_untouched(monkeypatch):
    monkeypatch.delenv("FACTORY_SANDBOX_MODE", raising=False)
    env = {"DB_PASSWORD": "x", "ANTHROPIC_API_KEY": "k"}
    spec = wrap_phase(command=BASE_CMD, cwd="/tmp/w", env=env, phase_name="execute_ticket", ticket_id=1)
    assert spec.command == BASE_CMD
    assert spec.cwd == "/tmp/w"
    assert spec.env == env
    assert spec.sandboxed is False
    assert spec.container_name is None
    assert spec.metadata == {}


def test_only_listed_phases_are_sandboxed():
    cfg = _docker_cfg()
    for phase in ("claude_health_ping", "analyze_and_summarize_guides", "browser_test_full", "answer_project_question"):
        spec = wrap_phase(command=BASE_CMD, cwd="/tmp/w", env={}, phase_name=phase, config=cfg)
        assert spec.sandboxed is False, phase
    for phase in sandbox_runner.DEFAULT_PHASES:
        spec = wrap_phase(command=BASE_CMD, cwd="/tmp/w", env={}, phase_name=phase, config=cfg)
        assert spec.sandboxed is True, phase


def test_from_env_parses_and_rejects_unknown_mode(caplog):
    cfg = SandboxConfig.from_env({"FACTORY_SANDBOX_MODE": "DOCKER", "FACTORY_SANDBOX_PHASES": "execute_ticket, foo ,",
                                  "FACTORY_SANDBOX_NETWORK": "none", "FACTORY_SANDBOX_EGRESS_PROXY": "",
                                  "FACTORY_SANDBOX_MEMORY": "8g", "FACTORY_SANDBOX_USER": "1000:1000"})
    assert cfg.enabled and cfg.phases == ("execute_ticket", "foo")
    assert cfg.network == "none" and cfg.egress_proxy == "" and cfg.memory == "8g" and cfg.user == "1000:1000"
    assert SandboxConfig.from_env({}).enabled is False
    assert SandboxConfig.from_env({"FACTORY_SANDBOX_MODE": "podman"}).enabled is False
    # unset proxy var → default proxy; set-but-empty → no proxy
    assert SandboxConfig.from_env({}).egress_proxy == sandbox_runner.DEFAULT_EGRESS_PROXY


# ---------------------------------------------------------------- argv shape ----

def test_docker_argv_isolation_flags_and_command_tail(ticket_ws):
    cwd = str(ticket_ws / "my-repo")
    cfg = _docker_cfg(image="img:test", network="factory-sandbox", memory="3g", cpus="1.5", pids_limit="256")
    spec = wrap_phase(command=BASE_CMD, cwd=cwd, env={}, phase_name="execute_ticket", ticket_id=1234, config=cfg)
    head, tail = _after_image(spec.command, "img:test")

    assert head[:4] == ["docker", "run", "--rm", "-i"]
    assert "--init" in head
    for flag, value in (("--network", "factory-sandbox"), ("--memory", "3g"), ("--cpus", "1.5"),
                        ("--pids-limit", "256"), ("--cap-drop", "ALL"), ("--security-opt", "no-new-privileges"),
                        ("-w", cwd)):
        assert head[head.index(flag) + 1] == value, flag
    assert head[head.index("--name") + 1] == spec.container_name
    assert spec.container_name.startswith("factory-sandbox-t1234-")
    assert "factory.sandbox=1" in head and "factory.ticket=1234" in head and "factory.phase=execute_ticket" in head

    # The host's claude path never enters the container; the CLI args do, verbatim.
    assert HOST_CLAUDE not in spec.command
    assert tail == ["claude", *BASE_CMD[1:]]
    assert spec.cwd == cwd  # the docker client itself runs where the phase would have


def test_mount_is_the_whole_ticket_dir_at_the_same_host_path(ticket_ws):
    cwd = str(ticket_ws / "my-repo")
    spec = wrap_phase(command=BASE_CMD, cwd=cwd, env={}, phase_name="execute_ticket", ticket_id=1234, config=_docker_cfg())
    head, _ = _after_image(spec.command, sandbox_runner.DEFAULT_IMAGE)
    mounts = [head[i + 1] for i, a in enumerate(head) if a == "-v"]
    assert mounts == [f"{ticket_ws}:{ticket_ws}"]          # one mount, host path == container path
    assert spec.mount_root == str(ticket_ws)
    # so the connected clone the prompt names by absolute path is visible too
    assert (ticket_ws / "connected-repo").exists()
    assert str(ticket_ws / "connected-repo").startswith(spec.mount_root)


def test_mount_root_outside_workspaces_is_cwd_itself(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_paths, "ISOLATED_WORKSPACES_DIR", tmp_path / "iw")
    other = tmp_path / "elsewhere" / "repo"
    other.mkdir(parents=True)
    assert mount_root_for(str(other)) == str(other.resolve())
    # a non-ticket dir directly under the workspaces root is not widened either
    loose = tmp_path / "iw" / "chat_7" / "main"
    loose.mkdir(parents=True)
    assert mount_root_for(str(loose)) == str(loose.resolve())


def test_optional_user_flag():
    spec = wrap_phase(command=BASE_CMD, cwd="/tmp/w", env={}, phase_name="execute_ticket", config=_docker_cfg(user="1000:1000"))
    head, _ = _after_image(spec.command, sandbox_runner.DEFAULT_IMAGE)
    assert head[head.index("--user") + 1] == "1000:1000"
    spec = wrap_phase(command=BASE_CMD, cwd="/tmp/w", env={}, phase_name="execute_ticket", config=_docker_cfg())
    assert "--user" not in spec.command


def test_git_safe_directory_is_set_inside_the_container():
    spec = wrap_phase(command=BASE_CMD, cwd="/tmp/w", env={}, phase_name="execute_ticket", config=_docker_cfg())
    joined = " ".join(spec.command)
    assert "-e GIT_CONFIG_KEY_0=safe.directory -e GIT_CONFIG_VALUE_0=*" in joined


# ---------------------------------------------------------------- env policy ----

def _container_env_keys(command, image):
    head, _ = _after_image(command, image)
    return [head[i + 1] for i, a in enumerate(head) if a == "-e" and "=" not in head[i + 1]]


def test_env_allowlist_drops_credentials_and_never_puts_values_in_argv():
    env = build_runtime_env({
        "PATH": "/usr/bin", "HOME": "/Users/x",
        "DB_HOST": "rds", "DB_PASSWORD": "s3cret-db", "MYSQL_PASSWORD": "s3cret-mysql",
        "AWS_SECRET_ACCESS_KEY": "s3cret-aws", "GITHUB_TOKEN": "s3cret-gh", "SESSION_SECRET": "s3cret-sess",
        "ANTHROPIC_API_KEY": "sk-ant-secret", "CLAUDE_CODE_OAUTH_TOKEN": "oauth-secret",
        "HTTPS_PROXY": "http://corp-proxy:8080",   # the host's own proxy must not leak in
    })
    spec = wrap_phase(command=BASE_CMD, cwd="/tmp/w", env=env, phase_name="execute_ticket", ticket_id=9, config=_docker_cfg())
    keys = _container_env_keys(spec.command, sandbox_runner.DEFAULT_IMAGE)

    assert {"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "NO_COLOR", "LANG", "LC_ALL"} <= set(keys)
    for bad in ("DB_HOST", "DB_PASSWORD", "MYSQL_PASSWORD", "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN",
                "SESSION_SECRET", "PATH", "HOME"):
        assert bad not in keys, bad
    assert set(spec.dropped_env_keys) >= {"DB_PASSWORD", "MYSQL_PASSWORD", "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN"}

    joined = " ".join(spec.command)
    for secret in ("s3cret", "sk-ant-secret", "oauth-secret", "corp-proxy"):
        assert secret not in joined
    # …but the docker client still has them, so `-e KEY` resolves.
    assert spec.env["ANTHROPIC_API_KEY"] == "sk-ant-secret"
    assert spec.env["DB_PASSWORD"] == "s3cret-db"   # host-side only; not in the -e list
    assert spec.metadata["sandbox"] == "docker" and "DB_PASSWORD" in spec.metadata["sandbox_env_dropped"]


def test_egress_proxy_env_is_ours_not_the_hosts():
    env = {"HTTPS_PROXY": "http://corp-proxy:8080", "no_proxy": "localhost"}
    spec = wrap_phase(command=BASE_CMD, cwd="/tmp/w", env=env, phase_name="execute_ticket",
                      config=_docker_cfg(egress_proxy="http://factory-egress:3128"))
    keys = _container_env_keys(spec.command, sandbox_runner.DEFAULT_IMAGE)
    assert {"HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "NO_PROXY"} <= set(keys)
    assert spec.env["HTTPS_PROXY"] == "http://factory-egress:3128"
    # the host's no_proxy is gone; ours exempts only the span relay (plain HTTP, same network)
    assert spec.env["NO_PROXY"] == spec.env["no_proxy"] == "factory-otel-relay"

    # network none + no proxy: nothing proxy-related is injected at all
    spec = wrap_phase(command=BASE_CMD, cwd="/tmp/w", env=env, phase_name="execute_ticket",
                      config=_docker_cfg(network="none", egress_proxy=""))
    head, _ = _after_image(spec.command, sandbox_runner.DEFAULT_IMAGE)
    assert head[head.index("--network") + 1] == "none"
    assert not any(k.upper() == "HTTPS_PROXY" for k in _container_env_keys(spec.command, sandbox_runner.DEFAULT_IMAGE))
    assert "HTTPS_PROXY" not in spec.env


# ---------------------------------------------------------------- transport ----

def _fake_docker(tmp_path: Path) -> Path:
    """A `docker` that records its argv + env and then behaves like the CLI:
    reads the prompt from stdin, prints a JSON envelope."""
    script = tmp_path / "docker"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"rec = {str(tmp_path / 'docker_call.json')!r}\n"
        "prompt = sys.stdin.read()\n"
        "json.dump({'argv': sys.argv[1:], 'env': dict(os.environ), 'prompt': prompt}, open(rec, 'w'))\n"
        "sys.stdout.write(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False,\n"
        "                             'result': 'answer from inside ' + os.environ.get('ANTHROPIC_API_KEY', '?')}))\n"
        "sys.stdout.flush()\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def test_phase_runtime_runs_through_the_wrapped_command(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_runner, "SANDBOX_LABEL", "factory.sandbox")
    fake = _fake_docker(tmp_path)
    env = build_runtime_env({"PATH": os.environ["PATH"], "ANTHROPIC_API_KEY": "key-123", "DB_PASSWORD": "nope"})
    spec = wrap_phase(command=BASE_CMD, cwd=str(tmp_path), env=env, phase_name="execute_ticket", ticket_id=5,
                      config=_docker_cfg(docker_cmd=str(fake)))
    request = PTYPhaseRequest(
        session_key="t", phase_name="execute_ticket", command=spec.command, prompt="fix the bug",
        cwd=spec.cwd, env=spec.env, ticket_id=5, expect_completion_marker=False,
        watchdog=PhaseWatchdogConfig(timeout_seconds=20),
    )
    result = asyncio.run(PTYPhaseSession(request=request).run())
    assert result.status == "success", result.failure_reason
    assert result.output_text.strip() == "answer from inside key-123"

    rec = json.loads((tmp_path / "docker_call.json").read_text())
    assert rec["prompt"] == "fix the bug"                 # stdin reached the container command
    assert rec["argv"][:3] == ["run", "--rm", "-i"]
    assert "-e" in rec["argv"] and "ANTHROPIC_API_KEY" in rec["argv"]
    assert "DB_PASSWORD" not in rec["argv"]                # never listed for the container
    assert rec["env"]["DB_PASSWORD"] == "nope"             # but present for the client, harmlessly


def test_reap_is_silent_when_docker_is_missing(caplog):
    asyncio.run(sandbox_runner.reap_container("factory-sandbox-tX-deadbeef", docker_cmd="/nonexistent/docker"))
    assert asyncio.run(sandbox_runner.reap_all(SandboxConfig(mode="docker", docker_cmd="/nonexistent/docker"))) == 0
    assert asyncio.run(sandbox_runner.reap_all(SandboxConfig(mode="off"))) == 0


def test_claude_service_wires_the_sandbox_into_the_single_phase_chokepoint():
    src = (Path(__file__).resolve().parent.parent / "app" / "services" / "claude_service.py").read_text(encoding="utf-8")
    assert "sandbox_runner.wrap_phase(" in src
    assert "command=spec.command" in src and "env=spec.env" in src
    assert "sandbox_runner.reap_container(" in src


def test_the_retired_cron_switch_isolates_nothing():
    """The nightly guide cron was retired (docs/architecture/lessons.md 「크론 은퇴」) — its switch and
    phases must not quietly turn the sandbox on, nor wrap a phase name nobody runs any more."""
    cfg = SandboxConfig.from_env({"FACTORY_SANDBOX_CRON": "docker"})
    assert not cfg.enabled
    assert not cfg.applies_to("guide_update_bugs")
    root = Path(__file__).resolve().parents[1]
    assert not (root / "scripts" / "update_prompt_templates_from_bugs.py").exists()
