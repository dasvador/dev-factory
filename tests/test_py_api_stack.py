"""Python API stack (py_api — dasvador/project-default-py): creation, guides, CI commands and a
host deploy in the project's OWN virtualenv (never the factory's)."""
import asyncio
import json
import socket
import sys
import urllib.request
from pathlib import Path

import pytest

from app.core import stacks
from app.core.repo_defaults import template_for_stack
from app.services import local_deploy_service as lds
from app.services.claude_service import ClaudeService  # noqa: F401
from app.services.post_commit_pipeline import FRAMEWORK_COMMANDS, PostCommitPipeline, stage_plan

cs = sys.modules["app.services.claude_service"]


def test_creation_and_template():
    assert stacks.resolve_creation("api", "py_api", True) == ("api", "py_api")
    assert stacks.resolve_creation("api", "py_api", False) == ("api", "py_api")    # API-only anyway
    with pytest.raises(ValueError):
        stacks.resolve_creation("web", "py_api", True)        # no Python web screens
    assert template_for_stack("py_api", {}).endswith("/project-default-py")
    assert template_for_stack("py_api", {"FACTORY_PY_TEMPLATE_REPO_URL": "https://x/py/"}) == "https://x/py"


def test_guides():
    _, names = cs.ClaudeService().collect_applicable_guides(
        project_type="api", ticket_category="spec", ticket_text="API 추가", stack="py_api")
    assert "py_api_guide.md" in names
    assert not set(names) & {"api_dev_guide.md", "ts_api_guide.md", "spa_guide.md", "web_dev_guide.md"}
    root = Path(__file__).resolve().parents[1] / "app" / "prompt_templates"
    assert (root / "py_api_guide.md").is_file()


def test_ci_uses_the_projects_own_venv(tmp_path):
    assert PostCommitPipeline()._detect_framework(str(tmp_path), "api", "py_api") == "py_app"
    c = FRAMEWORK_COMMANDS["py_app"]
    assert c["test"][0] == ".venv/bin/python" and c["build"][:3] == [".venv/bin/python", "-m", "compileall"]
    assert stage_plan("api", "py_app")["schema_check"] is True


def test_py_app_test_detection_and_parsing(tmp_path):
    from app.services import test_baseline as tb
    (tmp_path / "tests").mkdir()
    assert tb.detect_test_setup(str(tmp_path), "py_app") is not None
    out = ("FAILED tests/test_a.py::test_x - assert 1 == 2\n"
           "ERROR tests/test_b.py - ModuleNotFoundError\n=== 1 failed, 1 error in 0.1s ===")
    got = tb.extract_failing_suites("py_app", out)
    assert got and any("test_a.py" in g for g in got) and any("test_b.py" in g for g in got)


def test_schema_check_reads_the_python_db_file(tmp_path, monkeypatch):
    from app.services import post_commit_pipeline as pcp
    logs = []

    async def log(*a, **k):
        logs.append(a)
    monkeypatch.setattr(pcp.execution_logger, "log_ticket_info", log)
    monkeypatch.setattr(pcp.execution_logger, "log_ticket_warning", log)
    (tmp_path / "app" / "routes").mkdir(parents=True)
    (tmp_path / "app" / "db.py").write_text("# nothing\n")
    res = asyncio.run(PostCommitPipeline()._check_ensure_schema(1, str(tmp_path)))
    assert res is not None and not res.success and "project-default-py" in res.output
    (tmp_path / "app" / "db.py").write_text("CREATE DATABASE IF NOT EXISTS")
    (tmp_path / "app" / "routes" / "health.py").write_text("await db.init_db()")
    logs.clear()
    res = asyncio.run(PostCommitPipeline()._check_ensure_schema(1, str(tmp_path)))
    assert (res is None or res.success) and not any("advisory" in str(a) for a in logs)


