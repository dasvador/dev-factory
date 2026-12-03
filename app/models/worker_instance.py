"""The fleet's two tables: who is alive (worker registry) and what the autoscaler did.

See app/services/worker_registry.py and app/services/autoscaler.py.
"""
from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text
from sqlalchemy.sql import func

from app.models.database import Base


class WorkerInstance(Base):
    """One running factory process, kept fresh by its own heartbeat.

    Until this table the fleet had no shared idea of itself: claims named their owner
    (`executor_owner`), but nothing said which owners were still alive or how busy they
    were — so nothing could decide to add or remove one.
    """
    __tablename__ = "worker_instances"

    worker_id = Column(String(64), primary_key=True)
    role = Column(String(16), nullable=False)                 # all | scheduler | worker
    host = Column(String(128), nullable=True)
    pid = Column(Integer, nullable=True)
    port = Column(Integer, nullable=True)
    # launched by the autoscaler (it may drain these) vs started by an operator
    managed = Column(Boolean, nullable=False, default=False)
    # running | draining — draining: claim nothing new, exit when idle
    state = Column(String(16), nullable=False, default="running")
    active_tickets = Column(Integer, nullable=False, default=0)
    active_pipelines = Column(Integer, nullable=False, default=0)
    # local deployments (CD_MODE=local) this process hosts — they die with it
    local_deploys = Column(Integer, nullable=False, default=0)
    started_at = Column(DateTime, nullable=False, server_default=func.now())
    last_heartbeat = Column(DateTime, nullable=False, server_default=func.now(), index=True)
    drain_requested_at = Column(DateTime, nullable=True)
    drain_reason = Column(String(255), nullable=True)


class AutoscaleEvent(Base):
    """One autoscaler action (launch / drain / launch_failed / reap) and the numbers it
    was decided on — the record a later reader needs to check the decision."""
    __tablename__ = "autoscale_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now(), index=True)
    action = Column(String(24), nullable=False)
    worker_id = Column(String(64), nullable=True)
    desired = Column(Integer, nullable=True)
    live = Column(Integer, nullable=True)
    reason = Column(Text, nullable=True)
