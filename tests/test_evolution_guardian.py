"""Tests for EvolutionGuardian: constitution, diff validation, memory, canary metrics."""
import hashlib
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, mock_open, patch

import pytest

from app.services.evolution_guardian import EvolutionGuardian, CONSTITUTION_FILE, MEMORY_FILE


class TestConstitutionLoading:
    """Test constitution load and reload."""

    def test_load_constitution_caches(self):
        """Second call returns cached constitution without reading file."""
        guardian = EvolutionGuardian()
        fake_data = {"immutable_paths": [".env"]}

        with patch("builtins.open", mock_open(read_data=json.dumps(fake_data))):
            result1 = guardian.load_constitution()
            result2 = guardian.load_constitution()

        assert result1 == fake_data
        assert result2 is result1  # Same object from cache

    def test_load_constitution_file_not_found(self):
        """Returns empty dict when constitution file is missing."""
        guardian = EvolutionGuardian()
        with patch("builtins.open", side_effect=FileNotFoundError):
            result = guardian.load_constitution()
        assert result == {}

    def test_load_constitution_invalid_json(self):
        """Returns empty dict on invalid JSON."""
        guardian = EvolutionGuardian()
        with patch("builtins.open", mock_open(read_data="not json {")):
            result = guardian.load_constitution()
        assert result == {}

    def test_reload_constitution_clears_cache(self):
        """reload_constitution forces re-read from disk."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={"old": True}

        new_data = {"new": True}
        with patch("builtins.open", mock_open(read_data=json.dumps(new_data))):
            result = guardian.reload_constitution()

        assert result == new_data
        assert guardian._constitution_cache == new_data


class TestDiffValidationImmutablePaths:
    """Test validate_diff immutable path checks."""

    @pytest.mark.asyncio
    async def test_no_constitution_returns_invalid(self):
        """Returns invalid when constitution is empty."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={}

        is_valid, violations = await guardian.validate_diff("/work")
        assert is_valid is False
        assert any("not found" in v for v in violations)

    @pytest.mark.asyncio
    async def test_immutable_path_violation(self):
        """Detects modification of immutable paths."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={
            "immutable_paths": [".env", "data/evolution_constitution.json"],
            "diff_limits": {"max_files_changed": 100, "max_lines_added": 1000, "max_lines_deleted": 1000},
            "dangerous_patterns": [],
        }
        guardian._get_diff_stats = AsyncMock(
            return_value=([".env", "app/main.py"], 10, 5)
        )
        guardian._get_diff_content = AsyncMock(return_value="")

        is_valid, violations = await guardian.validate_diff("/work")

        assert is_valid is False
        assert any("IMMUTABLE" in v and ".env" in v for v in violations)

    @pytest.mark.asyncio
    async def test_immutable_path_prefix_match(self):
        """Catches files under immutable path prefix."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={
            "immutable_paths": ["data/"],
            "diff_limits": {"max_files_changed": 100, "max_lines_added": 1000, "max_lines_deleted": 1000},
            "dangerous_patterns": [],
        }
        guardian._get_diff_stats = AsyncMock(
            return_value=(["data/secrets.json"], 5, 0)
        )
        guardian._get_diff_content = AsyncMock(return_value="")

        is_valid, violations = await guardian.validate_diff("/work")

        assert is_valid is False
        assert any("IMMUTABLE" in v for v in violations)

    @pytest.mark.asyncio
    async def test_no_immutable_violations_passes(self):
        """Clean diff with no immutable paths passes."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={
            "immutable_paths": [".env"],
            "diff_limits": {"max_files_changed": 100, "max_lines_added": 1000, "max_lines_deleted": 1000},
            "dangerous_patterns": [],
        }
        guardian._get_diff_stats = AsyncMock(
            return_value=(["app/service.py"], 10, 2)
        )
        guardian._get_diff_content = AsyncMock(return_value="")

        is_valid, violations = await guardian.validate_diff("/work")

        assert is_valid is True
        assert violations == []


class TestDiffValidationDangerousPatterns:
    """Test validate_diff dangerous pattern detection."""

    @pytest.mark.asyncio
    async def test_dangerous_pattern_detected(self):
        """Detects dangerous pattern in added lines."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={
            "immutable_paths": [],
            "diff_limits": {"max_files_changed": 100, "max_lines_added": 1000, "max_lines_deleted": 1000},
            "dangerous_patterns": [r"eval\s*\(", r"exec\s*\("],
        }
        diff_content = (
            "+++ b/app/service.py\n"
            "+import os\n"
            "+result = eval(user_input)\n"
            " normal_line\n"
        )
        guardian._get_diff_stats = AsyncMock(
            return_value=(["app/service.py"], 2, 0)
        )
        guardian._get_diff_content = AsyncMock(return_value=diff_content)

        is_valid, violations = await guardian.validate_diff("/work")

        assert is_valid is False
        assert any("DANGEROUS" in v and "eval" in v for v in violations)

    @pytest.mark.asyncio
    async def test_dangerous_pattern_only_in_removed_lines(self):
        """Dangerous patterns in removed lines (- prefix) are not flagged."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={
            "immutable_paths": [],
            "diff_limits": {"max_files_changed": 100, "max_lines_added": 1000, "max_lines_deleted": 1000},
            "dangerous_patterns": [r"eval\s*\("],
        }
        diff_content = (
            "--- a/app/service.py\n"
            "+++ b/app/service.py\n"
            "-result = eval(user_input)\n"
            "+result = safe_parse(user_input)\n"
        )
        guardian._get_diff_stats = AsyncMock(
            return_value=(["app/service.py"], 1, 1)
        )
        guardian._get_diff_content = AsyncMock(return_value=diff_content)

        is_valid, violations = await guardian.validate_diff("/work")

        assert is_valid is True

    @pytest.mark.asyncio
    async def test_invalid_regex_in_dangerous_patterns(self):
        """Invalid regex in dangerous_patterns is skipped gracefully."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={
            "immutable_paths": [],
            "diff_limits": {"max_files_changed": 100, "max_lines_added": 1000, "max_lines_deleted": 1000},
            "dangerous_patterns": ["[invalid regex"],
        }
        diff_content = "+some code\n"
        guardian._get_diff_stats = AsyncMock(
            return_value=(["app/service.py"], 1, 0)
        )
        guardian._get_diff_content = AsyncMock(return_value=diff_content)

        is_valid, violations = await guardian.validate_diff("/work")

        # Invalid regex is skipped, no violation raised for it
        assert is_valid is True

    @pytest.mark.asyncio
    async def test_raw_ddl_detected(self):
        """Detects destructive SQL DDL in added code."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={
            "immutable_paths": [],
            "diff_limits": {"max_files_changed": 100, "max_lines_added": 1000, "max_lines_deleted": 1000},
            "dangerous_patterns": ["placeholder_to_enable_diff_check"],
        }
        diff_content = (
            "+++ b/migration.sql\n"
            "+DROP TABLE users;\n"
        )
        guardian._get_diff_stats = AsyncMock(
            return_value=(["migration.sql"], 1, 0)
        )
        guardian._get_diff_content = AsyncMock(return_value=diff_content)

        is_valid, violations = await guardian.validate_diff("/work")

        assert is_valid is False
        assert any("DB_SCHEMA" in v for v in violations)

    @pytest.mark.asyncio
    async def test_prohibited_keyword_detected(self):
        """Detects ODD prohibited keywords in added code."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={
            "immutable_paths": [],
            "diff_limits": {"max_files_changed": 100, "max_lines_added": 1000, "max_lines_deleted": 1000},
            "dangerous_patterns": ["placeholder_to_enable_diff_check"],
            "operational_design_domain": {
                "prohibited_keywords": ["cryptocurrency", "blockchain"],
            },
        }
        diff_content = "+implementing cryptocurrency wallet\n"
        guardian._get_diff_stats = AsyncMock(
            return_value=(["app/wallet.py"], 1, 0)
        )
        guardian._get_diff_content = AsyncMock(return_value=diff_content)

        is_valid, violations = await guardian.validate_diff("/work")

        assert is_valid is False
        assert any("ODD" in v and "cryptocurrency" in v for v in violations)


