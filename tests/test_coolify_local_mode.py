"""CD_MODE=local turns Coolify off everywhere, not only in the ticket deploy step.

Before this, `post_commit_pipeline` was the only reader of CD_MODE; the browser-test
scheduler, prod health monitor, warm-up, deploy keys and project deletion still
called Coolify — and on a machine without the AWS side each call is a TCP connect
that never answers (30s timeout apiece). These tests pin: no network is attempted,
the callers skip cleanly, and remote mode is untouched.
"""
import asyncio

import pytest

from app.services import deploy_mode
from app.services.deploy_mode import CoolifyDisabledError, coolify_enabled


# ------------------------------------------------------------------ the switch ----

def test_mode_and_override_parsing():
    assert deploy_mode.deploy_mode({}) == "remote"
    assert deploy_mode.deploy_mode({"CD_MODE": "LOCAL"}) == "local"
    assert deploy_mode.deploy_mode({"CD_MODE": "weird"}) == "remote"
    assert coolify_enabled({}) is True
    assert coolify_enabled({"CD_MODE": "local"}) is False
    assert coolify_enabled({"CD_MODE": "local", "FACTORY_COOLIFY_ENABLED": "true"}) is True
    assert coolify_enabled({"CD_MODE": "remote", "FACTORY_COOLIFY_ENABLED": "false"}) is False


@pytest.fixture
def local_mode(monkeypatch):
    monkeypatch.setenv("CD_MODE", "local")
    monkeypatch.delenv("FACTORY_COOLIFY_ENABLED", raising=False)


@pytest.fixture
def no_network(monkeypatch):
    """Any attempt to build an HTTP client is a test failure."""
    import httpx

    def _boom(*a, **kw):
        raise AssertionError("network client constructed in local mode")

    monkeypatch.setattr(httpx, "AsyncClient", _boom)


# ------------------------------------------------------------------ coolify ----

def test_request_refuses_before_touching_the_network(local_mode, no_network):
    # A fresh instance: the shared `coolify_service` singleton may be stubbed by
    # other tests' fixtures, and the guard lives in the real method.
    from app.services.coolify_service import CoolifyService

    svc = CoolifyService()
    with pytest.raises(CoolifyDisabledError):
        asyncio.run(svc._request("GET", "/applications"))
    with pytest.raises(CoolifyDisabledError):
        asyncio.run(svc.list_project_apps())
    # get_latest_deployment swallows request errors by design ("no deployment"); what
    # matters here is that it comes back at once without a network attempt.
    assert asyncio.run(svc.get_latest_deployment("uuid")) is None


def test_request_still_goes_out_in_remote_mode(monkeypatch):
    """The guard must not fire in remote mode — prove the request reaches httpx."""
    import httpx
    from app.services.coolify_service import CoolifyService

    monkeypatch.setenv("CD_MODE", "remote")
    monkeypatch.delenv("FACTORY_COOLIFY_ENABLED", raising=False)
    svc = CoolifyService()
    seen = {}

    class _Resp:
        status_code = 200
        text = "{}"
        headers = {}
        def json(self):
            return {"ok": True}
        def raise_for_status(self):
            return None

    class _Client:
        def __init__(self, *a, **kw):
            seen["constructed"] = True
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            return None
        async def get(self, url, headers=None):
            seen["url"] = url
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    asyncio.run(svc._request("GET", "/applications"))
    assert seen.get("constructed") and seen["url"].endswith("/applications")


# ------------------------------------------------------------------ callers ----

def test_browser_test_looks_at_local_deployments_not_coolify(local_mode, no_network, monkeypatch):
    # Local mode tests the local deployments (tests/test_browser_test_local_mode.py); what
    # this file pins is that nothing reaches Coolify on the way — with no local app up,
    # the run ends before any project query.
    from app.services.browser_test_service import BrowserTestService
    from app.services.local_deploy_service import local_deploy_service

    async def _none():
        return {}

    monkeypatch.setattr(local_deploy_service, "serving_apps", _none)
    svc = BrowserTestService()
    assert asyncio.run(svc.run_once()) == 0
    assert asyncio.run(svc.run_once(only_project_id=70)) == 0
    assert svc._skip_reasons[70] == ("떠 있는 로컬 배포가 하나도 없다", False)   # right after a deploy: abnormal


def test_prod_health_monitor_skips(local_mode, no_network, monkeypatch):
    from app.services.prod_health_monitor import prod_health_monitor

    async def _must_not_run(*a, **kw):
        raise AssertionError("targets() ran in local mode")

    monkeypatch.setattr(prod_health_monitor, "targets", _must_not_run)
    assert asyncio.run(prod_health_monitor.run_once()) is None


def test_warmup_is_not_spawned(local_mode, monkeypatch):
    from app.services import deploy_warmup_service as w

    def _must_not_run(*a, **kw):
        raise AssertionError("warm-up task created in local mode")

    monkeypatch.setattr(asyncio, "create_task", _must_not_run)
    w.spawn_warmup(70, "p70", "uuid", "http://127.0.0.1:3070")


def test_deploy_key_is_skipped_with_a_readable_reason(local_mode, no_network):
    from app.services.deploy_key_service import deploy_key_service

    uuid, msg = asyncio.run(deploy_key_service.ensure_deploy_key("https://github.com/WooDangTT/x.git"))
    assert uuid is None and "CD_MODE=local" in msg


def test_pipeline_reads_the_shared_switch(local_mode):
    from app.services.post_commit_pipeline import PostCommitPipeline

    assert PostCommitPipeline()._get_deploy_mode() == "local"


def _scheduler_module():
    # `app.services.__init__` re-exports the AsyncIOScheduler object under the same
    # name as the module, so import the module explicitly.
    import importlib
    return importlib.import_module("app.services.scheduler")


def test_scheduler_does_not_register_coolify_jobs(local_mode, monkeypatch):
    sched = _scheduler_module()

    added = []

    class _FakeScheduler:
        def add_job(self, func, **kw):
            added.append(kw.get("id"))

    monkeypatch.setattr(sched, "scheduler", _FakeScheduler())
    sched.setup_scheduler()
    assert "ticket_executor" in added and "code_review" in added
    assert "prod_health_monitor" not in added
    assert "browser_test" in added          # it tests the local deployments


def test_scheduler_registers_them_in_remote_mode(monkeypatch):
    sched = _scheduler_module()

    monkeypatch.setenv("CD_MODE", "remote")
    monkeypatch.delenv("FACTORY_COOLIFY_ENABLED", raising=False)
    added = []

    class _FakeScheduler:
        def add_job(self, func, **kw):
            added.append(kw.get("id"))

    monkeypatch.setattr(sched, "scheduler", _FakeScheduler())
    sched.setup_scheduler()
    assert {"browser_test", "prod_health_monitor"} <= set(added)
