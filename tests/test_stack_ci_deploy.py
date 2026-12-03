"""CI and local deploy for the TypeScript stacks (app/core/stacks.py) — phase 2: the `ts_app`
command set (with a build step), the CI container covering it, test detection without jest
parsing, and local deploys that build and `npm start` instead of `next start`."""
import ast
import asyncio
import json
import socket
import sys
import urllib.request
from pathlib import Path

import pytest

from app.services import ci_sandbox, test_baseline
from app.services import local_deploy_service as lds
from app.services.post_commit_pipeline import FRAMEWORK_COMMANDS, PostCommitPipeline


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

ROOT = Path(__file__).resolve().parents[1]


def _run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ CI ----

@pytest.mark.parametrize("ptype, stack, expected", [
    ("web", "ts_spa_api", "ts_app"),
    ("api", "ts_api", "ts_app"),
    ("web", None, "react"),            # Next.js, as before
    ("web", "nextjs", "react"),
    ("mobile", None, "flutter"),
])
def test_framework_follows_the_stack(tmp_path, ptype, stack, expected):
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"next": "14"}}))
    assert PostCommitPipeline()._detect_framework(str(tmp_path), ptype, stack) == expected


def test_an_api_project_without_a_stack_is_detected_from_its_files_as_before(tmp_path):
    (tmp_path / "requirements.txt").write_text("fastapi\n")
    assert PostCommitPipeline()._detect_framework(str(tmp_path), "api", None) == "python_api"


def test_ts_app_commands_build_and_test_at_the_root():
    c = FRAMEWORK_COMMANDS["ts_app"]
    assert c["install"] == ["npm", "install"]
    assert c["test"] == ["npm", "test"]                # no jest flags: the workspaces run vitest
    assert c["build"] == ["npm", "run", "build"]       # node_api has none — TS errors showed only at start


def test_the_ci_container_covers_the_typescript_stacks():
    assert ci_sandbox.applies_to("ts_app")


def test_test_detection_without_jest_parsing(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "npm test --workspaces --if-present"}}))
    assert test_baseline.detect_test_setup(str(tmp_path), "ts_app") is not None
    # vitest output must not be read with the jest parser (it would invent a baseline)
    assert "ts_app" not in test_baseline._NODE_FRAMEWORKS


@pytest.mark.parametrize("ptype, framework, schema, e2e_type, hygiene", [
    ("web", "react", True, "web", True),             # Next.js: everything, as before
    ("web", "ts_app", True, "ts_app", False),        # SPA + API: schema check, no jest e2e, no knip
    ("api", "ts_app", True, "ts_app", False),        # API only: the schema check too (type api)
    ("api", "python_api", False, "api", False),
    ("mobile", "flutter", False, "mobile", False),
])
def test_stage_plan(ptype, framework, schema, e2e_type, hygiene):
    from app.services.post_commit_pipeline import stage_plan
    assert stage_plan(ptype, framework) == {"schema_check": schema, "batch_e2e_type": e2e_type, "hygiene": hygiene}


def test_run_uses_the_stage_plan():
    """Review: reverting the inline branches in run() kept every test green. run() must read the
    plan for all three steps — checked on the source, the plan itself is tested above."""
    tree = ast.parse((ROOT / "app/services/post_commit_pipeline.py").read_text())
    run = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_run")
    src = ast.unparse(run)
    assert "plan = stage_plan(project_type, framework)" in src
    for key in ("schema_check", "batch_e2e_type", "hygiene"):
        assert f"plan['{key}']" in src, key


def test_batch_e2e_skips_what_is_not_web():
    res = _run(PostCommitPipeline()._run_batch_e2e(1, "/nonexistent", "ts_app", 1))
    assert res.skipped


