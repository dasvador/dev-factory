"""Persistent retry budget, alert delivery, and manual recovery without real I/O."""

import json
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.project import Project
from app.services.browser_test_service import BrowserTestService


FULL_REPORT = json.dumps({
    "schema_version": 1, "status": "completed", "bugs": [],
    "checks": [{"id": name, "outcome": "passed", "page_url": "https://example.test",
                "actions": "Checked the page", "expected": "Works", "observed": "Works"}
               for name in ("access", "interaction", "layout", "console", "mobile_layout", "flicker", "scope:unmapped")],
})


@pytest_asyncio.fixture
async def retry_db(monkeypatch, tmp_path):
    # File-backed SQLite: fresh sessions/services see the same durable budget.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'retry.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Project.__table__.create)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.models.async_session_maker", maker)
    sent = AsyncMock(return_value=True)
    monkeypatch.setattr("app.services.telegram_alert_service.telegram_alert_service.send", sent)
    async with maker() as db:
        db.add_all([
            Project(id=pid, name=f"p{pid}", project_type="web", repository_url="u", is_verified=True)
            for pid in (70, 71)
        ])
        await db.commit()
    yield maker, sent
    await engine.dispose()


@pytest.mark.asyncio
async def test_three_failures_pause_across_service_restart_and_alert_once(retry_db):
    maker, sent = retry_db
    for count in range(1, 4):
        service = BrowserTestService()
        assert await service._allow_parse_retry(70, "p70")
        await service._record_parse_failure(70)
        assert await service._allow_parse_retry(70, "p70") is (count < 3)
    service = BrowserTestService()
    service._run_browser_test_phase = AsyncMock()
    service._get_remote_head_commit = AsyncMock()
    for _ in range(3):
        await service._test_project(70, "p70", "https://example.test", "")
    service._get_remote_head_commit.assert_not_awaited()
    service._run_browser_test_phase.assert_not_awaited()
    assert not service._testing_project_ids
    sent.assert_awaited_once()
    assert "전체 검수" in sent.call_args.args[0]
    async with maker() as db:
        project = await db.get(Project, 70)
        assert project.browser_parse_failures == 3
        assert project.browser_parse_alerted is True
        assert project.is_verified is False
    assert await service._allow_parse_retry(71, "p71")


@pytest.mark.asyncio
async def test_failed_notification_retries_notification_without_running_browser(retry_db):
    _, sent = retry_db
    service = BrowserTestService()
    for _ in range(3):
        await service._record_parse_failure(70)
    sent.side_effect = [False, True]
    service._run_browser_test_phase = AsyncMock()
    for _ in range(3):
        await service._test_project(70, "p70", "https://example.test", "")
    assert sent.await_count == 2
    service._run_browser_test_phase.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("response, recovered", [
    (FULL_REPORT, True),
    ("<<<BUGS_JSON>>>```json []```<<<END_BUGS_JSON>>>", False),
    ("still malformed", False),
])
async def test_manual_scan_only_reopens_budget_after_valid_report(
    retry_db, monkeypatch, tmp_path, response, recovered,
):
    maker, _ = retry_db
    service = BrowserTestService()
    service._REPORT_ROOT = tmp_path / "reports"
    for _ in range(3):
        await service._record_parse_failure(70)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    monkeypatch.setattr("tempfile.mkdtemp", lambda **kwargs: str(run_dir))
    service._get_existing_bug_titles = AsyncMock(return_value=[])
    service._build_test_prompt = Mock(return_value="prompt")
    service._snapshot_table_ids = AsyncMock(return_value=None)
    service._run_browser_test_phase = AsyncMock(return_value=response)
    service._finish_artifact_dir = Mock()
    service._cleanup_artifacts = Mock()

    await service._test_project(70, "p70", "https://example.test", "", mode="full")

    service._run_browser_test_phase.assert_awaited_once()
    assert await service._allow_parse_retry(70, "p70") is recovered
    async with maker() as db:
        project = await db.get(Project, 70)
        assert project.browser_parse_failures == (0 if recovered else 3)
        assert project.is_verified is recovered


@pytest.mark.asyncio
async def test_valid_report_resets_consecutive_counter_and_alert_for_next_incident(retry_db):
    _, sent = retry_db
    service = BrowserTestService()
    for _ in range(3):
        await service._record_parse_failure(70)
    assert not await service._allow_parse_retry(70, "p70")
    await service._clear_parse_failures(70)
    for _ in range(3):
        assert await service._allow_parse_retry(70, "p70")
        await service._record_parse_failure(70)
    assert not await service._allow_parse_retry(70, "p70")
    assert sent.await_count == 2


@pytest.mark.asyncio
async def test_unreadable_budget_never_starts_browser_or_leaks_active_slot():
    service = BrowserTestService()
    service._allow_parse_retry = AsyncMock(side_effect=RuntimeError("DB unavailable"))
    service._run_browser_test_phase = AsyncMock()
    await service._test_project(70, "p70", "https://example.test", "")
    service._run_browser_test_phase.assert_not_awaited()
    assert not service._testing_project_ids


