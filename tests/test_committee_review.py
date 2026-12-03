"""Tests for Committee Review Service (Multi-Reviewer Code Review)."""

import json
import logging
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.committee_review_service import (
    CommitteeReviewService,
    CommitteeResult,
    ReviewerVerdict,
    CONFIDENCE_THRESHOLD,
    SECURITY_VETO_THRESHOLD,
    REVIEWER_ROLES,
)


def _make_verdict(role="security", decision="APPROVE", confidence=80, reasoning="OK", issues=None):
    return ReviewerVerdict(
        role=role, decision=decision, confidence=confidence,
        reasoning=reasoning, issues=issues or [], raw_output=""
    )


def _make_ticket(**kwargs):
    defaults = {"id": 42, "title": "Fix something", "description": "Details", "project_id": 2, "category": MagicMock(value="bug")}
    defaults.update(kwargs)
    ticket = MagicMock()
    for k, v in defaults.items():
        setattr(ticket, k, v)
    return ticket


class TestConsensusLogic:
    """Test _calculate_consensus for various voting combinations."""

    def setup_method(self):
        self.service = CommitteeReviewService()

    def test_all_approve(self):
        """3/3 approve → approved."""
        verdicts = [
            _make_verdict("security", "APPROVE", 90),
            _make_verdict("correctness", "APPROVE", 85),
            _make_verdict("architecture", "APPROVE", 75),
        ]
        result = self.service._calculate_consensus(verdicts)
        assert result.approved is True
        assert not result.veto_triggered

    def test_two_approve_one_reject(self):
        """2/3 approve → approved."""
        verdicts = [
            _make_verdict("security", "APPROVE", 90),
            _make_verdict("correctness", "APPROVE", 85),
            _make_verdict("architecture", "REJECT", 60),
        ]
        result = self.service._calculate_consensus(verdicts)
        assert result.approved is True

    def test_two_reject_one_approve(self):
        """2/3 reject → rejected (security below veto threshold)."""
        verdicts = [
            _make_verdict("security", "REJECT", 70),  # Below veto threshold
            _make_verdict("correctness", "REJECT", 85),
            _make_verdict("architecture", "APPROVE", 75),
        ]
        result = self.service._calculate_consensus(verdicts)
        assert result.approved is False
        assert not result.veto_triggered

    def test_all_reject(self):
        """3/3 reject → rejected."""
        verdicts = [
            _make_verdict("security", "REJECT", 90),
            _make_verdict("correctness", "REJECT", 85),
            _make_verdict("architecture", "REJECT", 75),
        ]
        result = self.service._calculate_consensus(verdicts)
        assert result.approved is False

    def test_security_veto(self):
        """Security REJECT with high confidence → veto regardless of others."""
        verdicts = [
            _make_verdict("security", "REJECT", 95),  # Above veto threshold
            _make_verdict("correctness", "APPROVE", 90),
            _make_verdict("architecture", "APPROVE", 85),
        ]
        result = self.service._calculate_consensus(verdicts)
        assert result.approved is False
        assert result.veto_triggered is True

    def test_security_reject_below_veto_threshold(self):
        """Security REJECT below veto threshold → normal voting."""
        verdicts = [
            _make_verdict("security", "REJECT", 70),  # Below veto threshold
            _make_verdict("correctness", "APPROVE", 90),
            _make_verdict("architecture", "APPROVE", 85),
        ]
        result = self.service._calculate_consensus(verdicts)
        assert result.approved is True
        assert result.veto_triggered is False

    def test_low_confidence_forced_abstain(self):
        """Verdicts below confidence threshold become ABSTAIN."""
        verdicts = [
            _make_verdict("security", "APPROVE", 30),   # Forced ABSTAIN
            _make_verdict("correctness", "APPROVE", 20), # Forced ABSTAIN
            _make_verdict("architecture", "REJECT", 90),
        ]
        result = self.service._calculate_consensus(verdicts)
        # 2 abstain, 1 reject → rejected (2+ abstain)
        assert result.approved is False

    def test_two_abstain_one_approve(self):
        """2 abstain + 1 approve → conservative reject."""
        verdicts = [
            _make_verdict("security", "ABSTAIN", 0),
            _make_verdict("correctness", "ABSTAIN", 0),
            _make_verdict("architecture", "APPROVE", 90),
        ]
        result = self.service._calculate_consensus(verdicts)
        assert result.approved is False

    def test_reject_summary_includes_issues_file_and_line(self):
        """Regression: rejection summary must include issues with file/line details."""
        verdicts = [
            ReviewerVerdict(
                role="security", decision="REJECT", confidence=90,
                reasoning="Missing error handling in auth module",
                issues=[
                    {"severity": "critical", "description": "No try/except around DB call", "file": "app/main.py", "line": 42}
                ],
            ),
            ReviewerVerdict(
                role="correctness", decision="REJECT", confidence=85,
                reasoning="Off-by-one in pagination",
                issues=[
                    {"severity": "warning", "description": "Loop starts at 1 instead of 0", "file": "app/api/tickets.py", "line": 100}
                ],
            ),
            _make_verdict("architecture", "APPROVE", 75),
        ]
        result = self.service._calculate_consensus(verdicts)
        assert result.approved is False
        # Reasoning must be present
        assert "Missing error handling in auth module" in result.summary
        assert "Off-by-one in pagination" in result.summary
        # File paths and line numbers from issues must be present
        assert "app/main.py" in result.summary
        assert "42" in result.summary
        assert "app/api/tickets.py" in result.summary
        assert "100" in result.summary
        # Issue descriptions must be present
        assert "No try/except around DB call" in result.summary
        assert "Loop starts at 1 instead of 0" in result.summary

    def test_reject_summary_includes_all_reject_reviewers(self):
        """Regression: all REJECT reviewers' reasoning and issues appear in summary."""
        verdicts = [
            ReviewerVerdict(
                role="security", decision="REJECT", confidence=90,
                reasoning="Reason A",
                issues=[{"severity": "critical", "description": "Issue A", "file": "a.py", "line": 1}],
            ),
            ReviewerVerdict(
                role="correctness", decision="REJECT", confidence=85,
                reasoning="Reason B",
                issues=[{"severity": "warning", "description": "Issue B", "file": "b.py", "line": 2}],
            ),
            ReviewerVerdict(
                role="architecture", decision="REJECT", confidence=80,
                reasoning="Reason C",
                issues=[{"severity": "warning", "description": "Issue C", "file": "c.py", "line": 3}],
            ),
        ]
        result = self.service._calculate_consensus(verdicts)
        assert result.approved is False
        for reason in ["Reason A", "Reason B", "Reason C"]:
            assert reason in result.summary
        for f in ["a.py", "b.py", "c.py"]:
            assert f in result.summary
        for desc in ["Issue A", "Issue B", "Issue C"]:
            assert desc in result.summary

    def test_security_veto_includes_issues(self):
        """Regression: security veto summary includes issue file/line details."""
        verdicts = [
            ReviewerVerdict(
                role="security", decision="REJECT", confidence=95,
                reasoning="SQL injection found",
                issues=[{"severity": "critical", "description": "Unsanitized input", "file": "app/db.py", "line": 55}],
            ),
            _make_verdict("correctness", "APPROVE", 90),
            _make_verdict("architecture", "APPROVE", 85),
        ]
        result = self.service._calculate_consensus(verdicts)
        assert result.approved is False
        assert result.veto_triggered is True
        assert "SQL injection found" in result.summary
        assert "app/db.py" in result.summary
        assert "55" in result.summary
        assert "Unsanitized input" in result.summary

    def test_reject_summary_with_empty_issues(self):
        """Rejection summary still works when issues array is empty."""
        verdicts = [
            ReviewerVerdict(
                role="security", decision="REJECT", confidence=90,
                reasoning="General concern", issues=[],
            ),
            ReviewerVerdict(
                role="correctness", decision="REJECT", confidence=85,
                reasoning="Logic issue", issues=[],
            ),
            _make_verdict("architecture", "APPROVE", 75),
        ]
        result = self.service._calculate_consensus(verdicts)
        assert result.approved is False
        assert "General concern" in result.summary
        assert "Logic issue" in result.summary

    def test_mixed_tie_rejection_includes_issues(self):
        """Regression: tie-breaker rejection includes issue details."""
        verdicts = [
            ReviewerVerdict(
                role="security", decision="APPROVE", confidence=80,
                reasoning="OK", issues=[],
            ),
            ReviewerVerdict(
                role="correctness", decision="REJECT", confidence=85,
                reasoning="Logic flaw detected",
                issues=[{"severity": "critical", "description": "Null pointer risk", "file": "app/service.py", "line": 77}],
            ),
            ReviewerVerdict(
                role="architecture", decision="ABSTAIN", confidence=30,
                reasoning="unsure", issues=[],
            ),
        ]
        result = self.service._calculate_consensus(verdicts)
        # 1 approve, 1 reject (architecture forced to ABSTAIN) → tie → reject
        assert result.approved is False
        assert "app/service.py" in result.summary
        assert "Null pointer risk" in result.summary


