"""Tests for EvolutionPipeline: maintenance window, safe commit, advisory lock, pipeline flow."""
import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock, mock_open

import pytest
from zoneinfo import ZoneInfo

from app.services.evolution_pipeline import EvolutionPipeline, EvolutionResult, SAFE_COMMIT_FILE


class TestMaintenanceWindow:
    """Test _is_within_maintenance_window logic."""

    def _make_pipeline(self):
        return EvolutionPipeline()

    @patch("app.services.evolution_pipeline.evolution_guardian")
    @patch("app.services.evolution_pipeline.datetime", wraps=datetime)
    def test_window_disabled_returns_true(self, mock_dt, mock_guardian):
        """When maintenance window is not enabled, always returns True."""
        mock_guardian.load_constitution.return_value = {
            "maintenance_window": {"enabled": False}
        }
        pipeline = self._make_pipeline()
        assert pipeline._is_within_maintenance_window() is True

    @patch("app.services.evolution_pipeline.evolution_guardian")
    def test_window_missing_returns_true(self, mock_guardian):
        """When maintenance_window key is missing, returns True."""
        mock_guardian.load_constitution.return_value = {}
        pipeline = self._make_pipeline()
        assert pipeline._is_within_maintenance_window() is True

    @patch("app.services.evolution_pipeline.datetime")
    @patch("app.services.evolution_pipeline.evolution_guardian")
    def test_within_normal_window(self, mock_guardian, mock_datetime):
        """Hour within start_hour..end_hour returns True."""
        mock_guardian.load_constitution.return_value = {
            "maintenance_window": {
                "enabled": True,
                "timezone": "Asia/Seoul",
                "start_hour": 2,
                "end_hour": 5,
            }
        }
        fake_now = MagicMock()
        fake_now.hour = 3
        mock_datetime.now.return_value = fake_now
        mock_datetime.side_effect = lambda *a, **kw: datetime(*a, **kw)

        pipeline = self._make_pipeline()
        assert pipeline._is_within_maintenance_window() is True

    @patch("app.services.evolution_pipeline.datetime")
    @patch("app.services.evolution_pipeline.evolution_guardian")
    def test_outside_normal_window(self, mock_guardian, mock_datetime):
        """Hour outside start_hour..end_hour returns False."""
        mock_guardian.load_constitution.return_value = {
            "maintenance_window": {
                "enabled": True,
                "timezone": "Asia/Seoul",
                "start_hour": 2,
                "end_hour": 5,
            }
        }
        fake_now = MagicMock()
        fake_now.hour = 10
        mock_datetime.now.return_value = fake_now

        pipeline = self._make_pipeline()
        assert pipeline._is_within_maintenance_window() is False

    @patch("app.services.evolution_pipeline.datetime")
    @patch("app.services.evolution_pipeline.evolution_guardian")
    def test_wrap_midnight_inside(self, mock_guardian, mock_datetime):
        """Window wrapping midnight (23~5): hour=0 should be inside."""
        mock_guardian.load_constitution.return_value = {
            "maintenance_window": {
                "enabled": True,
                "timezone": "Asia/Seoul",
                "start_hour": 23,
                "end_hour": 5,
            }
        }
        fake_now = MagicMock()
        fake_now.hour = 0
        mock_datetime.now.return_value = fake_now

        pipeline = self._make_pipeline()
        assert pipeline._is_within_maintenance_window() is True

    @patch("app.services.evolution_pipeline.datetime")
    @patch("app.services.evolution_pipeline.evolution_guardian")
    def test_wrap_midnight_outside(self, mock_guardian, mock_datetime):
        """Window wrapping midnight (23~5): hour=12 should be outside."""
        mock_guardian.load_constitution.return_value = {
            "maintenance_window": {
                "enabled": True,
                "timezone": "Asia/Seoul",
                "start_hour": 23,
                "end_hour": 5,
            }
        }
        fake_now = MagicMock()
        fake_now.hour = 12
        mock_datetime.now.return_value = fake_now

        pipeline = self._make_pipeline()
        assert pipeline._is_within_maintenance_window() is False

    @patch("app.services.evolution_pipeline.datetime")
    @patch("app.services.evolution_pipeline.evolution_guardian")
    def test_invalid_timezone_falls_back(self, mock_guardian, mock_datetime):
        """Invalid timezone falls back to Asia/Seoul without error."""
        mock_guardian.load_constitution.return_value = {
            "maintenance_window": {
                "enabled": True,
                "timezone": "Invalid/TZ",
                "start_hour": 0,
                "end_hour": 24,
            }
        }
        fake_now = MagicMock()
        fake_now.hour = 10
        mock_datetime.now.return_value = fake_now

        pipeline = self._make_pipeline()
        # With start=0, end=24 the window covers all hours
        assert pipeline._is_within_maintenance_window() is True