class TestDiffValidationLimits:
    """Test validate_diff size limit checks."""

    @pytest.mark.asyncio
    async def test_too_many_files(self):
        """Violation when too many files changed."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={
            "immutable_paths": [],
            "diff_limits": {"max_files_changed": 2, "max_lines_added": 1000, "max_lines_deleted": 1000},
            "dangerous_patterns": [],
        }
        files = [f"file{i}.py" for i in range(5)]
        guardian._get_diff_stats = AsyncMock(return_value=(files, 10, 5))
        guardian._get_diff_content = AsyncMock(return_value="")

        is_valid, violations = await guardian.validate_diff("/work")

        assert is_valid is False
        assert any("DIFF_SIZE" in v and "files changed" in v for v in violations)

    @pytest.mark.asyncio
    async def test_too_many_lines_added(self):
        """Violation when lines added exceeds limit."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={
            "immutable_paths": [],
            "diff_limits": {"max_files_changed": 100, "max_lines_added": 10, "max_lines_deleted": 1000},
            "dangerous_patterns": [],
        }
        guardian._get_diff_stats = AsyncMock(
            return_value=(["file.py"], 50, 0)
        )
        guardian._get_diff_content = AsyncMock(return_value="")

        is_valid, violations = await guardian.validate_diff("/work")

        assert is_valid is False
        assert any("lines added" in v for v in violations)

    @pytest.mark.asyncio
    async def test_too_many_lines_deleted(self):
        """Violation when lines deleted exceeds limit."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={
            "immutable_paths": [],
            "diff_limits": {"max_files_changed": 100, "max_lines_added": 1000, "max_lines_deleted": 5},
            "dangerous_patterns": [],
        }
        guardian._get_diff_stats = AsyncMock(
            return_value=(["file.py"], 0, 50)
        )
        guardian._get_diff_content = AsyncMock(return_value="")

        is_valid, violations = await guardian.validate_diff("/work")

        assert is_valid is False
        assert any("lines deleted" in v for v in violations)

    @pytest.mark.asyncio
    async def test_diff_stats_failure(self):
        """Returns invalid when git diff stats fails."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={
            "immutable_paths": [],
            "diff_limits": {},
            "dangerous_patterns": [],
        }
        guardian._get_diff_stats = AsyncMock(return_value=(None, 0, 0))

        is_valid, violations = await guardian.validate_diff("/work")

        assert is_valid is False
        assert any("Failed to get git diff" in v for v in violations)


