from sqlalchemy import Column, Integer, String, Text, DECIMAL, TIMESTAMP, JSON
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.sql import func

from .database import Base


class CITestResult(Base):
    __tablename__ = "ci_test_results"

    id = Column(Integer, primary_key=True, autoincrement=True)
    request_id = Column(Integer, nullable=False, index=True)
    test_type = Column(String(20), nullable=False)  # unit, integration, e2e
    status = Column(String(20), nullable=False, default="PENDING", index=True)  # PENDING, RUNNING, PASSED, FAILED
    total_tests = Column(Integer, default=0)
    passed_tests = Column(Integer, default=0)
    failed_tests = Column(Integer, default=0)
    line_coverage = Column(DECIMAL(5, 2), nullable=True)
    branch_coverage = Column(DECIMAL(5, 2), nullable=True)
    function_coverage = Column(DECIMAL(5, 2), nullable=True)
    error_message = Column(Text, nullable=True)
    raw_output = Column(LONGTEXT, nullable=True)
    commit_hash = Column(String(40), nullable=True)
    test_items = Column(JSON, nullable=True)
    created_at = Column(TIMESTAMP, nullable=False, server_default=func.current_timestamp())

    def __repr__(self):
        return f"<CITestResult(id={self.id}, request_id={self.request_id}, type={self.test_type}, status={self.status})>"
