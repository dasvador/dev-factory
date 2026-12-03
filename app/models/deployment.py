from sqlalchemy import Column, Integer, BigInteger, String, DateTime, Text, TIMESTAMP
from sqlalchemy.dialects.mysql import JSON
from sqlalchemy.sql import func
from app.models.database import Base


class Deployment(Base):
    """Deployment model"""
    __tablename__ = "deployments"

    id = Column(BigInteger, primary_key=True, autoincrement=True, index=True)
    ticket_id = Column(BigInteger, nullable=True, index=True)
    project_id = Column(BigInteger, nullable=True, index=True)
    commit_hash = Column(String(255), nullable=True)
    commit_url = Column(Text, nullable=True)
    status = Column(String(32), nullable=False, default="QUEUED", index=True)  # QUEUED, RUNNING, SUCCEEDED, FAILED, CANCELED
    payload = Column(JSON, nullable=True)
    deploy_url = Column(Text, nullable=True)  # Deployed URL
    error_message = Column(Text, nullable=True)
    log_path = Column(Text, nullable=True)
    queued_at = Column(TIMESTAMP, nullable=False, server_default=func.current_timestamp(), index=True)
    started_at = Column(TIMESTAMP, nullable=True)
    finished_at = Column(TIMESTAMP, nullable=True)
    created_at = Column(TIMESTAMP, nullable=False, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, nullable=False, server_default=func.current_timestamp(), onupdate=func.current_timestamp())
