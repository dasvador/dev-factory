"""
Tests for persistent error detection in Claude CLI responses.

Verifies that rate limit and authentication errors from Claude CLI stdout
are properly detected and handled as non-retryable failures.

Root cause: Claude CLI returns error messages (rate limit, auth) in stdout
with returncode=1, but the code was only logging stderr (which was empty),
losing the actual error information and causing pointless rapid retries.
"""

import pytest
from unittest.mock import AsyncMock, patch, MagicMock

from app.services.claude_service import (
    ClaudeService,
    ClaudeRateLimitError,
    ClaudeAuthError,
    ClaudeCLIPersistentError,
    _detect_persistent_error,
)


class TestDetectPersistentError:
    """Tests for the _detect_persistent_error helper function."""

    def test_detects_rate_limit_from_stdout(self):
        """Rate limit message in stdout should return ClaudeRateLimitError."""
        error = _detect_persistent_error(
            "You've hit your limit · resets 2am (Asia/Seoul)", ""
        )
        assert isinstance(error, ClaudeRateLimitError)

    def test_detects_rate_limit_case_insensitive(self):
        """Rate limit detection should be case-insensitive."""
        error = _detect_persistent_error(
            "you've HIT YOUR LIMIT · resets Apr 8, 10am", ""
        )
        assert isinstance(error, ClaudeRateLimitError)

    def test_detects_rate_limit_in_stderr(self):
        """Rate limit message in stderr should also be detected."""
        error = _detect_persistent_error(
            "", "Error: rate limit exceeded"
        )
        assert isinstance(error, ClaudeRateLimitError)

    def test_detects_too_many_requests(self):
        """'Too many requests' pattern should be detected as rate limit."""
        error = _detect_persistent_error(
            "Too many requests, please try again later", ""
        )
        assert isinstance(error, ClaudeRateLimitError)

    def test_detects_auth_error_not_logged_in(self):
        """'Not logged in' message should return ClaudeAuthError."""
        error = _detect_persistent_error(
            "Not logged in · Please run /login", ""
        )
        assert isinstance(error, ClaudeAuthError)

    def test_detects_auth_error_case_insensitive(self):
        """Auth error detection should be case-insensitive."""
        error = _detect_persistent_error(
            "NOT LOGGED IN · Please run /login", ""
        )
        assert isinstance(error, ClaudeAuthError)

    def test_detects_authentication_required(self):
        """'Authentication required' pattern should be detected."""
        error = _detect_persistent_error(
            "Authentication required: token expired", ""
        )
        assert isinstance(error, ClaudeAuthError)

    def test_detects_unauthorized(self):
        """'Unauthorized' pattern should be detected."""
        error = _detect_persistent_error(
            "", "Unauthorized access"
        )
        assert isinstance(error, ClaudeAuthError)

    def test_returns_none_for_generic_error(self):
        """Generic errors should return None (allow retry)."""
        error = _detect_persistent_error(
            "Internal server error", "Something went wrong"
        )
        assert error is None

    def test_returns_none_for_empty_output(self):
        """Empty output should return None (transient failure)."""
        error = _detect_persistent_error("", "")
        assert error is None

    def test_returns_none_for_normal_output(self):
        """Normal CLI output should not trigger error detection."""
        error = _detect_persistent_error(
            "Task completed successfully. Modified 3 files.", ""
        )
        assert error is None

    def test_rate_limit_takes_precedence_over_auth(self):
        """When both patterns present, rate limit should be detected first."""
        error = _detect_persistent_error(
            "You've hit your limit. Not logged in.", ""
        )
        assert isinstance(error, ClaudeRateLimitError)

    def test_persistent_error_hierarchy(self):
        """All persistent errors should be subclass of ClaudeCLIPersistentError."""
        assert issubclass(ClaudeRateLimitError, ClaudeCLIPersistentError)
        assert issubclass(ClaudeAuthError, ClaudeCLIPersistentError)

    def test_detects_plan_limit_with_model_name(self):
        """The plan-limit message embeds the model name (Sonnet/Opus) between
        'your' and 'limit'; the fixed substring missed it but the regex must catch it.
        This is the exact message that left tickets/questions stuck as COMPLETED."""
        for msg in [
            "You've hit your Sonnet limit · resets 9pm (Asia/Seoul)",
            "You've hit your Opus limit · resets 3am",
            "You've hit your usage limit",
            "Claude usage limit reached",
            "5-hour limit reached · resets 10pm",
        ]:
            error = _detect_persistent_error(msg, "")
            assert isinstance(error, ClaudeRateLimitError), f"missed: {msg}"

    def test_no_false_positive_on_feature_work_summary(self):
        """A genuine work summary that merely mentions limits as a feature must
        NOT be misclassified as a rate-limit error."""
        for msg in [
            "Implemented the rate-limiting middleware. The per-user limit is configurable.",
            "Added a hit counter and a daily upload limit to the dashboard.",
            "Fixed the bug where the file-size limit was not enforced.",
        ]:
            assert _detect_persistent_error(msg, "") is None, f"false positive: {msg}"


