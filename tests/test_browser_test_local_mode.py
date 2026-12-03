"""Local mode (CD_MODE=local) browser-tests the local deployments, never Coolify.

Eligibility runs the same loop as remote mode; only the Coolify-only parts change: the
target set is `local_deploy_service.serving_apps()`, "the latest commit is live" is the
deploy record's commit vs the branch HEAD, the URL is the app's `http://localhost:<port>`
(what the deploy sets as NEXTAUTH_URL), and a leftover cloud `dev_domain` is ignored.
"""
import asyncio

import pytest

from app.services.browser_test_service import BrowserTestService
from app.services.deploy_mode import browser_test_target
from tests.test_browser_test_deploy_trigger import _FakeDb, _FakeProject

HEAD = "c0ffee" + "0" * 34


def test_target_follows_where_tickets_are_deployed():
    assert browser_test_target({"CD_MODE": "local"}) == "local"
    # local deploys with a reachable Coolify still test what the ticket built — the local app
    assert browser_test_target({"CD_MODE": "local", "FACTORY_COOLIFY_ENABLED": "true"}) == "local"
    assert browser_test_target({}) == "coolify"
    assert browser_test_target({"FACTORY_COOLIFY_ENABLED": "false"}) is None


@pytest.fixture
def local_mode(monkeypatch):
    monkeypatch.setenv("CD_MODE", "local")
    monkeypatch.delenv("FACTORY_COOLIFY_ENABLED", raising=False)


def _wire(monkeypatch, svc, *, apps, project=None):
    import app.models as models
    import app.services.failure_gate as failure_gate
    from app.services.coolify_service import coolify_service
    from app.services.local_deploy_service import local_deploy_service

    async def _no_coolify(*a, **kw):
        raise AssertionError("Coolify asked in local mode")

    monkeypatch.setattr(coolify_service, "list_project_apps", _no_coolify)
    monkeypatch.setattr(coolify_service, "get_latest_deployment", _no_coolify)
    monkeypatch.setattr(svc, "_is_latest_deploy_live", _no_coolify)

    async def _apps():
        return apps

    monkeypatch.setattr(local_deploy_service, "serving_apps", _apps)
    project = project or _FakeProject(218, "care-dev2")
    # 프로젝트 조회 → 진행 중 티켓 수 → 최신 티켓
    monkeypatch.setattr(models, "async_session_maker", lambda: _FakeDb([[project], 0, None]))

    async def _no(*a, **kw):
        return False

    async def _noop(*a, **kw):
        return None

    async def _head(*a, **kw):
        return HEAD

    monkeypatch.setattr(failure_gate, "has_blocking_failure", _no)
    monkeypatch.setattr(svc, "_auto_cancel_stale_browser_test_tickets", _noop)
    monkeypatch.setattr(svc, "_get_remote_head_commit", _head)
    return project


@pytest.mark.asyncio
async def test_a_current_local_deployment_is_tested_at_its_own_origin(local_mode, monkeypatch):
    svc = BrowserTestService()
    project = _FakeProject(218, "care-dev2")
    project.dev_domain = "care-dev2.dev.jan2s.ai"      # a cloud-era value — must not gate
    _wire(monkeypatch, svc, apps={218: {"url": "http://localhost:4000", "commit": HEAD}}, project=project)
    eligible = await svc._get_eligible_projects()
    assert [(e[0], e[2]) for e in eligible] == [(218, "http://localhost:4000")]


@pytest.mark.asyncio
async def test_a_stale_local_build_is_not_tested(local_mode, monkeypatch):
    svc = BrowserTestService()
    _wire(monkeypatch, svc, apps={218: {"url": "http://localhost:4000", "commit": "deadbee" + "0" * 33}})
    assert await svc._get_eligible_projects(only_project_id=218) == []
    assert svc._skip_reasons[218] == ("최신 배포가 아직 live 가 아니다", True)


