# Storage(S3) 프로비저닝 부트스트랩 (1회)

project_settings의 "스토리지(S3)" → **[S3 생성/연결]** 버튼이 버킷·IAM 키까지 풀 자동
생성하려면, 팩토리에 **스코프된 프로비저닝 자격증명**과 **Permission Boundary**를 한 번만
세팅해야 한다. 이후 운영은 클릭 한 번.

자동화 코드: `app/services/storage_provisioning_service.py`
네이밍: `factory-{프로젝트슬러그}-{env}-uploads` (도쿄 `ap-northeast-1`, private)

> 슬러그 = 프로젝트명 → DNS 라벨 변환(`_normalize_subdomain_label`, 배포 subdomain과 동일).
> `factory-` 네임스페이스는 아래 IAM 와일드카드(`factory-*-uploads*`)를 타이트하게 유지하기 위함.

계정: `411659464653` · 리전: `ap-northeast-1`

---

## 1) Permission Boundary 정책 `factory-storage-boundary`
팩토리가 만드는 모든 IAM 사용자의 **권한 상한**. 어떤 정책이 붙어도 이 경계를 못 넘는다.

```json
{ "Version": "2012-10-17", "Statement": [{
  "Effect": "Allow",
  "Action": ["s3:ListBucket", "s3:GetBucketLocation",
             "s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
  "Resource": ["arn:aws:s3:::factory-*-uploads", "arn:aws:s3:::factory-*-uploads/*"]
}]}
```

```bash
aws iam create-policy --policy-name factory-storage-boundary \
  --policy-document file://factory-storage-boundary.json
```

## 2) 프로비저닝 IAM 사용자 `factory-storage-provisioner`
팩토리가 boto3로 사용할 키. **딱 이만큼만** 권한을 준다.

```json
{ "Version": "2012-10-17", "Statement": [
  { "Sid": "S3Provision", "Effect": "Allow",
    "Action": ["s3:CreateBucket", "s3:PutBucketPublicAccessBlock", "s3:PutEncryptionConfiguration",
               "s3:PutBucketTagging", "s3:GetBucketLocation", "s3:ListBucket", "s3:DeleteBucket"],
    "Resource": "arn:aws:s3:::factory-*-uploads*" },
  { "Sid": "IamUserScoped", "Effect": "Allow",
    "Action": ["iam:CreateUser", "iam:DeleteUser", "iam:GetUser",
               "iam:CreateAccessKey", "iam:DeleteAccessKey", "iam:ListAccessKeys",
               "iam:AttachUserPolicy", "iam:DetachUserPolicy"],
    "Resource": "arn:aws:iam::411659464653:user/factory-storage/*" },
  { "Sid": "DenyCreateUserWithoutBoundary", "Effect": "Deny",
    "Action": "iam:CreateUser", "Resource": "*",
    "Condition": { "StringNotEquals": {
      "iam:PermissionsBoundary": "arn:aws:iam::411659464653:policy/factory-storage-boundary" } } },
  { "Sid": "AttachOnlyScopedPolicy", "Effect": "Allow",
    "Action": ["iam:AttachUserPolicy", "iam:DetachUserPolicy"],
    "Resource": "arn:aws:iam::411659464653:user/factory-storage/*",
    "Condition": { "ArnLike": {
      "iam:PolicyARN": "arn:aws:iam::411659464653:policy/factory-*-uploads" } } },
  { "Sid": "ManageScopedPolicy", "Effect": "Allow",
    "Action": ["iam:CreatePolicy", "iam:DeletePolicy"],
    "Resource": "arn:aws:iam::411659464653:policy/factory-*-uploads" }
]}
```

핵심 가드: ① `CreateUser`는 boundary 부착을 **Deny로 강제**, ② path `/factory-storage/`만,
③ `AttachUserPolicy`는 `factory-*-uploads` 정책만(admin 부착 불가). → 팩토리 침해 시에도
공격자가 할 수 있는 최악은 "factory 업로드 S3 사용자 추가 생성"에 봉인된다.

```bash
aws iam create-user --user-name factory-storage-provisioner
aws iam put-user-policy --user-name factory-storage-provisioner \
  --policy-name factory-storage-provisioner --policy-document file://provisioner.json
aws iam create-access-key --user-name factory-storage-provisioner   # → key id / secret 회수
```

## 3) 팩토리에 자격증명 주입 (`data/app_settings.json`)
```json
{
  "storage_prov_aws_key_id": "AKIA...",
  "storage_prov_aws_secret": "....",
  "storage_aws_account_id": "411659464653",
  "storage_region": "ap-northeast-1"
}
```
(LightsailService의 `dev_dns01_*`와 동일하게 FileStorageService로 읽는다. 파일은 gitignore.)

---

## 이후 운영
project_settings → 환경(dev/prod) → **[S3 생성/연결]** → 버킷·IAM·키 자동 생성 → active.
배포 시 `S3_BUCKET / S3_REGION / S3_PREFIX / AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY`가
자동 주입된다.

- **rc**: prod 버킷을 공유하므로 rc에서 생성하지 않는다(get_storage_account가 prod로 해석).
- **삭제 비대칭**: rc/프로젝트 정리에서 prod 버킷은 보존(데이터=prod). `deprovision_sync`는
  기본적으로 IAM 키만 회수하고 버킷은 비어있을 때만 삭제한다.