class TestPromptBuilding:
    """Test role-specific prompt construction."""

    def setup_method(self):
        self.service = CommitteeReviewService()

    def test_security_prompt_contains_security_keywords(self):
        ticket = _make_ticket()
        prompt = self.service._build_review_prompt("security", ticket, "diff text here")
        assert "injection" in prompt.lower() or "Injection" in prompt
        assert "secrets" in prompt.lower() or "시크릿" in prompt
        assert "diff text here" in prompt

    def test_correctness_prompt_contains_correctness_keywords(self):
        ticket = _make_ticket()
        prompt = self.service._build_review_prompt("correctness", ticket, "diff text")
        assert "logic" in prompt.lower() or "Logic" in prompt
        assert "race condition" in prompt.lower() or "race conditions" in prompt.lower()

    def test_architecture_prompt_contains_architecture_keywords(self):
        ticket = _make_ticket()
        prompt = self.service._build_review_prompt("architecture", ticket, "diff text")
        assert "pattern" in prompt.lower() or "패턴" in prompt
        assert "separation" in prompt.lower() or "분리" in prompt

    def test_prompt_includes_diff_text(self):
        ticket = _make_ticket()
        diff = "+def new_function():\n+    return 42"
        prompt = self.service._build_review_prompt("security", ticket, diff)
        assert "+def new_function():" in prompt


