"""One execution's outcome for the MAB strategy selector (claude_service.select_strategy).

Append-only: one INSERT per finished execute phase. The win rates are a SQL aggregate over
these rows, so concurrent tickets and several worker processes cannot lose each other's
results — the old store was `data/evolution_memory.json`, read → add → write with only an
in-process lock, which dropped counts whenever two finished together. Its last totals are
kept as a frozen baseline (claude_service._legacy_strategy_stats) so the selector does not
restart from zero.
"""
from sqlalchemy import Boolean, Column, DateTime, Index, Integer, String
from sqlalchemy.sql import func

from app.models.database import Base


class StrategyResult(Base):
    __tablename__ = "strategy_results"
    __table_args__ = (Index("ix_strategy_results_strategy", "strategy"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    ticket_id = Column(Integer, nullable=True)
    strategy = Column(String(32), nullable=False)      # tdd_warrior | detective | architect | minimalist
    category = Column(String(32), nullable=True)       # ticket category (bug | spec …) — for per-type rates later
    success = Column(Boolean, nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
