# 배치(Batch · Scheduled Jobs) 가이드 (Web)

> 적용 대상: 주기 작업이 필요한 web 프로젝트. **데이터 삭제·로그 정리·이메일 발송·외부 동기화·리포트 생성** 등 모든 배치를 **하나의 표준 패턴**으로 만든다.
> 아키텍처: **AWS 스케줄(EventBridge) → 배치 러너(Lambda) → 앱의 `POST /api/cron/{job}` 호출.** 실제 로직(삭제/발송 등)은 **앱 안**에 있고, 장이수(factory)는 켜고/끄고·시각·결과만 관제한다.

각 배치 = `/api/cron/{job}` 라우트 1개(작성 규약은 아래 A, 기존 잡 예시는 C-3 `billing-reconcile` 참조).

---

## A. 잡 작성 규약 (모든 잡 공통, MANDATORY)

1. **라우트**: `POST /api/cron/{job-name}` (kebab-case). 예: `/api/cron/data-purge`, `/api/cron/log-retention`, `/api/cron/email-digest`.
2. **인증**: `Authorization: Bearer ${CRON_SECRET}` (모든 잡 공유). 라우트는 `export const runtime = 'nodejs'`로 두고, 토큰 비교는 **timing-safe**(타이밍 공격 방지)로 한다 — 평문 `===`/`!==` 금지.
   ```ts
   import { timingSafeEqual } from 'crypto';
   function safeEqual(a: string, b: string): boolean {
     const ab = Buffer.from(a), bb = Buffer.from(b);
     return ab.length === bb.length && timingSafeEqual(ab, bb);   // 길이 가드 후 상수시간 비교
   }
   const secret = process.env.CRON_SECRET || undefined;
   if (!secret) return NextResponse.json({ error: 'not configured' }, { status: 503 });
   const token = request.headers.get('authorization')?.replace(/^Bearer /, '') ?? null;
   if (!token || !safeEqual(token, secret)) return NextResponse.json({ error: 'unauthorized' }, { status: 401 });
   ```
3. **유계(bounded)**: 한 콜에 전부 처리 금지. `batch_size`만큼만 처리하고 `has_more` 반환. (긴 트랜잭션/락/타임아웃 방지 — 특히 공유 RDS)
4. **dry_run**: `dry_run:true` 동작은 잡 유형에 따라 다름 — 비파괴 잡(이메일·동기화 등)은 아무 변경 없이 `candidates`만 반환; **파괴적 잡(데이터 삭제 등)의 정확한 메커니즘은 A2-4 참조**.
5. **idempotent**: 재실행해도 안전(중복 삭제/중복 발송 없음). 처리 단위마다 커밋해 재개 가능.
6. **응답(공통 형태)**:
   ```
   { "job", "dry_run",
     "candidates": N,    // 전체 대상 총량(서킷브레이커용)
     "processed": N, "ok": N,
     "remaining": M, "has_more": bool,
     "elapsed_ms": N }
   ```
7. **서킷브레이커**: `candidates`가 비정상적으로 크면 처리하지 말고 `{ aborted:true, candidates }` 반환(대량 사고 방지).
8. **단위테스트**: 인증(401/503), dry_run 무변경, 대상 선별, 유계(has_more), idempotent.
9. **manifest (MANDATORY)**: 장이수 대시보드가 잡을 **감지**하려면 앱이 잡 목록을 노출해야 한다. **이게 없으면 [감지]가 영원히 빈 결과**다.
   ⚠️ **라우트 폴더명에 `_` 접두사 금지**: Next.js app router는 `_`로 시작하는 폴더를 **private(라우팅 제외)** 로 취급한다. manifest 라우트는 반드시 `app/api/cron/manifest/route.ts` (언더스코어 없음). `_manifest`로 만들면 404 난다.
   ```
   GET /api/cron/manifest   Header: Authorization: Bearer ${CRON_SECRET}   (위 인증 동일 적용)
   200 : [ { "job": "data-purge", "desc": "유예 만료 회원 하드삭제",
             "destructive": true, "suggestedCron": "0 4 * * *" }, ... ]
   ```
   - **이 앱의 모든 cron 잡을 빠짐없이** 나열한다 — 신규 잡뿐 아니라 **기존 `billing-reconcile`도 포함**(그래야 대시보드에서 함께 관리됨).
   - `destructive`는 데이터 삭제 등 파괴적 잡이면 `true`(승격 게이트·확인 UI가 이 값을 쓴다).

> 호출자(배치 러너)는 잡을 `dry_run` → 실제 순으로, `has_more`가 false가 될 때까지(상한 내) 반복 호출한다.

---

## A2. 파괴적(데이터 삭제) 잡: 타임라인 로그 + 영구 감사기록 (MANDATORY)