@pytest.mark.asyncio
async def test_no_local_deployment_is_benign_when_polling_but_not_after_a_deploy(local_mode, monkeypatch):
    other = {206: {"url": "http://localhost:4000", "commit": HEAD}}
    svc = BrowserTestService()
    _wire(monkeypatch, svc, apps=other)
    assert await svc._get_eligible_projects() == []            # polling: the norm
    assert svc._skip_reasons[218] == ("로컬 배포가 떠 있지 않다", True)

    svc = BrowserTestService()                                 # the trigger of a deploy that succeeded
    _wire(monkeypatch, svc, apps=other)
    assert await svc._get_eligible_projects(only_project_id=218) == []
    assert svc._skip_reasons[218] == ("로컬 배포가 떠 있지 않다", False)

    svc = BrowserTestService()
    _wire(monkeypatch, svc, apps={})
    assert await svc._get_eligible_projects(only_project_id=218) == []
    assert svc._skip_reasons[218] == ("떠 있는 로컬 배포가 하나도 없다", False)


@pytest.mark.asyncio
async def test_run_once_dispatches_in_local_mode(local_mode, monkeypatch):
    svc = BrowserTestService()
    _wire(monkeypatch, svc, apps={218: {"url": "http://localhost:4000", "commit": HEAD}})
    started = []

    async def _fake_test(project_id, name, dev_url, *a, **kw):
        started.append((project_id, dev_url, kw["mode"]))

    monkeypatch.setattr(svc, "_test_project", _fake_test)
    assert await svc.run_once() == 1
    assert started == [(218, "http://localhost:4000", "diff")]


def test_remote_mode_without_coolify_still_tests_nothing(monkeypatch):
    monkeypatch.setenv("CD_MODE", "remote")
    monkeypatch.setenv("FACTORY_COOLIFY_ENABLED", "false")
    svc = BrowserTestService()

    async def _must_not_run(*a, **kw):
        raise AssertionError("eligibility lookup ran with no target")

    monkeypatch.setattr(svc, "_get_eligible_projects", _must_not_run)
    assert asyncio.run(svc.run_once()) == 0


# ------------------------------------------------------------- deploy trigger ----

def test_a_pipeline_local_deploy_triggers_the_test_not_the_coolify_warmup(local_mode, monkeypatch):
    import app.services.deploy_warmup_service as warmup
    from app.services.browser_test_service import browser_test_service
    from app.services.post_commit_pipeline import PostCommitPipeline

    fired = []
    monkeypatch.setattr(browser_test_service, "trigger_after_deploy", fired.append)

    def _no_warmup(*a, **kw):
        raise AssertionError("Coolify warm-up spawned for a local deploy")

    monkeypatch.setattr(warmup, "spawn_warmup", _no_warmup)
    PostCommitPipeline()._spawn_deploy_warmup(99, _FakeProject(218, "care-dev2"))
    assert fired == [218]


# ------------------------------------------------------------- serving_apps ----

