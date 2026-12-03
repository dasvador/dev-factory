#!/usr/bin/env python3
"""SDK-mode ticket metrics from the session logs.

Reads `ai_outputs/pty_sessions/ticket_<id>/execute_ticket*_<sid>/events.jsonl` (the
bridge's event log: tool_use / tool_result / deps_prepare / session_finished) and
prints, per ticket: status, turns, tool calls, how many were memory-tool calls
(search_guide / similar_cases), cost, duration, prompt size, deps prep outcome —
plus totals and the number that decides the on-demand-memory design: the share of
tickets that never called search_guide.

    venv/bin/python scripts/sdk_ticket_metrics.py 99101 99102 99103
    venv/bin/python scripts/sdk_ticket_metrics.py --since 2026-09-25   # every ticket dir touched since
    venv/bin/python scripts/sdk_ticket_metrics.py ... --json
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
SESSIONS = ROOT / "ai_outputs" / "pty_sessions"
REVIEWS = ROOT / "ai_outputs" / "sdk_reviews"        # written by scripts/sdk_ticket_review.py
MEMORY_TOOLS = ("search_guide", "similar_cases")


def load_review(ticket_id: int) -> Optional[Dict[str, Any]]:
    """The rule review of this ticket's commit, if sdk_ticket_review.py has run."""
    path = REVIEWS / f"ticket_{ticket_id}.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    return {"violations": data.get("violations"), "ok": data.get("ok"), "na": data.get("na"),
            "parsed": data.get("parsed"), "violated_rules": [v["rule"] for v in data.get("verdicts", []) if v.get("status") == "violated"]}


def _tool(name: str) -> str:
    return name.replace("mcp__sandbox__", "")


def load_ticket(ticket_id: int) -> Optional[Dict[str, Any]]:
    """The newest execute_ticket session of one ticket, summarised."""
    tdir = SESSIONS / f"ticket_{ticket_id}"
    if not tdir.is_dir():
        return None
    runs = sorted(tdir.glob("execute_ticket*_*"), key=lambda p: p.stat().st_mtime)
    if not runs:
        return None
    run = runs[-1]
    events = []
    for line in (run / "events.jsonl").read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    started = next((e for e in events if e.get("event") == "session_started"), {})
    finished = next((e for e in reversed(events) if e.get("event") == "session_finished"), {})
    # one deps_prepare per ecosystem (node, then python) — report the worst status and the total time
    deps_events = [e.get("data") or {} for e in events if e.get("event") == "deps_prepare"]
    deps_rank = {"failed": 3, "timeout": 3, "installed": 2, "skipped": 1}
    deps = max(deps_events, key=lambda d: deps_rank.get(d.get("status"), 0)) if deps_events else None
    tools = [_tool(e["data"]["name"]) for e in events if e.get("event") == "tool_use"]
    errors = sum(1 for e in events if e.get("event") == "tool_result" and e["data"].get("is_error"))
    counts = Counter(tools)
    cli = (finished.get("data") or {}).get("cli_result") or {}
    prompt = run / "prompt.txt"
    return {
        "ticket": ticket_id,
        "session": run.name,
        "mode": (started.get("data") or {}).get("mode", "?"),
        "status": (finished.get("data") or {}).get("status", "?"),
        "duration_s": (finished.get("data") or {}).get("duration_seconds"),
        "turns": cli.get("num_turns"),
        "cost_usd": cli.get("total_cost_usd"),
        "tool_calls": len(tools),
        "tool_errors": errors,
        "search_guide": counts.get("search_guide", 0),
        "similar_cases": counts.get("similar_cases", 0),
        "run": counts.get("run", 0),
        "edits": counts.get("write_file", 0) + counts.get("edit_file", 0),
        "reads": counts.get("read_file", 0) + counts.get("list_dir", 0),
        "prompt_chars": prompt.stat().st_size if prompt.exists() else None,
        "deps": deps.get("status") if deps else "-",
        "deps_s": round(sum(d.get("seconds") or 0 for d in deps_events), 1) if deps_events else None,
        "first_tool": tools[0] if tools else None,
        "sequence": tools,
        "review": load_review(ticket_id),
    }


