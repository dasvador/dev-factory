from datetime import datetime

from sqlalchemy import Column, Integer, String, DateTime

from .database import Base
from .project import get_kst_now


class DeployKey(Base):
    """repo → Coolify private key UUID 매핑 (자동 등록된 배포 키).

    기존에는 `coolify_service.DEPLOY_KEY_MAP`에 하드코딩돼 있어서, 맵에 없는
    저장소를 프로젝트로 등록하면 기본 키(jang2su-deploy)로 fallback → Coolify가
    clone하지 못해 배포가 빌드 단계에서 실패했다. 신규 저장소는 여기에 자동
    생성/등록한 키를 기록하고 재사용한다.

    GitHub deploy key는 **저장소당 유일**해야 하므로(같은 공개키를 두 저장소에
    등록할 수 없다) 저장소마다 키페어를 새로 만든다.
    """

    __tablename__ = "deploy_keys"

    id = Column(Integer, primary_key=True, autoincrement=True)
    repo_full_name = Column(String(255), nullable=False, unique=True)  # "owner/repo" (소문자)
    coolify_key_uuid = Column(String(50), nullable=False)
    github_key_id = Column(Integer, nullable=True)   # GitHub deploy key id (정리용)
    fingerprint = Column(String(255), nullable=True)
    created_time = Column(DateTime, default=get_kst_now)
    updated_time = Column(DateTime, default=get_kst_now, onupdate=get_kst_now)

    def __repr__(self):
        return f"<DeployKey(repo={self.repo_full_name}, coolify={self.coolify_key_uuid})>"
