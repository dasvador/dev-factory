"""Tests for Failure Root Cause Analysis (RCA) Service."""

import json
import pytest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch, mock_open

from app.models.ticket import TicketCategory, TicketStatus
import sys
import app.services.claude_service  # ensure module is loaded
claude_service_module = sys.modules['app.services.claude_service']
from app.services.failure_rca_service import (
    FailureRCAService,
    PROJECT_ISSUE,
    FACTORY_ISSUE,
    ENVIRONMENT_ISSUE,
    UNKNOWN,
    RCA_TAG_PATTERN,
    MAX_DAILY_RCA_TICKETS,
    COOLDOWN_MINUTES,
)


def _make_ticket(**kwargs):
    """Create a mock Ticket with default values."""
    defaults = {
        "id": 1,
        "title": "Fix login bug",
        "description": "Login fails on mobile",
        "project_id": 10,
        "category": MagicMock(value="bug"),
        "status": MagicMock(value="failed"),
        "failure_reason": "Some error occurred",
        "solution": None,
        "retry_count": 3,
    }
    defaults.update(kwargs)
    ticket = MagicMock()
    for k, v in defaults.items():
        setattr(ticket, k, v)
    return ticket


class TestRuleBasedClassification:
    """Test classify_rule_based for all failure patterns."""

    def setup_method(self):
        self.service = FailureRCAService()
        # Disable cross-project check for isolated rule testing
        self.service._check_cross_project_pattern = MagicMock(return_value=None)

    # --- environment_issue ---

    def test_timeout_classified_as_environment(self):
        """Timeout errors are environment issues."""
        assert self.service.classify_rule_based("AI execution timeout after 1800s") == ENVIRONMENT_ISSUE

    def test_empty_response_classified_as_environment(self):
        """Empty/blank response from AI is environment issue."""
        assert self.service.classify_rule_based("Empty response from AI, blank response detected") == ENVIRONMENT_ISSUE

    def test_git_clone_failure_classified_as_environment(self):
        """Git clone failure is environment issue."""
        assert self.service.classify_rule_based("Git clone failed: repository not accessible") == ENVIRONMENT_ISSUE

    def test_rate_limit_classified_as_environment(self):
        """Rate limit / 429 is environment issue."""
        assert self.service.classify_rule_based("API rate limit exceeded (429)") == ENVIRONMENT_ISSUE

    def test_cli_not_found_classified_as_environment(self):
        """CLI not found is environment issue."""
        assert self.service.classify_rule_based("claude CLI not found in PATH") == ENVIRONMENT_ISSUE

    def test_push_failed_classified_as_environment(self):
        """Push failure is environment issue."""
        assert self.service.classify_rule_based("Failed to push changes to remote") == ENVIRONMENT_ISSUE

    def test_merge_conflict_classified_as_environment(self):
        """Merge conflict is environment issue."""
        assert self.service.classify_rule_based("merge conflict detected during push") == ENVIRONMENT_ISSUE

    def test_network_error_classified_as_environment(self):
        """Network/connection errors are environment issues."""
        assert self.service.classify_rule_based("connection refused by remote host") == ENVIRONMENT_ISSUE

    # --- factory_issue ---

    def test_safety_check_classified_as_factory(self):
        """Safety check failure is factory issue."""
        assert self.service.classify_rule_based("Safety check failed: repo mismatch") == FACTORY_ISSUE

    def test_configuration_error_classified_as_factory(self):
        """Configuration error is factory issue."""
        assert self.service.classify_rule_based("Configuration error: No project assigned") == FACTORY_ISSUE

    def test_system_error_classified_as_factory(self):
        """System error / unexpected exception is factory issue."""
        assert self.service.classify_rule_based("System error in ticket executor") == FACTORY_ISSUE

    def test_no_project_classified_as_factory(self):
        """No project assigned is factory issue."""
        assert self.service.classify_rule_based("No project assigned to the ticket") == FACTORY_ISSUE

    # --- project_issue ---

    def test_bug_loop_classified_as_project(self):
        """Bug loop is project issue."""
        assert self.service.classify_rule_based("bug loop detected: same bug repeated 5 times") == PROJECT_ISSUE

    def test_build_failure_classified_as_project(self):
        """Build failure is project issue."""
        assert self.service.classify_rule_based("build failed with compile error") == PROJECT_ISSUE

    def test_test_failure_classified_as_project(self):
        """Test failure is project issue."""
        assert self.service.classify_rule_based("test failed: 3 assertion errors") == PROJECT_ISSUE

    def test_nothing_to_commit_classified_as_project(self):
        """No changes to commit is project issue."""
        assert self.service.classify_rule_based("nothing to commit, working tree clean") == PROJECT_ISSUE

    # --- ambiguous / None ---

    def test_unknown_error_returns_none(self):
        """Unrecognized error returns None for AI fallback."""
        assert self.service.classify_rule_based("Something weird happened") is None

    def test_empty_failure_reason_returns_none(self):
        """Empty failure_reason returns None."""
        assert self.service.classify_rule_based("") is None

    def test_none_failure_reason_returns_none(self):
        """None failure_reason returns None."""
        assert self.service.classify_rule_based(None) is None

    # --- max retry wrapper ---

    def test_max_retry_unwraps_underlying_reason(self):
        """Max retry message is unwrapped to classify the underlying cause."""
        reason = "Max retry count exceeded: timeout error occurred 3 consecutive times."
        assert self.service.classify_rule_based(reason) == ENVIRONMENT_ISSUE

    def test_max_retry_with_conflict(self):
        """Max retry with conflict underlying reason."""
        reason = "Max retry count exceeded: merge conflict error occurred 3 consecutive times."
        assert self.service.classify_rule_based(reason) == ENVIRONMENT_ISSUE


