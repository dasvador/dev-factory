"""The LLM gateway's two tables: a call ledger and the fleet-wide gateway state.

See app/services/llm_gateway.py for why they exist.
"""
from sqlalchemy import Column, DateTime, Float, Integer, String, Text
from sqlalchemy.sql import func

from app.models.database import Base


class LlmCall(Base):
    """One model call — CLI phase or SDK query — from start to finish.

    A row is inserted as `running` when the gateway admits the call (so the in-flight count
    is a query, across every instance) and updated when it ends. Cost and tokens come from
    the CLI JSON envelope / SDK ResultMessage; they are the ledger the factory never had
    (per-call cost used to be scattered over `ai_outputs/**/events.jsonl`).
    """
    __tablename__ = "llm_calls"

    id = Column(Integer, primary_key=True, autoincrement=True)
    channel = Column(String(16), nullable=False)               # cli | sdk
    phase_name = Column(String(80), nullable=False, index=True)
    ticket_id = Column(Integer, nullable=True, index=True)
    project_id = Column(Integer, nullable=True, index=True)
    model = Column(String(64), nullable=True)
    worker_id = Column(String(64), nullable=True)
    status = Column(String(20), nullable=False, index=True)    # running | success | failed | rate_limited | refused
    failure_kind = Column(String(40), nullable=True)
    failure_reason = Column(Text, nullable=True)
    input_tokens = Column(Integer, nullable=True)
    output_tokens = Column(Integer, nullable=True)
    cache_read_tokens = Column(Integer, nullable=True)
    cache_write_tokens = Column(Integer, nullable=True)
    cost_usd = Column(Float, nullable=True)
    num_turns = Column(Integer, nullable=True)
    started_at = Column(DateTime, nullable=False, server_default=func.now(), index=True)
    ended_at = Column(DateTime, nullable=True)
    duration_ms = Column(Integer, nullable=True)
    # while `running`: when this admission stops counting toward the in-flight cap even if
    # the process died without closing the row (same lease idea as ticket claims)
    lease_expires_at = Column(DateTime, nullable=True, index=True)


class LlmGatewayState(Base):
    """A single row (id=1): the fleet-wide rate-limit cooldown.

    When ANY instance sees the account's limit, every instance stops starting new model
    work until `cooldown_until` — instead of each one discovering the limit by failing a
    ticket of its own.
    """
    __tablename__ = "llm_gateway_state"

    id = Column(Integer, primary_key=True)
    cooldown_until = Column(DateTime, nullable=True)
    cooldown_reason = Column(Text, nullable=True)
    cooldown_set_by = Column(String(64), nullable=True)
    cooldown_set_at = Column(DateTime, nullable=True)
