"""Dependency prep for the sandbox (sdk_executor/deps.py) and its wiring.

No docker, no network: decisions and argv are pure; the install path runs against
a fake `docker` script that creates node_modules the way a real install would.
"""
import asyncio
import json
import stat
from pathlib import Path

import pytest

from sdk_executor import deps
from sdk_executor.deps import DepsConfig, build_install_args, install_command, needs_install, prepare_node_modules


@pytest.fixture
def ws(tmp_path):
    w = tmp_path / "repo"
    w.mkdir()
    (w / "package.json").write_text('{"name":"x","dependencies":{"esbuild":"0.21.0"}}')
    return w


# ------------------------------------------------------------------ decisions ----

def test_no_package_json_means_nothing_to_do(tmp_path):
    assert needs_install(tmp_path) == (False, "no package.json")


def test_missing_node_modules_needs_install(ws):
    needed, reason = needs_install(ws, host_system="Darwin")
    assert needed and "missing" in reason


def test_host_installed_modules_are_kept_on_linux_but_not_on_mac(ws):
    (ws / "node_modules").mkdir()
    assert needs_install(ws, host_system="Linux") == (False, "node_modules were installed on a Linux host — already native")
    needed, reason = needs_install(ws, host_system="Darwin")
    assert needed and "darwin" in reason


def test_marker_skips_until_the_lockfile_changes(ws):
    (ws / "package-lock.json").write_text('{"lockfileVersion":3}')
    nm = ws / "node_modules"
    nm.mkdir()
    (nm / deps.MARKER_NAME).write_text(json.dumps({"platform": "linux", "lockfile_hash": deps.lockfile_hash(ws)}))
    assert needs_install(ws, host_system="Darwin")[0] is False
    (ws / "package-lock.json").write_text('{"lockfileVersion":3,"packages":{}}')
    needed, reason = needs_install(ws, host_system="Darwin")
    assert needed and "lockfile changed" in reason


def test_ci_when_a_lockfile_exists_else_install(ws):
    assert install_command(ws)[:2] == ["npm", "install"]
    (ws / "package-lock.json").write_text("{}")
    assert install_command(ws)[:2] == ["npm", "ci"]


# ------------------------------------------------------------------ argv ----

def test_install_args_mount_cache_network_and_proxy(ws):
    cfg = DepsConfig(image="img:x", network="factory-sandbox", egress_proxy="http://factory-egress:3128",
                     cache_volume="cachevol", memory="2g", cpus="1", user="1000:1000")
    args = build_install_args(cfg, str(ws), str(ws.parent), ["npm", "ci"])
    assert args[:3] == ["docker", "run", "--rm"] and "--init" in args
    assert args[args.index("--network") + 1] == "factory-sandbox"
    mounts = [args[i + 1] for i, a in enumerate(args) if a == "-v"]
    assert f"{ws.parent}:{ws.parent}" in mounts and f"cachevol:{deps.CONTAINER_NPM_CACHE}" in mounts
    assert args[args.index("-w") + 1] == str(ws)
    assert f"npm_config_cache={deps.CONTAINER_NPM_CACHE}" in args
    assert "HTTPS_PROXY=http://factory-egress:3128" in args and "NO_PROXY=" in args
    assert args[args.index("--user") + 1] == "1000:1000"
    assert args[-3:] == ["img:x", "npm", "ci"]
    assert f"{deps.DEPS_LABEL}=1" in args

    plain = build_install_args(DepsConfig(), str(ws), None, ["npm", "install"])
    assert plain[plain.index("--network") + 1] == "bridge" and not any(a.startswith("HTTPS_PROXY") for a in plain)
    assert f"{ws}:{ws}" in plain


def test_config_from_env():
    cfg = DepsConfig.from_env({"FACTORY_SDK_DEPS_NETWORK": "factory-sandbox", "FACTORY_SDK_DEPS_PROXY": "http://p:1",
                               "FACTORY_SDK_DEPS_TIMEOUT": "42", "FACTORY_SDK_SANDBOX_IMAGE": "i", "FACTORY_SDK_SANDBOX_DOCKER": "d"})
    assert (cfg.network, cfg.egress_proxy, cfg.timeout_seconds, cfg.image, cfg.docker_cmd) == ("factory-sandbox", "http://p:1", 42, "i", "d")
    assert DepsConfig.from_env({}).network == "bridge"


