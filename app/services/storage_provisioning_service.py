"""S3 오브젝트 스토리지 자동 프로비저닝 (project_settings Storage provider).

`LightsailService`/Route53 자동화와 동일한 boto3 패턴으로, project_settings에서
"S3 생성/연결"을 누르면 **버킷 + 스코프된 IAM 사용자/키/정책까지 전부 자동 생성**한다.

보안 모델 (풀 자동의 안전 근거):
- 팩토리는 전용 프로비저닝 자격증명(`storage_prov_aws_*`)으로만 동작하고, 그 권한은
  `factory-*-uploads*` 버킷과 `/factory-storage/` path의 IAM 사용자에만 스코프돼 있다.
- 생성하는 모든 IAM 사용자에 **Permission Boundary(`factory-storage-boundary`)를 강제**
  부착한다 → 어떤 정책이 붙어도 factory 업로드 버킷 S3 밖으로 못 나간다(침해 시 봉인).
- 부착 정책은 자기 버킷에만 스코프(`s3:*Object` on `bucket/*`).

⚠️ 1회 부트스트랩 선행 필요 (infra-admin이 콘솔/CLI로):
  1) Permission Boundary 정책 `factory-storage-boundary`
  2) 위 권한만 가진 프로비저닝 IAM 키 → `data/app_settings.json`의
     storage_prov_aws_key_id / storage_prov_aws_secret / storage_aws_account_id
  부트스트랩 정책 JSON은 docs/storage_provisioning_bootstrap.md 참조.

rc는 prod 버킷을 공유하므로 여기서 프로비저닝하지 않는다(서비스 레이어에서 차단).
모든 boto3 호출은 동기(blocking)이므로 호출부에서 asyncio.to_thread로 감싼다.
"""
import logging
from typing import Dict

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)

REGION = "ap-northeast-1"
BOUNDARY_NAME = "factory-storage-boundary"
IAM_USER_PATH = "/factory-storage/"


