"""Tests for P2: a bug/spec ticket that produces no file change must FAIL, not
silently complete.

Root cause of the repeated "fixed" bug-ticket loop: a ticket whose AI run wrote
a work summary but changed zero files was marked COMPLETED (success=True) with no
commit. This guards the category → should-fail mapping.
"""

from app.models import TicketCategory, Ticket
from app.models.database import _COLUMN_MIGRATIONS
from app.services.ticket_executor import TicketExecutor, NO_CODE_CHANGE_KIND, _NO_CHANGE_ESCALATION


class TestNoChangeRequiresFailure:
    def test_bug_no_change_fails(self):
        assert TicketExecutor._no_change_requires_failure(TicketCategory.BUG) is True

    def test_spec_no_change_fails(self):
        assert TicketExecutor._no_change_requires_failure(TicketCategory.SPEC) is True

    def test_db_operation_no_change_does_not_fail(self):
        # db_operation is routed away from the code-commit path; keep pass-through.
        assert TicketExecutor._no_change_requires_failure(TicketCategory.DB_OPERATION) is False

    def test_all_categories_covered(self):
        # Every category must have a defined verdict (no exception raised).
        for cat in TicketCategory:
            assert isinstance(TicketExecutor._no_change_requires_failure(cat), bool)


class TestNoCodeChangeMarkerWiring:
    """Alternative A: the no_code_change carve-out relies on a STABLE structured
    marker (Ticket.failure_kind), not failure_reason string matching. These guard
    the pieces that must stay wired together, so the carve-out can't silently rot.
    """

    def test_marker_constant_value(self):
        assert NO_CODE_CHANGE_KIND == "no_code_change"

    def test_ticket_model_has_failure_kind_column(self):
        assert hasattr(Ticket, "failure_kind")
        assert "failure_kind" in Ticket.__table__.columns

    def test_failure_kind_column_migration_registered(self):
        # The column must be in the idempotent startup migration so existing DBs get it.
        tables_cols = {(t, c) for (t, c, _ddl) in _COLUMN_MIGRATIONS}
        assert ("tickets", "failure_kind") in tables_cols


class TestForcedRetryDirective:
    """① The forced-retry directive must demand proof-or-fix WITHOUT ordering a
    fabricated change (which would break working code)."""

    def test_directive_is_a_description_addendum(self):
        # Appended to ticket.description, so it must start as a section break.
        assert _NO_CHANGE_ESCALATION.startswith("\n\n#")

    def test_directive_demands_evidence_not_blind_change(self):
        # Must forbid invented changes and require file/line-cited reasoning.
        assert "발명 금지" in _NO_CHANGE_ESCALATION
        assert "정적 판단 금지" in _NO_CHANGE_ESCALATION
        # Must NOT contain an unconditional "you must change code" order.
        assert "무조건" not in _NO_CHANGE_ESCALATION