class TestCrossProjectPatternDetection:
    """Test that same errors across different projects => factory_issue."""

    def setup_method(self):
        self.service = FailureRCAService()

    def test_same_error_three_projects_classified_as_factory(self):
        """Same error across 3+ different projects is factory_issue."""
        now = datetime.now()
        rca_history = [
            {"ticket_id": i, "project_id": i * 10, "simplified_error": "Some error N",
             "timestamp": (now - timedelta(hours=1)).isoformat()}
            for i in range(1, 4)  # 3 different project_ids: 10, 20, 30
        ]
        mock_memory = {"rca_history": rca_history}

        with patch("app.services.evolution_guardian.evolution_guardian") as mock_guardian:
            mock_guardian.load_memory.return_value = mock_memory
            # The service simplifies to same pattern
            self.service._simplify_error_pattern = MagicMock(return_value="Some error N")
            result = self.service._check_cross_project_pattern("Some error 123")
            assert result == FACTORY_ISSUE

    def test_same_error_same_project_not_factory(self):
        """Same error from same project is NOT cross-project pattern."""
        now = datetime.now()
        rca_history = [
            {"ticket_id": i, "project_id": 10, "simplified_error": "Some error N",
             "timestamp": (now - timedelta(hours=1)).isoformat()}
            for i in range(1, 5)
        ]
        mock_memory = {"rca_history": rca_history}

        with patch("app.services.evolution_guardian.evolution_guardian") as mock_guardian:
            mock_guardian.load_memory.return_value = mock_memory
            self.service._simplify_error_pattern = MagicMock(return_value="Some error N")
            result = self.service._check_cross_project_pattern("Some error 123")
            assert result is None

    def test_fewer_than_threshold_returns_none(self):
        """Fewer than 3 projects returns None."""
        now = datetime.now()
        rca_history = [
            {"ticket_id": 1, "project_id": 10, "simplified_error": "Some error N",
             "timestamp": (now - timedelta(hours=1)).isoformat()},
            {"ticket_id": 2, "project_id": 20, "simplified_error": "Some error N",
             "timestamp": (now - timedelta(hours=1)).isoformat()},
        ]
        mock_memory = {"rca_history": rca_history}

        with patch("app.services.evolution_guardian.evolution_guardian") as mock_guardian:
            mock_guardian.load_memory.return_value = mock_memory
            self.service._simplify_error_pattern = MagicMock(return_value="Some error N")
            result = self.service._check_cross_project_pattern("Some error 123")
            assert result is None

    def test_old_entries_excluded(self):
        """Entries older than 24h are not counted."""
        old_time = (datetime.now() - timedelta(hours=25)).isoformat()
        rca_history = [
            {"ticket_id": i, "project_id": i * 10, "simplified_error": "Some error N",
             "timestamp": old_time}
            for i in range(1, 5)
        ]
        mock_memory = {"rca_history": rca_history}

        with patch("app.services.evolution_guardian.evolution_guardian") as mock_guardian:
            mock_guardian.load_memory.return_value = mock_memory
            self.service._simplify_error_pattern = MagicMock(return_value="Some error N")
            result = self.service._check_cross_project_pattern("Some error 123")
            assert result is None


