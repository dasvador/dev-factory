# 배치(Batch · Managed Cron) 설계서 — 데이터 라이프사이클을 첫 잡으로

> 범용 "배포 앱용 배치(스케줄) 프레임워크" 설계. 데이터 삭제·로그 정리·이메일 발송·외부 동기화 등을 **하나의 표준 + 코드 배포와 동일한 dev→prod 승격 사다리**로 운영한다.
> 첫 소비자 = 정책 §6 데이터 저장 / §14 로그 보존 (구독종료 후 60일 유예→하드삭제, 탈퇴→즉시, 60일내 재구독→복구, 로그 365일).
> 상태: 설계 확정(구현 전). 최종본 2026-06-10.

---

## 0. 핵심 결정 (고정)

| 결정 | 값 |
|---|---|
| 잡 로직 위치 | **앱 안** (`POST /api/cron/{job}`, 티켓으로 구현) |
| 트리거 | **AWS EventBridge → 얇은 Lambda(공용 1개) → 앱 엔드포인트**. **스케줄은 prod 전용**, 팩토리 독립(컴플라이언스) |
| dev·수동 실행 | 팩토리가 엔드포인트 **직접 호출**(스케줄 불필요, NAT allowlist 기등재) |
| 가동 모델 | **코드 배포와 동일** — 티켓 → dev 자동 → **dev 검증** → prod 배포 → **prod 배치 승격(수동)** → prod 가동 |
| 잡 등록 | **티켓이 능력(엔드포인트+manifest) 생성 → 팩토리가 자동 감지**. 장이수 배치 화면 = **감시/제어판**(등록 폼 아님) |
| 승격 게이트 | `prod 승격` 잠금해제 = **dev 검증 ✅ AND prod 엔드포인트 live ✅** (둘 다) |
| 대량 처리 | 호출당 유계 배치(`batch_size`) + 루프(`has_more`), 항목당 커밋(재개·락최소·idempotent) |
| 데이터 삭제 | **하드삭제(`DELETE`)** — 의존순서, soft-deleted 행 포함. soft-delete로 갈음 금지(§6 요配慮個人情報) |
| 환경 | dev=검증(별도 DB) / **rc=승격·스케줄 자동 제외(=prod DB 공유)** / prod=실제 |
| 정책값 | 보관 **60일** · grace **3일** · 로그 **365일** (배포 env 주입·읽기전용, 변경=재배포). 운영값(cadence·batch_size)만 UI 편집 |
| 권한 | 팩토리 현재 단일 운영자(RBAC 없음). `prod 승격`=코드 prod 배포를 누르는 운영자. (RBAC는 향후) |

### 이름 매핑
가이드 `batch_jobs_guide.md` · 모델 `ps_batch_jobs`(project+env+job 1행) · Lambda `jang2su-batch-runner` · 앱 라우트 `/api/cron/{job}`(data-purge/log-retention/email-digest/billing-reconcile…) · 감지 `/api/cron/manifest` · UI 탭 "Scheduled Jobs".

---

## 1. 개념: 잡 = "능력" + "운영" 2층

| 층 | 무엇 | 누가/어떻게 | 어디 |
|---|---|---|---|
| **능력(엔드포인트)** | `/api/cron/{job}` 코드 | **티켓** (AI가 `batch_jobs_guide` 따라 구현·배포) | 앱(프로젝트) 레포 |
| **운영(스케줄)** | 언제·어느 env에서 돌릴지 | 코드 배포와 동일한 **dev 검증 → prod 승격** | 장이수(ps_batch_jobs)+AWS |

티켓 유저/기획자가 보는 그림 = **"티켓 넣으면 dev에서 돈다. prod는 배포처럼 한 번 승격한다."** (블랙박스 없음)

---

## 2. 전체 프로세스 (코드 배포 사다리에 동승)

