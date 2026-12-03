"""/llm — the LLM gateway's ledger as a screen, and its link to a ticket's Langfuse trace."""
import io
import json

import pytest
from fastapi import HTTPException

from app.api import admin
from app.services import llm_trace

KEYS = {"LANGFUSE_HOST": "http://lf.local:3000/", "LANGFUSE_PUBLIC_KEY": "pk", "LANGFUSE_SECRET_KEY": "sk"}


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    monkeypatch.setattr(llm_trace, "_project_id_cache", {})


def test_the_window_is_bounded():
    assert admin._hours(1) == 1 and admin._hours(24 * 90) == 24 * 90
    for bad in (0, -5, 24 * 90 + 1):
        with pytest.raises(HTTPException):
            admin._hours(bad)


def test_no_trace_link_when_tracing_is_off():
    assert llm_trace.ticket_trace_url(7, {}) is None
    assert llm_trace.ticket_trace_url(None, KEYS) is None


def _langfuse(monkeypatch, traces_with_spans):
    seen = []

    def urlopen(req, timeout=None):
        seen.append(req.full_url)
        if req.full_url.endswith("/api/public/projects"):
            return io.BytesIO(json.dumps({"data": [{"id": "dev-factory"}]}).encode())
        trace = req.full_url.split("traceId=")[1].split("&")[0]
        return io.BytesIO(json.dumps({"data": [{"id": "o1"}] if trace in traces_with_spans else []}).encode())
    monkeypatch.setattr(llm_trace.urllib.request, "urlopen", urlopen)
    return seen


def test_the_link_points_at_the_tickets_one_trace(monkeypatch):
    t42 = llm_trace.trace_id_for(42, "factory")
    seen = _langfuse(monkeypatch, {t42, llm_trace.trace_id_for(43, "factory")})
    assert llm_trace.ticket_trace_url(42, KEYS) == f"http://lf.local:3000/project/dev-factory/traces/{t42}"
    assert seen == ["http://lf.local:3000/api/public/projects",
                    f"http://lf.local:3000/api/public/v2/observations?traceId={t42}&limit=1"]
    llm_trace.ticket_trace_url(43, KEYS)
    assert sum(u.endswith("/projects") for u in seen) == 1     # the project id is cached per host


def test_no_link_to_an_empty_trace(monkeypatch):
    """Review: a ticket whose calls ran while Langfuse was down got a link to an empty trace."""
    _langfuse(monkeypatch, set())
    assert llm_trace.ticket_trace_url(42, KEYS) is None


def test_an_unreachable_langfuse_gives_no_link_and_is_asked_again(monkeypatch):
    calls = []

    def down(req, timeout=None):
        calls.append(1)
        raise OSError("connection refused")
    monkeypatch.setattr(llm_trace.urllib.request, "urlopen", down)
    assert llm_trace.ticket_trace_url(42, KEYS) is None
    assert llm_trace.ticket_trace_url(42, KEYS) is None
    assert len(calls) == 2                                 # a failure is not cached


def test_the_page_is_served_and_linked_from_the_nav():
    from fastapi.testclient import TestClient
    from app.main import app
    page = TestClient(app).get("/llm")                     # no lifespan: no scheduler, no DB
    assert page.status_code == 200
    assert "/static/js/llm_calls.js" in page.text and 'href="/llm"' in page.text


# --- the SQL itself, on a throwaway schema (review: the endpoints' SQL was never executed) ---------
# Runs only with FACTORY_TEST_MYSQL_PASSWORD (and optional _HOST/_USER/_PORT), like the other real-DB
# tests — the suite points MYSQL_* at a fake password on purpose (conftest).
_SCHEMA = "factory_llm_calls_page_test"


def _real_mysql():
    import os
    pw = os.environ.get("FACTORY_TEST_MYSQL_PASSWORD")
    if not pw:
        pytest.skip("FACTORY_TEST_MYSQL_PASSWORD not set (real MySQL test)")
    return dict(host=os.environ.get("FACTORY_TEST_MYSQL_HOST", "127.0.0.1"),
                port=int(os.environ.get("FACTORY_TEST_MYSQL_PORT", "3306")),
                user=os.environ.get("FACTORY_TEST_MYSQL_USER", "root"), password=pw)