class StorageProvisioningService:
    def _settings(self):
        from app.services.file_storage_service import FileStorageService
        st = FileStorageService()
        return (
            st.get_setting("storage_prov_aws_key_id") or "",
            st.get_setting("storage_prov_aws_secret") or "",
            st.get_setting("storage_aws_account_id") or "411659464653",
            st.get_setting("storage_region") or REGION,
        )

    def _clients(self):
        key_id, secret, account_id, region = self._settings()
        if not key_id or not secret:
            raise RuntimeError(
                "스토리지 프로비저닝 자격증명이 없습니다. "
                "data/app_settings.json에 storage_prov_aws_key_id/secret를 먼저 설정하세요."
            )
        session = boto3.Session(
            aws_access_key_id=key_id,
            aws_secret_access_key=secret,
            region_name=region,
        )
        return session.client("s3"), session.client("iam"), account_id, region

    @staticmethod
    def bucket_name(slug: str, environment: str, purpose: str = "uploads") -> str:
        # factory- 네임스페이스 = IAM 와일드카드(factory-*-uploads*) 타이트 유지용.
        # slug = 프로젝트명(가독성). 종류는 버킷이 아니라 prefix로 구분하므로 suffix는
        # 종류중립(uploads). 미래 공개버킷은 purpose='public' → '...-public'.
        #
        # ⚠️ 프로젝트명을 절대 가공(env 토큰 제거 등)하지 않는다. 팩토리는 env별로 프로젝트가
        # 분리돼(#80 name="minnanocare-jp-dev", #70 name="minnanocare-jp") 프로젝트명 자체가
        # 식별자다. #80 dev → factory-minnanocare-jp-dev-dev-uploads (앞 -dev=프로젝트명, 뒤
        # -dev=storage env). 중복처럼 보여도 이래야 #70(factory-minnanocare-jp-dev-uploads)과
        # 버킷이 분리된다.
        suffix = "public" if purpose == "public" else "uploads"
        return f"factory-{slug}-{environment}-{suffix}"

    @staticmethod
    def _scoped_policy_doc(bucket: str) -> dict:
        # 자기 버킷 전체(오디오/문서 등 모든 prefix) RW+Delete. my-developer-*-attachments
        # 정책 형태. 한 프로젝트=한 버킷=한 앱이라 prefix별로 또 쪼개지 않는다.
        return {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "BucketMeta",
                    "Effect": "Allow",
                    "Action": ["s3:ListBucket", "s3:GetBucketLocation"],
                    "Resource": f"arn:aws:s3:::{bucket}",
                },
                {
                    "Sid": "ObjectRW",
                    "Effect": "Allow",
                    "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
                    "Resource": f"arn:aws:s3:::{bucket}/*",
                },
            ],
        }

    def provision_sync(self, slug: str, environment: str, purpose: str = "uploads") -> Dict[str, str]:
        """버킷 + IAM 사용자/정책/키를 멱등하게 생성하고 자격증명 dict를 반환.

        이미 존재하는 리소스(버킷/사용자/정책)는 건너뛴다. 단 IAM secret access key는
        **생성 시 1회만** 회수 가능하므로, 키는 항상 새로 발급한다(기존 키 2개 한도면 회수 후
        재발급). 호출부(service)가 status!=active일 때만 부른다.
        """
        import json

        s3, iam, account_id, region = self._clients()
        bucket = self.bucket_name(slug, environment, purpose)

        # 1) 버킷 생성 (멱등; 전역 충돌 시 호출부가 슬러그 폴백)
        try:
            s3.create_bucket(
                Bucket=bucket,
                CreateBucketConfiguration={"LocationConstraint": region},
            )
            logger.info("[storage] created bucket %s", bucket)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code")
            if code in ("BucketAlreadyOwnedByYou",):
                logger.info("[storage] bucket %s already owned — reuse", bucket)
            elif code in ("BucketAlreadyExists",):
                raise RuntimeError(f"버킷명 '{bucket}'이 전역에서 이미 사용 중입니다(슬러그 충돌).")
            else:
                raise

        # 2) Block Public Access (private)
        s3.put_public_access_block(
            Bucket=bucket,
            PublicAccessBlockConfiguration={
                "BlockPublicAcls": True, "IgnorePublicAcls": True,
                "BlockPublicPolicy": True, "RestrictPublicBuckets": True,
            },
        )
        # 3) 기본 암호화 (SSE-S3)
        s3.put_bucket_encryption(
            Bucket=bucket,
            ServerSideEncryptionConfiguration={
                "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
            },
        )
        # 4) 태깅 (관리주체 식별)
        try:
            s3.put_bucket_tagging(
                Bucket=bucket,
                Tagging={"TagSet": [
                    {"Key": "managed-by", "Value": "dev-factory"},
                    {"Key": "environment", "Value": environment},
                    {"Key": "purpose", "Value": purpose},
                ]},
            )
        except ClientError as e:  # 태깅 실패는 비치명적
            logger.warning("[storage] tagging skipped for %s: %s", bucket, e)

        # 5) IAM 사용자 (path + permission boundary 강제)
        user = bucket  # 사용자명 = 버킷명 (my-developer 컨벤션)
        boundary_arn = f"arn:aws:iam::{account_id}:policy/{BOUNDARY_NAME}"
        try:
            iam.create_user(UserName=user, Path=IAM_USER_PATH, PermissionsBoundary=boundary_arn)
            logger.info("[storage] created IAM user %s", user)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "EntityAlreadyExists":
                logger.info("[storage] IAM user %s exists — reuse", user)
            else:
                raise

        # 6) 스코프 정책 (멱등; 있으면 ARN 재사용)
        policy_arn = f"arn:aws:iam::{account_id}:policy/{user}"
        try:
            iam.create_policy(PolicyName=user, PolicyDocument=json.dumps(self._scoped_policy_doc(bucket)))
            logger.info("[storage] created policy %s", user)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "EntityAlreadyExists":
                logger.info("[storage] policy %s exists — reuse", user)
            else:
                raise

        # 7) 정책 부착 (멱등)
        iam.attach_user_policy(UserName=user, PolicyArn=policy_arn)

        # 8) 액세스 키 발급 (secret은 이때만 회수 가능). 기존 키 한도(2개)면 가장 오래된 것 회수.
        try:
            existing = iam.list_access_keys(UserName=user).get("AccessKeyMetadata", [])
            for k in existing:
                iam.delete_access_key(UserName=user, AccessKeyId=k["AccessKeyId"])
        except ClientError as e:
            logger.warning("[storage] could not prune old keys for %s: %s", user, e)
        key = iam.create_access_key(UserName=user)["AccessKey"]

        return {
            "bucket": bucket,
            "region": region,
            "iam_user": user,
            "access_key": key["AccessKeyId"],
            "secret_key": key["SecretAccessKey"],
        }

    def deprovision_sync(self, account, *, delete_bucket: bool = False) -> None:
        """IAM 키/사용자/정책 회수. 버킷은 기본 보존.

        ⚠️ 삭제 비대칭(CLAUDE.md rc-cleanup 규칙과 동일 사상): rc는 prod 버킷 공유라
        애초에 rc row가 없고, prod 버킷은 `delete_bucket=True`(프로젝트 완전 삭제)에서만
        지운다. 그마저도 비어있을 때만.
        """
        if not account or not account.iam_user:
            return
        s3, iam, account_id, _ = self._clients()
        user = account.iam_user
        policy_arn = f"arn:aws:iam::{account_id}:policy/{user}"
        try:
            for k in iam.list_access_keys(UserName=user).get("AccessKeyMetadata", []):
                iam.delete_access_key(UserName=user, AccessKeyId=k["AccessKeyId"])
            iam.detach_user_policy(UserName=user, PolicyArn=policy_arn)
            iam.delete_policy(PolicyArn=policy_arn)
            iam.delete_user(UserName=user)
        except ClientError as e:
            logger.warning("[storage] deprovision (iam) partial for %s: %s", user, e)

        if delete_bucket and account.bucket:
            try:
                # 비어있을 때만 삭제 (데이터 보호). 비어있지 않으면 보존.
                s3.delete_bucket(Bucket=account.bucket)
                logger.info("[storage] deleted bucket %s", account.bucket)
            except ClientError as e:
                logger.warning("[storage] bucket %s not deleted (likely non-empty): %s", account.bucket, e)


storage_provisioning_service = StorageProvisioningService()