def test_serving_apps_reports_live_rows_with_their_deployed_commit(monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    import app.services.local_deploy_service as lds
    from app.models.deployment import Deployment
    from app.models.local_deployment import LocalDeployment

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def _setup():
        async with engine.begin() as conn:
            await conn.run_sync(LocalDeployment.__table__.create)
            await conn.run_sync(Deployment.__table__.create)
        async with maker() as db:
            db.add_all([
                Deployment(id=7, project_id=218, commit_hash=HEAD, status="SUCCEEDED"),
                Deployment(id=8, project_id=206, commit_hash="b" * 40, status="SUCCEEDED"),
                LocalDeployment(project_id=218, host="h", port=4000, pid=111, status="running",
                                working_dir="/d/218", deployment_id=7),
                LocalDeployment(project_id=206, host="h", port=4001, pid=222, status="running",
                                working_dir="/d/206", deployment_id=8),          # dead process
                LocalDeployment(project_id=245, host="h", port=4002, pid=333, status="starting",
                                working_dir="/d/245"),                            # still building
                LocalDeployment(project_id=246, host="other", port=4000, pid=111, status="running",
                                working_dir="/d/246", deployment_id=7),          # another host
            ])
            await db.commit()

    asyncio.run(_setup())
    monkeypatch.setattr(lds, "async_session_maker", maker)
    monkeypatch.setattr(lds, "_group_alive", lambda pid: pid in (111, 333))
    svc = lds.LocalDeployService()
    svc.host = "h"
    apps = asyncio.run(svc.serving_apps())
    assert list(apps) == [218] and apps[218]["started_at"]
    assert {k: v for k, v in apps[218].items() if k != "started_at"} == {
        "url": "http://localhost:4000", "commit": HEAD, "deployment_id": 7}


# ------------------------------------------------------------- manual full scan ----

class _Db:
    def __init__(self, project):
        self._project = project

    async def execute(self, _stmt):
        project = self._project

        class _R:
            def scalar_one_or_none(self):
                return project
        return _R()


def test_manual_full_scan_targets_the_local_deployment(local_mode, monkeypatch):
    from fastapi import HTTPException

    from app.api import admin
    from app.services.browser_test_service import browser_test_service
    from app.services.local_deploy_service import local_deploy_service

    apps = {}

    async def _apps():
        return apps

    started = []

    async def _fake_test(**kw):
        started.append((kw["project_id"], kw["dev_url"], kw["mode"]))

    monkeypatch.setattr(local_deploy_service, "serving_apps", _apps)
    monkeypatch.setattr(browser_test_service, "_test_project", _fake_test)
    db = _Db(_FakeProject(218, "care-dev2"))

    async def _call():
        return await admin.run_full_browser_test(218, db)

    with pytest.raises(HTTPException) as e:
        asyncio.run(_call())
    assert e.value.status_code == 409

    apps[218] = {"url": "http://localhost:4000", "commit": HEAD}

    async def _call_and_drain():
        out = await admin.run_full_browser_test(218, db)
        await asyncio.sleep(0)
        return out

    assert asyncio.run(_call_and_drain())["dev_url"] == "http://localhost:4000"
    assert started == [(218, "http://localhost:4000", "full")]


# ------------------------------------------------------------- moved repository ----

@pytest.mark.asyncio
async def test_a_last_tested_commit_from_a_moved_repo_falls_back_to_a_first_run(tmp_path):
    """Live repro (#206): `last_tested_commit` came from the old WooDangTT repo and is in no
    history of the new one — the diff failed "Invalid revision range" and every cycle skipped."""
    import subprocess

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, stderr=subprocess.DEVNULL).decode().strip()

    git("init", "-b", "main")
    git("config", "user.name", "T")
    git("config", "user.email", "t@example.test")
    (tmp_path / "src").mkdir()
    (tmp_path / "src/page.tsx").write_text("one")
    git("add", ".")
    git("commit", "-m", "one")
    (tmp_path / "src/page.tsx").write_text("two")
    git("commit", "-am", "two")
    head = git("rev-parse", "HEAD")

    context = await BrowserTestService()._build_diff_context(
        206, str(tmp_path), "main", "78cdb6a85772e655713b9b56b6fc2fc7cb16be46", head)
    assert context is not None and not context.get("skip_reason")
    assert context["production_files"] == ["src/page.tsx"]



@pytest.mark.asyncio
async def test_a_failed_unshallow_is_not_mistaken_for_a_moved_repo(tmp_path, monkeypatch):
    """Review repro: a network/auth failure leaves the clone shallow, so the old commit is
    "missing" without the repo having moved. Falling back then shrank the diff to the last
    production commit and verified everything in between. It must skip the cycle instead."""
    import subprocess

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, stderr=subprocess.DEVNULL).decode().strip()

    git("init", "-b", "main")
    git("config", "user.name", "T")
    git("config", "user.email", "t@example.test")
    (tmp_path / "src").mkdir()
    (tmp_path / "src/page.tsx").write_text("one")
    git("add", ".")
    git("commit", "-m", "one")
    (tmp_path / "src/page.tsx").write_text("two")
    git("commit", "-am", "two")       # so a (wrong) first-run fallback would yield a real diff
    head = git("rev-parse", "HEAD")

    async def _failed(_repo_dir):
        return False

    monkeypatch.setattr(BrowserTestService, "_unshallow", staticmethod(_failed))
    context = await BrowserTestService()._build_diff_context(
        206, str(tmp_path), "main", "78cdb6a85772e655713b9b56b6fc2fc7cb16be46", head)
    assert context is None


# ------------------------------------------------------------- redeploy mid-run ----