def test_health_is_the_db_backed_route():
    assert lds.health_url("http://localhost:4001", "py_api") == "http://localhost:4001/api/health"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_host_deploy_installs_into_a_project_venv_and_starts_with_it(tmp_path):
    """Real venv, no network: an empty requirements.txt, a start.sh that serves PORT with $PYTHON."""
    (tmp_path / "requirements.txt").write_text("")
    (tmp_path / "start.sh").write_text(
        '#!/usr/bin/env bash\nexec "$PYTHON" -c "import http.server,os,sys;'
        "h=type('H',(http.server.BaseHTTPRequestHandler,),{'do_GET':lambda s:(s.send_response(200),s.end_headers(),"
        "s.wfile.write(sys.executable.encode())),'log_message':lambda *a:None});"
        "http.server.HTTPServer(('127.0.0.1',int(os.environ['PORT'])),h).serve_forever()\"\n")
    svc = lds.LocalDeployService()
    asyncio.run(svc._install_deps("api", str(tmp_path), {}, stack="py_api"))
    assert (tmp_path / ".venv" / "bin" / "python").exists()
    port = _free_port()
    proc = asyncio.run(svc._start_process("api", str(tmp_path), port, tmp_path / "deploy.log", {}, stack="py_api"))
    try:
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10).read().decode()
        assert str(tmp_path / ".venv") in body                # the project venv's python ran it
    finally:
        svc._kill_process(proc)


def test_web_without_screens_and_python_becomes_an_api_project():
    """Review: the settings page offers web + 웹 화면 제외 + Python, and the server refused it."""
    assert stacks.resolve_creation("web", "py_api", False) == ("api", "py_api")
    with pytest.raises(ValueError):
        stacks.resolve_creation("web", "py_api", True)


def test_project_venvs_come_from_the_base_interpreter():
    import os
    import sys
    py = stacks.base_python()
    assert os.path.exists(py)
    if sys.prefix != sys.base_prefix:                      # running inside a venv
        assert not py.startswith(sys.prefix)


def test_py_app_children_get_an_allowlisted_environment(monkeypatch):
    """Review: host CI handed the factory's whole environment (secrets) to model-written tests."""
    from app.services import post_commit_pipeline as pcp
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "s3cret")
    monkeypatch.setenv("MYSQL_PASSWORD", "pw")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:3128")
    monkeypatch.setenv("PATH", "/usr/bin")
    token = pcp._HOST_ENV_MINIMAL.set(True)
    try:
        env = pcp._child_env()
    finally:
        pcp._HOST_ENV_MINIMAL.reset(token)
    assert "GOOGLE_CLIENT_SECRET" not in env and "MYSQL_PASSWORD" not in env
    assert env["PATH"] == "/usr/bin" and env["CI"] == "1"
    assert env["HTTPS_PROXY"] == "http://proxy:3128"        # pip behind a proxy (review r2)
    assert "GOOGLE_CLIENT_SECRET" in pcp._child_env()        # other frameworks unchanged


def test_a_missing_project_venv_fails_the_step(tmp_path):
    """Review: a failed venv install made test and build "skipped = success" and deploy went on."""
    from app.services import post_commit_pipeline as pcp
    res = asyncio.run(PostCommitPipeline()._run_step(1, str(tmp_path), "Build", [".venv/bin/python", "-m", "compileall"], 30))
    assert res.success is False and not res.skipped and "venv" in res.output
    assert res.infra_error           # a host problem — no bug ticket the model cannot act on (review r2)


def test_python_ci_runs_in_its_own_image():
    from app.services import ci_sandbox
    cfg = ci_sandbox.config_for("py_app", {})
    assert cfg.image == ci_sandbox.PYTHON_IMAGE_DEFAULT and cfg.read_only is True
    assert ci_sandbox.config_for("py_app", {"FACTORY_CI_PYTHON_IMAGE": "x/py:1"}).image == "x/py:1"