def test_the_ledger_queries_on_real_mysql(monkeypatch):
    import asyncio
    from urllib.parse import quote_plus

    import aiomysql
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    cfg = _real_mysql()
    monkeypatch.setattr(llm_trace, "ticket_trace_url", lambda tid: None)

    async def run():
        conn = await aiomysql.connect(**cfg, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute(f"DROP DATABASE IF EXISTS `{_SCHEMA}`")
            await cur.execute(f"CREATE DATABASE `{_SCHEMA}`")
            await cur.execute(f"USE `{_SCHEMA}`")
            await cur.execute("CREATE TABLE projects (id INT PRIMARY KEY, name VARCHAR(50))")
            await cur.execute("CREATE TABLE tickets (id INT PRIMARY KEY, title VARCHAR(100), "
                              "status VARCHAR(20), project_id INT)")
            await cur.execute(
                "CREATE TABLE llm_calls (id INT AUTO_INCREMENT PRIMARY KEY, channel VARCHAR(16), "
                "phase_name VARCHAR(80), ticket_id INT, project_id INT, model VARCHAR(64), worker_id VARCHAR(64), "
                "status VARCHAR(20), failure_kind VARCHAR(40), failure_reason TEXT, input_tokens INT, "
                "output_tokens INT, cost_usd FLOAT, num_turns INT, started_at DATETIME, duration_ms INT, "
                "lease_expires_at DATETIME)")
            await cur.execute("INSERT INTO projects VALUES (1, 'memo')")
            await cur.execute("INSERT INTO tickets VALUES (10, 'add tags', 'COMPLETED', 1)")
            rows = [  # phase, ticket, status, kind, cost, ms, started (hours ago), lease (minutes from now)
                ("execute_ticket", 10, "success", None, 1.5, 60000, 1, None),
                ("execute_ticket", 10, "failed", "timeout", 0.5, 1000, 2, None),
                ("execute_ticket", 11, "running", None, None, None, 3, -30),      # abandoned
                ("execute_ticket", 12, "running", None, None, None, 0, 30),       # in flight
                ("summarize", None, "rate_limited", "rate_limit", None, 200, 1, None),
                ("summarize", 10, "success", None, 0.25, 3000, 30, None),         # outside 24h
            ]
            for ph, tid, st, kind, cost, ms, ago, lease in rows:
                await cur.execute(
                    "INSERT INTO llm_calls (channel, phase_name, ticket_id, status, failure_kind, failure_reason, "
                    "cost_usd, duration_ms, started_at, lease_expires_at) VALUES ('cli', %s, %s, %s, %s, %s, %s, %s, "
                    "DATE_SUB(NOW(), INTERVAL %s HOUR), "
                    "IF(%s IS NULL, NULL, DATE_ADD(NOW(), INTERVAL %s MINUTE)))",
                    (ph, tid, st, kind, "<b>boom</b>" if kind else None, cost, ms, ago, lease, lease))
        conn.close()
        engine = create_async_engine(
            f"mysql+aiomysql://{cfg['user']}:{quote_plus(cfg['password'])}@{cfg['host']}:{cfg['port']}/{_SCHEMA}")
        try:
            async with async_sessionmaker(engine, class_=AsyncSession)() as db:
                s = await admin.llm_calls_summary(hours=24, db=db)
                assert s["totals"]["calls"] == 5 and s["totals"]["cost_usd"] == 2.0
                assert s["totals"]["failed"] == 2 and s["totals"]["rate_limited"] == 1
                assert s["totals"]["abandoned"] == 1
                ex = next(p for p in s["by_phase"] if p["phase_name"] == "execute_ticket")
                assert (ex["calls"], ex["running"], ex["abandoned"], ex["failed"]) == (4, 1, 1, 1)
                assert s["bucket"] == "hour" and all(len(b["bucket"]) == 16 for b in s["by_bucket"])
                assert (await admin.llm_calls_summary(hours=72, db=db))["bucket"] == "day"

                t = await admin.llm_calls_by_ticket(hours=24, limit=10, db=db)
                assert t[0]["ticket_id"] == 10 and t[0]["title"] == "add tags" and t[0]["project_name"] == "memo"
                assert (t[0]["calls"], t[0]["cost_usd"], t[0]["failed"]) == (2, 2.0, 1)

                d = await admin.llm_calls_of_ticket(10, db=db)
                assert d["ticket"]["title"] == "add tags" and len(d["calls"]) == 3   # all time, in order

                f = await admin.llm_calls_failures(hours=24, limit=10, db=db)
                assert sorted(r["status"] for r in f) == ["abandoned", "failed", "rate_limited"]
        finally:
            await engine.dispose()
            conn = await aiomysql.connect(**cfg, autocommit=True)
            async with conn.cursor() as cur:
                await cur.execute(f"DROP DATABASE IF EXISTS `{_SCHEMA}`")
            conn.close()
    asyncio.run(run())
