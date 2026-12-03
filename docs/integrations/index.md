# 프로젝트 설정(연동) 매뉴얼

프로젝트 설정 콘솔에서 각 프로젝트에 **소셜 로그인·결제·메일·스토리지** 같은 외부 서비스를 붙이는 방법을 안내합니다. 개발 지식이 없어도 따라 할 수 있게 단계별로 설명합니다.

> 설정 콘솔 위치: 상단 프로젝트 선택 → **프로젝트 설정**(`/project/settings/{프로젝트명}`)

## 무엇을 붙이려고 하시나요?

| 하고 싶은 것 | 가이드 | 외부에서 키를 받아야 함 |
|---|---|---|
| 구글 로그인 | [소셜 로그인 · Google](guides/auth-google.md) | Google Cloud Console |
| 라인(LINE) 로그인 | [소셜 로그인 · LINE](guides/auth-line.md) | LINE Developers |
| 카카오 로그인 | [소셜 로그인 · Kakao](guides/auth-kakao.md) | Kakao Developers |
| 결제(구독/단건) | [결제 · Stripe](guides/payment-stripe.md) | Stripe 대시보드 |
| 이메일 발송 | [메일 · SMTP(Resend)](guides/mail-resend.md) | Resend |
| 파일 저장 | [스토리지 · S3](guides/storage-s3.md) | AWS |
| 정기 실행(배치) | [스케줄 잡](guides/scheduled-jobs.md) | — |
| 데이터 복사 | [데이터 마이그레이션](guides/data-migration.md) | — |
| 문서 지식베이스 | [지식베이스 · RAG](guides/knowledge-base.md) | — |

## 프로젝트를 어떻게 구성할까

| 하고 싶은 것 | 가이드 |
|---|---|
| 운영 중인 앱의 **데이터를 관리하는 별도 관리자 화면**을 만들기 | [어드민 프로젝트](guides/admin-project.md) |
| 개발용(dev 브랜치) 프로젝트에서 만든 것을 **출시용(main) 프로젝트로 합치기** | [브랜치별 프로젝트 합치기](guides/project-merge.md) |

## 시작하기 전에 (모두 공통)

- **환경(dev/rc/prod)** 개념을 먼저 이해하세요 → [환경 개념](concepts/environments.md). 자격증명은 **환경마다 따로** 넣습니다.
- 로그인·결제처럼 외부로 되돌아오는 연동은 **리다이렉트(콜백) URL** 을 provider에 정확히 등록해야 합니다 → [리다이렉트 URL 규칙](concepts/redirect-urls.md).
- 막히면 → [자주 겪는 오류](troubleshooting.md) · 용어가 낯설면 → [용어집](glossary.md).

## 이 매뉴얼을 읽는 법

각 가이드는 항상 같은 순서입니다:
**① 시작 전 준비 → ② 외부에서 키 받기 → ③ 리다이렉트 URL 등록 → ④ 콘솔에 입력 → ⑤ 동작 확인 → 문제 해결 → 보안 주의**

> 🔒 **공통 보안 원칙**: 자격증명(secret/키)은 **티켓·채팅·커밋에 절대 붙여넣지 마세요.** 콘솔에만 입력하고, 환경마다 다른 값을 씁니다.
