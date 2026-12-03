"""Tests for MAB (Multi-Armed Bandit) strategy selection and tracking.

Patching note:
  app/services/__init__.py does ``from .claude_service import claude_service``,
  which binds the *singleton instance* as the ``claude_service`` attribute of
  the ``app.services`` package.  Because of this, Python resolves

      import app.services.claude_service as x   →  x is the singleton, NOT the module

  We use ``importlib.import_module`` (which returns ``sys.modules[...]``) to
  obtain the actual module object, then patch.object on that module.
"""

import importlib
import pytest
from unittest.mock import MagicMock, patch

# Must use importlib to get the MODULE, not the re-exported singleton
cs_module = importlib.import_module("app.services.claude_service")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_memory(stats: dict) -> dict:
    return {"strategy_stats": stats, "failed_patterns": [], "evolution_history": []}


# ---------------------------------------------------------------------------
# Tests for _load_strategy_stats
# ---------------------------------------------------------------------------

class TestLoadStrategyStats:
    def test_returns_stats_from_memory(self):
        stats = {"tdd_warrior": {"success": 3, "fail": 1, "total": 4}}
        mock_guardian = MagicMock()
        mock_guardian.load_memory.return_value = _make_memory(stats)

        with patch.object(cs_module, "evolution_guardian", mock_guardian):
            result = cs_module._load_strategy_stats()

        assert result == stats

    def test_returns_empty_dict_on_exception(self):
        mock_guardian = MagicMock()
        mock_guardian.load_memory.side_effect = RuntimeError("io error")

        with patch.object(cs_module, "evolution_guardian", mock_guardian):
            result = cs_module._load_strategy_stats()

        assert result == {}

    def test_returns_empty_dict_when_key_missing(self):
        mock_guardian = MagicMock()
        mock_guardian.load_memory.return_value = {"failed_patterns": []}

        with patch.object(cs_module, "evolution_guardian", mock_guardian):
            result = cs_module._load_strategy_stats()

        assert result == {}


# ---------------------------------------------------------------------------
# Results go to the strategy_results table (2026-10-28) — one INSERT each, so concurrent
# results cannot overwrite each other the way the JSON read → add → write did.
# ---------------------------------------------------------------------------

import asyncio  # noqa: E402

import pytest_asyncio  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.models.strategy_result import StrategyResult  # noqa: E402


@pytest_asyncio.fixture
async def sm():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        await conn.run_sync(StrategyResult.__table__.create)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _no_legacy():
    g = MagicMock()
    g.load_memory.return_value = _make_memory({})
    return g


class TestStrategyResultsTable:
    @pytest.mark.asyncio
    async def test_records_success_and_failure(self, sm):
        with patch.object(cs_module, "evolution_guardian", _no_legacy()):
            await cs_module.record_strategy_result("tdd_warrior", True, ticket_id=1, category="bug", sessionmaker=sm)
            await cs_module.record_strategy_result("tdd_warrior", False, ticket_id=2, category="bug", sessionmaker=sm)
            await cs_module.record_strategy_result("detective", False, sessionmaker=sm)
            stats = await cs_module.load_strategy_stats(sessionmaker=sm)
        assert stats["tdd_warrior"] == {"success": 1, "fail": 1, "total": 2}
        assert stats["detective"] == {"success": 0, "fail": 1, "total": 1}

    @pytest.mark.asyncio
    async def test_legacy_totals_are_kept_as_baseline(self, sm):
        legacy = MagicMock()
        legacy.load_memory.return_value = _make_memory({"tdd_warrior": {"success": 4, "fail": 1, "total": 5}})
        with patch.object(cs_module, "evolution_guardian", legacy):
            await cs_module.record_strategy_result("tdd_warrior", False, sessionmaker=sm)
            stats = await cs_module.load_strategy_stats(sessionmaker=sm)
        assert stats["tdd_warrior"] == {"success": 4, "fail": 2, "total": 6}
        legacy.save_memory.assert_not_called()            # the JSON file is no longer written

    @pytest.mark.asyncio
    async def test_concurrent_results_are_all_kept(self, sm):
        # the JSON store lost counts when results landed together; INSERTs cannot
        with patch.object(cs_module, "evolution_guardian", _no_legacy()):
            await asyncio.gather(*(cs_module.record_strategy_result("architect", i % 2 == 0, ticket_id=i,
                                                                    sessionmaker=sm) for i in range(20)))
            stats = await cs_module.load_strategy_stats(sessionmaker=sm)
        assert stats["architect"] == {"success": 10, "fail": 10, "total": 20}

    @pytest.mark.asyncio
    async def test_db_failure_never_raises_and_falls_back_to_legacy(self):
        def broken():
            raise RuntimeError("db down")
        legacy = MagicMock()
        legacy.load_memory.return_value = _make_memory({"minimalist": {"success": 8, "fail": 0, "total": 8}})
        with patch.object(cs_module, "evolution_guardian", legacy):
            await cs_module.record_strategy_result("architect", True, sessionmaker=broken)   # must not raise
            stats = await cs_module.load_strategy_stats(sessionmaker=broken)
        assert stats == {"minimalist": {"success": 8, "fail": 0, "total": 8}}

    def test_select_strategy_uses_passed_stats(self):
        # tdd_warrior below threshold in the passed (DB) stats → fallback to detective
        stats = {"tdd_warrior": {"success": 1, "fail": 9, "total": 10}}
        with patch.object(cs_module, "evolution_guardian", _no_legacy()):
            got = [cs_module.ClaudeService.select_strategy("bug", f"login fails {i}", "", stats=stats)
                   for i in range(30)]
        assert "detective" in got and got.count("tdd_warrior") <= 6   # only epsilon exploration may pick it