def _pty_phase_result(status="success"):
    """Minimal phase-result stand-in for ``_run_json_phase_via_pty``."""
    from types import SimpleNamespace
    return SimpleNamespace(session_id="test-session", status=status)


class TestAIClassification:
    """Test AI fallback classification."""

    def setup_method(self):
        self.service = FailureRCAService()

    @pytest.mark.asyncio
    async def test_ai_classification_success(self):
        """AI returns valid classification."""
        ticket = _make_ticket(failure_reason="Weird error nobody understands")

        # classify_ai_based now runs through _run_json_phase_via_pty, which returns
        # (parsed_dict, phase_result).
        with patch.object(claude_service_module, 'claude_service') as mock_claude:
            mock_claude._run_json_phase_via_pty = AsyncMock(return_value=(
                {
                    "classification": "factory_issue",
                    "reasoning": "Bad guide",
                    "suggested_fix": "Fix guide",
                },
                _pty_phase_result(),
            ))

            result = await self.service.classify_ai_based(ticket)
            assert result["classification"] == FACTORY_ISSUE
            assert result["reasoning"] == "Bad guide"
            assert result["suggested_fix"] == "Fix guide"

    @pytest.mark.asyncio
    async def test_ai_classification_empty_response(self):
        """Empty AI response returns unknown."""
        ticket = _make_ticket()

        with patch.object(claude_service_module, 'claude_service') as mock_claude:
            mock_claude._run_json_phase_via_pty = AsyncMock(
                return_value=({}, _pty_phase_result(status="failed")))

            result = await self.service.classify_ai_based(ticket)
            assert result["classification"] == UNKNOWN

    @pytest.mark.asyncio
    async def test_ai_classification_parse_failure(self):
        """Unparseable AI response (no classification key) returns unknown."""
        ticket = _make_ticket()

        with patch.object(claude_service_module, 'claude_service') as mock_claude:
            mock_claude._run_json_phase_via_pty = AsyncMock(
                return_value=({"reasoning": "garbage"}, _pty_phase_result()))

            result = await self.service.classify_ai_based(ticket)
            assert result["classification"] == UNKNOWN

    @pytest.mark.asyncio
    async def test_ai_classification_exception(self):
        """Exception during AI call returns unknown."""
        ticket = _make_ticket()

        with patch.object(claude_service_module, 'claude_service') as mock_claude:
            mock_claude._run_json_phase_via_pty = AsyncMock(side_effect=Exception("Connection error"))

            result = await self.service.classify_ai_based(ticket)
            assert result["classification"] == UNKNOWN

    @pytest.mark.asyncio
    async def test_ai_invalid_classification_normalized(self):
        """Invalid classification string normalized to unknown."""
        ticket = _make_ticket()

        with patch.object(claude_service_module, 'claude_service') as mock_claude:
            mock_claude._run_json_phase_via_pty = AsyncMock(
                return_value=({"classification": "banana"}, _pty_phase_result()))

            result = await self.service.classify_ai_based(ticket)
            assert result["classification"] == UNKNOWN


