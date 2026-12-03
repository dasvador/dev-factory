"""배치 실행 이력 — ps_batch_runs.

각 배치 잡 실행(수동/dev/스케줄)마다 1행을 남긴다. ps_batch_jobs는 "마지막 1회"만
보관하지만, 이 테이블은 전체 이력(언제·얼마나·성공/실패·결과/로그)을 보관해 대시보드에서
"실행 이력"으로 보여준다. (Phase 5 관측성)

설계 포인트: prod 스케줄 실행(EventBridge→Lambda→앱)은 팩토리를 안 거치므로, Lambda가
실행 결과를 팩토리 report 엔드포인트로 POST해 이 테이블에 통합 기록한다(P2). 지금은 수동/dev
실행(팩토리가 직접 호출)을 기록한다. 설계: infra/data-lifecycle-design.md
"""
from sqlalchemy import Column, Integer, String, Boolean, JSON, Text, DateTime, Index

from .database import Base
from .ps_project_settings import get_kst_now


class PsBatchRun(Base):
    """배치 잡 1회 실행 기록."""
    __tablename__ = "ps_batch_runs"
    __table_args__ = (
        # 잡별 이력 조회(최신순)를 위한 인덱스
        Index("idx_ps_batch_runs_job", "project_id", "environment", "job", "started_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False)
    environment = Column(String(16), nullable=False)  # dev / prod
    job = Column(String(64), nullable=False)

    trigger = Column(String(16), nullable=False, default="manual")  # manual / dev / schedule
    dry_run = Column(Boolean, nullable=False, default=False)
    status = Column(String(16), nullable=False, default="success")  # success / fail / aborted

    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    duration_ms = Column(Integer, nullable=True)

    result = Column(JSON, nullable=True)   # 앱 응답(카운트 등)
    error = Column(Text, nullable=True)     # 실패 시 메시지(있으면)

    created_time = Column(DateTime, default=get_kst_now)

    def __repr__(self):
        return (
            f"<PsBatchRun(id={self.id}, project_id={self.project_id}, "
            f"env={self.environment}, job={self.job}, status={self.status})>"
        )