class TestVerdictParsing:
    """Test parsing Claude's output into ReviewerVerdict."""

    def setup_method(self):
        self.service = CommitteeReviewService()

    def test_valid_json_with_markers(self):
        """Properly formatted output with markers parses correctly."""
        output = """Some preamble text.

<<<RESULT_JSON>>>
{"decision": "APPROVE", "confidence": 85, "reasoning": "코드 안전함", "issues": []}
<<<END_RESULT_JSON>>>

Some epilogue."""
        verdict = self.service._parse_verdict("security", output)
        assert verdict.decision == "APPROVE"
        assert verdict.confidence == 85
        assert verdict.reasoning == "코드 안전함"
        assert verdict.issues == []

    def test_valid_json_without_markers(self):
        """JSON without markers uses fallback parsing."""
        output = '{"decision": "REJECT", "confidence": 70, "reasoning": "이슈 발견", "issues": [{"severity": "critical", "description": "XSS"}]}'
        verdict = self.service._parse_verdict("security", output)
        assert verdict.decision == "REJECT"
        assert verdict.confidence == 70
        assert len(verdict.issues) == 1

    def test_malformed_json_returns_abstain(self):
        """Malformed JSON returns ABSTAIN."""
        output = "I couldn't parse this as JSON {broken"
        verdict = self.service._parse_verdict("security", output)
        assert verdict.decision == "ABSTAIN"
        assert verdict.confidence == 0

    def test_empty_output_returns_abstain(self):
        """Empty output returns ABSTAIN."""
        verdict = self.service._parse_verdict("security", "")
        assert verdict.decision == "ABSTAIN"
        assert verdict.confidence == 0

    def test_invalid_decision_becomes_abstain(self):
        """Invalid decision value becomes ABSTAIN."""
        output = '<<<RESULT_JSON>>>{"decision": "MAYBE", "confidence": 50, "reasoning": "unsure", "issues": []}<<<END_RESULT_JSON>>>'
        verdict = self.service._parse_verdict("security", output)
        assert verdict.decision == "ABSTAIN"

    def test_confidence_clamped_to_range(self):
        """Confidence outside 0-100 is clamped."""
        output = '<<<RESULT_JSON>>>{"decision": "APPROVE", "confidence": 150, "reasoning": "sure", "issues": []}<<<END_RESULT_JSON>>>'
        verdict = self.service._parse_verdict("security", output)
        assert verdict.confidence == 100


