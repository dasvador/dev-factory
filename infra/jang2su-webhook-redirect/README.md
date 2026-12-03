# jang2su-webhook-redirect

VPN-only(인바운드 차단)인 **dev/rc** 배포 앱이 직접 받을 수 없는 server-to-server
webhook을, 공개에서 받아 VPC NAT egress로 내부 앱에 그대로 relay 하는 **공통 게이트웨이**.
Stripe·LINE 메시징·기타 PG 콜백을 provider 무관하게 수용한다.

> **prod(real)은 대상 아님** — prod 앱은 공개(`{name}.apps.jan2s.ai`)라 provider가 직접 닿는다.
> prod webhook은 각 대시보드에 앱 URL을 **직접** 등록한다(스마타베의 `real` 직접 수신과 동일).

레퍼런스: 스마타베 `store-webhook-redirect`(account 411659464653, ap-northeast-1).
같은 stateless raw-relay 패턴을 provider/프로젝트 차원으로 일반화한 것.

## 경로 스키마

```
https://hooks.jan2s.ai/{provider}/{subdomain}/{env}
  예) /stripe/minnanocare/rc   /line/minnanocare/dev

→ target = https://{subdomain}.{env}.jan2s.ai{PROVIDER_PATHS[provider]}
```

- `provider` : `PROVIDER_PATHS` 화이트리스트(현재 `stripe`, `line`). 외 → 404.
- `env`      : `ALLOWED_ENVS` = `{dev, rc}`. prod 등 → 404.
- `subdomain`: `^[a-z0-9-]{1,63}$` (SSRF 가드). 위반 → 404.

provider 추가 = `lambda_function.py`의 `PROVIDER_PATHS`에 한 줄 + 재배포.

## 네트워크 (egress 모델: 공개 도메인 forward + NAT 화이트리스트)

```
provider ──(공개 HTTPS)──▶ hooks.jan2s.ai ──▶ Lambda(VPC, NAT egress)
                                                    │ https://{sub}.{env}.jan2s.ai/...
                                                    ▼
                                       dev/rc 앱(Traefik 443, VPN-only)
                                       방화벽 allowlist = VPN + alpha NAT + **Lambda NAT IP**
```

- Lambda를 **VPC subnet + NAT gateway**에 배치 → 고정 egress IP 확보.
- dev/rc 공유 인스턴스(`jang2su-dev`, `10.0.142.111`) 방화벽 allowlist에 **Lambda NAT egress IP 추가**(기존 "VPN + alpha NAT"에 1줄). 이게 Stripe/LINE은 못 닿고 Lambda만 닿게 하는 핵심.
- target은 기존 dev/rc 커스텀 도메인(`{sub}.dev.jan2s.ai` / `{sub}.rc.jan2s.ai`, Route53+Traefik DNS-01 TLS)을 그대로 사용 → 포트수식·VPC 피어링 불필요.

> 대안(미채택): Lightsail VPC 피어링으로 사설 `IP:port` 직결. 네트워크 작업이 무거워 보류.
> 바꿀 경우 `lambda_function.py`의 `target_url` 조립만 수정하면 됨.

## 진입점

코드가 **Lambda Function URL(payload v2.0)** 과 **ALB target group** 이벤트를 모두 처리한다.
- **Function URL**(권장): 간단·저비용. `hooks.jan2s.ai`는 CloudFront/ACM 또는 Route53로 매핑.
- **ALB**: 스마타베와 동일. WAF/다중 라우트가 필요할 때.

## 배포

```bash
cd infra/jang2su-webhook-redirect
zip -j function.zip lambda_function.py

aws lambda create-function \
  --region ap-northeast-1 \
  --function-name jang2su-webhook-redirect \
  --runtime python3.13 \
  --handler lambda_function.lambda_handler \
  --timeout 10 \
  --role arn:aws:iam::411659464653:role/<lambda-vpc-exec-role> \
  --vpc-config SubnetIds=<priv-subnet-a>,<priv-subnet-b>,SecurityGroupIds=<sg> \
  --zip-file fileb://function.zip

# 갱신
aws lambda update-function-code \
  --region ap-northeast-1 --function-name jang2su-webhook-redirect \
  --zip-file fileb://function.zip
```

