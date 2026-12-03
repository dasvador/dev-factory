# 소셜 로그인 · LINE(라인) 설정

> 사용자가 **라인 계정으로 로그인**하게 합니다.
> **대상:** 기획자 + 개발자 · **소요:** 약 15분 · **환경:** dev / rc / prod
> **최종 확인일:** 2026-07-27

## ① 시작 전 준비
- [ ] LINE Developers(<https://developers.line.biz>) 계정 + Provider 관리 권한
- [ ] 대상 환경에 앱이 배포되어 도메인이 있음

> 🔑 **LINE Developers 로그인 계정(ID/비밀번호)** 은 사내 위키에 있습니다 → [Dolbomnote 위키 페이지](https://example.atlassian.net/wiki/spaces/Dolbomnote/pages/67567891). (보안상 이 문서에는 실제 계정을 적지 않습니다.)

## ② 라인에서 키 받기 (LINE Developers)
1. **Provider** 선택/생성 → **[Create a new channel] → LINE Login** 채널 생성. (이미 채널이 있으면 그 채널 선택)
2. 채널의 **[Basic settings]** 탭에서 **Channel ID** 를 복사합니다.

   ![Basic settings — Channel ID](../images/line-02-basic-settings.png)

3. 같은 **[Basic settings]** 페이지를 **아래로 스크롤**하면 **Channel secret** 이 있습니다 — 복사합니다. (보안값이라 스크린샷은 생략)
4. (이메일까지 받으려면) **Email address permission** 을 신청/승인받아야 함 — 없으면 `user.email`이 `null`.

| 라인에서 부르는 이름 | 우리 콘솔 필드 |
|---|---|
| Channel ID | LINE → **Channel ID** (Client ID) |
| Channel secret | LINE → **Channel Secret** |

## ③ 리다이렉트 URL(Callback) 등록
채널 **[LINE Login] 설정 → Callback URL** 에 환경별로 등록 (→ [규칙](../concepts/redirect-urls.md)):
```
dev :  https://{서브도메인}.dev.jan2s.ai/api/auth/callback/line
rc  :  https://{서브도메인}.rc.jan2s.ai/api/auth/callback/line
prod:  https://{앱이름}.apps.jan2s.ai/api/auth/callback/line
```

![LINE Login 설정 — Callback URL (환경별 등록)](../images/line-03-callback-url.png)

## ④ 콘솔에 입력
1. **프로젝트 설정 → [인증] 탭** → **환경 선택**.
2. **LINE** 섹션에 Channel ID / Channel Secret 입력 → **저장**.

![dev-factory 인증 탭 — LINE 입력 폼 + 리다이렉트 URI](../images/factory-auth-tab.jpg)

## ⑤ 동작 확인 ✅
- 인증 탭 **sign-in 테스트** 버튼 → 라인 로그인 화면이 뜨면 정상.
- dev 앱에서 **"LINE으로 로그인"** → 되돌아와 로그인되면 완료.

## 문제 해결
| 증상 | 원인 | 해결 |
|---|---|---|
| Callback URL 오류(400) | Callback URL 미등록/불일치 | ③의 URL을 정확히(끝 슬래시 없이) 등록 |
| 이메일이 `null` | Email permission 미승인 | 라인 콘솔에서 이메일 권한 신청 — 없으면 이메일 없이 로그인(정상) |
| dev는 되는데 prod 실패 | prod Callback URL·키 누락 | prod URL 등록 + prod 환경에 키 입력 |

## 🔒 보안 주의
- Channel Secret은 환경별로 따로, **커밋·티켓·채팅 금지**.
- ⚠️ 라인 이메일은 **검증이 보장되지 않습니다.** 우리 시스템은 이메일로 계정을 연결하지 않고 **(provider, 라인 계정 ID)** 로만 식별합니다(계정 도용 방지). 변경 금지.

## 참고
[리다이렉트 URL 규칙](../concepts/redirect-urls.md) · [환경 개념](../concepts/environments.md) · [용어집](../glossary.md) · 라인 공식: <https://developers.line.biz/en/docs/line-login/>
