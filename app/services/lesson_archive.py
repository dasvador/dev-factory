"""Lessons step 3b — archive the lessons nobody is served any more (docs/architecture/lessons.md 「3b」).

A project-scope `candidate` is archived (`archive_reason="unused"`, never deleted) when BOTH:

- its project has finished `IDLE_TICKETS` tickets created since it was last served or last
  changed (rewritten in place, absorbed a merge), and
- `IDLE_DAYS` days have passed since then.

Idleness is counted in the project's own tickets, not in days alone: a quiet project keeps its
lessons, because nothing could have been served. Days alone would archive a whole project's
memory over a holiday; tickets alone would let a burst (an import, a bulk re-run) do it in a day.

Why these numbers (replay, 2026-10-15): alpha project 70's 570 bug tickets were replayed in order,
each served its top 3 lessons from the ones that existed by then. The gap to a lesson's next
serve has a long tail (median 7 tickets, p90 69, max 391). Of the 477 candidates, 146 sat 300
tickets unserved; 12 of them were served again later — a LOWER bound (8 %): the data ends, and
the median archived lesson had only ~87 more tickets to show it (review). 100 would have archived
333, 86 of which came back. The replay counted bug tickets only; here every finished ticket of
the project counts — not measured which way that moves it.

"Served" means "in the top 3 for a finished ticket's own query" in both execution modes: the CLI
path injects them, the SDK path records them without showing (`lesson_service.note_relevance`) —
otherwise the signal would depend on whether the model chose to call `similar_cases`.

Not archived:
- `active` lessons — they recurred; a recurring lesson is kept whatever its serve count.
- lessons that hold merged members — the members' `merged_into` points at them, and the merge
  batch's "only a lesson without members may be absorbed" rule must stay true for a dormant one.
- stack / global scope — promotion (3c) decides how those age.

An archived-unused lesson comes back when the merge batch judges a live lesson the same as it
(`lesson_merge`, "revival") — the recurrence count keeps its old tickets.

The write is conditional on what was read (status, `last_hit_at`): a lesson served between the scan
and the write stays.
"""
from __future__ import annotations

import bisect
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Mapping, Optional

logger = logging.getLogger(__name__)

IDLE_TICKETS = 300
IDLE_DAYS = 90
ARCHIVE_REASON = "unused"


def enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    e = os.environ if environ is None else environ
    return (e.get("FACTORY_LESSON_ARCHIVE") or "on").strip().lower() not in ("0", "off", "false", "no")


@dataclass
class Report:
    considered: int = 0
    archived: int = 0
    changed_under_us: int = 0
    ids: List[int] = field(default_factory=list)

    def line(self) -> str:
        return (f"considered {self.considered} · archived {self.archived} (idle ≥{IDLE_TICKETS} tickets "
                f"and ≥{IDLE_DAYS} days) · served meanwhile {self.changed_under_us}")


def _since(lesson: Any) -> datetime:
    """Last serve or last content change (a rewrite in place, an absorbed lesson) — `updated_at`
    moves only then (serving keeps it, lesson_service.search)."""
    return max(d for d in (lesson.last_hit_at, lesson.updated_at, lesson.created_at) if d is not None)


async def run(*, sessionmaker=None, now: Optional[datetime] = None, dry_run: bool = False,
              idle_tickets: int = IDLE_TICKETS, idle_days: int = IDLE_DAYS) -> Report:
    from sqlalchemy import and_, func, select, update

    from app.models.lesson import Lesson
    from app.models.ticket import Ticket, TicketStatus
    from app.services import lesson_service

    if sessionmaker is None:
        from app.models.database import async_session_maker as sessionmaker
    now = now or datetime.now()
    rep = Report()
    async with sessionmaker() as db:
        holders = set((await db.execute(select(Lesson.merged_into).where(Lesson.merged_into.is_not(None))))
                      .scalars().all())
        rows = (await db.execute(select(Lesson).where(Lesson.scope == "project", Lesson.status == "candidate",
                                                      Lesson.project_id.is_not(None)))).scalars().all()
        rows = [l for l in rows if l.id not in holders]
        rep.considered = len(rows)
        due = [l for l in rows if now - _since(l) >= timedelta(days=idle_days)]
        finished: Dict[int, List[datetime]] = {}
        for pid in sorted({l.project_id for l in due}):
            # created after the lesson's reference time: a re-run of an old ticket is not new activity
            times = (await db.execute(select(Ticket.created_time).where(
                Ticket.project_id == pid, Ticket.status.in_((TicketStatus.COMPLETED, TicketStatus.FAILED))))).scalars().all()
            finished[pid] = sorted(t for t in times if t is not None)
    pick = []
    for l in due:
        times = finished.get(l.project_id, [])
        if len(times) - bisect.bisect_right(times, _since(l)) >= idle_tickets:
            pick.append(l)
    if dry_run:
        rep.ids = [l.id for l in pick]
        rep.archived = len(pick)
        return rep
    async with lesson_service._lock():
        async with sessionmaker() as db:
            for l in pick:
                # unchanged since the scan: no members yet (merges hold the same lock), still a
                # candidate and not served / found relevant meanwhile (no lock there: conditional)
                members = (await db.execute(select(func.count()).select_from(Lesson)
                                            .where(Lesson.merged_into == l.id))).scalar_one()
                if members:
                    rep.changed_under_us += 1
                    continue
                seen = Lesson.last_hit_at.is_(None) if l.last_hit_at is None else Lesson.last_hit_at == l.last_hit_at
                res = await db.execute(update(Lesson).where(and_(
                    Lesson.id == l.id, Lesson.status == "candidate", seen))   # every serve stamps last_hit_at
                    .values(status="archived", archive_reason=ARCHIVE_REASON, updated_at=Lesson.updated_at))
                if res.rowcount:
                    rep.ids.append(l.id)
                else:
                    rep.changed_under_us += 1
            await db.commit()
    rep.archived = len(rep.ids)
    return rep


async def scheduled_archive() -> None:
    """The nightly job (after the merge batch)."""
    if not enabled():
        return
    try:
        rep = await run()
        logger.info("[LessonArchive] %s", rep.line())
    except Exception as exc:  # noqa: BLE001 — next night retries
        logger.warning("[LessonArchive] run failed: %s", exc)