def test_retry_fields_have_upgrade_migrations():
    from app.models.database import _COLUMN_MIGRATIONS
    columns = {(table, column) for table, column, _ in _COLUMN_MIGRATIONS}
    assert ("projects", "browser_parse_failures") in columns
    assert ("projects", "browser_parse_alerted") in columns


@pytest.mark.asyncio
async def test_well_formed_but_blocked_reports_pause_after_three_runs(retry_db, monkeypatch, tmp_path):
    maker, sent = retry_db
    service = BrowserTestService()
    service._REPORT_ROOT = tmp_path / "reports"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    monkeypatch.setattr("tempfile.mkdtemp", lambda **kwargs: str(run_dir))
    service._get_existing_bug_titles = AsyncMock(return_value=[])
    service._build_test_prompt = Mock(return_value="prompt")
    service._get_remote_head_commit = AsyncMock(return_value="a" * 40)
    service._build_diff_context = AsyncMock(return_value={"production_files": ["src/app/page.tsx"]})
    service._snapshot_table_ids = AsyncMock(return_value=None)
    service._run_browser_test_phase = AsyncMock(return_value=json.dumps({
        "schema_version": 1, "status": "blocked", "bugs": [],
        "checks": [{"id": "access", "outcome": "blocked", "expected": "Login works",
                    "reason": "No test account configured"}],
    }))
    service._finish_artifact_dir = Mock()
    service._cleanup_artifacts = Mock()
    for _ in range(4):
        await service._test_project(70, "p70", "https://example.test", "")
    assert service._run_browser_test_phase.await_count == 3
    sent.assert_awaited_once()
    async with maker() as db:
        project = await db.get(Project, 70)
        assert project.browser_parse_failures == 3
        assert project.is_verified is False
        assert project.last_tested_commit is None
    saved = json.loads((service._REPORT_ROOT / "p70.json").read_text())
    assert saved["status"] == "blocked"
    assert saved["checks"][0]["reason"] == "No test account configured"


@pytest.mark.asyncio
async def test_report_storage_failure_cannot_verify_a_project(retry_db, monkeypatch, tmp_path):
    maker, _ = retry_db
    service = BrowserTestService()
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    monkeypatch.setattr("tempfile.mkdtemp", lambda **kwargs: str(run_dir))
    service._get_existing_bug_titles = AsyncMock(return_value=[])
    service._build_test_prompt = Mock(return_value="prompt")
    service._snapshot_table_ids = AsyncMock(return_value=None)
    service._run_browser_test_phase = AsyncMock(return_value=FULL_REPORT)
    service._save_verification_report = Mock(side_effect=OSError("disk full"))
    service._finish_artifact_dir = Mock()
    service._cleanup_artifacts = Mock()
    await service._test_project(70, "p70", "https://example.test", "", mode="full")
    async with maker() as db:
        project = await db.get(Project, 70)
        assert project.is_verified is False
        assert project.browser_parse_failures == 1
    service._finish_artifact_dir.assert_called_once_with(run_dir, 70, "error")



@pytest.mark.asyncio
async def test_an_ordinary_bug_fix_loop_never_pauses_auto_verification(retry_db, monkeypatch, tmp_path):
    """Review repro: a real bug makes its check `failed`. Counting that as an invalid report
    paused auto-verification on the third fix-and-retest round and sent "검수 중지"."""
    maker, sent = retry_db
    service = BrowserTestService()
    service._REPORT_ROOT = tmp_path / "reports"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    monkeypatch.setattr("tempfile.mkdtemp", lambda **kwargs: str(run_dir))
    service._get_existing_bug_titles = AsyncMock(return_value=[])
    service._build_test_prompt = Mock(return_value="prompt")
    service._get_remote_head_commit = AsyncMock(return_value="a" * 40)
    service._build_diff_context = AsyncMock(return_value={"production_files": ["src/app/page.tsx"]})
    service._snapshot_table_ids = AsyncMock(return_value=None)
    service._create_bug_tickets = AsyncMock(return_value={"created": 1, "recurred": 0, "parked": 0, "suppressed": 0})
    service._finish_artifact_dir = Mock()
    service._cleanup_artifacts = Mock()
    for n in range(1, 6):
        checks = [{"id": i, "outcome": "passed", "page_url": "https://e.test", "actions": "a",
                   "expected": "e", "observed": "o"} for i in ("access", "layout", "console")]
        checks.append({"id": "interaction", "outcome": "failed", "page_url": "https://e.test",
                       "actions": "saved a memo", "expected": "saved", "observed": f"500 (round {n})"})
        service._run_browser_test_phase = AsyncMock(return_value=json.dumps({
            "schema_version": 1, "status": "completed", "checks": checks,
            "bugs": [{"title": f"Save fails (round {n})"}]}))
        await service._test_project(70, "p70", "https://example.test", "")
        service._run_browser_test_phase.assert_awaited_once()          # never paused
    assert service._create_bug_tickets.await_count == 5
    sent.assert_not_awaited()
    async with maker() as db:
        project = await db.get(Project, 70)
        assert project.browser_parse_failures == 0 and project.is_verified is False