# ------------------------------------------------------------------ the step ----

def _fake_docker(tmp_path: Path, *, exit_code: int = 0, sleep: float = 0.0) -> Path:
    """Records argv; on success creates <workspace>/node_modules like npm would."""
    script = tmp_path / "docker"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys, time\n"
        f"open({str(tmp_path / 'calls.jsonl')!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "argv = sys.argv[1:]\n"
        "if 'chown' in argv:\n"
        "    sys.exit(0)   # the cache-volume init: succeeds, touches nothing\n"
        f"time.sleep({sleep})\n"
        "ws = argv[argv.index('-w') + 1]\n"
        f"if {exit_code} == 0:\n"
        "    os.makedirs(os.path.join(ws, 'node_modules'), exist_ok=True)\n"
        "else:\n"
        "    sys.stderr.write('npm ERR! code E404\\n')\n"
        f"sys.exit({exit_code})\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def test_prepare_installs_and_writes_the_marker(ws, tmp_path):
    cfg = DepsConfig(docker_cmd=str(_fake_docker(tmp_path)), image="img:x")
    res = asyncio.run(prepare_node_modules(str(ws), mount_root=str(ws.parent), config=cfg, host_system="Darwin"))
    assert res.status == "installed" and res.ok and res.command.startswith("npm install")
    marker = json.loads((ws / "node_modules" / deps.MARKER_NAME).read_text())
    assert marker["platform"] == "linux" and marker["lockfile_hash"] == deps.lockfile_hash(ws) and marker["image"] == "img:x"
    calls = [json.loads(l) for l in (tmp_path / "calls.jsonl").read_text().splitlines()]
    # 1) cache volume init as root, cache volume only, no network; 2) the install as the image user
    assert calls[0][:4] == ["run", "--rm", "--user", "0:0"] and calls[0][-3:] == ["chown", "1000:1000", deps.CONTAINER_NPM_CACHE]
    assert "--network" in calls[0] and calls[0][calls[0].index("--network") + 1] == "none"
    assert not any(str(ws) in a for a in calls[0])                  # the workspace is never mounted into the root container
    assert calls[1][0] == "run" and calls[1][-2:] == ["--no-audit", "--no-fund"] and "--user" not in calls[1]
    # second time: skipped, no docker call
    res2 = asyncio.run(prepare_node_modules(str(ws), config=cfg, host_system="Darwin"))
    assert res2.status == "skipped" and len((tmp_path / "calls.jsonl").read_text().splitlines()) == 2


def test_prepare_reports_failure_and_timeout_without_raising(ws, tmp_path):
    cfg = DepsConfig(docker_cmd=str(_fake_docker(tmp_path, exit_code=1)))
    res = asyncio.run(prepare_node_modules(str(ws), config=cfg, host_system="Darwin"))
    assert res.status == "failed" and not res.ok and "E404" in res.stderr_tail and not (ws / "node_modules").exists()

    cfg = DepsConfig(docker_cmd=str(_fake_docker(tmp_path, sleep=3)), timeout_seconds=1)
    res = asyncio.run(prepare_node_modules(str(ws), config=cfg, host_system="Darwin"))
    assert res.status == "timeout"

    res = asyncio.run(prepare_node_modules(str(ws), config=DepsConfig(docker_cmd="/nonexistent/docker"), host_system="Darwin"))
    assert res.status == "failed" and "not found" in res.reason


# ------------------------------------------------------------------ wiring ----

