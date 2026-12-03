"""Lessons — one store for what a finished ticket taught (see app/services/lesson_service.py).

Replaces, step by step, the three places a lesson lives today: past cases
(`data/ticket_knowledge.json`, newest 500 across every project), learned guide Parts (appended
to the shared guide .md by the nightly cron) and their archive. The past cases and the guide-append cron are retired (step 4); the
guides themselves stay, edited by people.
"""
from sqlalchemy import Column, DateTime, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.sql import func

from app.models.database import Base


class Lesson(Base):
    """One lesson. Starts as a `candidate` scoped to the project it came from.

    scope:  project | stack | global — who may be shown it. A lesson leaves its project only by
            promotion (recurrence in other projects + a human-approved PR), never by default:
            the fields quote a project's tickets.
    status: candidate | active | archived — archived is never deleted, only no longer served.
    """
    __tablename__ = "lessons"
    __table_args__ = (Index("ix_lessons_scope_project", "scope", "project_id"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    scope = Column(String(16), nullable=False, default="project")
    project_id = Column(Integer, nullable=True)
    stack = Column(String(32), nullable=True)            # the project's effective stack when written
    status = Column(String(16), nullable=False, default="candidate", index=True)
    outcome = Column(String(16), nullable=False)          # success | failure (of the source ticket)
    symptom = Column(Text, nullable=False)
    cause = Column(Text, nullable=True)
    fix = Column(Text, nullable=True)                     # what worked (success) / what was tried (failure)
    avoid = Column(Text, nullable=True)                   # what not to do next time
    # The source ticket's title and the head of its description — indexed with the lesson, never
    # shown to the model. Measured (step 2): the structured fields alone found the source in the
    # top 3 for 26/32 rewritten tickets vs 28/32 for the raw JSON cases; with these, 30/32.
    source_title = Column(String(300), nullable=True)
    source_excerpt = Column(Text, nullable=True)
    # step 3a: set when this lesson was merged into another (it is then archived, never deleted)
    merged_into = Column(Integer, nullable=True)
    # step 3b: "unused" when the archive batch retired it for idleness (lesson_archive.py) — such a
    # lesson can be revived by the merge batch. 3c: "promoted" for a project lesson a stack lesson
    # replaced (`merged_into` = the stack row), "withdrawn" for a stack lesson that left the file.
    # NULL for every other way of being archived.
    archive_reason = Column(String(16), nullable=True)
    # step 3c: the entry key in app/lessons_promoted/stack_lessons.json of a promoted stack lesson
    # (lesson_promote.py — the file is the source of truth, this row its mirror). NULL otherwise.
    promotion_key = Column(String(64), nullable=True)
    extractor_version = Column(Integer, nullable=False)
    hit_count = Column(Integer, nullable=False, default=0)
    last_hit_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())


class LessonPairJudgment(Base):
    """The merge batch's verdict on one lesson pair (lesson_merge.py), so a pair is never asked
    twice. `fingerprint` hashes both lessons' text: an edited lesson is judged again."""
    __tablename__ = "lesson_pair_judgments"
    __table_args__ = (UniqueConstraint("lo_id", "hi_id", name="uq_lesson_pair"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    lo_id = Column(Integer, nullable=False)
    hi_id = Column(Integer, nullable=False)
    similarity = Column(Integer, nullable=False)          # cosine × 1000
    same = Column(Integer, nullable=False)                # 1 | 0
    why = Column(Text, nullable=True)
    fingerprint = Column(String(40), nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())


class LessonEvidence(Base):
    """A ticket behind a lesson. The count of these rows IS the recurrence count — counted by
    code, not judged by a model. A ticket backs at most one lesson (`uq_lesson_evidence_ticket`):
    re-finishing a ticket (retry, re-registration) replaces what it taught instead of adding."""
    __tablename__ = "lesson_evidence"
    __table_args__ = (UniqueConstraint("ticket_id", name="uq_lesson_evidence_ticket"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    lesson_id = Column(Integer, nullable=False, index=True)
    ticket_id = Column(Integer, nullable=False)
    project_id = Column(Integer, nullable=True)
    success = Column(Integer, nullable=False)             # 1 | 0
    created_at = Column(DateTime, nullable=False, server_default=func.now())
