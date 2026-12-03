"""A prod promotion (docs/architecture/branch-flow.md step 6): a person pressed "prod 승격", the
project's `prod_workflow` ran by workflow_dispatch on the base branch at `head_sha`."""
from sqlalchemy import Column, DateTime, Integer, String

from app.models.database import Base


class Promotion(Base):
    __tablename__ = "promotions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False, index=True)
    head_sha = Column(String(40), nullable=False)      # base branch head when it was requested
    state = Column(String(20), nullable=False)         # requested / running / succeeded / failed
    run_url = Column(String(512), nullable=True)
    created_at = Column(DateTime, nullable=False)
    finished_at = Column(DateTime, nullable=True)
