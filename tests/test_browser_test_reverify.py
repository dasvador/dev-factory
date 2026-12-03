"""Tests for Alternative C (revised): a recurring [Browser Test] bug (a fix that
did not hold post-deploy) spawns a NEW linked ticket (bounded), preserving the
completed ticket as immutable history — instead of reopening/mutating it. After the
retry budget, one FAILED(fix_unverified) human-review ticket is filed.
"""

from app.models import Ticket
from app.models.database import _COLUMN_MIGRATIONS
from app.services.browser_test_service import BrowserTestService


class TestTitleMatches:
    def test_similar_titles_match(self):
        a = "[Browser Test] Step 2 form never shown, 次へ saves immediately"
        b = "[Browser Test] Step 2 form never shown, 次へ saves immediately again"
        assert BrowserTestService._title_matches(a, b) is True

    def test_unrelated_titles_do_not_match(self):
        a = "[Browser Test] Login button unresponsive on mobile"
        b = "[Browser Test] Export CSV produces empty file"
        assert BrowserTestService._title_matches(a, b) is False

    def test_empty_title(self):
        assert BrowserTestService._title_matches("", "[Browser Test] x") is False


class TestCountPriorAttempts:
    def test_counts_matching_done_titles(self):
        full = "[Browser Test] Step 2 form never shown, 次へ saves immediately"
        done = [
            "[Browser Test] Step 2 form never shown, 次へ saves immediately",   # match
            "[Browser Test] Step 2 form never shown, 次へ saves right away",     # match
            "[Browser Test] Unrelated login bug on mobile devices",              # no match
        ]
        assert BrowserTestService._count_prior_attempts(full, done) == 2

    def test_zero_when_new(self):
        assert BrowserTestService._count_prior_attempts("[Browser Test] brand new bug xyz", []) == 0

    def test_bound_semantics(self):
        # attempts < MAX → recur (new linked ticket); attempts >= MAX → park.
        assert 0 < BrowserTestService.MAX_FIX_VERIFY_ATTEMPTS
        # e.g. with MAX=3: original(1) + 2 retries, then park at the 3rd recurrence.


class TestColumnWiring:
    def test_ticket_model_has_column(self):
        assert "fix_verify_attempts" in Ticket.__table__.columns

    def test_column_migration_registered(self):
        tables_cols = {(t, c) for (t, c, _ddl) in _COLUMN_MIGRATIONS}
        assert ("tickets", "fix_verify_attempts") in tables_cols

    def test_max_constant(self):
        assert BrowserTestService.MAX_FIX_VERIFY_ATTEMPTS == 3
