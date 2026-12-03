"""Tests for app.api.auth._record_admin_user (admin_users upsert on login)."""

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.pool import StaticPool
from unittest.mock import patch

from app.models import AdminUser
import app.api.auth as auth


@pytest_asyncio.fixture
async def sessionmaker_sqlite():
    """In-memory SQLite (shared single connection) with just the admin_users table."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(AdminUser.__table__.create)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    yield maker
    await engine.dispose()


async def _all_rows(maker):
    async with maker() as db:
        return (await db.execute(select(AdminUser))).scalars().all()


@pytest.mark.asyncio
async def test_inserts_new_user(sessionmaker_sqlite):
    with patch.object(auth, "async_session_maker", sessionmaker_sqlite):
        await auth._record_admin_user("sub-123", "alice@example.com")
    rows = await _all_rows(sessionmaker_sqlite)
    assert len(rows) == 1
    assert rows[0].google_sub == "sub-123"
    assert rows[0].email == "alice@example.com"


@pytest.mark.asyncio
async def test_idempotent_same_sub(sessionmaker_sqlite):
    with patch.object(auth, "async_session_maker", sessionmaker_sqlite):
        await auth._record_admin_user("sub-123", "alice@example.com")
        await auth._record_admin_user("sub-123", "alice@example.com")
    rows = await _all_rows(sessionmaker_sqlite)
    assert len(rows) == 1  # no duplicate row for the same Google sub


@pytest.mark.asyncio
async def test_updates_email_on_revisit(sessionmaker_sqlite):
    with patch.object(auth, "async_session_maker", sessionmaker_sqlite):
        await auth._record_admin_user("sub-123", "old@example.com")
        await auth._record_admin_user("sub-123", "new@example.com")
    rows = await _all_rows(sessionmaker_sqlite)
    assert len(rows) == 1
    assert rows[0].email == "new@example.com"


@pytest.mark.asyncio
async def test_empty_sub_is_noop(sessionmaker_sqlite):
    with patch.object(auth, "async_session_maker", sessionmaker_sqlite):
        await auth._record_admin_user("", "alice@example.com")
    rows = await _all_rows(sessionmaker_sqlite)
    assert len(rows) == 0