- `urllib3`는 Lambda python 런타임에 기본 포함(별도 레이어 불필요).
- 람다 timeout(10s) > 코드의 `_UPSTREAM_TIMEOUT`(8s) 이어야 함.
- VPC exec role에 `AWSLambdaVPCAccessExecutionRole` 필요.

## provider 대시보드 등록 & 시크릿

각 환경 endpoint를 등록하고, 발급된 시크릿을 **`project_settings`(project×env)** 에 저장하면
배포 시 앱에 주입됨(`build_deploy_env_vars` → cd_client, 기존 배선 재사용).

| provider | 등록 URL | 앱이 검증에 쓰는 시크릿 |
|---|---|---|
| Stripe (dev=test계정) | `https://hooks.jan2s.ai/stripe/{sub}/dev` | `STRIPE_WEBHOOK_SECRET` |
| Stripe (rc=live 공유) | `https://hooks.jan2s.ai/stripe/{sub}/rc` | `STRIPE_WEBHOOK_SECRET` |
| Stripe (prod=live 공유) | (직접) `https://{name}.apps.jan2s.ai/api/billing/webhook` | `STRIPE_WEBHOOK_SECRET` |
| LINE | `https://hooks.jan2s.ai/line/{sub}/{env}` | `LINE_CHANNEL_SECRET` |

> **공유 live 계정(rc+prod) crosstalk**: rc endpoint가 prod 이벤트도 수신한다(Stripe는 계정의
> 모든 endpoint에 전체 이벤트 전송). 프록시는 의미검사 안 하므로 **앱단 `metadata.env` 가드**로
> 필터(PR #16 설계분). dev는 별도 test 계정이라 무관.

## 구축 완료 현황 (as-built, 2026-06-02)

dev/rc 경로는 **구축·실검증 완료**. `https://hooks.jan2s.ai/stripe/minnanocare-jp-dev/dev` →
앱이 `400 {"error":"Invalid signature"}` 반환(서명만 가짜, 전 구간 관통 입증).

| 리소스 | 값 |
|---|---|
| Lambda | `jang2su-webhook-redirect` (python3.13, timeout 10s) |
| 실행 role | `jang2su-webhook-redirect-role` (AWSLambdaVPCAccessExecutionRole) — 전용 |
| VPC | `vpc-0a89d08c738ca042f` |
| Subnet | **`subnet-042394a25647f6590`(1a) 단독** ⚠️ |
| SG | `sg-0c6bbf16b0d036204` |
| NAT egress IP | `35.72.190.36` (jang2su-dev Lightsail 80/443 allowlist에 기등재) |
| 진입점 | **ALB `jang2su-alb`** 443 리스너, host-header `hooks.jan2s.ai` 규칙(priority 8) → lambda TG `jang2su-webhook-redirect` |
| DNS | `hooks.jan2s.ai` A-alias → jang2su-alb (Route53 `Z009048020OKR00KJL0WL`) |
| TLS | 리스너의 `*.jan2s.ai` SNI 인증서가 커버 |

**구축 중 걸린 함정 3가지(재현 방지용 기록):**
1. **Function URL 불가** — public Lambda Function URL은 org 차원에서 403 차단됨(스마타베가 ALB 쓴 이유). → ALB 경유로 전환.
2. **ALB 규칙 순서** — 기존 priority 8 규칙이 `*.jan2s.ai` catch-all이라 `hooks.jan2s.ai`를 가로챔. 우리 규칙을 그 **앞 순번(8)** 으로 올리고 catch-all을 81로 내려야 함.
3. **★ 멀티 서브넷 egress 함정** — lambda subnet 2개 중 1c(`subnet-02c1febe6b364800f`)는 0.0.0.0/0가 **IGW**(람다는 공인IP 없어 못 나감)라 그쪽 실행 시 timeout. **NAT 라우팅 서브넷(1a) 단독**으로 고정해야 함. (멀티 AZ가 필요하면 NAT 라우팅되는 private 서브넷을 하나 더 만들어 추가.)

**남은 작업:** Stripe/LINE 대시보드 endpoint 등록 + whsec→project_settings(아래), 컷오버 후 listen 데몬 폐기. prod은 공개라 직접 등록(프록시 대상 아님).

## 컷오버 후 폐기

검증(`stripe trigger` dev / rc 실결제 lifecycle → 앱 `[200]` + DB 동기화) 후 factory의
`stripe-listen-p80-dev.service` **stop + disable + 삭제**, `/etc/stripe-listen/*` 정리.