class TestFailedPatternRecording:
    """Test failed pattern recording and matching."""

    def test_record_failed_pattern(self):
        """record_failed_pattern adds entry to memory."""
        guardian = EvolutionGuardian()
        memory = {"failed_patterns": [], "evolution_history": [], "canary_results": [], "ticket_outcomes": []}
        guardian.load_memory = MagicMock(return_value=memory)
        guardian.save_memory = MagicMock()

        guardian.record_failed_pattern(
            ticket_id=42,
            description="Fix auth module",
            failure_reason="IMMUTABLE: .env",
        )

        guardian.save_memory.assert_called_once()
        saved = guardian.save_memory.call_args[0][0]
        assert len(saved["failed_patterns"]) == 1
        entry = saved["failed_patterns"][0]
        assert entry["ticket_id"] == 42
        assert entry["description"] == "Fix auth module"
        assert entry["failure_reason"] == "IMMUTABLE: .env"
        assert "pattern_hash" in entry

    def test_record_failed_pattern_truncates_to_50(self):
        """Keeps only last 50 failed patterns."""
        guardian = EvolutionGuardian()
        existing = [{"pattern_hash": f"h{i}"} for i in range(55)]
        memory = {"failed_patterns": existing, "evolution_history": [], "canary_results": [], "ticket_outcomes": []}
        guardian.load_memory = MagicMock(return_value=memory)
        guardian.save_memory = MagicMock()

        guardian.record_failed_pattern(1, "desc", "reason")

        saved = guardian.save_memory.call_args[0][0]
        assert len(saved["failed_patterns"]) == 50

    def test_is_similar_to_failed_pattern_match(self):
        """Detects matching pattern by hash."""
        guardian = EvolutionGuardian()
        desc = "Fix auth module"
        pattern_hash = hashlib.md5(desc.encode()).hexdigest()[:12]
        memory = {
            "failed_patterns": [
                {"pattern_hash": pattern_hash, "failure_reason": "IMMUTABLE violation"}
            ]
        }
        guardian.load_memory = MagicMock(return_value=memory)

        is_similar, reason = guardian.is_similar_to_failed_pattern(desc)

        assert is_similar is True
        assert "IMMUTABLE" in reason

    def test_is_similar_to_failed_pattern_no_match(self):
        """Returns False when no matching pattern exists."""
        guardian = EvolutionGuardian()
        memory = {
            "failed_patterns": [
                {"pattern_hash": "aaabbbcccddd", "failure_reason": "some failure"}
            ]
        }
        guardian.load_memory = MagicMock(return_value=memory)

        is_similar, reason = guardian.is_similar_to_failed_pattern("completely different")

        assert is_similar is False
        assert reason == ""

    def test_is_similar_to_failed_pattern_empty_memory(self):
        """Returns False when no failed patterns recorded."""
        guardian = EvolutionGuardian()
        guardian.load_memory = MagicMock(return_value={"failed_patterns": []})

        is_similar, reason = guardian.is_similar_to_failed_pattern("anything")

        assert is_similar is False


