"""sdk_executor — the SDK-split executor skeleton.

No docker, no network, no model here. The argv policy and the path guard are pure;
the tools are exercised against an in-memory fake container; the container's
subprocess path is exercised against a fake `docker` script; the SDK options are
inspected for the one property that matters: the model has no tool that runs on
the host.
"""
import asyncio
import json
import os
import stat
from pathlib import Path

import pytest

from sdk_executor import container as C
from sdk_executor.container import ContainerConfig, ExecResult, SandboxContainer, build_create_args, build_exec_args, truncate_output
from sdk_executor.executor import SYSTEM_PROMPT, build_options
from sdk_executor.tools import SANDBOX_SERVER_NAME, build_sandbox_tools, tool_names


# ------------------------------------------------------------------ argv policy ----

def test_create_args_isolate_the_container(tmp_path):
    cfg = ContainerConfig(image="img:x", memory="1g", cpus="1", pids_limit="64", user="1000:1000")
    args = build_create_args(cfg, "box", str(tmp_path))
    assert args[:2] == ["docker", "create"]
    assert args[args.index("--network") + 1] == "none"
    assert "--init" in args and args[args.index("--cap-drop") + 1] == "ALL"
    assert args[args.index("--security-opt") + 1] == "no-new-privileges"
    assert args[args.index("--memory") + 1] == "1g" and args[args.index("--pids-limit") + 1] == "64"
    assert args[args.index("-v") + 1] == f"{tmp_path}:{tmp_path}"     # one mount, same path
    assert args.count("-v") == 1
    assert args[args.index("-w") + 1] == str(tmp_path)
    assert args[args.index("--user") + 1] == "1000:1000"
    assert args[-3:] == ["img:x", "sleep", "infinity"]
    assert f"{C.SANDBOX_LABEL}=1" in args


def test_mount_root_widens_the_mount_but_not_the_workdir(tmp_path):
    ticket = tmp_path / "ticket_5"
    repo = ticket / "repo"
    (ticket / "connected").mkdir(parents=True)
    repo.mkdir()
    args = build_create_args(ContainerConfig(), "box", str(repo), str(ticket))
    assert args[args.index("-v") + 1] == f"{ticket}:{ticket}"
    assert args[args.index("-w") + 1] == str(repo)

    box = SandboxContainer(str(repo), ContainerConfig(), mount_root=str(ticket))
    assert box.resolve_path("../connected/x.ts") == f"{ticket.resolve()}/connected/x.ts"   # sibling clone visible
    with pytest.raises(ValueError):
        box.resolve_path("../../elsewhere")
    with pytest.raises(ValueError):
        SandboxContainer(str(tmp_path / "other"), ContainerConfig(), mount_root=str(ticket))


def test_exec_args_enforce_timeout_inside_the_container():
    cfg = ContainerConfig()
    args = build_exec_args(cfg, "box", ["sh", "-c", "npm test"], cwd="/w", timeout_seconds=42)
    assert args[:2] == ["docker", "exec"]
    assert "-i" not in args
    assert args[args.index("-w") + 1] == "/w"
    i = args.index("box")
    assert args[i + 1:] == ["timeout", "-s", "KILL", "42", "sh", "-c", "npm test"]
    assert "-i" in build_exec_args(cfg, "box", ["cat"], cwd="/w", timeout_seconds=1, interactive=True)


def test_config_from_env():
    cfg = ContainerConfig.from_env({"FACTORY_SDK_SANDBOX_IMAGE": "i", "FACTORY_SDK_SANDBOX_NETWORK": "none",
                                    "FACTORY_SDK_SANDBOX_EXEC_TIMEOUT": "7", "FACTORY_SDK_SANDBOX_MAX_OUTPUT": "100"})
    assert cfg.image == "i" and cfg.network == "none" and cfg.exec_timeout_seconds == 7 and cfg.max_output_chars == 100
    assert ContainerConfig.from_env({}).network == "none"


def test_truncate_output_keeps_head_and_tail():
    text = "a" * 100 + "b" * 100
    out = truncate_output(text, 60)
    assert out.startswith("a" * 40) and out.endswith("b" * 20) and "omitted" in out
    assert truncate_output("short", 60) == "short"


# ------------------------------------------------------------------ path guard ----

def test_resolve_path_stays_inside_the_workspace(tmp_path):
    box = SandboxContainer(str(tmp_path), ContainerConfig())
    ws = str(tmp_path.resolve())
    assert box.resolve_path("src/a.py") == f"{ws}/src/a.py"
    assert box.resolve_path(f"{ws}/x") == f"{ws}/x"
    assert box.resolve_path("./a/../b") == f"{ws}/b"
    for bad in ("../etc/passwd", "/etc/passwd", f"{ws}/../other", "a/../../b"):
        with pytest.raises(ValueError):
            box.resolve_path(bad)