def test_schema_check_finds_the_typescript_db_file(tmp_path, monkeypatch):
    from app.services import post_commit_pipeline as pcp
    logged = []

    async def log(*a, **k):
        logged.append(a)
    monkeypatch.setattr(pcp.execution_logger, "log_ticket_info", log)
    monkeypatch.setattr(pcp.execution_logger, "log_ticket_warning", log)
    db = tmp_path / "api" / "src" / "lib" / "db.ts"
    db.parent.mkdir(parents=True)
    db.write_text("// nothing here\n")
    res = _run(PostCommitPipeline()._check_ensure_schema(1, str(tmp_path)))
    assert res is not None and not res.success          # found it, and it lacks ensureSchema
    db.write_text("async function ensureSchema() { /* CREATE DATABASE */ }")
    health = tmp_path / "api" / "src" / "routes" / "health.ts"
    health.parent.mkdir(parents=True)
    health.write_text("import { initDb } from '../lib/db';")
    logged.clear()
    res = _run(PostCommitPipeline()._check_ensure_schema(1, str(tmp_path)))
    assert res is None or res.success
    assert not any("advisory" in str(a) for a in logged)   # the TS health route counts


def _calls(path: Path, attr: str):
    tree = ast.parse(path.read_text())
    return [c for c in ast.walk(tree) if isinstance(c, ast.Call) and getattr(c.func, "attr", None) == attr]


def test_every_local_deploy_call_passes_the_stack():
    for f in ("app/services/post_commit_pipeline.py", "app/api/deploy.py"):
        calls = [c for c in _calls(ROOT / f, "deploy")
                 if isinstance(c.func, ast.Attribute) and getattr(c.func.value, "id", "") == "local_deploy_service"]
        assert calls, f
        assert all(any(k.arg == "stack" for k in c.keywords) for c in calls), f


def test_the_executor_prewarms_by_stack():
    calls = [c for c in ast.walk(ast.parse((ROOT / "app/services/ticket_executor.py").read_text()))
             if isinstance(c, ast.Call) and getattr(c.func, "id", None) == "prepare_for_ticket"]
    assert calls and all(any(k.arg == "stack" for k in c.keywords) for c in calls)


def test_prewarm_treats_an_api_only_ts_project_as_a_node_app(monkeypatch):
    from app.services import dependency_prewarm_service as dps
    seen = []

    async def where():
        return "host", "test"

    async def prewarm(ticket_id, working_dir, project_type):
        seen.append(project_type)
        return True
    monkeypatch.setattr(dps, "install_location", where)
    monkeypatch.setattr(dps, "prewarm_dependencies", prewarm)
    _run(dps.prepare_for_ticket(1, "/x", "api", stack="ts_api"))
    _run(dps.prepare_for_ticket(1, "/x", "api", stack=None))
    assert seen == ["web", "api"]


def test_first_ticket_build_gate_covers_an_api_only_ts_project(monkeypatch):
    from app.services import first_ticket_build_gate as g

    async def ts(pid):
        return True

    async def not_ts(pid):
        return False

    class _S:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, *a, **k):
            class R:
                def scalar(self):
                    return 0
            return R()
    monkeypatch.setattr("app.models.database.async_session_maker", lambda: _S())
    monkeypatch.setattr(g, "_is_ts_stack", ts)
    assert "npm run build" in _run(g.build_first_ticket_build_gate_section(5, 9, "api"))
    monkeypatch.setattr(g, "_is_ts_stack", not_ts)
    assert _run(g.build_first_ticket_build_gate_section(5, 9, "api")) == ""


# ------------------------------------------------------------------ local deploy ----

def test_start_command_by_stack():
    assert lds.app_start_argv("ts_spa_api", 4001) == ["npm", "start"]
    assert lds.app_start_argv("ts_api", 4001) == ["npm", "start"]
    assert lds.app_start_argv(None, 4001)[:3] == ["npx", "next", "start"]


def test_the_app_container_runs_the_stack_start_command():
    from sdk_executor.container import ContainerConfig
    cfg = ContainerConfig.from_env({})
    ts = lds._app_container_args(name="n", project_id=1, working_dir="/w", port=4001, env={},
                                 config=cfg, stack="ts_api")
    nxt = lds._app_container_args(name="n", project_id=1, working_dir="/w", port=4001, env={}, config=cfg)
    assert ts[-2:] == ["npm", "start"] and "next" not in ts
    assert nxt[-7:-4] == ["npx", "next", "start"]