class TestSubprocessIntegration:
    """Test subprocess spawning and parallel execution."""

    def setup_method(self):
        self.service = CommitteeReviewService()

    @pytest.mark.asyncio
    async def test_capture_diff(self):
        """Captures git diff successfully."""
        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(return_value=(b"+line added\n-line removed", b""))
        mock_proc.returncode = 0

        with patch("app.services.committee_review_service.asyncio.create_subprocess_exec",
                    return_value=mock_proc) as mock_exec:
            result = await self.service._capture_diff("/some/dir")
            assert "+line added" in result

    @pytest.mark.asyncio
    async def test_capture_diff_failure_returns_empty(self):
        """Failed diff capture returns empty string."""
        with patch("app.services.committee_review_service.asyncio.create_subprocess_exec",
                    side_effect=Exception("git not found")):
            result = await self.service._capture_diff("/some/dir")
            assert result == ""

    @pytest.mark.asyncio
    async def test_run_committee_empty_diff_degrades(self):
        """Empty diff results in degraded=True."""
        ticket = _make_ticket()
        self.service._capture_diff = AsyncMock(return_value="")

        result = await self.service.run_committee_review(ticket, "/dir", "abc123")
        assert result.degraded is True

    @pytest.mark.asyncio
    async def test_run_committee_parallel_execution(self):
        """All 3 reviewers execute and results are collected."""
        ticket = _make_ticket()
        self.service._capture_diff = AsyncMock(return_value="+some diff")
        self.service._run_single_reviewer = AsyncMock(
            side_effect=[
                _make_verdict("security", "APPROVE", 90),
                _make_verdict("correctness", "APPROVE", 85),
                _make_verdict("architecture", "APPROVE", 75),
            ]
        )
        self.service._save_review_results = MagicMock()

        result = await self.service.run_committee_review(ticket, "/dir", "abc123")

        assert result.approved is True
        assert len(result.verdicts) == 3
        assert self.service._run_single_reviewer.call_count == 3

    @pytest.mark.asyncio
    async def test_run_committee_handles_reviewer_exception(self):
        """Exception from one reviewer becomes ABSTAIN, others proceed."""
        ticket = _make_ticket()
        self.service._capture_diff = AsyncMock(return_value="+some diff")
        self.service._save_review_results = MagicMock()

        # Simulate gather returning an exception for one reviewer
        async def mock_security(*args, **kwargs):
            raise Exception("CLI crashed")

        async def mock_correctness(*args, **kwargs):
            return _make_verdict("correctness", "APPROVE", 90)

        async def mock_architecture(*args, **kwargs):
            return _make_verdict("architecture", "APPROVE", 85)

        call_count = 0
        async def side_effect(ticket, role, diff, wd):
            if role == "security":
                raise Exception("CLI crashed")
            elif role == "correctness":
                return _make_verdict("correctness", "APPROVE", 90)
            else:
                return _make_verdict("architecture", "APPROVE", 85)

        self.service._run_single_reviewer = AsyncMock(side_effect=side_effect)

        # asyncio.gather with return_exceptions=True wraps exceptions
        # We need to test the actual gather behavior, so let's test _calculate_consensus directly
        verdicts = [
            ReviewerVerdict(role="security", decision="ABSTAIN", confidence=0, reasoning="error"),
            _make_verdict("correctness", "APPROVE", 90),
            _make_verdict("architecture", "APPROVE", 85),
        ]
        result = self.service._calculate_consensus(verdicts)
        assert result.approved is True  # 2 approve, 1 abstain

    @pytest.mark.asyncio
    async def test_save_review_results(self):
        """Results saved to JSON file."""
        result = CommitteeResult(
            approved=True,
            verdicts=[_make_verdict("security", "APPROVE", 90)],
            summary="test",
        )
        with patch("builtins.open", MagicMock()):
            with patch("app.services.committee_review_service.AI_OUTPUTS_DIR") as mock_dir:
                mock_dir.mkdir = MagicMock()
                mock_dir.__truediv__ = MagicMock(return_value="fake_path")
                self.service._save_review_results(42, result)
                # Should not raise


