"""GET /api/tickets/{id}/deployment — 그 티켓의 최신 배포 기록(슬랙 🚀 알림이 읽는다)."""
from datetime import datetime

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.tickets import get_ticket_deployment
from app.models import Deployment


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        await conn.run_sync(Deployment.__table__.create)
    m = async_sessionmaker(engine, expire_on_commit=False)
    async with m() as s:
        yield s
    await engine.dispose()


@pytest.mark.asyncio
async def test_returns_the_latest_deploy_of_that_ticket(db):
    db.add_all([
        Deployment(id=1, ticket_id=5, project_id=206, commit_hash="aaa", status="FAILED",
                   error_message="port busy", payload={"type": "web"}),
        Deployment(id=2, ticket_id=5, project_id=206, commit_hash="aaa", status="SUCCEEDED",
                   deploy_url="http://localhost:4000", finished_at=datetime(2026, 10, 24, 1, 0)),
        Deployment(id=3, ticket_id=6, project_id=206, commit_hash="bbb", status="RUNNING"),
    ])
    await db.commit()
    d = await get_ticket_deployment(5, db)
    assert (d["id"], d["status"], d["deploy_url"]) == (2, "SUCCEEDED", "http://localhost:4000")
    assert d["finished_at"] == "2026-10-24T01:00:00"
    assert (await get_ticket_deployment(6, db))["status"] == "RUNNING"


@pytest.mark.asyncio
async def test_a_ticket_without_a_deploy_is_404(db):
    with pytest.raises(HTTPException) as e:
        await get_ticket_deployment(99, db)
    assert e.value.status_code == 404