class TestCanaryMetrics:
    """Test canary monitoring metrics calculation."""

    def test_empty_outcomes(self):
        """No outcomes returns perfect rate with no degradation."""
        guardian = EvolutionGuardian()
        guardian.load_memory = MagicMock(return_value={"ticket_outcomes": []})

        metrics = guardian.get_canary_metrics("2025-01-01T00:00:00")

        assert metrics["total"] == 0
        assert metrics["rate"] == 1.0
        assert metrics["degraded"] is False

    def test_all_success_after_evolution(self):
        """All successful outcomes yields rate=1.0, no degradation."""
        guardian = EvolutionGuardian()
        outcomes = [
            {"timestamp": "2025-01-02T00:00:00", "success": True}
            for _ in range(10)
        ]
        guardian.load_memory = MagicMock(return_value={"ticket_outcomes": outcomes})

        metrics = guardian.get_canary_metrics("2025-01-01T00:00:00", window_size=10)

        assert metrics["total"] == 10
        assert metrics["success"] == 10
        assert metrics["fail"] == 0
        assert metrics["rate"] == 1.0
        assert metrics["degraded"] is False

    def test_degradation_detected(self):
        """Rate drop >15% from baseline flags degradation."""
        guardian = EvolutionGuardian()
        # Baseline: 10/10 success = 100%
        baseline = [
            {"timestamp": "2025-01-01T00:00:00", "success": True}
            for _ in range(10)
        ]
        # After evolution: 7/10 success = 70%, drop = 30% > 15%
        after = [
            {"timestamp": "2025-01-02T00:00:00", "success": i < 7}
            for i in range(10)
        ]
        guardian.load_memory = MagicMock(
            return_value={"ticket_outcomes": baseline + after}
        )

        metrics = guardian.get_canary_metrics(
            "2025-01-01T12:00:00", window_size=10
        )

        assert metrics["degraded"] is True
        assert metrics["baseline_rate"] == 1.0
        assert metrics["rate"] == 0.7

    def test_no_degradation_small_drop(self):
        """Rate drop <=15% from baseline does not flag degradation."""
        guardian = EvolutionGuardian()
        baseline = [
            {"timestamp": "2025-01-01T00:00:00", "success": True}
            for _ in range(10)
        ]
        # After: 9/10 success = 90%, drop = 10% <= 15%
        after = [
            {"timestamp": "2025-01-02T00:00:00", "success": i < 9}
            for i in range(10)
        ]
        guardian.load_memory = MagicMock(
            return_value={"ticket_outcomes": baseline + after}
        )

        metrics = guardian.get_canary_metrics(
            "2025-01-01T12:00:00", window_size=10
        )

        assert metrics["degraded"] is False

    def test_no_baseline_assumes_perfect(self):
        """When no baseline data, assumes 100% baseline."""
        guardian = EvolutionGuardian()
        after = [
            {"timestamp": "2025-01-02T00:00:00", "success": True}
            for _ in range(5)
        ]
        guardian.load_memory = MagicMock(return_value={"ticket_outcomes": after})

        metrics = guardian.get_canary_metrics("2025-01-01T00:00:00", window_size=10)

        assert metrics["baseline_rate"] == 1.0
        assert metrics["total"] == 5

    def test_window_size_limits_outcomes(self):
        """Only window_size outcomes are considered after evolution."""
        guardian = EvolutionGuardian()
        after = [
            {"timestamp": "2025-01-02T00:00:00", "success": True}
            for _ in range(20)
        ]
        guardian.load_memory = MagicMock(return_value={"ticket_outcomes": after})

        metrics = guardian.get_canary_metrics("2025-01-01T00:00:00", window_size=5)

        assert metrics["total"] == 5