```
                CODE 경로 (기존)                 BATCH 경로 (신규 — 동승)
─────────────────────────────────────────────────────────────────────────────────
① 티켓 등록 ────────┬──── AI가 /api/cron/{job} + manifest(cadence·파괴여부) + 테스트 구현
                    ▼
② dev 자동 배포 ────┼──── 엔드포인트 dev 배포
                    │      → 팩토리가 manifest 감지 → ps_batch_jobs(dev) 생성
                    │      → 자동 dev dry-run ("검증 대기" → "dry-run ✅")
                    ▼
③ dev 검증 ─────────┼──── 운영자 dev 실행(dry-run/실제) → "dev 검증 ✅"
                    │      (파괴적 잡은 dev 실제 실행 1회 필수)
                    ▼
④ prod 배포(수동) ──┼──── 엔드포인트 prod 배포 → 팩토리 감지 → ps_batch_jobs(prod)="승격 대기"
                    ▼
⑤ prod 배치 승격 ───┼──── [prod 승격]  (잠금해제: dev검증✅ AND prod엔드포인트 live✅)
   (수동)           │      → prod dry-run 미리보기 → [승격 확인] → EventBridge 스케줄 생성
                    ▼
⑥ prod 자동 실행 ───┴──── EventBridge(매일) → Lambda → prod 엔드포인트(루프) → 결과 대시보드
                           실패 시 SNS.  ★ 팩토리 독립.

· rc : prod DB 공유 → 승격/스케줄 자동 제외
· 스케줄(EventBridge)은 prod 전용. dev·수동 실행은 팩토리가 엔드포인트 직접 호출.
```

---

## 3. 아키텍처 (3-plane)

```
CONTROL PLANE : 장이수
  project_settings → [Scheduled Jobs] 탭 (감시/제어판)
   · ps_batch_jobs (project+env+job)
   · BatchSchedulerService(boto3): prod 승격 시 EventBridge 스케줄+SSM 생성 / 해제
   · manifest 감지(배포 후 manifest 읽어 행 upsert)
   · dev·수동 실행 = 엔드포인트 직접 호출
   · build_deploy_env_vars(): CRON_SECRET(+정책 env) 주입
   · reconcile 잡: DB↔AWS·엔드포인트 헬스 드리프트 복구
        │ prod 승격 시 provision        ▲ 실패 → (옵션) 버그티켓
        ▼                               │
SCHEDULER : AWS (prod 전용, 팩토리 독립)
  EventBridge Scheduler (prod 잡당, Asia/Tokyo, cron {id%60} 4)
        │ input {project_id, env:prod, base_url, secret_ssm_path, job, batch_size, max_*}
        ▼  Retry + DLQ(SQS)
  Lambda jang2su-batch-runner (공용 1개, VPC 불필요)
   · SSM에서 CRON_SECRET → dry-run 총량 → 상한 검사 → 실제 루프(has_more) → CloudWatch/SNS
        │ HTTPS POST  Bearer CRON_SECRET
        ▼
DATA PLANE : 각 프로젝트 앱 (prod 공개 HTTPS)
  POST /api/cron/{job}          ← 티켓 구현 (batch_jobs_guide)
   · Bearer 검증 · 유계+dry_run+카운트 · 자체 삭제상한 · idempotent
  GET  /api/cron/manifest      ← 잡 목록(이름·설명·기본cron·파괴여부)
  (데이터-라이프사이클 런타임) 만료→purge_after=period_end+60d+접근차단 / 재구독→NULL / 탈퇴→NOW()
  스키마: users.purge_after DATETIME NULL
```

---

## 4. UX / 화면

### 화면 1 — 티켓 등록 (기존) … ①
자연어 티켓. 사용자는 여기서 끝.

### 화면 2 — 배치 대시보드 (project_settings 새 탭) … ②~⑥
```
Scheduled Jobs (배치)                                  프로젝트: minnanocare-jp
잡                dev (검증)          prod (운영)            엔드포인트   마지막 결과
──────────────────────────────────────────────────────────────────────────────────
data-purge        ✅ 검증됨 6/10      ● 활성 매일04:20       ✅          삭제7 ✅
log-retention     ✅ 검증됨 6/10      ● 활성 매일04:20       ✅          1240 ✅
billing-reconcile ✅                  ● 활성 6시간           ✅          동기화3 ✅
email-digest      ✅ 검증됨 6/10      [ prod 승격 ]          ✅          dev 1건
weekly-report     ⏳ 검증 대기        [ prod 승격 🔒 ]       ✅          —
──────────────────────────────────────────────────────────────────────────────────
dev(검증)=③ / prod(운영)=⑤⑥ / 엔드포인트=live 헬스 / 🔒=dev 검증 전. rc는 자동 제외(미표시).
```

