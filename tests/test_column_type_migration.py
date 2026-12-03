"""Tests for the column-type widening migration (app/models/database.py).

Why this exists: `project_specs.spec_markdown` was TEXT — 65,535 **bytes**, not characters.
A Japanese/Korean spec runs ~3 bytes/char, so the real document (project 80 hit 65,530 bytes)
outgrew the column. A non-strict MySQL (alpha) silently TRUNCATED it — the 개발·운영 부록 tail
was being thrown away on every save, with no error anywhere. A strict MySQL (local) raised
1406 and failed generation instead. Both are data loss; MEDIUMTEXT (16 MB) is the fix.

`_ensure_columns` can only ADD columns, so widening needs its own idempotent hook.
"""

import pytest

from app.models.database import _COLUMN_TYPE_MIGRATIONS, _ensure_column_types


class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar(self):
        return self._value


class _FakeConn:
    """Records exec_driver_sql calls; answers the DATA_TYPE probe with `current_type`."""

    def __init__(self, current_type):
        self.current_type = current_type
        self.statements = []

    async def exec_driver_sql(self, sql, params=None):
        self.statements.append(sql)
        if "information_schema" in sql:
            return _FakeResult(self.current_type)
        return _FakeResult(None)

    @property
    def alters(self):
        return [s for s in self.statements if s.startswith("ALTER TABLE")]


def test_spec_markdown_is_scheduled_for_widening():
    assert ("project_specs", "spec_markdown", "mediumtext", "MEDIUMTEXT NULL") in _COLUMN_TYPE_MIGRATIONS


@pytest.mark.asyncio
async def test_widens_a_text_column():
    conn = _FakeConn("text")
    await _ensure_column_types(conn)
    assert conn.alters == ["ALTER TABLE project_specs MODIFY COLUMN `spec_markdown` MEDIUMTEXT NULL"]


@pytest.mark.asyncio
async def test_is_idempotent_when_already_widened():
    conn = _FakeConn("mediumtext")
    await _ensure_column_types(conn)
    assert conn.alters == []  # already MEDIUMTEXT → no ALTER on every boot


@pytest.mark.asyncio
async def test_missing_column_is_skipped():
    """Column not there yet (fresh DB, create_all makes it) → probe returns None, no ALTER."""
    conn = _FakeConn(None)
    await _ensure_column_types(conn)
    assert conn.alters == []


@pytest.mark.asyncio
async def test_failure_does_not_raise():
    """A migration failure must never block server startup."""
    class _Boom(_FakeConn):
        async def exec_driver_sql(self, sql, params=None):
            raise RuntimeError("connection lost")

    await _ensure_column_types(_Boom("text"))  # must not raise
