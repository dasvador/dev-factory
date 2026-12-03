"""티켓 진행 상황 — 실행기가 이미 쓰는 단계 기록(events.jsonl)을 화면용 타임라인으로.

SDK 실행기 기록에는 모델이 실행한 명령·도구 결과·중간 설명이 있고, CLI(PTY) 기록에는 단계
시작·종료뿐이다. 둘 다 읽고, 모든 텍스트는 트레이스처럼 가린다(명령에 비밀번호가 들어갈 수 있다).
"""
import json
from pathlib import Path

import pytest

from app.services import claude_pty_runtime
from app.services import ticket_progress as tp


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_pty_runtime, "SESSION_LOG_DIR", tmp_path)
    return tmp_path


def _write(root, ticket, phase_dir, records):
    d = root / f"ticket_{ticket}" / phase_dir
    d.mkdir(parents=True)
    (d / "events.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n")
    return d


SDK = [
    {"ts": "2026-10-03T10:00:00+00:00", "event": "session_started", "data": {}},
    {"ts": "2026-10-03T10:00:01+00:00", "event": "container_started",
     "data": {"name": "factory-sdk-sandbox-t7-abc", "isolated": True}},
    {"ts": "2026-10-03T10:00:02+00:00", "event": "tool_use",
     "data": {"name": "mcp__sandbox__run", "input": {"command": "npm test"}}},
    {"ts": "2026-10-03T10:00:03+00:00", "event": "tool_result", "data": {"is_error": True, "preview": "1 failed"}},
    {"ts": "2026-10-03T10:00:04+00:00", "event": "tool_use",
     "data": {"name": "mcp__sandbox__edit_file", "input": {"path": "src/a.ts", "old": "x", "new": "y"}}},
    {"ts": "2026-10-03T10:00:05+00:00", "event": "assistant_text", "data": {"text": "테스트를 고쳤습니다."}},
    {"ts": "2026-10-03T10:00:06+00:00", "event": "session_finished", "data": {"status": "success"}},
]


def test_an_sdk_phase_reads_as_a_timeline(root):
    _write(root, 7, "execute_ticket_0123456789ab", SDK)
    d = tp.ticket_progress(7)
    assert d["phases"] == [{"phase": "execute_ticket", "started": SDK[0]["ts"], "last": SDK[-1]["ts"], "finished": True}]
    texts = [e["text"] for e in d["events"]]
    assert texts == ["단계 시작", "작업 환경 준비: 격리 컨테이너 factory-sdk-sandbox-t7-abc", "$ npm test", "✗ 1 failed",
                     "edit_file src/a.ts", "테스트를 고쳤습니다.", "단계 종료 success"]
    assert [e["kind"] for e in d["events"]][2:4] == ["tool_use", "tool_result"]


def test_a_cli_phase_shows_its_lifecycle_and_phases_come_oldest_first(root):
    import os
    import time

    old = _write(root, 7, "update_project_structure_aaaaaaaaaaaa", [
        {"timestamp": "2026-10-03T09:00:00+00:00", "event_type": "session_started", "payload": {}},
        {"timestamp": "2026-10-03T09:00:01+00:00", "event_type": "pty_output", "payload": {"x": 1}},   # not shown
        {"timestamp": "2026-10-03T09:00:02+00:00", "event_type": "session_finished", "payload": {"status": "success"}},
    ])
    os.utime(old, (time.time() - 100, time.time() - 100))
    _write(root, 7, "execute_ticket_0123456789ab", SDK[:3])            # still running: no session_finished
    d = tp.ticket_progress(7)
    assert [(p["phase"], p["finished"]) for p in d["phases"]] == [
        ("update_project_structure", True), ("execute_ticket", False)]
    assert [e["text"] for e in d["events"]][:2] == ["단계 시작", "단계 종료 success"]


def test_secrets_in_commands_are_masked(root, monkeypatch):
    monkeypatch.setenv("DB_PASSWORD", "hunter2-hunter2")
    _write(root, 7, "execute_ticket_0123456789ab", [
        {"ts": "t", "event": "tool_use",
         "data": {"name": "mcp__sandbox__run", "input": {"command": "mysql -phunter2-hunter2 -e 'select 1'"}}},
        {"ts": "t", "event": "tool_result", "data": {"preview": "token ghp_" + "A" * 36}},
    ])
    blob = json.dumps(tp.ticket_progress(7), ensure_ascii=False)
    assert "hunter2-hunter2" not in blob and "ghp_" + "A" * 36 not in blob


def test_long_text_is_capped_and_the_limit_keeps_the_latest(root):
    _write(root, 7, "execute_ticket_0123456789ab",
           [{"ts": f"t{i}", "event": "assistant_text", "data": {"text": f"msg{i} " + "x" * 2000}} for i in range(30)])
    d = tp.ticket_progress(7, limit=5)
    assert d["total"] == 30 and len(d["events"]) == 5
    assert d["events"][0]["text"].startswith("msg25") and d["events"][-1]["text"].startswith("msg29")
    assert all(len(e["text"]) < 700 for e in d["events"])


def test_only_the_tail_of_a_huge_log_is_read(root, monkeypatch):
    monkeypatch.setattr(tp, "_TAIL_BYTES", 2000)
    recs = [{"ts": f"t{i}", "event": "assistant_text", "data": {"text": f"m{i}"}} for i in range(500)]
    _write(root, 7, "execute_ticket_0123456789ab", recs)
    d = tp.ticket_progress(7, limit=1000)
    assert d["events"][-1]["text"] == "m499" and d["total"] < 100


def test_garbage_lines_and_odd_dirs_are_skipped(root):
    d = _write(root, 7, "execute_ticket_0123456789ab", SDK[:2])
    with (d / "events.jsonl").open("a") as fh:
        fh.write("not json\n[1, 2]\n")
    (root / "ticket_7" / "random_dir").mkdir()
    out = tp.ticket_progress(7)
    assert [p["phase"] for p in out["phases"]] == ["execute_ticket"] and len(out["events"]) == 2


def test_a_ticket_without_logs_is_empty(root):
    assert tp.ticket_progress(12345) == {"ticket_id": 12345, "phases": [], "events": [], "total": 0}


# ------------------------------------------------------------------ the API + page ----

def test_the_api_returns_the_timeline_and_the_status(root, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from app.api import tickets as tickets_api
    from app.models.ticket import TicketStatus

    _write(root, 7, "execute_ticket_0123456789ab", SDK)
    ticket = MagicMock(status=TicketStatus.PROCESSING)
    db = AsyncMock()
    db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=ticket))
    out = asyncio.run(tickets_api.get_ticket_progress(7, db=db))
    assert out["status"] == "processing" and out["total"] == 7

    db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=None))
    with pytest.raises(tickets_api.HTTPException) as e:
        asyncio.run(tickets_api.get_ticket_progress(8, db=db))
    assert e.value.status_code == 404


def test_the_ticket_list_has_the_progress_button_and_modal():
    page = (Path(__file__).resolve().parent.parent / "app/templates/tickets.html").read_text(encoding="utf-8")
    assert 'onclick="showProgress(${j.id})"' in page and 'id="progressModal"' in page
    assert "fetch(`/api/tickets/${ticketId}/progress`)" in page
    assert "escapeHtml(e.text)" in page                     # model output never goes in as HTML
