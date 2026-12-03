# 결제 · Stripe 설정

> 프로젝트에 **구독/단건 결제**를 붙입니다.
> **대상:** 기획자 + 개발자 · **소요:** 약 20분 · **환경:** dev / rc / prod
> **최종 확인일:** 2026-07-27

## ① 시작 전 준비
- [ ] Stripe 대시보드(<https://dashboard.stripe.com>) 접근 권한
- [ ] 대상 환경에 앱이 배포되어 도메인이 있음
- [ ] ⚠️ **환경별 키가 다릅니다**: **dev = 테스트(Sandbox) 키**, **rc/prod = 실제(Live) 키**. Live 키는 실제 돈이 오갑니다.

> 🔑 Stripe 로그인 계정은 사내 위키에 있습니다 → [Dolbomnote 위키](https://example.atlassian.net/wiki/spaces/Dolbomnote/pages/67567891).

## ② Stripe에서 키 받기
1. Stripe 대시보드 우상단에서 **테스트 모드/실제 모드**를 환경에 맞게 전환.
2. **[개발자] → [API 키]** 에서 복사:
   - **게시 가능 키(Publishable key)** — `pk_test_...`(dev) / `pk_live_...`(prod)
   - **비밀 키(Secret key)** — `sk_test_...` / `sk_live_...` (⚠️ 노출 금지)

| Stripe에서 부르는 이름 | 우리 콘솔 필드 |
|---|---|
| Publishable key | Stripe → **Publishable Key** |
| Secret key | Stripe → **Secret Key** |
| Webhook signing secret | Stripe → **Webhook Secret** (③에서) |

> 📸 **[외부 스크린샷 필요]** `images/stripe-01-api-keys.png` — [개발자]→[API 키] 화면
> ⚠️ 시크릿 키(`sk_...`)가 보이면 **가리고** 찍어주세요.

## ③ Webhook 등록 (결제 완료 등을 우리 서버가 받기)
Stripe **[개발자] → [Webhook]** 에서 엔드포인트를 추가합니다. dev/rc는 공개 relay를 통해 전달됩니다:
```
dev :  https://hooks.jan2s.ai/stripe/{project_id}/dev
rc  :  https://hooks.jan2s.ai/stripe/{project_id}/rc
prod:  (prod 배포 시점에 안내)
```
등록 후 표시되는 **Signing secret(`whsec_...`)** 를 복사해 콘솔의 **Webhook Secret** 에 넣습니다.

> 📸 **[외부 스크린샷 필요]** `images/stripe-02-webhook.png` — Webhook 엔드포인트 + Signing secret

## ④ 콘솔에 입력 (dev-factory 프로젝트 설정)
1. **프로젝트 설정 → [결제] 탭** → **환경 선택**.
2. **Publishable Key / Secret Key / Webhook Secret** 입력 → **저장**. (비밀 키는 비워두면 기존값 유지)
3. **상품(Product/Price) 가져오기**: Stripe에 만든 상품을 불러와 **플랜 key/레벨**을 붙여 연결합니다. 이 카탈로그가 앱의 가격표·checkout·접근판정에 쓰입니다(배포 시 `STRIPE_PLANS`로 주입). ⚠️ 상품/가격 import 후에는 **해당 환경 재배포**를 해야 앱에 반영됩니다.

![dev-factory 결제 탭 — Stripe 키 입력 + 상품/플랜 연결](../images/factory-payment-tab.jpg)

## ⑤ 동작 확인 ✅
결제 탭 하단의 테스트 버튼으로:
- **키 검증** — 저장한 키가 유효한지
- **단건 결제 테스트 / 구독 결제 테스트** — 실제 checkout 흐름
- **환불** — 결제 후 환불
⚠️ **rc/prod는 실제 결제/환불이 발생**합니다(테스트는 dev에서).

## 문제 해결
| 증상 | 원인 | 해결 |
|---|---|---|
| 키 검증 실패 | 환경(테스트/실제) 불일치 또는 오타 | dev=테스트키/prod=실제키 확인 |
| Webhook 미수신 | 엔드포인트/시크릿 불일치 | ③의 URL·`whsec_` 재확인 |
| 가격표가 안 바뀜 | 상품 import 후 미배포 | 해당 환경 **재배포** |

## 🔒 보안 주의
- **Secret key·Webhook secret은 커밋·티켓·채팅 금지**, 환경별로 따로.
- dev는 반드시 **테스트 키**만. Live 키를 dev에 넣으면 실제 결제가 발생합니다.

## 참고
[환경 개념](../concepts/environments.md) · [용어집](../glossary.md) · Stripe 공식: <https://docs.stripe.com/keys>