데이터를 **삭제**하는 잡(예: `data-purge`, `subscription-data-purge`)은 "무엇이·누구의·언제·왜 삭제됐나"를
구조화해 남겨야 한다(대시보드 타임라인 표시 + CS 추적). **공용 코어 `src/app/api/cron/purgeShared.ts`의
헬퍼를 재사용**한다(잡마다 다시 만들지 말 것). 삭제 대상/순서 로직은 그대로 두고 **계측·리턴·감사만** 얹는다.

1. **테이블별 삭제 카운트 수집** — `makeDeletionRecorder(conn)` 사용. 각 DELETE를 `rec.del(table, sql, params)`로
   실행하면 `affectedRows`가 타임라인 이벤트(`{table, deleted, at}`)로 쌓인다(0행은 생략). SQL/순서는 기존 그대로.
2. **유저별 타임라인** — 유저 처리마다 `UserTimeline` 구성:
   `{ user_id, email, email_masked, subscription_end, days_since, started_at, committed_at, tables[], subtotal_rows, preserved[] }`.
   `email_masked`=`maskEmail()`(화면용), `email`=전체(감사용). `subscription_end`=`fetchSubscriptionEnd()`(삭제 **전에** 읽을 것 — 삭제하면 사라짐), `days_since`=`daysSince()`. `preserved`=보존되는 계정측 테이블(예: subscription-data-purge는 `['users','subscriptions','facility_memos']`; 전체삭제 잡은 `[]`).
3. **응답 확장(기존 키 유지 = 하위호환)** — A의 공통 응답에 아래를 **추가**:
   ```
   policy:{ type, retention_days }, mode:'actual'|'dry_run',
   started_at, finished_at, duration_ms, run_id, actor,
   (actual) deleted_rows_total | (dry_run) would_delete_rows_total,
   users:[ UserTimeline ]
   ```
   `run_id`=`resolveRunId(header 'x-run-id')`, `actor`=`resolveActor(header 'x-cron-actor')`.
4. **dry_run = 트랜잭션 후 ROLLBACK** — 별도 COUNT 미러 SQL을 만들지 말 것(실제 DELETE와 drift난다). 삭제를
   실제로 실행해 `affectedRows`로 정확한 "삭제예정" 수를 얻고 **롤백**한다(영속 0). 단일 삭제 경로가 두 모드를 모두 처리.
5. **영구 감사 tombstone `data_purge_audit`** — `lib/db.ts` `ensureSchema()` 마이그레이션으로 생성. **실제삭제(actual)일 때만**
   유저당 1행을 그 유저의 **삭제 트랜잭션 안에서** `writeAuditRow()`로 기록(원자성: 삭제가 커밋돼야 감사행도 남음). dry_run은 기록 안 함.
   컬럼: `job/environment/run_id/user_id/email(전체 스냅샷)/subscription_end/days_since/retention_days/deleted_rows_total/tables_json/preserved_json/actor/purged_at`.
   → users 행이 삭제돼도(전체삭제 잡) 감사행의 user_id/email 스냅샷으로 CS가 추적 가능.
6. **★ 분류 가드 등록 (필수)** — `data-purge`의 전수 분류 가드 `findUnclassifiedTables()`는 DB의 **모든** 테이블을
   `HANDLED ∪ EXCLUDED ∪ SAFE`와 대조한다. `data_purge_audit`처럼 user를 참조하지만 **삭제하면 안 되는 감사/참조 테이블은
   반드시 `EXCLUDED_TABLES`에 등록**한다. 누락하면 가드가 ABORT → 두 purge 잡이 멈추고 **CI e2e가 빨강 → 배포가 차단**된다.
   > 🔴 **Ticket #2615:** 특상법 표기 콘텐츠용 `legal_commerce_documents`, 시읍면 마스터 참조용 `municipalities` 테이블을 새로 추가하면서 `SAFE_TABLES`(전역/참조·`user_id` 없음 분류)에 등록하지 않았다. 두 테이블 모두 `facilities`/`faq`/`m_*`와 동일하게 계정 데이터가 아닌 cross-tenant 참조 테이블인데도 미분류로 남아, 단건 즉시삭제·30일 배치삭제가 **매 실행 ABORT**되어 유예 만료 계정이 전혀 삭제되지 않는 상태가 이어졌다.
   - **새 테이블을 추가하는 모든 티켓에서 지켜야 할 규칙**: `lib/db.ts ensureSchema()`에 테이블을 추가하는 즉시, 그 테이블이 (a) 특정 user를 소유/참조하는 계정 데이터인지, (b) 삭제하면 안 되는 감사/참조 테이블인지, (c) `user_id` 없는 전역·마스터·시드 데이터인지를 판단해 `HANDLED_TABLES`/`EXCLUDED_TABLES`/`SAFE_TABLES` 중 **정확히 하나**에 즉시 등록한다. "이번 티켓은 purge와 무관해 보인다"는 이유로 미루지 말 것 — `findUnclassifiedTables()`는 신규 테이블을 자동으로 unclassified 취급해 다음 purge 실행에서 즉시 ABORT시킨다.
   - **회귀 테스트**: 새 테이블을 추가하는 티켓은 `findUnclassifiedTables()`가 그 테이블을 unclassified로 보고하지 않는지, 그리고 해당 테이블만 있는 상태에서 dry_run이 abort 없이 완료되는지를 단위테스트로 검증한다.