### 화면 3 — 잡 상세 … ③ 검증 + ⑤ 승격
```
┌ data-purge ──── 엔드포인트 dev✅ / prod✅ (파괴적⚠) ───────────────────────┐
│ 정책(읽기전용)  보관60일·grace3·로그365  ⓘ변경=재배포                       │
│ ┌ dev(검증) ──────────────┐  ┌ prod(운영) ─────────────────┐               │
│ │ 마지막 6/10[실제]삭제3   │  │ ● 활성 매일04:20 다음6/11    │               │
│ │ [ dev 실행 ▸ ] dry/실제  │  │ batch[100] 상한[1000]        │               │
│ │ → "dev 검증 ✅"          │  │ [비활성화][prod 지금실행]    │               │
│ └──────────────────────────┘  │ (승격 전이면 [prod 승격])    │               │
│ 이력: 6/11[스케줄]삭제7✅ · 6/10[dev]삭제3✅ └──────────────┘               │
└──────────────────────────────────────────────────────────────────────────────┘
```

### 화면 4 — prod 승격 확인 모달 … ⑤ 게이트
```
prod 승격: data-purge
  조건: dev 검증 ✅   prod 엔드포인트 live ✅
  미리보기(prod dry-run): "prod 7명 삭제 예정"
  ⚠ 실 prod 데이터 삭제 배치 가동. 스케줄 매일04:20    [취소] [승격 확인]
```

### 화면 5 — 대시보드 뱃지
`minnanocare-jp   ⏱ 배치: prod 3활성 · 1승격대기`

---

## 5. 안전장치 (검증 리뷰로 닫은 구멍 8)

| # | 구멍 | 처리 |
|---|---|---|
| 1 | dev EventBridge 낭비 | 스케줄 prod 전용. dev/수동=팩토리 직접호출. Lambda=prod 스케줄 실행만 |
| 2 | prod 엔드포인트 없이 승격 | 승격 잠금해제 = dev검증✅ AND prod엔드포인트 live✅ |
| 3 | 파괴적 잡을 dry-run만으로 검증 | 파괴적은 dev 실제 실행 1회 필요 |
| 4 | CRON_SECRET 미주입→503 | 프로젝트 단위 자동생성+주입. 503이면 "재배포" 힌트 |
| 5 | 엔드포인트 삭제 후 고아 스케줄 | reconcile이 manifest 재확인 → ⚠+알림, 자동삭제 안 함(운영자 플래그) |
| 6 | run 겹침 | 유계 루프 + 실행중 락(진행 중이면 skip) |
| 7 | rc 실수 가동 | 시스템 규칙으로 rc 승격/스케줄 원천 차단(미표시) |
| 8 | 수동 prod 실행 주체 | scheduled=Lambda(독립) / manual=팩토리 직접호출. 같은 엔드포인트 |

추가 공통: dry-run 우선, 2단 상한(Lambda+앱), 감사 `ps_audit_logs`, 실패 SNS(팩토리 무관).

---

## 6. 구현 명세

### 6-A. 팩토리 (이 repo)
| 파일 | 내용 |
|---|---|
| `app/prompt_templates/batch_jobs_guide.md` (완료) + `guide_config.json` | web 한정. `/api/cron/{job}` 규약·manifest·데이터-라이프사이클 레시피 |
| `app/models/ps_batch_jobs.py` | `id, project_id, environment, job, enabled, schedule_expr, timezone, batch_size, max_delete, destructive, dev_verified_at, prod_promoted_at, schedule_name, endpoint_health, last_run_at, last_result(JSON), status` · Unique(project_id, environment, job) |
| `app/services/batch_scheduler_service.py` | boto3: prod 승격 시 EventBridge 스케줄+SSM 생성 / 해제. `run_now`(dev·수동=직접 호출). manifest 감지. cron=`{id%60} 4` |
| `app/api/project_settings.py` | `/{pid}/batch` 목록·상세·`dev-run`·`promote`·`run`·`disable` |
| `app/templates/project_settings.html` | "Scheduled Jobs" 탭(화면2~4) |
| `app/project_settings/service.py::build_deploy_env_vars()` | `CRON_SECRET`·`DATA_RETENTION_DAYS`·`SUBSCRIPTION_GRACE_DAYS`·`LOG_RETENTION_DAYS` 주입 |
| post-commit 파이프라인 | 배포 후 `manifest` 감지 → ps_batch_jobs upsert (+dev 자동 dry-run) |
| `app/api/deploy.py` prod-cleanup | 스케줄+SSM 정리 |
| `app/services/scheduler.py` | reconcile 잡(DB↔AWS·엔드포인트 헬스) |