def test_container_backend_is_open_to_an_api_only_ts_project():
    env = {"FACTORY_DEPLOY_BACKEND": "local"}         # past the type gate, the switch decides
    assert _run(lds.resolve_deploy_backend("api", env, stack="ts_api")) == ("local", "FACTORY_DEPLOY_BACKEND=local")
    backend, why = _run(lds.resolve_deploy_backend("api", env))
    assert backend == "local" and "Node apps" in why     # an api project of unknown language stays host


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_host_deploy_builds_then_npm_starts_a_ts_project(tmp_path):
    """No network: a package.json whose build writes a marker and whose start serves PORT."""
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {
        "build": "node -e \"require('fs').writeFileSync('built.txt','1')\"",
        "start": "node -e \"require('http').createServer((q,r)=>r.end(require('fs').readFileSync('built.txt'))).listen(process.env.PORT)\"",
    }}))
    port = _free_port()
    svc = lds.LocalDeployService()
    proc = _run(svc._start_process("api", str(tmp_path), port, tmp_path / "deploy.log", {}, stack="ts_api"))
    try:
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read()
        assert body == b"1"                       # built first, then started with PORT
    finally:
        svc._kill_process(proc)


def test_host_deploy_stops_on_a_failed_build(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"build": "node -e \"process.exit(3)\"",
                                                                    "start": "node -e \"\""}}))
    with pytest.raises(RuntimeError, match="build failed"):
        _run(lds.LocalDeployService()._start_process("web", str(tmp_path), _free_port(),
                                                      tmp_path / "deploy.log", {}, stack="ts_spa_api"))


class _FakeProcess:
    pid = 4242
    returncode = None


@pytest.mark.parametrize("backend", ["local", "container"])
def test_deploy_hands_the_stack_to_every_step(monkeypatch, backend):
    """Review: dropping `stack=` in deploy() left every test green — and would start a TS API
    without a build (host) or with `next start` (container). Drive deploy() itself."""
    svc = lds.LocalDeployService()
    seen = {}

    async def none(*a, **k):
        return None

    async def true(*a, **k):
        return True

    async def resolve(project_type, environ=None, stack=None):
        seen["backend"] = stack
        return backend, "test"

    async def start(project_type, working_dir, port, log_file, env_vars=None, stack=None):
        seen["start"] = stack
        return _FakeProcess()

    async def container_up(project_id, token, working_dir, port, log_file, env_vars, stack=None):
        seen["container"] = stack
        return type("A", (), {"name": "c1", "kill": none, "alive": true})()

    async def reserve(*a, **k):
        return 4555, "tok", None

    async def record(*a, **k):
        return 7

    async def commit(*a, **k):
        return "c" * 40

    async def env(*a, **k):
        return {}

    class HostApp:                      # the real one checks a live process group
        def __init__(self, svc, process):
            self.name = None

        alive = true
        kill = none

    monkeypatch.setattr(lds, "resolve_deploy_backend", resolve)
    monkeypatch.setattr(lds, "_platform_env", env)
    monkeypatch.setattr(lds, "_HostApp", HostApp)
    for name, fn in {"_get_row": none, "_resolve_commit": commit, "stop": true, "_reserve_port": reserve,
                     "_create_deployment_record": record, "_clone_repo": none, "_install_deps": none,
                     "_start_process": start, "_container_up": container_up, "_update_row": true,
                     "_health_check": true, "_update_deployment_record": none, "_delete_row": none}.items():
        monkeypatch.setattr(svc, name, fn)
    res = _run(svc.deploy(project_id=9, project_name="p", project_type="api", repo_url="r",
                          commit_hash="HEAD", stack="ts_api"))
    assert res["success"], res
    assert seen["backend"] == "ts_api"
    assert seen["start" if backend == "local" else "container"] == "ts_api"
