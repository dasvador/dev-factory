from sqlalchemy import Column, Integer, String, DateTime, Text, JSON
from sqlalchemy.sql import func
from app.models.database import Base


class CITestRequest(Base):
    """CI test request model"""
    __tablename__ = "ci_test_request"

    id = Column(Integer, primary_key=True, autoincrement=True, index=True)
    project_id = Column(Integer, nullable=False, index=True)
    commit_hash = Column(String(40), nullable=False)
    commit_url = Column(String(255), nullable=True)
    status = Column(String(20), nullable=False, index=True)  # PENDING, TESTING, COMPLETED, ESCALATED
    working_dir = Column(String(512), nullable=True, default=".")
    env_vars = Column(JSON, nullable=True)
    dependencies = Column(JSON, nullable=True)
    last_ci_id = Column(Integer, nullable=True)
    escalation_reason = Column(Text, nullable=True)
    bug_ticket_content = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=True, onupdate=func.now())
    # Which instance is running this request, and until when. Filled by the claim path
    # (app/services/ci_claim.py) so a second worker cannot build the same commit.
    executor_owner = Column(String(64), nullable=True)
    lease_expires_at = Column(DateTime, nullable=True)
