"""scripts/sdk_ticket_metrics.py — reads the bridge's events.jsonl into per-ticket rows."""
import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "sdk_ticket_metrics.py"
SPEC = importlib.util.spec_from_file_location("sdk_ticket_metrics", SCRIPT)
metrics = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(metrics)


def _write_session(root: Path, ticket: int, name: str, events, prompt="p" * 100):
    d = root / f"ticket_{ticket}" / name
    d.mkdir(parents=True)
    (d / "events.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n")
    (d / "prompt.txt").write_text(prompt)
    return d


def test_rows_and_summary(tmp_path, monkeypatch):
    monkeypatch.setattr(metrics, "SESSIONS", tmp_path)
    _write_session(tmp_path, 1, "execute_ticket_aaaa", [
        {"event": "session_started", "data": {"mode": "sdk"}},
        {"event": "deps_prepare", "data": {"status": "installed", "seconds": 1.2}},
        {"event": "tool_use", "data": {"name": "mcp__sandbox__search_guide", "input": {}}},
        {"event": "tool_result", "data": {"name": "mcp__sandbox__search_guide", "is_error": False}},
        {"event": "tool_use", "data": {"name": "mcp__sandbox__run", "input": {}}},
        {"event": "tool_result", "data": {"name": "mcp__sandbox__run", "is_error": True}},
        {"event": "tool_use", "data": {"name": "mcp__sandbox__edit_file", "input": {}}},
        {"event": "session_finished", "data": {"status": "success", "duration_seconds": 30.5,
                                               "cli_result": {"num_turns": 4, "total_cost_usd": 0.25, "tool_calls": 3}}},
    ])
    _write_session(tmp_path, 2, "execute_ticket_bbbb", [
        {"event": "session_started", "data": {"mode": "sdk"}},
        {"event": "tool_use", "data": {"name": "mcp__sandbox__read_file", "input": {}}},
        {"event": "session_finished", "data": {"status": "failed", "duration_seconds": 5.0,
                                               "cli_result": {"num_turns": 1, "total_cost_usd": 0.05}}},
    ])
    rows = [metrics.load_ticket(1), metrics.load_ticket(2)]
    r1, r2 = rows
    assert r1["status"] == "success" and r1["search_guide"] == 1 and r1["run"] == 1 and r1["edits"] == 1
    assert r1["tool_errors"] == 1 and r1["first_tool"] == "search_guide" and r1["deps"] == "installed"
    assert r1["cost_usd"] == 0.25 and r1["prompt_chars"] == 100
    assert r2["search_guide"] == 0 and r2["deps"] == "-" and r2["first_tool"] == "read_file"
    assert metrics.load_ticket(3) is None

    # one deps_prepare per ecosystem, node first: a Python failure must not hide behind node's skip
    _write_session(tmp_path, 5, "execute_ticket_cccc", [
        {"event": "deps_prepare", "data": {"status": "skipped", "seconds": 0, "ecosystem": "node"}},
        {"event": "deps_prepare", "data": {"status": "failed", "seconds": 12.5, "ecosystem": "python"}},
        {"event": "session_finished", "data": {"status": "success"}},
    ])
    r5 = metrics.load_ticket(5)
    assert r5["deps"] == "failed" and r5["deps_s"] == 12.5

    s = metrics.summarise(rows)
    assert s["tickets"] == 2 and s["success"] == 1
    assert s["search_guide_used"] == 1 and s["search_guide_skipped"] == 1 and s["skipped_ids"] == [2]
    assert s["first_tool_is_search"] == 1 and s["total_cost_usd"] == 0.3 and s["avg_tool_calls"] == 2.0


def test_newest_run_wins_and_cli_main_prints(tmp_path, monkeypatch, capsys):
    import os, time
    monkeypatch.setattr(metrics, "SESSIONS", tmp_path)
    old = _write_session(tmp_path, 5, "execute_ticket_old1", [
        {"event": "session_finished", "data": {"status": "failed", "cli_result": {}}}])
    new = _write_session(tmp_path, 5, "execute_ticket_new2", [
        {"event": "session_finished", "data": {"status": "success", "cli_result": {"num_turns": 2}}}])
    past = time.time() - 100
    os.utime(old, (past, past))
    assert metrics.load_ticket(5)["session"] == "execute_ticket_new2"
    assert metrics.main(["5", "6"]) == 0
    out = capsys.readouterr().out
    assert "success" in out and "no session log for: [6]" in out
