# 리다이렉트(콜백) URL 규칙

소셜 로그인은 "우리 앱 → provider 로그인 페이지 → **다시 우리 앱으로 되돌아옴**" 흐름입니다. 이때 "되돌아올 주소"를 provider 콘솔에 **정확히** 등록해야 합니다. **로그인 오류의 1순위 원인**이 바로 이 URL 불일치입니다.

## 규칙 (외우세요)

- ✅ **HTTPS** 만 사용 (`http://` 아님)
- ✅ **맨 끝에 슬래시(`/`) 없음** — `.../callback/google` (O), `.../callback/google/` (X)
- ✅ **정확히 일치** — 대소문자·철자 하나라도 다르면 실패
- ✅ **환경마다 전부 등록** — dev / rc / prod 각각의 URL을 provider 콘솔에 **모두** 추가
- ⚠️ 도메인에 **언더스코어(`_`) 사용 불가** — 반드시 하이픈(`-`). (도메인 규격상 언더스코어는 인증서·DNS에서 무효)

## 우리 콜백 경로

모든 provider는 아래 고정 경로로 되돌아옵니다:

```
/api/auth/callback/{provider}
```

`{provider}` = `google` · `line` · `kakao`

## 환경별 전체 URL 템플릿

프로젝트의 도메인(`{서브도메인}`, 대개 프로젝트명 하이픈 변환)에 맞춰 아래를 provider 콘솔에 등록하세요.

| 환경 | 리다이렉트 URL 템플릿 |
|---|---|
| **dev** | `https://{서브도메인}.dev.jan2s.ai/api/auth/callback/{provider}` |
| **rc** | `https://{서브도메인}.rc.jan2s.ai/api/auth/callback/{provider}` |
| **prod** | `https://{앱이름}.apps.jan2s.ai/api/auth/callback/{provider}` |

### 예시 — `integrated-ward-management` 프로젝트, 카카오

```
dev :  https://integrated-ward-management.dev.jan2s.ai/api/auth/callback/kakao
rc  :  https://integrated-ward-management.rc.jan2s.ai/api/auth/callback/kakao
prod:  https://integrated-ward-management.apps.jan2s.ai/api/auth/callback/kakao
```

> 내 프로젝트의 정확한 dev 도메인은 **프로젝트 설정 → 개요** 또는 대시보드의 dev 앱 링크에서 확인할 수 있습니다.

## provider별 등록 위치 (요약)

| Provider | 등록하는 곳 | 콘솔에서의 필드 이름 |
|---|---|---|
| Google | Cloud Console → 사용자 인증 정보 → OAuth 클라이언트 | **승인된 리디렉션 URI** |
| LINE | LINE Login 채널 → LINE Login 설정 | **Callback URL** |
| Kakao | 내 애플리케이션 → 카카오 로그인 → Redirect URI | **Redirect URI** |

각 provider의 자세한 등록 절차는 해당 가이드(`guides/auth-*.md`)를 참고하세요.
