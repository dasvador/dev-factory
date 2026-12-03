# 메일 · SMTP(Resend) 설정

> 프로젝트가 **이메일(인증코드·비밀번호 재설정·알림 등)** 을 발송하게 합니다.
> **대상:** 기획자 + 개발자 · **소요:** 약 15분 · **환경:** dev / rc / prod
> **최종 확인일:** 2026-07-27

## ① 시작 전 준비
- [ ] Resend(<https://resend.com>) 계정 접근 권한
- [ ] **발신 도메인이 Resend에서 인증(Verified)** 되어 있어야 함 (DNS SPF/DKIM 등록). 미인증 도메인에서는 발송 실패.

> 🔑 Resend 로그인 계정은 사내 위키에 있습니다 → [Dolbomnote 위키](https://example.atlassian.net/wiki/spaces/Dolbomnote/pages/67567891).

## ② Resend에서 값 받기
Resend는 SMTP 호환입니다. **[API Keys]** 에서 API 키를 발급받고, 아래 고정값과 함께 씁니다:

| 항목 | 값 |
|---|---|
| Host | `smtp.resend.com` |
| Port | `465` (implicit TLS) |
| User | `resend` |
| Password | **발급받은 API 키** (⚠️ 노출 금지) |
| From | **인증된 도메인의 발신 주소** (예: `no-reply@mail.내도메인`) |

> 📸 **[외부 스크린샷 필요]** `images/resend-01-api-key.png` — Resend [API Keys] 발급 화면
> 📸 **[외부 스크린샷 필요]** `images/resend-02-domain.png` — [Domains] 인증(Verified) 상태

## ③ 콘솔에 입력 (dev-factory 프로젝트 설정)
1. **프로젝트 설정 → [메일] 탭** → **환경 선택**.
2. Host `smtp.resend.com`, Port `465`, User `resend`, Password=API 키, From=인증 발신주소 입력 → **저장**.

![dev-factory 메일 탭 — SMTP 입력 폼 + 테스트 발송](../images/factory-mail-tab.jpg)

## ④ 동작 확인 ✅
메일 탭의 **테스트 발송** 버튼으로 실제 수신되는지 확인합니다.

## 문제 해결
| 증상 | 원인 | 해결 |
|---|---|---|
| 발송 실패 / 인증 오류 | API 키(Password) 오타, User가 `resend` 아님 | 값 재확인 |
| 메일이 안 옴 | 발신 도메인 미인증, From이 인증 도메인 아님 | Resend [Domains] Verified 확인 |
| 스팸함으로 감 | SPF/DKIM/DMARC 정렬 문제 | DNS 레코드 점검 |

## 🔒 보안 주의
- **API 키(Password)는 커밋·티켓·채팅 금지**, 환경별로 따로.
- 발신 주소는 반드시 **인증된 도메인**만.

## 참고
[환경 개념](../concepts/environments.md) · [용어집](../glossary.md) · Resend SMTP: <https://resend.com/docs/send-with-smtp>