def discover_since(since: datetime) -> List[int]:
    ids = []
    for tdir in SESSIONS.glob("ticket_*"):
        try:
            tid = int(tdir.name.split("_", 1)[1])
        except ValueError:
            continue
        if any(p.stat().st_mtime >= since.timestamp() for p in tdir.glob("execute_ticket*_*")):
            ids.append(tid)
    return sorted(ids)


def summarise(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(rows)
    if not n:
        return {"tickets": 0}
    succ = sum(1 for r in rows if r["status"] == "success")
    cost = [r["cost_usd"] for r in rows if isinstance(r["cost_usd"], (int, float))]
    dur = [r["duration_s"] for r in rows if isinstance(r["duration_s"], (int, float))]
    no_search = [r["ticket"] for r in rows if r["search_guide"] == 0]
    reviewed = [r for r in rows if r.get("review")]
    violated = [r["ticket"] for r in reviewed if (r["review"].get("violations") or 0) > 0]
    return {
        "tickets": n,
        "success": succ,
        "search_guide_used": n - len(no_search),
        "search_guide_skipped": len(no_search),
        "skipped_ids": no_search,
        # the join that judges the on-demand design: skipped the guide AND broke a rule
        "reviewed": len(reviewed),
        "with_violations": violated,
        "skipped_and_violated": sorted(set(no_search) & set(violated)),
        "searched_and_violated": sorted(set(violated) - set(no_search)),
        "similar_cases_used": sum(1 for r in rows if r["similar_cases"] > 0),
        "first_tool_is_search": sum(1 for r in rows if r["first_tool"] == "search_guide"),
        "avg_cost_usd": round(sum(cost) / len(cost), 3) if cost else None,
        "total_cost_usd": round(sum(cost), 3) if cost else None,
        "avg_duration_s": round(sum(dur) / len(dur), 1) if dur else None,
        "avg_tool_calls": round(sum(r["tool_calls"] for r in rows) / n, 1),
        "deps": dict(Counter(r["deps"] for r in rows)),
    }


def main(argv=None) -> int:
    global SESSIONS, REVIEWS
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("tickets", nargs="*", type=int)
    ap.add_argument("--since", help="ISO date/time (local): include every ticket dir with a run since then")
    ap.add_argument("--sessions-dir", help=f"where the session logs live (default {SESSIONS})")
    ap.add_argument("--reviews-dir", help=f"where sdk_ticket_review.py wrote its JSON (default {REVIEWS})")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.sessions_dir:
        SESSIONS = Path(args.sessions_dir)
    if args.reviews_dir:
        REVIEWS = Path(args.reviews_dir)

    ids = list(args.tickets)
    if args.since:
        since = datetime.fromisoformat(args.since)
        if since.tzinfo is None:
            since = since.astimezone()
        ids = sorted(set(ids) | set(discover_since(since)))
    rows = [r for r in (load_ticket(t) for t in ids) if r]
    missing = [t for t in ids if not any(r["ticket"] == t for r in rows)]
    summary = summarise(rows)

    if args.json:
        print(json.dumps({"rows": rows, "summary": summary, "missing": missing}, ensure_ascii=False, indent=2))
        return 0

    print(f"{'ticket':>7} {'status':<8} {'turns':>5} {'tools':>5} {'guide':>5} {'cases':>5} {'run':>4} {'edit':>4} "
          f"{'cost$':>7} {'sec':>6} {'prompt':>7} {'deps':<9} {'viol':>4} first_tool")
    for r in rows:
        cost = f"{r['cost_usd']:.3f}" if isinstance(r["cost_usd"], (int, float)) else "-"
        rev = r.get("review")
        viol = "-" if not rev else ("?" if not rev.get("parsed") else str(rev.get("violations")))
        print(f"{r['ticket']:>7} {r['status']:<8} {str(r['turns']):>5} {r['tool_calls']:>5} {r['search_guide']:>5} "
              f"{r['similar_cases']:>5} {r['run']:>4} {r['edits']:>4} {cost:>7} {str(r['duration_s']):>6} "
              f"{str(r['prompt_chars']):>7} {str(r['deps']):<9} {viol:>4} {r['first_tool']}")
        if rev and rev.get("violated_rules"):
            for rule in rev["violated_rules"]:
                print(f"{'':>7} ✗ {rule[:110]}")
    print()
    for k, v in summary.items():
        print(f"{k}: {v}")
    if missing:
        print(f"no session log for: {missing}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