class TestSafeCommit:
    """Test safe commit save/read/update."""

    @patch("app.services.evolution_pipeline.SAFE_COMMIT_FILE")
    @patch("app.services.evolution_pipeline.FACTORY_ROOT", "/fake/root")
    def test_save_safe_commit_success(self, mock_file):
        """_save_safe_commit writes HEAD hash to file."""
        mock_file.parent.mkdir = MagicMock()
        mock_file.write_text = MagicMock()

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0, stdout="abc123def\n", stderr=""
            )
            pipeline = EvolutionPipeline()
            pipeline._save_safe_commit()

        mock_file.write_text.assert_called_once_with("abc123def", encoding="utf-8")

    @patch("app.services.evolution_pipeline.SAFE_COMMIT_FILE")
    def test_save_safe_commit_git_fails(self, mock_file):
        """_save_safe_commit handles git failure gracefully."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=1, stdout="", stderr="error"
            )
            pipeline = EvolutionPipeline()
            pipeline._save_safe_commit()

        mock_file.write_text.assert_not_called()

    @patch("app.services.evolution_pipeline.SAFE_COMMIT_FILE")
    def test_save_safe_commit_exception(self, mock_file):
        """_save_safe_commit handles exceptions gracefully."""
        with patch("subprocess.run", side_effect=OSError("fail")):
            pipeline = EvolutionPipeline()
            pipeline._save_safe_commit()  # Should not raise

    @patch("app.services.evolution_pipeline.SAFE_COMMIT_FILE")
    def test_get_safe_commit_returns_hash(self, mock_file):
        """get_safe_commit reads from file when it exists."""
        mock_file.exists.return_value = True
        mock_file.read_text.return_value = "abc123def\n"

        result = EvolutionPipeline.get_safe_commit()
        assert result == "abc123def"

    @patch("app.services.evolution_pipeline.SAFE_COMMIT_FILE")
    def test_get_safe_commit_file_missing(self, mock_file):
        """get_safe_commit returns empty string when file does not exist."""
        mock_file.exists.return_value = False
        result = EvolutionPipeline.get_safe_commit()
        assert result == ""

    @patch("app.services.evolution_pipeline.SAFE_COMMIT_FILE")
    def test_get_safe_commit_read_error(self, mock_file):
        """get_safe_commit returns empty string on read error."""
        mock_file.exists.return_value = True
        mock_file.read_text.side_effect = IOError("read fail")
        result = EvolutionPipeline.get_safe_commit()
        assert result == ""

    @patch("app.services.evolution_pipeline.SAFE_COMMIT_FILE")
    def test_update_safe_commit_success(self, mock_file):
        """update_safe_commit writes current HEAD to file."""
        mock_file.write_text = MagicMock()
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0, stdout="newcommit456\n", stderr=""
            )
            EvolutionPipeline.update_safe_commit()

        mock_file.write_text.assert_called_once_with("newcommit456", encoding="utf-8")

    @patch("app.services.evolution_pipeline.SAFE_COMMIT_FILE")
    def test_update_safe_commit_failure(self, mock_file):
        """update_safe_commit handles failure gracefully."""
        with patch("subprocess.run", side_effect=Exception("fail")):
            EvolutionPipeline.update_safe_commit()  # Should not raise


class _FakeConn:
    """One pooled connection: records what ran on it and how it was let go."""

    def __init__(self, log, name, lock_result=1, fail_on=None):
        self.log, self.name, self.lock_result, self.fail_on = log, name, lock_result, fail_on

    async def execute(self, stmt):
        sql = str(stmt)
        self.log.append((self.name, sql))
        if self.fail_on and self.fail_on in sql:
            raise Exception("DB error")
        result = MagicMock()
        result.scalar.return_value = self.lock_result if "GET_LOCK" in sql else 1
        return result

    async def invalidate(self):
        self.log.append((self.name, "INVALIDATE"))

    async def close(self):
        self.log.append((self.name, "CLOSE"))


def _engine(*conns):
    engine = MagicMock()
    engine.connect = AsyncMock(side_effect=list(conns))
    return engine


class TestAdvisoryLock:
    """GET_LOCK is connection-scoped: it must be released on the connection that took it."""

    @pytest.mark.asyncio
    async def test_release_runs_on_the_connection_that_holds_the_lock(self):
        """**The leak.** Acquire and release used two pooled sessions, so RELEASE_LOCK ran on a
        different connection and the lock stayed on an idle pooled one."""
        log = []
        engine = _engine(_FakeConn(log, "a"), _FakeConn(log, "b"))
        pipeline = EvolutionPipeline()
        with patch("app.services.evolution_pipeline.engine", engine):
            assert await pipeline._acquire_evolution_lock() is True
            assert log == [("a", "SELECT GET_LOCK('evolution_pipeline', 0)")]   # held open
            await pipeline._release_evolution_lock()
        assert log[1:] == [("a", "SELECT RELEASE_LOCK('evolution_pipeline')"), ("a", "CLOSE")]
        assert engine.connect.await_count == 1
        await pipeline._release_evolution_lock()                     # idempotent
        assert len(log) == 3

    @pytest.mark.asyncio
    async def test_acquire_lock_already_held(self):
        """Not granted → False, and the connection goes straight back."""
        log = []
        with patch("app.services.evolution_pipeline.engine", _engine(_FakeConn(log, "a", lock_result=0))):
            pipeline = EvolutionPipeline()
            assert await pipeline._acquire_evolution_lock() is False
        assert log[-1] == ("a", "CLOSE") and ("a", "INVALIDATE") not in log
        assert pipeline._lock_conn is None

    @pytest.mark.asyncio
    async def test_acquire_lock_no_connection(self):
        engine = MagicMock()
        engine.connect = AsyncMock(side_effect=Exception("DB error"))
        with patch("app.services.evolution_pipeline.engine", engine):
            assert await EvolutionPipeline()._acquire_evolution_lock() is False

    @pytest.mark.asyncio
    async def test_a_failed_get_lock_never_pools_the_connection(self):
        """The lock may have been granted before the error — the connection is dropped."""
        log = []
        with patch("app.services.evolution_pipeline.engine",
                   _engine(_FakeConn(log, "a", fail_on="GET_LOCK"))):
            assert await EvolutionPipeline()._acquire_evolution_lock() is False
        assert log[-2:] == [("a", "INVALIDATE"), ("a", "CLOSE")]

    @pytest.mark.asyncio
    async def test_a_failed_release_drops_the_connection(self):
        """A connection that may still hold the lock must not go back to the pool."""
        log = []
        with patch("app.services.evolution_pipeline.engine",
                   _engine(_FakeConn(log, "a", fail_on="RELEASE_LOCK"))):
            pipeline = EvolutionPipeline()
            assert await pipeline._acquire_evolution_lock() is True
            await pipeline._release_evolution_lock()                 # must not raise
        assert log[-2:] == [("a", "INVALIDATE"), ("a", "CLOSE")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stage", ["GET_LOCK", "RELEASE_LOCK"])
    async def test_cancellation_mid_lock_call_drops_the_connection(self, stage):
        """Cancelled while awaiting GET_LOCK/RELEASE_LOCK: the connection may hold the lock, so it
        is invalidated (not left to GC), and the cancellation still propagates."""
        log = []
        conn = _FakeConn(log, "a")
        real_execute = conn.execute

        async def execute(stmt):
            if stage in str(stmt):
                log.append(("a", stage))
                raise asyncio.CancelledError()
            return await real_execute(stmt)
        conn.execute = execute
        pipeline = EvolutionPipeline()
        with patch("app.services.evolution_pipeline.engine", _engine(conn)):
            with pytest.raises(asyncio.CancelledError):
                await pipeline._acquire_evolution_lock()
                await pipeline._release_evolution_lock()
        assert log[-2:] == [("a", "INVALIDATE"), ("a", "CLOSE")]


class TestPipelineFlow:
    """Test run() and _run_pipeline orchestration."""

    @pytest.mark.asyncio
    async def test_run_skips_when_lock_not_acquired(self):
        """run() returns failure when advisory lock cannot be acquired."""
        pipeline = EvolutionPipeline()
        pipeline._acquire_evolution_lock = AsyncMock(return_value=False)
        pipeline._release_evolution_lock = AsyncMock()

        result = await pipeline.run(1, "title", "desc", "/work", "abc123")

        assert result.success is False
        assert "already running" in result.failure_reason
        pipeline._release_evolution_lock.assert_not_called()

    @pytest.mark.asyncio
    async def test_run_releases_lock_after_pipeline(self):
        """run() always releases lock after pipeline completes."""
        pipeline = EvolutionPipeline()
        pipeline._acquire_evolution_lock = AsyncMock(return_value=True)
        pipeline._release_evolution_lock = AsyncMock()
        pipeline._run_pipeline = AsyncMock(return_value=EvolutionResult(success=True))

        result = await pipeline.run(1, "title", "desc", "/work", "abc123")

        assert result.success is True
        pipeline._release_evolution_lock.assert_called_once()

    @pytest.mark.asyncio
    async def test_run_releases_lock_on_pipeline_exception(self):
        """run() releases lock even if pipeline raises exception."""
        pipeline = EvolutionPipeline()
        pipeline._acquire_evolution_lock = AsyncMock(return_value=True)
        pipeline._release_evolution_lock = AsyncMock()
        pipeline._run_pipeline = AsyncMock(side_effect=RuntimeError("boom"))

        with pytest.raises(RuntimeError):
            await pipeline.run(1, "title", "desc", "/work", "abc123")

        pipeline._release_evolution_lock.assert_called_once()

    @pytest.mark.asyncio
    @patch("app.services.evolution_pipeline.evolution_guardian")
    async def test_pipeline_deferred_outside_maintenance_window(self, mock_guardian):
        """Pipeline defers when deploy_mode is not dry_run and outside window."""
        mock_guardian.load_constitution.return_value = {
            "deployment_mode": {"mode": "auto"},
            "maintenance_window": {
                "enabled": True,
                "timezone": "Asia/Seoul",
                "start_hour": 2,
                "end_hour": 5,
            },
        }

        pipeline = EvolutionPipeline()
        pipeline._is_within_maintenance_window = MagicMock(return_value=False)

        result = await pipeline._run_pipeline(1, "title", "/work", "abc123", EvolutionResult())

        assert result.success is False
        assert "Outside maintenance window" in result.failure_reason

    @pytest.mark.asyncio
    @patch("app.services.evolution_pipeline.evolution_guardian")
    async def test_pipeline_dry_run_skips_maintenance_check(self, mock_guardian):
        """In dry_run mode, maintenance window is not checked."""
        mock_guardian.load_constitution.return_value = {
            "deployment_mode": {"mode": "dry_run"},
        }
        mock_guardian.check_error_budget.return_value = (True, "OK")
        mock_guardian.validate_diff = AsyncMock(return_value=(True, []))
        mock_guardian._get_diff_stats = AsyncMock(return_value=(["file.py"], 10, 5))
        mock_guardian.record_evolution = MagicMock()

        pipeline = EvolutionPipeline()
        pipeline._save_safe_commit = MagicMock()
        pipeline._run_tests = AsyncMock(return_value=(True, "ok"))

        result = await pipeline._run_pipeline(1, "title", "/work", "abc123", EvolutionResult())

        assert result.success is True
        assert "DRY RUN" in result.failure_reason

    @pytest.mark.asyncio
    @patch("app.services.evolution_pipeline.evolution_guardian")
    async def test_pipeline_error_budget_exceeded(self, mock_guardian):
        """Pipeline stops when error budget is exceeded."""
        mock_guardian.load_constitution.return_value = {
            "deployment_mode": {"mode": "dry_run"},
        }
        mock_guardian.check_error_budget.return_value = (False, "Budget exceeded")

        pipeline = EvolutionPipeline()

        result = await pipeline._run_pipeline(1, "title", "/work", "abc123", EvolutionResult())

        assert result.success is False
        assert "Error budget exceeded" in result.failure_reason

    @pytest.mark.asyncio
    @patch("app.services.evolution_pipeline.evolution_guardian")
    async def test_pipeline_constitution_violation_records_pattern(self, mock_guardian):
        """Failed constitution validation records failed pattern."""
        mock_guardian.load_constitution.return_value = {
            "deployment_mode": {"mode": "dry_run"},
        }
        mock_guardian.check_error_budget.return_value = (True, "OK")
        mock_guardian.validate_diff = AsyncMock(
            return_value=(False, ["IMMUTABLE: secret.py"])
        )
        mock_guardian.record_failed_pattern = MagicMock()

        pipeline = EvolutionPipeline()
        pipeline._save_safe_commit = MagicMock()

        result = await pipeline._run_pipeline(1, "title", "/work", "abc123", EvolutionResult())

        assert result.success is False
        assert result.constitution_valid is False
        mock_guardian.record_failed_pattern.assert_called_once()

    @pytest.mark.asyncio
    @patch("app.services.evolution_pipeline.evolution_guardian")
    async def test_pipeline_test_failure_records_pattern(self, mock_guardian):
        """Failed tests record failed pattern."""
        mock_guardian.load_constitution.return_value = {
            "deployment_mode": {"mode": "dry_run"},
        }
        mock_guardian.check_error_budget.return_value = (True, "OK")
        mock_guardian.validate_diff = AsyncMock(return_value=(True, []))
        mock_guardian.record_failed_pattern = MagicMock()

        pipeline = EvolutionPipeline()
        pipeline._save_safe_commit = MagicMock()
        pipeline._run_tests = AsyncMock(return_value=(False, "FAILED test_foo"))

        result = await pipeline._run_pipeline(1, "title", "/work", "abc123", EvolutionResult())

        assert result.success is False
        assert result.tests_passed is False
        mock_guardian.record_failed_pattern.assert_called_once()

    @pytest.mark.asyncio
    @patch("app.services.evolution_pipeline.evolution_guardian")
    async def test_pipeline_auto_mode_pull_and_restart(self, mock_guardian):
        """auto mode pulls latest and restarts server."""
        mock_guardian.load_constitution.return_value = {
            "deployment_mode": {"mode": "auto"},
        }
        mock_guardian.check_error_budget.return_value = (True, "OK")
        mock_guardian.validate_diff = AsyncMock(return_value=(True, []))
        mock_guardian._get_diff_stats = AsyncMock(return_value=(["file.py"], 10, 5))
        mock_guardian.record_evolution = MagicMock()

        pipeline = EvolutionPipeline()
        pipeline._save_safe_commit = MagicMock()
        pipeline._run_tests = AsyncMock(return_value=(True, "ok"))
        pipeline._wait_for_processing_tickets = AsyncMock()
        pipeline._pull_and_restart = AsyncMock(return_value=True)

        result = await pipeline._run_pipeline(1, "title", "/work", "abc123", EvolutionResult())

        assert result.success is True
        assert result.restarted is True
        assert result.canary_started is True
        pipeline._pull_and_restart.assert_called_once()


class TestEvolutionResult:
    """Test EvolutionResult dataclass defaults."""

    def test_default_values(self):
        """EvolutionResult has sensible defaults."""
        result = EvolutionResult()
        assert result.success is False
        assert result.constitution_valid is False
        assert result.constitution_violations == []
        assert result.tests_passed is False
        assert result.test_output == ""
        assert result.restarted is False
        assert result.health_ok is False
        assert result.canary_started is False
        assert result.failure_reason is None