class TestEvolutionTicketCreation:
    """Test auto-creation of evolution tickets for factory issues."""

    @pytest.fixture(autouse=True)
    def _factory_project(self, monkeypatch):
        # without it every "skips when …" test would pass for the wrong reason (no factory project)
        monkeypatch.setenv("FACTORY_PROJECT_ID", "5")

    def setup_method(self):
        self.service = FailureRCAService()

    @pytest.mark.asyncio
    async def test_creates_ticket_for_factory_issue(self):
        """Creates evolution ticket with correct fields."""
        ticket = _make_ticket(failure_reason="Safety check failed")
        detail = {"reasoning": "Bad config", "suggested_fix": "Fix safety check logic"}

        mock_session = AsyncMock()
        mock_session.add = MagicMock()  # db.add() is synchronous
        mock_session.commit = AsyncMock()
        mock_session.refresh = AsyncMock()

        with patch("app.services.failure_rca_service.async_session_maker") as mock_sm, \
             patch("app.services.file_storage_service.file_storage_service") as mock_fs, \
             patch("app.services.evolution_guardian.evolution_guardian") as mock_eg:

            mock_sm.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_sm.return_value.__aexit__ = AsyncMock(return_value=False)
            mock_fs.get_setting.return_value = "5"
            mock_eg.load_memory.return_value = {"rca_daily_count": {}}
            mock_eg.save_memory = MagicMock()
            self.service._should_create_rca_ticket = AsyncMock(return_value=True)
            self.service._has_open_rca_ticket = AsyncMock(return_value=False)

            result = await self.service._create_evolution_ticket(ticket, detail)

            # Verify ticket was added to session
            mock_session.add.assert_called_once()
            added_ticket = mock_session.add.call_args[0][0]
            assert "[RCA-Fix]" in added_ticket.title
            assert added_ticket.category == TicketCategory.BUG
            assert added_ticket.status == TicketStatus.REGISTERED
            assert added_ticket.recommended_model == "opus"
            assert added_ticket.project_id == 5

    @pytest.mark.asyncio
    async def test_skips_when_no_evolution_project(self):
        """Skips when evolution_project_id not configured."""
        ticket = _make_ticket()
        self.service._should_create_rca_ticket = AsyncMock(return_value=False)

        result = await self.service._create_evolution_ticket(ticket, {})
        assert result is None

    @pytest.mark.asyncio
    async def test_no_factory_project_means_no_rca_ticket(self, monkeypatch):
        monkeypatch.delenv("FACTORY_PROJECT_ID", raising=False)
        with patch("app.services.evolution_guardian.evolution_guardian") as mock_eg:
            mock_eg.load_memory.return_value = {"rca_daily_count": {}}
            assert await self.service._should_create_rca_ticket() is False

    @pytest.mark.asyncio
    async def test_skips_when_daily_limit_reached(self):
        """Skips when daily RCA ticket limit reached."""
        today = datetime.now().strftime("%Y-%m-%d")

        with patch("app.services.file_storage_service.file_storage_service") as mock_fs, \
             patch("app.services.evolution_guardian.evolution_guardian") as mock_eg:
            mock_fs.get_setting.return_value = "5"
            mock_eg.load_memory.return_value = {
                "rca_daily_count": {today: MAX_DAILY_RCA_TICKETS}
            }

            result = await self.service._should_create_rca_ticket()
            assert result is False

    @pytest.mark.asyncio
    async def test_skips_when_cooldown_active(self):
        """Skips when cooldown period is active."""
        recent = (datetime.now() - timedelta(minutes=5)).isoformat()

        with patch("app.services.file_storage_service.file_storage_service") as mock_fs, \
             patch("app.services.evolution_guardian.evolution_guardian") as mock_eg:
            mock_fs.get_setting.return_value = "5"
            mock_eg.load_memory.return_value = {
                "last_rca_ticket_time": recent,
                "rca_daily_count": {}
            }

            result = await self.service._should_create_rca_ticket()
            assert result is False

    @pytest.mark.asyncio
    async def test_skips_when_open_rca_ticket_exists(self):
        """Skips when there's already an open RCA-Fix ticket."""
        ticket = _make_ticket()
        self.service._should_create_rca_ticket = AsyncMock(return_value=True)

        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = MagicMock()  # existing ticket
        mock_session.execute.return_value = mock_result

        with patch("app.services.failure_rca_service.async_session_maker") as mock_sm:
            mock_sm.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_sm.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await self.service._has_open_rca_ticket()
            assert result is True

    @pytest.mark.asyncio
    async def test_allows_when_no_limits(self):
        """Allows ticket creation when no limits hit."""
        with patch("app.services.file_storage_service.file_storage_service") as mock_fs, \
             patch("app.services.evolution_guardian.evolution_guardian") as mock_eg:
            mock_fs.get_setting.return_value = "5"
            mock_eg.load_memory.return_value = {
                "rca_daily_count": {},
            }

            result = await self.service._should_create_rca_ticket()
            assert result is True