class TestRecordEvolution:
    """Test evolution history recording."""

    def test_record_evolution_adds_entry(self):
        """record_evolution appends to evolution_history."""
        guardian = EvolutionGuardian()
        memory = {"failed_patterns": [], "evolution_history": [], "canary_results": [], "ticket_outcomes": []}
        guardian.load_memory = MagicMock(return_value=memory)
        guardian.save_memory = MagicMock()

        guardian.record_evolution(
            ticket_id=10,
            commit_hash="abc123",
            files_changed=["app/main.py"],
            description="test",
            success=True,
        )

        saved = guardian.save_memory.call_args[0][0]
        assert len(saved["evolution_history"]) == 1
        entry = saved["evolution_history"][0]
        assert entry["ticket_id"] == 10
        assert entry["commit_hash"] == "abc123"
        assert entry["canary_complete"] is False

    def test_record_evolution_truncates_to_100(self):
        """Keeps only last 100 evolution history entries."""
        guardian = EvolutionGuardian()
        existing = [{"ticket_id": i} for i in range(105)]
        memory = {"failed_patterns": [], "evolution_history": existing, "canary_results": [], "ticket_outcomes": []}
        guardian.load_memory = MagicMock(return_value=memory)
        guardian.save_memory = MagicMock()

        guardian.record_evolution(1, "hash", [], "desc", True)

        saved = guardian.save_memory.call_args[0][0]
        assert len(saved["evolution_history"]) == 100


class TestGetActiveCanaries:
    """Test active canary retrieval."""

    def test_filters_incomplete_successful_canaries(self):
        """Returns only entries where canary_complete=False and success=True."""
        guardian = EvolutionGuardian()
        history = [
            {"ticket_id": 1, "success": True, "canary_complete": False},
            {"ticket_id": 2, "success": True, "canary_complete": True},
            {"ticket_id": 3, "success": False, "canary_complete": False},
            {"ticket_id": 4, "success": True, "canary_complete": False},
        ]
        guardian.load_memory = MagicMock(
            return_value={"evolution_history": history}
        )

        active = guardian.get_active_canaries()

        assert len(active) == 2
        assert active[0]["ticket_id"] == 1
        assert active[1]["ticket_id"] == 4


class TestMarkCanaryComplete:
    """Test canary completion marking."""

    def test_marks_correct_ticket(self):
        """mark_canary_complete sets canary_complete and verdict."""
        guardian = EvolutionGuardian()
        memory = {
            "evolution_history": [
                {"ticket_id": 1, "canary_complete": False},
                {"ticket_id": 2, "canary_complete": False},
            ],
            "failed_patterns": [],
            "canary_results": [],
            "ticket_outcomes": [],
        }
        guardian.load_memory = MagicMock(return_value=memory)
        guardian.save_memory = MagicMock()

        guardian.mark_canary_complete(1, "PASS")

        saved = guardian.save_memory.call_args[0][0]
        assert saved["evolution_history"][0]["canary_complete"] is True
        assert saved["evolution_history"][0]["canary_verdict"] == "PASS"
        assert saved["evolution_history"][1]["canary_complete"] is False


