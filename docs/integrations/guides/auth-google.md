# 소셜 로그인 · Google(구글) 설정

> 사용자가 **구글 계정으로 로그인**하게 합니다.
> **대상:** 기획자 + 개발자 · **소요:** 약 15분 · **환경:** dev / rc / prod
> **최종 확인일:** 2026-07-27

## ① 시작 전 준비
- [ ] Google Cloud Console(<https://console.cloud.google.com>) 접근 + 프로젝트 편집 권한
- [ ] 대상 환경에 앱이 배포되어 도메인이 있음

> 🔑 **Google 콘솔 로그인 계정(ID/비밀번호)** 은 사내 위키에 있습니다 → [Dolbomnote 위키 페이지](https://example.atlassian.net/wiki/spaces/Dolbomnote/pages/67567891). (보안상 이 문서에는 실제 계정을 적지 않습니다.)

## ② 구글에서 키 받기 (Google Cloud Console)
1. 상단에서 **프로젝트 선택/생성**.
2. **[API 및 서비스] → [OAuth 동의 화면]** 을 먼저 구성 (User Type, 앱 이름, 지원 이메일, scope: `email`, `profile`, `openid`).
3. **[사용자 인증 정보] → [사용자 인증 정보 만들기] → [OAuth 클라이언트 ID]** → 애플리케이션 유형 **웹 애플리케이션** 선택, 이름 입력.

   ![OAuth 클라이언트 ID 만들기 - 웹 애플리케이션](../images/google-01-create-oauth-client.png)

4. **[만들기]** 를 누르면 **클라이언트 ID / 클라이언트 보안 비밀번호** 가 표시됩니다. 이 값을 복사합니다. ⚠️ 이 창을 닫으면 **보안 비밀번호를 다시 볼 수 없으니** 이때 반드시 복사하세요.

   ![OAuth 클라이언트 생성됨 - Client ID / Secret (문서용 마스킹)](../images/google-02-client-id-secret.png)

| 구글에서 부르는 이름 | 우리 콘솔 필드 |
|---|---|
| 클라이언트 ID | Google → **Client ID** |
| 클라이언트 보안 비밀번호 | Google → **Client Secret** |

## ③ 리다이렉트 URL 등록
OAuth 클라이언트의 **[승인된 리디렉션 URI]** 에 환경별로 등록 (→ [규칙](../concepts/redirect-urls.md)):
```
dev :  https://{서브도메인}.dev.jan2s.ai/api/auth/callback/google
rc  :  https://{서브도메인}.rc.jan2s.ai/api/auth/callback/google
prod:  https://{앱이름}.apps.jan2s.ai/api/auth/callback/google
```

![승인된 리디렉션 URI 입력란 (dev/rc/prod)](../images/google-03-redirect-uris.png)

> ⚠️ 위 스크린샷의 URI는 예시(테스트 프로젝트 `test-web-project`)이며 끝에 슬래시가 붙어 있습니다 — **실제 등록 시에는 끝 슬래시 없이** `.../api/auth/callback/google` 로 넣으세요.

## ④ 콘솔에 입력
1. **프로젝트 설정 → [인증] 탭** → **환경 선택**.
2. **Google** 섹션에 Client ID / Client Secret 입력 → **저장**.

![dev-factory 인증 탭 — Google 입력 폼 + 리다이렉트 URI](../images/factory-auth-tab.jpg)

## ⑤ 동작 확인 ✅
- 인증 탭 **sign-in 테스트** 버튼 → 구글 동의 화면이 뜨면 정상.
- dev 앱에서 **"Google로 로그인"** → 되돌아와 로그인되면 완료.

## 문제 해결
| 증상 | 원인 | 해결 |
|---|---|---|
| `redirect_uri_mismatch` | 리디렉션 URI 미등록/철자·슬래시·환경 불일치 | ③의 URL을 정확히(끝 슬래시 없이) 재등록 |
| `access_blocked` / 미검증 앱 | OAuth 동의 화면 미구성 또는 테스트 사용자 아님 | 동의 화면 구성 + 테스트 사용자 등록(또는 게시) |
| dev는 되는데 prod 실패 | prod 리디렉션 URI·키 누락 | prod URL 등록 + prod 환경에 키 입력 |

## 🔒 보안 주의
- Client Secret은 환경별로 따로, **커밋·티켓·채팅 금지**.
- 구글은 `email_verified`를 신뢰할 수 있어 검증된 이메일 기반 연결이 허용되지만, 기본 식별은 **(provider, 구글 계정 ID)** 입니다.

## 참고
[리다이렉트 URL 규칙](../concepts/redirect-urls.md) · [환경 개념](../concepts/environments.md) · [용어집](../glossary.md) · 구글 공식: <https://developers.google.com/identity/protocols/oauth2>