class TestAnalyzeAndAct:
    """Test the main entry point end-to-end."""

    def setup_method(self):
        self.service = FailureRCAService()

    @pytest.mark.asyncio
    async def test_rule_based_factory_issue_creates_ticket(self):
        """Factory issue triggers evolution ticket creation."""
        ticket = _make_ticket(failure_reason="Safety check failed: repo mismatch")

        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ticket
        mock_session.execute.return_value = mock_result
        mock_session.commit = AsyncMock()

        with patch("app.services.failure_rca_service.async_session_maker") as mock_sm:
            mock_sm.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_sm.return_value.__aexit__ = AsyncMock(return_value=False)

            self.service._check_cross_project_pattern = MagicMock(return_value=None)
            self.service._record_rca_history = MagicMock()
            self.service._create_evolution_ticket = AsyncMock(return_value=99)

            await self.service.analyze_and_act(1, "Safety check failed: repo mismatch")

            self.service._create_evolution_ticket.assert_called_once()

    @pytest.mark.asyncio
    async def test_environment_issue_no_evolution_ticket(self):
        """Environment issue does NOT create evolution ticket."""
        ticket = _make_ticket(failure_reason="AI execution timeout after 1800s")

        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ticket
        mock_session.execute.return_value = mock_result
        mock_session.commit = AsyncMock()

        with patch("app.services.failure_rca_service.async_session_maker") as mock_sm:
            mock_sm.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_sm.return_value.__aexit__ = AsyncMock(return_value=False)

            self.service._check_cross_project_pattern = MagicMock(return_value=None)
            self.service._record_rca_history = MagicMock()
            self.service._create_evolution_ticket = AsyncMock()

            await self.service.analyze_and_act(1, "AI execution timeout after 1800s")

            self.service._create_evolution_ticket.assert_not_called()

    @pytest.mark.asyncio
    async def test_ai_fallback_used_when_rules_ambiguous(self):
        """AI classification used when rules return None."""
        ticket = _make_ticket(failure_reason="Something completely unexpected")

        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ticket
        mock_session.execute.return_value = mock_result
        mock_session.commit = AsyncMock()

        with patch("app.services.failure_rca_service.async_session_maker") as mock_sm:
            mock_sm.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_sm.return_value.__aexit__ = AsyncMock(return_value=False)

            self.service._check_cross_project_pattern = MagicMock(return_value=None)
            self.service.classify_ai_based = AsyncMock(return_value={
                "classification": FACTORY_ISSUE,
                "reasoning": "Guide template issue",
                "suggested_fix": "Fix guide"
            })
            self.service._record_rca_history = MagicMock()
            self.service._create_evolution_ticket = AsyncMock(return_value=99)

            await self.service.analyze_and_act(1, "Something completely unexpected")

            self.service.classify_ai_based.assert_called_once()
            self.service._create_evolution_ticket.assert_called_once()

    @pytest.mark.asyncio
    async def test_already_tagged_ticket_skipped(self):
        """Ticket with existing [RCA:*] tag is skipped."""
        ticket = _make_ticket(failure_reason="[RCA:environment_issue] timeout error")

        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ticket
        mock_session.execute.return_value = mock_result

        with patch("app.services.failure_rca_service.async_session_maker") as mock_sm:
            mock_sm.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_sm.return_value.__aexit__ = AsyncMock(return_value=False)

            self.service._record_rca_history = MagicMock()
            self.service._create_evolution_ticket = AsyncMock()

            await self.service.analyze_and_act(1, "timeout error")

            self.service._record_rca_history.assert_not_called()
            self.service._create_evolution_ticket.assert_not_called()

    @pytest.mark.asyncio
    async def test_ticket_not_found_returns_silently(self):
        """Missing ticket ID returns without error."""
        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute.return_value = mock_result

        with patch("app.services.failure_rca_service.async_session_maker") as mock_sm:
            mock_sm.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_sm.return_value.__aexit__ = AsyncMock(return_value=False)

            # Should not raise
            await self.service.analyze_and_act(999, "some error")

    @pytest.mark.asyncio
    async def test_exception_does_not_propagate(self):
        """Exceptions are caught internally, never propagate."""
        with patch("app.services.failure_rca_service.async_session_maker") as mock_sm:
            mock_sm.return_value.__aenter__ = AsyncMock(side_effect=Exception("DB down"))
            mock_sm.return_value.__aexit__ = AsyncMock(return_value=False)

            # Should not raise
            await self.service.analyze_and_act(1, "some error")