7. **e2e 동반** — 파일명에 `e2e` 포함(`cron-{job}-e2e.test.ts`). 팩토리 CI 게이트가 자동 실행한다. 삭제 후 단언에
   **감사행 검증**도 포함(유저당 `data_purge_audit` 1행 + `tables_json` 합 == `deleted_rows_total`). 헬퍼는 `src/test/helpers/purgeFixtures.ts` 재사용.

> 저장은 **구조화 데이터(이벤트 배열)** 로만 하면 된다 — 대시보드가 그걸 한국어 타임라인으로 렌더한다(팩토리 측). 잡은 위 스키마대로 정확히 리턴하는 것까지가 책임.

---

## B. 환경변수 (배포 시 주입 — 하드코딩 금지)

| 변수 | 의미 | 기본 |
|---|---|---|
| `CRON_SECRET` | 모든 cron 잡 공통 인증 | (주입) |
| `DATA_RETENTION_DAYS` | 구독 종료 후 데이터 보관일 | 60 |
| `SUBSCRIPTION_GRACE_DAYS` | 결제 grace (기존 `GRACE_DAYS`) | 3 |
| `LOG_RETENTION_DAYS` | 로그 보관일 | 365 |

잡별로 필요한 설정은 env로 추가 주입한다.

---

## B2. 다른 앱(소스/부모 프로젝트) 호출 시 인증 시크릿은 별도 이름으로 분리한다 (MANDATORY)

> 🔴 **Ticket #2616:** 관리자(admin) 프로젝트의 회원 완전삭제 라우트가 소스 프로젝트(#80)의 단건 purge 엔드포인트를 호출하며 `Authorization` 헤더에 자기 자신의 `process.env.CRON_SECRET`을 그대로 사용했다. 배포 시 `CRON_SECRET`은 **이 앱 자신**의 cron 인증용으로 주입되는 값이라, 호출 대상인 소스 프로젝트가 기대하는 시크릿과 값이 달라 매번 401이 발생해 완전삭제가 동작하지 않았다.

**같은 이름의 env 변수라도 앱이 다르면 값도 다르다 — 절대 재사용하지 말 것.** 이 앱이 **다른 배포 앱(소스/부모 프로젝트, admin이 참조하는 프로젝트 등)의 API를 호출**할 때 쓰는 인증 시크릿은, 이 앱 자신이 **받는** 요청을 인증하는 시크릿(`CRON_SECRET` 등 자기 자신의 인바운드 인증값)과 **반드시 별도 이름의 env 변수**로 둔다.

1. **네이밍**: 호출 대상 이름을 접두사로 붙인다 — 예: `SOURCE_APP_URL`(호출할 앱의 base URL), `SOURCE_CRON_SECRET`(그 앱이 요구하는 시크릿). `CRON_SECRET`처럼 이 앱 자신의 인바운드 인증에 이미 쓰이는 이름을 아웃바운드 호출에 재사용하지 않는다.
2. **주석/문서**: 이런 크로스앱 호출 라우트의 파일 상단에 `SOURCE_APP_URL` / `SOURCE_XXX_SECRET`가 "이 앱이 호출하는 대상 앱의 계약"이라는 것과, `CRON_SECRET`(또는 이 앱 자신의 다른 인증값)은 "이 앱이 받는 요청 인증용, 아웃바운드 호출에 사용 금지"라는 것을 명시한다.
3. **미설정 처리**: 아웃바운드 전용 시크릿(`SOURCE_CRON_SECRET` 등)이 비어 있으면 500을 반환하고 fetch를 호출하지 않는다 — 미설정 상태에서 잘못된(빈 값/이 앱 자신의 값) 시크릿으로 호출을 시도하지 않는다.
4. **회귀 테스트**: 호출 시 `Authorization` 헤더가 전용 env(`SOURCE_CRON_SECRET` 등) 값을 사용하는지, 그리고 그 값이 미설정일 때 500을 반환하고 fetch가 호출되지 않는지 검증한다.

---

## C. 잡 레시피

### C-1. `data-purge` — 데이터 라이프사이클 하드삭제 (정책 §6)