### 6-B. AWS (1회 부트스트랩)
account `411659464653`, ap-northeast-1. 기존 `jang2su-webhook-redirect` 배포 컨벤션 재사용.
- Lambda `jang2su-batch-runner`(python3.13, **VPC 불필요** — prod 공개). 코드 `infra/jang2su-batch-runner/`.
- SQS `jang2su-batch-dlq` · SNS `jang2su-batch-alerts`(이메일).
- IAM: Lambda role(`ssm:GetParameter /factory/batch/*`, `sns:Publish`, Logs) / Scheduler role(`lambda:InvokeFunction`) / 팩토리 role 추가(`scheduler:*`, `ssm:Put/DeleteParameter`, `lambda:InvokeFunction`).
- prod 잡당(승격 시 자동): schedule `jang2su-batch-p{id}-{job}` + SSM `/factory/batch/p{id}/prod/cron_secret`.
- 스케줄 Input: `{project_id, environment:"prod", base_url, secret_ssm_path, job, batch_size, max_delete}`.
- Lambda Function URL은 org 차단(403)이나 EventBridge는 Lambda API 직접 invoke라 무관.

### 6-C. 앱 엔드포인트 계약 (티켓 구현)
```
POST /api/cron/{job}   Header: Authorization: Bearer ${CRON_SECRET}
Body: { job, dry_run, batch_size }
200 : { job, dry_run, candidates, processed, deleted/ok, remaining, has_more, elapsed_ms }
401 토큰불일치 / 422 unknown job / 503 secret 미설정
GET /api/cron/manifest → [{ job, desc, destructive, suggestedCron }]
```
- 유계+dry_run+카운트, 항목당 커밋, idempotent, 자체 상한. (`/api/cron/billing-reconcile` 골격 복사)

### 6-D. 데이터 plane (data-purge, minnanocare #80 티켓)
1. `users.purge_after DATETIME NULL` + index (`ensureSchema`).
2. 게이팅: 만료→`period_end+60d`+접근차단 / 재구독→NULL / 탈퇴→NOW().
3. `/api/cron/data-purge`: 유예 만료+미구독 → 의존순서 하드삭제(soft-deleted 포함, 유저당 커밋) + 감사(PII 미저장).
4. `/api/cron/log-retention`: 로그성 테이블 365일 경과분 유계 삭제.

---

## 7. 데이터 라이프사이클 상태머신

```
                 해지/만료 확정
   active ─────────────────────▶ grace_gated ──60일&미구독──▶ [data-purge 하드삭제]
   (접근O)   purge_after=만료+60d   (접근X·보존)
     ▲              │ 재구독(purge_after=NULL·복구)
     └──────────────┘
   탈퇴 ──▶ purge_after=NOW() ──배치──▶ [하드삭제] (재가입 복구불가)
   로그 ──+365일──▶ [log-retention]
```

---

## 8. 빌드 로드맵

| 단계 | 내용 | 게이트 |
|---|---|---|
| **P0** | 본 설계서 고정 (완료) | — |
| **P1** | 팩토리: `ps_batch_jobs`+대시보드(화면2~4)+manifest 감지+dev 실행(직접)+승격 게이트 로직 (가이드는 완료) | 단위테스트 |
| **P2** | AWS 부트스트랩: Lambda·SNS·DLQ·IAM | smoke test |
| **P3** | 첫 잡 data-purge: #80 티켓(엔드포인트+manifest+purge_after+게이팅) → dev 배포·감지·**dev 실제 검증** | dev dry-run+실제 |
| **P4** | data-purge **prod 승격** + log-retention/billing-reconcile 동일 적용 → 야간 모니터 | 첫 prod run |

---

## 9. P0 조사 결과 + 기존 인프라 재사용

- minnanocare `/api/cron/billing-reconcile` 이미 존재: `Bearer CRON_SECRET`+`?limit`+카운트 = **본 규약과 동일**. **트리거는 전무(휴면)** → 본 메커니즘이 billing-reconcile도 함께 가동.
- 스키마 완비: `current_period_end`/`cancel_at`/`GRACE_DAYS=3`/`subscription_history` + soft-delete(`deleted_at`+generated `live_user`)+의존테이블.
- `infra/jang2su-webhook-redirect/`: Lambda 배포 컨벤션·account·시크릿 주입 패턴 선례. **차이**: batch-runner는 prod 공개 대상이라 VPC 불필요.
- 일반화: 데이터 라이프사이클은 **첫 잡**. 이메일/동기화/리포트 등 모든 주기 작업이 같은 프레임워크(티켓→dev→승격→prod)로 흡수.
```