# ---------------------------------------------------------------------------
# Tests for select_strategy (keyword routing + MAB)
# ---------------------------------------------------------------------------

class TestSelectStrategy:
    """select_strategy must remain a @staticmethod callable as ClaudeService.select_strategy(...)"""

    def test_is_callable_on_class(self):
        """Verify callable on the class without an instance — regression guard against non-static."""
        mock_guardian = MagicMock()
        mock_guardian.load_memory.return_value = _make_memory({})
        with patch.object(cs_module, "evolution_guardian", mock_guardian):
            result = cs_module.ClaudeService.select_strategy("bug", "NullPointerException crash", "")
        assert isinstance(result, str)

    # ── Keyword routing ────────────────────────────────────────────────────

    def test_bug_intermittent_returns_detective(self):
        mock_guardian = MagicMock()
        mock_guardian.load_memory.return_value = _make_memory({})
        with patch.object(cs_module, "evolution_guardian", mock_guardian):
            # "간헐적" is a detective keyword; hash%1000=797 so epsilon does not fire
            strategy = cs_module.ClaudeService.select_strategy(
                "bug", "간헐적 오류 발생", "crashes at irregular intervals"
            )
        assert strategy == "detective"

    def test_bug_hotfix_returns_minimalist(self):
        mock_guardian = MagicMock()
        mock_guardian.load_memory.return_value = _make_memory({})
        with patch.object(cs_module, "evolution_guardian", mock_guardian):
            # "hotfix" is a minimalist keyword; hash%1000=534 so epsilon does not fire
            strategy = cs_module.ClaudeService.select_strategy(
                "bug", "긴급 hotfix 배포 필요", "fix typo in config file"
            )
        assert strategy == "minimalist"

    def test_bug_default_returns_tdd_warrior(self):
        mock_guardian = MagicMock()
        mock_guardian.load_memory.return_value = _make_memory({})
        with patch.object(cs_module, "evolution_guardian", mock_guardian):
            # No detective/minimalist keywords; hash%1000=813 so epsilon does not fire
            strategy = cs_module.ClaudeService.select_strategy(
                "bug", "Button click not responding", "No response when clicked"
            )
        assert strategy == "tdd_warrior"

    def test_spec_small_change_returns_minimalist(self):
        mock_guardian = MagicMock()
        mock_guardian.load_memory.return_value = _make_memory({})
        with patch.object(cs_module, "evolution_guardian", mock_guardian):
            # "add button" is a minimalist keyword; hash%1000=999 so epsilon does not fire
            strategy = cs_module.ClaudeService.select_strategy(
                "spec", "Add color picker button", "add button to the toolbar"
            )
        assert strategy == "minimalist"

    def test_spec_default_returns_architect(self):
        mock_guardian = MagicMock()
        mock_guardian.load_memory.return_value = _make_memory({})
        with patch.object(cs_module, "evolution_guardian", mock_guardian):
            # No minimalist keywords; hash%1000=401 so epsilon does not fire
            strategy = cs_module.ClaudeService.select_strategy(
                "spec", "New authentication flow", "Redesign the login and signup process"
            )
        assert strategy == "architect"

    # ── MAB fallback chain ─────────────────────────────────────────────────

    def test_mab_switches_strategy_when_below_threshold(self):
        """tdd_warrior with 4/10 success (40%) should fall back to detective."""
        stats = {"tdd_warrior": {"success": 4, "fail": 6, "total": 10}}
        mock_guardian = MagicMock()
        mock_guardian.load_memory.return_value = _make_memory(stats)

        with patch.object(cs_module, "evolution_guardian", mock_guardian):
            strategy = cs_module.ClaudeService.select_strategy(
                "bug", "Button click not responding", "No response when clicked"
            )
        assert strategy == "detective"

    def test_mab_keeps_strategy_when_above_threshold(self):
        """tdd_warrior with 8/10 success (80%) stays as is."""
        stats = {"tdd_warrior": {"success": 8, "fail": 2, "total": 10}}
        mock_guardian = MagicMock()
        mock_guardian.load_memory.return_value = _make_memory(stats)

        with patch.object(cs_module, "evolution_guardian", mock_guardian):
            strategy = cs_module.ClaudeService.select_strategy(
                "bug", "Button click not responding", "No response when clicked"
            )
        assert strategy == "tdd_warrior"

    def test_mab_does_not_switch_with_fewer_than_min_samples(self):
        """Under 5 samples, MAB must not trigger the fallback chain."""
        stats = {"tdd_warrior": {"success": 1, "fail": 3, "total": 4}}
        mock_guardian = MagicMock()
        mock_guardian.load_memory.return_value = _make_memory(stats)

        with patch.object(cs_module, "evolution_guardian", mock_guardian):
            strategy = cs_module.ClaudeService.select_strategy(
                "bug", "Button click not responding", "No response when clicked"
            )
        assert strategy == "tdd_warrior"

    def test_minimalist_is_never_dropped(self):
        """minimalist is the last resort; even at 0% success rate it stays."""
        stats = {
            "tdd_warrior": {"success": 0, "fail": 10, "total": 10},
            "detective":   {"success": 0, "fail": 10, "total": 10},
            "architect":   {"success": 0, "fail": 10, "total": 10},
            "minimalist":  {"success": 0, "fail": 10, "total": 10},
        }
        mock_guardian = MagicMock()
        mock_guardian.load_memory.return_value = _make_memory(stats)

        with patch.object(cs_module, "evolution_guardian", mock_guardian):
            strategy = cs_module.ClaudeService.select_strategy(
                "bug", "Button click not responding", "No response when clicked"
            )
        assert strategy == "minimalist"

    def test_chain_skips_multiple_underperforming_strategies(self):
        """If tdd_warrior AND detective both below threshold, should reach architect."""
        stats = {
            "tdd_warrior": {"success": 2, "fail": 8, "total": 10},
            "detective":   {"success": 2, "fail": 8, "total": 10},
            "architect":   {"success": 9, "fail": 1, "total": 10},
        }
        mock_guardian = MagicMock()
        mock_guardian.load_memory.return_value = _make_memory(stats)

        with patch.object(cs_module, "evolution_guardian", mock_guardian):
            strategy = cs_module.ClaudeService.select_strategy(
                "bug", "Button click not responding", "No response when clicked"
            )
        assert strategy == "architect"

    # ── Epsilon-greedy determinism ─────────────────────────────────────────

    def test_epsilon_is_deterministic_for_same_inputs(self):
        """Two calls with identical inputs must always return the same strategy."""
        mock_guardian = MagicMock()
        mock_guardian.load_memory.return_value = _make_memory({})

        with patch.object(cs_module, "evolution_guardian", mock_guardian):
            r1 = cs_module.ClaudeService.select_strategy(
                "spec", "Build new dashboard", "complex multi-page"
            )
            r2 = cs_module.ClaudeService.select_strategy(
                "spec", "Build new dashboard", "complex multi-page"
            )
        assert r1 == r2

    def test_epsilon_returns_valid_strategy(self):
        """Whatever epsilon picks must be one of the STRATEGY_CHAIN entries."""
        mock_guardian = MagicMock()
        mock_guardian.load_memory.return_value = _make_memory({})

        with patch.object(cs_module, "evolution_guardian", mock_guardian):
            for i in range(100):
                result = cs_module.ClaudeService.select_strategy(
                    "spec", f"ticket title {i}", f"description {i}"
                )
                assert result in cs_module.STRATEGY_CHAIN, f"Unexpected strategy: {result}"
