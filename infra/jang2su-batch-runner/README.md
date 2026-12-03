# jang2su-batch-runner

prod 배치 잡을 **자율 스케줄**(팩토리 독립)로 실행하는 얇은 Lambda. P2-3/4.

```
EventBridge Scheduler(cron, Asia/Seoul) --Input(JSON)--> jang2su-batch-runner (VPC)
    1) POST {prod_url}/api/cron/{job}                         (Bearer CRON_SECRET) : 실행
    2) POST {factory}/api/project-settings/{pid}/batch/{job}/report?env=prod
                                                             (Bearer CRON_SECRET) : 이력 기록
```

- prod 앱: 공개(`{name}.apps.jan2s.ai`) → Lambda NAT egress로 도달.
- 팩토리: 사설 `10.0.130.22:8888` → 동일 VPC 사설 라우팅으로 도달(인바운드 SG 1줄 필요).
- 승격(promote)은 팩토리가 boto3로 EventBridge 스케줄을 만든다(`batch_promote_service`).

> **인프라 재사용**: webhook-redirect(`infra/jang2su-webhook-redirect`)의 VPC/NAT/SG를 그대로 쓴다.
> account `411659464653`, region `ap-northeast-1`, VPC `vpc-0a89d08c738ca042f`,
> NAT 라우팅 subnet **`subnet-042394a25647f6590`(1a) 단독**, SG `sg-0c6bbf16b0d036204`,
> NAT egress IP `35.72.190.36`.

## 프로비저닝 런북 (승인 후 실행 — 아직 미실행)

### 1) Lambda 실행 role
```bash
aws iam create-role --role-name jang2su-batch-runner-role \
  --assume-role-policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"lambda.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
aws iam attach-role-policy --role-name jang2su-batch-runner-role \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole
```

### 2) Lambda 함수 (VPC, timeout >= 60s)
```bash
cd infra/jang2su-batch-runner && zip -j function.zip lambda_function.py
aws lambda create-function --region ap-northeast-1 \
  --function-name jang2su-batch-runner \
  --runtime python3.13 --handler lambda_function.lambda_handler --timeout 70 \
  --role arn:aws:iam::411659464653:role/jang2su-batch-runner-role \
  --vpc-config SubnetIds=subnet-042394a25647f6590,SecurityGroupIds=sg-0c6bbf16b0d036204 \
  --zip-file fileb://function.zip
# 갱신: aws lambda update-function-code --function-name jang2su-batch-runner --zip-file fileb://function.zip
```

### 3) EventBridge Scheduler → Lambda invoke role (promote가 Target.RoleArn으로 사용)
```bash
aws iam create-role --role-name jang2su-batch-scheduler \
  --assume-role-policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"scheduler.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
aws iam put-role-policy --role-name jang2su-batch-scheduler --policy-name invoke-batch-runner \
  --policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Action":"lambda:InvokeFunction","Resource":"arn:aws:lambda:ap-northeast-1:411659464653:function:jang2su-batch-runner"}]}'
```

### 4) 팩토리 EC2 → Lambda 도달 (인바운드 SG 1줄)
Lambda SG(`sg-0c6bbf16b0d036204`)에서 팩토리(10.0.130.22) 8888 인바운드 허용. 팩토리 EC2의 SG에:
```bash
aws ec2 authorize-security-group-ingress --group-id <factory-sg-id> \
  --protocol tcp --port 8888 --source-group sg-0c6bbf16b0d036204
```
> `<factory-sg-id>` = 10.0.130.22 인스턴스의 SG (확인 필요).

### 5) ★ 팩토리 EC2 instance role (promote가 런타임에 boto3로 스케줄 생성)
현재 팩토리 EC2엔 자격증명이 없다(`aws login` 안 됨). promote가 동작하려면 EC2에 instance role 부여:
```bash
# 정책: scheduler CRUD + scheduler role PassRole
aws iam create-policy --policy-name jang2su-factory-batch --policy-document '{"Version":"2012-10-17","Statement":[
  {"Effect":"Allow","Action":["scheduler:CreateSchedule","scheduler:UpdateSchedule","scheduler:DeleteSchedule","scheduler:GetSchedule"],"Resource":"arn:aws:scheduler:ap-northeast-1:411659464653:schedule/default/jang2su-batch-*"},
  {"Effect":"Allow","Action":"iam:PassRole","Resource":"arn:aws:iam::411659464653:role/jang2su-batch-scheduler"}]}'
# → instance profile 생성 + 정책 attach + 팩토리 EC2에 associate (콘솔/CLI)
```
> boto3는 `requirements.txt`에 포함(>=1.34). 팩토리 venv에 설치돼 있어야 함.

### 6) app_settings 등록 (프로비저닝 값 채움 → `data/app_settings.json`)
| key | 값 |
|---|---|
| `batch_lambda_arn` | `arn:aws:lambda:ap-northeast-1:411659464653:function:jang2su-batch-runner` |
| `batch_scheduler_role_arn` | `arn:aws:iam::411659464653:role/jang2su-batch-scheduler` |
| `factory_base_url` | `http://10.0.130.22:8888` |
| `batch_aws_region` | `ap-northeast-1` |

이 값이 없으면 promote는 안전하게 `ok:false "AWS 설정 미완료"`를 반환한다(서버 무영향).

## 검증 (provision 후)
1. **prod 배포 대상 필요** — `/api/cron`이 있는 실제 prod 앱. (현 테스트 잡은 project 80 *dev*뿐)
2. dev 검증된 잡을 promote → EventBridge 콘솔에 `jang2su-batch-{pid}-{job}` 스케줄 생성 확인.
3. 다음 실행 시각에 Lambda 실행 → 대시보드 '전체 이력/로그'에 **trigger=schedule** prod 실행 1행 기록되면 전 구간 관통.
4. unpromote → 스케줄 삭제 확인.

## 함정(webhook-redirect 선례에서)
- **멀티 서브넷 egress**: NAT 라우팅 subnet(1a) **단독**. 1c는 IGW라 람다가 못 나감 → timeout.
- Lambda timeout(70s) > 코드 `_RUN_TIMEOUT`(50s) 이어야 함.