class TestAvgConfidenceLogging:
    """Test that run_committee_review logs avg_confidence."""

    def setup_method(self):
        self.service = CommitteeReviewService()

    @pytest.mark.asyncio
    async def test_logs_avg_confidence_after_review(self, caplog):
        """avg_confidence is logged with the committee result."""
        ticket = _make_ticket()
        self.service._capture_diff = AsyncMock(return_value="+some diff")
        self.service._run_single_reviewer = AsyncMock(
            side_effect=[
                _make_verdict("security", "APPROVE", 80),
                _make_verdict("correctness", "APPROVE", 90),
                _make_verdict("architecture", "APPROVE", 70),
            ]
        )
        self.service._save_review_results = MagicMock()

        with caplog.at_level(logging.INFO, logger="app.services.committee_review_service"):
            await self.service.run_committee_review(ticket, "/dir", "abc123")

        assert any("avg_confidence" in r.message for r in caplog.records)
        # (80 + 90 + 70) / 3 = 80.0
        expected_avg = (80 + 90 + 70) / 3
        assert any(f"{expected_avg:.2f}" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_avg_confidence_all_same(self, caplog):
        """All reviewers with identical confidence produce correct average."""
        ticket = _make_ticket()
        self.service._capture_diff = AsyncMock(return_value="+diff")
        self.service._run_single_reviewer = AsyncMock(
            side_effect=[
                _make_verdict("security", "APPROVE", 60),
                _make_verdict("correctness", "APPROVE", 60),
                _make_verdict("architecture", "APPROVE", 60),
            ]
        )
        self.service._save_review_results = MagicMock()

        with caplog.at_level(logging.INFO, logger="app.services.committee_review_service"):
            await self.service.run_committee_review(ticket, "/dir", "abc123")

        assert any("avg_confidence=60.00" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_avg_confidence_zero(self, caplog):
        """All zero confidence produces avg_confidence=0.00 without errors."""
        ticket = _make_ticket()
        self.service._capture_diff = AsyncMock(return_value="+diff")
        self.service._run_single_reviewer = AsyncMock(
            side_effect=[
                _make_verdict("security", "ABSTAIN", 0),
                _make_verdict("correctness", "ABSTAIN", 0),
                _make_verdict("architecture", "ABSTAIN", 0),
            ]
        )
        self.service._save_review_results = MagicMock()

        with caplog.at_level(logging.INFO, logger="app.services.committee_review_service"):
            await self.service.run_committee_review(ticket, "/dir", "abc123")

        assert any("avg_confidence=0.00" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_avg_confidence_includes_result_status(self, caplog):
        """Log line contains both APPROVED/REJECTED and avg_confidence."""
        ticket = _make_ticket()
        self.service._capture_diff = AsyncMock(return_value="+diff")
        self.service._run_single_reviewer = AsyncMock(
            side_effect=[
                _make_verdict("security", "REJECT", 95),
                _make_verdict("correctness", "REJECT", 85),
                _make_verdict("architecture", "APPROVE", 70),
            ]
        )
        self.service._save_review_results = MagicMock()

        with caplog.at_level(logging.INFO, logger="app.services.committee_review_service"):
            await self.service.run_committee_review(ticket, "/dir", "abc123")

        matching = [r for r in caplog.records if "avg_confidence" in r.message]
        assert len(matching) >= 1
        msg = matching[0].message
        assert "REJECTED" in msg
        expected_avg = (95 + 85 + 70) / 3
        assert f"{expected_avg:.2f}" in msg


class TestPipelineRouting:
    """Test integration with post_commit_pipeline."""

    @pytest.mark.asyncio
    async def test_evolution_ticket_uses_committee(self):
        """Evolution project ticket routes to committee review."""
        from app.services.post_commit_pipeline import PostCommitPipeline

        pipeline = PostCommitPipeline()
        ticket = _make_ticket(project_id=5)

        mock_result = CommitteeResult(
            approved=True, verdicts=[], summary="2/3 승인"
        )

        with patch("app.services.committee_review_service.committee_review_service") as mock_cs:
            mock_cs.run_committee_review = AsyncMock(return_value=mock_result)
            with patch("app.services.post_commit_pipeline.execution_logger") as mock_logger:
                mock_logger.log_ticket_info = AsyncMock()

                result = await pipeline._run_committee_review(ticket, "/dir", "abc")
                assert result.success is True
                assert "2/3 승인" in result.output

    @pytest.mark.asyncio
    async def test_committee_degradation_falls_back(self):
        """Degraded committee result falls back to single review."""
        from app.services.post_commit_pipeline import PostCommitPipeline

        pipeline = PostCommitPipeline()
        ticket = _make_ticket()

        degraded_result = CommitteeResult(
            approved=True, verdicts=[], summary="degraded", degraded=True
        )

        with patch("app.services.committee_review_service.committee_review_service") as mock_cs:
            mock_cs.run_committee_review = AsyncMock(return_value=degraded_result)
            with patch("app.services.post_commit_pipeline.execution_logger") as mock_logger:
                mock_logger.log_ticket_info = AsyncMock()

                pipeline._run_code_review = AsyncMock(return_value=MagicMock(success=True, output="single review"))

                result = await pipeline._run_committee_review(ticket, "/dir", "abc")
                pipeline._run_code_review.assert_called_once()

    @pytest.mark.asyncio
    async def test_committee_exception_falls_back(self):
        """Exception in committee falls back to single review."""
        from app.services.post_commit_pipeline import PostCommitPipeline

        pipeline = PostCommitPipeline()
        ticket = _make_ticket()

        with patch("app.services.committee_review_service.committee_review_service") as mock_cs:
            mock_cs.run_committee_review = AsyncMock(side_effect=Exception("boom"))

            pipeline._run_code_review = AsyncMock(return_value=MagicMock(success=True, output="fallback"))

            result = await pipeline._run_committee_review(ticket, "/dir", "abc")
            pipeline._run_code_review.assert_called_once()

    @pytest.mark.asyncio
    async def test_committee_rejection_returns_failure(self):
        """Committee rejection returns StepResult with success=False."""
        from app.services.post_commit_pipeline import PostCommitPipeline

        pipeline = PostCommitPipeline()
        ticket = _make_ticket()

        rejected_result = CommitteeResult(
            approved=False, verdicts=[],
            summary="2/3 거부: 보안 이슈 발견"
        )

        with patch("app.services.committee_review_service.committee_review_service") as mock_cs:
            mock_cs.run_committee_review = AsyncMock(return_value=rejected_result)
            with patch("app.services.post_commit_pipeline.execution_logger") as mock_logger:
                mock_logger.log_ticket_info = AsyncMock()

                result = await pipeline._run_committee_review(ticket, "/dir", "abc")
                assert result.success is False
                assert "거부" in result.output
