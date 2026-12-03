#!/usr/bin/env python3
"""Seed the lessons store from the JSON past cases (`data/ticket_knowledge.json`).

Each case goes through the same extractor a finishing ticket does (`lesson_service.record`, one
haiku call each, through the LLM gateway). The JSON has no project id, so it is read from the
`tickets` row; a case whose ticket no longer exists is skipped — a lesson with no project could
never be served (another project's lessons are never shown), and guessing one would leak it.

Re-running is safe but NOT idempotent: `record` replaces what a ticket taught, and haiku does not
answer the same way twice — a re-run may rewrite lessons, or archive one it now calls "no lesson"
after it was served. Run it once, after the server has started on this code (the start adds the
`lessons.source_*` columns; the script checks and stops BEFORE any model call if they are missing).

    python scripts/backfill_lessons_from_cases.py --dry-run     # what would be sent, no calls
    python scripts/backfill_lessons_from_cases.py               # ~$0.007 and ~6 s per case
"""
import argparse
import asyncio
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--kb", default=str(ROOT / "data" / "ticket_knowledge.json"))
    args = ap.parse_args()

    from sqlalchemy import select, text

    from app.models.database import async_session_maker, engine
    from app.models.ticket import Ticket
    from app.services import lesson_service

    url = engine.url
    print(f"target DB: {url.host}:{url.port}/{url.database}")
    async with async_session_maker() as db:
        try:
            await db.execute(text("SELECT source_title, source_excerpt FROM lessons LIMIT 0"))
        except Exception as exc:  # noqa: BLE001
            print(f"lessons.source_* columns missing ({type(exc).__name__}) — start the server on this "
                  "code first (it adds them); nothing was sent to the model")
            return 2

    cases = json.loads(Path(args.kb).read_text(encoding="utf-8"))
    ids = [c.get("ticket_id") for c in cases if c.get("ticket_id")]
    async with async_session_maker() as db:
        rows = (await db.execute(select(Ticket.id, Ticket.project_id, Ticket.category)
                                 .where(Ticket.id.in_(ids)))).all()
    known = {r.id: (r.project_id, getattr(r.category, "value", r.category)) for r in rows}

    snaps, skipped = [], []
    for c in cases:
        tid = c.get("ticket_id")
        if tid not in known or known[tid][0] is None:
            skipped.append(tid)
            continue
        pid, cat = known[tid]
        ok = bool(c.get("success"))
        snaps.append(lesson_service.TicketSnapshot(
            ticket_id=int(tid), project_id=pid, success=ok, category=str(cat or ""),
            title=c.get("title") or "", description=c.get("description") or "",
            failure_reason="" if ok else (c.get("failure_reason") or ""), solution=c.get("solution") or ""))
    print(f"cases {len(cases)} · to extract {len(snaps)} · skipped (no ticket/project) {len(skipped)} {skipped[:10]}")
    print("by project:", dict(Counter(s.project_id for s in snaps)))
    if args.dry_run:
        return 0

    sem = asyncio.Semaphore(max(1, args.concurrency))
    results = Counter()

    async def one(s):
        async with sem:
            what = await lesson_service.record(s)
            results[what] += 1
            print(f"  #{s.ticket_id} (p{s.project_id}) {what}", flush=True)

    await asyncio.gather(*(one(s) for s in snaps))
    print("result:", dict(results))
    return 0


async def _run() -> int:
    from app.models.database import engine
    try:
        return await main()
    finally:
        await engine.dispose()             # aiomysql closes its sockets while the loop still runs


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_run()))