def test_bridge_runs_the_prep_before_the_task_and_logs_it(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app.services import claude_pty_runtime, sdk_phase

    monkeypatch.setattr(claude_pty_runtime, "SESSION_LOG_DIR", tmp_path / "logs")
    monkeypatch.setenv("FACTORY_EXECUTOR_MODE", "sdk")
    monkeypatch.delenv("FACTORY_SDK_DEPS_PREP", raising=False)
    order = []

    async def fake_prepare(workspace, *, mount_root=None, config=None, host_system=None,
                           transport=None, volume=""):
        order.append(("deps", workspace, mount_root))
        return deps.DepsResult("installed", "node_modules missing", seconds=1.5, command="npm ci")

    async def fake_run_task(prompt, workspace, **kw):
        order.append(("task", workspace))
        return SimpleNamespace(success=True, summary="ok", subtype="success", num_turns=1, total_cost_usd=0.0,
                               duration_ms=1, session_id="s", stop_reason="end_turn", tool_calls=[], errors=[],
                               stderr_tail=[], container_name="c")

    import sdk_executor.deps as deps_mod
    monkeypatch.setattr(deps_mod, "prepare_node_modules", fake_prepare)
    # deps prep follows the RESOLVED backend — pin it, so this test does not depend on
    # whether Docker happens to be running on the machine
    monkeypatch.setattr(sdk_phase, "resolve_backend", lambda *a, **k: _resolved("container", "docker test"))
    ws = tmp_path / "ticket_9" / "repo"
    ws.mkdir(parents=True)
    result = asyncio.run(sdk_phase.run_sdk_execute_phase(
        phase_name="execute_ticket", prompt="p", model=None, cwd=str(ws), ticket_id=9, timeout_seconds=10, run_task=fake_run_task,
    ))
    assert [o[0] for o in order] == ["deps", "task"]
    assert order[0][1] == str(ws) and order[0][2] == str(ws.resolve())
    events = [json.loads(l) for l in Path(result.event_log_path).read_text().splitlines()]
    prep = next(e for e in events if e["event"] == "deps_prepare")
    assert prep["data"]["status"] == "installed" and prep["data"]["command"] == "npm ci"

    monkeypatch.setenv("FACTORY_SDK_DEPS_PREP", "off")
    order.clear()
    asyncio.run(sdk_phase.run_sdk_execute_phase(
        phase_name="execute_ticket", prompt="p", model=None, cwd=str(ws), ticket_id=9, timeout_seconds=10, run_task=fake_run_task,
    ))
    assert [o[0] for o in order] == ["task"]

    # auto resolved to the HOST (Docker down): no container install — the tools run here
    # and ticket_executor's host prewarm already filled node_modules. It used to try the
    # container anyway, fail, and tell the model "the sandbox has no network".
    monkeypatch.delenv("FACTORY_SDK_DEPS_PREP", raising=False)
    monkeypatch.setattr(sdk_phase, "resolve_backend", lambda *a, **k: _resolved("local", "docker unavailable"))
    order.clear()
    asyncio.run(sdk_phase.run_sdk_execute_phase(
        phase_name="execute_ticket", prompt="p", model=None, cwd=str(ws), ticket_id=9, timeout_seconds=10, run_task=fake_run_task,
    ))
    assert [o[0] for o in order] == ["task"]


async def _resolved(*value):
    return value


def test_switch_and_host_prewarm_gate():
    from app.services import sdk_phase

    assert sdk_phase.deps_prep_enabled({"FACTORY_EXECUTOR_MODE": "sdk"}) is True
    assert sdk_phase.deps_prep_enabled({"FACTORY_EXECUTOR_MODE": "sdk", "FACTORY_SDK_DEPS_PREP": "off"}) is False
    assert sdk_phase.deps_prep_enabled({"FACTORY_EXECUTOR_MODE": "cli"}) is False
    # the resolved backend wins over the configured one (auto + no Docker = local)
    assert sdk_phase.deps_prep_enabled({"FACTORY_EXECUTOR_MODE": "sdk"}, backend="local") is False
    # ticket_executor does not pick a location itself: one call that follows the tools
    src = (Path(__file__).resolve().parent.parent / "app" / "services" / "ticket_executor.py").read_text(encoding="utf-8")
    assert "await prepare_for_ticket(ticket.id, working_dir, project_type, stack=" in src
    assert "prewarm_dependencies(" not in src


# ------------------------------------------------------------------ python (.venv) ----

@pytest.fixture
def pyws(tmp_path):
    w = tmp_path / "pyrepo"
    (w / ".git" / "info").mkdir(parents=True)
    (w / "requirements.txt").write_text("fastapi\n")
    return w


def _fake_py_docker(tmp_path: Path, *, exit_code: int = 0, pytest_line: str = "FACTORY_VENV_HAS_PYTEST=1") -> Path:
    """Records argv; on success creates <workspace>/.venv like `python3 -m venv` would and
    prints the pytest probe line the real command ends with."""
    script = tmp_path / "docker"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"open({str(tmp_path / 'calls.jsonl')!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "argv = sys.argv[1:]\n"
        "if 'chown' in argv:\n"
        "    sys.exit(0)\n"
        "ws = argv[argv.index('-w') + 1]\n"
        f"if {exit_code} == 0:\n"
        "    os.makedirs(os.path.join(ws, '.venv', 'bin'), exist_ok=True)\n"
        f"    print('some pip noise'); print({pytest_line!r})\n"
        "else:\n"
        "    sys.stderr.write('ERROR: No matching distribution found for fastapi\\n')\n"
        f"sys.exit({exit_code})\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def test_no_requirements_means_no_venv(tmp_path):
    assert deps.needs_py_install(tmp_path) == (False, "no requirements.txt")


def test_a_venv_not_made_by_the_image_is_rebuilt(pyws):
    assert deps.needs_py_install(pyws) == (True, ".venv missing")
    (pyws / ".venv").mkdir()                         # e.g. the host's: points at the host's python
    needed, reason = deps.needs_py_install(pyws)
    assert needed and "not made by the sandbox image" in reason


def test_venv_marker_skips_until_requirements_change(pyws):
    (pyws / ".venv").mkdir()
    (pyws / ".venv" / deps.MARKER_NAME).write_text(json.dumps(
        {"platform": "linux", "requirements_hash": deps.requirements_hash(pyws)}))
    assert deps.needs_py_install(pyws)[0] is False
    (pyws / "requirements-dev.txt").write_text("pytest\n")          # a dev requirement counts too
    needed, reason = deps.needs_py_install(pyws)
    assert needed and "requirements changed" in reason


def test_py_install_uses_the_image_python_and_dev_requirements(pyws):
    cmd = deps.py_install_command(pyws)
    assert cmd[:2] == ["sh", "-c"] and "python3 -m venv --clear .venv" in cmd[2]
    assert "requirements-dev.txt" not in cmd[2]
    (pyws / "requirements-dev.txt").write_text("pytest\n")
    assert "-r requirements.txt -r requirements-dev.txt" in deps.py_install_command(pyws)[2]


def test_the_venv_is_excluded_from_git_inside_the_container_first(pyws, tmp_path):
    # inside the container, so the volume transport's own .git gets it (it is seeded before
    # this step and collects its patch with `git add -A` — review repro)
    script = deps.py_install_command(pyws)[2]
    assert script.index(".git/info/exclude") < script.index("python3 -m venv")
    # run just that first part with a real shell: idempotent, and git then ignores .venv
    import subprocess
    first = script.split("; python3 -m venv")[0]
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for _ in range(2):
        subprocess.run(["sh", "-c", first], cwd=repo, check=True)
    assert (repo / ".git" / "info" / "exclude").read_text().splitlines().count("/.venv/") == 1
    (repo / ".venv" / "lib").mkdir(parents=True)
    (repo / ".venv" / "lib" / "x.so").write_text("x")
    out = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout
    assert ".venv" not in out
    # an exclude file without a trailing newline must not swallow the rule into its last line
    (repo / ".git" / "info" / "exclude").write_text("foo")
    subprocess.run(["sh", "-c", first], cwd=repo, check=True)
    assert (repo / ".git" / "info" / "exclude").read_text().splitlines() == ["foo", "/.venv/"]


def test_requirements_hash_follows_included_files(pyws):
    (pyws / "requirements.txt").write_text("-r base.txt\n-c constraints.txt\n")
    (pyws / "base.txt").write_text("fastapi\n")
    (pyws / "constraints.txt").write_text("fastapi<1\n")
    before = deps.requirements_hash(pyws)
    (pyws / "base.txt").write_text("fastapi\nhttpx\n")
    assert deps.requirements_hash(pyws) != before
    (pyws / "base.txt").write_text("-r requirements.txt\n")         # a cycle ends
    deps.requirements_hash(pyws)
    outside = pyws.parent / "outside.txt"                          # never read outside the repo
    outside.write_text("a")
    (pyws / "requirements.txt").write_text(f"-r {outside}\n-r ../outside.txt\n")
    h = deps.requirements_hash(pyws)
    outside.write_text("b")
    assert deps.requirements_hash(pyws) == h


def test_prepare_python_venv_uses_the_pip_cache_and_records_pytest(pyws, tmp_path):
    cfg = DepsConfig(docker_cmd=str(_fake_py_docker(tmp_path)), image="img:x", pip_cache_volume="pipvol")
    res = asyncio.run(deps.prepare_python_venv(str(pyws), config=cfg))
    assert res.status == "installed" and res.to_dict()["ecosystem"] == "python" and res.has_pytest is True
    marker = json.loads((pyws / ".venv" / deps.MARKER_NAME).read_text())
    assert marker["platform"] == "linux" and marker["requirements_hash"] == deps.requirements_hash(pyws)
    assert marker["has_pytest"] is True
    calls = [json.loads(l) for l in (tmp_path / "calls.jsonl").read_text().splitlines()]
    assert calls[0][-3:] == ["chown", "1000:1000", deps.CONTAINER_PIP_CACHE]
    assert f"pipvol:{deps.CONTAINER_PIP_CACHE}" in calls[1] and f"PIP_CACHE_DIR={deps.CONTAINER_PIP_CACHE}" in calls[1]
    assert not any(a.startswith("npm_config_cache") for a in calls[1])
    again = asyncio.run(deps.prepare_python_venv(str(pyws), config=cfg))
    assert again.status == "skipped" and again.has_pytest is True             # read back from the marker


def test_a_venv_without_pytest_says_so(pyws, tmp_path):
    cfg = DepsConfig(docker_cmd=str(_fake_py_docker(tmp_path, pytest_line="FACTORY_VENV_HAS_PYTEST=0")))
    res = asyncio.run(deps.prepare_python_venv(str(pyws), config=cfg))
    assert res.status == "installed" and res.has_pytest is False and res.to_dict()["has_pytest"] is False


def test_prepare_python_venv_reports_failure(pyws, tmp_path):
    cfg = DepsConfig(docker_cmd=str(_fake_py_docker(tmp_path, exit_code=1)))
    res = asyncio.run(deps.prepare_python_venv(str(pyws), config=cfg))
    assert res.status == "failed" and res.ecosystem == "python" and "No matching distribution" in res.stderr_tail
    assert not (pyws / ".venv" / deps.MARKER_NAME).exists()


def test_a_spent_budget_skips_what_needs_nothing_and_times_out_the_rest(tmp_path, monkeypatch):
    from app.services import sdk_phase
    import sdk_executor.deps as deps_mod

    monkeypatch.setenv("FACTORY_EXECUTOR_MODE", "sdk")
    monkeypatch.setenv("FACTORY_SDK_DEPS_TIMEOUT", "40")
    clock = {"t": 1000.0}
    monkeypatch.setattr(sdk_phase.time, "monotonic", lambda: clock["t"])

    async def slow_node(workspace, **kw):
        clock["t"] += 39                                            # npm eats the budget
        return deps.DepsResult("timeout", "npm ci exceeded")

    # the real prepare_python_venv: with nothing to install it returns `skipped` (marker's
    # has_pytest included) without docker; with something to install it must not be called
    monkeypatch.setattr(deps_mod, "prepare_node_modules", slow_node)
    monkeypatch.setattr(deps_mod.DepsConfig, "docker_argv", property(lambda self: ["/nonexistent/docker"]))
    ws = tmp_path / "repo"
    ws.mkdir()
    events = []

    def go():
        events.clear()
        return asyncio.run(sdk_phase.prepare_workspace_deps(str(ws), str(ws), lambda k, d: events.append(d),
                                                            backend="container"))

    res = go()                                                      # node-only repo
    assert [r["status"] for r in res] == ["timeout", "skipped"] and res[1]["reason"] == "no requirements.txt"
    assert "Python" not in sdk_phase.deps_prompt_note(res)
    (ws / "requirements.txt").write_text("fastapi\n")               # a Python repo really did lose its turn
    res = go()
    assert res[1]["status"] == "timeout" and res[1]["ecosystem"] == "python"
    assert "(.venv (Python packages)) FAILED" in sdk_phase.deps_prompt_note(res)
    (ws / ".venv").mkdir()                                          # …unless its venv is already prepared
    (ws / ".venv" / deps.MARKER_NAME).write_text(json.dumps(
        {"platform": "linux", "requirements_hash": deps.requirements_hash(ws), "has_pytest": True}))
    res = go()
    assert res[1]["status"] == "skipped" and res[1]["has_pytest"] is True
    assert ".venv/bin/python -m pytest" in sdk_phase.deps_prompt_note(res)


def test_bridge_prepares_python_after_node_and_tells_the_model_how_to_run_it(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app.services import claude_pty_runtime, sdk_phase
    import sdk_executor.deps as deps_mod

    monkeypatch.setattr(claude_pty_runtime, "SESSION_LOG_DIR", tmp_path / "logs")
    monkeypatch.setenv("FACTORY_EXECUTOR_MODE", "sdk")
    monkeypatch.delenv("FACTORY_SDK_DEPS_PREP", raising=False)
    monkeypatch.setattr(sdk_phase, "resolve_backend", lambda *a, **k: _resolved("container", "docker test"))
    seen, py, node = [], {"status": "installed", "has_pytest": True}, {"status": "skipped"}

    async def fake_node(workspace, **kw):
        assert kw["config"].timeout_seconds <= 600                 # one shared budget
        return deps.DepsResult(node["status"], "npm exited 1")

    async def fake_py(workspace, **kw):
        return deps.DepsResult(py["status"], "pip exited 1", ecosystem="python", has_pytest=py["has_pytest"])

    async def fake_run_task(prompt, workspace, **kw):
        seen.append(kw.get("extra_system_prompt") or "")
        return SimpleNamespace(success=True, summary="ok", subtype="success", num_turns=1, total_cost_usd=0.0,
                               duration_ms=1, session_id="s", stop_reason="end_turn", tool_calls=[], errors=[],
                               stderr_tail=[], container_name="c")

    monkeypatch.setattr(deps_mod, "prepare_node_modules", fake_node)
    monkeypatch.setattr(deps_mod, "prepare_python_venv", fake_py)
    ws = tmp_path / "ticket_9" / "repo"
    ws.mkdir(parents=True)
    (ws / "requirements.txt").write_text("fastapi\n")

    def run():
        seen.clear()
        r = asyncio.run(sdk_phase.run_sdk_execute_phase(
            phase_name="execute_ticket", prompt="p", model=None, cwd=str(ws), ticket_id=9, timeout_seconds=10,
            run_task=fake_run_task))
        events = [json.loads(l) for l in Path(r.event_log_path).read_text().splitlines()]
        return [e["data"].get("ecosystem") for e in events if e["event"] == "deps_prepare"], seen[0]

    order, extra = run()
    assert order == ["node", "python"] and ".venv/bin/python -m pytest" in extra

    py["has_pytest"] = False                                     # e.g. the factory's own requirements
    order, extra = run()
    assert ".venv/bin/python" in extra and "-m pytest" not in extra and "pytest is NOT installed" in extra

    node["status"], py["has_pytest"] = "failed", True             # node failing does not hide the venv
    order, extra = run()
    assert "(node_modules) FAILED" in extra and ".venv/bin/python -m pytest" in extra

    py["status"] = "failed"
    order, extra = run()
    assert "(node_modules) FAILED" in extra and "(.venv (Python packages)) FAILED" in extra
    assert ".venv/bin/python -m pytest" not in extra