@pytest.mark.asyncio
async def test_a_redeploy_during_the_run_discards_the_result(local_mode, monkeypatch, tmp_path):
    """Local redeploys stop the old app before building: a test running across one sees
    connection refused. That is not an observation of the deployment it started on."""
    import json as _json
    from unittest.mock import AsyncMock, Mock

    from app.services.browser_feature_map import select_features
    from app.services.browser_test_report import required_checks

    svc = BrowserTestService()
    svc._REPORT_ROOT = tmp_path
    for name in ("_update_test_time", "_reset_test_time", "_mark_verified", "_record_parse_failure",
                 "_clear_parse_failures", "_cleanup_test_data", "_create_bug_tickets"):
        setattr(svc, name, AsyncMock())
    svc._allow_parse_retry = AsyncMock(return_value=True)
    svc._snapshot_table_ids = AsyncMock(return_value=None)
    svc._get_existing_bug_titles = AsyncMock(return_value=[])
    svc._get_remote_head_commit = AsyncMock(return_value=HEAD)
    svc._cleanup_artifacts = Mock()
    svc._build_diff_context = AsyncMock(return_value={
        "feature_plan": select_features([], ["src/app/page.tsx"], status="absent"),
        "production_files": ["src/app/page.tsx"]})
    checks = [dict(id=n, outcome="blocked", expected="works", reason="connection refused")
              for n in required_checks("diff")]
    svc._run_browser_test_phase = AsyncMock(return_value=_json.dumps(dict(
        schema_version=1, status="blocked", checks=checks, bugs=[{"title": "App down"}])))
    # live repro: a same-commit redeploy keeps url, commit AND deployment_id (the (project,
    # commit) record is reused) — only the deploy's start time tells the two apart
    seen = iter([{"url": "http://localhost:4000", "commit": HEAD, "deployment_id": 7,
                  "started_at": "2026-10-04 15:27:00"},
                 {"url": "http://localhost:4000", "commit": HEAD, "deployment_id": 7,
                  "started_at": "2026-10-04 15:28:10"}])

    async def _deployment(_pid):
        return next(seen)

    monkeypatch.setattr(svc, "_local_deployment", _deployment)
    await svc._test_project(218, "care-dev2", "http://localhost:4000", "", mode="diff",
                            repo_url="repo", repo_branch="dev2")
    svc._create_bug_tickets.assert_not_awaited()
    svc._record_parse_failure.assert_not_awaited()
    svc._mark_verified.assert_not_awaited()
    svc._reset_test_time.assert_awaited_once_with(218)
    assert _json.loads((tmp_path / "p218.json").read_text())["status"] == "deploy_changed"



def test_serving_apps_reads_the_clone_when_the_record_says_head(monkeypatch, tmp_path):
    """`_resolve_commit` records "HEAD" when ls-remote fails; the browser test would then never
    see that deploy as current. The deployment directory knows what actually runs."""
    import subprocess

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    import app.services.local_deploy_service as lds
    from app.models.deployment import Deployment
    from app.models.local_deployment import LocalDeployment

    wd = tmp_path / "project_218"
    wd.mkdir()
    for args in (["init", "-b", "main"], ["config", "user.name", "T"], ["config", "user.email", "t@e.test"],
                 ["commit", "--allow-empty", "-m", "x"]):
        subprocess.check_call(["git", *args], cwd=wd, stdout=subprocess.DEVNULL)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=wd).decode().strip()

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def _setup():
        async with engine.begin() as conn:
            await conn.run_sync(LocalDeployment.__table__.create)
            await conn.run_sync(Deployment.__table__.create)
        async with maker() as db:
            db.add_all([Deployment(id=7, project_id=218, commit_hash="HEAD", status="SUCCEEDED"),
                        Deployment(id=8, project_id=206, commit_hash="HEAD", status="SUCCEEDED"),
                        LocalDeployment(project_id=218, host="h", port=4000, pid=111, status="running",
                                        working_dir=str(wd), deployment_id=7),
                        LocalDeployment(project_id=206, host="h", port=4001, pid=111, status="running",
                                        working_dir=str(tmp_path / "gone"), deployment_id=8)])
            await db.commit()

    asyncio.run(_setup())
    monkeypatch.setattr(lds, "async_session_maker", maker)
    monkeypatch.setattr(lds, "_group_alive", lambda pid: True)
    svc = lds.LocalDeployService()
    svc.host = "h"
    apps = asyncio.run(svc.serving_apps())
    assert apps[218]["commit"] == sha
    assert apps[206]["commit"] == "HEAD"         # unreadable dir: unknown stays unknown (not current)

    # the app container can write this .git: a HEAD naming no real commit is refused (review)
    (wd / ".git" / "HEAD").write_text("0123456789abcdef0123456789abcdef01234567\n")
    assert asyncio.run(svc.serving_apps())[218]["commit"] == "HEAD"