class TestTicketTagging:
    """Test that classification is prepended to failure_reason."""

    def setup_method(self):
        self.service = FailureRCAService()

    @pytest.mark.asyncio
    async def test_tag_prepended_to_failure_reason(self):
        """Tag is prepended to existing failure_reason."""
        ticket = _make_ticket(failure_reason="Original error message")
        mock_db = AsyncMock()
        mock_db.commit = AsyncMock()

        await self.service._tag_ticket_with_classification(mock_db, ticket, FACTORY_ISSUE)

        assert ticket.failure_reason == "[RCA:factory_issue] Original error message"
        mock_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_already_tagged_not_double_tagged(self):
        """Already tagged ticket is not double-tagged."""
        ticket = _make_ticket(failure_reason="[RCA:environment_issue] timeout")
        mock_db = AsyncMock()

        await self.service._tag_ticket_with_classification(mock_db, ticket, FACTORY_ISSUE)

        assert ticket.failure_reason == "[RCA:environment_issue] timeout"
        mock_db.commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_none_failure_reason_gets_tag_only(self):
        """None failure_reason gets just the tag."""
        ticket = _make_ticket(failure_reason=None)
        mock_db = AsyncMock()
        mock_db.commit = AsyncMock()

        await self.service._tag_ticket_with_classification(mock_db, ticket, UNKNOWN)

        assert ticket.failure_reason == "[RCA:unknown]"


class TestRCAHistory:
    """Test RCA history recording in evolution_memory.json."""

    def setup_method(self):
        self.service = FailureRCAService()

    def test_records_to_memory(self):
        """RCA result is recorded to rca_history."""
        ticket = _make_ticket(project_id=10)
        mock_memory = {"rca_history": []}

        with patch("app.services.evolution_guardian.evolution_guardian") as mock_eg:
            mock_eg.load_memory.return_value = mock_memory
            mock_eg.save_memory = MagicMock()

            self.service._record_rca_history(ticket, FACTORY_ISSUE, "Safety check failed")

            mock_eg.save_memory.assert_called_once()
            saved = mock_eg.save_memory.call_args[0][0]
            assert len(saved["rca_history"]) == 1
            entry = saved["rca_history"][0]
            assert entry["ticket_id"] == 1
            assert entry["project_id"] == 10
            assert entry["classification"] == FACTORY_ISSUE

    def test_truncates_at_max_size(self):
        """History is truncated to RCA_HISTORY_MAX entries."""
        from app.services.failure_rca_service import RCA_HISTORY_MAX
        ticket = _make_ticket()
        existing = [{"ticket_id": i, "project_id": 1, "classification": "unknown",
                      "simplified_error": "err", "timestamp": "2026-01-01"}
                     for i in range(RCA_HISTORY_MAX)]
        mock_memory = {"rca_history": existing}

        with patch("app.services.evolution_guardian.evolution_guardian") as mock_eg:
            mock_eg.load_memory.return_value = mock_memory
            mock_eg.save_memory = MagicMock()

            self.service._record_rca_history(ticket, FACTORY_ISSUE, "error")

            saved = mock_eg.save_memory.call_args[0][0]
            assert len(saved["rca_history"]) == RCA_HISTORY_MAX

    def test_initializes_rca_history_if_missing(self):
        """Creates rca_history key if not present in memory."""
        ticket = _make_ticket()
        mock_memory = {}  # No rca_history key

        with patch("app.services.evolution_guardian.evolution_guardian") as mock_eg:
            mock_eg.load_memory.return_value = mock_memory
            mock_eg.save_memory = MagicMock()

            self.service._record_rca_history(ticket, UNKNOWN, "error")

            saved = mock_eg.save_memory.call_args[0][0]
            assert "rca_history" in saved
            assert len(saved["rca_history"]) == 1


class TestSimplifyErrorPattern:
    """Test error pattern simplification for cross-ticket matching."""

    def setup_method(self):
        self.service = FailureRCAService()

    def test_removes_ticket_ids(self):
        """Ticket IDs are removed."""
        result = self.service._simplify_error_pattern("Failed ticket #123 and #456")
        assert "#123" not in result
        assert "#456" not in result

    def test_replaces_numbers(self):
        """Numbers are replaced with N."""
        result = self.service._simplify_error_pattern("Timeout after 1800 seconds")
        assert "1800" not in result
        assert "N" in result

    def test_removes_paths(self):
        """File paths are removed."""
        result = self.service._simplify_error_pattern("Error in /home/user/app/main.py")
        assert "/home/user/app/main.py" not in result

    def test_truncates_long_messages(self):
        """Long messages are truncated to 200 chars."""
        long_msg = "x" * 500
        result = self.service._simplify_error_pattern(long_msg)
        assert len(result) <= 200

    def test_empty_returns_empty(self):
        """Empty input returns empty."""
        assert self.service._simplify_error_pattern("") == ""
        assert self.service._simplify_error_pattern(None) == ""
