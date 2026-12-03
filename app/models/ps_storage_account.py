from datetime import datetime
from sqlalchemy import Column, Integer, String, DateTime, UniqueConstraint, Index
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class PsStorageAccount(Base):
    """프로젝트별 S3 오브젝트 스토리지 자격증명·설정 보관.

    비공개 사용자 업로드(오디오·PDF·이미지 등)를 담는 단일 버킷을 (project_id,
    environment)당 1개 둔다. **파일 종류로 버킷을 나누지 않는다** — 종류 구분은
    버킷이 아니라 prefix(`audio/` `documents/` …)로 하며, IAM 키는 자기 버킷 전체에
    스코프된다. `purpose`는 "접근 자세" 축(비공개 vs 공개)이며 현재는 `uploads`(비공개)
    하나만 쓴다. 미래에 공개 CDN 에셋이 필요하면 같은 모델에 purpose='public' row를
    추가한다(재작업 없이 확장).

    버킷명은 `StorageProvisioningService`가 `factory-{슬러그}-{env}-uploads`로 생성하고,
    **생성 시 확정된 이름을 `bucket`에 핀**한다(S3 버킷은 이름 변경 불가 → 이후 프로젝트명이
    바뀌어도 저장된 값을 계속 사용). rc는 prod 버킷을 공유하므로 rc row는 만들지 않고
    조회 시 prod row로 해석한다(RC=prod DB 모델과 일관).

    `build_deploy_env_vars()`가 active row를 S3_BUCKET/S3_REGION/S3_PREFIX/
    AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY env로 주입한다. secret은 응답에서 마스킹.
    """
    __tablename__ = "ps_storage_accounts"
    __table_args__ = (
        UniqueConstraint(
            "project_id", "environment", "purpose",
            name="uniq_ps_storage_project_env_purpose",
        ),
        Index("idx_ps_storage_project_env", "project_id", "environment"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False)
    environment = Column(String(16), nullable=False, default="dev")   # dev / prod (rc는 prod 공유)
    purpose = Column(String(20), nullable=False, default="uploads")   # uploads(비공개) / public(미래)
    provider = Column(String(16), nullable=False, default="s3")
    bucket = Column(String(255), nullable=True)        # 생성 시 확정명 핀(이름변경 무관)
    region = Column(String(32), nullable=False, default="ap-northeast-1")
    prefix = Column(String(255), nullable=False, default="")  # 버킷 내 공통 접두사(옵션)
    iam_user = Column(String(128), nullable=True)
    access_key = Column(String(128), nullable=True)
    secret_key = Column(String(256), nullable=True)    # secret — 응답 시 마스킹
    status = Column(String(20), nullable=False, default="none")  # none/provisioning/active/error
    last_error = Column(String(512), nullable=True)
    created_time = Column(DateTime, default=get_kst_now)
    updated_time = Column(DateTime, default=get_kst_now, onupdate=get_kst_now)

    def __repr__(self):
        return (
            f"<PsStorageAccount(id={self.id}, project_id={self.project_id}, "
            f"env={self.environment}, bucket={self.bucket}, status={self.status})>"
        )
