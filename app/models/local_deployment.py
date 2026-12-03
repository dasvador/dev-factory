"""Local deployments (`CD_MODE=local`) as host services, not as one process's children.

See app/services/local_deploy_service.py — "Why a table".
"""
from sqlalchemy import Column, DateTime, Integer, String, UniqueConstraint
from sqlalchemy.sql import func

from app.models.database import Base


class LocalDeployment(Base):
    """One project's local deployment: which host, which port, which process.

    The (host, port) unique key IS the port allocator: an instance reserves a port by
    inserting the row, so two instances on one host can never hand out the same port.
    """
    __tablename__ = "local_deployments"
    __table_args__ = (UniqueConstraint("host", "port", name="uq_local_deploy_host_port"),)

    project_id = Column(Integer, primary_key=True, autoincrement=False)
    host = Column(String(128), nullable=False)
    port = Column(Integer, nullable=False)
    pid = Column(Integer, nullable=True)                 # process-group leader; NULL while starting
    container = Column(String(128), nullable=True)       # container backend: the app's container
    status = Column(String(16), nullable=False)          # starting | running
    # the deploy that owns this row: every write a deploy makes is keyed by it, so one that
    # lost its row cannot overwrite or delete another deploy's
    token = Column(String(32), nullable=True)
    working_dir = Column(String(512), nullable=False)
    project_name = Column(String(255), nullable=True)
    deployment_id = Column(Integer, nullable=True)
    owner = Column(String(64), nullable=True)            # worker that deployed it (informational)
    started_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())