class TestErrorBudget:
    """Test error budget checking."""

    def test_budget_disabled(self):
        """Returns allowed when error budget is disabled."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={"error_budget": {"enabled": False}}

        allowed, reason = guardian.check_error_budget()

        assert allowed is True
        assert "disabled" in reason

    def test_budget_not_enough_data(self):
        """Returns allowed when not enough ticket data."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={
            "error_budget": {
                "enabled": True,
                "target_success_rate": 0.85,
                "evaluation_window_hours": 168,
                "min_tickets_for_evaluation": 20,
            }
        }
        guardian.load_memory = MagicMock(return_value={"ticket_outcomes": []})

        allowed, reason = guardian.check_error_budget()

        assert allowed is True
        assert "Not enough data" in reason

    def test_budget_ok(self):
        """Returns allowed when success rate is above target."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={
            "error_budget": {
                "enabled": True,
                "target_success_rate": 0.85,
                "evaluation_window_hours": 168,
                "min_tickets_for_evaluation": 5,
            }
        }
        outcomes = [
            {"timestamp": datetime.now().isoformat(), "success": True}
            for _ in range(10)
        ]
        guardian.load_memory = MagicMock(return_value={"ticket_outcomes": outcomes})

        allowed, reason = guardian.check_error_budget()

        assert allowed is True
        assert "Budget OK" in reason

    def test_budget_exceeded(self):
        """Returns not allowed when success rate is below target."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={
            "error_budget": {
                "enabled": True,
                "target_success_rate": 0.85,
                "evaluation_window_hours": 168,
                "min_tickets_for_evaluation": 5,
            }
        }
        # 3 success, 7 failure = 30% rate
        outcomes = [
            {"timestamp": datetime.now().isoformat(), "success": i < 3}
            for i in range(10)
        ]
        guardian.load_memory = MagicMock(return_value={"ticket_outcomes": outcomes})

        allowed, reason = guardian.check_error_budget()

        assert allowed is False
        assert "exceeded" in reason


class TestRecordTicketOutcome:
    """Test ticket outcome recording."""

    def test_record_ticket_outcome_adds_entry(self):
        """record_ticket_outcome appends to ticket_outcomes."""
        guardian = EvolutionGuardian()
        memory = {"failed_patterns": [], "evolution_history": [], "canary_results": [], "ticket_outcomes": []}
        guardian.load_memory = MagicMock(return_value=memory)
        guardian.save_memory = MagicMock()

        guardian.record_ticket_outcome(
            ticket_id=5, project_id=1, success=True, timestamp="2025-01-01T00:00:00"
        )

        saved = guardian.save_memory.call_args[0][0]
        assert len(saved["ticket_outcomes"]) == 1
        assert saved["ticket_outcomes"][0]["ticket_id"] == 5
        assert saved["ticket_outcomes"][0]["success"] is True

    def test_record_ticket_outcome_truncates_to_500(self):
        """Keeps only last 500 ticket outcomes."""
        guardian = EvolutionGuardian()
        existing = [{"ticket_id": i} for i in range(505)]
        memory = {"failed_patterns": [], "evolution_history": [], "canary_results": [], "ticket_outcomes": existing}
        guardian.load_memory = MagicMock(return_value=memory)
        guardian.save_memory = MagicMock()

        guardian.record_ticket_outcome(1, 1, True, "2025-01-01T00:00:00")

        saved = guardian.save_memory.call_args[0][0]
        assert len(saved["ticket_outcomes"]) == 500


class TestSchemaChangeDetection:
    """Test schema change detection property."""

    def test_schema_change_detected_default_false(self):
        """schema_change_detected defaults to False."""
        guardian = EvolutionGuardian()
        assert guardian.schema_change_detected is False

    @pytest.mark.asyncio
    async def test_schema_change_detected_on_column(self):
        """Detects Column() in added code as schema change."""
        guardian = EvolutionGuardian()
        guardian._constitution_mtime = float('inf'); guardian._constitution_cache ={
            "immutable_paths": [],
            "diff_limits": {"max_files_changed": 100, "max_lines_added": 1000, "max_lines_deleted": 1000},
            "dangerous_patterns": ["placeholder_to_enable_diff_check"],
        }
        diff_content = "+    name = Column(String(50))\n"
        guardian._get_diff_stats = AsyncMock(
            return_value=(["app/models/user.py"], 1, 0)
        )
        guardian._get_diff_content = AsyncMock(return_value=diff_content)

        await guardian.validate_diff("/work")

        assert guardian.schema_change_detected is True
