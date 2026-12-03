"""Coolify Deploy Cache Model

Caches deployment status from Coolify API to avoid repeated external API calls.
Updated when deployments complete; read on dashboard toggle for fast response.
"""

from sqlalchemy import Column, BigInteger, String, UniqueConstraint, func, TIMESTAMP

from .database import Base


class CoolifyDeployCache(Base):
    __tablename__ = "coolify_deploy_cache"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    project_id = Column(BigInteger, nullable=False, index=True)
    environment = Column(String(10), nullable=False)  # 'dev' | 'prod'
    app_status = Column(String(50), nullable=True)  # 'running:healthy', 'exited:unhealthy', etc.
    deploy_url = Column(String(512), nullable=True)
    app_uuid = Column(String(50), nullable=True)
    commit_short = Column(String(20), nullable=True)
    commit_full = Column(String(255), nullable=True)
    last_deploy_time = Column(String(50), nullable=True)  # ISO format from Coolify
    deploy_status = Column(String(20), nullable=True)  # 'finished', 'failed', 'in_progress'
    updated_at = Column(TIMESTAMP, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("project_id", "environment", name="uq_project_env"),
    )