def test_the_container_install_uses_the_images_python():
    from app.services import post_commit_pipeline as pcp
    assert '"python3" -m venv .venv' in pcp._py_install_cmd(in_container=True)[-1]
    assert stacks.base_python() in pcp._py_install_cmd(in_container=False)[-1]
    import inspect
    src = inspect.getsource(pcp.PostCommitPipeline._run)
    # chosen AFTER the backend is known
    assert src.index("ci_sandbox.resolve_backend(framework)") < src.index("_py_install_cmd(in_container=")


def test_the_install_command_uses_the_base_interpreter():
    from app.services import post_commit_pipeline as pcp
    cmd = pcp._py_install_cmd()
    assert stacks.base_python() in cmd[-1] and "-m venv .venv" in cmd[-1]


def test_run_switches_the_minimal_environment_on_for_py_app_only():
    """Review r2: deleting the one line in run() kept every other test green."""
    import inspect
    src = inspect.getsource(PostCommitPipeline._run)
    assert '_HOST_ENV_MINIMAL.set(framework == "py_app")' in src
    assert src.index('_HOST_ENV_MINIMAL.set(') < src.index('_install_dependencies(')   # before model code runs


def test_a_missing_venv_is_an_infra_error_in_the_container_too(tmp_path, monkeypatch):
    """Review: in the container a missing .venv/bin/python is rc 127 from `timeout`, not
    FileNotFoundError — it became a code bug ticket. Checked before either backend runs."""
    from app.services import post_commit_pipeline as pcp, ci_sandbox

    async def boom(*a, **k):
        raise AssertionError("must not reach the container")
    monkeypatch.setattr(ci_sandbox, "run", boom)
    token = pcp._CI_BACKEND.set(("container", "test"))
    try:
        res = asyncio.run(PostCommitPipeline()._run_step(1, str(tmp_path), "Unit Test", [".venv/bin/python", "-m", "pytest"], 30))
    finally:
        pcp._CI_BACKEND.reset(token)
    assert res.success is False and res.infra_error and "venv" in res.output


def test_a_container_venv_dangling_on_the_host_still_counts_as_present(tmp_path):
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "python").symlink_to("/usr/local/bin/python3-image-only")
    from app.services import post_commit_pipeline as pcp
    res = asyncio.run(PostCommitPipeline()._run_step(1, str(tmp_path), "Build", [".venv/bin/python", "-m", "compileall"], 30))
    assert not (res.infra_error and "venv is missing" in res.output)


def test_python_install_keeps_temp_files_off_the_tmpfs():
    from app.services import ci_sandbox, post_commit_pipeline as pcp
    assert ci_sandbox.framework_env("py_app", "/ws/r1") == {"PIP_NO_CACHE_DIR": "1", "TMPDIR": "/ws/r1/.venv/tmp"}
    assert "mkdir -p .venv/tmp" in pcp._py_install_cmd(in_container=True)[-1]


def test_python_install_gets_no_npm_cache(monkeypatch, tmp_path):
    from app.services import ci_sandbox
    calls = []

    class Res:
        exit_code, stdout, stderr, timed_out = 0, "", "", False

    async def docker_exec(argv, timeout=None):
        calls.append(argv)
        return Res()
    monkeypatch.setattr("sdk_executor.container.docker_exec", docker_exec)
    asyncio.run(ci_sandbox.run(["pip", "--version"], cwd=str(tmp_path), timeout_seconds=60,
                               network=ci_sandbox.DEPS_NETWORK, framework="py_app"))
    assert len(calls) == 1 and ".npm" not in " ".join(calls[0])     # no cache-volume init
    assert ci_sandbox.PYTHON_IMAGE_DEFAULT in calls[0]



def test_the_python_tmpdir_follows_the_steps_cwd():
    """Review: TMPDIR was under the MOUNT root while .venv is made in the step's cwd — a project
    in a subdirectory got a TMPDIR that never existed (silent fallback to the 512m tmpfs)."""
    from app.services import ci_sandbox
    assert ci_sandbox.framework_env("py_app", "/ws/r1", cwd="/ws/r1/api")["TMPDIR"] == "/ws/r1/api/.venv/tmp"
