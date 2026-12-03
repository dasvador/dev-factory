import sys
import os

# Set required environment variables BEFORE any app module imports.
# app.core.config.Settings.__init__ reads MYSQL_PASSWORD at import time
# and raises ValueError if it's empty and db_config.json is absent.
# Force assignment (not setdefault) ensures this works even if the var exists but is empty.
os.environ["MYSQL_PASSWORD"] = os.environ.get("MYSQL_PASSWORD") or "test-password-for-testing"

# Add project root to sys.path so 'app' module is importable
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Force-set ALL required MySQL env vars BEFORE any app.* imports.
# app/core/config.py creates Settings() at module level, which raises ValueError
# if db_config.json is absent and MYSQL_PASSWORD is empty.
# Using direct assignment (NOT setdefault) to guarantee override.
os.environ["MYSQL_HOST"] = "localhost"
os.environ["MYSQL_PORT"] = "3306"
os.environ["MYSQL_USER"] = "root"
os.environ["MYSQL_PASSWORD"] = "test-password"
os.environ["MYSQL_DATABASE"] = "dev_factory"

# The PRODUCT default executor is `sdk`; the SUITE's is `cli`. Tests that exercise ticket
# execution mock the CLI transport (`_run_phase_via_pty`). When the product default
# flipped to sdk, those tests silently took the SDK branch instead and the real executor
# spawned a real `claude` process and called the model from inside pytest — the suite
# hung for 10+ minutes before this line existed. A product default must not change what
# an existing test exercises, so it is pinned here; tests of the SDK path set
# `FACTORY_EXECUTOR_MODE=sdk` themselves (monkeypatch), and `test_sdk_backend` asserts the
# product default with an explicit empty environment.
os.environ["FACTORY_EXECUTOR_MODE"] = "cli"

# The LLM gateway writes a ledger row per model call and reads a fleet cooldown — both in
# MySQL, which the suite does not have. Off for the suite (fail-open would also work, but
# would spend seconds per call on connection errors); tests/test_llm_gateway.py turns it
# on with an in-memory store.
os.environ["FACTORY_LLM_GATEWAY"] = "off"
# The lesson writer (lesson_service) runs a haiku call per finished ticket — a test that drives
# the executor to an outcome inside a running loop would spawn a real `claude`. Off for the
# suite; tests/test_lesson_service.py injects a fake model and a SQLite store.
os.environ["FACTORY_LESSONS"] = "off"
# Likewise the acceptance-criteria writer: one sonnet call per created ticket. A test that
# creates a ticket inside a running loop would spawn a real `claude`.
# tests/test_acceptance_criteria.py injects a fake model and a SQLite store.
os.environ["FACTORY_ACCEPTANCE_CRITERIA"] = "off"
# Traces (llm_trace) go to whatever LANGFUSE_HOST the developer's shell has — a test run must
# never ship fake calls (or real prompts from fixtures) there. tests/test_llm_trace.py opts in.
for _k in ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
    os.environ.pop(_k, None)
# Local deploys default to `auto` = a real container whenever Docker answers — a test must not
# depend on (or start containers in) the machine's Docker. Container tests set it themselves.
os.environ["FACTORY_DEPLOY_BACKEND"] = "local"
# Local mode's app DB user (local_app_db.py): operator-managed for the suite, so a test that
# runs the app's startup never creates a MySQL user or writes data/local_app_db.json.
os.environ["FACTORY_LOCAL_APP_DB_USER"] = "test_app"
os.environ["FACTORY_LOCAL_APP_DB_PASSWORD"] = "test-app-password"


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_semantic_search(monkeypatch):
    """Semantic search downloads a model and builds an index — a test must never do that, nor
    depend on whether this machine has one. BM25 rankings stay exactly what they were; the
    semantic tests switch it back on with a fake embedder and a tmp index."""
    monkeypatch.setenv("FACTORY_SEMANTIC_SEARCH", "off")


@pytest.fixture(autouse=True)
def _no_legacy_factory_setting(monkeypatch):
    """`identity.factory_project_id()` falls back to the legacy `evolution_project_id` in the
    checkout's `data/app_settings.json` — a test must not depend on what that machine has."""
    from app.core import identity
    real = identity._read_legacy_setting
    monkeypatch.setattr(identity, "_read_legacy_setting", lambda: "")
    return real                       # a test that needs the real reader asks for this fixture


@pytest.fixture(autouse=True)
def _no_real_sandbox_token(monkeypatch):
    """sandbox_runner reads the developer's `~/.factory/claude_oauth_token` into a container's
    env when no credential is set — a test must never pull that real secret into memory."""
    from app.services import sandbox_runner
    monkeypatch.setattr(sandbox_runner, "DEFAULT_AUTH_FILE", "")


@pytest.fixture(autouse=True)
def _no_real_sdk_executor(monkeypatch):
    """A test must never start the real SDK executor: that spawns a real `claude` process
    and calls the model, and pytest then waits on it (measured: 10+ minutes, then killed).
    Every SDK test injects a fake `run_task`; reaching the real one means a test took a
    code path it did not mean to — fail it immediately and by name instead of hanging."""
    from app.services import sdk_phase

    def _refuse():
        raise AssertionError(
            "test reached the REAL SDK executor (would spawn `claude` and call the model) — "
            "pass run_task=<fake> to run_sdk_execute_phase, or pin FACTORY_EXECUTOR_MODE=cli"
        )

    monkeypatch.setattr(sdk_phase, "_run_task_callable", _refuse)


@pytest.fixture(autouse=True)
def _assume_lean_cli_flags(monkeypatch):
    """The text-phase flag check runs `claude --help` once per process; a test must not
    depend on whether (or which) `claude` is installed on the machine running it."""
    from app.services import claude_service

    monkeypatch.setattr(claude_service, "_LEAN_FLAGS_SUPPORTED", True)