class TestSuccessExitWithLimitMessage:
    """The Claude CLI prints the plan-limit notice to stdout and exits 0
    (status='success'). _run_phase_via_pty must downgrade that to a failure so the
    message isn't returned as a real work summary / answer."""

    @pytest.fixture
    def claude_service(self):
        return ClaudeService()

    def _fake_result(self, output_text, status="success"):
        result = MagicMock()
        result.status = status
        result.output_text = output_text
        result.failure_reason = None
        return result

    @pytest.mark.asyncio
    async def test_success_with_limit_message_downgraded(self, claude_service):
        from app.services.claude_pty_runtime import PTYPhaseSession
        fake = self._fake_result("You've hit your Sonnet limit · resets 9pm (Asia/Seoul)")
        with patch.object(PTYPhaseSession, "run", AsyncMock(return_value=fake)):
            result = await claude_service._run_phase_via_pty(
                phase_name="answer_project_question",
                prompt="hi",
                model="sonnet",
                cwd="/tmp",
                session_key="t1",
            )
        assert result.status != "success"
        assert result.failure_reason  # populated from the limit message

    @pytest.mark.asyncio
    async def test_success_with_real_output_untouched(self, claude_service):
        from app.services.claude_pty_runtime import PTYPhaseSession
        fake = self._fake_result("Implemented the feature and added tests. No issues.")
        with patch.object(PTYPhaseSession, "run", AsyncMock(return_value=fake)):
            result = await claude_service._run_phase_via_pty(
                phase_name="execute_ticket",
                prompt="hi",
                model="sonnet",
                cwd="/tmp",
                session_key="t2",
            )
        assert result.status == "success"


def _pty_result(*, output, status="success", raw=""):
    """Build a fake PTYPhaseResult. The Claude CLI prints the limit/auth notice to
    stdout; for the plan-limit case it exits 0 (status='success'), for auth it exits
    non-zero (status='error')."""
    result = MagicMock()
    result.status = status
    result.output_text = output
    result.raw_output_text = raw
    result.marker_payload = None
    result.failure_reason = None
    result.timed_out = False
    result.idle_timed_out = False
    result.session_id = "s"
    result.phase_name = "p"
    result.exit_code = 0 if status == "success" else 1
    return result


class TestRunClaudePersistentErrors:
    """_run_claude must surface persistent errors via the PTY runtime (current arch)."""

    @pytest.fixture
    def claude_service(self):
        return ClaudeService()

    @pytest.mark.asyncio
    async def test_run_claude_raises_rate_limit_error(self, claude_service):
        """Plan-limit message on a success exit (status=success) must still raise."""
        from app.services.claude_pty_runtime import PTYPhaseSession
        fake = _pty_result(
            output="You've hit your Sonnet limit · resets 9pm (Asia/Seoul)",
            status="success",
        )
        with patch.object(PTYPhaseSession, "run", AsyncMock(return_value=fake)):
            with pytest.raises(ClaudeRateLimitError):
                await claude_service._run_claude("test prompt")

    @pytest.mark.asyncio
    async def test_run_claude_raises_auth_error(self, claude_service):
        """_run_claude should raise ClaudeAuthError on auth failure."""
        from app.services.claude_pty_runtime import PTYPhaseSession
        fake = _pty_result(
            output="Not logged in · Please run /login",
            status="error",
        )
        with patch.object(PTYPhaseSession, "run", AsyncMock(return_value=fake)):
            with pytest.raises(ClaudeAuthError):
                await claude_service._run_claude("test prompt")

    @pytest.mark.asyncio
    async def test_run_claude_returns_empty_for_generic_error(self, claude_service):
        """_run_claude should return empty string for non-persistent errors."""
        from app.services.claude_pty_runtime import PTYPhaseSession
        fake = _pty_result(output="", status="error", raw="Some generic error")
        with patch.object(PTYPhaseSession, "run", AsyncMock(return_value=fake)):
            result = await claude_service._run_claude("test prompt")
            assert result == ""