# ------------------------------------------------------------------ tools ----

class FakeContainer:
    """In-memory stand-in for SandboxContainer (same async surface)."""

    def __init__(self, workspace="/w"):
        self.workspace = workspace
        self.files = {}
        self.commands = []
        self.next_exec = ExecResult(0, "ran", "")

    def _resolve(self, path):
        # same rule as SandboxContainer.resolve_path, on a fake root
        p = Path(path)
        full = os.path.normpath(str((Path(self.workspace) / p) if not p.is_absolute() else p))
        if full != self.workspace and not full.startswith(self.workspace + "/"):
            raise ValueError("path escapes the workspace")
        return full

    async def exec(self, command, *, cwd=None, timeout_seconds=None):
        if cwd:
            self._resolve(cwd)
        self.commands.append((command, cwd, timeout_seconds))
        return self.next_exec

    async def read_file(self, path):
        key = self._resolve(path)
        if key not in self.files:
            raise FileNotFoundError(f"no such file: {path}")
        return self.files[key]

    async def write_file(self, path, data):
        self.files[self._resolve(path)] = data

    async def list_dir(self, path=None):
        self._resolve(path or ".")
        return "\n".join(sorted(self.files))


def _tools():
    fake = FakeContainer()
    tools = {t.name: t for t in build_sandbox_tools(fake)}
    return fake, tools


def _call(tools, name, **args):
    return asyncio.run(tools[name].handler(args))


def test_tool_names_are_the_mcp_names_the_model_sees():
    _, tools = _tools()
    names = tool_names(list(tools.values()))
    assert set(names) == {f"mcp__{SANDBOX_SERVER_NAME}__{n}" for n in ("run", "read_file", "write_file", "edit_file", "list_dir")}


def test_run_reports_exit_code_and_marks_failures():
    fake, tools = _tools()
    out = _call(tools, "run", command="echo hi")
    assert out["is_error"] is False and "exit_code: 0" in out["content"][0]["text"] and "ran" in out["content"][0]["text"]
    fake.next_exec = ExecResult(2, "", "boom")
    out = _call(tools, "run", command="false")
    assert out["is_error"] is True and "exit_code: 2" in out["content"][0]["text"] and "boom" in out["content"][0]["text"]
    fake.next_exec = ExecResult(137, "", "", timed_out=True)
    out = _call(tools, "run", command="sleep 999", timeout_seconds=1)
    assert out["is_error"] is True and "timeout" in out["content"][0]["text"]
    assert fake.commands[-1] == ("sleep 999", None, 1)


def test_write_read_edit_roundtrip_and_edit_guards():
    fake, tools = _tools()
    assert _call(tools, "write_file", path="src/a.txt", content="one two one")["is_error"] is False
    assert _call(tools, "read_file", path="src/a.txt")["content"][0]["text"] == "one two one"

    out = _call(tools, "edit_file", path="src/a.txt", old_string="one", new_string="1")
    assert out["is_error"] is True and "2 times" in out["content"][0]["text"]
    out = _call(tools, "edit_file", path="src/a.txt", old_string="one", new_string="1", replace_all=True)
    assert out["is_error"] is False
    assert fake.files["/w/src/a.txt"] == b"1 two 1"
    out = _call(tools, "edit_file", path="src/a.txt", old_string="zzz", new_string="1")
    assert out["is_error"] is True and "not found" in out["content"][0]["text"]
    out = _call(tools, "edit_file", path="src/a.txt", old_string="", new_string="1")
    assert out["is_error"] is True


def test_tools_refuse_paths_outside_the_workspace():
    _, tools = _tools()
    for name, args in (("read_file", {"path": "../secret"}), ("write_file", {"path": "/etc/x", "content": "y"}),
                       ("edit_file", {"path": "../a", "old_string": "a", "new_string": "b"}),
                       ("list_dir", {"path": "/"}), ("run", {"command": "ls", "cwd": "/etc"})):
        out = _call(tools, name, **args)
        assert out["is_error"] is True, name
        assert "escapes" in out["content"][0]["text"], name


def test_missing_file_is_a_tool_error_not_an_exception():
    _, tools = _tools()
    out = _call(tools, "read_file", path="nope.txt")
    assert out["is_error"] is True and "no such file" in out["content"][0]["text"]


# ------------------------------------------------------------------ SDK options ----

