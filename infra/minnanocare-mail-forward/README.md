# minnanocare.jp 문의메일 포워딩 (AWS SES inbound → Lambda → info@example.com)

`billing@` / `support@` / `privacy@minnanocare.jp` 로 온 메일을 받아 **`info@example.com`(Google Workspace)** 로 자동 전달한다.
결정 배경·대안(외부 포워더/EC2 자체 메일서버) 비교는 메모리 `minnanocare-contact-mail-forwarding` 참조.

## 전달 형태 (2번 "창구주소 표시")
```
From:     "홍길동 (hong@example.com)" <billing@minnanocare.jp>   (이름=고객, 괄호=고객메일, 주소=받은 창구)
Reply-To: hong@example.com                                       (답장 누르면 고객에게 직행)
To/제목/본문: 원본 그대로 (첨부 등 바이너리 보존)
```
- "고객 주소 그대로(1번)"는 SES가 인증 도메인으로만 발송하므로 **AWS 안에서 불가** → 2번 채택.

## 아키텍처
```
고객 → billing/support/privacy@minnanocare.jp
   │  (apex MX → inbound-smtp.ap-northeast-1.amazonaws.com)
   ▼  SES 수신, Receipt Rule "forward-contact"
   ├─ S3Action  : s3://minnanocare-jp-inbound-mail/inbound/{messageId}  (원본 .eml)
   └─ LambdaAction(Event) : minnanocare-mail-forwarder
        │  S3에서 원본 읽기 → From/Reply-To 재작성 → SendRawEmail
        ▼
   info@example.com
```
> S3 경유 이유: SES가 Lambda에 주는 이벤트엔 **본문/첨부가 없음**. 원본 전체를 얻으려면 S3 저장이 필요(SNS는 150KB 제한).

## 생성된 리소스 (account 411659464653, region ap-northeast-1)
| 종류 | 이름/식별자 |
|------|------------|
| SES 도메인 identity | `minnanocare.jp` (Verified, DKIM SUCCESS) |
| SES 발송지 검증 | `info@example.com` (샌드박스 발송 대상 — **대표 클릭 필요**) |
| S3 버킷 | `minnanocare-jp-inbound-mail` (공개차단, inbound/ 90일 자동삭제, SES PutObject 허용) |
| IAM role | `minnanocare-mail-forwarder-role` (S3 GetObject + ses:SendRawEmail + logs) |
| Lambda | `minnanocare-mail-forwarder` (nodejs20.x, index.handler, 30s/256MB) |
| SES Receipt Rule Set | `minnanocare-inbound` (active) |
| SES Receipt Rule | `forward-contact` (S3 → Lambda) |
| Route53 (zone `Z08267363TEKNH8LG6L1S`) | apex MX/SPF/DMARC + DKIM CNAME ×3 |

## 샌드박스 메모
- 계정 SES는 **샌드박스**(ProductionAccess=false, 200통/일). 수신은 무제한, **발송은 검증된 주소로만**.
- 발송지가 `info@example.com` 한 곳뿐이라 그 주소만 검증하면 샌드박스에서도 동작.
- 장기적으로 프로덕션 액세스 신청 권장(검증 불필요 + 한도 상향).

## 운영/디버깅
- Lambda 로그: CloudWatch `/aws/lambda/minnanocare-mail-forwarder`
- 원본 메일: `s3://minnanocare-jp-inbound-mail/inbound/`
- Resend 발송(`mail.minnanocare.jp`)과 **무관·무충돌** (이쪽은 apex 수신만 추가).

## 환경변수 (Lambda, 기본값 코드 내장)
`MAIL_BUCKET`, `MAIL_KEY_PREFIX=inbound/`, `FORWARD_TO=info@example.com`, `ALLOWED_RECIPIENTS=billing@,support@,privacy@minnanocare.jp`

## 코드 갱신 방법
```
zip -j forwarder.zip index.js
aws lambda update-function-code --function-name minnanocare-mail-forwarder \
  --zip-file fileb://forwarder.zip --region ap-northeast-1
```

## 정리(롤백) 시
receipt-rule-set 삭제 → Lambda 삭제 → role 삭제 → S3 비우고 삭제 → Route53 apex MX/SPF(SPF는 google 검증 보존)/DMARC/DKIM CNAME 제거 → SES identity 삭제.
