"""One ticket run's journal: what each run (claim generation) intended and did.

A row is an **intent** written right before an outside effect (a push, a snapshot) or a
**done** written right after it. The journal is never the truth about the outside world —
the remote is — but it says which outcome to look for: "this run was about to push
<sha>" turns "is there some commit of this ticket on the branch?" into "is THIS commit
there?" (push_probe). Rows are keyed by generation, so a superseded run can only describe
itself; it needs no fence (app/services/run_fence.py). A run that ends by itself prunes the
earlier generations' rows (`run_fence.prune`), so a ticket keeps one run's journal.
"""
from sqlalchemy import JSON, Column, DateTime, Index, Integer, String
from sqlalchemy.sql import func

from app.models.database import Base


class TicketRunEvent(Base):
    __tablename__ = "ticket_run_events"
    __table_args__ = (Index("ix_ticket_run_events_ticket_gen", "ticket_id", "generation"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    ticket_id = Column(Integer, nullable=False)
    generation = Column(Integer, nullable=False)          # tickets.run_generation of that run
    kind = Column(String(32), nullable=False)             # model | commit | push | snapshot | resume | complete | run
    phase = Column(String(8), nullable=False)             # intent | done
    detail = Column(JSON, nullable=True)                  # {"sha": …, "session_id": …, …}
    created_at = Column(DateTime, nullable=False, server_default=func.now())