def test_options_leave_the_model_no_host_tool(tmp_path):
    fake = FakeContainer(str(tmp_path))
    opts = build_options(fake, workspace=str(tmp_path), model="sonnet", max_turns=7)
    assert opts.tools == []                                    # every built-in removed
    assert set(opts.allowed_tools) == set(tool_names(build_sandbox_tools(fake)))
    assert all(name.startswith("mcp__sandbox__") for name in opts.allowed_tools)
    assert opts.permission_mode == "dontAsk"                   # deny, never prompt
    assert opts.setting_sources is None                        # no CLAUDE.md / hooks
    assert SANDBOX_SERVER_NAME in opts.mcp_servers
    assert opts.model == "sonnet" and opts.max_turns == 7
    assert str(tmp_path) in opts.system_prompt and "NO network" in opts.system_prompt
    assert "git commit" in SYSTEM_PROMPT


# ------------------------------------------------------------------ transport ----

def _fake_docker(tmp_path: Path) -> Path:
    """A `docker` that records every invocation and emulates create/start/exec/rm.
    `exec … sh -c CMD` prints CMD back; `exec … cat -- PATH` prints a canned body."""
    script = tmp_path / "docker"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"log = open({str(tmp_path / 'calls.jsonl')!r}, 'a')\n"
        "argv = sys.argv[1:]\n"
        "log.write(json.dumps(argv) + '\\n'); log.close()\n"
        "if argv[0] in ('create', 'start', 'rm'):\n"
        "    sys.exit(0)\n"
        "if argv[0] == 'exec':\n"
        "    if 'cat' in argv:\n"
        "        sys.stdout.write('file body'); sys.exit(0)\n"
        "    if '-c' in argv:\n"
        "        if '-i' in argv:\n"
        "            data = sys.stdin.read(); sys.stdout.write(f'stdin {len(data)} bytes'); sys.exit(0)\n"
        "        cmd = argv[argv.index('-c') + 1]\n"
        "        if cmd == 'exit 3':\n"
        "            sys.stderr.write('bad'); sys.exit(3)\n"
        "        sys.stdout.write('ran: ' + cmd); sys.exit(0)\n"
        "sys.exit(1)\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def test_container_lifecycle_and_exec_through_a_fake_docker(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = ContainerConfig(docker_cmd=str(_fake_docker(tmp_path)), exec_timeout_seconds=9)

    async def scenario():
        async with SandboxContainer(str(ws), cfg, task_id="t1") as box:
            assert box.started and box.name.startswith("factory-sdk-sandbox-t1-")
            ok = await box.exec("echo hi")
            assert ok.ok and ok.stdout == "ran: echo hi"
            bad = await box.exec("exit 3")
            assert bad.exit_code == 3 and bad.stderr == "bad" and not bad.ok
            assert (await box.read_file("a.txt")) == b"file body"
            await box.write_file("b/c.txt", b"12345")
        assert box.started is False

    asyncio.run(scenario())
    calls = [json.loads(l) for l in (tmp_path / "calls.jsonl").read_text().splitlines()]
    assert [c[0] for c in calls] == ["create", "start", "exec", "exec", "exec", "exec", "rm"]
    create = calls[0]
    assert create[create.index("--network") + 1] == "none" and f"{ws.resolve()}:{ws.resolve()}" in create
    first_exec = calls[2]
    assert first_exec[first_exec.index("timeout"):first_exec.index("sh")] == ["timeout", "-s", "KILL", "9"]
    assert calls[-1][:3] == ["rm", "-f", create[create.index("--name") + 1]]


def test_the_result_carries_the_sdk_usage(tmp_path, monkeypatch):
    """ResultMessage.usage reaches ExecutionResult — the gateway ledger's token columns come from
    it (sdk_phase passes it on). Dropping it here left every SDK ledger row without tokens."""
    from claude_agent_sdk import ResultMessage
    import sdk_executor.executor as ex
    usage = {"input_tokens": 5, "output_tokens": 6, "cache_read_input_tokens": 7,
             "cache_creation_input_tokens": 8, "cache_creation": {"ephemeral_5m_input_tokens": 8}}
    final = {"usage": usage}

    async def fake_query(prompt, options):
        yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=2,
                            session_id="s", total_cost_usd=0.1, usage=final["usage"], result="ok")
    monkeypatch.setattr(ex, "query", fake_query)
    result = asyncio.run(ex.run_task("p", str(tmp_path), backend="local"))
    assert result.usage == usage and result.total_cost_usd == 0.1
    assert json.loads(json.dumps(result.to_dict()))["usage"] == usage        # nested dicts serialise

    final["usage"] = None                                                     # an SDK result without usage
    assert asyncio.run(ex.run_task("p", str(tmp_path), backend="local")).usage == {}