> 구독 종료 후 **60일 유예 → 하드삭제**, 탈퇴 → 즉시삭제 대상, 60일 내 재구독 → 복구.
> **두 부분**: (1) 런타임 게이팅(만료 시 접근차단+삭제예약, 되돌림 가능) (2) 이 배치(유예 끝난 데이터 실제 하드삭제). **배치만 실제 삭제.**

**모델 추가** (`lib/db.ts ensureSchema`):
```sql
ALTER TABLE users ADD COLUMN purge_after DATETIME NULL DEFAULT NULL;
ALTER TABLE users ADD KEY idx_users_purge_after (purge_after);
```
- `purge_after IS NULL` = 예약 없음. `= T` = T 이후 하드삭제 대상. 데이터는 예약 기간엔 보존(복구 가능).

**마커 규칙(런타임, 상태머신)**:
| 사건 | 처리 |
|---|---|
| 구독 만료/해지 확정 | `purge_after = current_period_end + DATA_RETENTION_DAYS` |
| 재구독(active 복귀) | `purge_after = NULL` (복구) |
| 회원 탈퇴 | `purge_after = NOW()` |

**접근 게이팅(런타임)**: `purge_after` 설정 & 미구독이면 저장 데이터 접근 차단(기존 `requireSubscription`/`isSubscribedByUserId` 적용, 미구독 → `/billing`). 재구독 시 데이터가 살아있어 자동 복구.

**배치 `POST /api/cron/data-purge`** (A 규약 + 아래):
1. 대상 선별(유예 만료 + 미구독):
   ```sql
   SELECT id FROM users
    WHERE purge_after IS NOT NULL AND purge_after < NOW()
      AND id NOT IN (SELECT user_id FROM subscriptions WHERE status IN ('active','trialing'))
    LIMIT ?;   -- batch_size  (candidates는 LIMIT 없이 COUNT)
   ```
2. **유저 1명 = 트랜잭션 1개로 커밋**(부분실패 보존·재개·락 최소).
3. **하드삭제 = 실제 `DELETE FROM`** (soft-delete 아님). ⚠️ **soft-deleted 행도 함께 물리 삭제** — `deleted_at IS NULL` 필터 걸지 말 것(그 유저 전 행 제거).
4. **의존순서: 자식(잎)부터 → 부모 마지막** (FK CASCADE 없음, web_dev_guide Part 68):
   ```
   care_plan_needs/goals/services → care_plans
   assessment_details → assessments
   interviews / care_conference_records
   residents / elderly_persons
   subscription_history / subscriptions
   users (마지막)
   ```
   - 유저 소유 테이블을 **빠짐없이** 포함(스키마 조사, 누락 시 고아데이터 = §6 위반).
5. **감사**: 파괴적 잡(데이터 삭제)은 A2 섹션의 `data_purge_audit` tombstone 스키마를 따른다. 비파괴 잡은 건수/시각만 기록하고 PII 미저장.

❌ 금지: active/trialing 삭제, 마스터/공용 테이블(`m_*`/`facility_*`) 삭제, 구독상태 확인 없이 삭제 (soft-delete로 갈음 금지는 위 3번 항목 참조).

### C-2. `log-retention` — 로그 정리 (정책 §14)

```sql
DELETE FROM <log_table>
 WHERE created_at < DATE_SUB(NOW(), INTERVAL ? DAY)   -- LOG_RETENTION_DAYS(365)
 LIMIT ?;                                              -- batch_size (예: 1000)
```
- **로그성 테이블만**(앱/접근/감사 로그). 업무 데이터 절대 대상 아님.
- `affectedRows == batch_size` → `has_more=true`.

### C-3. `billing-reconcile` — 구독 재동기화 (기존, 참고)

이미 존재(`/api/cron/billing-reconcile`, `Bearer CRON_SECRET`, `?limit`). 본 배치 메커니즘으로 **함께 스케줄**된다. 신규 작성 시 위 규약 그대로.

### C-4. `email-digest` 등 — 이메일/알림 배치 (예시 골격)

발송형 배치의 idempotency 핵심 = **발송 표시 후 미발송만 선별**(중복발송 방지).
```sql
-- 대상: 아직 안 보낸 것만, 유계
SELECT id, user_id FROM notification_queue
 WHERE sent_at IS NULL AND scheduled_at <= NOW()
 LIMIT ?;                       -- batch_size
-- 각 건: 발송 시도 → 성공 시 sent_at=NOW() 표시(건별 커밋)
```
- 발송 실패는 다음 run 재시도(미표시로 남음). 외부 API(메일) rate limit 고려해 순차 처리.
- `dry_run`은 발송 없이 대상 카운트만.

> 새 잡 추가 = 이 패턴으로 `/api/cron/{job}` 라우트 1개 + (필요 시) 큐/마커 테이블 + 테스트. 장이수에서 스케줄 등록.
