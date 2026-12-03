# 소셜 로그인 · Kakao(카카오) 설정

> 사용자가 **카카오 계정으로 로그인**하게 합니다.
> **대상:** 기획자 + 개발자 · **소요:** 약 15분 · **환경:** dev / rc / prod
> **최종 확인일:** 2026-07-27

## ① 시작 전 준비

- [ ] Kakao Developers(<https://developers.kakao.com>) 계정 + 대상 앱의 **관리자(Owner)** 권한
- [ ] 프로젝트가 대상 환경에 **배포**되어 있고 도메인이 있음 (예: `integrated-ward-management.dev.jan2s.ai`)
- [ ] (이메일까지 받으려면) 앱을 **비즈니스 앱**으로 전환 — 사업자등록번호 또는 개인 개발자 본인인증 필요. 이메일이 필요 없으면 생략 가능.

> 🔑 **Kakao Developers 로그인 계정(ID/비밀번호)** 은 사내 위키에 있습니다 → [Dolbomnote 위키 페이지](https://example.atlassian.net/wiki/spaces/Dolbomnote/pages/67567891). (보안상 이 문서에는 실제 계정을 적지 않습니다.)

---

## ② 카카오에서 키 받기 (Kakao Developers)

1. [내 애플리케이션] → 앱 선택(없으면 생성).
2. 좌측 **[앱 설정] → [플랫폼 키]** 로 이동해 **REST API 키**를 복사합니다. ⚠️ JavaScript 키·네이티브 앱 키가 아니라 **REST API 키** 입니다.

   ![플랫폼 키 화면의 REST API 키 위치](../images/kakao-01-app-keys.png)

3. 같은 화면에서 **REST API 키 카드를 클릭**하면 **[REST API 키 수정]** 페이지가 열립니다. 아래로 스크롤해 **"클라이언트 시크릿"** 섹션의 **카카오 로그인 코드**를 복사합니다(활성화 **ON** 상태여야 함). — 이 값이 우리 콘솔의 **Client Secret** 입니다. ⚠️ Client Secret은 `[카카오 로그인]→[보안]`이 아니라 **여기(REST API 키 수정 화면)** 에 있습니다.

   ![REST API 키 수정 화면의 클라이언트 시크릿 섹션](../images/kakao-02-client-secret.png)

**복사할 값 → 콘솔에 넣을 필드**

| 카카오에서 부르는 이름 | 우리 콘솔 필드 |
|---|---|
| REST API 키 | Kakao → **REST API 키** (Client ID) |
| Client Secret | Kakao → **Client Secret** |

---

## ③ 카카오 로그인 활성화 + 동의항목 + Redirect URI

**1. [제품 설정] → [카카오 로그인] → [일반] → 사용 설정(상태) = ON.** (OFF면 `KOE205` 오류)

![카카오 로그인 일반 - 활성화 ON](../images/kakao-03-login-activate.png)

**2. [제품 설정] → [카카오 로그인] → [동의항목]** 에서 각 항목의 [설정]을 눌러 켭니다.
- **닉네임(`profile_nickname`)** → **필수 동의**
- **카카오계정(이메일)(`account_email`)** → **선택 동의** 권장 (비즈니스 앱이어야 켜짐. "필수 동의"는 별도 검수가 필요할 수 있음)

![동의항목 - 닉네임·이메일 상태](../images/kakao-04-consent.png)

**3. Redirect URI 등록** — **[앱 설정] → [플랫폼 키] → REST API 키 클릭 → [REST API 키 수정]** 화면의 **"카카오 로그인 리다이렉트 URI"** 섹션에 환경별 URL을 등록합니다(→ [리다이렉트 URL 규칙](../concepts/redirect-urls.md)). ⚠️ Client Secret과 **같은 화면**입니다.
```
dev :  https://{서브도메인}.dev.jan2s.ai/api/auth/callback/kakao
rc  :  https://{서브도메인}.rc.jan2s.ai/api/auth/callback/kakao
prod:  https://{앱이름}.apps.jan2s.ai/api/auth/callback/kakao
```

![REST API 키 수정 화면의 카카오 로그인 리다이렉트 URI](../images/kakao-05-redirect-uri.png)

---

## ④ 콘솔에 입력 (dev-factory 프로젝트 설정)

1. **프로젝트 설정 → [인증] 탭** 으로 이동.
2. **환경(dev/rc/prod)** 을 고릅니다.
3. **Kakao** 섹션에 ②에서 복사한 **REST API 키**와 **Client Secret** 을 붙여넣고 **저장**.

> 💡 이 탭에는 각 provider의 **리다이렉트 URI가 복사 버튼과 함께 그대로 표시**됩니다 — ③의 등록값을 여기서 복사하면 오타가 없습니다.

![dev-factory 인증 탭 — Google/LINE/Kakao 입력 폼 + 리다이렉트 URI + sign-in 테스트](../images/factory-auth-tab.jpg)

---

## ⑤ 동작 확인 ✅

1. 인증 탭 Kakao 섹션의 **sign-in 테스트(키 검증)** 버튼을 눌러 새 탭에서 **카카오 동의 화면**이 뜨는지 확인. (consent가 뜨면 REST API 키·활성화 정상)
2. 실제 dev 앱(`https://{서브도메인}.dev.jan2s.ai`)에서 **"카카오로 로그인"** → 동의 → 앱으로 되돌아와 로그인되면 완료.

> sign-in 테스트 버튼은 위 ④의 인증 탭 화면 하단(Kakao 섹션)에 있습니다.

---

## 문제 해결

| 증상 | 원인 | 해결 |
|---|---|---|
| **KOE205** "잘못된 요청 / 서비스 설정 오류" | 카카오 로그인 미활성화, 또는 요청 scope(닉네임/이메일)가 동의항목에 미설정 | [일반] 활성화 ON + [동의항목]에서 닉네임·이메일 켜기 |
| **KOE006** "redirect URI 불일치" | Redirect URI 미등록 또는 철자/도메인/경로 불일치 | ③의 URL을 **경로(`/api/auth/callback/kakao`)까지** 정확히 등록 |
| `ERR_NAME_NOT_RESOLVED` (되돌아온 주소가 안 열림) | 등록한 도메인이 실제와 다름(언더스코어/오타) | 실제 dev 도메인(하이픈, `jan2s.ai`)으로 통일 |
| 이메일이 `null` | 이메일 선택 동의 or 비즈앱 아님 | 정상 동작. 앱은 이메일 없이도 로그인됨(신원은 카카오 계정 ID 기준) |

---

## 🔒 보안 주의

- REST API 키·Client Secret은 **환경별로 따로** 넣고, **커밋·티켓·채팅에 붙여넣지 마세요.**
- 카카오 이메일은 검증이 보장되지 않으므로, 우리 시스템은 **이메일이 아니라 (provider, 카카오 계정 ID)** 로 사용자를 식별합니다(계정 도용 방지). 이 동작은 표준이며 변경하지 마세요.

## 참고
- [리다이렉트 URL 규칙](../concepts/redirect-urls.md) · [환경 개념](../concepts/environments.md) · [용어집](../glossary.md)
- 카카오 공식 문서: <https://developers.kakao.com/docs/latest/ko/kakaologin/common>
