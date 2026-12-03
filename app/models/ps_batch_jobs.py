"""배치(Batch · Managed Cron) 잡 — ps_batch_jobs.

배포된 프로젝트 앱의 주기 작업(`POST /api/cron/{job}`)을 장이수에서 감시/제어하기 위한
운영 메타데이터. 잡 로직 자체는 앱에 있고(드리프트 방지), 이 테이블은 "언제·어느 env에서
돌릴지 + 마지막 결과"만 보관한다. (설계: infra/data-lifecycle-design.md)

가동 모델은 코드 배포와 동일한 승격 사다리:
  티켓 → dev 자동 → dev 검증 → prod 배포 → prod 배치 승격(수동) → prod 가동

환경은 dev(검증)/prod(운영) 둘뿐이다. **rc는 prod DB(p{id}_db)를 공유하므로 배치 대상에서
원천 제외**(삭제성 잡이 실 prod 데이터를 건드리게 됨), staging은 배치 비대상.
"""
from sqlalchemy import Column, Integer, String, Boolean, JSON, DateTime, UniqueConstraint, Index

from .database import Base
from .ps_project_settings import get_kst_now

# 배치 잡이 가질 수 있는 환경. rc/staging 제외 (위 docstring 참조).
BATCH_ENVIRONMENTS = ("dev", "prod")

# 잡 상태머신: 감지됨 → (dev 검증) → verified → (prod 승격·활성) → active / disabled
BATCH_STATUSES = ("detected", "verified", "active", "disabled")


class PsBatchJob(Base):
    """프로젝트×환경×잡 1행. 운영값(스케줄/배치크기/상한)과 승격·실행 상태를 추적."""
    __tablename__ = "ps_batch_jobs"
    __table_args__ = (
        UniqueConstraint("project_id", "environment", "job", name="uniq_ps_batch_project_env_job"),
        Index("idx_ps_batch_project", "project_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False)
    environment = Column(String(16), nullable=False, default="dev")  # dev / prod
    job = Column(String(64), nullable=False)  # 앱 라우트 이름: /api/cron/{job}

    # manifest(/api/cron/_manifest)에서 채워지는 잡 메타
    description = Column(String(255), nullable=True)
    destructive = Column(Boolean, nullable=False, default=False)  # 데이터 삭제 등 파괴적 여부
    suggested_cron = Column(String(64), nullable=True)            # 앱이 제안하는 기본 cron

    # 운영값 (장이수 UI에서 편집)
    enabled = Column(Boolean, nullable=False, default=False)      # prod 스케줄 활성 여부
    schedule_expr = Column(String(64), nullable=True)            # EventBridge cron(...)
    timezone = Column(String(32), nullable=False, default="Asia/Tokyo")
    batch_size = Column(Integer, nullable=False, default=100)     # 호출당 처리량
    max_delete = Column(Integer, nullable=False, default=1000)    # 서킷브레이커(총 candidates 상한)

    # 상태/승격/헬스 추적
    status = Column(String(20), nullable=False, default="detected")        # detected/verified/active/disabled
    endpoint_health = Column(String(16), nullable=False, default="unknown")  # ok/unreachable/unknown
    dev_verified_at = Column(DateTime, nullable=True)     # dev 검증 완료 시각 (승격 게이트)
    prod_promoted_at = Column(DateTime, nullable=True)    # prod 승격 시각
    schedule_name = Column(String(128), nullable=True)   # AWS EventBridge schedule 이름(prod)

    # 마지막 실행 결과
    last_run_at = Column(DateTime, nullable=True)
    last_result = Column(JSON, nullable=True)            # {dry_run, candidates, deleted, has_more, ok, ...}

    created_time = Column(DateTime, default=get_kst_now)
    updated_time = Column(DateTime, default=get_kst_now, onupdate=get_kst_now)

    def __repr__(self):
        return (
            f"<PsBatchJob(id={self.id}, project_id={self.project_id}, "
            f"env={self.environment}, job={self.job}, status={self.status})>"
        )
