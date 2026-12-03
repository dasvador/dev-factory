# Web Development Guide (Next.js)

## ⚠️ MANDATORY - Required Items (Priority Order)

1. ✅ **Responsive Design**: Mobile/tablet/desktop support. Containers: `width: 100%` + `maxWidth`. Min 2 media queries — **새로 만든 `*.module.css` 파일 각각이** 최소 2개(태블릿 768px + 데스크톱 1024px+)를 가져야 한다. `@media` 가 하나뿐인 새 파일은 이 항목 위반이다 (2026-09-25 계측에서 실제로 걸린 형태).
2. ✅ **Error Handling**: try-catch on all async ops. React Error Boundary.
3. ✅ **Console Logging**: Use pre-built `src/utils/logger.ts` with timestamps.
4. ✅ **Log Collection SDK**: Insert in `app/layout.tsx` (see Part 4).
5. ✅ **GA4 Analytics**: Insert Google Analytics in `app/layout.tsx` (see Part 5).
6. ✅ **CSS Files Recommended**: Prefer CSS files over inline styles.
7. ✅ **Accessibility (ARIA)**: All forms MUST follow ARIA accessibility patterns (see Part 8). **모든 `<input>`/`<textarea>`/`<select>` 는 `htmlFor`/`id` 로 묶인 _보이는_ `<label>` 이 있어야 한다** — `aria-label` 이나 `placeholder` 로 대신할 수 없다(placeholder 는 입력을 시작하면 사라져 시각 사용자에게 라벨이 남지 않는다).
8. ✅ **Server/Client Component Distinction**: Default=Server. `'use client'` for `useState`/`useEffect`/`onClick`. **`'use client'` components MUST NOT import (even transitively) from files that import `@/lib/db`, `mysql2`, or `node:*` built-ins** — this causes `UnhandledSchemeError` build failures. Split shared constants/types into a zero-dep `*Constants.ts`/`*Types.ts` file (see Part 111).
9. ✅ **No Hardcoded Ports**: Use env `PORT` (Next.js auto-recognizes).
   ```typescript
   // ✅ SSR Internal API Fetch — never hardcode localhost:3000
   const baseUrl = process.env.NEXT_PUBLIC_BASE_URL
     || `http://localhost:${process.env.PORT || 3000}`;
   const res = await fetch(`${baseUrl}/api/...`, { cache: 'no-store' });
   ```
10. ✅ **API Route Dynamic Rendering**: `export const dynamic = 'force-dynamic';` as first line of ALL API Route files.
11. ✅ **Korean/Japanese/CJK Font**: Projects with Korean OR Japanese UI text MUST load a web font via a runtime Google Fonts CSS2 `<link>` in `layout.tsx`'s `<head>` (Noto Sans KR / Noto Sans JP) + a `--font-*` CSS variable declared in `globals.css` `:root`. **Never use `next/font/google`** — it fetches fonts at `next build` time and this factory's build hosts have no outbound network access, so it fails the build 100% of the time (Ticket #3278; see Part 151). System-only stacks (`Hiragino*`, `Apple SD Gothic*`, `-apple-system`) render blank on Linux/CI/headless. Per-page CSS must not override `layout.tsx` with a system-only stack — prepend the font variable instead (Ticket #1656). Add `input, textarea, select, button { font-family: inherit; }` to `globals.css` — `<button>` UA defaults to Arial which has no CJK glyphs (Ticket #1762).
12. ✅ **Package Installation Prohibited**: NEVER run `npm install`. Only edit `package.json`. Exception: `npm install --package-lock-only` if lock file missing. Verify `.gitignore` includes `node_modules/`.
   - **Every `import`/`require` of an external package MUST exist in `package.json` dependencies** (not just devDependencies for runtime modules). `MODULE_NOT_FOUND` at runtime means it was missing from dependencies (Ticket #2168: `nodemailer` was used but not declared — OTP emails silently failed in production).
   - **Avoid packages with postinstall binary-download scripts** (e.g., `ffmpeg-static`, `phantomjs-prebuilt`, `puppeteer`). These download binaries from GitHub during `npm install` and fail in air-gapped build environments (HTTP 504). Prefer self-contained alternatives like `@ffmpeg-installer/ffmpeg` that bundle the binary (Ticket #2173).
13. ✅ **Favicon & OG Image**: Full checklist — favicon.ico/16/32/apple-touch-icon in `public/`, `app/layout.tsx` metadata. OG: 1200x630px, `og:image` + `twitter:image` + `summary_large_image`. Grep all HTML files for consistency.
14. ✅ **Clipboard HTTP Fallback**: All copy buttons MUST check `navigator.clipboard` + provide `execCommand` fallback (see Part 10).
15. ✅ **GA4 Guards**: All `gtag()` calls MUST have `typeof gtag === 'function'` guard (see Part 5).
16. ✅ **Node.js Version Pinning**: ALL THREE pieces required (Tickets #1719, #1721): (a) `package.json` declares `"engines": { "node": ">=20.9.0" }` and `"scripts": { "build": "bash scripts/build.sh" }`, (b) root-level `.nvmrc` contains `20.9.0`, (c) executable `scripts/build.sh` sources `~/.nvm/nvm.sh`, runs `nvm use`, then `next build`. Declarative pins alone do NOT switch the active Node — the dev-factory CI runner runs whatever Node is on `PATH` (still 18) unless `nvm use` is explicitly invoked. See Part 7 — Node.js Runtime Pinning for the full pattern with the nvm-missing fallthrough guard.
17. ✅ **DB Init on Boot**: keep the PRE-BUILT public `src/app/api/health/route.ts` (calls `initDb()`); the factory's post-deploy warm-up pings it so `ensureSchema()` + migrations + boot seeds apply without traffic (a zero-traffic deploy otherwise leaves DB-seeding tickets "completed" but data-empty — Ticket #2015). 🚫 Do NOT add `src/instrumentation.ts` importing mysql2 — it breaks the Next 14 build (#428/#429). See Part 0 — DB Init on Boot.

18. ✅ **Font Size = Design Token**: `*.module.css` 안에 `font-size` 리터럴(`20px`, `0.95rem` …) 금지. `globals.css` `:root` 의 `--text-*` 토큰만 쓴다(`font-size: var(--text-body);`). 맞는 토큰이 없으면 **역할 이름**으로 새 토큰을 `:root` 에 추가하고 그것을 참조할 것 — 리터럴을 남기지 말 것 (Part 2, Ticket #3077).
19. ✅ **Buttons in a Column-Flex Container**: 모바일에서 `flex-direction: column` 으로 바뀌는 flex 컨테이너 안의 `<button>` 은 `align-self: flex-start` 를 명시해야 한다. 안 쓰면(또는 `align-self: stretch`/`width: 100%` 를 쓰면) 버튼이 화면 너비로 늘어나 compact/outline 모양을 잃는다 (Part 2 Key Rules, Ticket #2704).

---

# Part 0: Database Configuration

## MySQL Usage

Use MySQL DB via API Routes for multi-user data. Driver: `mysql2/promise` (pure JS, no native compilation).

### 🚨 Project-Specific Schema

Each project uses schema `p{project_id}_db` (e.g., project_id=11 → `p11_db`).
**DEV/RC/PROD가 모두 동일 스키마 `p{project_id}_db`를 사용한다** — RC 전용 스키마는 없으며, RC와 DEV는 BETA RDS의 같은 schema를 공유한다 (세션은 환경별 JWT 시크릿으로 분리됨).

🚨 **스키마명은 `process.env.DB_NAME`에서만 읽는다. 하드코딩·fallback 금지.**
`'p11_db'` 같은 리터럴을 절대 코드에 남기지 말 것 — **fallback 도 안 된다.**

> **왜 fallback이 금지인가 (실제 사고, 2026-07-30)**: project_90에서 브랜치를 파생해 만든 project_91이
> `const SCHEMA_NAME = 'p90_db'`를 그대로 물려받았다. 배포 시 `DB_NAME=p91_db`가 정상 주입됐는데도
> 코드가 그 값을 읽지 않아, **데모 앱이 부모 프로젝트의 dev DB에 붙어 계정 데이터를 덮어썼다.**
> fallback에 박히는 값은 언제나 **파생 시점의 부모 project_id**이므로, fallback은 안전망이 아니라
> 파생 프로젝트를 조용히 남의 DB로 보내는 통로다. 없으면 즉시 터지고, 있으면 몇 주 뒤에 데이터로 터진다.

### Environment Separation

DB 자격증명(`DB_HOST`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`)은 배포 시 `process.env`로 주입됨 — `.env` 파일 생성 금지, 하드코드 금지.

### lib/db.ts Implementation

🚨 Copy this code exactly. `ensureSchema()` creates DB if missing — never omit it.

```typescript
import mysql, { Pool, RowDataPacket, ResultSetHeader } from 'mysql2/promise';
import { logger } from '@/utils/logger';

// 모든 환경(dev/rc/prod)이 동일 스키마 p{id}_db 사용 — 배포 시 DB_NAME으로 주입됨.
//
// 🚨 반드시 이 형태로 쓸 것. 두 가지가 동시에 지켜져야 한다.
//   (1) 하드코딩·fallback 없음 — 파생 프로젝트가 부모 DB에 붙는 사고를 막는다.
//   (2) 모듈 최상단이 아니라 "함수 안에서" 읽는다 — 최상단에서 throw 하면 next build 가 깨진다.
//       next build 의 page data 수집 단계는 API 라우트 모듈을 import 하고, import 만으로
//       최상단 코드가 실행된다. 빌드는 CI 워크스페이스에서 돌아 DB_NAME 이 없는 것이 정상이다.
//       (실측: "Failed to collect page data for /api/..." 로 빌드 전체 실패)
function schemaName(): string {
  const name = process.env.DB_NAME;
  if (!name) throw new Error('DB_NAME 환경변수가 없어 DB에 접속할 수 없습니다.');
  return name;
}

let pool: Pool | null = null;
let initPromise: Promise<void> | null = null;

async function ensureSchema(): Promise<void> {
  const tempConn = await mysql.createConnection({
    host: process.env.DB_HOST,
    port: Number(process.env.DB_PORT) || 3306,
    user: process.env.DB_USER,
    password: process.env.DB_PASSWORD,
  });
  try {
    await tempConn.execute(
      `CREATE DATABASE IF NOT EXISTS \`${schemaName()}\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci`
    );
  } finally {
    await tempConn.end(); // MUST be in finally — prevents connection leak on execute failure (Ticket #1311)
  }
}

export function getPool(): Pool {
  if (!pool) {
    pool = mysql.createPool({
      host: process.env.DB_HOST,
      port: Number(process.env.DB_PORT) || 3306,
      user: process.env.DB_USER,
      password: process.env.DB_PASSWORD,
      database: schemaName(),
      waitForConnections: true,
      connectionLimit: 10,
      queueLimit: 0,
      charset: 'utf8mb4',
      dateStrings: ['DATE'],  // ← MANDATORY: return DATE columns as 'YYYY-MM-DD' strings, not UTC Date objects (Ticket #2298)
    });
  }
  return pool;
}

// Promise caching prevents race conditions (Ticket #1211)
export async function initDb() {
  if (pool) return;
  if (!initPromise) { initPromise = _doInit(); }
  return initPromise;
}

// Transient errors only — retry with backoff. Non-transient (e.g. auth) fails immediately.
const TRANSIENT_DB_ERROR_CODES = new Set([
  'ECONNREFUSED', 'ETIMEDOUT', 'ENOTFOUND', 'EHOSTUNREACH',
  'PROTOCOL_CONNECTION_LOST', 'ECONNRESET',
]);

async function _doInit() {
  const MAX_ATTEMPTS = 3;
  const DELAYS_MS = [300, 800];
  for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt++) {
    try {
      await ensureSchema();
      const p = getPool();
      // Add your CREATE TABLE statements here
      await p.execute(`CREATE TABLE IF NOT EXISTS users (
        id INT AUTO_INCREMENT PRIMARY KEY,
        name VARCHAR(255) NOT NULL,
        email VARCHAR(255) UNIQUE NOT NULL,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
      )`);
      return;
    } catch (error) {
      pool = null;
      initPromise = null; // Reset both on failure (Tickets #1216, #1219)
      const code = (error as { code?: string })?.code;
      const isTransient = code ? TRANSIENT_DB_ERROR_CODES.has(code) : false;
      if (!isTransient || attempt === MAX_ATTEMPTS) throw error;
      await new Promise((r) => setTimeout(r, DELAYS_MS[attempt - 1]));
    }
  }
}

export async function resetDb() {
  const p = getPool();
  await p.execute('DROP TABLE IF EXISTS users');
  pool = null;
  initPromise = null;
  await initDb();
}
```

> 🔴 **Recurring Bug (Ticket #2708):** right after a fresh deploy, the DB container may not yet
> accept connections when the app's first request arrives (`ECONNREFUSED`/`ETIMEDOUT` etc.) —
> with no retry, `initDb()` throws on that first request and **every** route that calls it
> (login, health check, any DB-backed API) returns 500 until the *next* request happens to land
> after the container is ready. `_doInit()` MUST retry a **small, fixed set of transient
> connection error codes** (above) with short backoff, and fail immediately (no retry) on
> anything else — e.g. a credential/permission error will never succeed on retry and should
> surface right away, not add latency.

### 🚨 테이블 재사용 규율 (중복 테이블 방지 — Tickets #2128~2160)

> 🔴 **Recurring Bug:** 새 기능을 추가할 때 **기존 테이블을 재사용하지 않고 비슷한 테이블을 새로 만들어** 같은 정보가 여러 테이블에 흩어지고, 소비처가 서로 다른 테이블을 읽어 화면 데이터가 비거나 어긋나는 문제(예: `care_manager_meetings`를 ALTER/rename 없이 DROP하고 `care_conference_records`로 재생성; `care_plans`/`care_plan2`로 같은 데이터 분산).

**반드시 지킬 것:**
1. **새 테이블을 만들기 전에, 프롬프트의 `## 현재 DB 스키마 (정본)` 섹션(주입되는 경우)과 `lib/db.ts`의 기존 `CREATE TABLE`들을 먼저 확인**하라. 같은 개념의 테이블이 이미 있으면 **그것을 재사용**한다.
2. **한 개념 = 한 테이블.** 같은 개념을 `xxx`와 `xxx2`/`new_xxx`/`xxx_v2`처럼 **평행 테이블로 쪼개지 마라.**
3. **구조 변경은 `ALTER TABLE`로.** 컬럼 추가/삭제/변경은 기존 테이블을 ALTER (멱등: 존재 확인 후 또는 dup 에러 무시).
4. **테이블을 갈아엎어야 하면 "새 이름 생성"이 아니라 정식 rename/migration**: `ALTER TABLE old RENAME TO new`, 또는 (신규 생성 → 데이터 복사 → 옛 테이블 DROP)을 **한 마이그레이션 안에서** 완결. 옛 테이블을 그냥 남겨두지 마라(고아 테이블 금지).
5. **개념↔테이블 매핑을 따르라** (예: 第1表=`care_plans`, 第2表=`care_plan2`, 第3表=`weekly_service_plans`, 第4表=`care_conference_records`). 일본어 표 이름으로 새 테이블을 만들지 말 것.

### 🚨 "사용자당 단일 레코드" 테이블 규율 (빈 화면 방지)

> 🔴 **Recurring Bug:** "사용자당 1행"이 의도인 테이블(예: `care_plans`·`care_plan2`·`weekly_service_plans`)을 **컨벤션으로만** 지키면, 어떤 경로가 2번째 라이브 행을 만들어 → 화면은 **최신(빈) 행**을 보여주고 자식 데이터(needs/goals/slots)는 **옛 행**에 남아 **"데이터 없음 / ニーズが登録されていません"** 발생.

"사용자당 라이브 1행" 테이블은 **반드시 DB로 강제 + upsert**로 다룰 것:
1. **DB 강제(생성컬럼 UNIQUE)**: MySQL은 부분 unique index가 없으므로, **생성컬럼 + UNIQUE**로 우회한다. `ensureSchema`에 멱등 마이그레이션으로:
   ```sql
   ALTER TABLE care_plan2 ADD COLUMN live_user INT UNSIGNED
     GENERATED ALWAYS AS (IF(deleted_at IS NULL, user_id, NULL)) VIRTUAL;   -- ER_DUP_FIELDNAME 무시
   ALTER TABLE care_plan2 ADD UNIQUE KEY uq_care_plan2_live_user (live_user); -- ER_DUP_KEYNAME 무시
   ```
   soft-delete 행은 `live_user`가 NULL → 충돌 안 함(면제), 라이브 행은 사용자당 1개만 허용.
2. **생성은 새 INSERT 금지 → upsert(in-place)**: 라이브 행이 있으면 **같은 id로 업데이트**해 자식 FK가 끊기지 않게.
   ```sql
   INSERT INTO care_plan2 (user_id, ...) VALUES (?, ...)
   ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id), col = VALUES(col), ...;  -- result.insertId = 기존 행 id
   ```
3. **새 부모 행을 만들면 자식(needs/goals/slots)도 그 행 id에 다시 연결**(고아 자식 금지).

### initDb() Call Rules

> 🔴 **Recurring Bug (Tickets #222, #1211, #1216, #1219):** `initDb()` must be called with `await` inside each handler. Never call at module top-level or use `getPool()` without `initDb()`.

```typescript
// ✅ CORRECT: await initDb() in every handler
export async function GET() {
  await initDb();
  const pool = getPool();
  const [rows] = await pool.execute<RowDataPacket[]>('SELECT * FROM users');
  return NextResponse.json(rows);
}
```

### DB Init on Boot — PRE-BUILT public `/api/health` + factory warm-up (NOT `instrumentation.ts`)

> 🔴 **Ticket #2015:** A seed ticket added 15 residents + interview records via an idempotent `seedElderlyForJuksun()` wired into `_doInit()`. The code, schema, and idempotency were all correct, the build passed, and the ticket was marked **COMPLETED** — yet the dev DB stayed empty. Cause: `_doInit()` runs **lazily on the first DB query**. The freshly deployed container had taken zero DB-touching requests (`/` and `/api/auth/session` don't hit the DB), so the seed never ran. "COMPLETED" meant "code deployed", not "data present".

**The DB must initialise without waiting for the first real request.** This is handled by a **PRE-BUILT public `src/app/api/health/route.ts`** that calls `await initDb()` (→ `ensureSchema()` + migrations + boot seeds). The factory's **post-deploy warm-up pings it automatically** after every dev/rc deploy, so a zero-traffic container still applies schema/seeds on deploy.

```typescript
// ✅ PRE-BUILT: src/app/api/health/route.ts (public, no auth). Do NOT modify/remove.
import { initDb } from '@/lib/db';
export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';
export async function GET() {
  try { await initDb(); return Response.json({ ok: true }); }
  catch (err) {
    return Response.json({ ok: false, error: err instanceof Error ? err.message : String(err) }, { status: 500 });
  }
}
```

**Rules:**
1. **Keep `/api/health` PUBLIC** — no `requireSession`/auth. The factory warm-up must reach it for `initDb()` to run.
2. **🚫 Do NOT add `src/instrumentation.ts` that imports `@/lib/db` (mysql2).** On the current Next.js 14 template it **breaks the build** — webpack can't bundle Node built-ins (`string_decoder`, `crypto`, `node:diagnostics_channel`) traced from the instrumentation entry; `serverComponentsExternalPackages: ['mysql2']` alone does NOT fix it (Tickets #428/#429, reverted). The `/api/health` + warm-up path is the safe, version-independent replacement.
3. This warm-up route is **additive** — the per-handler `await initDb()` (see initDb() Call Rules above) remains the correctness backstop and must NOT be removed.
4. **🔴 Keep `ensureSchema()` boot-fast — move heavy backfills/index builds off the boot path (MANDATORY, Ticket #2637):** `ensureSchema()` runs synchronously inside `initDb()`, which the health check calls during Coolify's rolling-update `start_period` (30s). A heavy migration here — a row-by-row backfill over a large table, or a synchronous `ADD FULLTEXT INDEX` — can outrun that window, causing the health check to fail, the deploy to roll back or loop, and (mid-migration) a long write-lock on the table for every other request.
   - **Schema/column DDL** (small `ALTER TABLE ADD COLUMN`, table creation) is fine to keep in `ensureSchema()` — it stays fast.
   - **Data backfills and index builds** move to a **fire-and-forget background task** kicked off after `ensureSchema()` returns, on its own connection, so `initDb()` (and the health check) returns immediately:
     ```typescript
     // ✅ ensureSchema() stays fast: schema/column checks only
     export async function ensureSchema(): Promise<void> {
       // ... ALTER TABLE / CREATE TABLE checks (fast) ...
       void runBackfillInBackground(); // fire-and-forget — do NOT await
     }
     ```
   - **Batch, don't row-by-row:** a large backfill must run as chunked bulk `UPDATE`s (e.g. `CASE/WHEN` over a batch of IDs, or `WHERE id BETWEEN ? AND ?`), not one `UPDATE` per row — row-by-row over a large table is itself slow enough to cause the same lock/timeout problems even off the boot path.
   - **Gate dependent behavior with a readiness flag + degrade-fallback:** if a feature depends on the backfill/index (e.g. full-text search needs the `FULLTEXT` index built), track completion (e.g. a `system_flags` row or in-memory flag) and have the dependent query **fall back to a slower-but-correct path** until ready (e.g. `MATCH() AGAINST()` full-text search falls back to `LIKE '%term%'` until the index finishes) — never block the request waiting for the background job, and never query a FULLTEXT index that doesn't exist yet.

### DB Rules Summary

- **🔴 No `FOREIGN KEY ... REFERENCES` in ANY `CREATE TABLE`/`ALTER TABLE`, ever — including later edits to an existing `ensureSchema()`** (Tickets #1189, #2709): the DB user lacks the `REFERENCES` privilege, so **any** DDL containing it throws `REFERENCES command denied` on every `initDb()` call, taking down `/api/health` and every DB-backed route — not just the table it was added to. This has recurred even on projects where `ensureSchema()` was written correctly at first: a later ticket adding a *new* table/column reached for `FOREIGN KEY` out of habit. Before touching `ensureSchema()`, grep the existing DDL for the pattern — if it's absent, keep it that way. Manage relationships at app level. **This means CASCADE DELETE does not happen automatically** — when deleting an entity, you MUST explicitly soft-delete or delete all child/related rows in the same transaction.
  - **🔴 Enumerate dependents by grepping the FK-style column, not by memory of "the obvious ones" (Ticket #2641):** `deleteInquiryThread(id)` deleted `inquiry_messages` → `inquiry_threads` but missed `inquiry_notes` — a third table that also carries `thread_id` — leaving orphan rows with PII. Before writing/reviewing any delete function, grep the whole schema/codebase for every column named `{parent}_id` (or the parent's actual PK-reference naming convention) across all tables/repositories, not just the tables that came to mind first — the messages/threads relationship was intuitive, the notes relationship was easy to forget precisely because it wasn't the "main" child table.
  - **Delete children in dependency order, all within the same transaction/rollback scope**, so a mid-delete failure leaves nothing orphaned (all rows preserved on rollback, or all rows gone on success — never a partial deletion).
  - **Regression test**: seed the parent WITH rows in every child table (including the easy-to-forget ones), delete the parent, assert every child table has zero matching rows; also assert a failure partway through the transaction rolls back all of them together.
- **🔴 Never seed an initial admin/default account with a hardcoded fallback password** (Ticket #2707): `process.env.INITIAL_ADMIN_PASSWORD || 'admin1234'`-style code creates a publicly-known `admin`/`admin1234` login the moment the env var isn't set — and the factory's own deploys do NOT inject `INITIAL_ADMIN_PASSWORD`, so the fallback is what actually ships. If a seed function creates an initial privileged account, generate a random password server-side when the env var is absent (`crypto.randomBytes(18).toString('base64url')` or similar — never a string literal), and log it **once**, at the moment the account is first created (e.g. `logger.warn('Initial admin password generated', { password })`), so an operator can retrieve it from deploy logs. Do NOT throw/fail boot when the env var is missing — that would fail `initDb()` → `/api/health` → roll back the whole deploy.
- **UNIQUE-indexed VARCHAR columns must respect InnoDB's 3072-byte index-key limit under utf8mb4 (4 bytes/char)** (Ticket #2492): `rfc_message_id VARCHAR(998) UNIQUE` → 998×4 = 3992 bytes > 3072 → `CREATE TABLE` throws `ERROR 1071 (42000): Specified key was too long` and `_doInit()`'s migration chain aborts at that table, silently leaving it (and anything after it) missing from the live DB — surfacing later as an unrelated 500 on whatever endpoint queries the missing table. Before marking any column `UNIQUE`, check `max_length × 4 ≤ 3072` (i.e. `max_length ≤ 766`); prefer `VARCHAR(255)` unless the field genuinely needs more. A non-indexed column (e.g. `subject VARCHAR(998)` with no `UNIQUE`) has no such limit — this check applies ONLY to indexed columns.
- **Independent migrations**: Each `ALTER TABLE` MUST be in its own try-catch. Never chain multiple ALTERs in one try block — if the first fails (e.g., column already exists), all subsequent migrations are skipped (Ticket #1509).
- **No `IF NOT EXISTS` in ALTER TABLE**: `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` is **MariaDB-only syntax** — MySQL throws a syntax error. Wrap each `ALTER TABLE ADD COLUMN` in a try-catch and ignore `ER_DUP_FIELDNAME` ("Duplicate column name") errors instead (Ticket #1635):
  ```typescript
  // ✅ CORRECT: MySQL-compatible migration
  try {
    await pool.execute('ALTER TABLE scripts ADD COLUMN status_message VARCHAR(200) NULL');
  } catch (err: unknown) {
    const mysqlErr = err as { code?: string };
    if (mysqlErr.code !== 'ER_DUP_FIELDNAME') throw err; // Column already exists — safe to ignore
  }

  // ❌ WRONG: MariaDB-only syntax — fails on MySQL
  await pool.execute('ALTER TABLE scripts ADD COLUMN IF NOT EXISTS status_message VARCHAR(200) NULL');
  ```
- **Use `export type`** for re-exports: `export type { RowDataPacket, ResultSetHeader }` (isolatedModules, Ticket #1185)
- **`pool.query` for `LIMIT ? OFFSET ?` pagination** — `pool.execute()` uses MySQL server-side prepared statements, which **reject bound parameters at the `LIMIT`/`OFFSET` positions** on many MySQL/MariaDB versions. Symptom: `Incorrect arguments to mysqld_stmt_execute`, and the entire list endpoint returns 500.
  ```typescript
  // ❌ WRONG: pool.execute with LIMIT/OFFSET → "Incorrect arguments to mysqld_stmt_execute"
  await pool.execute(
    'SELECT * FROM residents WHERE facility_id = ? ORDER BY id LIMIT ? OFFSET ?',
    [facilityId, limit, offset]
  );

  // ✅ CORRECT: pool.query — client-side parameter escaping handles LIMIT/OFFSET
  await pool.query(
    'SELECT * FROM residents WHERE facility_id = ? ORDER BY id LIMIT ? OFFSET ?',
    [facilityId, limit, offset]
  );
  ```
  **Rules** (Ticket #1749):
  - If your `query()` wrapper in `src/lib/db.ts` uses `pool.execute`, you have this bug latent — any list endpoint with bound `LIMIT/OFFSET` will 500. Either switch the wrapper to `pool.query`, OR inline integer-validated `LIMIT ${n} OFFSET ${m}` at every call site.
  - Security: `pool.query` still parameter-escapes — it is **not** less safe than `pool.execute` for `WHERE`-clause user input. The difference is only in how parameters are bound on the wire.
  - When updating the `query()` wrapper, also update all unit-test mocks: tests that mock `pool.execute` only will silently pass while production breaks. Add `query: mockExecute` to every `createPool` mock so both code paths share one handler.
  - Add a regression test that asserts `query()` calls `pool.query` (not `pool.execute`) and that page-size boundary values (1, 100, >100 clamp, page<1 clamp) reach the SQL as the last two bound args.
- **Every list/GET endpoint over a monotonically-growing table MUST have a defensive `LIMIT`+`OFFSET` cap, even with no pagination UI (MANDATORY — Ticket #2442):**
  > 🔴 **Ticket #2442:** `GET /api/care-records` (and 5 sibling list endpoints) returned the
  > **entire table** with no `LIMIT` when the request had no filters. `care_records`/`care_shifts`
  > grow by one row per shift (each row carrying multi-field JSON blobs), so as usage accumulates
  > a single unfiltered request loads thousands of rows → slow response + memory spike (OOM risk).
  - Add a shared `src/lib/pagination.ts` helper that parses `?page`/`?page_size` from the request
    URL and returns `{ limit, offset }` — **always** apply a default (e.g. 100) and a hard max
    clamp (e.g. 200) even when the caller passes nothing or an out-of-range value:
    ```typescript
    // src/lib/pagination.ts
    const DEFAULT_PAGE_SIZE = 100;
    const MAX_PAGE_SIZE = 200;

    export function parsePagination(url: URL): { limit: number; offset: number } {
      const page = Math.max(1, parseInt(url.searchParams.get('page') ?? '1', 10) || 1);
      const rawSize = parseInt(url.searchParams.get('page_size') ?? '', 10);
      const pageSize = Number.isFinite(rawSize) && rawSize > 0
        ? Math.min(rawSize, MAX_PAGE_SIZE)
        : DEFAULT_PAGE_SIZE;
      return { limit: pageSize, offset: (page - 1) * pageSize };
    }
    ```
  - Apply this to **every** list/GET route that queries a table with no natural upper bound —
    not just ones with an obvious pagination UI. A route with no frontend pager still needs the
    server-side cap; the risk is unbounded query cost, not missing UX.
  - Append `LIMIT ? OFFSET ?` (via `pool.query`, per the #1749 rule above — `pool.execute` rejects
    bound `LIMIT`/`OFFSET`) as the **last** clause, after all `WHERE`/`HAVING`/derived-column logic.
  - Keep the response shape unchanged (plain array) if no pagination UI is planned — this is a
    server-side defensive cap, not necessarily a UI feature; don't force a `{items, total}` envelope
    change onto existing frontend consumers unless the ticket asks for real pagination.
  - Add a regression test asserting the SQL receives bound `LIMIT`/`OFFSET` values and that an
    out-of-range or missing `page_size` clamps to the default/max, not to unlimited.
- **Date format consistency**: Use `YYYY-MM-DD` from local timezone for both save and read. Never mix `toISOString()` (UTC) with `toLocaleDateString()` (Ticket #442).
- **MySQL DATE columns MUST use `dateStrings: ['DATE']` in pool config** — without it, mysql2 deserializes `DATE` columns as JavaScript `Date` objects using UTC midnight, which shifts the date one day earlier in UTC+9 (KST) timezones. `2026-06-20` stored in DB becomes `2026-06-19T15:00:00.000Z` → displayed as June 19. With `dateStrings: ['DATE']`, the value is returned as the string `'2026-06-20'` — no timezone shift. Add this option to every `mysql.createPool()` call (Ticket #2298).
  - **Defensive date utility**: If any code path still receives an ISO UTC datetime string (e.g. from a legacy API that doesn't use `dateStrings`), add a `toLocalDateStr()` utility in `src/utils/dateFormat.ts`:
    ```typescript
    // Converts 'YYYY-MM-DD' (from dateStrings) or ISO UTC string to KST 'YYYY-MM-DD'
    export function toLocalDateStr(value: string | null | undefined): string {
      if (!value) return '';
      // Already a plain date string — return as-is (dateStrings: ['DATE'] path)
      if (/^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
      // ISO UTC string (e.g. '2026-06-19T15:00:00.000Z') → apply KST +9h offset
      const d = new Date(value);
      const kst = new Date(d.getTime() + 9 * 60 * 60 * 1000);
      return kst.toISOString().slice(0, 10);
    }
    ```
  - Use `toLocalDateStr()` wherever a DATE value is compared to today or displayed in a calendar component. Never call `new Date(dateStr).toLocaleDateString()` on a raw DATE column value.
- **Query performance**: No `SELECT *` + JS filter. Use WHERE/INDEX/LIMIT. Parameterized queries only.
- **Geo queries**: SQL bounding box first, then JS distance calc.
- Pool: connectionLimit=10, charset=utf8mb4. Catch `ECONNREFUSED` → return 503.
- **A status/flag column that duplicates what a relation already proves (e.g. `is_available`/`status` next to a `matching` join-table row) is a denormalized cache, not a source of truth — derive it live from the relation in every route that reads it.**
- **Atomic counter updates** (see below).

### List/Search Filters Over PII-Masked Fields Must Run Server-Side Against the Raw Column (MANDATORY)

> 🔴 **Ticket #2496:** `src/lib/inquiries.ts` returns `from_name`/`from_email` already masked (`maskName()`/`maskEmail()`). The list client (`InquiriesClient.tsx`) never sent the search term to the server — it filtered the ALREADY-MASKED values in a client-side `useMemo`. A masked value (`H***`, `t***@***.com`) can never match the user's literal search term, so every search returned 0 results regardless of query.

**MANDATORY whenever a list displays masked PII (name/email/phone) AND also supports search/filter on that field:**
- The search/filter MUST be applied server-side, in the SQL `WHERE` clause, against the **raw, unmasked** column — never against the masked string the client receives.
- Masking is applied only to the OUTPUT rows of the already-filtered result set — mask AFTER filtering, never filter after masking.
- Never ship the raw (unmasked) value to the client to enable client-side filtering — that defeats the masking policy. If a filter seems to need client-side matching, that's a signal the filter belongs on the server, not that the field should be sent unmasked.
- When converting a client-side filter to server-side, also move pagination/total-count to the server (matching the filtered rows), not the full unfiltered table — otherwise total/page counts stay wrong even after search starts working.
- Add a regression test asserting: (a) the SQL WHERE clause is built from the raw column, (b) a search term matching only the raw value returns the row, and (c) the API response never contains the unmasked value.

### Anonymizing a Deleted Record: Preserve the Original Value in the Audit Log at Delete-Time, Reconstruct Fail-Safe at Read-Time (MANDATORY)

> 🔴 **Tickets #2632/#2634 (paired):** Full-delete ("완전삭제"/purge) replaces a member's real email with an irreversible tombstone (`purged+{id}@deleted.invalid`). Ticket #2632 found the delete action's own audit-log entry recorded only `{ email_masked: ... }` — so even the admin's own audit trail could no longer identify WHO was deleted, defeating the point of an audit log. Ticket #2634 then restored a deleted-history screen's usability by reading that same audit log back out and substituting the original email for the tombstone wherever a matching entry existed.

**Rule**: whenever an action irreversibly anonymizes/tombstones a column (a hard-delete-with-placeholder pattern, not a soft-delete flag), the moment BEFORE the anonymizing write is the only point the original value will ever be inspectable again — capture it then, not later:

1. **At delete/anonymize time**: `SELECT` the real value (email, name, etc.) **immediately before** the tombstone `UPDATE`, and write the **raw, unmasked** value into the audit log's `detail` — not a pre-masked display string. An audit trail that only stores the masked form has thrown away the one piece of information audit logs exist to preserve (who/what was affected). This is a deliberate, narrower exception to the "never send unmasked PII" rule above — the audit log is an internal, access-controlled record of the action itself, not a general list view.
2. **At read time** (any screen that displays the now-tombstoned row): detect the tombstone pattern (regex match on the sentinel format, e.g. `/^purged\+\d+@deleted\.invalid$/`), collect the affected row's stable id(s), and look up the audit log in a **single batched `IN (...)` query** (not one query per row) to reconstruct the original value for display.
3. **Prefer the raw field, fall back to a masked field, then fall back to the tombstone itself** — in that order — so older audit entries written before this pattern existed (which may only have a masked value) still resolve to something better than the raw sentinel.
4. **Wrap the whole reconstruction in try/catch and fail closed to the tombstone value** — a failed audit-log lookup or JSON-parse must never break the page; it should just leave the sentinel displayed as before.
5. **Regression tests**: tombstone row + matching audit entry → replaced with original; tombstone row + no matching entry → sentinel preserved; non-tombstone row → untouched; audit-log query throws → sentinel preserved, other rows still render; multiple audit entries for the same id → the newest one wins.

### Audit-Before-Destructive-Write Ordering + TOCTOU-Safe Conditional Update (MANDATORY)

> 🔴 **Ticket #2644:** the purge flow committed the tombstone `UPDATE` FIRST, then wrote the original email/name into the audit log. The project's own `withAudit` helper **swallows failures by design** (so a broken audit call never blocks the primary action) — so when the audit INSERT failed *after* the tombstone had already committed, the original email was gone forever with no record. Separately, the tombstone `UPDATE` used only `WHERE id = ?`: it `SELECT`ed the email, compared it in application code, then updated by id alone — a concurrent email change between the `SELECT` and the `UPDATE` (TOCTOU) went completely undetected.

**Rule 1 — order irreversible writes so the record-of-what-was-lost is durable BEFORE the loss happens, not after:**
1. **Read and validate first** (no write) — a pure read function that fetches the pre-destruction value(s) and validates preconditions.
2. **Write the audit/history record next, on a CRITICAL path that THROWS on failure** — do not reuse a "best-effort" audit helper (like `withAudit`, which intentionally swallows errors so routine audit logging never blocks routine actions) for a destructive operation's audit trail. Add/use a throw-on-failure variant (e.g. `withAuditCritical`) so a failed audit write aborts the whole operation with an error response — the destructive step below must never run if this step didn't durably succeed.
3. **Only then perform the destructive/irreversible write** (tombstone, hard-delete, overwrite). If step 2 failed, execution never reaches this step, and the original value is still intact for a retry.

**Rule 2 — make the destructive write itself TOCTOU-safe with a conditional `WHERE`:**
- Do not `SELECT` a value, compare it in application code, then `UPDATE`/`DELETE` by primary key alone — the row can change between the two round-trips.
- Fold the compared value into the write's `WHERE` clause so the database — not application code — makes the comparison atomically: `UPDATE users SET email = ? WHERE id = ? AND email = ?` (the original value read in step 1). Check `affectedRows`: `0` means the row changed since it was read (or was already gone) — treat this as a conflict and reject the operation (e.g. `502`/`409`), do NOT proceed as if it succeeded.

**Applies to**: any irreversible/destructive operation (hard-delete, purge/tombstone, permanent overwrite) that also needs an audit trail of the pre-destruction state — not just member purge. The pattern generalizes: *validate → durably record what will be lost → conditionally perform the loss*.

### A Narrow-Scope Mutation's Re-Fetch Must Query Only What Changed, Not Reuse an Unrelated Wider Join (MANDATORY — Ticket #3109)

> 🔴 **Ticket #3109:** `updateNursePhone(nurseId, phone)` updates a single column on `nurse`, then re-fetches the updated row to return it to the client. Instead of a plain `SELECT ... FROM nurse WHERE nurse_id = ?`, the re-fetch reused an existing helper query that also `JOIN`s `nurse_group`/`ward` to compute group-scope fields the phone-update response doesn't even need — so a mutation whose stated purpose is "change one phone number" silently depends on, and can fail because of, an unrelated group-membership join having valid rows.

**MANDATORY when writing (or reusing) the read/re-fetch query that follows a narrow-scope mutation:**
1. **Match the SELECT's join width to the mutation's actual purpose, not to whatever query happens to already return "the nurse row."** A single-column update's re-fetch should select only the columns the response type actually needs — reaching for a convenience helper that joins unrelated tables "because it already returns a nurse row" couples this mutation's success to those unrelated tables' data integrity.
2. **Before reusing an existing query/helper for a re-fetch, check what it joins and why** — if it exists to serve a *different* endpoint's broader needs (e.g. a list view that legitimately needs group/ward info), don't import it into a narrow mutation's response path just to save writing a new `SELECT`.
3. **A join reused this way turns an INNER JOIN's absence-of-match semantics (see the LEFT JOIN section above) into a surprising failure mode for a completely unrelated mutation** — a nurse mid-transfer with no current `nurse_group` row would make an unrelated phone-number update's re-fetch return nothing, and depending on how the caller handles "row not found," either silently drop the just-saved phone number from the response or error out entirely.
4. **Regression test**: update a narrow field on an entity whose OTHER (unrelated) join-relevant rows are absent/null (e.g. a nurse with no `nurse_group` membership) and assert the mutation still succeeds and returns the updated value — a re-fetch that depends on an unrelated join will fail this exact case.

### Aggregate/Count Metrics Mirrored on Multiple Pages Must Share the Exact Same Base Query (MANDATORY)

> 🔴 **Ticket #2486:** The dashboard's "총 회원수" counted `FROM users` directly (16), while the 회원관리 list page counted `users JOIN care_managers` (10~11) — the two numbers disagreed because `dashboard.ts` and `members.ts` independently defined what counts as a "member" instead of sharing one definition. Any account without a `care_managers` row (admin/tester/mock-purge accounts) inflated the dashboard total.

**MANDATORY whenever the same real-world quantity (member count, active-subscription count, etc.) is displayed in more than one place (a dashboard summary AND a detail/list page):**
- Extract the shared join/filter condition into ONE constant or helper (e.g. a `MEMBER_JOIN` SQL fragment) and import it into every file that counts/queries that entity — never let a dashboard aggregation and a list-page query redefine the same business rule independently.
- Before writing a new aggregate query, find the existing canonical definition (the list page that already displays these entities one-by-one) and match its join/filter exactly, rather than writing a fresh `COUNT(*)` from the base table.
- When you fix a metric mismatch, update the OTHER (already-correct) file to import the same shared constant too, not just the buggy one — otherwise a future edit to one drifts from the other again.
- Add a regression test asserting the dashboard aggregate and the list-page query produce the same row count against identical seed data.

### JOIN to a Deletable/Optional Related Entity Must Be a LEFT JOIN, With a Null-Safe Fallback Label (MANDATORY)

> 🔴 **Ticket #91/#3115:** A shared `SELECT_RECORD` query used `JOIN nurse n ON n.nurse_id = nr.nurse_id` (INNER JOIN) to attach the authoring nurse's name to every nursing record. When a nurse account was deleted, every record that nurse had authored **silently vanished from every screen** (admin/nurse/guardian) — the record itself was intact in the DB, but the INNER JOIN dropped the whole row the instant its `nurse` match disappeared. Measured on a real patient: 6 DB records, only 3 displayed; the 3 dropped happened to be the most recent, so the remaining stale data looked current with no error or indication anything was missing.

**MANDATORY**: Before writing a JOIN from a "record" table to a table representing a person/entity that can be deleted, deactivated, or is otherwise optional (author, assignee, uploader, referrer, etc.), decide explicitly whether the record must still exist and display when the related entity is gone:

1. **Default to LEFT JOIN whenever the related entity's row can legitimately be absent** (deleted account, soft-deleted reference, optional FK). An INNER JOIN silently filters out the *entire parent row* — not just the missing field — the moment the join target disappears. This is rarely the intended behavior for a "record" whose own data is still valid and should stay visible/queryable.
2. **Reserve INNER JOIN for FKs that are enforced NOT NULL and never orphaned in practice** (e.g. a record's own patient, when patients are never hard-deleted) — and say so in a comment, since the next reader can't tell "INNER JOIN because it's safe" from "INNER JOIN because nobody thought about deletion."
3. **A LEFT JOIN's nullable column needs an explicit, distinguishable fallback label at every display point** — never fall back to an empty string or `"-"` for a "the referenced entity is gone" case, because that conflates "unknown/deleted author" with "no author was ever recorded" (a different, legitimate state in most schemas). Add a named constant (e.g. `RETIRED_NURSE_LABEL = "(퇴직 간호사)"`) and reuse it everywhere the field is rendered — list cards, timeline views, admin dashboards, guardian-facing screens — not just the first screen the bug was reported on.
4. **Type the joined field as nullable in TypeScript** (`nurseName: string | null`, not `string`) so every consumer is forced by the compiler to handle the missing case, rather than relying on every render site remembering to check.
5. **Regression test**: seed a record whose related entity has been deleted (or use a non-existent FK id in the test fixture) and assert the record still appears in every list/detail/dashboard query, with the fallback label — not silently dropped and not showing empty/`-`.

### Replacing `COUNT(*)` Pagination With `LIMIT n+1`/`hasMore` Must Be Propagated to EVERY Consumer, Including Derived Count Labels (MANDATORY)

> 🔴 **Tickets #2620/#2621/#2622:** `listFacilities` was changed to drop its full-table-scan `SELECT COUNT(*) ... WHERE name LIKE ...` (correct perf fix — an unindexed `LIKE` count over the whole table on every search keystroke) in favor of fetching `LIMIT page_size + 1` rows and returning `hasMore: boolean` instead of an exact `total`. The ticket's own pre-check correctly searched for literal consumers of the `total` field and found none — but two sibling components were still broken the next day by Browser Test: `FavoriteSearchLayer` displayed a "◯◯ 件の施設が見つかりました" count derived from `items.length` (which is now silently capped at `page_size` and reads as an exact count even when more rows exist), and `FacilitySearchModal` showed no indication at all that results were truncated at 50, leaving users unable to discover a facility outside the first page with no way to search further.

**The `total` → `hasMore` pre-check must go further than grepping for the literal field name.** When you replace an exact count with a boolean "more exist" flag on a shared list/search function:

1. **Enumerate every UI consumer of that function/endpoint** (grep the endpoint path and the repo function name, not just the removed field name), and for each one check what it does with the row count — not only whether it reads `total` directly, but whether it **derives** a count/label from `items.length` or the array itself. A `${results.length} 件` label is a hidden consumer of the old exact-total contract even though it never touched the `total` field.
2. **Every consumer that shows a result count must branch on `hasMore`**: exact count when `hasMore === false` (`"N 件の施設が見つかりました"`), and an open-ended phrasing when `hasMore === true` (`"N 件以上の施設が見つかりました"` or an equivalent "more than N" / "narrow your search" wording) — never keep printing the capped array length as if it were exact.
3. **Every consumer that presents the list itself (not just a count) must also surface a truncation affordance when `hasMore === true`** — a "load more" control, or a plain notice ("50件以上見つかりました。検索条件を絞り込んでください") — so a user whose match isn't in the first page learns more exist instead of assuming the search came up empty-ish.
4. **Treat this as one ticket's scope, not follow-on Browser Test tickets' scope.** The reason #2621/#2622 exist as separate tickets is that the original change shipped without steps 2–3 for two of its own callers — when a ticket changes a shared list/search function's pagination contract, grep ALL call sites of that function (component names, not just the field name) and update each one in the same ticket.
5. **Regression tests per consumer**: assert the exact-count phrasing when `hasMore: false`, the open-ended phrasing (or load-more/notice element) when `hasMore: true`, and that a stale notice from a previous search does not linger after a new search returns fewer/no results.

### Pagination Caps and Offsets Must Fail Explicitly, Never Silently — and Apply Unconditionally (MANDATORY)

> 🔴 **Tickets #3066/#3072/#3073 (chain):** a list endpoint's `LIMIT` clamp was applied only inside
> the `status === 'discharged'` branch — every other `status` value (and the no-filter case) had
> **no limit at all**, so the unconditional-clamp intent of the original fix (#3066) was silently
> defeated by a later branch (#3072). Separately, the same endpoint's `offset` parameter was
> silently clamped to a `MAX_OFFSET` cap with no signal to the caller — the frontend's "load more"
> button kept requesting the next page past that cap, got the same clamped page back every time,
> and looped forever: duplicate React keys, unbounded client-side memory growth, and repeated
> expensive deep-offset queries (#3073).

**Rules for any paginated/limited list endpoint:**
1. **The limit clamp (`Math.min(requestedLimit ?? DEFAULT_LIMIT, MAX_LIMIT)`) must be computed ONCE, before any branching on filter params, and applied on every code path the function can return through** — never gate it behind a `status`/`type`/filter check that only some callers hit. If a query function has multiple branches (e.g. one query per `status` value), clamp at the top of the function or in a shared helper both branches call, not inside a single branch.
2. **Never silently clamp `offset` and serve a (possibly empty/duplicate) page as if it were the real next page.** When `offset` exceeds a sane maximum, short-circuit and return an **empty result with an explicit `hasMore: false`** — do not clamp the offset down and re-run the query, which returns the same page repeatedly and looks like "still more data" to the caller.
3. **List API responses must include an explicit `hasMore: boolean` field** (see the `LIMIT n+1` pattern above) rather than requiring the caller to infer end-of-list from `results.length < pageSize` or similar — an inferred check breaks the moment a response is short for a reason other than "this is the last page" (e.g. server-side dedup, a capped offset).
4. **Infinite-scroll / "load more" client code must trust the server's `hasMore` field to decide whether to request another page** — never infer end-of-list from the returned array's length. It must also **dedupe accumulated items by primary key** (e.g. `patientId`/`recordId`) when appending a new page to previously-loaded items, so a server-side edge case that returns an overlapping page never produces duplicate React keys or duplicate rows on screen.
5. **Regression tests**: a non-default `status`/filter value still receives the `LIMIT` cap; an out-of-range `offset` returns an empty array + `hasMore: false` (not a clamped/duplicate page); the client's accumulation logic stops requesting further pages when `hasMore: false` even if the last page happened to be full-sized; appending a page that overlaps previously-loaded ids does not produce duplicate list entries.
6. **A client that types the response as `{ items: T[] }` and drops the `hasMore` field entirely is the same bug, one step earlier** (Ticket #3122: `MyPatients.tsx` called the endpoint with no `limit` param, typed the response without `hasMore`, and silently truncated at the server's `DEFAULT_LIMIT` with no "more exist" signal at all). When consuming ANY endpoint that supports pagination: (a) include `hasMore` in the response type even if the first caller doesn't render it, (b) request an explicit `limit`, never rely on the server's default being "big enough," and (c) if the UI has no "load more" affordance, loop — increase `offset` and re-request while `hasMore === true` — rather than showing a partial list as if it were complete. A single un-looped fetch against a paginated endpoint is only correct when the caller can prove the result set is always under one page.

### No Hallucinated DB Columns or Field Mappings — Every Schema Field Must Have a Verified Source (MANDATORY)

> 🔴 **Ticket #1806 / #1812 incident:** AI was asked to "reflect all CSV columns into the schema". Instead of strictly auditing the actual CSV headers, AI invented an `accepts_new` column and looked it up via `row['新規利用受入'] || row['受入可否']` — **neither key existed in the source CSV**. Result: a permanently-NULL column polluting the schema, plus 14 valid CSV columns left unmapped while AI's attention went to fabricated ones. Took an explicit user-led audit and a DROP COLUMN migration to clean up.

**Rules** — applies to schema fields, importer mappings, API DTO fields, and any code that names a "source" key:

1. **Never invent a source key.** If you write `row['XXX']` or `data.XXX` or `body.XXX`, you must have seen `XXX` in:
   - An actual sample of the source file/payload (attached CSV, JSON, API response screenshot), OR
   - An explicit, literal mention in the ticket description / spec doc / referenced documentation.

   "It probably has this field" / "most systems use this name" / "this is the conventional Japanese term" are **not** verified sources. They are guesses, and guesses are forbidden.

2. **When the ticket says "reflect all CSV columns", do this in order:**
   1. Open `data_imports/raw/*.csv` (or the attached sample, post-extraction).
   2. Read the **literal header row** — every column name as it actually appears.
   3. Build the schema and importer from THAT list. Do not add columns whose names you cannot point to a header for.

3. **Before adding any DB column**, you must answer this in your work summary:
   > "Column `X` will be populated from CSV header `<literal japanese/english header>` at column position #N. I verified this by reading `data_imports/raw/<file>.csv`."
   If you cannot fill that template for a column, **do not add the column**.

4. **Multi-key fallback (`row['A'] || row['B']`) is allowed ONLY when**:
   - Every key in the fallback chain has been observed in at least one real sample, OR
   - The ticket explicitly lists which alternate keys to handle.

   It is **not** a license to spray plausible-sounding key names hoping one will match.

5. **If you discover a needed field has no source**, surface it in the work summary as a blocker (e.g., "CSV does not contain postal_code — leaving column nullable; needs external enrichment"). Do **not** silently mock up a key.

6. **Inverse rule for cleanup**: when DROPing a column, only do it on explicit user instruction or as part of resolving a flagged hallucination. Never auto-drop columns "to tidy up".

**Recovery pattern** if you suspect a prior ticket hallucinated columns:
- Run a fill-rate audit: `SELECT COUNT(*) WHERE col IS NOT NULL` for each column. **0% over 10k+ rows** is a strong signal of a phantom mapping.
- Cross-check the importer's `row['...']` keys against the actual CSV header list.
- Surface the audit result; do not silently fix without informing the user.

### Dropping or Renaming a DB Column Means Sweeping Every Code Reference in the Same Commit (MANDATORY)

> 🔴 **Ticket #1816:** A prior commit ran `ALTER TABLE facilities DROP COLUMN accepts_new` (cleaning up a hallucinated column — see above). But `facilityRepo.ts` still referenced `accepts_new` in 6 places: the `FacilityRow` / `FacilityInput` types, the `FACILITY_SELECT_COLUMNS` list, the validation table, and the `createFacility` INSERT column + parameter lists. Every listing/detail query then threw `Unknown column 'f.accepts_new' in 'field list'` → `GET /api/facilities` and `/api/facilities/[id]` returned HTTP 500. The `facets` endpoint survived only because it happened to SELECT a different column subset — which is exactly why the breakage looked "isolated" and shipped.

**MANDATORY whenever a migration / `ensureSchema()` change / import script DROPs or RENAMEs a column:**

1. **Before committing the schema change, grep the whole repo for the column name** and fix every hit in the same commit:
   ```bash
   git grep -nw accepts_new -- 'src/**' 'scripts/**'
   ```
   Check (at minimum): row/input TypeScript types, `SELECT` column lists, `INSERT` / `UPDATE` column + parameter lists, validation/normalization tables, API DTO mappers, and test fixtures. A rename also needs every alias (`f.accepts_new`) updated.
2. **A DROP COLUMN with zero accompanying code changes is almost always a bug.** If `git grep` finds references and your diff doesn't touch them, you have not finished the ticket.
3. **Build/`tsc` alone won't catch it** — a column name inside a SQL template literal is just a string, not type-checked. The failure surfaces only at runtime when the query executes. The grep sweep *is* the verification step.
4. **Partial-coverage symptom:** one endpoint 500s with `Unknown column 'X'` while a sibling endpoint on the same table returns 200. The 200 endpoint simply doesn't SELECT the dropped column *yet* — it is also broken for any query path that does. Never conclude "isolated regression"; sweep all of them.

**Regression test pattern:** assert the SQL the repo builds does NOT contain the dropped name (`expect(sql).not.toContain('accepts_new')`), plus a route-level test that the listing/detail endpoint returns 200 (not 500) for a normal query.

### Adding a DB Column Means Sweeping Every SELECT / RETURNING / Edit-Prefill Path in the Same Commit (MANDATORY)

> 🔴 **Ticket #2471:** `elderlyAssessmentRepo.ts` added `cog_special` (特別な状況 checkboxes) to the INSERT column list only. The POST correctly sent `cog_special: '虐待,ターミナル'`, but the SELECT/RETURNING column list reused by both the POST response and the following GET never included `cog_special` — so both responses silently omitted the field entirely (not even as `null`). The detail view always showed '-', the edit form always reloaded with every `cog_special` checkbox unchecked, and the next PUT (built from the same column list) silently dropped `cog_special` again, overwriting any previously saved value. A sibling field on the same table (`cog_forgetfulness`) worked fine — only the newest column was missed.

**MANDATORY whenever a migration adds a column the UI is expected to read back:**

1. **A new column must appear in ALL of: the INSERT column list, the SELECT/RETURNING column list, the row TypeScript type, the API response mapper, AND the edit-form pre-fill mapping.** Adding it to the INSERT alone is not "done" — grep the repo file for every other column-list constant (`*_SELECT_COLUMNS`, `RETURNING`, `SELECT ... FROM <table>`) and confirm the new name appears in each one. This is the DROP-COLUMN sweep above, run in reverse.
2. **Verify by round-tripping the actual request, not by reading the diff.** After the migration + repo change, do a live POST followed by a GET (or replay both against the dev DB from the isolated workspace) and confirm the new field comes back non-null with the value you sent. A review that only checks "is the column referenced somewhere" misses a column list that quietly omits it.
3. **If the field still doesn't round-trip after fixing every column list, check whether the migration actually ran against the live DB.** An `ALTER TABLE ... ADD COLUMN` guarded by a try/catch that swallows the wrong error code (e.g. catching a generic error instead of specifically `ER_DUP_FIELDNAME`) can silently no-op, leaving the column missing from the live schema even though the migration source looks correct. `DESCRIBE <table>` / `INFORMATION_SCHEMA.COLUMNS` against the actual dev DB is ground truth, not the migration file.
4. **Symptom to recognize:** the field saves without any error (INSERT succeeds, 201/200 returned) but never displays and never survives an edit round-trip. That combination points at a SELECT/RETURNING column-list gap, not a validation or form-binding bug — don't waste time in the form layer.

**Regression test pattern:** after adding a column, assert every column-list constant used for SELECT/RETURNING/UPDATE on that table contains the new name (`expect(SELECT_COLUMNS).toContain('cog_special')`), plus a route-level test that POSTs a value and asserts the immediate response AND a follow-up GET both include the non-null field.

### Adding a Required Field to a Shared TypeScript Type Means Sweeping Every Object Literal That Constructs It (MANDATORY)

> 🔴 **Tickets #2479 → #2480 → #2481:** Ticket #2479 added `is_member_deleted: boolean` (required) to `SubscriptionListItem` and updated the primary list API route. It missed the **detail page's** own object-literal construction of the same type (`src/app/subscriptions/[id]/page.tsx`) and a **dead mock function** (`getSubscriptionRows()` in `src/lib/mock/members.ts`) that still built the old (now-incompatible) shape. Both broke `npm run build` with `TS2741: Property 'is_member_deleted' is missing`, and the failure only surfaced in CI/deploy — spawning a chained `[Auto-Bug]` ticket (#2480) that itself needed a follow-up fix (#2481) for an unrelated leftover build error in the same dead-code file.

**MANDATORY whenever you add a required field to a shared type/interface (`SubscriptionListItem`, `FacilityRow`, any DTO used in more than one file):**
1. **`git grep` the type name across the WHOLE repo** (`git grep -nw TypeName -- 'src/**'`) — not just the route file you set out to change. Check every hit: other API routes, server-component pages that build the same shape inline, mock/test fixture files, and client-side default/initial-state objects.
2. **A shared type used by N call sites needs N object literals updated in the SAME commit.** `tsc`/`npm run build` WILL catch every missing site (this is a real compile error, unlike a SQL column name) — so a green build is real signal here; don't stop at "the route I meant to change compiles."
3. **Dead code with the old shape still breaks the build** even if nothing calls it — a stale mock/helper that references the pre-change type shape must be updated OR deleted (prefer deleting if genuinely unreferenced; verify with `git grep` for callers first) rather than left to fail `tsc`.
4. **Keep each construction site's field VALUE semantically consistent** — don't just satisfy the type checker with a placeholder; derive the new field the same way the reference implementation does (e.g. `is_member_deleted: userRowId == null`, matching the API route's own derivation), not a hardcoded `false`.

**Regression check:** after adding the field, `npm run build` (or `tsc --noEmit`) must show zero errors referencing the type name — a single remaining `TS2741`/`TS2739` for that type means a construction site was missed.

### A Role-Specific View Component Must Render Every Field Its Own API Response Includes (MANDATORY — Ticket #3119)

> 🔴 **Ticket #3119:** the guardian (보호자)-facing patient detail screen calls the same nursing-record API the nurse/admin views use, and that API correctly includes `mealMemo`. The nurse/admin view renders it; the guardian view's component was built separately and simply never had a JSX block for `mealMemo` — no conditional hid it, no permission check excluded it, the markup for it just doesn't exist in that file. Because the API round-trip was correct and the bug was purely a missing render block in one of several role-specific components for the same data, it would not be caught by any backend test, and a shallow "does the field come back from the API" check would report everything fine.

**MANDATORY when a single data payload (record/entity) is rendered by more than one role-specific view (admin/nurse/guardian, owner/viewer, etc.):**
1. **Do not build a new role's view component from a blank template when a sibling role's view already renders the same entity.** Start from the existing component's field list (or, better, extract the shared read-only field set into one presentational component reused by all role views) and then apply only the role-specific redactions/permissions on top — don't re-derive the field list from memory.
2. **When a field is intentionally hidden from a role, that omission must be an explicit, named decision** (a comment, a conditional keyed off role, or an entry in a "fields hidden from guardian" list) — not silence. A reviewer (human or AI) reading the component should be able to tell "this field is deliberately excluded" from "this field was forgotten," which a bare absence never communicates.
3. **Regression test**: for every field the shared API type/response includes, assert each role-specific view component either renders it or has an explicit, testable reason not to (e.g. a `HIDDEN_FIELDS_FOR_GUARDIAN` constant checked at render time) — a snapshot/field-presence diff between sibling role components catches an unintentionally dropped field the same way §"Diffing rendered fields across a component rewrite" (above) catches one dropped in a refactor.

### Sample/Seed Data — Auto-Seed Inside `_doInit()`, Don't Rely on Manual CLI Runs (MANDATORY)

> 🔴 **Tickets #1766, #1767:** A `scripts/seed_sample_data.js` CLI script was supposed to populate 25 Setagaya residents + interview records on the deployed dev container. Both `/elderly` and `/interviews` pages were empty in production despite the seed script existing. Two failure modes compounded:
> - **#1767:** The script was not registered in `package.json scripts` (no `npm run seed-sample-data`) — only `seed.js` had a shortcut. It was discoverable only by knowing the full path.
> - **#1766:** Even with the shortcut, nobody ran it against the deployed dev DB. Coolify deploy doesn't execute `scripts/*.js`. The script could sit unused indefinitely.

**MANDATORY for any project that ships pre-populated demo/sample data:**

1. **Self-heal: run the seed automatically inside `_doInit()`** *after* `ensureSchema()`, gated by an idempotency check AND an opt-out env var. Coolify / CI runners don't execute CLI scripts; the container start path does. ⚠️ **But `_doInit()` is lazy** (Ticket #2015) — see **DB Init on Boot** above; the same PRE-BUILT `/api/health` + factory warm-up is what makes a freshly deployed, zero-traffic container actually run this seed.
2. **Make the seed strictly idempotent** — `SELECT COUNT(*) FROM <table> WHERE <seed-marker>` and **early-return when count >= target**. Then `INSERT ... ON DUPLICATE KEY UPDATE` (or per-row "exists?" check) so re-runs are safe across container restarts.
3. **Wrap the seed in a `try` that *swallows* errors** — a seed failure must NOT poison `initDb()`. The app must still serve real users even if the demo data fails to load. Log the failure via `logger.warn`, don't `throw`.
4. **Gate with an env var** — `if (process.env.FACTORY_AUTO_SEED === '0') return;` lets prod or CI opt out. Set `FACTORY_AUTO_SEED=0` in `jest.config.js` / test env so the seed's admin/count queries do NOT consume `mockResolvedValueOnce` queues meant for the route tests.
5. **Also register the equivalent CLI script in `package.json`** — for local devs who want to re-seed or test the seed logic in isolation. The shortcut and the auto-run share the same `seedSampleData(pool)` function.

```typescript
// ✅ CORRECT: src/lib/seedSampleData.ts
import type { Pool, RowDataPacket } from 'mysql2/promise';
import { logger } from '@/utils/logger';

export async function seedSampleData(pool: Pool): Promise<void> {
  if (process.env.FACTORY_AUTO_SEED === '0') return;    // opt-out for prod / tests

  try {
    // Idempotency: bail early if already seeded
    const [adminRows] = await pool.query<RowDataPacket[]>(
      'SELECT id FROM users WHERE username = ? LIMIT 1', ['admin'],
    );
    if (!adminRows.length) return;                    // no admin → environment not ready
    const adminId = adminRows[0].id;

    const [cntRows] = await pool.query<RowDataPacket[]>(
      'SELECT COUNT(*) AS cnt FROM elderly_persons WHERE address LIKE ?', ['%世田谷区%'],
    );
    const cnt = Number(cntRows[0].cnt);               // string → number cast (MySQL returns string)
    if (cnt >= 25) return;                            // already seeded

    // ... INSERT IGNORE / ON DUPLICATE KEY UPDATE for each row ...
  } catch (err) {
    logger.warn('seedSampleData failed (non-fatal)', { error: (err as Error).message });
    // swallow — real users must still see the app
  }
}

// ✅ CORRECT: src/lib/db.ts — wire it into _doInit AFTER ensureSchema
async function _doInit() {
  try {
    await ensureSchema();
    const p = getPool();
    await p.execute(`CREATE TABLE IF NOT EXISTS ...`);
    await seedSampleData(p);                          // ← auto-seed on first request
  } catch (error) {
    pool = null; initPromise = null; throw error;
  }
}
```

```json
// ✅ CORRECT: package.json — CLI shortcut PARALLELS the auto-seed
{
  "scripts": {
    "seed": "node scripts/seed.js",
    "seed-sample-data": "node scripts/seed_sample_data.js"
  }
}
```

```javascript
// ✅ CORRECT: jest.config.js — opt out so test mocks aren't drained
module.exports = {
  // ...
  globals: { 'process.env.FACTORY_AUTO_SEED': '0' },
};
```

**Regression test pattern**:
- `seedSampleData.test.ts`: assert (a) `count >= 25` → returns without inserting, (b) admin missing → returns silently, (c) thrown DB error is swallowed (function does not throw).
- `db.test.ts`: with `FACTORY_AUTO_SEED='1'`, assert `seedSampleData` was reached (admin query fired); with `FACTORY_AUTO_SEED='0'`, assert the admin/count queries were NOT issued (otherwise route tests will flake because mocked-row queues are consumed).
- `package.json` test: assert the `seed-sample-data` script exists alongside `seed`. (This is fine — it's checking a configuration contract, not locking implementation; see Part 6 caveat about meta-tests.)

**Seed-row data quality (MANDATORY — Tickets #1813, #1815):**

6. **Every seed row must have all critical fields populated.** For a person record that means at minimum name, birth date, gender, and care level — no `null`s in demographic fields. A seed row that renders as all-`-` on the list page is worse than no seed data: it looks like a real, broken record. Define the seed array with every required field filled, and add a pre-flight guard that `throw`s if any entry is missing a required field.
7. **Seed rows must be distinct.** Two entries that differ only by whitespace (`テスト太郎` vs `テスト 太郎`) are a duplicate-insert bug — and they also pollute every filter dropdown that lists the entity. Guard against it: normalize names (`name.replace(/\s+/g, '')`) and `throw` if any two collide.
8. **Populate dedicated structured columns — never cram structured data into a free-text field.** Ticket #1815: the seed wrote `'東京都世田谷区三軒茶屋1-7-3 (〒154-0004)'` into `address` and left `postal_code` NULL. If the schema has `postal_code` / `prefecture` / `city` / `address_line1` / `address_line2` columns, the seed MUST fill each one — the postal code goes in `postal_code`, not appended to `address`. Same for phone/email/date columns: a structured column exists ⇒ the structured column gets the value.
9. **Backfill legacy bad rows.** When you fix a seed bug, also UPDATE the already-deployed rows the old seed created — match by natural key (`name`), guard each column with `WHERE <col> IS NULL` so the backfill is idempotent, and run it *before* the `count >= target` early-return so it isn't skipped on already-seeded DBs.

**Updated regression tests:** assert no two seed names collide after whitespace removal; assert every seed entry has all required demographic fields truthy; assert structured columns (`postal_code` etc.) are non-NULL and that the free-text `address` does NOT contain a `〒` postal-code substring.

**Master / lookup tables MUST be seeded too (MANDATORY — Ticket #1824):**

> 🔴 **Ticket #1824:** Migration `006_user_centric_care_plan.sql` created an `m_insurers` master table (long-term care insurer = municipality). The `保険者` dropdown on `/elderly/new` queried `GET /api/insurers`, which returned `{"items":[],"total":0}` because the migration had **no seed data**. The dropdown only showed `(未選択)` — the insurer-assignment feature was non-functional from day one of the deploy.

10. **Any table whose ONLY purpose is to populate a `<select>` / dropdown / autocomplete in the UI is a MASTER table — it MUST ship seed data alongside its DDL.** Schema-only migrations for these tables are dead-on-arrival. Recognize them by name (`m_*`, `*_master`, `*_codes`, `*_categories`, `prefectures`, `insurers`, `municipalities`, `industries`, `roles`) AND by usage (a route called from a `<select>` populator → the source table is a master).
11. **Give each master table its OWN seed function**, called from `_doInit()` AFTER `ensureSchema()`. Do NOT bundle insurer/prefecture/code-list seeds inside `seedSampleData()` — sample data is opt-out-able per environment, but master data is needed everywhere the feature is enabled (dev, staging, prod, test). Keep them isolated so opting out of sample residents does not also wipe the insurer list:
    ```ts
    // src/lib/seedInsurers.ts  — separate file, separate function
    export async function seedInsurers(pool: Pool): Promise<void> {
      if (process.env.FACTORY_AUTO_SEED === '0') return;
      try {
        const [cntRows] = await pool.query<RowDataPacket[]>('SELECT COUNT(*) AS cnt FROM m_insurers');
        if (Number(cntRows[0].cnt) >= INSURERS.length) return;     // idempotent early-return
        for (const row of INSURERS) {
          await pool.execute(
            'INSERT IGNORE INTO m_insurers (code, name, prefecture_code) VALUES (?, ?, ?)',
            [row.code, row.name, row.prefecture_code],
          );
        }
      } catch (err) {
        logger.warn('seedInsurers failed (non-fatal)', { error: (err as Error).message });
      }
    }
    ```
    ```ts
    // src/lib/db.ts — wire each master seed independently of sampleData
    async function _doInit() {
      try {
        await ensureSchema();
        const p = getPool();
        await seedSampleData(p);     // optional demo residents
        await seedInsurers(p);       // master data — independent try/catch path
        // await seedPrefectures(p); // ...one per master table
      } catch (error) { pool = null; initPromise = null; throw error; }
    }
    ```
12. **The seed array IS the master data — keep it in the same file as the seed function, exported for tests.** For Ticket #1824 that meant `export const INSURERS = [{ code: '131121', name: '世田谷区', prefecture_code: '13' }, ... ];` listing the 30 real municipalities (Tokyo 23 wards + major cities) with their actual 6-digit 保険者番号. Real values, not `'TEST'` / placeholders — the UI shows these to users.
13. **Master data integrity tests are mandatory** — assert the array's format (`code` is exactly 6 digits, `prefecture_code` is exactly 2 digits), `code` uniqueness, and presence of well-known entries (e.g., 世田谷区 `131121` must exist). Add a route test that `GET /api/insurers` returns ≥ 1 item after init — this catches the empty-table bug.
14. **NULL `mysql2` COUNT cast.** MySQL drivers often return `COUNT(*)` as a string. The "already seeded?" early-return must coerce: `if (Number(cntRows[0].cnt) >= INSURERS.length) return;` — comparing a string `'30'` with `>=` against a number `30` works in JS but `'2' >= 30` is `false`, so a partially-seeded table will keep re-inserting until full (covered by `INSERT IGNORE`, but the cast is still cleaner).
15. **Schema migration MUST link to its seed function** — when a migration creates a master table, the same PR MUST add the matching `seed<Name>(pool)` and wire it into `_doInit()`. Reviewer checklist: every new `CREATE TABLE m_*` in migrations is paired with a seed function call in `_doInit()` and a row in `master-data-coverage.test.ts` (or equivalent).

**Per-row varied values MUST be computed INSIDE the insertion loop (MANDATORY — Ticket #1856):**

> 🔴 **Ticket #1856:** Both `scripts/seed.js` and `src/lib/seedSampleData.ts` computed `certValidFromStr = formatDate(today - 365)` **ONCE outside the INSERT loop** and bound it to all 30 residents. Every seeded resident wound up with the exact same certification start date (`2025-05-17`), even though the end-date computation varied per row. The end columns differed (because they were computed per-`i`), but the start column was a single hoisted constant.

16. **Any column described as "per-row varied / realistic distribution" MUST be derived from the loop index inside the loop**, not from a single value computed before the loop:
    ```typescript
    // ✅ CORRECT: per-row derived dates, inside the loop
    const VALIDITY_MONTHS_CYCLE = [12, 24, 36, 12, 18, 24, 36, 12]; // realistic 介護認定 cycle
    function buildCertValidFrom(i: number, today: Date): string {
      const months = VALIDITY_MONTHS_CYCLE[i % VALIDITY_MONTHS_CYCLE.length];
      const validTo = buildCertValidTo(i, today);                   // already varied per i
      const validFrom = new Date(validTo); validFrom.setMonth(validFrom.getMonth() - months);
      return validFrom.toISOString().slice(0, 10);
    }
    for (let i = 0; i < SETAGAYA_ELDERLY.length; i++) {
      const validFrom = buildCertValidFrom(i, today);
      const validTo   = buildCertValidTo(i, today);
      const certDate  = buildCertDate(i, today);                    // also per-i
      await pool.execute('INSERT ...', [elderlyId, certDate, validFrom, validTo, careCode]);
    }

    // ❌ WRONG: hoisted out of the loop → identical value for every row
    const certValidFromStr = formatDate(addDays(today, -365));      // computed ONCE
    for (let i = 0; i < SETAGAYA_ELDERLY.length; i++) {
      await pool.execute('INSERT ...', [elderlyId, certValidFromStr, ...]);  // same string every iteration
    }
    ```
17. **Add a "variety" regression test** — assert at least N distinct values across the seeded rows (e.g. `≥75% unique`, or covers `≥4` month buckets). A "no two consecutive rows have the same value" assertion is weaker than checking distinct distribution. Also pin the invariant chain: `cert_date < cert_valid_from < cert_valid_to`.

**Skip-condition MUST detect COMPLETE rows, not just presence of any row (MANDATORY — Ticket #1857):**

> 🔴 **Ticket #1857:** The backfill loop used `SELECT id FROM user_certifications WHERE user_id = ?` and skipped the user if any row existed. Resident #1 already had a partial `is_current=1` row with `cert_valid_to IS NULL` (created before column existed), so the backfill ignored it forever. Every other resident got fixed; #1 stayed broken.

18. **The "already seeded?" check must verify ALL required columns are populated**, not just row presence. Add the column-not-null guard to the WHERE clause:
    ```typescript
    // ✅ CORRECT: skip only when a COMPLETE current row exists
    const [rows] = await pool.query<RowDataPacket[]>(
      'SELECT id FROM user_certifications ' +
      'WHERE user_id = ? AND is_current = 1 AND cert_valid_to IS NOT NULL LIMIT 1',
      [elderlyId],
    );
    if (rows.length) continue;                                          // truly complete → skip

    // Otherwise: try in-place UPDATE first (heal NULL-date row), fall back to INSERT
    const [upd] = await pool.execute<ResultSetHeader>(
      'UPDATE user_certifications SET cert_date=?, cert_valid_from=?, cert_valid_to=? ' +
      'WHERE user_id = ? AND is_current = 1 AND cert_valid_to IS NULL',
      [certDate, validFrom, validTo, elderlyId],
    );
    if (upd.affectedRows === 0) {
      await pool.execute('INSERT INTO user_certifications (...) VALUES (?, ?, ?, ?, ?)', [...]);
    }

    // ❌ WRONG: any row presence skips backfill → partial-row residents never get healed
    const [rows] = await pool.query('SELECT id FROM user_certifications WHERE user_id = ?', [elderlyId]);
    if (rows.length) continue;
    ```
19. **UPDATE-first / INSERT-fallback is the correct heal pattern** for `is_current=1` semantics — UPDATE the existing partial row in place (preserves the `is_current` uniqueness invariant and any FK children), and only INSERT when no `is_current=1` row exists at all. A plain INSERT would create a second `is_current=1` row, which the route then has to disambiguate.

**Three-way bucket regression test:** seed a mixed-state DB and assert all three branches fire: (a) complete row → no UPDATE, no INSERT; (b) NULL-date row → UPDATE 1 row, no INSERT; (c) no row at all → UPDATE 0 rows, INSERT 1 row.

**Dependent / FK-linked tables MUST be seeded together with their parent (MANDATORY — Ticket #1853):**

> 🔴 **Ticket #1853:** `seedSampleData()` inserted 25 Setagaya elderly_persons but created **zero `user_certifications` rows**. The `/api/elderly` query was `LEFT JOIN user_certifications WHERE is_current=1` → every cert column came back NULL → the 介護認定終了日 expiry icon never rendered on any row. The "primary entity" seed without its tightly-coupled dependent rows is a half-seed.

20. **If a list/detail page renders columns that come from a child/joined table, the seed MUST insert rows in that child table too** — even if the schema allows them to be NULL. Walk the API SELECT (`LEFT JOIN`s, `INNER JOIN`s, repository helpers) and confirm every joined table has a corresponding INSERT in the seed. The `seedSampleData()` for Setagaya residents must seed `user_certifications` (one current row per elderly), `interviews` (so /interviews is non-empty), and any other table that backs a column on `/elderly` or `/interviews`.
21. **Each dependent INSERT must be unconditional of the parent count early-return** when the parent already exists in the DB. Pattern: run the parent count → if `< target`, INSERT missing parents; then ALWAYS run the dependent backfill, which is idempotent by its own `WHERE user_id = ?` check. This way an already-seeded DB (parent count met, dependents missing) still gets healed on next boot.

**`scripts/*.js` CLI and `src/lib/*.ts` auto-seed MUST stay in lockstep (MANDATORY — Ticket #1854):**

> 🔴 **Ticket #1854:** `scripts/seed.js` had the dynamic birth-date logic (index 0 = today's month/day → guarantees birthday icon visible). But the **deployed dev DB was populated by `scripts/seed_sample_data.js`**, a parallel CLI mirror that still used hardcoded static birth dates (高橋 芳子 = `1948-05-22`). All 28 records had random historical birthdays, no row matched today, and the birthday icon never rendered. The autoload path and the CLI path had diverged.

22. **When a project has BOTH `src/lib/seed*.ts` (auto-seed from `_doInit()`) AND `scripts/seed*.js` (manual CLI), every business-logic change to one MUST be mirrored in the other.** They share a contract: the deployed DB is populated by whichever path runs first. Specifically:
    - Constants (target count, validity cycles, `CERT_ICON_CUTOFF`, label maps): defined once in the TS module and **re-declared identically** in the JS script — or imported via a build step. A divergence between `25` in JS and `30` in TS is the bug.
    - Helper functions (`buildCertValidTo`, `buildEffectiveBirthDate`, etc.): rewritten identically in both. Document this lockstep at the top of each file: `// MIRROR of src/lib/seedSampleData.ts — keep in sync, see Ticket #1854`.
    - Regression test must exist in BOTH `src/test/lib/seed*.test.ts` AND `src/test/scripts/seed*.test.ts` for any invariant the user-visible feature depends on (e.g. "index 0 birthday = today's month/day"). One-sided tests miss the deployed path.
    - When you add a new resident / row to the seed array, **bump in BOTH files** AND update the early-return threshold to `SETAGAYA_ELDERLY.length` (NOT a hardcoded `25` / `30` — that's a future bug, see Ticket #1855).

**Idempotent UPDATE backfill for dynamic-by-today seeds (MANDATORY — Ticket #1854):**

23. **Seeds that depend on "today's date" (birthday icon, expiry icon, "due this week") MUST run an idempotent UPDATE backfill on every boot, BEFORE the count-based early-return**. Otherwise: the day the seed first runs, `today + i days` produces one birthday-match; every subsequent day, no row matches today, and the icon disappears. Pattern:
    ```typescript
    // ✅ CORRECT: UPDATE-by-natural-key runs every boot, idempotent
    for (let i = 0; i < SETAGAYA_ELDERLY.length; i++) {
      const r = SETAGAYA_ELDERLY[i];
      const effectiveBirth = buildEffectiveBirthDate(r.originalBirthDate, i, today);
      await pool.execute(
        'UPDATE elderly_persons SET birth_date = ? WHERE name = ? AND phone = ?',
        [effectiveBirth, r.name, r.phone],
      );
    }
    // Then: count-based early-return (only relevant when rows are still missing)
    if (cnt >= SETAGAYA_ELDERLY.length) return;
    // INSERT branch for missing rows...
    ```
24. **Early-return threshold MUST be `<seedArray>.length`, NEVER a hardcoded number** (Ticket #1855). If the array grows from 25 to 30, the hardcoded `cnt >= 25` short-circuit prevents the 5 new rows from being inserted on any already-seeded dev DB. Same rule for any "icon cutoff" constants (`CERT_ICON_CUTOFF` etc.) — base the boundary on `SETAGAYA_ELDERLY.length` or an exported constant, never on inline numerics:
    ```typescript
    // ✅ CORRECT: array length is the single source of truth
    export const SETAGAYA_ELDERLY = [/* ...30 entries... */];
    export const CERT_ICON_CUTOFF = 15;                                  // 50% of length

    if (Number(cnt) >= SETAGAYA_ELDERLY.length) return;                  // grows automatically
    for (let i = 0; i < SETAGAYA_ELDERLY.length; i++) { /* ... */ }

    // ❌ WRONG: hardcoded numbers — bumping length to 30 silently leaves 5 rows un-inserted
    if (Number(cnt) >= 25) return;                                       // stale threshold
    for (let i = 0; i < 25; i++) { /* ... */ }                           // stale loop bound
    ```
25. **Tests must use the same length-based constants**, not hardcoded numbers — change one place, every test updates. Bug #1855's tests asserted `cnt: 25` and `index 12/13` boundary; bumping to 30 broke them. Replace with `SETAGAYA_ELDERLY.length` / `CERT_ICON_CUTOFF` / `CERT_ICON_CUTOFF - 1` so the test contract stays meaningful as the seed grows.

---

### Schema-Migration Boot-Time Legacy Cleanup — `CREATE TABLE IF NOT EXISTS` Silently Skips When Old Schema Exists (MANDATORY)

> 🔴 **Ticket #1835:** Migration 007 changed `care_plans` from a resident-centric schema (`resident_id`, `plan_date`) to a user-centric schema (`user_id`, `is_current`, `deleted_at`). The deployed dev DB still had the old table from migration 002. `ensureSchema()` ran `CREATE TABLE IF NOT EXISTS care_plans (...new schema...)` — and silently did **nothing** because the table already existed. The repo then SELECTed `is_current` / `deleted_at` / `user_id` from a table that had `resident_id` / `plan_date` → MySQL returned `Unknown column` → `GET /api/elderly/{id}/care-plans` returned HTTP 500 → the ケアプラン tab on every elderly detail page was unusable.

**MANDATORY whenever a schema change replaces an existing table's column set (column renames, PK key changes, switching FK target):**

1. **Before the `CREATE TABLE IF NOT EXISTS` line in `ensureSchema()`, probe `INFORMATION_SCHEMA.COLUMNS` for the OLD column** that uniquely identifies the legacy schema. If it exists AND the new column doesn't, `DROP TABLE` so the CREATE runs cleanly. This is a one-time self-heal — the old data is unrecoverable anyway because the schema diverged:
   ```typescript
   // ✅ CORRECT: detect legacy schema, drop, recreate
   try {
     const [legacyCol] = await pool.query<RowDataPacket[]>(
       'SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS ' +
       'WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ? AND COLUMN_NAME = ?',
       ['care_plans', 'resident_id'],
     );
     const [newCol] = await pool.query<RowDataPacket[]>(
       'SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS ' +
       'WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ? AND COLUMN_NAME = ?',
       ['care_plans', 'user_id'],
     );
     if (legacyCol.length && !newCol.length) {
       await pool.execute('DROP TABLE care_plans');                       // one-time heal
     }
   } catch (err) {
     logger.warn('legacy care_plans probe failed (non-fatal)', { error: (err as Error).message });
   }
   await pool.execute(`CREATE TABLE IF NOT EXISTS care_plans (...new schema...)`);
   ```
2. **Wrap the probe in `try`/`catch`** — `INFORMATION_SCHEMA` queries can fail on some MySQL forks / privilege configurations. A probe failure must NOT abort `ensureSchema()` and lock the whole app out. Log via `logger.warn` and continue.
3. **Use bound parameters** for the table/column names being probed — not string concatenation. The probe is still SQL and still injectable in principle.
4. **Document the cleanup intent in a one-line comment** referencing the ticket: `// Ticket #1835: drop legacy resident-centric care_plans so the new user-centric schema can be created cleanly`. Future readers will see why a DROP exists in init code.
5. **NEVER use `DROP TABLE IF EXISTS care_plans; CREATE TABLE ...`** unconditionally — that nukes the new-schema table every boot and wipes user data. The probe is the gate.

**Regression test pattern** (`src/test/lib/db.test.ts`):
- Mock the INFORMATION_SCHEMA probe to return `[{COLUMN_NAME: 'resident_id'}]` for the legacy column AND `[]` for the new column → assert `DROP TABLE care_plans` was called BEFORE the `CREATE TABLE` for that table.
- Mock the probe to return `[]` for legacy AND `[{COLUMN_NAME: 'user_id'}]` for new → assert NO `DROP TABLE` was called (new schema in place, do not destroy data).
- Make the probe throw → assert `ensureSchema()` still completes (best-effort cleanup), the temp connection still closes, and downstream `CREATE TABLE` calls still fire.
- Pin the bound-parameter form of the probe: `[expect.stringContaining('INFORMATION_SCHEMA.COLUMNS'), expect.arrayContaining(['care_plans', 'resident_id'])]`.

---

### Bulk Data Import from Attachments — Treat Attached Data Files as Real Data, Not Reference (MANDATORY)

> 🔴 **Recurring bug:** Users attach CSV / ZIP / JSON / Excel data files expecting the rows to be loaded into the database. The factory historically created the **schema only** and left tables empty — making the feature appear "done" but unusable. If the prompt's Attachments section tags any file as `[Data]` or `[Archive]`, import the rows. **Stopping at DDL is wrong.**

> 📂 **Where attachments live**: the factory copies every ticket attachment into `<repo>/.ticket_inbox/` (git-ignored). The `Path:` shown in the Attachments section points at that inbox copy. Before importing, **copy/extract the file into its permanent location in the repo** (e.g. `data_imports/raw/`) **and commit that copy** — the inbox is scratch space and is NOT deployed.

**Decision tree** — apply to every data attachment:

1. **Archive first?** (zip/tar/gz/7z/...) — extract into a temp directory:
   ```bash
   # Robust to non-ASCII (CJK) filenames, unlike system `unzip` on some hosts:
   python3 -m zipfile -e /abs/path/to/file.zip ./data_imports/raw/
   ```
2. **Detect encoding** before parsing:
   - First 3 bytes `EF BB BF` → UTF-8 with BOM → use `encoding='utf-8-sig'` (Node: `csv-parse` with `bom: true`)
   - `FF FE` / `FE FF` → UTF-16
   - No BOM but Japanese content → try `shift_jis` / `cp932`; Korean → `euc-kr`
   - Pick the encoding that decodes without errors; **don't guess silently — log which one worked**
3. **Pick the import method by size**:
   - < ~5 MB total OR < ~10k rows → `mysql2` batched `INSERT` (≤1k rows per statement)
   - ≥ ~5 MB total OR ≥ ~10k rows → **`LOAD DATA LOCAL INFILE`** — orders of magnitude faster, and avoids materializing huge SQL strings inside the AI's context window
4. **Importer lives in `scripts/import-<dataset>.ts`** (one script per logical dataset). Do NOT paste raw CSV rows into source files or inline migrations.
5. **Idempotency** — re-runs must be safe:
   - Add a unique key on the natural primary column(s) (e.g. `office_code`) and use `INSERT IGNORE` or `INSERT ... ON DUPLICATE KEY UPDATE`
   - OR full refresh: `TRUNCATE TABLE <t>; LOAD DATA ...;` when appropriate
   - Skip already-loaded files via a `data_imports(filename, sha256, loaded_at)` ledger table
6. **Auto-trigger from `_doInit()`** — same self-heal pattern as the Sample/Seed Data section above. Coolify / CI does NOT execute `scripts/*.ts`; the container start path does. Gate with `FACTORY_AUTO_IMPORT !== '0'` (and `FACTORY_AUTO_SEED='0'` in `jest.config.js` extends to this — see test note below).
7. **Source-control policy** (simplified — **NEVER use whitelist patterns**):
   - **Default**: commit the importer script AND the data files. This is the only pattern compatible with `_doInit()` auto-import on Coolify (which deploys whatever is in the repo at build time).
   - **Only when a single file is > 10 MB**: gitignore that specific file (or a uniform pattern like `*.parquet`), document the external source in `data_imports/README.md`, and have the importer fetch it on init (S3, CDN URL).
   - 🔴 **DO NOT** use whitelist patterns like:
     ```gitignore
     /data_imports/raw/*
     !/data_imports/raw/users.csv
     !/data_imports/raw/memos.csv
     ```
     This is a foot-gun: every future ticket adding a NEW file to that directory will have `git add -A` **silently skip it**, leaving the deployed app with an empty table. (Recurring bug #379.) If you inherit a whitelist `.gitignore` from a prior ticket, **delete the whole `/data_imports/raw/*` + `!` block** and commit all files plainly.
   - **Verify staging after every data-file copy** — MANDATORY:
     ```bash
     cp .ticket_inbox/foo.csv data_imports/raw/foo.csv
     git add -A
     git status --short data_imports/raw/foo.csv    # must show "A " (staged)
     # If empty output → the file is git-ignored. Find the rule via
     #   git check-ignore -v data_imports/raw/foo.csv
     # and FIX `.gitignore` (preferred: remove the offending whitelist block)
     # before continuing.
     ```
     A silent `git add -A` skip is the #1 cause of "schema exists, zero rows" bugs.

#### `LOAD DATA LOCAL INFILE` template (large CSV case)

```typescript
// scripts/import-jigyosho.ts
import path from 'node:path';
import fs from 'node:fs/promises';
import { getPool } from '@/lib/db';

const FILES_DIR = path.resolve(process.env.IMPORT_DIR ?? './data_imports/raw');

export async function importJigyosho(): Promise<{loaded: number}> {
  const pool = getPool();
  const files = (await fs.readdir(FILES_DIR)).filter(f => f.endsWith('.csv'));
  let loaded = 0;

  for (const file of files) {
    const full = path.join(FILES_DIR, file);
    // BOM detection: skip 2 lines (BOM-corrupted header + nothing) vs 1 line (clean header)
    const head = (await fs.readFile(full)).subarray(0, 3);
    const hasBom = head[0] === 0xEF && head[1] === 0xBB && head[2] === 0xBF;

    // LOAD DATA does NOT transcode. If source is not UTF-8, transcode to a UTF-8
    // sidecar file first (iconv-lite) and load that instead.
    await pool.query(
      `LOAD DATA LOCAL INFILE ?
         INTO TABLE jigyosho
         CHARACTER SET utf8mb4
         FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '"'
         LINES TERMINATED BY '\\n'
         IGNORE 1 LINES
         (prefecture_code, no, prefecture_name, city_name, office_name /*, ...*/)`,
      [full]
    );
    loaded += 1;
  }
  return { loaded };
}
```

**Pre-requisite** — both ends must allow `LOCAL INFILE`:
```typescript
// lib/db.ts — pool config
const pool = mysql.createPool({
  // ...
  flags: ['+LOCAL_FILES'],   // client-side enable
});
```
And `local_infile=1` on the MySQL server (default OFF on MySQL 8). If the managed DB blocks it, fall back to batched INSERT below.

#### Batched-INSERT template (small/medium, or `LOCAL INFILE` unavailable)

```typescript
// scripts/import-residents.ts — stream + 1k-row batches, idempotent on (office_code)
import { parse } from 'csv-parse';
import { createReadStream } from 'node:fs';
import { getPool } from '@/lib/db';

const BATCH = 1000;

export async function importResidents(file: string): Promise<{inserted: number}> {
  const pool = getPool();
  const parser = createReadStream(file).pipe(parse({
    bom: true,             // strip UTF-8 BOM automatically
    columns: true,
    skip_empty_lines: true,
  }));

  let batch: any[] = [];
  let inserted = 0;

  const flush = async () => {
    if (!batch.length) return;
    const placeholders = batch.map(() => '(?, ?, ?, ?)').join(',');
    const values = batch.flatMap(r => [r.office_code, r.name, r.address, r.tel]);
    await pool.query(
      `INSERT IGNORE INTO residents (office_code, name, address, tel)
         VALUES ${placeholders}`,
      values,
    );
    inserted += batch.length;
    batch = [];
  };

  for await (const row of parser) {
    batch.push(row);
    if (batch.length >= BATCH) await flush();
  }
  await flush();
  return { inserted };
}
```

#### Wiring it into `_doInit()` (self-heal on first request)

```typescript
// src/lib/db.ts — call AFTER ensureSchema(), BEFORE returning the pool
async function _doInit() {
  try {
    await ensureSchema();
    const p = getPool();
    await p.execute(`CREATE TABLE IF NOT EXISTS ...`);
    await seedSampleData(p);                       // demo data
    await runDataImports(p);                       // ← attached-file imports
  } catch (error) { pool = null; initPromise = null; throw error; }
}

async function runDataImports(p: Pool) {
  if (process.env.FACTORY_AUTO_IMPORT === '0') return;
  try {
    await importJigyosho();
    await importResidents('./data_imports/raw/residents.csv');
  } catch (err) {
    logger.warn('data import failed (non-fatal)', { error: (err as Error).message });
  }
}
```

**Regression tests** for the importer:
- Re-running with the same input MUST NOT duplicate rows (assert `count` is stable across two calls).
- Empty / missing file → importer logs `warn` and returns without throwing.
- BOM-present file: first column header must NOT be `﻿<header>` after parse (a classic silent breakage that turns INSERTs into "0 rows affected" without an error).
- Set `FACTORY_AUTO_IMPORT='0'` in `jest.config.js` so importer queries don't drain mocked-row queues in route tests (same reason as `FACTORY_AUTO_SEED='0'`).

#### Map Every Available Source Column — Never Hardcode `null` for a Mappable Field (MANDATORY)

> 🔴 **Ticket #1814:** `import_facility_data.js`'s `mapRowToFacility()` had `postal_code: null` hardcoded — it never read the `郵便番号` column that was present in the source CSV. The migration loaded 203,633 facilities, every one with `postal_code = null`, and every detail page showed `郵便番号: -`. The schema column existed *and* the source column existed; the mapper silently dropped the connection.

This is the **inverse** of the hallucination rule (see "No Hallucinated DB Columns" above). Hallucination = inventing a source key that doesn't exist. This bug = ignoring a source key that *does* exist.

1. **For every DB column the importer writes, do exactly one of two things — and state which in the work summary:**
   - Map it from a verified source header (`row['郵便番号']`), OR
   - Explicitly document why it has no source (`memo` — free-text, not in CSV; left null by design).
   A hardcoded `null` / `''` / `0` for a column that *has* a matching source header is a bug, not a placeholder.
2. **Audit by diffing the two lists** — the set of DB columns vs. the set of CSV headers. Anything in the intersection MUST be wired through the mapper. A `postal_code` column plus a `郵便番号` header that aren't connected is a 100%-NULL column waiting to happen.
3. **Normalize while mapping.** Japanese source data is rarely clean. For postal codes: strip the `〒` prefix and ASCII/full-width spaces, fold full-width digits `０-９` and full-width hyphen variants to ASCII, format 7 digits as `NNN-NNNN`; empty → `null`; malformed → keep the trimmed value (clamped to the column width) rather than discarding it.
4. **Re-runnable backfill** — if the importer's UPSERT path already sets `<col> = ?`, fixing the mapper and re-running backfills the existing NULL rows. Confirm the UPSERT actually updates (not just `INSERT IGNORE`s) so the fix reaches already-loaded data.

**Fill-rate audit after every import** — `SELECT COUNT(*) - COUNT(col) AS nulls FROM <table>` per column. A column at 100% NULL over a large import is the signature of either a hallucinated column (drop it) or an unmapped source column (wire it). Resolve both before the ticket is done.

---

#### A Single Search Input Advertising Multiple Modes Must Route Each Mode to Its Dedicated Column (MANDATORY)

> 🔴 **Ticket #2638:** a facility search box labeled "名前 / 郵便番号 / 住所" (name / postal code / address) let a user type a 7-digit postal code, but the generic search query (`buildSearchClause()`) only matched against a `search_blob` column built from name/kana/address — it never looked at `postal_code` at all. Every postal-code search silently returned 0 results, even though `postal_code` was correctly populated in the DB. The UI promised a search mode the query builder never implemented.

1. **If the UI's placeholder/label advertises N search modes, the query-building code must have a branch for each of the N modes** — not just whichever mode happens to fall out of a generic full-text/blob match. Grep the label/placeholder text against the query builder before marking such a ticket done; a mode named in the UI with no matching code path is the bug.
2. **Detect the shape of the keyword and route it to the dedicated indexed column**, rather than relying on one blob column to match everything:
   ```typescript
   // ✅ route recognizably-shaped input to its dedicated column instead of a generic blob match
   function isPostalCodeKeyword(keyword: string): boolean {
     return /^\d{7}$/.test(keyword.replace(/-/g, ''));
   }

   function buildSearchClause(keyword: string) {
     if (isPostalCodeKeyword(keyword)) {
       // exact match against the dedicated, hyphen-normalized column — not a LIKE over free text
       return { clause: POSTAL_CODE_EQUALS_CONDITION, params: [normalizePostalCode(keyword)] };
     }
     return { clause: 'MATCH(search_blob) AGAINST(? IN BOOLEAN MODE)', params: [keyword] };
   }
   ```
3. **Share the routing/condition logic between every entry point that offers the same search modes** (e.g. a popup's dedicated search function and the general list API) via one exported constant/helper — don't let one path gain postal-code routing while a sibling path silently keeps the old blob-only behavior.
4. **Don't trust a bug report's stated root cause without re-verifying against the actual code.** Ticket #2638's own description guessed the cause was a removed backfill job (see the boot-critical-migration section above) — but the DB column was already correctly populated; the real defect was purely in the query builder. Confirm root cause against the live schema/code before implementing the described fix.
5. **Regression test each mode independently**: a 7-digit numeric keyword must hit the postal-code path (exact match, hyphens stripped), and a name/address keyword must still hit the blob/full-text path — assert both, not just the one mode the ticket happened to report.

---

### Atomic SQL for Counter/Increment Operations

> 🔴 **Ticket #1395:** `SELECT` → read value → `UPDATE SET likes = ${currentLikes + 1}` causes race condition under concurrent requests — counts are lost.

**MANDATORY**: All counter/increment operations MUST use atomic SQL:
```typescript
// ❌ WRONG: Race condition — concurrent requests lose counts
const [rows] = await pool.execute<RowDataPacket[]>('SELECT likes FROM reviews WHERE id = ?', [id]);
const currentLikes = rows[0].likes;
await pool.execute('UPDATE reviews SET likes = ? WHERE id = ?', [currentLikes + 1, id]);

// ✅ CORRECT: Atomic increment — safe under concurrent requests
const [result] = await pool.execute<ResultSetHeader>(
  'UPDATE reviews SET likes = likes + 1 WHERE id = ?', [id]
);
if (result.affectedRows === 0) {
  return NextResponse.json({ error: 'Not found' }, { status: 404 });
}
// Fetch updated value after atomic update
const [rows] = await pool.execute<RowDataPacket[]>('SELECT likes FROM reviews WHERE id = ?', [id]);
```

This applies to ALL counter fields: likes, views, vote counts, inventory quantities, etc. Never read-then-write counters in separate queries.

**Same rule applies to attempt-cap / rate-limit counters, not just display counters (MANDATORY, Ticket #2640):** a `SELECT attempts` → app computes `attempts + 1` → compare to cap → separate `UPDATE` sequence lets parallel requests **all read the same pre-increment value**, so all of them pass the cap check (e.g. an OTP/password-reset code's 5-attempt lockout can be bypassed by firing attempts in parallel — every request reads `attempts = 0` before any `UPDATE` commits). Fix the same way: increment atomically FIRST, then judge the cap on the value that increment produced.

```typescript
// ❌ WRONG: parallel requests all read attempts=0, all pass the cap check
const [rows] = await pool.execute<RowDataPacket[]>(
  'SELECT attempts FROM auth_tokens WHERE id = ? AND used_at IS NULL AND expires > NOW()', [tokenId]
);
if (rows[0].attempts + 1 > MAX_OTP_ATTEMPTS) { /* burn + reject */ }
await pool.execute('UPDATE auth_tokens SET attempts = ? WHERE id = ?', [rows[0].attempts + 1, tokenId]);

// ✅ CORRECT: atomic increment first, cap check on the result — parallel requests serialize on the row
const [result] = await pool.execute<ResultSetHeader>(
  'UPDATE auth_tokens SET attempts = attempts + 1 WHERE id = ? AND used_at IS NULL AND expires > NOW()',
  [tokenId]
);
if (result.affectedRows !== 1) { /* already used/expired — reject */ }
const [rows] = await pool.execute<RowDataPacket[]>('SELECT attempts FROM auth_tokens WHERE id = ?', [tokenId]);
if (rows[0].attempts > MAX_OTP_ATTEMPTS) {
  await pool.execute('UPDATE auth_tokens SET used_at = NOW() WHERE id = ?', [tokenId]); // burn the code
  return /* same generic rejection message as a normal wrong-code attempt */;
}
```

This applies to any cap enforced by counting failed attempts under concurrency (OTP verification, password-reset codes, login lockouts) — not just OTP. The increment-then-judge ordering is what makes concurrent requests serialize on the row instead of racing to read the same stale count.

---

### UPSERT for Unique-Constrained Inserts (especially with soft-delete) (MANDATORY)

> 🔴 **Recurring Bug (Tickets #2071, #2074, #2075):** A "re-apply" flow soft-deleted existing child rows (`deleted_at = NOW()`, row NOT physically removed) and then `INSERT`ed fresh rows with the same natural key (e.g. `(care_plan_id, need_no)`). Because the unique index `uq_care_plan_needs (care_plan_id, need_no)` does **not** include `deleted_at`, the new INSERT collided with the soft-deleted row → `Duplicate entry '38-1' for key 'care_plan_needs.uq_care_plan_needs'`. The data was never updated, and the raw SQL error leaked to the UI.

**MANDATORY**: Any `INSERT` into a table with a UNIQUE constraint that *can already hold a matching row* (live OR soft-deleted) MUST use `INSERT ... ON DUPLICATE KEY UPDATE` (UPSERT), not a bare `INSERT`.

```sql
-- ✅ CORRECT: UPSERT revives a soft-deleted row and returns its id
INSERT INTO care_plan_needs (care_plan_id, need_no, need_text, deleted_at)
VALUES (?, ?, ?, NULL)
ON DUPLICATE KEY UPDATE
  need_text  = VALUES(need_text),
  deleted_at = NULL,                 -- ← un-delete the existing row
  id         = LAST_INSERT_ID(id);   -- ← so insertId returns the EXISTING row id
```

**Rules:**
1. **`deleted_at = NULL` in the UPDATE clause** — when the table uses soft-delete, the UPSERT must clear `deleted_at` so the revived row becomes live again. Otherwise it stays soft-deleted but blocks future inserts.
2. **`id = LAST_INSERT_ID(id)`** — so `result.insertId` returns the *existing* row's id (not 0). Child rows that FK to it then attach to the correct parent. Without this, a duplicate-key hit returns `insertId = 0` and children get orphaned.
3. **Either include `deleted_at` in the unique index, OR UPSERT** — pick one consistently. If the index excludes `deleted_at` (common), you MUST UPSERT. Do not assume "I soft-deleted it, so a fresh INSERT is safe" — it is not.
4. **Apply the fix at the repository layer**, not just the one route that reported the bug — every caller of `createX` (apply-from-interview, manual CRUD, etc.) shares the same latent collision. Fix `createNeed`/`createGoal`/`createService`-style helpers once.

---

### Read-then-Create-if-Absent Race Under Concurrency (MANDATORY)

> 🔴 **Recurring Bug (Tickets #2046, #2073):** A route ran multiple targets with `Promise.all([...].map(runTarget))`, and each target independently called `resolveLiveCarePlan(userId)` — a *read, then create-if-absent*. When no row existed yet, both concurrent calls read "absent" before either inserted, so **each created its own record** (ids 37 and 38). The two writes landed on different rows; the UI (which reads the highest id) showed only one target's content, and the other row was orphaned. The same shape produced duplicate open `subscription_periods` rows in #2046.

**MANDATORY**: Never run "read-then-create-if-absent" concurrently for a resource that must be a singleton. Two safe patterns:

1. **Resolve once, before fan-out** — create/resolve the shared row a single time, then pass that resolved row into each parallel branch. The branches must then write *disjoint* columns/children of the *same* row.
   ```typescript
   // ✅ CORRECT: resolve the live record ONCE, then fan out over the shared row
   const carePlan = await resolveLiveCarePlan(userId);          // single create-if-absent
   await Promise.all([
     applyPlan1(carePlan),   // writes care_plans flat columns
     applyPlan2(carePlan),   // rebuilds child needs/goals/services
   ]);

   // ❌ WRONG: each branch resolves independently → concurrent create → duplicate rows
   await Promise.all(targets.map(t => runTarget(t)));            // each calls resolveLiveCarePlan()
   ```
2. **Make the create idempotent at the DB level** — guard the INSERT with a UNIQUE constraint + `INSERT ... ON DUPLICATE KEY UPDATE` (or `INSERT IGNORE` + re-SELECT), so a lost race resolves to the existing row instead of a second one. Check for an existing open/live row *inside the same statement*, not in a separate prior `SELECT`.

**Rule of thumb:** if you see `Promise.all(...map(...))` where each iteration may *create* a shared parent resource, that is a duplicate-creation race. Hoist the creation out of the loop, or make it idempotent.

---

### Multi-Statement Writes (DELETE-then-Re-INSERT, or Parent+Children) MUST Run in a Single Transaction (MANDATORY)

> 🔴 **Ticket #2593:** A PUT handler ran `DELETE FROM payment WHERE budget_item_id = ?` to clear existing rows, then looped over the request body re-inserting each payment with separate `pool.execute` calls — with no transaction wrapping any of it. If a mid-loop INSERT failed (bad value, constraint violation, dropped connection), the old rows were already gone and the new ones were only partially written, with no rollback: **permanent data loss**.

**MANDATORY**: Any route that performs more than one write statement (DELETE+INSERT, UPDATE+INSERT, parent-row+child-rows, etc.) where a partial failure would leave the data inconsistent MUST wrap all of the writes in a single transaction via a dedicated connection — never issue multi-step writes on the bare `pool`.

```typescript
// ❌ WRONG: no transaction — a failure mid-loop leaves data deleted but not re-inserted
await pool.execute('DELETE FROM payment WHERE budget_item_id = ?', [id]);
for (const p of payments) {
  await pool.execute('INSERT INTO payment (...) VALUES (...)', [...]);
}

// ✅ CORRECT: one connection, one transaction, rollback on any failure
const conn = await pool.getConnection();
try {
  await conn.beginTransaction();
  await conn.execute('UPDATE budget_item SET ... WHERE id = ?', [...]);
  await conn.execute('DELETE FROM payment WHERE budget_item_id = ?', [id]);
  if (payments.length > 0) {
    await conn.execute(
      `INSERT INTO payment (budget_item_id, amount, paid_at) VALUES ${payments.map(() => '(?, ?, ?)').join(', ')}`,
      payments.flatMap(p => [id, p.amount, p.paidAt])
    );
  }
  await conn.commit();
} catch (err) {
  await conn.rollback();
  throw err;
} finally {
  conn.release();
}
```

**Rules:**
1. **Grab one connection** (`pool.getConnection()`) for the whole operation — `beginTransaction`/`commit`/`rollback` only apply to statements run on that same `conn`, not on the shared `pool`.
2. **`try/catch/finally`**: commit on success, rollback in `catch`, and always `conn.release()` in `finally` (leaked connections exhaust the pool).
3. Read-only lookups (auth checks, existence SELECTs) that happen *before* the write sequence can stay on `pool.execute` — only the writes that must succeed/fail together need the transaction connection.
4. Apply this to **every** route with the same delete-then-reinsert or multi-table-write shape, not just the one that reported the bug (e.g. an analogous POST that inserts a parent row + child rows in the same request).
5. **Tests for this pattern must assert `conn.release()` was actually called, not just mock it** (Ticket #3065): a mocked `conn.release` that is never asserted on lets a test suite pass even if a future edit accidentally moves `conn.release()` out of `finally` or removes it entirely — the exact regression this transaction pattern exists to prevent. For every success AND every failure/rollback scenario tested, add `expect(conn.release).toHaveBeenCalled()` (or equivalent) — a mock that is merely provided but never checked verifies nothing.
6. **This applies equally to a "delete an entity and its dependents" flow — two (or more) sequential `DELETE`s across related tables, with no INSERT anywhere in the sequence** (Ticket #3100: `deleteNurse` ran `DELETE FROM nurse_group` then `DELETE FROM nurse` as two independent `pool.query()` calls on the bare pool; if the second DELETE failed, `nurse_group` was already emptied while the `nurse` row survived — and since this schema treats "empty `nurse_group`" as "unlimited access," the partial failure was a silent privilege escalation, not just an integrity bug). Don't read "DELETE-then-Re-INSERT" narrowly — any ordered sequence of dependent writes (DELETE+DELETE, UPDATE+DELETE, DELETE+UPDATE) needs the same single-transaction treatment. Precede the deletes with `SELECT ... FOR UPDATE` on the target row over the **same connection** to lock it and confirm it still exists before cascading the dependent deletes.

---

### Unbounded Array Fields in a Request Body MUST Be Length-Capped and Bulk-Inserted (MANDATORY)

> 🔴 **Ticket #2592:** A route accepted a `payments` array from the request body with no length check, then looped over it issuing one `await pool.execute INSERT` per element. A single authenticated request with a huge array could hold a connection while running an unbounded number of sequential queries — pool exhaustion / DoS.

**MANDATORY**: Any request-body array that drives per-element DB writes (or any other per-element expensive operation) MUST be length-validated server-side, and multi-row inserts from that array MUST use a single bulk INSERT, not a per-row loop.

```typescript
// ❌ WRONG: no cap, N sequential queries for N rows
for (const p of payments) {
  await pool.execute('INSERT INTO payment (...) VALUES (?, ?, ?)', [...]);
}

// ✅ CORRECT: cap + single bulk INSERT
const MAX_PAYMENTS = 30;
if (payments.length > MAX_PAYMENTS) {
  return NextResponse.json({ error: `payments 최대 ${MAX_PAYMENTS}건까지 가능합니다.` }, { status: 400 });
}
if (payments.length > 0) {
  await conn.execute(
    `INSERT INTO payment (budget_item_id, amount, paid_at) VALUES ${payments.map(() => '(?, ?, ?)').join(', ')}`,
    payments.flatMap(p => [budgetItemId, p.amount, p.paidAt])
  );
}
```

**Rules:**
1. **Pick a realistic cap** for the field (tens, not thousands) and return `400` with a clear message when exceeded — validate the length *before* running any query.
2. **One bulk INSERT beats N single INSERTs** — build multi-row `VALUES (?, ?, ?), (?, ?, ?), ...` and a flattened params array instead of looping `pool.execute`/`conn.execute` per row.
3. This applies to any array field the client fully controls that fans out into per-element DB work (INSERT, UPDATE, or external calls) — not just payments.

---

# Part 1: UI Testability

## data-testid Attributes

Add `data-testid` to all UI elements. Use camelCase: `loginButton`, `emailInput`, `todoItem_${index}`.

| Element | Pattern |
|---------|---------|
| Button | `data-testid="actionButton"` |
| Input | `data-testid="fieldInput"` |
| Container | `data-testid="screenName"` |
| List item | `` data-testid={`item_${index}`} `` |
| Modal | `data-testid="modalName"` |
| Link | `data-testid="navLink"` |

Use `data-testid` (not `id` or `className`) for testing.

> 🔴 **Tickets #2583–#2586:** A single diff rewrote a `new`/`edit` page pair sharing one form layout (`budget-items/new/page.tsx` ↔ `budget-items/[id]/edit/page.tsx`, a spec-mandated "동일한 폼 레이아웃 재사용" pair) and left their testids on two different naming styles — `/new` ended up kebab-case, `/edit` ended up camelCase, the exact opposite of this section's stated camelCase default, applied inconsistently *between the two files in the same commit*. See "A `new`/`edit` Page Pair Must Match on EVERY Convention" below for the full incident, including the other convention types (required-field labels, validation-error UX, field widget choice) that drifted in the same diff.

**MANDATORY when a ticket touches a page that has a sibling sharing the same form layout (a `new`/`edit` pair, or any two views documented as reusing one layout):** before choosing testid names for the page you're writing, grep the SIBLING page's current testids first. If the sibling already uses a style different from this section's camelCase default (e.g. kebab-case), match the sibling's actual style exactly — matching the sibling beats matching this section's default. Never let two pages that are supposed to share a layout end up on two different naming conventions, in either direction.

### Navigation Rules

> 🔴 **Recurring Bug (Ticket #838):** `<button onClick={() => router.push()}>` fails before hydration.

1. **All page navigation MUST use `<Link>` from `next/link`** — never `<button>` + `router.push()`
2. `useRouter().push()` only for programmatic redirect after action (form submit, login)
3. Style links with CSS: `<Link className={styles.navButton} href="/page">...</Link>`

```tsx
// ✅ CORRECT
import Link from 'next/link';
<nav data-testid="mainNavigation">
  <Link data-testid="homeLink" href="/">Home</Link>
</nav>
```

### A Static Breadcrumb/Nav Label Referencing a Page Must Be Re-Audited When That Page's Data Scope Changes (MANDATORY — Ticket #91/#3121)

> 🔴 **Ticket #91/#3121:** an earlier ticket narrowed a list page from "모든 병동" to "내 담당 병동만" (scoped to the logged-in nurse). The page's own heading and filters were updated correctly, but a breadcrumb label elsewhere in the app that links to it (`전체 병동 목록`) was left untouched — after the scope change, clicking that literal, unchanged breadcrumb text led to a page that no longer showed "전체" anything, so the label actively misdescribed its own destination.

**MANDATORY whenever a ticket changes what a page shows, filters, or scopes (not just how it looks):**
1. **Grep for every hardcoded string that names or describes the destination page** — breadcrumb arrays/config, nav menu labels, page-title props passed from a parent, `<title>`/meta description, and any "~로 돌아가기" back-link text — not just the page's own heading.
2. **Treat a label as part of the page's contract, not decoration.** If the ticket changes what data a page scopes to, restates business rules, or changes who can act on it, any label describing that page in plain language ("전체", "모든", a role name, a count) must be checked against the new behavior and updated in the SAME commit.
3. **This is the same "audit every inbound reference" discipline as the role-guard section elsewhere in this guide** (see "Restricting a Shared Page to One Role...") — applied to descriptive text instead of access control. Don't scope the audit down to functional correctness only; a label that becomes actively misleading is still a shipped bug even though nothing crashes and no data is wrong.
4. **Regression test**: assert the breadcrumb/nav label text does not contain scope words (전체/모든/all) that contradict the destination page's actual (now-narrowed) query/filter — a simple string-content assertion is enough to catch drift on future scope changes.

### URL Param Management When Navigating (MANDATORY)

> 🔴 **Ticket #2324:** A "← 一覧に戻る" button inside an interview detail view reset React component state (switching to list view visually) but did NOT remove `interviewId` from the URL. The URL still showed `?tab=interview&interviewId=899` after clicking back. Reloading or sharing the URL re-opened the detail view, contradicting what the user was looking at. The bug was invisible during a quick click-test because the visual state was correct; it only surfaced on reload/share.

**When a component switches between views based on a URL search param (e.g., `?detailId=N` shows a detail, absent = list):**
1. **Navigating back to the list MUST use `router.replace()` to remove the param** — resetting component state alone is NOT enough.
2. Preserve other params (e.g., `?tab=interview`) while removing only the detail param.

```tsx
import { useRouter, useSearchParams, usePathname } from 'next/navigation';

function backToList() {
  // ✅ Reset component state AND update the URL
  setSelectedId(null);

  const params = new URLSearchParams(searchParams.toString());
  if (params.has('interviewId')) {
    params.delete('interviewId');
    router.replace(`${pathname}?${params.toString()}`);
  }
}
```

### Client-Side Mode Toggles (Login/Signup, Tabs) Must Sync URL AND `document.title` in BOTH Directions (MANDATORY)

> 🔴 **Tickets #3163, #3164, #3165:** a login/signup page toggled between the two modes with client-side state only. #3163: switching to signup mode left `document.title` showing "로그인" (never updated). #3164, fixed alongside URL sync: switching modes updated the URL query param one direction (e.g. deep-linking into signup worked) but not the other (toggling back to login in the UI left the stale `?mode=signup` in the URL — reload/share re-opened signup). #3165, a regression from the #3164 fix: `document.title` was then wired to the mode, but the update lost the shared site-name suffix (e.g. became a bare "로그인" instead of "로그인 | 서비스명"), because the fix reset the whole title string instead of only swapping the mode-specific segment.

**MANDATORY for any component that toggles between two or more modes via client-side state where the mode is also reflected in the URL and/or the page title (login/signup, tab switchers driven by a query param):**
1. **URL sync must be bidirectional.** Every state-changing action that flips the mode (button click, link) must update the URL query param to match — not just the initial mount/deep-link-in direction. Use the same `router.replace()` + `URLSearchParams` pattern as "URL Param Management When Navigating" above, called from EVERY toggle handler, not only from the code path that reads the param on load.
2. **`document.title` must be kept in sync with the same mode state**, via a `useEffect` keyed on the mode value — do not set it once on mount and assume it stays correct across client-side toggles.
3. **When building the title string, swap only the mode-specific segment and preserve any shared suffix/prefix** (site name, brand) — do not replace the whole `document.title` with a bare mode label. Extract the suffix into a shared constant so both the initial render and every toggle use the identical template:
   ```tsx
   const SITE_TITLE_SUFFIX = ' | 서비스명';
   useEffect(() => {
     document.title = (mode === 'signup' ? '회원가입' : '로그인') + SITE_TITLE_SUFFIX;
   }, [mode]);
   ```
4. **Regression test both directions explicitly**: toggle login→signup→login (not just one direction) and assert the URL param AND `document.title` (including the suffix) are correct after EACH transition, not just the final state.

### Cross-Feature Deep-Link Query Params Must Use an Unambiguous Key, Never a Bare Numeric ID (MANDATORY)

> 🔴 **Ticket #2653:** A member-detail page linked to `/leads?person=${member.id}`, intending "open the inquiry thread for this member." The `/leads` page already used `person` as an entirely different identifier (an inquiry thread ID), and `inquiry_threads` has no `member_id` column — the two ID spaces are unrelated. Every click landed on a 404 or the wrong record, because `person=42` was silently reinterpreted as inquiry-thread #42 instead of member #42.

**MANDATORY when linking from one feature/table to another via a URL query param:**
1. **Never name a query param after the generic role it plays ("id", "person", "target") when the two features key their records differently** — a numeric ID is only meaningful within the entity space that issued it. If page A's `id` means "member id" and page B's `id` means "ticket id", reusing the param name across a cross-feature link silently produces a wrong-entity lookup, not an error.
2. **Prefer a naturally-unambiguous join key that both sides already share** (e.g. `email=`) over a numeric primary key when the two features do not share the same primary key space. `?email=user@example.com` cannot be misread as any other entity's numeric ID.
3. **If a numeric ID must be used, qualify the param name with the source entity** (`memberId=`, not `id=` or `person=`) so the receiving page cannot accidentally match it against a different column.
4. **Before wiring a deep link across features, check the receiving page's actual query-param handling** (grep the target page/route for how it reads that param) rather than assuming the name means what you intend — the bug here was invisible until it hit an existing param name that meant something else.

### Never Create Page Stubs That Redirect to Home (MANDATORY)

> 🔴 **Ticket #2323:** `/interviews/[id]/page.tsx` was a one-line stub returning `redirect('/')`. Any deep-link to `/interviews/898` sent users to the home page, making it impossible to share or bookmark individual records. The ticket that created the listing page had not yet implemented the detail page, and the stub shipped unnoticed.

**Rules:**
- **Never ship a page stub that redirects to `/`** — if the real page isn't implemented yet, omit the file entirely (Next.js returns 404, which is honestly better than a silent redirect).
- If a page is meant to redirect to a canonical URL (e.g., `/interviews/[id]` → `/elderly/[eid]?tab=interview&interviewId=[id]`), **implement the redirect correctly** — fetch the entity, derive the target, call `redirect()` to the right destination. Return `notFound()` when the entity doesn't exist.

```tsx
// ✅ CORRECT: real redirect with entity lookup
export default async function InterviewDetailPage({ params }: { params: { id: string } }) {
  const id = Number(params.id);
  if (!Number.isFinite(id)) notFound();

  const interview = await getInterviewById(id);
  if (!interview) notFound();

  redirect(`/elderly/${interview.elderly_person_id}?tab=interview&interviewId=${id}`);
}

// ❌ WRONG: stub redirect to home
export default function InterviewDetailPage() {
  redirect('/'); // makes the page unreachable via deep-link
}
```

### Hydration Indicator

Interactive layout elements (theme toggle, sidebar) need `data-hydrated` attribute:

```tsx
'use client';
const [hydrated, setHydrated] = useState(false);
useEffect(() => { setHydrated(true); }, []);
<header data-testid="header" data-hydrated={hydrated}>...</header>
```

### data-testid in ALL Rendering States

> 🔴 **Recurring Bug (Ticket #846):** `data-testid="backButton"` missing in error state caused 30s timeouts.

Any `data-testid` used in tests MUST exist in ALL states (loading, error, success). Place shared elements (back buttons) outside conditional blocks.

## Mock Login (Required for Testing)

Implement `/test-login` page with: signup → login API calls, max 3 retries for CI cold start, `window.location.href` for redirect (NOT `router.push()` — SPA routing doesn't apply Set-Cookie, Tickets #382, #383). Block in production via middleware.

> 🔴 **Recurring Bug (Tickets #1320, #1321):** Mock login endpoints MUST be guarded with `process.env.NODE_ENV !== 'production'`. Without this guard, hardcoded test credentials (e.g., `test/test`) become a **production backdoor**. Always wrap mock login logic:
> ```typescript
> if (process.env.NODE_ENV !== 'production' && id === 'test' && password === 'test') {
>   // Mock login logic — only in non-production
> }
> ```
> Do NOT add a redundant `=== 'production'` check inside a `!== 'production'` block — TypeScript type narrowing makes it always `false`, causing TS2367 build errors (Ticket #1327).

---

# Part 2: Responsive Design

### Layout Pattern

```css
/* ✅ CSS Modules (Recommended) */
.container {
  width: 100%;
  max-width: 600px;
  margin: 0 auto;
  padding: 20px;
}
@media (max-width: 768px) {
  .container { padding: 16px; max-width: 100%; }
}
@media (min-width: 1025px) {
  .container { max-width: 1200px; }
}
```

### Key Rules
- **Mobile First**: Base=mobile, expand with `min-width` media queries
- **Breakpoints**: Mobile (~767px), Tablet (768px), Desktop (1024px+)
- **Flexbox/Grid** with `flex-wrap`. Responsive typography: `clamp()` or media queries
- **Images**: `next/image` with `sizes` prop for content images that benefit from responsive
  srcset/optimization (hero images, photos, user-uploaded media). **For small fixed-size static
  assets (a logo, an icon), prefer a plain `<img>` over `next/image`** (Ticket #3077): `next/image`
  rewrites `src` to go through its `/_next/image?url=...&w=...&q=...` optimizer route, which (a)
  breaks tests/snapshots that assert the raw static path, and (b) can misbehave on a deployment
  without TLS in front of it (prior Ticket #2959). If the asset is a single small static file with
  a known fixed size, use `<img src="/logo.png" width={220} height={53} decoding="async" alt="..." />`
  instead — no optimizer indirection, and no test-brittleness.
- Inline styles only for dynamic values or 1-2 simple properties
- **🔴 Buttons inside a header row that switches to `flex-direction: column` on mobile MUST have `align-self: flex-start`** (Ticket #2704): a `.header`/`.cardHeader`-style flex container commonly does `@media (max-width: 768px) { flex-direction: column; align-items: stretch; }` so its children (labels, inputs) fill the width — but a **button** child stretched the same way silently loses its compact/outline appearance and becomes full-width. Every button placed in such a container needs `align-self: flex-start` explicitly (it is not implied by `align-items: stretch` being absent — a sibling `width: 100%` rule anywhere in the mobile media query for that button's class has the same effect and must also be removed). When copying a header-row pattern to a new section, copy this rule too — it does not "come along" automatically with the flex layout.

### Font Sizes in Module CSS MUST Use Design Tokens, Never Hardcoded Pixel Values (MANDATORY)

> 🔴 **Ticket #3077:** A new `.calBtn` rule in `RecordFeed.module.css` used `font-size: 20px` — a value not in the project's type scale. The repo's own `src/test/design-tokens.test.ts` check (which greps module CSS for hardcoded `font-size` values outside the `--text-*` custom-property set) failed the build. Fixed by replacing it with `var(--text-sub)` (the nearest existing type-scale token, 19px).

**Rule**: Never write a literal `font-size: <n>px` (or `rem`/`em` literal) in a `*.module.css` file. Always use the project's existing `--text-*` design tokens defined in `globals.css` `:root` (e.g. `var(--text-sub)`, `var(--text-body)`, `var(--text-title)`). Before adding a new font-size rule:
1. **Check `globals.css` `:root` (or the nearest equivalent token file) for an existing `--text-*` token** whose value is equal to, or close to, what you need — reuse it rather than inventing a new pixel value.
2. **If no token is close enough**, add a new `--text-*` token to `:root` (naming it by role, e.g. `--text-caption`, not by pixel size) and reference that — never a bare literal in the component's module CSS.
3. This applies to every `font-size` declaration, including ones added inside a `@media` block or a one-off utility class — a project's design-token test typically scans the whole file, not just top-level rules.
4. If unsure whether a test enforces this, check for a `design-tokens.test.ts`/`design-tokens.spec.ts` file in `src/test/` before assuming it's safe to hardcode.

### CSS Modules — Pure Selectors Only, and `:global` Must Use the Functional Form (MANDATORY — Tickets #1967, #1968, #1970)

> 🔴 **Ticket #1967 (Auto-Bug for #1965):** `detail.module.css` added `@media print` rules `[data-testid="carePlan1CurrentVersion"]` and `[data-testid="carePlan1CurrentVersion"] *`. Dev server silently accepted them; `next build` (Turbopack 16.2 + Lightning CSS) failed with `Selector "[data-testid=\"carePlan1CurrentVersion\"]" is not pure. Pure selectors must contain at least one local class or id.` The whole production build was blocked. Fix: pair the attribute selector with a local class (`.plan1CurrentVersion`) and put that class on the element alongside the existing `data-testid`.
>
> 🔴 **Ticket #1968 (recurrence — second pure-selector violation in the same print block):** The companion `body *` rule inside the same `@media print` block was also impure (no local class/id). The naive fix attempt wrapped it in `:global { body * { … } }` — **block form** — which Lightning CSS rejects with `Ambiguous CSS module class not supported`. Fix in #1970: use the **functional form** `:global(body *) { … }` instead.
>
> 🔴 **Ticket #1970 (Auto-Bug for #1968):** Confirms that `:global { … }` block form is unsupported by Turbopack 16+ / Lightning CSS, even though older webpack + css-loader accepted it. Only the parenthesized functional form `:global(selector) { … }` is portable.

**The two rules together (BOTH MANDATORY):**

1. **Every selector in a `*.module.css` file MUST contain at least one local class or id** — attribute-only selectors (`[data-testid="…"]`, `[aria-current="page"]`), element-only selectors (`body`, `body *`, `div`, `*`), and pseudo-class-only selectors (`:disabled`) are **impure** and fail `next build` with `Selector "…" is not pure.` Turbopack/Lightning CSS enforces this in production builds; the dev server (often still on webpack/css-loader) silently accepts impure selectors and gives you a false sense of safety.
2. **`:global` only supports the functional form `:global(selector)`** — block form `:global { … }` is rejected with `Ambiguous CSS module class not supported`. Convert every block to a functional wrapper around the inner selector.

**Decision tree for impure selectors:**

- **You need to target a `data-testid` from the component itself (most common case):** Add a local class to that element and key the CSS off the class, not the attribute. The `data-testid` stays on the element for tests.
  ```css
  /* ❌ WRONG: attribute-only selector — impure */
  @media print {
    [data-testid="carePlan1CurrentVersion"] { display: block; }
    [data-testid="carePlan1CurrentVersion"] * { visibility: visible; }
  }

  /* ✅ CORRECT: local class drives styling; data-testid stays for tests */
  @media print {
    .plan1CurrentVersion { display: block; }
    .plan1CurrentVersion * { visibility: visible; }
  }
  ```
  ```tsx
  // Apply BOTH the className and the data-testid on the element
  <section className={detailStyles.plan1CurrentVersion} data-testid="carePlan1CurrentVersion">
  ```
  Verify the local class actually lands on the element — the most common follow-up bug is renaming the CSS rule but forgetting to add `className={styles.foo}` in the TSX (the rule then matches nothing and the print/hide behavior silently breaks).

- **You need to target a globally-scoped element (`body`, `html`, `body *`) inside the module — typical for `@media print { body * { visibility: hidden } }`:** Use the **functional** `:global(selector)` form, not the block form.
  ```css
  /* ❌ WRONG: block form — Turbopack rejects with "Ambiguous CSS module class not supported" */
  @media print {
    :global {
      body * { visibility: hidden; }
    }
    .plan1CurrentVersion,
    .plan1CurrentVersion * { visibility: visible; }
  }

  /* ✅ CORRECT: functional form — portable across css-loader and Lightning CSS */
  @media print {
    :global(body *) { visibility: hidden; }
    .plan1CurrentVersion,
    .plan1CurrentVersion * { visibility: visible; }
  }
  ```
  Note the specificity is unchanged: `:global(body *)` is still `(0,0,2)`, and `.plan1CurrentVersion *` is `(0,1,1)`, so the local-class rules continue to override the global hide rule — print behavior is preserved.

- **You need a one-off element selector with no test hook (rare):** Add a wrapper class and qualify the element selector with it (`.printRoot body { … }`).

**Verification before committing any `*.module.css` change:**

1. **Run `next build` locally** — or at minimum visually scan the diff for `[data-…]`, `body`, `html`, `*`, `:disabled`, `:focus` etc. appearing on the **left** of `{` with no leading `.className`/`#id`. If any selector starts with anything other than a local class or id (or `:global(…)` wrapping the impure part), it will fail production build.
2. **Grep the diff for `:global` followed by `{` not preceded by a closing parenthesis:**
   ```sh
   rg -n ':global\s*\{' src/**/*.module.css   # MUST return zero hits
   rg -n ':global\([^)]+\)\s*\{' src/**/*.module.css   # functional form — allowed
   ```
3. **Dev server passing is not evidence of build correctness.** Turbopack/Lightning CSS is stricter than the dev-server CSS pipeline. Tickets #1967 and #1968 both passed in dev and failed at `next build`.

**Regression test pattern (jsdom — file-content assertion, not computed style):**

Read the `.module.css` with `fs.readFileSync` and assert four things using a small brace-depth tracker so nested `@media` blocks don't confuse the regex:

```ts
const css = fs.readFileSync('src/app/.../detail.module.css', 'utf8');

// (a) No attribute-only selector — pure-selector violation.
expect(css).not.toMatch(/^\s*\[[^\]]+\]\s*\*?\s*\{/m);
expect(css).not.toMatch(/,\s*\[[^\]]+\]\s*\*?\s*\{/m);

// (b) No bare element-only selector at the start of a rule (body, html, *, body *).
//     Walk the file with a brace-depth counter; at depth 0 a selector starting with
//     `body`, `html`, `*` (and not preceded by `.` or `:global(`) is impure.

// (c) No `:global { … }` block form. Only the functional `:global(selector) { … }` form is allowed.
expect(css).not.toMatch(/:global\s*\{/);

// (d) The print/visibility-toggle behavior is preserved:
//     - `:global(body *)` (or equivalent) sets `visibility: hidden`
//     - the local-class rule sets `visibility: visible` with HIGHER specificity
expect(css).toMatch(/:global\(body \*\)\s*\{[^}]*visibility:\s*hidden/);
expect(css).toMatch(/\.plan1CurrentVersion[\s,*]*\{[^}]*visibility:\s*visible/);
```

Pair this with a separate test that confirms the component actually applies the local class: `render(<CarePlanTab …/>)`, find by `data-testid="carePlan1CurrentVersion"`, and assert `element.className` contains the hashed CSS Module class (`expect(el.className).toMatch(/plan1CurrentVersion/)`). Otherwise the CSS rule exists but matches nothing.

**Why this keeps recurring (anti-pattern recap):**

- `:disabled`, `:focus`, `[data-testid=…]`, `[aria-current=…]`, `body`, `html`, `*` all *look* like selectors that should "just work" because they do in plain CSS and in webpack + css-loader. They don't work in Lightning CSS / Turbopack inside a CSS Module file.
- When you fix one impure selector, **scan the same file for the rest of the impure rules in the same block** — Ticket #1968 happened because Ticket #1967 fixed the attribute selector but left the companion `body *` rule untouched, and Ticket #1970 happened because the #1968 fix used the rejected block form. **Treat a pure-selector failure as "audit the whole file," not "patch the one line."**
- Search the whole file once per change:
  ```sh
  rg -nE '^\s*(\[|body|html|\*|:[a-z])' path/to/file.module.css   # candidate impure selectors
  rg -n ':global\s*\{' path/to/file.module.css                    # block-form :global
  ```

### Flex Items Min-Width on Mobile (MANDATORY)

> 🔴 **Ticket #1605:** A 2-step service selector (two stacked dropdowns) inside a flex container was allocated only 26px width on 390px viewport — both dropdowns were invisible. The parent used `flex: 1 1 0%` with no `min-width`, allowing the browser to crush the element to near-zero when siblings took fixed space.

**MANDATORY for flex layouts with interactive elements:**
- **Always set `min-width`** on flex items containing inputs, selects, or interactive controls — `flex: 1 1 0%` alone allows shrinking to 0
- Set `min-width` to at least the minimum usable width for the content (e.g., `160px` for dropdowns, `120px` for text inputs)
- Use `flex: 1 1 <min-width>` shorthand to combine flex-grow with a floor: `flex: 1 1 160px`
- Verify on 390px viewport (smallest common mobile) that all interactive elements remain usable

```css
/* ✅ CORRECT: flex item with min-width floor */
.selectorWrap {
  flex: 1 1 160px;
  min-width: 160px;
}

/* ❌ WRONG: no min-width — crushed to ~0px on narrow viewports */
.selectorWrap {
  flex: 1 1 0%;
}
```

### flex-basis Becomes Vertical Height When Parent Switches to column (MANDATORY)

> 🔴 **Ticket #1763:** A search-form row using `flex: 1 1 220px` worked fine at desktop (220px = min horizontal width). On `@media (max-width: 768px)` the parent `.filters` switched to `flex-direction: column`, and the same `flex: 1 1 220px` reinterpreted the basis as the **main-axis preferred height** — the input row inflated to ~220px tall on mobile/tablet, with the placeholder floating near the bottom. The cause is NOT `align-items: stretch` (red herring); it's flex-basis applying to whichever axis is the main axis.
>
> 🔴 **Ticket #1935 (recurrence):** `FacilitySearchModal.module.css` `.searchInput` had `flex: 1 1 180px` → on mobile `flex-direction: column`, the input rendered ~180px tall (placeholder vertically centered in an empty oversized box). The desktop selector ("flex-basis = min horizontal width") was reused inside the mobile media query — same root cause as #1763, same fix.
>
> 🔴 **Ticket #1934 (compound recurrence — axis flip + `justify-content`):** `CareManagerSection.module.css` `.itemInfo` had `flex: 1 1 200px`. On mobile the parent `.listItem` switched to `flex-direction: column` (flex-basis flipped to a 200px height), AND `justify-content: space-between` was left in the mobile rule — so the badge was pushed to the very bottom of the inflated card, leaving a ~200px empty white gap between the name and the badge. **The axis flip and the row-axis `justify-content` are companion bugs**: the flip inflates the cell, then `space-between` distributes the sparse content across that inflated height.
>
> 🔴 **Ticket #2189 (horizontal-overflow variant — multi-panel layout):** A 2-column detail page (`.leftPanel` + `.rightPanel` side by side) added `@media (max-width: 768px)` that set `width: 100%` on `.leftPanel` but omitted `.rightPanel`. `.rightPanel` had `flex: 1` (= `flex: 1 1 0%`): with `flex-direction: column`, the `flex-basis: 0` became a height hint, so the panel's **width** fell back to intrinsic content width (618px from inner tab content) — causing 259px of horizontal overflow at 375px viewport. The axis-flip doesn't just inflate HEIGHT on basis-carrying children — it also un-constrains WIDTH on any child whose width wasn't explicitly overridden for column mode. **Partial mobile override (only one sibling panel gets `width: 100%`) is always wrong.**

**MANDATORY when a flex container switches `flex-direction` between row (desktop) and column (mobile):**

- **Override `flex` inside the mobile media query** for every child whose desktop `flex-basis` was a horizontal-width hint, not a vertical-height hint. Set `flex: 0 0 auto` (or `flex: none`) on mobile so the child sizes to content height instead of stretching to the desktop basis.
- The `flex: 1 1 <px>` shorthand is **axis-agnostic** — the browser does not know your intent. If your intent is "minimum horizontal width 220px," that meaning evaporates the moment `flex-direction` flips.
- **Also override `justify-content` in the mobile media query** if the desktop value was `space-between` / `space-around` / `space-evenly` and the mobile column should pack content top-aligned. With `flex-direction: column`, `justify-content` distributes children along the **vertical** main axis — combined with any residual inflated height (axis-flip, parent `height`, `min-height`), it pushes children apart vertically. Use `flex-start` (or `flex-end`) on mobile unless you genuinely want vertical distribution.
- **Add `height: auto` on the parent** in the mobile media query if the desktop rule set a fixed `height` / `min-height`. A leftover `min-height: 60px` plus column mode and `space-between` reliably produces a ~60–260px tall card with an empty gap.
- **For 2-column or multi-panel layouts, add `width: 100%; max-width: 100%` to EVERY sibling panel in the mobile media query** — not just one. A partial override (e.g., only `.leftPanel` gets `width: 100%` but `.rightPanel` is skipped) leaves the skipped panel free to grow to its intrinsic content width, causing horizontal overflow. Include `box-sizing: border-box` and `overflow-x: hidden` as belt-and-suspenders.
- The full mobile override checklist for any row that wraps to a column on mobile: `flex` (child) → `flex: 0 0 auto`; `justify-content` (parent) → `flex-start`; `align-items` (parent) → `flex-start` or `stretch`; `width` (child) → **`100%` MANDATORY for all panel/wide-content children to prevent horizontal overflow**; `max-width: 100%; box-sizing: border-box` (child) → prevent inner content from widening beyond viewport; `gap` (parent) → reduce since vertical gap reads larger than horizontal at the same px.
- Verify on 375px viewport that input rows are normal input height (~38–48px), not stretched, that there is **no large empty white gap** between siblings in a stacked row, and that **`document.body.scrollWidth` equals the viewport width** (no horizontal overflow).

```css
/* ✅ CORRECT: desktop flex-basis is for horizontal width only; reset on column mode */
.filters { display: flex; flex-direction: row; justify-content: space-between; gap: 12px; }
.searchForm { flex: 1 1 220px; }  /* desktop: min 220px wide, grow to fill */

@media (max-width: 768px) {
  .filters {
    flex-direction: column;
    justify-content: flex-start;   /* ← MUST override — space-between pushes children apart vertically */
    align-items: flex-start;
    height: auto;                  /* ← MUST override any desktop fixed height */
  }
  .searchForm {
    flex: 0 0 auto;                /* ← MUST override — sizes to content, not 220px tall */
    width: 100%;
  }
}

/* ❌ WRONG: desktop flex + justify-content untouched on mobile
   → flex-basis becomes 220px height AND space-between pushes children apart vertically */
.filters { display: flex; flex-direction: row; justify-content: space-between; }
.searchForm { flex: 1 1 220px; }

@media (max-width: 768px) {
  .filters { flex-direction: column; }
  /* .searchForm still flex: 1 1 220px → 220px tall
     .filters still justify-content: space-between → children pinned to top and bottom of inflated parent
     Result: ~260px tall card with a big empty gap in the middle */
}

/* ✅ CORRECT: 2-column → single-column collapse: ALL panels get width: 100% */
.detailLayout { display: flex; flex-direction: row; gap: 24px; }
.leftPanel  { width: 320px; flex-shrink: 0; }
.rightPanel { flex: 1; }  /* desktop: fill remaining horizontal space */

@media (max-width: 768px) {
  .detailLayout { flex-direction: column; }
  .leftPanel {
    flex: 0 0 auto;
    width: 100%;           /* ← explicit — no longer constrained by desktop 320px */
    max-width: 100%;
    box-sizing: border-box;
  }
  .rightPanel {
    flex: 0 0 auto;        /* ← MUST override flex:1 — releases flex-basis:0 height confusion */
    width: 100%;           /* ← MANDATORY — without this, width reverts to intrinsic content width */
    max-width: 100%;
    overflow-x: hidden;    /* ← belt-and-suspenders */
    box-sizing: border-box;
  }
}

/* ❌ WRONG: only leftPanel gets width:100%; rightPanel omitted
   → rightPanel width reverts to intrinsic content width (e.g. 618px) → horizontal overflow */
@media (max-width: 768px) {
  .detailLayout { flex-direction: column; }
  .leftPanel { width: 100%; }
  /* .rightPanel missing → flex:1 flex-basis:0 becomes height hint; width = intrinsic 618px → overflow */
}
```

**Regression test pattern** — read the CSS module file directly and assert (1) desktop preserves `1 1 220px`, (2) the mobile `@media` block contains a `.searchForm` override with `flex: 0 0 auto` and `width: 100%`, (3) the override does NOT contain `220px`, AND (4) the mobile `@media` block does NOT contain `justify-content: space-between` (or a fixed `height: <px>` / `min-height: <px>` that would compound the axis-flip). Use a brace-depth tracker so nested `@` rules don't trip up the parser. jsdom does not apply CSS modules, so assert against the CSS source text, not computed styles.

### Flex-Wrap Nowrap + Overflow-Auto Hides Content on Mobile (MANDATORY)

> 🔴 **Ticket #1652:** Three chatbot FAQ buttons in a `flex-wrap: nowrap` + `overflow-x: auto` container had total scrollWidth 499px on a 375px viewport. The third button was hidden off-screen — users had to discover horizontal scrolling to see it. A prior font-size bump (14px → 15px) pushed the row over the viewport threshold.

**MANDATORY for multi-item action/suggestion rows on mobile:**
- **Prefer `flex-wrap: wrap`** over `flex-wrap: nowrap` + `overflow-x: auto` for button groups, chips, tag clouds, FAQ suggestions, etc. Horizontal scroll is rarely discoverable on mobile; wrapping to a second row is
- If you MUST use horizontal scroll (e.g., a carousel), provide a visible scroll affordance (arrow indicator, partial peek of the next item, scroll hint)
- When an item's font size, padding, or icon changes, re-verify at 375px viewport that the row still fits or wraps — do NOT assume a row that fit at 14px will fit at 15px

```css
/* ✅ CORRECT: wrap to second row on narrow viewports */
@media (max-width: 767px) {
  .faqContainer { flex-wrap: wrap; }
  .faqButton {
    flex: 1 1 140px;           /* min 140px per button, grows to fill */
    min-width: 140px;
    white-space: normal;       /* allow long labels to wrap */
    word-break: keep-all;      /* keep CJK words intact across line breaks */
  }
}

/* ❌ WRONG: content hidden off-screen, no scroll hint */
.faqContainer {
  flex-wrap: nowrap;
  overflow-x: auto;
}
```

### Horizontal Scroll Container: overflow-x: auto Implicitly Sets overflow-y: auto (MANDATORY)

> 🔴 **Ticket #2218:** A tab bar (`.tabBar`) had `overflow-x: auto` with no `overflow-y` declaration. Per CSS spec, when `overflow-x` is set to any value other than `visible`, `overflow-y` is **implicitly converted to `auto`** — it can never remain `visible`. The `.tabButton` elements used `margin-bottom: -2px` to render an active underline that visually extended below the container boundary. Because `overflow-y` was now `auto`, the browser treated this as vertical overflow and rendered a vertical scrollbar and a grey area below the tab bar.

**MANDATORY for any container that uses `overflow-x: auto` or `overflow-x: scroll`:**

- **Always explicitly declare `overflow-y: clip`** (preferred) or `overflow-y: hidden` alongside `overflow-x: auto` on horizontal scroll containers such as tab bars, carousels, and horizontal nav rows.
- `overflow-y: clip` is the correct choice when child elements use **negative margins** to achieve design effects (e.g., `margin-bottom: -2px` for a tab active underline that visually bleeds outside the container) — unlike `overflow-y: hidden`, `clip` does NOT create a new scroll container, so the negative-margin trick still renders correctly.
- `overflow-y: hidden` works for containers where children do not rely on negative margins or out-of-bounds positioning.
- The implicit `auto` behavior is a CSS spec rule, not a browser quirk — it applies in all browsers.

```css
/* ✅ CORRECT: explicitly suppress vertical overflow; allows negative-margin tab underlines */
.tabBar {
  display: flex;
  flex-wrap: nowrap;
  overflow-x: auto;
  overflow-y: clip;            /* ← MANDATORY: prevents implicit overflow-y: auto */
  -webkit-overflow-scrolling: touch;
}

/* ❌ WRONG: overflow-x: auto alone implicitly sets overflow-y: auto */
.tabBar {
  display: flex;
  flex-wrap: nowrap;
  overflow-x: auto;
  /* overflow-y is now `auto` — negative-margin children cause vertical scrollbar + grey area */
}
```

**When to use `clip` vs `hidden`:**
- Use `overflow-y: clip` when tab buttons, indicators, or any child uses `margin-bottom: -Npx` or `translateY` to visually extend past the container edge (clip does not form a scroll container).
- Use `overflow-y: hidden` only if no child relies on negative margin or transform to extend outside the container.

### A Later CSS Rule's Shorthand `overflow` Silently Overwrites an Earlier Rule's Longhand `overflow-x` (MANDATORY)

> 🔴 **Ticket #2658:** A scrollable wrapper declared `.scrollWrap { overflow-x: auto; }` to enable horizontal scroll on ~9 list screens. Each of those screens also wrapped the table in a shared `.list-card { overflow: hidden; ... }` card container applied to the SAME element (both classes on one `<div className={`${styles.listCard} ${styles.scrollWrap}`}>`). Because `overflow` (shorthand) sets `overflow-x` AND `overflow-y` together, whichever rule's `overflow`/`overflow-x` comes LAST in the compiled CSS wins for the x-axis — `.list-card`'s shorthand `overflow: hidden` silently overwrote `.scrollWrap`'s longhand `overflow-x: auto`, killing horizontal scroll across every screen that combined the two classes, with no error or warning.

**MANDATORY when combining two CSS classes on the same element where one sets `overflow-x`/`overflow-y` (longhand) and the other sets `overflow` (shorthand):**
1. **Never assume class order in JSX (`className={\`${a} ${b}\`}`) determines which rule wins** — CSS specificity/source-order is determined by the compiled stylesheet order, not the className string order, and a shorthand property always sets both axes even if only one is "intended."
2. **If a shared/reusable class (e.g. a generic `.card` wrapper) sets `overflow: hidden` for unrelated reasons (rounded corners, clipping a background), and it is ever combined with a scroll-container class, convert the shared class to explicit longhand** (`overflow-x: hidden; overflow-y: hidden;` or whatever the two axes actually need) so a future combination with `overflow-x: auto` doesn't silently collide.
3. **When a horizontal-scroll fix "doesn't work" despite `overflow-x: auto` being present in the CSS**, grep every OTHER class applied to the same element (and any ancestor) for a plain `overflow:` shorthand declaration — this is the first thing to check before assuming the scroll logic itself is broken.
4. **Regression test**: read the compiled/source CSS module and assert the scroll-container class's `overflow-x: auto` (or `scroll`) is not followed, in any class applied to the same elements, by a shorthand `overflow:` declaration that would override it.

### Fixed-Width iframe/Preview Containers Must Not Silently Clip Content (MANDATORY)

> 🔴 **`[Browser Test]` PrintPreviewModal:** A print/PDF preview rendered its content in an `iframe` fixed at 960px wide, but the actual document content was 1041px wide. The iframe had `overflow: clip`, so the rightmost 81px of the document (including table columns) was silently hidden with no scrollbar — the on-screen preview looked complete but was truncated, even though the real print/PDF output was correct.

> 🔴 **Ticket #2537 (recurrence, same root cause with a different fixed dimension):** After a print flow moved from `window.open` (new tab) to a modal, the modal's `max-width: 960px` clipped A4-**landscape** print sheets (297mm ≈ 1123px wide) — the same "container narrower than actual content" bug as above, just triggered by a modal `max-width` instead of an iframe width. Fix required raising the modal `max-width` to fit the widest sheet actually rendered inside it AND adding a scrolling wrapper (`overflow: auto` + `min-width` on the iframe matching the sheet width) as a fallback for any viewport still narrower than that.

**MANDATORY for any iframe/preview container (or the modal/popup that wraps it) that embeds fixed-size or variable-width document content (print preview, PDF preview, embedded reports):**
- Never combine a fixed pixel width — on the `iframe` **or** on any ancestor modal/popup container — with `overflow: clip`/`overflow: hidden` on content whose actual rendered width can exceed it — that combination hides content with no user-visible affordance that anything is missing.
- Either (a) scale the embedded content to fit the container (e.g. CSS `transform: scale()` sized to the container, or a print-stylesheet width matched to the preview frame), or (b) allow horizontal scrolling (`overflow-x: auto` on a wrapper, with `min-width` on the iframe matching the real content width) so the user can reach the clipped portion.
- **When the print content is a standard paper size, size the container to it, don't guess a round number:** A4 portrait ≈ 210mm/794px, A4 landscape ≈ 297mm/1123px (at 96dpi). If a project renders multiple sheet types (e.g. some forms portrait, some landscape) at different widths, size the modal/preview container to the **widest** sheet actually used, not the most common one.
- Verify by measuring the ACTUAL rendered content width against the container's width at the real target viewport — do not assume the two match just because the print/PDF export itself looks correct; the export and the on-screen preview can diverge.

### Print Preview Popups Must Never Auto-Trigger `window.print()` (MANDATORY)

> 🔴 **Ticket #2538:** A print/PDF preview popup called `window.print()` automatically from a `useEffect` (`autoPrint` prop) as soon as the popup opened, so the browser's print dialog appeared the instant the user clicked "PDF 출력" — before they had a chance to review the preview or decide to print. The intended behavior was for `window.print()` to fire ONLY from the explicit `onClick` of an in-popup "인쇄"/"프린트" button.

**MANDATORY for any print/PDF preview popup, modal, or page:**
- Never call `window.print()` (or any equivalent print trigger) from a `useEffect`, `onOpen`, `onMount`, or any handler that runs automatically when the preview is displayed. Opening a preview and printing it are two separate user actions.
- `window.print()` must be wired ONLY to the explicit `onClick` of a visible print/PDF button that the user chooses to click while looking at the preview.
- Do not add an `autoPrint`-style prop/flag to a print-sheet component to control this — it is an invitation for a future caller to pass `true` and reintroduce the bug. If a genuine auto-print use case ever arises, gate it as far away from the default render path as possible and document why.
- Write a regression test asserting `window.print` is NOT called on mount/after a timer elapses, and IS called exactly once after the print button's `onClick` fires.

### Pointer Events on Overlay Elements

> 🔴 **Ticket #886:** Image overlay blocks close button clicks.

Add `pointer-events: none` to `img` inside containers with interactive controls. Add `overflow: hidden` + `flex-shrink-0` to container.

### Wide Table Horizontal Scroll & Mobile Stacked-Card Layout (MANDATORY)

> 🔴 **Ticket #1548:** Multi-column tables (e.g., care plan 第2表) overflow viewport with no scroll control.

Wide tables MUST be wrapped in a `.scrollWrap` scroll container (CSS shown in the mobile-tables block below). Apply to ALL dynamically generated tables and preview areas that may exceed viewport width.

#### Mobile Tables — Stacked-Card Layout Required When Action Cells Are Off-Screen (MANDATORY)

> 🔴 **Tickets #1791, #1793:** Both the `/inquiries` table and care-plan tabs (`居宅サービス計画書(2)`, `週間サービス計画表`, `サービス利用票`, `サービス利用票別表`) overflowed on 388px mobile viewports — table widths ranged from 560px to 1781px inside a ~324–388px container. `overflow-x: auto` was set, but **no visible scrollbar** rendered (mobile browsers hide scrollbars by default unless explicitly themed). The `削除` and `詳細` buttons in the right-most column were completely invisible — the only way to access them was a swipe gesture users couldn't discover. A scrollbar override (Part 2 "Wide Table Horizontal Scroll") alone is NOT sufficient — when interactive cells (delete, detail, edit) live in the overflowed columns, they MUST be reachable without horizontal scrolling.

**MANDATORY whenever a `<table>` is wider than 320–390px on mobile AND any cell contains an interactive control (button / link / form input):**

1. **Switch to a stacked-card layout at `@media (max-width: 768px)`** — render each `<tr>` as a vertical card and label each cell with its column name via `data-label` + `::before`. Do NOT rely on horizontal scroll for tables with action cells.
2. **Override the desktop `min-width` on `<table>`** inside the mobile media query (`min-width: 0`). Forgetting this leaves the table at its desktop width and your block-level `<td>` rules never have room to lay out vertically.
3. **Add `data-label="<columnName>"` to every data `<td>`** in the JSX. The label is rendered visually via `td::before { content: attr(data-label); }`.
4. **Keep the action cell label-less** — the button is self-describing; a label like `data-label="操作"` produces a redundant row above the button.
5. **Keep `overflow-x: auto` + the 8px scrollbar override** on the wrapper for desktop/tablet — mobile-card mode only kicks in below 768px. Print mode (`@media print`) should keep the desktop table for paper-friendly output.
6. **Exception — grid tables where columns have semantic meaning** (e.g., 週間サービス計画表 — 7 days × time slots; calendars). Stacking these destroys the layout. Keep them horizontally scrollable, but ensure the 8px webkit scrollbar is forced visible AND the wrapper has a visible fade/shadow at the right edge so the user knows more content exists.

```css
/* ✅ CORRECT: stacked-card layout on mobile, real table on desktop */
.scrollWrap {
  overflow-x: auto;
  -webkit-overflow-scrolling: touch;
  max-width: 100%;
}
/* Always-visible scrollbar (Webkit) — survives mobile Safari/Chrome default hiding */
.scrollWrap::-webkit-scrollbar { height: 8px; }
.scrollWrap::-webkit-scrollbar-thumb { background: #ccc; border-radius: 4px; }
.scrollWrap::-webkit-scrollbar-track { background: #f0f0f0; }

.itemTable { width: 100%; min-width: 560px; border-collapse: collapse; }

@media (max-width: 768px) {
  /* Release the desktop min-width — required, or block layout has no room */
  .itemTable { min-width: 0; display: block; }
  .itemTable thead { display: none; }                       /* hide column headers */
  .itemTable tbody, .itemTable tr { display: block; }
  .itemTable tr {
    border: 1px solid #e0e0e0;
    border-radius: 8px;
    margin-bottom: 12px;
    padding: 12px;
    background: #fff;
  }
  .itemTable td {
    display: block;
    width: 100%;
    padding: 6px 0;
    border: none;
  }
  /* Inline label per cell, from data-label attribute */
  .itemTable td::before {
    content: attr(data-label);
    display: inline-block;
    min-width: 96px;
    font-weight: 600;
    color: #555;
    margin-right: 8px;
  }
  /* Action cell: no label, button only */
  .itemTable td:last-child::before { content: none; }
  .itemTable td:last-child { padding-top: 10px; text-align: right; }
}

@media print { .scrollWrap { overflow: visible; } .itemTable { display: table; min-width: 0; } }
```

```tsx
// ✅ CORRECT: every data <td> has data-label; action <td> is label-less
<table className={styles.itemTable}>
  <thead><tr><th>氏名</th><th>ステータス</th><th>操作</th></tr></thead>
  <tbody>
    {rows.map(r => (
      <tr key={r.id}>
        <td data-label="氏名">{r.name}</td>
        <td data-label="ステータス">{r.status}</td>
        <td>
          <Link href={`/inquiries/${r.id}`} data-testid={`inquiryDetail-${r.id}`}>詳細</Link>
        </td>
      </tr>
    ))}
  </tbody>
</table>

// ❌ WRONG: no data-label, only overflow-x: auto → 操作 column hidden off-screen
<table style={{ minWidth: 560 }}>
  <tbody>{rows.map(r => (
    <tr key={r.id}><td>{r.name}</td><td>{r.status}</td><td><button>詳細</button></td></tr>
  ))}</tbody>
</table>
```

**Regression test pattern** (`src/test/.../*-mobile-labels.test.tsx`, jsdom):
- For each data column, assert the rendered `<td>` carries the expected `data-label`.
- Assert the action `<td>` (delete / detail / edit) does NOT carry a `data-label` — otherwise a redundant label appears above the button on mobile.
- Read the CSS module file with `fs.readFileSync` and assert: (1) `::-webkit-scrollbar { height: 8px }` exists on `.scrollWrap`, (2) the mobile `@media` block contains `display: block` on `tr` and `display: none` on `thead`, (3) the mobile block contains `content: attr(data-label)` (jsdom does NOT apply CSS modules, so the source string is the authoritative check).

### Desktop Tables With Toggle-able/Optional Columns Must Use Fixed Column Widths, Not `table-layout: auto` (MANDATORY)

> 🔴 **Ticket #2659:** A member table let users show/hide optional columns via a column picker. The table used `table-layout: auto` (browser default) with no explicit column widths, `white-space: nowrap` on every cell, a hardcoded `min-width: 900px`, and `flexWrap: 'wrap'` on the action-buttons cell. Every time a column was toggled on/off, the browser recalculated every column's width from scratch to fit its content, so the ENTIRE table's layout visibly jumped/reflowed, columns changed width even when unrelated to the one just toggled, and the action-buttons cell wrapped unpredictably depending on how much horizontal space remained.

**MANDATORY for any desktop data table with user-toggleable/optional columns:**
1. **Use `table-layout: fixed`** so column widths are determined by the `<colgroup>`/`<col>` declarations (or the first row) instead of being recalculated from content on every re-render — this is what stops the whole-table reflow when a column is toggled.
2. **Declare an explicit width per column via `<colgroup><col style={{ width: ... }} /></colgroup>`**, sized generously enough for typical content, rather than leaving widths to `white-space: nowrap` auto-sizing.
3. **Use `text-overflow: ellipsis` + `overflow: hidden` + `white-space: nowrap` together on data cells** (not `white-space: nowrap` alone) so a fixed-width column truncates gracefully instead of forcing the column wider or breaking layout.
4. **Compute the table's `min-width` dynamically from the currently-visible column count** (sum of visible columns' fixed widths), not a single hardcoded constant sized for the "all columns visible" case — a hardcoded `min-width` either wastes space when columns are hidden or is too narrow when they're all shown.
5. **Action-button cells should use `flexWrap: 'nowrap'`**, not `'wrap'` — a wrapping action cell changes row height unpredictably as available width changes with column toggles; size the cell/buttons to fit on one line instead.

```css
/* ✅ CORRECT */
.membersDataTable { table-layout: fixed; width: 100%; }
```
```tsx
<table className={styles.membersDataTable} style={{ minWidth: visibleColumnWidths.reduce((a, b) => a + b, 0) }}>
  <colgroup>
    {visibleColumns.map(c => <col key={c.key} style={{ width: c.width }} />)}
  </colgroup>
  ...
</table>
```

### Step Indicators (Multi-Step Wizards) — Must Fit One Line on 375px (MANDATORY)

> 🔴 **Ticket #1768:** A 5-step indicator (`方式選択 › 簡単チェック › メモ入力 › 内容確認 › シート`) used the default `flex-wrap: wrap` and on 375px viewport the 5th step (`5シート`) wrapped onto a second line, orphaned below the other four. The container height grew to 69px while the sibling 4-step variant fit at 43px. The regression was introduced by **adding a new step** to a flow that previously had 4 — the developer didn't re-verify mobile layout after the step-count change.

**MANDATORY for stepper / wizard / progress-indicator components:**

1. **Pin `flex-wrap: nowrap` at the mobile breakpoint** — wrapping a step indicator is never the right answer (a "step 5 below step 4" layout looks broken and breaks the left-to-right progress metaphor).
2. **Scale the step label, badge size, gap, and padding down inside `@media (max-width: 480px)`** — the badge (`<b>` number circle) is usually the largest space hog after the gap; shrink it from ~20px to ~16px and drop label font from ~14px to ~11px. Verify on 375px that the longest possible step label still fits.
3. **Re-verify on 375px every time you add or rename a step** — adding a step does NOT scale down the existing CSS. The previous 4-step version may have fit at the default sizes; the 5-step version will not.
4. **Allow horizontal overflow as a last resort only if the steps are dynamic / unbounded** — a known 4–5 step wizard should always fit. For ≥6 steps consider a different pattern (numbered breadcrumb, vertical list on mobile, dropdown picker).

```css
/* ✅ CORRECT: tight, single-line on mobile */
.steps {
  display: flex;
  flex-wrap: nowrap;        /* never wrap a stepper */
  align-items: center;
  gap: 6px;
  padding: 6px 8px;
  font-size: 14px;
}
.st { display: inline-flex; align-items: center; gap: 4px; }
.st b {
  display: inline-flex; align-items: center; justify-content: center;
  width: 20px; height: 20px; border-radius: 50%;
  background: #eee; color: #333; font-weight: 600; font-size: 12px;
}

@media (max-width: 480px) {
  .steps     { gap: 3px; padding: 4px 6px; }
  .st        { font-size: 11px; gap: 2px; }
  .st b      { width: 16px; height: 16px; font-size: 10px; }
  .stSep     { font-size: 10px; }   /* the › separator */
}

/* ❌ WRONG: default flex-wrap wraps step 5 to second line on 375px */
.steps { display: flex; flex-wrap: wrap; gap: 8px; font-size: 14px; }
```

**Regression test pattern** (`fs.readFileSync` of the source — CSS modules aren't applied in jsdom):
- Assert the mobile `@media (max-width: 480px)` block exists and contains `flex-wrap: nowrap` on the steps container.
- Assert the same block reduces `.st` font-size and `.st b` (badge) size from their defaults.
- For HTML files (`public/*.html`), search for the inline style block and assert the same overrides exist.

### This "Fits at 375px" Discipline Applies to ANY Horizontal Row That Later Gains Elements — Not Just Steppers (MANDATORY)

> 🔴 **Ticket #3167:** a header/AppShell top row (brand name + step counter) fit fine at 375px. A later ticket added guest-auth buttons (로그인/회원가입) to the same row without re-checking mobile width — the row overflowed/wrapped on 375px, the same failure mode as the stepper case above (#1768), just in a different component. The row had no `flex-wrap: nowrap` + mobile-shrink treatment because it was never a "stepper", so the discipline above wasn't applied to it.

**The rule above is not stepper-specific — it applies to ANY horizontal flex row of fixed-ish elements that can gain new children over time: headers, `AppShell`/layout top bars, toolbar rows, nav rows with a fixed set of buttons.**

1. **Whenever you ADD a new element to an existing horizontal header/nav/toolbar row** (a button, badge, counter, label), treat it exactly like "adding a step" above: re-verify the row still fits on a 375px viewport, and add/extend a `@media (max-width: 480px)` block that pins `flex-wrap: nowrap` and shrinks gap/padding/font-size/icon-size as needed — do not assume the row "has room" without checking.
2. **If the row is at genuine risk of overflow with the new element(s)** (e.g., adding auth buttons to a header that also carries a title and a counter), prefer: shrinking non-essential elements first (icon-only buttons on mobile, abbreviated labels), then hiding lowest-priority elements behind a menu/overflow icon — never let the browser silently wrap the row.
3. **This applies regardless of whether the component "looks like" a stepper** — the failure mode (default `flex-wrap: wrap` + no mobile shrink rules) is identical for a stepper, a header, or any other horizontal row; judge by "is this a fixed-count horizontal row on a fixed-width viewport", not by the component's name or original purpose.

### Horizontal Sub-Nav: Auto-Scroll Active Item Into View on Mount (MANDATORY)

> 🔴 **Ticket #1759:** A 9-item horizontal sub-page nav with `overflow-x: auto` started at `scrollLeft = 0` on every page load. On a 375px viewport, items 6–9 sat at x ≥ 435px — entirely off-screen. Users on `/chatbot` (item 9) saw an active-state indicator they could not see was active because the active item was 712–808px from the left and the viewport only showed 0–375px.

**MANDATORY for any horizontal scroll container that highlights an "active" item based on the current route:**

- On mount AND on route/pathname change, **calculate the scroll offset that centers the active item** in the viewport and apply it via `scrollLeft` (or `scrollTo`). Do NOT rely on `scrollIntoView()` alone — it can scroll ancestor elements unintentionally.
- Clamp the computed offset to `[0, scrollWidth - clientWidth]` so the container never scrolls past either end (otherwise short navs jump or appear cut off on one side).
- Extract the offset math as a **pure function** (e.g., `computeCenteredScrollLeft(navClientWidth, navScrollWidth, activeOffsetLeft, activeOffsetWidth)`) so it is testable without a DOM.
- Apply the same logic to plain HTML versions of the nav (e.g., `public/*.html`) via a small inline script before `</body>` — sister React and HTML implementations of the same nav must both auto-scroll, or one will regress.

```tsx
// ✅ CORRECT: React component — centers active item on mount and pathname change
'use client';
import { useEffect, useRef } from 'react';
import { usePathname } from 'next/navigation';

export function computeCenteredScrollLeft(
  navClientWidth: number,
  navScrollWidth: number,
  activeOffsetLeft: number,
  activeOffsetWidth: number,
): number {
  const target = activeOffsetLeft + activeOffsetWidth / 2 - navClientWidth / 2;
  const max = Math.max(0, navScrollWidth - navClientWidth);
  return Math.max(0, Math.min(target, max));
}

export function SubPageNav({ items }: { items: NavItem[] }) {
  const navRef = useRef<HTMLDivElement>(null);
  const pathname = usePathname();

  useEffect(() => {
    const nav = navRef.current;
    if (!nav) return;
    const active = nav.querySelector<HTMLElement>('[data-active="true"]');
    if (!active) return;
    nav.scrollLeft = computeCenteredScrollLeft(
      nav.clientWidth, nav.scrollWidth, active.offsetLeft, active.offsetWidth,
    );
  }, [pathname]);

  return <div ref={navRef} data-testid="subPageNav" style={{ overflowX: 'auto' }}>...</div>;
}
```

```html
<!-- ✅ CORRECT: parallel HTML nav (public/*.html) — inline script before </body> -->
<script>
(function(){
  var nav = document.querySelector('[data-testid="subPageNav"]');
  if (!nav) return;
  var active = nav.querySelector('.subnav-link.current');
  if (!active) return;
  var target = active.offsetLeft + active.offsetWidth / 2 - nav.clientWidth / 2;
  var max = Math.max(0, nav.scrollWidth - nav.clientWidth);
  nav.scrollLeft = Math.max(0, Math.min(target, max));
})();
</script>
```

**Tests must cover:**
- The pure function: right-edge clamp, left-edge clamp, content fits in viewport (returns 0), negative-value guard.
- The component: assert `scrollLeft` setter is called on mount (spy on the prototype setter).
- HTML siblings: assert every `public/*.html` file with the sub-nav contains the inline scroll script (`it.each` over the file list).

### Icon Font Containers

> 🔴 **Tickets #926-930:** Material Icons text overflows before font loads.

Constrain BOTH container AND inner element: `overflow-hidden` + `flex-shrink-0` on container, `w-full h-full flex items-center justify-center` on inner icon element.

### HTML `hidden` Attribute + CSS `display` Specificity Trap (MANDATORY)

> 🔴 **Ticket #1777:** Tab panels used the HTML `hidden` attribute to hide inactive tabs (`<div role="tabpanel" hidden>`), relying on the user-agent stylesheet's `[hidden] { display: none }`. The component's CSS module added `.tabPanel { display: flex }` — and because **class selectors (0,1,0) and attribute selectors (0,1,0) have identical specificity**, the author's `.tabPanel` rule won by source order. Every tab panel rendered simultaneously, the form became 5× tall, the user scrolled to the bottom to click "次へ →", and `scrollIntoView` then landed near NO.4/NO.5 instead of NO.2. The visible bug looked like a scroll offset miscalculation; the actual cause was the `hidden` attribute being silently overridden.

**MANDATORY whenever a component relies on the HTML `hidden` attribute (`role="tabpanel"` / accordions / collapsible sections) AND that same element has a `display: <anything>` rule:**

- **Always add an explicit `.<class>[hidden] { display: none }` override** in the CSS module — never rely on the UA stylesheet alone. The override has the same specificity as the `.<class>` rule but wins by being more specific in *intent* and by being written *after*. (Even simpler: write it AFTER the `.<class>` rule in source order to be sure.)
- If you use `display: flex|grid|block|inline-block` on a class that may also carry `hidden`, the `[hidden]` rule MUST appear or visible/invisible state diverges from accessibility state.
- This also applies to inline `style={{ display: 'flex' }}` — inline styles **always** override `[hidden]` (specificity 1,0,0,0 vs 0,1,0). Either drop the inline `display` and toggle via class, or stop using `hidden` and toggle visibility via a class/`aria-hidden` combo.

```css
/* ✅ CORRECT: explicit override keeps `hidden` working */
.tabPanel { display: flex; flex-direction: column; gap: 12px; }
.tabPanel[hidden] { display: none; }   /* ← MANDATORY when .tabPanel uses display: */

/* ❌ WRONG: relies on UA stylesheet that .tabPanel beats */
.tabPanel { display: flex; }
/* <div className="tabPanel" hidden> → still rendered as display: flex */
```

```tsx
// ✅ CORRECT: HTML `hidden` toggled by React; CSS keeps it honest
<div role="tabpanel" hidden={active !== 'NO.2'} className={styles.tabPanel}>...</div>
```

**Regression test pattern** (jsdom does NOT apply CSS module rules — so test the SOURCE):
- `fs.readFileSync` the `.module.css` file and assert it contains a rule matching `\.tabPanel\[hidden\]\s*\{\s*display:\s*none` (use a regex; the rule must exist).
- AND in jsdom: after clicking a different tab, query the previously-active panel and assert `el.hasAttribute('hidden') === true` (the React state side of the contract).
- Both halves are required — testing only the React side passes while the CSS bug ships; testing only the CSS side passes while the React state is wrong.

### `:hover`/`:focus` Pseudo-Class vs `.active`-Style Class Specificity Trap (MANDATORY)

> 🔴 **Ticket #2651:** A nav item used `.navItem.active { background: var(--accent); }` to highlight the current page, and `.navItem:hover { background: var(--hover-bg); }` for the hover state. **A pseudo-class selector `:hover` (specificity 0,2,0 for `.navItem:hover`) is MORE specific than a two-class selector is NOT always true** — but here `.navItem.active` and `.navItem:hover` are BOTH (0,2,0), so they tie, and the one written LATER in source order wins regardless of which state is semantically "more important". Because `:hover` was declared after `.active` in the stylesheet, hovering the currently-active nav item made it flash back to the hover color, hiding the active indicator for as long as the mouse stayed over it.

**MANDATORY whenever a component has both a persistent state class (`.active`/`.selected`/`.current`) and an interaction pseudo-class (`:hover`/`:focus`/`:focus-visible`) on the same element:**

- **Compute specificity, don't assume — count `(classes+attrs, pseudo-classes, elements)` for each competing selector.** `.navItem.active` = two classes = (0,2,0). `.navItem:hover` = one class + one pseudo-class = (0,2,0). Equal specificity means **source order decides**, not which rule "seems" more important.
- **Guard the hover/focus rule with `:not(.active)`** so it never overrides the persistent state: `.navItem:hover:not(.active) { ... }`. This is the most robust fix — it works regardless of source order and survives future reordering by someone who doesn't re-derive the specificity math.
- Alternative: place the persistent-state rule (`.active`) AFTER the interaction rule (`:hover`/`:focus`) in source order, so it wins the tie — but this is fragile (a later refactor that reorders rules silently reintroduces the bug); prefer the `:not()` guard.
- This applies to any pair of same-specificity selectors on one element where one represents a **persistent** state and the other a **transient** interaction — e.g. `.selected` vs `:hover`, `.disabled` vs `:focus`. The persistent state should always be able to win.

```css
/* ❌ WRONG: equal specificity (0,2,0) each — :hover wins on active items because it's written later */
.navItem.active { background: var(--accent); }
.navItem:hover { background: var(--hover-bg); }

/* ✅ CORRECT: :not(.active) guard makes the persistent state un-overridable regardless of order */
.navItem.active { background: var(--accent); }
.navItem:hover:not(.active) { background: var(--hover-bg); }
```

### Collapsible/Read-Only Panel Pattern Must Be Applied to EVERY View That Renders the Same Section (MANDATORY)

> 🔴 **Ticket #2467:** The assessment **edit** view wraps '利用者情報' (name/DOB/address/etc.) in a collapsible panel (`▶ 利用者情報 (読み取り専用)`, collapsed by default). The assessment **detail/read-only** view renders the exact same field set as a plain `<h3>` heading with everything always expanded — no toggle at all. Both views show the identical data block, but only one got the collapsible treatment; the other was built from scratch instead of reusing or mirroring the pattern.

**MANDATORY when a ticket adds a collapsible/accordion/expand-toggle treatment to a UI block:**

1. **Identify every other view that renders the same logical section** (edit vs. detail/read-only vs. print/summary) before considering the ticket done. Grep for the section's heading text or field list across the page's other view components — if the same fields appear elsewhere, the same interaction pattern must too, unless the ticket explicitly scopes it to one view only.
2. **Extract the collapsible shell into a shared component** (e.g. `CollapsiblePanel`/`CollapsibleSection`) that both the edit and detail views import, rather than reimplementing the toggle/arrow/collapsed-by-default logic per view. This makes divergence structurally impossible instead of relying on someone remembering to copy it next time.
3. **A plain heading (`<h3>`) rendering the same fields as a sibling view's collapsible panel is a strong bug smell** — if the detail view predates the collapsible pattern, treat "make it collapsible too" as implied scope, not an out-of-scope enhancement.

**Regression test** — for a section known to be collapsible in one view, assert the sibling view's equivalent block also renders a toggle control and starts in the same collapsed/expanded state (or document in the test why it intentionally differs).

### A New Sub-Group Heading or Section Added in One View Must Be Mirrored in Every Sibling View (MANDATORY)

> 🔴 **Ticket #2540:** An earlier ticket (#2490/#2539) added a `加算手続` section to the assessment **edit** view with its own `<h3 className={sectionHeading}>加算手続</h3>`. The **detail/read-only** view already rendered the same underlying fields (認知症/独居), but nobody added the matching heading there — the fields just appeared, unlabeled, folded into the tail of the previous section's `DefList`. The heading existed in one view and was silently absent from the other.

> 🔴 **Ticket #2542 (①):** A single flat `IADL_ITEMS` array (11 items = 8 IADL items + 3 vision/hearing/communication items) rendered with no sub-grouping in either view. The reference spec (정본) groups them under two visual headings, `IADL` and `コミュニケーション、視・聴力`. Both the edit view AND the detail view were missing both headings — the fields were correct, but nothing signaled where one logical group ended and the next began.

**MANDATORY whenever a ticket adds, or a reference-spec diff requires, a section/sub-group heading over an existing field or field-group:**
1. **Add the heading to BOTH the edit view and the detail/read-only view in the same ticket**, even if the ticket text or the reported bug only names one view — a form field almost always has a sibling render path (edit + detail, or edit + print/summary), and a heading added to only one is a half-fix that reintroduces the same kind of discrepancy the next Browser Test/정본 pass will re-flag.
2. **Before finishing, grep the field names or the surrounding array/section in every other component that renders the same data** (detail view, print view, summary card) and confirm a matching heading (or equivalent grouping cue) exists there too.
3. **When a flat array actually represents two or more spec-defined groups** (e.g. `IADL_ITEMS` covering both IADL items and vision/hearing/communication items), prefer splitting it into per-group arrays (or adding a group-key field) over inserting a heading via positional/index math — this keeps the grouping and the heading text co-located and makes future field insertions/removals safe. Do not duplicate the underlying option/value definitions when splitting; only the grouping changes.
4. **Reuse the existing heading style/pattern already used for sibling sections** (e.g. the `sectionHeading` CSS class in edit view, the `readOnlyTitle` pattern in detail view) instead of inventing a new heading treatment.

**Regression test** — for any newly-added or newly-grouped heading, assert its exact text renders in BOTH the edit view and the detail view's DOM output.

### A Page Redesign Must Not Drop or Reimplement a Shared Layout Component (MANDATORY — Tickets #2549, #2550)

> 🔴 **Ticket #2549:** A redesign of `/couple` replaced the shared `<BottomNav />` (5 tabs: 홈/일정/항목등록/커플/로그아웃) with a hardcoded inline `<nav>` containing only 2 items (홈, 커플). The page still had *a* nav bar, so visually nothing looked obviously broken — but 3 of 5 tabs (일정, 항목등록, 로그아웃) silently disappeared for that one page.

> 🔴 **Ticket #2550 (same redesign, different failure mode):** Four other pages touched by the same redesign (`budget-items/new`, `budget-items/[id]`, `budget-items/[id]/edit`, `payments/new`) dropped `<BottomNav />` entirely — no nav element at all, only the page footer remained. `document.querySelector('nav')` returned `null` on all four.

Both bugs share one root cause: a redesign ticket rewrote page layout markup and either (a) reimplemented navigation inline instead of importing the shared component, or (b) omitted the shared component altogether while rebuilding the rest of the page.

**MANDATORY whenever a ticket redesigns, restyles, or rewrites the markup/layout of an existing authenticated page:**
1. **Before starting, grep the page's CURRENT source for every shared/global component it imports** (`BottomNav`, `AppShell`, `Header`, `AppFooter`, etc.) and treat that import list as a checklist the redesigned version must still satisfy — a redesign changes presentation, not which shared components are present.
2. **Never hand-roll a substitute for a shared component** (e.g. a page-local `<nav>` with a subset of items) even if only 1-2 items are relevant to that page's context. If the shared component's item set is wrong for this page, that is a separate, explicit scope decision to raise — not something to silently work around by duplicating markup.
3. **After the redesign, diff the rendered DOM's component list against the pre-redesign list** — every shared component that was present before must still be present (import + render), by name, not by "some nav-like element exists."
4. **When a redesign spans multiple pages/files in one ticket, check ALL of them individually** — Ticket #2550 shows the same omission recurring across 4 separate files in a single change; fixing it in one page does not imply the others were checked.

**Regression test (MANDATORY for every page that renders `<BottomNav />` or another shared layout component):** assert the component's test id/role renders in the page's DOM output (e.g. `expect(screen.getByTestId('bottom-nav')).toBeInTheDocument()`), not just that "a nav-like element" exists — a hand-rolled substitute nav would satisfy a loose `querySelector('nav')` assertion while still failing this bug's actual symptom.

### A `new`/`edit` Page Pair Must Match on EVERY Convention, Not Just Fields (MANDATORY — Tickets #2583–#2588)

> 🔴 **Tickets #2583–#2588 (same spec pair, `budget-items/new` ↔ `budget-items/[id]/edit`, all "동일한 폼 레이아웃 재사용"):** a single diff rewrote both pages and left them diverging in FOUR independent ways simultaneously: (1) testid naming style — kebab-case vs camelCase (#2586, and #2583/#2585 individually renamed testids that drifted from the sibling); (2) required-field labels — `/new` showed `*` indicators, the rewritten `/edit` omitted them entirely (#2587); (3) validation error UX — `/new` used a single top-of-form banner, `/edit` used per-field inline errors below each input (#2588); (4) field widget choice — the bearer field was a 3-button segment on `/new` but a `<select>` dropdown on `/edit` (#2584). None of these were "missing a field" — every field was present on both pages; only the *presentation convention* diverged. #2588 additionally recurred twice after being marked fixed ("재발 2/3"), meaning a later unrelated ticket touching one page re-introduced the divergence.

**MANDATORY whenever a ticket description or spec states two pages "동일한 폼 레이아웃 재사용" / share a form layout (most commonly a `new`/`edit`, or create/update, pair) and the diff rewrites or substantially touches ONE of them:**

1. **Treat the untouched sibling as the source of truth for every convention, not just field presence**: testid naming style (see the data-testid section above), required-field `*` indicator markup/CSS class, validation error display pattern (banner vs. inline, timing, copy), and the exact widget type used for each field (buttons vs. dropdown vs. radio group). Open the sibling file side-by-side before writing the rewritten page.
2. **A field being present in both views is not sufficient** — the shared-layout spec requirement means pixel/structure-level parity, including which HTML element renders the field (a `<select>` is not interchangeable with a button-segment even if both ultimately set the same state value).
3. **When a later ticket touches only ONE page of an already-matched pair** (e.g. a bug fix scoped to `/edit`), verify the change doesn't reintroduce a convention mismatch with `/new` — this is exactly how #2588 recurred twice after being fixed once.
4. **Grep for other `new`/`edit` (or create/update) pairs in the same project** sharing the same "재사용" spec language before considering a fix complete — a convention bug found on one pair may exist on siblings too.

**Regression test (MANDATORY for each of the four convention types above, on both pages of the pair):** assert testid values follow the identical naming style; assert required-field labels render the same `*` indicator markup; assert validation errors render in the same location/element type; assert the same widget component (not just the same resulting state value) is used for each shared field.

### Tab Click Scroll Behavior

> **Tab/Sub-tab Scroll Rule (Ticket #1951):** Do NOT call `scrollIntoView()` on tab clicks — auto-scrolling the tab bar hides it behind sticky headers.

### Flex-Column Parent Must Use `align-items: stretch` for Full-Width Children (MANDATORY)

> 🔴 **Recurring Bug (`[Browser Test]` dropzone alignment):** `.imageUploadRow { display:flex; flex-direction:column; align-items:flex-start; }` was used for a section meant to be full-width (an image upload dropzone). `align-items: flex-start` on a column parent makes the CROSS axis (width) shrink every child to its own content size instead of filling the container. The dropzone rendered at ~40% of the container width (sized to its hint text), leaving the rest of the white box blank.

**MANDATORY**: on a `flex-direction: column` container whose children (dropzones, buttons, full-width rows) must span the container, either omit `align-items` (default is `stretch`) or set it explicitly to `stretch`. Only use `align-items: flex-start` on a column parent when a child is deliberately meant to be narrower than the container — never as a copy-pasted default from a row layout.

```css
/* ❌ WRONG: child shrinks to its own content width, leaving dead space */
.imageUploadRow { display: flex; flex-direction: column; align-items: flex-start; gap: 8px; }

/* ✅ CORRECT: child stretches to fill the column's width */
.imageUploadRow { display: flex; flex-direction: column; align-items: stretch; gap: 8px; }
```

**Verify**: after building any column-flex section, confirm each child's rendered width equals the parent's content-box width (not just its own content width) unless it is intentionally narrower.

### All Fields Sharing a Wrapped Flex Row Must Use the Same Width/Flex Rule (MANDATORY)

> 🔴 **Recurring Bug (`[Browser Test]` family-member card):** A `flex-wrap: wrap` row of form fields (氏名/続柄/年齢/健康状態) had the first three sized via a shared class (~249px each), but the newly-added fourth field kept a bespoke class with no `flex`/`width` rule, so it computed to the full 782px container width and wrapped onto its own row instead of sitting inline with its siblings.

> 🔴 **Ticket #2507 (recurrence — `MedicalVisitsSection`):** A 5-field card (病院名・医師名・診療科・電話番号・受診状況) plus a 削除 button wrapped onto two rows. Root cause was the same shape as above but inverted: only the LAST field (`visit_frequency` / 受診状況) used a different, wider shared class (`colHealth`, sized for a 4-column layout elsewhere in the file) instead of the `flex-basis`/`min-width` class the other 4 columns used — its outsized min-width alone exceeded the container's remaining space, pushing itself and the adjacent 削除 button to a second line. The sibling `CaregiversSection` (same card pattern) laid out correctly because all of its fields shared one class. **Lesson beyond "give every field a width class": when a field is reused from a DIFFERENT layout elsewhere in the file (e.g. a class originally sized for a 4-column section), verify its `flex-basis`/`min-width` is still compatible with the NEW row's column count and container width — copying an existing class name is not the same as copying a class with matching sizing intent.**

**MANDATORY**: every field meant to sit on the same row inside a `flex-wrap: wrap` container must use the identical `flex-basis`/`width` rule — normally via one shared class (e.g. `.fieldCol`). When adding a new field next to existing ones, reuse the siblings' class; never give it a new class that omits the width constraint. If you reuse an existing class from elsewhere in the file rather than a brand-new one, confirm it was sized for the SAME number of columns/row width as the row you're adding it to — do not assume a shared class name implies shared sizing intent across different sections.

```css
/* ❌ WRONG: 4th field has no width rule → defaults to auto → full row width → wraps */
.fieldCol { flex: 1 1 200px; min-width: 160px; }
.healthField { /* missing flex/width */ }

/* ✅ CORRECT: all fields on the row share one sizing rule */
.fieldCol { flex: 1 1 200px; min-width: 160px; }
/* apply styles.fieldCol to 氏名, 続柄, 年齢, AND 健康状態 */
```

**Verify**: at the target viewport, all fields intended for one row report roughly equal (or proportionally flex-sized) rendered widths — a field reporting the FULL row width while its siblings are ~1/N wide is missing the shared sizing class.

### A Fixed-Count Filter/Toolbar Row That Must Stay on One Line Needs `flex-wrap: nowrap`, Not Just Consistent Field Widths (MANDATORY)

> 🔴 **Ticket #2675:** `FacilitySearchModal`'s filter row (3 labels + 3 selects, 6 elements) used `flex-wrap: wrap` with a non-shrinkable `flex: 1 1 180px` on one of the selects. At the modal's actual width (560-640px), the 6 elements could not all fit on one row, so the last select wrapped onto its own full-width second row — even though every field DID share a consistent width rule (this is a different failure mode from the "missing shared class" bug above).

**MANDATORY when a spec/design requires a fixed, known number of filter/toolbar elements to stay on ONE horizontal row at the target (desktop) viewport:**
1. **Do not rely on `flex-wrap: wrap` + generous per-field widths to "usually" fit — compute whether the sum of the elements' minimum widths can actually fit the container's width at the target viewport.** If it can't, `wrap` will silently push the overflow element(s) to a new row regardless of how consistent the sizing rule is.
2. **Set `flex-wrap: nowrap` on the row when the element count is fixed and must never wrap at desktop widths**, and reduce non-essential `flex-basis`/`min-width` on the widest elements (e.g. a `<select>`) rather than leaving them sized for a roomier layout.
3. **Give labels `flex-shrink: 0` and `white-space: nowrap`** so a shrinking row compresses the input controls, not the label text into multiple lines.
4. **Preserve the mobile/narrow-viewport behavior separately** — re-enable `flex-wrap: wrap` inside the mobile media query if the design intentionally stacks the filters at small widths; `nowrap` is a desktop-viewport requirement, not universal.
5. **Regression test**: at the target (desktop) viewport width, assert all N filter elements report the same `offsetTop` (i.e., render on one row) rather than checking widths alone.

### Visible Border Contrast for "Boxed Section" Separators (MANDATORY)

> 🔴 **Recurring Bug (`[Browser Test]` bordered box):** A section was wrapped in `border: 1px solid rgb(236,240,236)` to separate it from siblings, but the surrounding form background was `rgb(241,245,241)` — only a 5-per-channel difference, invisible at normal viewing distance. The border existed in the DOM/CSS but was not perceptible, so the "독립된 테두리 박스" requirement was technically coded but visually unmet.

**MANDATORY**: when a spec asks for a bordered/boxed section that must be visually distinct from its surroundings, the border color must differ from the ACTUAL computed background it sits on by a clearly perceptible margin (not an assumed white). Prefer:
- A border color at least ~30 RGB units per channel darker (or lighter) than that background, OR
- A distinct background color for the boxed section itself (e.g. white box on a tinted page background) rather than relying on a subtle border alone.

Always check the element's real computed background before picking a border color — copying a border token used elsewhere in the app does not guarantee contrast against a different local background.

### Native `<input type="date">` Picker Icon Needs Reserved Gap Before an Adjacent Label (MANDATORY)

> 🔴 **Recurring Bug (`[Browser Test]` date picker label overlap):** A flex row placed `<input type="date">` directly before a following label (アセスメント日 input → アセスメント理由 label) using only the row's normal `gap`. The browser's native calendar-icon affordance occupies extra width inside the date input's visual box; at the actual rendered size the icon overlapped the next label by ~25px, clipping its first character.

**MANDATORY**: when `<input type="date">` sits directly before another label/field in a flex row, give the date input its own wrapper with extra right margin/padding, or increase that specific row's `gap` beyond the default, or pair the date input with its own label as one flex item so no sibling sits directly against the icon. Verify with the ACTUAL native date input rendered at the target viewport (icon width varies by browser) — a mockup/static screenshot without a real `<input type="date">` will miss this.

### Large Refactor Field/Section Audit — Never Regress Unmentioned Siblings (MANDATORY)

> 🔴 **Recurring Bug (`[Browser Test]` missing upload field after refactor):** A ~171-line rewrite of a form component, intended only to fix alignment on ONE image upload row, silently dropped a second, unrelated image upload row (住宅平面図) that existed before the refactor. The ticket only reported a bug on one named field; the rewrite regressed a sibling field nobody asked to touch.

**MANDATORY**: before committing a refactor that rewrites a large contiguous block of an existing component (roughly 50+ changed lines in one file), diff the set of rendered fields/rows/sections between the ORIGINAL and NEW file (grep for `<label>`, `data-testid`, section headings, upload/input blocks) and confirm every pre-existing field is still present — including ones not mentioned in the ticket. A layout/alignment fix must never reduce the set of rendered fields.
- If a ticket names ONE field/section, scope the diff to the minimum block needed rather than rewriting the whole surrounding form; if a wider rewrite is unavoidable, explicitly re-verify every sibling field still renders afterward.
- **The audit scope is not just rendered JSX fields — it also covers derived STATE variables and any CSS class conditioned on them** (Tickets #3078, #3079): a rewrite dropped a `useMemo`/`useState`-derived boolean (e.g. `isOverdue`, `hasUnsavedChanges`) that an unrelated-looking child element's `className` depended on (`className={isOverdue ? styles.overdue : styles.normal}`) — the JSX structure and every `<label>`/testid were untouched, so a field-presence diff found nothing, but the conditional styling silently stopped working because the state it read no longer existed or was never recomputed after the rewrite. When diffing ORIGINAL vs NEW, also diff the set of derived state variables (`useState`/`useMemo`/`useCallback` results feeding into a class name, a conditional style, or a conditional render) — not only the elements that read them directly.

### "정본(Golden Reference Spec) 괴리" Tickets Require a Field-by-Field Diff, Not Just "Does the Feature Exist" (MANDATORY)

> 🔴 **Tickets #2508, #2509, #2511:** A series of tickets fixed discrepancies between an assessment form's implementation and its written 정본 (authoritative reference spec) — a field that existed in code but was absent from the spec (`medical_visit_memo` / 受診状況メモ, #2508), an option value that should have been removed for one tab but not others (「該当なし」 removed from NO.3-only option constants, #2509), and a section that existed but sat in the wrong position relative to its neighbors (「特別な状況」 needed to move adjacent to 「具体的な状況」 per the spec's field order, #2511). None of these were "feature missing" bugs — the feature existed and mostly worked; the divergence was in exact field presence, exact option lists, and exact ordering relative to the reference document.

**MANDATORY when a ticket cites a 정본/reference spec discrepancy ("정본과 다름", "정본 괴리", "spec 대비"):**
1. **Treat the cited reference document as authoritative over the current implementation** — do not assume the existing code is "close enough." Read the specific section of the spec the ticket names and diff it field-by-field against the current UI: field presence/absence, the exact option/choice list (not just "similar" options), field ordering relative to named neighboring fields, and whether an affordance (e.g. a memo/note input) exists at all.
2. **A partial or "generally matching" implementation is not compliant.** If the spec says a field should be removed from ONE specific tab/section, verify the change is scoped there and does not also affect option constants shared with other tabs (#2509's `該当なし` removal was scoped to NO.3-only constants specifically to avoid touching NO.4/NO.5, which reuse the same shared option list shape).
3. **Ordering changes must be verified in BOTH the edit form and the detail view** — a field/section moved in one but not the other reintroduces the exact divergence the ticket was filed to close (see the next section).
4. **When the ticket lists explicit scope-out items** ("다른 탭은 변경하지 않음", "선택지 명칭은 변경 금지"), grep for any shared constant/component the change touches and confirm it is NOT also used by an out-of-scope tab before editing it — reference-spec tickets are usually narrowly scoped on purpose, and a shared constant edited carelessly silently regresses siblings that were explicitly told to stay untouched.
5. **A field currently sharing an option constant with sibling fields is not automatically correct — verify each field's exact labels against the spec independently.** (Ticket #2542 ④: `衛生状態`/hygiene status shared `GOOD_BAD_OPTS` (`良好`/`不良`) with NO.3's `栄養状態`/`口腔状態`, but the reference spec actually labels hygiene status `良`/`不良` — a different string. The fix was to split off a new single-purpose constant (`HYGIENE_OPTS`) for the diverging field while leaving `GOOD_BAD_OPTS` and its other consumers untouched.) When the spec shows two fields' option lists have even one differing label despite looking like "the same good/bad choice," split them into separate constants — each still defined exactly once and referenced by both that field's edit and detail views — rather than forcing continued sharing or hand-editing the shared constant (which would silently relabel every other field still using it).

### An Existing UI Interaction Pattern (memo-button toggle, toggle-deselect, etc.) Must Be Applied Uniformly to Every Sibling Field of the Same Kind (MANDATORY)

> 🔴 **Ticket #2510:** A toggle-deselect behavior (`allowDeselect` — reclicking a selected tag-radio returns it to unselected) already existed on some tag-radio groups (NO.2) but was missing on functionally identical tag-radio groups elsewhere (NO.3's meal-type field, NO.5's tag items) — an inconsistency invisible until a user tried the same gesture on a "similar-looking" field and found it behaved differently. **Tickets #2508/#2509 show the same shape for the "memo" affordance**: some fields already used a "메모 버튼을 누르면 textarea가 열리는" pattern, while newly-added or older fields on the same screen still used an always-visible textarea — a visibly inconsistent affordance for what the user perceives as "the same kind of field."

**MANDATORY when a ticket asks you to extend an existing interaction pattern (toggle-deselect, memo-button-reveal, collapsible-panel, etc.) to "all" or "the rest of" a category of fields:**
1. **First grep for every existing usage of the pattern** (e.g. `allowDeselect`, the shared memo-button component/prop) to learn the established API/prop shape, then grep for every field of the same widget type (tag-radio group, memo textarea) that does NOT yet use it — the ticket's job is to close that gap, not just add the pattern to the one field explicitly named.
2. **Apply the exact same prop/wiring used by the working examples** — do not invent a parallel implementation. A second, slightly different toggle-deselect or memo-reveal implementation living alongside the original is itself a future consistency bug.
3. **Respect explicit exclusions named in the ticket** (e.g. "用具の使用 체크박스(다중 선택)는 대상 외") — a category-wide pattern extension is not license to touch every widget that superficially resembles the target; multi-select checkboxes are a different interaction than single-select tag-radios even when visually similar.
4. **Verify in both edit and detail views** where the pattern affects both (a memo button's saved value must still render in the detail view; a deselected/null value must persist through save-and-reload).

### Every Modal Must Provide an Explicit Dismiss Path — Close Button, Escape Key, and (Unless Deliberately Guarded) Overlay Click (MANDATORY)

> 🔴 **Ticket #2744:** a modal had no visible close (×) button, no `onKeyDown` handling for `Escape`, and its overlay `<div>` had a click handler that only stopped propagation (to prevent accidental close-on-inner-click) without ever being wired to an outer overlay-click-to-close handler. Once opened, there was **no way to leave the modal** except browser back/refresh, which on some flows also discarded in-progress input the user had already entered elsewhere on the page.

**MANDATORY for every modal/dialog/overlay component, distinct from the sibling-modal dismiss-GUARD section below (that section is about modals that SHOULD block accidental dismissal but don't — this one is about modals with NO dismissal mechanism at all):**
1. Every modal MUST have at least one always-visible, always-functional way to close it — typically an explicit "×"/"닫기"/"취소" button rendered inside the modal itself. Do not rely solely on Escape or overlay-click, since those are undiscoverable to a user who doesn't know to try them.
2. Add an `Escape` keydown handler that closes the modal, UNLESS the modal is intentionally guarding against accidental dismissal (e.g. mid-submission, unsaved-changes confirmation already required) — and even then, provide an explicit in-modal Cancel/Close button as the discoverable escape hatch.
3. Overlay-click-to-close is optional (some flows deliberately disable it — see the dismiss-guard section below), but if the overlay element has a click handler at all, verify it actually triggers the close callback in the non-guarded case rather than being a no-op left over from copy-pasted boilerplate.
4. A modal opened via any code path must be reachable back out via a **keyboard-only** path (Tab to the close button + Enter, or Escape) — this is also an accessibility requirement (Part 8), not just a UX one.

### A Modal/Dialog Acting on One of Several Similar Entities Must Display That Entity's Identity (MANDATORY)

> 🔴 **Ticket #2731:** a facility used a shared modal component to edit/confirm actions across multiple patients on the same ward. The modal showed the action's form fields but never rendered the patient's name or room number anywhere in the modal — a nurse working through a list of patients in sequence had no way to visually confirm, at the moment of submission, which patient the open modal was actually acting on. This is a patient-safety risk: the correct data could still be silently submitted for the wrong patient if the modal was triggered from a stale row reference or a fast double-click on an adjacent row.

**MANDATORY for any modal/dialog that acts on one specific record out of a list of visually similar records (patients, residents, orders, line items):**
1. The modal's header or a clearly visible line near the top MUST display the identifying fields for the entity it is acting on (name + a secondary disambiguator such as room number, ID, or date — whichever the surrounding list uses to distinguish rows).
2. Do not assume the triggering row's context is "obviously" carried over — render the identity from the same data the modal actually operates on (the prop/state passed in), not from an assumption about which row was last clicked, so a stale reference is visibly wrong instead of silently wrong.
3. This applies especially to destructive or safety-critical actions (delete, medication/care record entry, status change) where acting on the wrong entity has real-world consequences beyond a UI inconvenience.

### A Modal Dismiss-Guard (No-Close-on-ESC/Overlay-Click) Named for Multiple Sibling Modals Must Be Verified in EACH Modal's Own Source File (MANDATORY)

> 🔴 **Ticket #2694:** A `[Browser Test]` ticket reported `EditCareManagerModal` closing on ESC key and overlay click when it should be guarded (unsaved-changes protection). The actual offending file was a DIFFERENT, similarly-named sibling — `AddCareManagerModal.tsx` — which had a `document`-level `keydown` listener calling `onClose()` on `Escape` (lines 71-77) and a backdrop `onClick={onClose}` (line 218). `EditCareManagerModal.tsx` was already correct (matching `FacilitySearchModal.tsx`'s guard-by-absence pattern). Fixing the modal named in the ticket title would have been a no-op; the bug was in its sibling.

**MANDATORY when a ticket names one modal as missing/violating a dismiss guard (or any other cross-modal-consistency behavior) and there are multiple similarly-named sibling modals (Add/Edit, Create/Update, etc.) for the same entity:**
1. **Do not assume the ticket's named file is the offending one.** Open and check EVERY sibling modal's actual source individually — grep each for a `document`-level `keydown`/`Escape` listener and any backdrop/overlay `onClick={onClose}` (or equivalent close-trigger prop passed to the overlay element).
2. **The guard pattern in this codebase is "handler absence," not an explicit flag** — a guarded modal simply has NO escape-key listener and NO overlay-click-to-close handler wired up. Compare each modal against a known-correct sibling (e.g. `FacilitySearchModal.tsx`) at the handler level, not by title/prop name.
3. **Fix every sibling found to violate the pattern**, not just the one named in the ticket — if the Add/Create variant is wrong, check the Edit/Update variant too, and vice versa.
4. **Regression test**: for each modal component touched, assert `onClose`/close-callback is NOT called when simulating `Escape` keydown or a click on the overlay/backdrop element.

### A Bug Fix Applied to One Component Must Be Checked Against Every Structurally-Identical Sibling Component (MANDATORY)

> 🔴 **Ticket #3083:** A bug was fixed in one component by patching its local implementation. A second, structurally-identical component elsewhere in the codebase — same props shape, same rendering logic, copy-pasted from (or the origin of) the first — had the exact same bug and was not touched, because the fix was scoped to only the file named in the ticket. Browser Test found the same failure again days later in the sibling file.

This generalizes beyond modals (see the dismiss-guard section above) and beyond "same entity" naming pairs (Add/Edit, new/edit) — it applies to ANY two components that share structure, regardless of naming convention or domain:

1. **Before closing a bug-fix ticket, grep the codebase for other components with the same shape**: similar prop signatures, similar state/effect structure, or visibly copy-pasted logic (duplicated function names, identical JSX patterns, identical helper usage). Do not rely on filename similarity alone — structurally-identical components are sometimes named nothing alike.
2. **Open each candidate sibling and check it against the exact same failure condition** that was just fixed, not just "does it look similar" — confirm whether the bug is actually present before deciding to touch it.
3. **Fix every sibling found to have the same bug in the same ticket**, rather than waiting for Browser Test or a user report to re-discover it as a separate incident.
4. **If sibling components intentionally diverge** (one was deliberately changed and the other wasn't), note that in the ticket/commit rather than silently skipping it — a future reader needs to know the omission was a decision, not an oversight.

### Monolithic Multi-Tab/Multi-Section Form Components Must Be Split Once They Grow Large (MANDATORY)

> 🔴 **Recurring failure (`[Browser Test]` NO.1~5 assessment tabs, Tickets #2473, #2501):** A single component file renders ALL tabs/sections of a large multi-part form (e.g. NO.1~NO.5 assessment tabs) in one file. As more tickets add fields/sections to it, the file keeps growing, and a ticket that only needs to reorder or add ONE field in ONE tab still has to load/edit the entire file as context. On at least two occasions this pushed the ticket's total prompt over the size limit, and the ticket failed outright with no code change at all (no commit) — a full miss on that tab's requirement with zero attempt made.

**MANDATORY when a component responsible for a multi-tab/multi-step form grows past roughly 400-500 lines, or already spans multiple numbered tabs/sections (NO.1, NO.2, ... or Step 1, Step 2, ...):**
- Split it into one component per tab/section (e.g. `Assessment1Form.tsx`, `Assessment2Form.tsx`, ...) with a thin parent that switches between them, as part of the next ticket that touches that area — don't keep appending to the same file indefinitely.
- When a ticket's scope is confined to one tab/section, this lets the AI read/edit only that tab's file, keeping the prompt small regardless of how large the overall form has grown.
- If a ticket must touch a still-unsplit monolithic file and the file is large enough to risk the prompt budget, prefer targeted `grep`/line-range reads of just the relevant section over reading the whole file, and make the minimum-diff edit rather than rewriting surrounding tabs.
- This does not apply to small multi-tab UIs that stay under a few hundred lines total — splitting a small file adds indirection for no benefit.

### Destructive Delete Actions Must Require an Explicit Confirmation Step (MANDATORY)

> 🔴 **Ticket #2660:** Delete buttons on 4 admin content screens (Notices/FAQ/Terms/Commerce) called the delete API directly on click, with no confirmation step. A single misclick permanently removed a record with no recovery path.

**MANDATORY for any button/action that permanently deletes a record (not a soft toggle like enable/disable):**
1. **Never wire a delete button directly to the delete API call.** Insert a confirmation modal between the click and the actual request.
2. **Reuse a single shared confirm-delete modal component across all screens** (`isOpen` / `onConfirm` / `onCancel` / `message` props is enough) rather than writing a bespoke modal per screen — this keeps the interaction consistent and is normally a small addition on top of existing `.modal-overlay`/`.modal-card` CSS already used elsewhere in the project.
3. **The modal's message should name the specific record being deleted** (title/name, not just "이 항목을 삭제하시겠습니까?") when that information is available, so the user can verify they're deleting the right thing.
4. **`window.confirm()` is an acceptable minimal fallback ONLY if no shared modal component exists yet in the project** — but once one is added, use it consistently rather than mixing `window.confirm()` and a modal across different screens.
5. **Regression test**: assert clicking the delete button does NOT call the delete API/fetch until the confirm modal's confirm button is also clicked, and that clicking cancel/closing the modal leaves the record untouched.

---

# Part 3: Console Logging and Error Handling

## Log Level Guide

| Scenario | Level | Reason |
|----------|-------|--------|
| Server 500, null ref, network failure | `logger.error` | Bug — needs fixing |
| Missing optional env var, geolocation denied | `logger.debug` / `logger.warn` | Expected operational condition |
| User invalid input / validation failure (bad JSON, empty form) | **No log** (UI only) | Expected user behavior — remove `logger.warn` (Tickets #1337, #1339) |
| Resource not found (404) | `logger.warn` | Expected (deleted item, wrong URL) |
| Routine ops (DB init, scheduled tasks) | `logger.debug` | Normal operation (Ticket #1153) |
| Major one-time events (first setup) | `logger.info` | Noteworthy infrequent event |
| Client component API fetch failure | `logger.warn` | Expected network variability, NOT a code bug (Tickets #1306, #1312) |

### Pre-Built Logger

> `src/utils/logger.ts` exists in template. Import: `import { logger } from '@/utils/logger';`
> Do NOT recreate it (Ticket #1111). If missing (older projects), create from `scripts/boilerplate/`.

### Error Object Serialization

> 🔴 **Ticket #526:** `JSON.stringify(error)` outputs `{}`.

```typescript
// ✅ Use logger.error(message, error) — logger extracts message/stack
catch (error) {
  if (error instanceof Error) {
    logger.error('Failed', error);
  } else {
    logger.error(`Failed: ${String(error)}`);
  }
}
```

Apply this pattern consistently in ALL catch blocks across ALL routes (Ticket #1154).

> 🔴 **Ticket #1332:** When passing Error objects to `logger.warn`, extract the message string — do NOT pass raw Error objects. Raw `Error` passed to `console.warn(...args)` prints the full stack trace, making expected failures look like severe errors in production logs.
> ```typescript
> // ❌ WRONG: Raw Error object → stack trace pollution
> logger.warn('Link unreachable', err);
>
> // ✅ CORRECT: Extract message into structured object
> logger.warn('Link unreachable', { url, error: err instanceof Error ? err.message : String(err) });
> ```

### Non-Critical Failures → logger.warn

```typescript
// Geolocation: check navigator + use warn (Ticket #376)
if (typeof navigator !== 'undefined' && navigator.geolocation) {
  navigator.geolocation.getCurrentPosition(
    (pos) => { /* success */ },
    (err) => { logger.warn('Geolocation unavailable', err.message); }
  );
}
// Cleanup: navigator.geolocation?.clearWatch(watchId) — optional chaining required
```

### No Sample Data Fallback on API Failure

> 🔴 **Ticket #523:** Return error UI + retry button, never dummy data.

```tsx
const [error, setError] = useState<string | null>(null);
const fetchItems = useCallback(async () => {
  try {
    const res = await fetch('/api/items');
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    setItems(await res.json());
  } catch (err) {
    logger.error('Failed to load items', err);
    setError('Could not load data.');
  }
}, []);

if (error) return (
  <div data-testid="errorState">
    <p data-testid="errorMessage">{error}</p>
    <button data-testid="retryButton" onClick={fetchItems}>Try Again</button>
  </div>
);
```

### External API Select Fallback

> 🔴 **Tickets #627, #629:** Define critical select options as local constants. Use external API only to supplement. Set 5s timeout.

### No `<a target="_blank">` + `window.open()` Together

> 🔴 **Ticket #649:** `<a>` already opens new tab — adding `window.open()` in onClick opens two tabs.

### `Array.isArray()` Guard Before Any `.map()`/Array Op on API Response Data (MANDATORY)

> 🔴 **Tickets #3068, #3070:** A component called `.map()` directly on data fetched from an API
> response without first checking it was actually an array. When the endpoint returned something
> other than an array on an edge case (an error payload shape, an unexpected `null`/object), the
> `.map()` call threw and crashed the component tree — reproduced across 5 sibling components
> (`DischargedArchive.tsx`, `PatientList.tsx`, `WardBoard.tsx`, `RecordFeed.tsx`, `PatientForm.tsx`)
> and re-reported a second time by Browser Test after the first fix, requiring a defensive guard at
> the render site too, not just the fetch site.

**Rule**: any value coming from an API response (fetch/SWR/React Query result, or state initialized
from one) that is passed to `.map()`, `.filter()`, `.reduce()`, spread (`[...x]`), `.length`, or any
other array-shaped operation MUST be guarded with `Array.isArray()` first — never assume the shape
matches the TypeScript type declared for the response, since that type is not enforced at runtime.

```tsx
// ❌ WRONG: assumes `items` is always an array
{items.map(item => <Row key={item.id} {...item} />)}

// ✅ CORRECT: guard before mapping — fall back to an empty list, never crash
{(Array.isArray(items) ? items : []).map(item => <Row key={item.id} {...item} />)}
```

- Prefer normalizing at the data-fetching boundary (`setItems(Array.isArray(data) ? data : [])`
  right after `res.json()`) so downstream render code can assume an array — but ALSO keep a guard
  at the render site as defense-in-depth (Ticket #3070: the fetch-site fix alone was not enough;
  a second guard at the render call site was needed for full coverage).
- Apply this to every sibling component that renders the same or similar list data, not just the
  one that crashed first — a shared/duplicated data-fetching pattern across components fails the
  same way in each one independently.

### User-Facing Error Message Sanitization (MANDATORY)

> 🔴 **Recurring Bug (Tickets #1621, #1624, #1638, #1639 — 4 tickets, same root cause):** Raw technical error messages (internal file paths, SDK parameter names, truncated JSON, Python list syntax) displayed verbatim to users. Each "fix" only sanitized one specific error string while leaving all other error paths unsanitized.

**MANDATORY**: ALL error messages displayed to users MUST be sanitized. Never show raw error strings from APIs, SDKs, or server internals.

**Pattern: Shared sanitization utility (allowlist approach — see full example below).**

**Rules:**
1. **Create a shared utility** — never inline sanitization logic in each page/component (Ticket #1639: inline functions in 2 pages duplicated logic, then diverged)
2. **Use allowlist, not blocklist** — only let known user-friendly messages through; block everything else by default. Blocklist approaches (checking for specific patterns like `ENOENT`, `apiKey`) always miss new error types
3. **Sanitize at BOTH layers** — backend (before storing in DB) AND frontend (before rendering). Defense-in-depth prevents leakage if either layer is bypassed
4. **Never store raw SDK/API errors in DB** — sanitize before `UPDATE ... SET error_message = ?` (Ticket #1621: truncated JSON stored, then displayed)
5. **Parse API error responses properly** — use `response.json()` to extract `.error.message`, never store raw `response.text()` (Ticket #1621)
6. **Allowlist must include real API error messages users need to see** (Ticket #1647) — a sanitizer that returns the same generic fallback (`'変換に失敗しました'`) for every non-empty input is broken: it hides the actual cause (`'対応していない音声形式です'`, `'音声認識に失敗しました'`) from the user. Populate the allowlist with the specific error strings your backend APIs can emit, and keep the generic fallback only for inputs NOT in the allowlist.
7. **Error title and detail MUST convey different information** (Ticket #1647) — the title is a fixed-heading (e.g., `'エラーが発生しました'`), and the detail body shows `sanitizeDisplayError(error)` which surfaces the specific allowlisted cause. If both render the same string, the detail is useless.
8. **Raw DB/driver errors MUST NEVER reach the UI** (Ticket #2075) — MySQL/driver errors like `Duplicate entry '38-1' for key 'care_plan_needs.uq_care_plan_needs'`, `ER_DUP_ENTRY`, constraint/index names, column names, and stack traces are internal. They leak schema details AND confuse users. Catch them in the route's `try/catch` and replace with an allowlisted, user-friendly message before returning. Never `throw` a raw SQL error such that its `.message` becomes the response body or a stored field.
9. **Partial-success payloads (HTTP 200 with `{ success: false, error }`) MUST be sanitized too** (Ticket #2075) — sanitization is NOT only for non-2xx responses. A route that processes multiple targets and returns `{ plan2: { success: false, error: "<raw SQL>" } }` with status 200 will have that raw error rendered by the client just the same. Sanitize every per-item `error` field in the response body, regardless of HTTP status:
   ```typescript
   // ✅ CORRECT: per-target error sanitized even though the response is 200
   results.plan2 = { success: false, error: sanitizeTargetError(err) };
   // sanitizeTargetError: allowlist intended messages; everything else → generic '更新に失敗しました'

   // ❌ WRONG: raw DB error string passed straight into a 200 body
   results.plan2 = { success: false, error: (err as Error).message }; // "Duplicate entry '38-1' ..."
   ```
10. **CSRF/auth guard errors MUST map to a fixed, generic constant — never the guard's own diagnostic message** (Tickets #3069, #3081): `assertSameOrigin`-style CSRF checks (see the social/login guide's §11.6) throw with internal debugging text (e.g. literally `"Origin mismatch"`); a real ticket had this raw English string returned straight in the JSON response body and rendered verbatim in a Korean login page. Every route that catches a `CsrfError` (or any auth/session guard error) must respond with one fixed public-facing constant (e.g. `const CSRF_RESPONSE_MESSAGE = '서버 오류가 발생했습니다.'`) — never `error.message`, never string-interpolate the caught error into the response. Apply this to every route calling the guard (login, logout, password reset, any state-changing auth route), not just the one a bug report names — grep for all callers and fix them together.

```typescript
// ✅ CORRECT: allowlist allows specific API errors through
const KNOWN_API_MESSAGES = new Set([
  '音声認識に失敗しました',
  '対応していない音声形式です',
  'ファイルサイズが大きすぎます',
  'ネットワークエラーが発生しました',
]);
export function sanitizeDisplayError(error: string | null | undefined): string {
  if (!error) return 'エラーが発生しました';
  if (KNOWN_API_MESSAGES.has(error.trim())) return error; // exact match — no partial/substring
  return '処理に失敗しました';                              // catch-all for unknown/injection attempts
}

// Page render — title and detail are distinct
<h1 data-testid="errorTitle">エラーが発生しました</h1>
<p data-testid="errorMessage">{sanitizeDisplayError(error)}</p>

// ❌ WRONG: every non-empty input returns the same fallback
export function sanitizeDisplayError(error: string): string {
  if (!error) return 'エラーが発生しました';
  return '変換に失敗しました'; // title is also '変換に失敗しました' → users see zero info
}
```

**Substring vs exact match**: Use `KNOWN_API_MESSAGES.has(error.trim())` — NOT `error.includes(knownMsg)`. Substring matching lets attacker-controlled prefixes/suffixes leak through (e.g., `<script>alert(1)</script> 音声認識に失敗しました`).

```typescript
// ✅ CORRECT: Parse and extract human-readable message
if (!response.ok) {
  let errorMsg = `HTTP ${response.status}`;
  try {
    const body = await response.json();
    errorMsg = body?.error?.message || body?.error || errorMsg;
  } catch { /* non-JSON response */ }
  // Sanitize before storing
  await db.execute('UPDATE scripts SET error_message = ? WHERE id = ?',
    [sanitizeDisplayError(errorMsg), scriptId]);
}

// ❌ WRONG: Store raw response text (may be truncated JSON, internal paths, etc.)
const rawText = await response.text();
await db.execute('UPDATE scripts SET error_message = ? WHERE id = ?', [rawText, scriptId]);
```

### Variable/Function Renaming

Search all files for old name. Update JSX, conditionals, callbacks. Run `npm run build` after (Ticket #493).

---

## Part 4: Log Collection SDK

Insert in `app/layout.tsx`:
```tsx
import Script from 'next/script';
<Script
  src="https://logs.jan2s.ai/log-sdk.js"
  data-project-id="{Project ID from Task Info}"
  data-app="web"
  strategy="afterInteractive"
/>
```

### External Script Rules

> 🔴 **Tickets #568-586:** Scripts with `beforeInteractive` or plain `<script>` block hydration.

| Strategy | Use |
|----------|-----|
| `afterInteractive` | **Default** for all external SDKs |
| `lazyOnload` | Low-priority (social widgets) |
| `beforeInteractive` | **NEVER** for external CDN scripts |

🚫 Do NOT use `next/font/google` for Google Fonts — it fetches at `next build` time and this factory's build hosts have no outbound network access, so it fails the build 100% of the time (Ticket #3278). Use a runtime Google Fonts CSS2 `<link>` in `<head>` instead (see the "Korean/CJK Web Font" section and Part 151 for the full pattern).

---

## Error Handling Patterns

### Error Boundary

```tsx
// app/error.tsx — 'use client' required
'use client';
export default function Error({ error, reset }: { error: Error; reset: () => void }) {
  useEffect(() => { console.error(`[${new Date().toISOString()}] [ERROR]`, error); }, [error]);
  return <div><h1>Something went wrong.</h1><button onClick={reset}>Try again</button></div>;
}
```

Also create `app/global-error.tsx` (includes layout errors, must have `<html>` and `<body>`).

### Common Errors

| Error | Fix |
|-------|-----|
| Unhandled Promise Rejection | try-catch + `!response.ok` check |
| Cannot read property of undefined | Optional chaining: `user?.profile?.name ?? 'default'` |
| Memory leak (useEffect) | `let isMounted = true` flag, cleanup `isMounted = false` |
| `useState` without `'use client'` | Add `'use client'` directive at top |
| Stale closure in setState | Use functional form: `setCount(prev => prev + 1)` (Ticket #763) |

### 3-State Sentinel for Async-Loaded Data (MANDATORY)

> 🔴 **Ticket #2322:** An insurance certificate edit form used `null` to mean both "not yet fetched" and "fetched but no cert exists". When the component mounted in edit mode, the `null` initial state was interpreted as "no cert", so the cert fields were never pre-populated from the API response. The correct data arrived later but was lost because the `useEffect` dependency array only triggered the pre-populate logic when transitioning from `undefined`, not from `null`.

Use a **3-state sentinel** for data that is loaded asynchronously on mount:

| Value | Meaning |
|-------|---------|
| `undefined` | Not yet fetched (initial state) |
| `null` | Fetched successfully — no data exists |
| `{...}` | Fetched successfully — data present |

```tsx
// ✅ CORRECT: 3-state sentinel
const [cert, setCert] = useState<CertData | null | undefined>(undefined);

useEffect(() => {
  fetchCert(userId).then(data => setCert(data ?? null)); // null = "no cert found"
}, [userId]);

// Only pre-populate the form when a cert is confirmed to exist (not undefined, not null)
useEffect(() => {
  if (cert !== undefined && cert !== null) {
    setCertDate(cert.cert_date);
    // ... other fields
  }
}, [cert]);

// Show loading state while undefined
if (cert === undefined) return <Spinner />;
```

### A Failed Fetch (403/404/network error) Must Also Resolve the Loading State (MANDATORY)

> 🔴 **Ticket #2758:** a page fetched data on mount and only handled the success branch — `setData(json)` inside `.then()`. When the API returned a 403 (expired session) or 404 (resource deleted by another user in the meantime), the `catch`/error branch logged the error but never called any state setter that the render logic checks to leave the loading state. The `if (loading) return <Spinner/>` (or `data === undefined`, per the 3-State Sentinel above) guard stayed true forever, so the user saw "로딩 중…" indefinitely with no error message and no way to recover except a manual page refresh.

**MANDATORY for every async fetch that gates a loading UI:**
1. Every code path that can end the fetch — success, non-2xx HTTP status, thrown/network error — MUST update whatever state the loading guard reads. Do not structure the effect so that only the success branch calls `setLoading(false)`/`setData(...)`; the failure branch needs its own explicit state transition (e.g. `setError(message); setLoading(false);` or folding the error into the same sentinel: `setData(null)` is NOT correct here — that means "no data", not "failed to load", so add a distinct error state rather than overloading a "no data" value).
2. Render logic must have three distinguishable outcomes, not two: loading → error → loaded(empty or with data). A page that only checks `if (loading) ... else render(data)` cannot show an error state at all — the failure silently falls through to whatever `render(data)` does with `undefined`/`null`.
3. Specifically test the error path, not just the happy path: mock the fetch to reject or return a non-2xx status and assert the loading spinner is gone and an error/retry UI is shown — a test suite that only mocks successful responses will never catch this class of bug.

### Submit-Button Busy State Must Reset on EVERY Outcome, Including Success (MANDATORY)

> 🔴 **Tickets #3158, #3159:** a login/signup form set `setBusy(true)` (or `setSubmitting(true)`) before the fetch and only reset it inside the error branch — the assumption was that on success the component would unmount/navigate away, so resetting the flag "didn't matter." In practice the navigation was conditional/delayed (e.g. blocked on a follow-up step, or the response resolved before the router actually transitioned), so the button stayed permanently disabled/spinning even though the request had already succeeded, and the user had no way to proceed. This is a distinct bug from "A Failed Fetch Must Also Resolve the Loading State" above — that section covers a GET fetch on mount gating a loading spinner; this covers a POST/submit action gating a button's busy/disabled state, where the SUCCESS path is the one silently assumed to be handled by navigation.

**MANDATORY for every submit handler that sets a busy/disabled/submitting flag before an async call:**
1. **Reset the flag in a `finally` block, not only in `.catch()`** — do not rely on the success branch's navigation to unmount the component and "clean up" the busy state for you. If navigation is instant this is harmless; if it's conditional, delayed, or the request can succeed without navigating (e.g. inline success message, multi-step form), the button is stuck.
   ```tsx
   // ✅ CORRECT: finally always runs, regardless of outcome or whether navigation happens
   async function handleSubmit() {
     setBusy(true);
     try {
       const res = await fetch('/api/auth/login', { method: 'POST', body: ... });
       if (!res.ok) { setError(await res.text()); return; }
       router.push('/dashboard'); // may or may not unmount this component before finally runs
     } catch (e) {
       setError('네트워크 오류가 발생했습니다');
     } finally {
       setBusy(false); // always resets — never assumed-handled by unmount
     }
   }

   // ❌ WRONG: success path never resets busy — relies on navigation to "solve" it
   async function handleSubmit() {
     setBusy(true);
     try {
       const res = await fetch(...);
       if (res.ok) { router.push('/dashboard'); return; } // busy stays true if this doesn't unmount immediately
     } catch (e) {
       setBusy(false); // only the error path resets it
     }
   }
   ```
2. **Regression test**: mock a successful response and assert the busy/disabled flag returns to `false` (or the button is re-enabled) even without asserting navigation occurred — the two are separate concerns.

### If the UI Promises Auto-Login After Signup, Actually Establish the Session (MANDATORY)

> 🔴 **Ticket #3159:** a signup form's success copy told the user their account would be logged in automatically, but the signup route only created the user row and returned 201 — it never set the session cookie. The user was left on the signup form (further compounded by the busy-state bug above) with no session, contradicting what the UI told them would happen.

When a signup/registration flow is designed to auto-login (a common pattern — the alternative is bouncing the user to a separate login form right after they just entered credentials), the signup route handler must issue the SAME `Set-Cookie` the login route issues (reuse the shared `buildCookie()`/session-issuing helper — do not duplicate the logic), not just create the account:
```typescript
// ✅ CORRECT: signup creates the account AND establishes the session in the same request
const user = await createUser(email, hashedPassword);
const setCookie = buildCookie(encodeURIComponent(issueToken(user)), SESSION_TTL_SECONDS); // same helper login uses
return NextResponse.json({ user: safeUser }, { status: 201, headers: { 'Set-Cookie': setCookie } });

// ❌ WRONG: account created, but the UI's "you're now logged in" promise is never fulfilled
const user = await createUser(email, hashedPassword);
return NextResponse.json({ user: safeUser }, { status: 201 }); // no session — client still thinks it needs to log in separately
```
If auto-login is NOT the intended UX, the success copy/redirect must say so explicitly ("계정이 생성되었습니다. 로그인해주세요") — the bug either way is a mismatch between what the UI promises and what the route actually does.

### Guard Async List-Fetch Requests Against Stale-Response Races With a Sequence Number (MANDATORY)

> 🔴 **Ticket #2656:** A search/list page fetched results on every keystroke/filter change. Typing quickly (or navigating away and back) fired multiple overlapping requests; a SLOWER earlier request could resolve AFTER a faster later one, overwriting the correct latest results with stale data. The list would visibly flicker back to results for a filter the user had already changed away from.

**MANDATORY for any component that re-fetches a list/search result in response to changing input (search text, filter, deep-linked param) where a previous request may still be in flight when a new one starts:**
1. **Track a request sequence number in a ref and only apply a response if it's still the latest request issued**:
   ```tsx
   const loadSeqRef = useRef(0);

   async function loadResults(query: string) {
     const seq = ++loadSeqRef.current;
     const data = await fetchResults(query);
     if (seq !== loadSeqRef.current) return; // a newer request has since been issued — discard this stale response
     setResults(data);
   }
   ```
2. **Alternatively, use `AbortController`** — create one per request, `.abort()` the previous controller when starting a new one, and ignore `AbortError` in the catch block. Either mechanism is acceptable; the sequence-number approach is simpler when the fetch helper doesn't accept a signal.
3. **Never rely on request timing/debounce alone to prevent this** — debouncing reduces how often requests fire but does not guarantee response ORDER once multiple requests are in flight (e.g. one hits a slower DB path than another).
4. **Regression test**: mock the fetch so an earlier call resolves after a later one, and assert the displayed results match the LATER call's data, not the earlier one's.

### Adding a New Conditional UI State Must Explicitly Exclude Pre-Existing States, Not Just Add Alongside Them (MANDATORY)

> 🔴 **Tickets #2683 → #2684:** #2683 added error-banner rendering for `?error=access_denied` on an onboarding page (previously the param was silently ignored). #2684 is the direct regression it caused: the page ALSO had pre-existing success-state rendering (step indicator, success banner, action buttons) driven by a separate `account`-based condition, and #2683's fix never suppressed that success rendering when the new error state was active — so both the success UI and the error banner showed simultaneously, even though they describe opposite outcomes.

**MANDATORY when a ticket adds a new conditional UI state (banner, badge, step indicator, message) to a component that already renders other conditional states for the same flow/outcome:**
1. **Before adding the new condition, find every other place in the component keyed off a related condition** (e.g. a success flag, a loading flag) that describes a mutually-exclusive outcome for the same flow. Grep the component for the entity driving those other states (e.g. `account`, `isConnected`), not just the new query param/prop you're adding.
2. **Derive one shared state variable that captures which outcome is active** (e.g. `const isConnected = !!account && !error`) and gate ALL affected conditionals (banner, step indicator, buttons) off that single derived value — do not leave the new state's condition and the old states' conditions as independent, unlinked checks that can both evaluate true at once.
3. **Never treat "the new state renders correctly in isolation" as done.** Explicitly test/verify the state that existed BEFORE this ticket still does NOT render when the new state is active, and vice versa.
4. **Regression test**: assert that when the new state's trigger is present (e.g. `?error=access_denied`), every pre-existing "positive outcome" UI element is absent — not just that the new element is present.

### Optional Form Field Group Validation (MANDATORY)

> 🔴 **Ticket #2322:** Address validation in a registration form blocked submission when all address fields were empty. Address was an optional field group, but the validator treated "any field empty" as an error, making it impossible to register without providing an address.

When validating a **group of related optional fields** (e.g., address: prefecture + city + street):
1. **Do NOT validate the group if ALL fields in the group are empty** — an empty optional group is valid.
2. **DO validate when at least one field has a value** — partial completion is invalid (e.g., city filled but prefecture missing).

```tsx
// ✅ CORRECT: only validate address group when at least one field is provided
function validateAddress(prefecture: string, city: string, street: string): string | null {
  const anyFilled = prefecture || city || street;
  if (!anyFilled) return null; // all empty = valid (optional group)
  if (!prefecture) return '都道府県を入力してください';
  if (!city) return '市区町村を入力してください';
  return null;
}
```

### Content-Bearing Fields on Safety/Record-Critical Data Must Be Validated as Required — Client AND Server (MANDATORY)

> 🔴 **Ticket #2732:** a nursing-note form allowed submitting a completely empty note body — no client-side check, and the API route persisted whatever was sent without checking for blank/whitespace-only content. An empty care record silently saved as if the observation had been made and recorded, which is a patient-safety and record-integrity concern distinct from the "optional field group" case above: a nursing note is not an optional address field — its entire purpose is to carry content, so an empty submission is never a valid state, only a UI/validation gap that let it through.

**MANDATORY when a form field's entire purpose is to record an observation, note, or safety-relevant content (not a genuinely optional field like a middle name or the address group above):**
1. Distinguish "optional field group where empty-is-valid" (previous section) from "the field's only reason to exist is to hold content" — treat the latter as required even if the DB column allows NULL/empty string.
2. Validate on the client (block submit, show an inline message) **AND** re-validate on the server route — a client check alone can be bypassed by direct API calls, and per this guide's general rule, server-side validation is the actual security/integrity boundary.
3. Reject whitespace-only content (`value.trim().length === 0`), not just empty-string — a note of `"   "` passes a naive `!value` check but is functionally empty.
4. When in doubt about whether a field is "safety-critical content" vs. "genuinely optional," default to required for anything that represents a clinical/care observation, a confirmation of an action taken, or an audit-trail entry — the cost of an over-eager required check is a caught mistake; the cost of a silently-empty record is an incident.

### Multi-Step Form "Next" Button Must Not Submit, and a Step Guard Checked in the Same Event Must Not Trust State Alone (MANDATORY — Tickets #2557, #2558, #2560)

> 🔴 **Recurring bug, fixed twice and still recurred:** A 2-step registration modal's step-1 "次へ" (Next) button had no `type` attribute, so it defaulted to `type="submit"`. Clicking it fired `goNext()` → `setFormStep(2)`, but because React 18/19 flushes state updates from an event handler **synchronously before the browser's native `submit` event fires**, the form's own submit handler ran afterward with `currentStep` **already showing `2`** — so a guard like `if (isTwoStep && currentStep === 1) return;` was silently bypassed and the record was saved before step 2 was ever filled in. The first fix (#2558) added `type="button"` to the Next button, which stops the native submit path. The bug still reappeared (#2560) as a race in a **sibling** guard (`onSubmitContracted`) that also compared `formStep !== 2` synchronously — same root cause, different call site, because the check by itself can't tell "state genuinely reflects step 2" from "state was just set to 2 in the same tick, by the very click that should have prevented submission."

**MANDATORY when building any multi-step form / wizard:**

1. **Every non-submit button inside a `<form>` MUST have an explicit `type="button"`.** Never rely on the browser default — a "Next" / "Back" / "Cancel" button without `type="button"` is `type="submit"` and will fire the form's submit handler.
   ```tsx
   // ❌ WRONG: defaults to type="submit" — clicking Next also submits the form
   <button onClick={goNext} data-testid="formNext">次へ</button>

   // ✅ CORRECT
   <button type="button" onClick={goNext} data-testid="formNext">次へ</button>
   ```
2. **Do not gate "is this really the final step" with a plain state/prop comparison evaluated inside the same synchronous event chain that also transitions the step.** A comparison like `if (currentStep !== 2) return;` can already see the *new* step value if the transition and the guarded action share an event stack (e.g. a click handler that both calls `setStep` and, through prop/ref wiring, can trigger the submit handler in the same tick). Use a ref that is only flipped to `true` by a `useEffect` — which runs strictly **after** the render commits, one tick later than the click handler — as the actual gate:
   ```tsx
   // ✅ CORRECT: canSubmit only becomes true after the step-2 render has actually committed
   const canSubmit = useRef(false);
   useEffect(() => {
     canSubmit.current = formStep === 2;
   }, [formStep]);

   const onSubmitContracted = async (values: FormValues) => {
     if (formStep !== 2 || !canSubmit.current) return; // state check + post-commit ref, not state alone
     // ... actual save
   };
   ```
3. **Fix both the trigger and the guard, not just one.** `type="button"` alone prevents the *native* submit path but not a re-entrant call through a JS handler; the `useEffect`-gated ref alone prevents premature saves but leaves a stray native submit to fire an empty request. Ship both defenses together for any step/wizard component that gates a save on "am I on the last step."
4. **Test the real parent-child wiring, not a mock that swallows the callback.** #2557's regression shipped invisible because the modal's test mocked the step-form child without exposing its `onNext`/`onBack` props, so the click → step-transition → guard interaction was never exercised — only Browser Test caught it. When testing a multi-step container, either render the real step component or make the mock forward `onNext`/`onBack` through visible test buttons, and assert that clicking Next moves to step 2 **without** triggering the save request.

### Event Double-Firing Prevention (Click Bubbling)

> 🔴 **Ticket #2322:** A row click handler on a parent `<div>` fired twice when clicking child elements that also handled `onClick`. The duplicate events caused the same action (e.g., navigating to detail) to be processed twice.

Use a `mouseUpHandled` ref or `stopPropagation` to prevent double-firing when parent and child both handle clicks:

```tsx
// ✅ Option 1: stopPropagation on child
<div onClick={handleRowClick}>
  <button onClick={e => { e.stopPropagation(); handleButtonClick(); }}>Action</button>
</div>

// ✅ Option 2: mouseUpHandled ref for complex cases where stopPropagation isn't available
const mouseUpHandled = useRef(false);
function handleMouseUp() { mouseUpHandled.current = true; }
function handleClick() {
  if (mouseUpHandled.current) { mouseUpHandled.current = false; return; }
  // ... handle click
}
```

### Hydration Mismatch Defense

> 🔴 **Tickets #533, #542, #720, #731:** Browser extensions inject attributes causing hydration errors.

```tsx
// app/layout.tsx
<html lang="ko" suppressHydrationWarning>
  <head>
    <script dangerouslySetInnerHTML={{ __html: `
      (function() {
        var origError = console.error;
        console.error = function() {
          var msg = Array.from(arguments).join(' ');
          var downgradeKeywords = [
            'hydration', 'Hydration', 'server rendered HTML',
            'did not match', 'crosspilot', 'removeChild',
            'react.dev/errors/418', 'react.dev/errors/419',
            'react.dev/errors/422', 'react.dev/errors/423',
            'Minified React error',
            '[Uncaught]', '[UnhandledRejection]', 'does not exist'
          ];
          if (downgradeKeywords.some(function(k) { return msg.includes(k); })) {
            console.warn.apply(console, ['[WARN-DOWNGRADED]'].concat(Array.from(arguments)));
            return;
          }
          origError.apply(console, arguments);
        };
        window.addEventListener('error', function(e) {
          var msg = (e.message || '') + ' ' + (e.filename || '') + ' ' + ((e.error && e.error.stack) || '');
          var filterKeywords = ['hydration','Hydration','removeChild','react.dev/errors/','Minified React error','[Uncaught]'];
          if (filterKeywords.some(function(k) { return msg.includes(k); })) {
            e.preventDefault(); e.stopImmediatePropagation();
          }
        }, true);
      })();
    `}} />
  </head>
  <body>{children}</body>
</html>
```

When adding third-party ad scripts, preemptively add their error patterns to `downgradeKeywords` (Tickets #1105-1107).

### State-Driven Hydration Mismatches (Locale, Theme, Feature Flags) Must Be Resolved Server-Side, Not via `useEffect` + `localStorage` (MANDATORY)

> 🔴 **Ticket #2672:** A `LanguageProvider` used `useState(DEFAULT_LANG)` for its initial render, then a `useEffect` read the user's saved language from `localStorage` and called `setLang(...)`. The server always rendered `DEFAULT_LANG` (it has no access to `localStorage`), but a returning user's first CLIENT render — before the `useEffect` fires — ALSO renders `DEFAULT_LANG` (React hydrates with the initial state, not the eventual effect-driven state), so hydration itself succeeds... and then the page visibly flashes to the real language a tick later, and any text that differs between the two renders (e.g. a `<html lang>` attribute, or content gated on language) is flagged as a hydration mismatch or flickers. Because `AppShell` used this provider on every page, the bug was global.

**MANDATORY for any value that (a) affects the INITIAL render output and (b) is normally sourced from `localStorage`/`sessionStorage`/`window` (locale, theme, a feature flag, a user preference):**
1. **Do not decide it in `useState` + `useEffect` + `localStorage` if the component renders anything during SSR that depends on it.** The server can never read `localStorage`, so any post-mount override is guaranteed to run one render after the page is already visible — this is exactly what causes flash-of-wrong-value and, if the differing content leaks into markup the server also produced (e.g. `lang` attribute, conditional text), a real hydration mismatch.
2. **Move the decision server-side using a cookie.** Read/write the preference as a cookie (not `localStorage`) so a Server Component (`layout.tsx`, via `next/headers`'s `cookies()`) can read it BEFORE the first render and pass it down as an `initialLang`/`initialTheme` prop. The client-side provider then initializes its state FROM that prop — no client-only lookup, no post-mount `setState`, no mismatch.
   ```tsx
   // ✅ CORRECT: app/layout.tsx (Server Component)
   import { cookies } from 'next/headers';
   const lang = cookies().get('lang')?.value ?? 'ko';
   <LanguageProvider initialLang={lang}>{children}</LanguageProvider>

   // ✅ CORRECT: LanguageProvider takes the SSR-resolved value, no client-only override
   function LanguageProvider({ initialLang, children }: { initialLang: string; children: React.ReactNode }) {
     const [lang, setLang] = useState(initialLang); // matches server exactly, no useEffect needed to "catch up"
     ...
   }

   // ❌ WRONG: server always renders DEFAULT_LANG; client corrects itself one tick later
   function LanguageProvider({ children }) {
     const [lang, setLang] = useState(DEFAULT_LANG);
     useEffect(() => { setLang(safeGetItem('lang') ?? DEFAULT_LANG); }, []); // too late — already rendered once with the wrong value
     ...
   }
   ```
3. **When changing the preference at runtime, write BOTH the cookie (for the next SSR render) and update client state** — a cookie-only write with no client update requires a full reload to take effect; update both together.
4. **Never reach for a global `suppressHydrationWarning` on `<html>`/`<body>` to silence this class of bug.** That hides the symptom (a console warning) without fixing the actual flash-of-wrong-content, and it also suppresses unrelated, real hydration bugs elsewhere on the same page. If a genuinely unavoidable client/server difference exists for one small piece of content (e.g. a relative "3분 전" timestamp that legitimately differs by render time), scope `suppressHydrationWarning` to that ONE element only — never to `<html>` or `<body>`.

### Fixing a Hardcoded-Locale Call Site Must Be Swept to EVERY Render Path, Including a Page's Own Local Fallback (MANDATORY)

> 🔴 **Ticket #2686:** After ticket #2685 fixed the SHARED `app/loading.tsx` to resolve locale via `getServerLang()` (cookie-based, falls back to `DEFAULT_LANG`) instead of a hardcoded `'ko'`, `[Browser Test]` still found `app/login/page.tsx` showing Korean loading text. `login/page.tsx` had its OWN separate Suspense fallback with a hardcoded `translate('ko', 'common.loading')` call — a second, independent render path that the #2685 fix never touched because it only edited the shared `loading.tsx`.

**MANDATORY when a ticket fixes a hardcoded locale (or any other hardcoded config value normally resolved via `getServerLang()`/cookie/server-side lookup) in one file:**
1. **Grep the whole repo for the same hardcoded pattern** (e.g. `translate('ko',`, `'ko'` literal passed where a resolved-lang variable is expected) before considering the ticket done — a shared component fix does not cover a page/route that defines its OWN local fallback UI (e.g. a route's own `loading.tsx`-equivalent, a page-level Suspense `fallback=`, an inline skeleton).
2. **Route-level and layout-level fallbacks are separate render paths in Next.js** — fixing `app/loading.tsx` does not fix a sibling route's `app/<route>/loading.tsx` or an inline `<Suspense fallback={...}>` written directly inside a page component; each must independently call `getServerLang()` (or receive the resolved lang as a prop).
3. **Regression test**: assert the specific page/route's OWN fallback renders in the non-default locale when the locale cookie is set to it, not just the shared global fallback.

### HTML Nesting Rules

> 🔴 **Tickets #751, #874:** Invalid nesting causes hydration errors.

| Parent | Cannot Contain |
|--------|---------------|
| `<p>` | `<div>`, `<ul>`, block elements |
| `<Link>` | `<Link>` (both render `<a>`) |
| `<button>` | `<button>`, `<a>` |

Never nest `<Link>` inside `<Link>`. Use sibling Links instead.

### Do Not Remove React-Managed DOM Nodes

> 🔴 **Tickets #551, #553:** `.remove()`/`removeChild()` on React nodes causes TypeError.

Neutralize by emptying attributes instead. Use MutationObserver for dynamic nodes.

### Rendering Untrusted/External Rich-Text Content (Email Bodies, Ingested HTML) — Default to Plain Text; Sanitize With an Allowlist Library ONLY If Rich Formatting Is Actually Required (MANDATORY)

> 🔴 **Ticket #2657 vs Ticket #3807 — the earlier guidance here was itself the vulnerability:** #2657 rendered an ingested inquiry email's body via `dangerouslySetInnerHTML`, reasoning that "the DB already stores it as HTML" and "it's not user-typed input at render time" made it trusted. #3807 (code review, severity: critical) proved that reasoning false: `m.body_text` is the **raw body of an email sent by an anonymous external party** through a public inquiry-ingestion endpoint — anyone on the internet can be its author. Rendering it unsanitized let an attacker send one email containing `<img src=x onerror=fetch('/api/admin-users',...)>` and get it executed in the admin's browser the moment the inquiry was opened, with same-origin CSRF defenses providing no protection against script already running same-origin. **"The DB stored it" and "no live form field" are not evidence of trust — the only thing that matters is who authored the bytes.**

**MANDATORY when rendering HTML/rich-text content that did not originate from your own app's authenticated internal editor:**
1. **Identify the true author of the content, not the storage hop it passed through.** Content ingested from inbound email, webhooks, third-party APIs, or any public/unauthenticated submission endpoint is **untrusted regardless of which column stores it or how many processing steps (encoding fixes, ingestion pipelines) it passed through.** Only content authored by an authenticated user of your own app through your own editor UI (e.g. an admin-composed CRM template previewed in a sandboxed iframe) may be treated as trusted.
2. **Default to plain-text rendering — `{content}` inside an element with `style={{ whiteSpace: 'pre-wrap' }}`, never `dangerouslySetInnerHTML`.** This is safe by construction and is the correct choice whenever the column has no formatting requirement (e.g. a `mediumtext` column with no sibling `_html` column).
3. **If rich formatting is a genuine, verified product requirement** (the content routinely carries real HTML from a source you cannot template yourself, e.g. forwarded email with inline styling), THEN sanitize with an **allowlist-based HTML sanitizer library** (e.g. `sanitize-html`, `DOMPurify`) configured to strip `<script>`, event-handler attributes (`onerror`, `onload`, ...), `javascript:` URLs, and `<iframe>`/`<object>`/`<embed>` before passing the result to `dangerouslySetInnerHTML`. Provenance/"trusted column" is never a substitute for this step.
4. **Render sanitized HTML on a `<div>` (not `<p>`)** — external HTML routinely contains block-level elements (`<div>`, `<table>`, `<ul>`) invalid inside a `<p>`, which the browser silently reparents, breaking layout.
5. **Defeat inline styles the source HTML carries with a scoped descendant selector + `!important`**, since a parent class's normal-specificity rule cannot beat a child's own `style="..."` attribute:
   ```css
   /* ✅ overrides inline styles on every descendant of the rendered HTML blob — scope to ONLY this container */
   .inquiryMessageBody * {
     font-size: 14px !important;
     text-align: left !important;
     font-family: inherit !important;
     color: inherit !important;
   }
   ```
   ```tsx
   // ✅ CORRECT (Ticket #3807 fix) — no formatting requirement existed, so the vector was removed entirely
   <div className={styles.inquiryMessageBody} style={{ whiteSpace: 'pre-wrap' }}>
     {m.body_text || t('inquiries.messages.noBody')}
   </div>

   // ❌ WRONG — externally-authored content rendered as markup with no sanitization
   <div className={styles.inquiryMessageBody} dangerouslySetInnerHTML={{ __html: m.body_text || '(본문 없음)' }} />

   // ✅ ACCEPTABLE ONLY IF rich formatting is a verified requirement AND a sanitizer library runs first
   <div className={styles.inquiryMessageBody} dangerouslySetInnerHTML={{ __html: sanitizeHtml(m.body_html) }} />
   ```
6. A same-content-class element that is provably safe by a DIFFERENT mechanism (not provenance) stays exempt — e.g. an admin-authored CRM template previewed inside `<iframe sandbox="" srcDoc={html}>`: the empty `sandbox` attribute itself blocks script execution, so no sanitizer is needed there. Document *why* each exemption is safe; "an admin wrote it" alone is not — admin accounts get phished too.

---

### File Upload MIME Type Completeness (MANDATORY)

> 🔴 **Recurring Bug (Tickets #1627, #1628, #1629, #1631 — 4 tickets from one feature, same root cause):** Adding a new file format (m4a) to the supported list required changes in 5+ locations, but only some were updated each time. Each partial fix generated the next bug ticket.

**MANDATORY when adding support for a new file format:**

1. **Update ALL validation layers in one pass** — never update just one location:
   - Frontend `accept` attribute on `<input type="file">`
   - Frontend client-side validation (allowed extensions list)
   - Backend API Route upload validation (allowed MIME types)
   - Backend processing validation (allowed formats list)
   - Error messages listing supported formats
2. **Map ALL MIME type variants** — browsers send different MIME types for the same format:
   ```typescript
   // ✅ CORRECT: Map all known MIME variants for each format
   const ALLOWED_MIME_TYPES: Record<string, string> = {
     'audio/mpeg': 'mp3',
     'audio/mp3': 'mp3',
     'audio/mp4': 'm4a',      // Browser sends this for .m4a files
     'audio/x-m4a': 'm4a',    // Alternative MIME for .m4a
     'audio/flac': 'flac',
     'audio/x-flac': 'flac',
     'audio/ogg': 'ogg',
     'audio/wav': 'wav',
     'audio/webm': 'webm',
   };

   // ❌ WRONG: Only one MIME per format — misses browser variants
   const ALLOWED_MIME_TYPES = { 'audio/mpeg': 'mp3', 'audio/mp4': 'mp4' }; // mp4 ≠ m4a!
   ```
3. **Use MIME-to-extension mapping for filenames** — browsers may send `audio/mp4` for `.m4a` files; mapping to `.mp4` extension causes APIs to treat it as video (Ticket #1631)
4. **Add MIME-type fallback validation** — if extension-based check fails, try MIME-type-based check before rejecting (Ticket #1629)
5. **Use `File` constructor, not `Blob`** — when sending files via `FormData`, use `new File([data], filename, { type })` instead of `new Blob()` + `formData.append('file', blob, name)`. The `File` constructor embeds the filename in the object, ensuring multipart Content-Disposition includes the extension reliably (Ticket #1628)
6. **Handle empty / `application/octet-stream` / `audio/3gpp` MIME from mobile pickers** (Ticket #1649) — Android file pickers and Samsung Galaxy recorders send non-standard or empty `file.type`. Infer MIME from the extension when `file.type` is empty or is `application/octet-stream`, and route the inferred MIME to `/api/*` (not the raw `file.type`).
7. **Strip MIME parameters before validating** — browsers may send `audio/webm; codecs=opus`. Normalize with `mime.split(';')[0].trim().toLowerCase()` before lookup; failing to do so rejects otherwise-valid files.
8. **Include `audio/mp4`, `audio/x-m4a`, `audio/m4a`, `audio/aac`, `audio/mp4a-latm`, `audio/3gpp`, `audio/3gpp2` in the audio allowlist** — these are the real-world MIMEs iOS and Android send for `.m4a` recordings (Tickets #1629, #1649).

```typescript
// ✅ CORRECT: extension + MIME dual validation with codec-param stripping
const EXT_TO_MIME: Record<string, string> = {
  m4a: 'audio/mp4',  mp3: 'audio/mpeg',  wav: 'audio/wav',
  flac: 'audio/flac', ogg: 'audio/ogg',  webm: 'audio/webm',
};
function inferMimeType(file: File): string {
  const raw = (file.type || '').split(';')[0].trim().toLowerCase();
  if (raw && raw !== 'application/octet-stream') return raw;
  const ext = file.name.split('.').pop()?.toLowerCase() || '';
  return EXT_TO_MIME[ext] || ''; // empty → caller rejects
}

// Server: resolve format by MIME first, extension second
function resolveFormat(mime: string, filename: string): string | null {
  const normalized = mime.split(';')[0].trim().toLowerCase();
  if (ALLOWED_MIME_TYPES[normalized]) return ALLOWED_MIME_TYPES[normalized];
  const ext = filename.split('.').pop()?.toLowerCase() || '';
  return ALLOWED_EXTENSIONS[ext] || null;
}
```

### TypeScript Buffer/Blob Conversion

> 🔴 **Ticket #1626:** `new Blob([buffer])` fails TypeScript strict mode — `Buffer` is not assignable to `BlobPart`.

**Always convert Node.js `Buffer` to `Uint8Array` before passing to `Blob` or `File`:**
```typescript
// ✅ CORRECT: Convert Buffer to Uint8Array
const file = new File([new Uint8Array(fileBuffer)], fileName, { type: mimeType });

// ❌ WRONG: Buffer directly — TypeScript error
const blob = new Blob([fileBuffer], { type: mimeType }); // Type 'Buffer' is not assignable to 'BlobPart'
```

---

## Safe localStorage Usage

```typescript
// SSR-safe utility
export const safeGetItem = (key: string): string | null => {
  if (typeof window === 'undefined') return null;
  try { return localStorage.getItem(key); }
  catch { return null; }
};

export const safeGetJSON = <T>(key: string, defaultValue: T): T => {
  const raw = safeGetItem(key);
  if (!raw) return defaultValue;
  try { return JSON.parse(raw) as T; }
  catch { return defaultValue; }
};
```

Use `useState` lazy initializer: `useState(() => safeGetJSON('key', default))`.

> 🔴 **Tickets #441, #425:** `JSON.parse()` of `'{"nickname":"cooler"}'` returns object, not string. Extract field: `parsed.nickname`.

⚠️ **The lazy-initializer pattern above (`useState(() => safeGetJSON(...))`) is UNSAFE for any state that affects what a Client Component renders, if that render also happens during SSR/first-paint (MANDATORY — Ticket #2672, `members_visible_cols`):**

> 🔴 A member list page stored the user's chosen visible-column set in `localStorage` and read it via `useState(() => safeGetJSON('members_visible_cols', DEFAULT_COLS))`. This is a **client-only** lazy initializer — during SSR the server has no `localStorage`, so `safeGetJSON` always falls back to `DEFAULT_COLS` there. On the client's own FIRST render (used by React for hydration diffing), the lazy initializer runs synchronously and reads the REAL saved value immediately — so a returning user whose saved columns differ from `DEFAULT_COLS` gets a server render showing default columns and a client first-render showing their saved columns: a genuine hydration mismatch, not just a one-tick flicker.

**MANDATORY: do not use a `localStorage`-reading lazy `useState` initializer for any value that determines rendered output of a component that is also server-rendered. Use the "mounted guard" pattern instead:**
```tsx
// ✅ CORRECT: initialize with the SSR-safe default; restore the real value only after mount
const [visibleCols, setVisibleCols] = useState(DEFAULT_COLS); // matches server exactly
const didRestoreRef = useRef(false);

useEffect(() => {
  const saved = safeGetJSON('members_visible_cols', DEFAULT_COLS);
  didRestoreRef.current = true;
  setVisibleCols(saved); // runs post-mount, after hydration is already complete — no mismatch
}, []);

useEffect(() => {
  if (!didRestoreRef.current) return; // skip the save-effect's first run (would re-save DEFAULT_COLS over the real saved value)
  localStorage.setItem('members_visible_cols', JSON.stringify(visibleCols));
}, [visibleCols]);
```
1. **Never read `localStorage` inside a `useState` lazy initializer for a value whose render output must match between server and client** — the lazy initializer executes during the client's first render (the one hydration diffs against), not after mount, so it produces a genuine SSR/CSR mismatch, distinct from the `useEffect`-after-mount flicker case described above.
2. **Gate the corresponding save-effect** on a "have we restored yet" ref/flag so it doesn't fire on mount with the still-default value and clobber the real saved value before the restore effect runs.
3. **This applies specifically when the component itself is rendered during SSR** (e.g. a page component, not something gated entirely behind a client-only dynamic import with `ssr: false`) — a component that truly never renders server-side doesn't have this hazard, but most page-level list/table components do render server-side by default in the App Router.

### Never Store Files/Binary in sessionStorage or localStorage (MANDATORY)

> 🔴 **Ticket #1650:** Storing a 25 MB audio file as base64 in `sessionStorage` threw `QuotaExceededError` (quota is ~5–10 MB per origin). The catch block surfaced a generic `ファイルの準備中にエラーが発生しました` to users. A prior "fix" (#1649) addressed MIME validation but never touched the quota issue.

**MANDATORY when transferring files (audio, video, images, PDFs) between pages:**
- **Never `FileReader` → base64 → `sessionStorage.setItem`** — base64 inflates size ~33%, and any file above ~3–5 MB risks `QuotaExceededError` in Safari/Chrome mobile
- **Use an in-memory module (single-slot object)** to hold the `File` reference across client-side navigations; the `File` object itself is lightweight (just a handle into the OS file)
- Only use `sessionStorage` for small serializable metadata (filename, MIME type, size, flags) — never the file bytes
- If the file must survive a full page reload, upload it to the server first and store only the upload ID/URL in `sessionStorage`

```typescript
// ✅ CORRECT: src/utils/pendingAudio.ts — in-memory single-slot
let pending: { file: File; mimeType: string } | null = null;
export const setPendingAudio = (file: File, mimeType: string) => { pending = { file, mimeType }; };
export const getPendingAudio = () => pending;
export const clearPendingAudio = () => { pending = null; };

// src/app/stt/page.tsx
setPendingAudio(file, inferMimeType(file));
router.push('/convert/loading');

// src/app/convert/loading/page.tsx
const entry = getPendingAudio();
if (!entry) { router.replace('/stt'); return; }
const formData = new FormData();
formData.append('file', entry.file, entry.file.name);
const res = await fetch('/api/stt', { method: 'POST', body: formData });
clearPendingAudio();

// ❌ WRONG: base64 in sessionStorage — QuotaExceededError on files > ~5 MB
const base64 = await fileToBase64(file);
sessionStorage.setItem('pending_audio', base64); // throws on large files
```

**Tradeoff acknowledged**: In-memory transfer is lost on hard reload. That's acceptable for single-step flows (upload → convert → result). If you need reload-survival, upload eagerly and pass an ID.

### Preserve Original Filename Through File Transformations (MANDATORY)

> 🔴 **Ticket #1641:** A home-page audio pre-conversion feature (WAV/M4A → MP3) replaced the original `File` with a converted `File`, and stored the converted filename (`test_audio.mp3`) as `original_filename` in the DB. Users could no longer identify their upload in the file list. Pre-existing uploads (before pre-conversion) correctly showed their original names — confirming the regression.

**MANDATORY when a file passes through any client-side transformation (convert, compress, resize, rename):**
- **Capture the user's uploaded filename BEFORE transformation** and pass it as a separate `FormData` field (e.g., `original_filename`) alongside the transformed file
- Server-side: when `original_filename` is present, prefer it over `file.name` for the DB `original_filename` and `file_format` (derived from its extension)
- Do NOT rely on `file.name` after `new File([...], 'converted.mp3', ...)` — the new name intentionally differs from the source

```typescript
// ✅ CORRECT: pass original filename alongside the converted blob
const originalName = file.name;                 // captured BEFORE conversion
const convertedBlob = await convertToMp3(file);
const formData = new FormData();
formData.append('file', convertedBlob, 'converted.mp3');
formData.append('original_filename', originalName); // server uses this for DB
await fetch('/api/scripts', { method: 'POST', body: formData });

// Server: src/app/api/scripts/route.ts
const originalFilename = formData.get('original_filename')?.toString() || file.name;
const fileFormat = originalFilename.split('.').pop()?.toUpperCase() || 'UNKNOWN';

// ❌ WRONG: converted filename overwrites original in DB
const convertedFile = new File([blob], 'converted.mp3', { type: 'audio/mpeg' });
formData.append('file', convertedFile); // original name is lost
```

### A Server-Side Cache Must Be Invalidated on Any Mutation of the Data It Caches (MANDATORY)

> 🔴 **Ticket #2743:** `facilityRepo.ts` kept a module-level `_searchCache` (TTL-based) of facility search results, including each facility's favorite status. Adding/removing a favorite wrote directly to the database but never touched `_searchCache` — so a user who favorited a facility and immediately returned to the search results (still within the TTL window) saw the old, stale favorite state until the cache naturally expired. This is a different failure from the in-memory-store field-loss bug above: the cache entry itself was internally consistent, it was simply never told that the underlying data had changed.

**MANDATORY for any server-side cache (TTL map, module-level object, in-memory index) that derives from mutable data:**
1. Identify every mutation path (create/update/delete endpoints, background jobs) that changes data the cache reflects, and invalidate (delete the relevant key, or clear the whole cache if per-key invalidation isn't tractable) as part of that same mutation — not on a timer alone.
2. A TTL is a fallback safety net for staleness you failed to invalidate explicitly, not a substitute for invalidating on write. Relying on TTL alone means every mutation has a stale-read window up to the TTL duration.
3. When the cache key is derived from query parameters (e.g. a search query + filters), a single mutation may invalidate many keys — prefer clearing the whole cache (or a scoped subset, e.g. "all entries for this facility ID") over trying to enumerate every possible affected key.
4. Write a regression test that performs the mutation, then immediately re-reads via the cached path, and asserts the fresh value is returned — a test that only checks the DB row after mutation (bypassing the cache) will not catch this class of bug.

### In-Memory Server-Side Store Updates Must Preserve All Existing Fields (MANDATORY)

> 🔴 **Ticket #2316:** `stt-worker.ts`'s `processJob` updated an in-memory `jobStore` (a `Map<string, JobRecord>`) by calling `jobStore.set(jobId, { status, result, ... })` — a full replacement without spreading the existing record. The initial `set` included `owner: session?.sub`; every subsequent progress update overwrote the record wholesale, dropping `owner`. The polling route then checked `job.owner === session.sub`, which always failed (owner was `undefined`), causing a permanent 403 regardless of whether the job actually belonged to the requester.

**MANDATORY when updating an entry in a server-side in-memory store (`Map`, module-level object, etc.):**

1. **Always spread the existing record before applying changes.** A `Map.set(key, newObj)` replaces the entire value — partial-update semantics only exist if you explicitly merge:
   ```typescript
   // ✅ CORRECT: merge into existing record to preserve all fields
   const existing = jobStore.get(jobId) ?? {} as JobRecord;
   jobStore.set(jobId, { ...existing, status: 'processing', progress: 50 });

   // ❌ WRONG: replaces the whole record — drops owner, timestamps, any field not listed here
   jobStore.set(jobId, { id: jobId, status: 'processing', progress: 50 });
   ```

2. **TypeScript does NOT catch this.** `Map.set` is typed as `set(key: K, value: V): this` — any `V`-shaped object is accepted. If `owner` is optional (`owner?: string`) TypeScript happily accepts a record with `owner` missing. The bug is compile-time invisible.

3. **Apply this to every mutation point**, not just the first — if `processJob` touches the store in 5 places, each must spread the existing record. A helper reduces risk:
   ```typescript
   function updateJob(id: string, patch: Partial<JobRecord>): void {
     const existing = jobStore.get(id);
     if (!existing) throw new Error(`Job ${id} not found`);
     jobStore.set(id, { ...existing, ...patch });
   }
   // Usage: updateJob(jobId, { status: 'done', result });
   ```

4. **Integration-test the full lifecycle** (create → process → read), not just individual mutations. A unit test that only tests `processJob` in isolation won't catch that `owner` from `createJob` is overwritten.

### Sync Full Record into Client State After Save (MANDATORY)

> 🔴 **Ticket #2061:** After a successful save, four `setCurrentCert({...})` calls copied only `id` and `self_payment_ratio` from the API response, dropping `cert_date`/`cert_valid_to`. Because those fields are declared optional on the state type, they silently became `undefined`; downstream `value ?? null` mapped them to `null`, and a checklist then showed **false-positive "missing" warnings** for fields that were actually saved in the DB. The bug only disappeared on a full page refresh (which re-fetched the complete row).

**MANDATORY when updating client state from a save/create response:**
1. **Map the FULL returned record, not a hand-picked subset.** Save/PUT/POST routes that return the persisted row give you every field — use it. Build one mapping helper (e.g. `toCertSummary(apiItem)`) and reuse it in *all* save paths so no field is dropped.
   ```tsx
   // ✅ CORRECT: single mapper preserves every field the UI later reads
   function toCertSummary(item: CertApiItem): CurrentCertSummary {
     return {
       id: item.id,
       self_payment_ratio: item.self_payment_ratio,
       cert_date: item.cert_date,          // ← do not omit
       cert_valid_to: item.cert_valid_to,  // ← do not omit
     };
   }
   setCurrentCert(toCertSummary(certJson.item));

   // ❌ WRONG: partial copy drops optional fields → undefined → false-positive "missing"
   setCurrentCert({ id: certJson.item.id, self_payment_ratio: certJson.item.self_payment_ratio });
   ```
2. **Optional fields are a trap.** If a state field is optional (`cert_date?: string`), TypeScript will NOT flag a partial update that omits it — the bug is invisible at compile time. Audit every `setState({...})` call after a save for completeness.
3. **Don't rely on a refresh to "fix" stale state.** Client state must match the DB immediately after the save, because modals/checklists read it without a reload.
4. **Add a regression test** that saves, then (without refresh) opens the dependent UI and asserts the freshly-saved fields are reflected (e.g. not flagged as missing).

### A Debounced-Filter Auto-Search Effect Must Include EVERY Other Current Form Field, Not Just the Watched One (MANDATORY)

> 🔴 **Ticket #2639 (recurrence of Ticket #2623):** `FavoriteSearchLayer.tsx`'s auto-triggered search (`loadDefault`, fired by a `useEffect` watching only `debouncedFacilityType`) built its query from `debouncedFacilityType` alone and silently dropped the `keyword` the user had already typed and searched with — changing the type filter (or resetting it) replaced a keyword-scoped result set with an unfiltered one, with no indication anything was dropped. This is the identical shape as Ticket #2623, which fixed the same class of bug in the sibling `FacilitySearchModal.tsx` — the fix was not generalized to the other component that has the same debounced-filter + manual-search-button structure.

**MANDATORY whenever a component has (a) a manual "search" action that reads multiple form fields, AND (b) a separate auto-triggered effect that watches one debounced filter and re-searches automatically:**
1. **The auto-triggered query builder must read the SAME set of current form fields as the manual search builder** — every field the manual search includes, the auto-search must include too. Do not let the auto-search path re-derive its query from only the field it happens to be watching.
2. **The `useEffect` DEPENDENCY ARRAY should still list only the debounced field(s) that should trigger a re-search** (typically not the keyword, to avoid re-searching on every keystroke) — but the query **body** built inside that effect must read the *current* value of every other field (keyword included) via a ref or the latest state, not just its own dependency. Watching-fewer-fields and reading-fewer-fields are two different things; this bug is watching correctly but reading too little.
3. **Keep both query-builders' request shape (param names, page size) identical** — a divergent `page_size` between the manual and auto path (as also found in #2639) is the same root cause (two independent implementations of "build the search query") producing a second, smaller inconsistency.
4. **When a ticket fixes this pattern in one component, grep the codebase for every OTHER component with the same debounced-filter + manual-search-button shape** and apply the identical fix there in the same ticket — do not wait for Browser Test to find the sibling occurrence as a separate ticket (as happened here: #2623 fixed `FacilitySearchModal.tsx`, and the identical bug survived one more cycle in `FavoriteSearchLayer.tsx` before #2639 caught it).
5. **Regression tests**: type a keyword → change the debounced filter → assert the resulting request/query still includes the keyword; reset the filter to its default → assert the keyword is still included.

### Controlled `<select>` Option Values Must Match the Canonical Persisted Value — Normalize on Load (MANDATORY)

> 🔴 **Ticket #2096:** A rebuilt `Plan2Section.tsx` defined the period dropdown options with hiragana か (`'6か月'`), but existing DB rows store katakana ヶ (`'6ヶ月'`). Since か (U+304B) ≠ ヶ (U+30F6), the controlled `<select value={draft.period}>` found no `<option>` whose `value` equalled the loaded data, so it rendered the placeholder `'選択してください'` as if nothing were saved. Worse: if the user saved the form without manually re-selecting, the unmatched value was written back as `null` — **silent data loss**. The preview table (reading the raw DB column) showed `'6ヶ月'` correctly, making the mismatch visible only by contrast.

A controlled `<select>` shows the placeholder whenever its `value` matches **no** `<option value>` — exactly, byte-for-byte. Hardcoded option lists drift from persisted data via character-variant differences (hiragana vs katakana, full-width vs half-width, trailing spaces, `ヶ`/`ケ`/`か`/`カ`/`ヵ`), enum renames, or seed-data changes.

**MANDATORY for any controlled `<select>`/radio bound to persisted data:**
1. **Define option `value`s as the single canonical form that matches what the DB stores.** Pick the exact string the persistence layer (and any preview/print path) uses, and reuse one shared constant array for the options, the type, and validation — never retype the literals inline.
2. **Normalize server data when loading it into draft/form state**, so any historical variant maps onto a canonical option before it reaches `value`. Write an exported, **idempotent** normalizer and unit-test it:
   ```typescript
   // ✅ canonical katakana ヶ; idempotent; leaves non-month values ('1年') untouched
   export function normalizePeriodText(v: string | null): string | null {
     if (!v) return v;
     return v.replace(/([0-9０-９]+)\s*[かカヵケヶ]\s*月/g, '$1ヶ月');
   }
   // on load: setDraft({ period: normalizePeriodText(row.long_term_period_text) })
   ```
3. **Never let an unmatched value silently become `null` on save.** If the loaded value isn't in the option list, normalize it (preferred) or keep the original — do not overwrite with `null`/empty just because the `<select>` couldn't render it.
4. **Regression test:** seed draft state with the *real DB form* of the value (e.g. `'3ヶ月'`), render, and assert the `<select>` pre-selects it (not the placeholder); add a direct unit test of the normalizer's idempotency and pass-through of unrelated values.

### Multi-Select (Checkbox) CSV Values Must Render in Canonical Constant Order, Not Save-Time Insertion Order (MANDATORY)

> 🔴 **Ticket #2542 (③):** A checkbox group (e.g. `handrail_positions`/`step_positions`, options defined by `HOUSING_POSITION_OPTIONS = ['玄関','浴室','トイレ','廊下','居室','その他']`) saves the user's checked values as a CSV string in whatever order the user happened to check them. The edit view correctly rendered the checkboxes in constant order (since it iterates the constant array to build the checkbox list). The detail/read-only view, however, just split the saved CSV and rendered it as-is — so the displayed order matched the user's click order, not the reference spec's fixed order, and looked inconsistent between records.

**MANDATORY for any multi-select field persisted as CSV/joined string:**
1. **Never render a saved multi-value field in its raw stored order.** When displaying it (detail view, print view, summary), split the CSV and re-sort/re-filter it against the canonical option array's order before joining it back for display — e.g. `canonicalOrder.filter(opt => savedSet.has(opt))`.
2. **Do not change the canonical option constant's order or values to "fix" this** — the constant defines the correct display order; the bug is always in the read/render path re-using stored order instead of re-deriving it from the constant.
3. **Write this ordering helper once and reuse it** for every field that shares this CSV-checkbox-then-ordered-display shape, rather than re-implementing the sort inline per field.
4. **Regression test:** save a value with checks in a scrambled order (e.g. check `その他` before `玄関`) and assert the detail view still renders them in the constant's declared order.

### Round-Trip Every Persisted Field — Read the Real DB Field, and Don't Let an Omitted PUT Field Null It (MANDATORY)

> 🔴 **Ticket #2093:** The 第2表 preview's 保険給付対象 column always showed `-`. Two compounding causes: (1) `isInsuranceCovered()` used a **proxy** ("is this service type mapped in master?") instead of the actual DB column, because `insurance_target` ('Y'/'N'/null) was returned by the API but **missing from the `Service` TypeScript interface**, so the value never reached the component. (2) The save `PUT` omitted `insurance_target`, while `updateService` wrote `insurance_target = ? (?? null)` **unconditionally** — so every save silently NULL-overwrote a value the form never round-tripped.

**MANDATORY when a field is persisted in the DB:**
1. **Render decisions from the real persisted field, never a substitute/derived proxy.** If the column exists (`insurance_target`), the interface must declare it and the component must read it directly (`svc.insurance_target === 'Y'`) — do not re-derive truth from an unrelated mapping.
2. **Add the field to the TS interface AND every mapper** (`makeServiceDraft`, API row → draft). A field absent from the interface is a field that silently can't reach the UI — TypeScript won't warn because nothing references it.
3. **Round-trip every field the write path touches.** If the `UPDATE`/`INSERT` writes a column unconditionally (`col = ? ?? null`), the request body MUST include the current value, or the write nulls it on every save. Either send all persisted fields back, or make the handler patch only provided keys (`COALESCE`/omit-if-undefined) — but be explicit, never accidental.
4. **Regression test:** assert the column drives the UI (`Y`→○, `N`/`null`→`-`), and add a save-flow test asserting the field is included in the PUT body so it isn't NULL-overwritten.
5. **When a file has multiple similar-shaped save handlers, diff them against each other, not just against the DB schema** (Ticket #2765): an intake form's `onSaveIntake` PUT omitted `last_name`/`first_name` from its body — the shared validator then filled them with its default empty values, silently blanking the name on save. The sibling `onSaveInsurance` handler **in the same file** correctly included the equivalent identity fields. When writing or reviewing a save handler, find its nearest sibling handler (same file, same entity, same shared validator) and confirm every field the sibling includes is also present here — an inconsistency between two handlers that call the same validator is a strong signal one of them is missing a field, not that the field is optional.

### Status/Label/Option Constants — One Source of Truth That Matches the Data Model's Actual Values (MANDATORY)

> 🔴 **Tickets #2086, #2089:** Two bugs from status/label strings duplicated away from the canonical map. **#2086:** the 契約完了 confirmation dialog hardcoded `"...「利用中」になり..."` — the old 2-state label — instead of reading `CONTRACT_STATUS_LABELS.service_pending` ("契約済み（サービス待機）"), so the dialog described the wrong target state even though the transition itself was correct. **#2089:** `isReadOnlyPlanStatus()` gated read-only on `'confirmed'`/`'archived'`, but the data model's confirmed state is actually `'active'` (`CARE_PLAN_STATUS_LABELS: active → 確定`); so confirmed plans were treated as editable and showed an `編集` button + full edit form.

When a status/label/option set already exists as a central constant (a `*_LABELS` map, a status union type, an options array), it is the **single source of truth**. Hardcoding a duplicate string or gating on a stale value is the recurring root cause here.

**MANDATORY:**
1. **Never hardcode a status label in UI text.** Read from the central map (`CONTRACT_STATUS_LABELS[status]`, `CARE_PLAN_STATUS_LABELS[status]`). Dialogs, badges, toasts, and table cells all derive from the same map so a future rename propagates automatically.
2. **Gate behavior on the actual enum values the data model uses, not assumed/legacy ones.** Before writing `status === 'confirmed'`, confirm what the persisted/confirmed value really is (here `'active'`). Grep the status union type and the label map to enumerate the real members; build gating predicates (`isReadOnlyPlanStatus`) from that list.
3. **When a status system changes (2-state → 4-state, rename), sweep every consumer in the same change** — dialog copy, gating predicates, badges, filters — guided by the central type/map, not by memory.
4. **Regression test the actual value.** If `'active'` is the confirmed state, the test must assert read-only behavior for `'active'` (the original tests only covered `'confirmed'`/`'archived'` and so passed over the bug). Assert dialogs contain the central-map label and not the old literal.

### Lifecycle Forms Must Render the Full Action Set, and Save ≠ Confirm (MANDATORY)

> 🔴 **Ticket #2090:** The care-plan 下書き (draft) form rendered only `キャンセル`/`保存`, and that single `保存` did POST + `/confirm` in one shot. So there was **no way to save a draft without finalizing it**, and the spec's `確定`, `プレビュー`, `削除` buttons were entirely missing — the user could never deliberately keep something as a draft, nor preview/delete it.

When a record has a draft→confirmed lifecycle, the form must expose each lifecycle action as a **distinct** control, and a plain save must not secretly finalize.

**MANDATORY:**
1. **Separate 一時保存 (save draft, no status change) from 確定 (save + finalize/confirm).** Refactor into one core routine parameterized by intent (`savePlan(confirmAfter: boolean)`) so the two share serialization but differ only in whether they call `/confirm`.
2. **Render every lifecycle action the spec lists** (`一時保存` / `プレビュー` / `確定` / `削除`), each with its own stable `data-testid`. Show status-gated actions only in their valid context (e.g. `確定`/`削除` only for `creatingNewVersion || status==='draft'`).
3. **Give each action its own in-flight flag** (`saving` vs `confirming`) so labels (保存中…/確定中…) and disabled states don't conflate two operations.
4. **Regression test each button's effect:** `一時保存` POSTs without `/confirm`, `確定` POSTs then `/confirm`, `プレビュー` triggers print, `削除` opens the delete modal (or discards an unsaved new draft locally).

### URL Query Params for Tab State

> 🔴 **Ticket #845:** Tab state in `useState` is lost on back navigation.

Use `useSearchParams()` for tab state. Wrap in `<Suspense>`. Use `<Link>` for tab switching (enables browser history). Never `router.back()` — use explicit `<Link>`.

For form data persistence across navigation, use `sessionStorage`.

---

## TypeScript Patterns

### Record/Mapped Type Sync

> 🔴 **Tickets #557, #959, #1096:** Adding enum member without updating all `Record<Type, ...>` usages → build error.

After adding enum/union members: `grep -rn "Record<EnumType" src/` and update ALL locations including switch-case, maps, and test counts.

### SPA Hash Routing Tab List

> 🔴 **Ticket #550:** New tab not in `VALID_TABS` → falls back to default → 20 test failures.

Always sync `VALID_TABS` with actual tab components when adding tabs.

### Date String Parsing

> 🔴 **Ticket #734:** `new Date('2026-1-5T00:00:00')` → Invalid Date.

Use `split('-')` + `parseInt()` for reliable parsing. Never pass user-input dates directly to `new Date()`.

### `as const` with `useState`

> 🔴 **Ticket #690:** `useState(PERIODS[0])` with `as const` narrows to literal type.

Always: `useState<string>(PERIODS[0])` — explicit type annotation.

### Env Var Fallback for CI

> 🔴 **Ticket #744:** `process.env.NEXT_PUBLIC_*` is `undefined` in CI.

All `NEXT_PUBLIC_*` vars must have fallback: `process.env.VAR || 'default'`.

### Read Env Vars at Request Time — Never Hardcode Keys, Never Read at Module Scope

> 🔴 **Tickets #847, #848:** Module-level `const API_KEY = process.env.KEY!` captures undefined at import time.
> 🔴 **Tickets #963, #972, #991:** Hardcoded API keys committed directly in source code (no env var at all).

Never hardcode an API key/secret literal in source — always source it from `process.env`. Read the env var inside the function body (request time), not at module scope. Validate presence. Check API business-level response codes too. Exception: the OpenAI key, which follows the dedicated pattern in `ai_api_guide.md`.

```typescript
export async function fetchData() {
  const apiKey = process.env.TOUR_API_KEY;
  if (!apiKey) {
    logger.warn('TOUR_API_KEY not set');
    throw new Error('TOUR_API_KEY not set');
  }
  // ...
}
```

---

## Dev/Production Environment

- `NEXT_PUBLIC_` prefix → exposed to browser. All others → server-only (injected via `process.env`).

---

# Part 5: Google Analytics (GA4) — MANDATORY

All web projects MUST include GA4 tracking, but ONLY on production hosts. Dev/preview/local hosts MUST NOT fire GA.

### 🔴 Why Build-Time Env Vars (`NEXT_PUBLIC_*` / `NODE_ENV`) Cannot Gate GA (Tickets #1798, #1799)

A previous attempt used `if (process.env.NEXT_PUBLIC_GA_ENABLED !== 'false')` to disable GA on dev. **It silently failed and real user data continued to flow from dev for weeks.** Two facts the AI must internalize:

1. **`NEXT_PUBLIC_*` is inlined into the client bundle at `next build` time.** If the dev Coolify build does not pass `NEXT_PUBLIC_GA_ENABLED=false` at build time, the inlined value is `undefined`. `undefined !== 'false'` evaluates to `true`, so the gate is bypassed and GA loads. Setting the env var on the container at runtime does **nothing** — the client bundle was already built without it.
2. **`process.env.NODE_ENV` is forced to `'production'` by `next build` for both dev and prod deployments.** Any check like `if (process.env.NODE_ENV === 'production')` will be true on dev too. It is not a usable environment discriminator for Next.js client code.

**Conclusion:** The ONLY reliable way to gate GA per-environment in a Next.js app is **runtime detection of `window.location.hostname`** inside a `'use client'` component. Do not use `NEXT_PUBLIC_*` flags. Do not use `NODE_ENV`. Do not use compile-time conditions.

### Setup — Runtime Hostname Whitelist (MANDATORY)

**1. Create a dedicated client component `src/components/GoogleAnalytics.tsx`:**

```tsx
'use client';

import Script from 'next/script';
import { useEffect, useState } from 'react';

// 🔴 Update this list to match the actual production domain(s) for this project.
// EVERY other host — dev IPs, dev subdomains, localhost, preview URLs — must NOT match.
const PRODUCTION_HOSTS = ['www.minnanocare.jp', 'minnanocare.jp'];

const GA_MEASUREMENT_ID = 'G-3422CMV4Q0';
const GTM_ID = 'GTM-KHJ7FZ46'; // optional, omit the GTM <Script> if the project does not use GTM

export default function GoogleAnalytics() {
  const [isProductionHost, setIsProductionHost] = useState(false);

  useEffect(() => {
    // Runs only in the browser, after hydration. SSR/initial-render path returns null.
    if (typeof window !== 'undefined') {
      setIsProductionHost(PRODUCTION_HOSTS.includes(window.location.hostname));
    }
  }, []);

  if (!isProductionHost) return null;

  return (
    <>
      <Script
        src={`https://www.googletagmanager.com/gtag/js?id=${GA_MEASUREMENT_ID}`}
        strategy="afterInteractive"
      />
      <Script id="ga4-init" strategy="afterInteractive">
        {`
          window.dataLayer = window.dataLayer || [];
          function gtag(){dataLayer.push(arguments);}
          gtag('js', new Date());
          gtag('config', '${GA_MEASUREMENT_ID}');
        `}
      </Script>
      {/* Optional: only if the project uses GTM in addition to GA4 */}
      <Script id="gtm-script" strategy="afterInteractive">
        {`(function(w,d,s,l,i){w[l]=w[l]||[];w[l].push({'gtm.start':new Date().getTime(),event:'gtm.js'});var f=d.getElementsByTagName(s)[0],j=d.createElement(s),dl=l!='dataLayer'?'&l='+l:'';j.async=true;j.src='https://www.googletagmanager.com/gtm.js?id='+i+dl;f.parentNode.insertBefore(j,f);})(window,document,'script','dataLayer','${GTM_ID}');`}
      </Script>
    </>
  );
}
```

**2. In `app/layout.tsx`, render the component — do NOT inline any GA/GTM `<Script>` tags:**

```tsx
import GoogleAnalytics from '@/components/GoogleAnalytics';

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="ja">
      <body>
        <GoogleAnalytics />
        {children}
      </body>
    </html>
  );
}
```

### Rules (MANDATORY)
- GA4 Measurement ID: `G-3422CMV4Q0` (shared across all projects unless project specifies its own)
- GA/GTM `<Script>` tags MUST live inside `'use client'` `GoogleAnalytics.tsx`. **Never inline them in `layout.tsx`** — `layout.tsx` is a Server Component and cannot do runtime hostname detection.
- Use `next/script` with `strategy="afterInteractive"` (no performance impact)
- Do NOT use `dangerouslySetInnerHTML` — use `{``}` children syntax
- Do NOT add a `NEXT_PUBLIC_GA_ENABLED` env var or any other build-time gate — they don't work (see "Why" section above)
- Do NOT use `process.env.NODE_ENV` to gate GA — it is `'production'` on dev builds too
- Default state is **disabled**. The hostname check must EXPLICITLY include the production host to enable GA; an empty/unknown `PRODUCTION_HOSTS` list means GA never fires
- If `app/layout.tsx` already has inline GA/GTM scripts, **remove them** and replace with `<GoogleAnalytics />`

### Required Regression Tests
- `src/test/components/GoogleAnalytics.test.tsx` (jsdom): override `window.location.hostname` with `Object.defineProperty(window, 'location', …)` and assert:
  - On a production host: 3 `<script>` tags rendered (loader, ga4-init, gtm-script if used)
  - On dev IP / dev subdomain / `localhost` / empty string: **zero** `<script>` tags rendered
- `src/test/app/layout-ga-disable.test.ts`: text-grep `layout.tsx` to assert it does NOT contain `googletagmanager.com`, `google-analytics`, `NEXT_PUBLIC_GA_ENABLED`, `gtag(`, or any `isGaEnabled` flag — this guards against a future regression that re-inlines GA in the server component.

### How to Verify the Fix
1. Deploy to dev → open DevTools Network tab → filter by `google` → reload the page.
2. Expected: **zero** requests to `googletagmanager.com` or `google-analytics.com`. `window.gtag` and `window.dataLayer` are `undefined`.
3. Deploy to prod (or set `localhost` as a temporary PRODUCTION_HOST in a local check) → expected: GA scripts load, `window.gtag` is a function, `dataLayer` accumulates events.

---

# Part 6: API Route Dynamic Rendering

> 🔴 **Ticket #619:** Missing `force-dynamic` → "Dynamic server usage" build error.

```typescript
export const dynamic = 'force-dynamic'; // First line of ALL API Route files
import { NextResponse } from 'next/server';

export async function GET() {
  try {
    // ... cookies(), headers(), DB queries, external API fetches
  } catch (error) {
    console.error(`[${new Date().toISOString()}] [ERROR]`, error);
    return NextResponse.json({ error: 'Internal server error' }, { status: 500 });
  }
}
```

## Top-Level try-catch Around the ENTIRE Handler (MANDATORY)

> 🔴 **Ticket #1744:** Protected routes returned a static plain-text `Internal Server Error` (with the same ETag on every request — a sure sign Next.js's built-in 500 page is being served) instead of the route's JSON error. Cause: `requireSession()` ran **before** the `try` block, and `decodeURIComponent` / `verifyJwt` threw on malformed cookies. The exception escaped the handler and Next.js returned its generic 500. The handler's own catch block never ran, so error logging and user-friendly JSON responses both vanished.

**MANDATORY for every API route handler:**

- **The `try` block MUST be the first statement inside the handler function body**, wrapping every other call — including `requireSession()`, `cookies()`, `decodeURIComponent()`, `verifyJwt()`, DB calls, and external fetches.
- The `catch` MUST always return `NextResponse.json({ error: '<message>' }, { status: 500 })`. Never throw, never return plain text. JSON-only error responses keep client error handling consistent.
- Apply the same pattern to `middleware.ts` — wrap its entire body in try-catch, and on exception either redirect protected pages to `/login` or return a JSON 401 for protected API paths.

```typescript
// ✅ CORRECT: try wraps everything, including requireSession
export async function GET(request: NextRequest) {
  try {
    const session = await requireSession(request); // can throw on malformed cookie
    if (!session) {
      return NextResponse.json({ error: 'Unauthorized' }, { status: 401 });
    }
    await initDb();
    const pool = getPool();
    const [rows] = await pool.query<RowDataPacket[]>('SELECT ...');
    return NextResponse.json({ items: rows });
  } catch (error) {
    logger.error('GET /api/residents failed', error);
    return NextResponse.json({ error: 'データベースエラーが発生しました' }, { status: 500 });
  }
}

// ❌ WRONG: requireSession outside the try → throws into Next.js's generic 500 page
export async function GET(request: NextRequest) {
  const session = await requireSession(request); // throws on bad cookie → plain-text 500
  try {
    // ... handler logic
  } catch (error) {
    return NextResponse.json({ error: '...' }, { status: 500 });
  }
}
```

**Diagnostic signature:** if every error response body is the exact literal `Internal Server Error` (21 bytes, `Content-Type: text/plain`, identical `ETag` on each request), the throw is escaping the handler. Move the `try` outward.

## Auth Guard MUST Run BEFORE Any DB Query (MANDATORY)

> 🔴 **Ticket #1757:** Refactored `[id]` route handlers (`/api/residents/[id]`, `/api/elderly/[id]`, `/api/interviews/[id]`, plus nested `/api/residents/[id]/assessments`, `/api/residents/[id]/care-plans`) returned `404 not found` for **unauthenticated** requests because the DB lookup ran first. The collection endpoints correctly returned `401` because they called `requireSession` first. The mismatch leaked existence information (an attacker could distinguish "exists but unauthorized" from "missing" by status code) and confused all auth-aware clients that special-case 401.

**MANDATORY for every protected route handler — collection AND `[id]` AND nested:**

- `requireSession()` (or your equivalent) MUST be the **first call inside the `try` block**, before any `pool.query` / `pool.execute` / DB repository call.
- The 401 short-circuit means an unauthenticated caller never reaches the DB — protects against incidental information leaks AND saves a DB round-trip.
- For nested resources (`/api/residents/[id]/assessments`), the auth check belongs at the top of every method (GET, POST, PUT, DELETE), not just GET.

```typescript
// ✅ CORRECT: auth FIRST, DB query SECOND
export async function GET(request: NextRequest, { params }: { params: { id: string } }) {
  try {
    const session = await requireSession(request);
    if (!session) return NextResponse.json({ error: 'Unauthorized' }, { status: 401 });

    const resident = await getResidentById(Number(params.id));
    if (!resident) return NextResponse.json({ error: '入所者が見つかりません' }, { status: 404 });
    return NextResponse.json({ item: resident });
  } catch (error) {
    logger.error('GET /api/residents/[id] failed', error);
    return NextResponse.json({ error: 'データベースエラーが発生しました' }, { status: 500 });
  }
}

// ❌ WRONG: DB query runs first → unauthenticated gets 404 instead of 401
export async function GET(request: NextRequest, { params }: { params: { id: string } }) {
  try {
    const resident = await getResidentById(Number(params.id));     // ⚠ no auth yet
    if (!resident) return NextResponse.json({ error: '...' }, { status: 404 });
    const session = await requireSession(request);                  // ⚠ too late
    if (!session) return NextResponse.json({ error: '...' }, { status: 401 });
    return NextResponse.json({ item: resident });
  } catch (error) { ... }
}
```

**Regression test pattern** — assert BOTH (1) unauthenticated request returns 401 AND (2) the DB mock was NOT called. Pre-seeding the DB mock with `mockResolvedValueOnce([[], []])` and then asserting `mockExecute` / `mockQuery` was NOT invoked proves the auth guard short-circuited before the DB.

## Every State-Changing Route Needs `assertSameOrigin` (CSRF), Not Just Auth/Password Routes (MANDATORY)

> 🔴 **Ticket #2505 (`[CODE REVIEW]`):** `POST`/`DELETE` (notes add/delete) and a member-write `PATCH` endpoint relied only on session-cookie auth (`requireApiRole`) and never called this codebase's own `assertSameOrigin` CSRF guard, even though `src/lib/auth/csrf.ts` already existed and was already used by the password routes. The member-write path is especially sensitive because it can trigger destructive account actions (suspend/withdrawal) against the shared prod-RDS `SOURCE_DB`. The fix also surfaced a second bug: the shared error mapper (`toErrorResponse`) had no case for the guard's thrown `CsrfError`, so a blocked cross-origin request fell through to a generic `500` instead of `403` — silently defeating the fail-closed intent until this was caught in review.

**MANDATORY**: `assertSameOrigin` from the PRE-BUILT `src/lib/auth/csrf.ts` (see the Template Repository Boilerplate table) is not an auth-feature-only concern — call it as the **first statement** of **every** `POST`/`PUT`/`PATCH`/`DELETE` handler in the app, on every resource, not only `/api/auth/password/*`. Read-only `GET` handlers are exempt.

1. **Every mutating route handler**: `const csrf = assertSameOrigin(request); if (!csrf) return NextResponse.json({ error: 'Forbidden' }, { status: 403 });` (or `try { assertSameOrigin(request) } catch { return 403 }` if your copy of the util throws `CsrfError` — check the actual signature in `src/lib/auth/csrf.ts` before assuming which form it uses) — before any session check or DB query.
2. **If the project funnels errors through a shared mapper** (an `apiGuard`/`toErrorResponse`-style helper that turns thrown errors into HTTP responses), grep that mapper for an explicit `CsrfError` (or whatever error class `assertSameOrigin` throws) branch returning `403`. A CSRF guard that throws into a generic `catch → 500` is not fail-closed in practice — the caller sees a server error instead of a clean rejection, and worse, a mapper bug here can silently mask that the guard fired at all.
3. **When adding a NEW mutating route to an existing resource** (e.g. a `notes` sub-route, a bulk-action endpoint), audit sibling routes on the same resource for whether they already call `assertSameOrigin` — a guard present on `POST /notes` but absent on `DELETE /notes` or the parent resource's `PATCH` is the exact shape of this bug.
4. **🔴 A per-resource sibling audit is NOT enough — do a full-codebase sweep before marking any CSRF-related ticket done (Ticket #2642):** this exact gap recurred after #2505 in a **different, unrelated set of resources** (`admin-users`, `content/*`) — the missing guard was not on a sibling of a route someone was already looking at, it was on a whole other route family nobody happened to touch. Auditing only "this resource's siblings" misses that. Before closing out any ticket that adds/reviews `assertSameOrigin` coverage:
   - Run one grep across the **entire** `src/app/api/` tree for every `export async function POST|PUT|PATCH|DELETE` handler.
   - Cross-check that list against a grep for `assertSameOrigin` call sites — any mutating handler not in the second list is a gap, regardless of which resource/feature area it belongs to.
   - Treat this as a whole-codebase invariant to re-verify, not a checklist item scoped to "the resource I'm currently editing".

```typescript
// ✅ CORRECT: CSRF guard first, before auth or DB — applies to any mutating route, not just password ones
import { assertSameOrigin } from '@/lib/auth/csrf';

export async function DELETE(request: NextRequest, { params }: { params: { id: string } }) {
  try {
    assertSameOrigin(request);                 // throws CsrfError on mismatch — check first
    const session = await requireApiRole(request, 'admin');
    if (!session) return NextResponse.json({ error: 'Unauthorized' }, { status: 401 });
    // ... DB delete ...
  } catch (error) {
    if (error instanceof CsrfError) {
      return NextResponse.json({ error: 'Forbidden' }, { status: 403 });   // NOT the generic 500 branch
    }
    logger.error('DELETE /api/inquiries/[id]/notes failed', error);
    return NextResponse.json({ error: 'Internal Server Error' }, { status: 500 });
  }
}
```

**Regression test pattern:** for every mutating route, add a test that sends a request with a mismatched/missing `Origin`/`Referer` header and asserts `403` (not `401`, not `500`); keep a same-origin test asserting the normal success path still works. Set `NEXTAUTH_URL` (or whatever env the guard's expected-origin derivation uses) in `jest.config.js` so tests' request origin matches what the guard expects.

## Cap Request Body Size BEFORE Parsing, Not After (MANDATORY for Any Route Accepting Large Text/base64 Fields)

> 🔴 **Ticket #2576 (`[CODE REVIEW]`):** `PATCH /api/settings` stored `body.cover_image` (a base64 data-URL string) straight into a `LONGTEXT` column with no length cap at all — an authenticated user could send a multi-hundred-MB payload that Next.js would buffer fully into memory and then write to the DB uncapped.
>
> 🔴 **Ticket #2577 (`[CODE REVIEW]`, same route, follow-up review after #2576's fix):** the fix for #2576 added a length check on the STRING returned by `request.json()` — but by the time that string exists, `request.json()` has already read and buffered the entire request body into memory. A 2MB string-length cap does nothing to stop a caller who sends a 500MB body; the OOM/DoS the cap was meant to prevent happens during parsing, before the check ever runs.

**Root cause in both tickets: the Next.js App Router has NO built-in request body size limit** (unlike the old Pages Router's `bodyParser.sizeLimit`). Any route that accepts a large field (base64 images, file content, long free-text) must enforce a size cap on the RAW BYTES of the incoming request, before `request.json()` / `request.text()` fully buffers it — a post-parse `string.length` check only validates a body that has already been fully loaded into memory.

**MANDATORY for any mutating route handler that can plausibly receive a large body** (base64 fields, arbitrary-length text, file uploads not routed through S3/presigned URLs):

1. **Check `Content-Length` first, before touching the body at all.** If the header is present and exceeds your limit, return `413` immediately without calling `request.json()`/`request.text()`:
   ```typescript
   const MAX_BODY_BYTES = 2 * 1024 * 1024 + 4096; // payload cap + small margin for JSON/base64 framing overhead

   const contentLength = request.headers.get('content-length');
   if (contentLength && Number(contentLength) > MAX_BODY_BYTES) {
     return NextResponse.json({ error: 'Payload too large' }, { status: 413 });
   }
   ```
2. **`Content-Length` can be absent or spoofed (chunked transfer encoding), so also bound the actual stream read** — read `request.body` (a `ReadableStream`) chunk-by-chunk, aborting once the accumulated byte count exceeds the limit, instead of calling `request.json()` directly:
   ```typescript
   async function readBodyBounded(request: NextRequest, maxBytes: number): Promise<string> {
     const reader = request.body?.getReader();
     if (!reader) return '';
     const chunks: Uint8Array[] = [];
     let total = 0;
     while (true) {
       const { done, value } = await reader.read();
       if (done) break;
       total += value.byteLength;
       if (total > maxBytes) {
         throw new PayloadTooLargeError();
       }
       chunks.push(value);
     }
     return Buffer.concat(chunks.map((c) => Buffer.from(c))).toString('utf-8');
   }
   ```
   Catch the bounded-read error and return `413` — never let it fall through to the generic `500` branch.
3. **Keep the post-parse field-length / MIME-prefix validation too** (e.g. `data:image/*` whitelist) — it's still needed for value-format correctness, but it is a secondary check, not the primary defense. The primary defense is step 1/2, which runs BEFORE the value exists as a JS string.
4. **Prefer not storing large binary content inline at all** — route file/image uploads through S3 (or equivalent object storage, see the RAG ingest service's `generate_presigned_upload` pattern) and store only a URL/key in the DB. A byte cap on inline base64 storage is a mitigation, not the ideal architecture, for anything larger than a small avatar/cover-image field.

**Regression test pattern:** add a test asserting a request with `Content-Length` above the cap returns `413` without any `UPDATE`/`INSERT` executing (assert the DB mock was NOT called); add a second test for the no-`Content-Length`/streamed-body case reaching the same `413` outcome once the bounded reader trips.

## All HTTP Methods Must Survive Route Refactors (MANDATORY)

> 🔴 **Ticket #1754:** A session-validation refactor of `/api/care-managers/me/facility/route.ts` removed 47 lines, including the entire `GET` handler. Only `PUT` remained. Every UI call to `GET /api/care-managers/me/facility` started returning `405 Method Not Allowed` with an empty body. The bug was invisible until the UI hit the route at runtime — there was no compile error, no test failure, and the diff looked like a straightforward refactor.

**MANDATORY when refactoring an API route file:**

1. **Before editing**, list every exported handler in the file: `grep -E '^export async function (GET|POST|PUT|PATCH|DELETE|OPTIONS)' <file>`.
2. **After editing**, run the same grep — the set of handlers must be unchanged (or have explicit additions). If a method disappeared, restore it or document the removal in the commit message.
3. **Refactors that change >30% of the file's lines** require a sanity-check test per method asserting it still returns a non-405 status for a well-formed authenticated request.
4. **Symptom of regression:** the route returns `405 Method Not Allowed` with an empty body. That status is Next.js's automatic response when no handler is exported for the requested verb — it is never produced by user code, so seeing it in logs means a handler is missing.

```typescript
// ✅ Method-set test (one per route file) — catches drop-on-refactor
import * as route from '@/app/api/care-managers/me/facility/route';
it('exports all expected HTTP methods', () => {
  expect(typeof route.GET).toBe('function');
  expect(typeof route.PUT).toBe('function');
  // explicitly NOT including DELETE — document the omission
});
```

## Deleting a Static Route Under a Dynamic Segment Causes 405 (MANDATORY — Ticket #2362)

> 🔴 **Ticket #2362:** `src/app/api/interviews/stt/route.ts` (a static POST endpoint) was deleted during a refactor. The path `/api/interviews/stt` was then absorbed by the adjacent `src/app/api/interviews/[id]/route.ts` — Next.js App Router matches static segments before dynamic ones, but once the static file is gone, `stt` is treated as an `[id]` value. Since `[id]` only exported GET/PUT/DELETE, every POST to `/api/interviews/stt` returned `405 Method Not Allowed` with `Allow: DELETE, GET, HEAD, OPTIONS, PUT`. A GET to that path returned `{"error":"IDが不正です"}` — confirming `stt` was parsed as a dynamic ID.

**MANDATORY when deleting or moving a static route file that lives under a directory that also contains a dynamic `[id]` route:**

1. **Before deleting**, run `grep -r '<path-to-endpoint>' src/` to check if any client still calls the old URL. If callers exist, the route must stay or be replaced with a re-export.
2. **Never remove a static route file without confirming all callers have been updated.** A "remove unused endpoint" cleanup is only safe after every caller is confirmed removed or re-pointed to the new path.
3. **If the static route must be removed but callers remain, add a thin re-export until all callers migrate:**
   ```typescript
   // src/app/api/interviews/stt/route.ts — temporary re-export bridge
   export { POST } from '../stt/jobs/route';
   ```
4. **Add a regression test asserting the static handler is exported** — this catches accidental deletion:
   ```typescript
   /** @jest-environment node */
   import * as sttRoute from '@/app/api/interviews/stt/route';
   it('POST /api/interviews/stt handler exists — not shadowed by [id]', () => {
     expect(typeof sttRoute.POST).toBe('function');
   });
   ```

## POST Responses Must Reflect the Actual DB Write — Re-SELECT, and Detect No-Op INSERTs (MANDATORY)

> 🔴 **Tickets #1809, #1810:** Two POST handlers returned responses that did not match what the DB actually did:
> - **#1810:** `POST /api/comments` returned `{id, user_id, facility_id, content}` — hand-assembled from the request body plus `insertId`. The DB-generated `created_at` / `updated_at` (`DEFAULT CURRENT_TIMESTAMP`) were never read back, so the POST response was missing two fields that `GET /api/comments` returns. Clients had to make a follow-up GET to learn the timestamp.
> - **#1809:** `POST /api/favorites` used `INSERT IGNORE`; on a UNIQUE-constraint collision MySQL silently set `affectedRows = 0`, but `addFavorite()` returned `void`, so the handler always returned `201 Created` — even when no row was inserted.

**MANDATORY for every POST/PUT handler that writes a row:**

1. **Re-SELECT the row after INSERT and return that.** Do not hand-assemble the response from the request body + `insertId`. Any column with a DB default (`created_at`, `updated_at`, generated/computed columns, server-side enum normalization) is absent from the request body — the only way to return it is to read the row back. Reuse the same `getXById()` the GET handler uses so POST and GET response shapes are byte-identical.
2. **The POST response shape MUST equal the GET response shape** for the same resource. If `GET /api/comments` returns `{id, user_id, facility_id, content, created_at, updated_at}`, then `POST /api/comments` returns the same key set. A client should never need a follow-up GET to obtain a field the server already has.
3. **Repository write functions MUST return the write outcome, never `void`.** Return `affectedRows` (or a `boolean` derived from it, or the inserted id). A function that swallows the result of `INSERT IGNORE` / `INSERT ... ON DUPLICATE KEY UPDATE` makes it impossible for the handler to tell "inserted" from "ignored duplicate".
4. **Map the write outcome to the correct HTTP status:**
   - New row inserted → `201 Created` with the re-SELECTed row.
   - `INSERT IGNORE` hit a UNIQUE constraint (`affectedRows === 0`) → `409 Conflict` with `{ error, ...identifying fields }`. (`200 OK` with the existing row is acceptable if the ticket explicitly asks for idempotent behavior — but never `201`, which lies about creating a resource.)
   - `UPDATE` matched no row → `404 Not Found`.

```typescript
// ✅ CORRECT: repo returns the outcome; handler re-SELECTs and branches on it
// src/lib/repositories/facilityFavoriteRepo.ts
export async function addFavorite(userId: number, facilityId: number): Promise<boolean> {
  const [res] = await pool.execute<ResultSetHeader>(
    'INSERT IGNORE INTO facility_favorites (user_id, facility_id) VALUES (?, ?)',
    [userId, facilityId],
  );
  return res.affectedRows > 0;          // true = inserted, false = duplicate ignored
}

// src/app/api/favorites/route.ts
const created = await addFavorite(session.userId, facilityId);
if (!created) {
  return NextResponse.json(
    { error: 'すでにお気に入りに登録されています', user_id: session.userId, facility_id: facilityId },
    { status: 409 },
  );
}
return NextResponse.json({ ok: true, user_id: session.userId, facility_id: facilityId }, { status: 201 });

// src/app/api/comments/route.ts — re-SELECT so created_at/updated_at are included
const { insertId } = await createComment({ user_id: session.userId, facility_id, content });
const row = await getCommentById(insertId);   // same fn the GET handler uses
return NextResponse.json(
  { item: row ?? { id: insertId, user_id: session.userId, facility_id, content } },
  { status: 201 },
);

// ❌ WRONG: response hand-assembled from request body — DB-generated fields missing,
//           and a duplicate INSERT IGNORE still reports 201
return NextResponse.json({ id: insertId, user_id, facility_id, content }, { status: 201 });
```

**Regression test pattern:**
- POST, then assert the response body key set `===` the GET response key set (must include `created_at` / `updated_at`). Mock the post-INSERT SELECT in the existing "creates" test so it doesn't break.
- POST the same unique payload twice: first call `201`, second call `409` (mock the repo to return `affectedRows: 0` on the second call).

---

## Confirm / Finalize / State-Transition Endpoints Must Guard Against Duplicate Transitions (MANDATORY)

> 🔴 **Ticket #2034:** `POST /api/elderly/{id}/assessments/{aid}/confirm` called `createSnapshot` (an unconditional `INSERT`) on every request. Calling it twice produced two snapshot rows with the **same** `source_id`, the same title (`2026-04-23 アセスメント`), and no version number — visually indistinguishable duplicates in the document archive. The sibling endpoint **care-plan confirm** correctly blocked re-confirmation (checked `status='draft'` → `403` on an already-confirmed plan), but the assessment confirm route was written without that guard. The inconsistency between the two confirm endpoints was the root cause.

Any endpoint that **promotes a record to a finalized/confirmed/published state** (confirm, finalize, submit, approve, archive, snapshot, publish) MUST be safe to call more than once. The UI's `res.ok` check passes for both `200` and `201`, so an idempotent re-confirm is handled gracefully by the client with no UI change.

**MANDATORY for every confirm/finalize/snapshot handler:**

1. **Before the state-changing `INSERT`/`UPDATE`, check whether the transition already happened.** Query for an existing snapshot/finalized row keyed by the natural identity of the source (e.g. `(user_id, document_type, source_id)`), or check the source's current status.
2. **Pick ONE of two duplicate-safe behaviors and apply it consistently with sibling endpoints:**
   - **Idempotent (recommended when a UI re-fires the action):** if the finalized row already exists, skip the `INSERT` and return the existing id with `200` + a marker (`{ duplicate: true, snapshot_id }`). Never `201` — that lies about creating a new resource.
   - **Reject (when re-confirmation is a user error):** return `403`/`409` exactly as the sibling endpoint does (e.g. care-plan confirm's `status='draft'` guard).
3. **Add a repository finder for the existence check** (e.g. `findSnapshotBySource(userId, documentType, sourceId)` returning the existing id or `null`) instead of inlining a raw query in the route.
4. **Audit sibling state-transition endpoints together.** When one confirm/finalize route exists, check every other one in the same domain — a guard present in one and absent in another is the exact shape of this bug.

```typescript
// ✅ CORRECT: idempotent confirm — check before INSERT
// src/lib/repositories/documentSnapshotRepo.ts
export async function findSnapshotBySource(
  userId: number, documentType: string, sourceId: number,
): Promise<number | null> {
  const [rows] = await pool.execute<RowDataPacket[]>(
    'SELECT id FROM document_snapshots WHERE user_id = ? AND document_type = ? AND source_id = ? LIMIT 1',
    [userId, documentType, sourceId],
  );
  return rows.length ? rows[0].id : null;
}

// src/app/api/elderly/[id]/assessments/[aid]/confirm/route.ts
const existing = await findSnapshotBySource(userId, 'assessment', sourceId);
if (existing !== null) {
  return NextResponse.json({ snapshot_id: existing, duplicate: true }, { status: 200 }); // no INSERT
}
const snapshotId = await createSnapshot(/* ... */);
return NextResponse.json({ snapshot_id: snapshotId }, { status: 201 });

// ❌ WRONG: unconditional INSERT on every call → unlimited duplicate snapshots
const snapshotId = await createSnapshot(/* ... */);
return NextResponse.json({ snapshot_id: snapshotId }, { status: 201 });
```

**Regression test pattern:** call confirm twice; assert the second call performs no `INSERT` and returns `200` + `{ duplicate: true }` with the same id; keep the original first-confirm `201` test (update mocks to account for the added existence-check query).

---

## Confirm / Finalize Must Apply the Status Transition Itself, Not Just Create a Side-Effect Record (MANDATORY)

> 🔴 **Ticket #2091:** `confirmCarePlan()` created the `document_snapshots` snapshot but **never updated the care_plan row** — it left `status` at `'draft'` and never set `is_current`. The snapshot succeeded (so the dialog reported "確定しました"), but after reload the "confirmed" plan still showed `作成中（下書き）` in history, while the previously-confirmed plan (`is_current=1`) reappeared as the main view. The UI (`CarePlanTab.tsx`) keyed confirmed/read-only on `status='active'` and picked the main view by `is_current`, so a confirm that didn't move those columns left the record stuck as a draft. A side effect succeeding is **not** the same as the state transition happening.

A confirm/finalize/approve/publish action's contract is the **status change** of the primary record. Creating a snapshot, audit row, or notification is a side effect — necessary but insufficient. If the row's `status`/`is_current`/`published_at` doesn't move, the lifecycle is broken even when every side effect succeeded.

**MANDATORY for every confirm/finalize/state-transition handler:**
1. **Update the primary record's status column(s) in the same operation.** After the snapshot/side-effect, call the status mutation (`updateCarePlan(plan.id, { status: 'active' })`) so the row actually transitions draft→confirmed. Promote any "current/active" flag (`is_current`) if the model uses one.
2. **Use the exact enum value the UI gates on.** The confirmed value here is `'active'` (not `'confirmed'`) — verify against the status union/label map (see *Status/Label Constants — One Source of Truth*) so the write matches what the read side checks.
3. **Make the choke point single and idempotent.** Apply the transition in the one shared repo function both the form-confirm and modal-confirm paths call, and skip if the row is already in the target state (pairs with the duplicate-transition guard above).
4. **Keep dialog copy truthful to the resulting state.** Don't tell the user "本体は引き続き編集できます" if confirming makes it read-only — describe the real post-transition behavior (becomes 確定 / read-only; edit via new version).
5. **Regression test the persisted transition, not just the side effect.** Assert the confirm path issues the status-promoting `UPDATE` (draft→active, `is_current` set) and that it's idempotent on an already-active row — a test that only checks the snapshot was created would pass over this bug.

---

## Never Optimistically Remove/Complete a Row for an Action That Finishes Asynchronously on the Server (MANDATORY)

> 🔴 **Ticket #2633:** Clicking "완전삭제" (purge-now) only sets a `purge_after = NOW()` tombstone marker on the row — the actual physical `DELETE` runs later in a backend batch job (≤3 minutes later). The client's success handler optimistically removed the row from the local list (`setMembers(prev => prev.filter(...))`) as if the delete had already happened. Reloading the page before the batch ran re-fetched the row from the DB — where it still existed — and the "deleted" member reappeared, looking like the deletion had failed or been undone.

**Rule**: if a "success" response from an action only means the server **accepted/scheduled** the operation — not that the end-state (row physically deleted, record fully processed, file fully transcoded, etc.) has actually been reached yet — the client must NOT jump straight to the final UI state. Reflect the **real, currently-true** intermediate state instead:

1. **Transition the row to a pending/processing state, don't remove or finalize it.** Update the local record with whatever field the server actually set (e.g. `purge_after`) so the row visually reflects "삭제 처리중" (or "처리 중" / "대기 중") rather than disappearing. This state must survive a page reload — derive it from real server data (`purge_after <= now`), not from transient client state that a refresh would lose.
2. **Hide actions that would be invalid or duplicate-inducing while pending** (e.g. hide the purge-now button on an already-purging row) so the user can't re-trigger the same async operation.
3. **Poll for the real terminal state** if the UI needs to reflect completion automatically: start a `setInterval` when at least one row is in the pending state, stop it once no pending rows remain (or after a bounded max-attempts safety cap matching the known worst-case batch latency), and **always clear the interval on component unmount** to avoid a leaked timer calling `setState` on an unmounted component.
4. **Mask/placeholder any field the server has already changed to a sentinel/tombstone value** (e.g. an anonymized `purged+{id}@deleted.invalid` email) instead of displaying the raw sentinel — show a human-readable placeholder ("삭제 처리중") so the sentinel value itself is never presented as if it were real data.
5. **Regression test**: assert that on success the row is NOT removed from the list but instead carries the pending-state fields; assert the action button is hidden for pending rows; assert the poll starts when a pending row exists and stops (and is cleaned up) once none remain.

## API Responses Must Expose Only Spec Fields — Never Leak Internal DB Primary Keys (MANDATORY)

> 🔴 **Ticket #2030:** `GET /api/insurers/match` returned an `id` field on every response (`{"insurer_no":"271004","insurer_name_ja":"大阪市","id":26,...}`, and `"id":null` on not_found). `id` was the internal `m_insurers` primary key — not in the API spec — exposing the table's row IDs and enabling sequential enumeration of DB records. It leaked because the result objects were built by spreading the raw DB row, which carried its `id` column straight into the JSON.

**MANDATORY when building any JSON API response from a DB row:**

1. **Return only the fields named in the API spec.** Do not spread a raw DB row (`{ ...row }`) into the response — that drips internal columns (`id`, soft-delete flags, audit columns, FK ids) into the payload.
2. **Never serialize the internal numeric primary key.** If the client genuinely needs a stable identifier, expose the **business key** (`insurer_no`) or a renamed, spec-defined field (`insurer_id`) — never a bare `id` that reveals `AUTO_INCREMENT` row position.
3. **Keep the raw-row type internal.** Use a separate internal type (e.g. `InsurerLookupRow` with `.id`) for DB reads, and an explicit result/DTO type (with `insurer_id`, no raw `id`) for the response. Map row → DTO field-by-field; do not spread.
4. **Sync every consumer when you rename a field.** Renaming `id` → `insurer_id` in the service means updating the component interfaces and React `key`/selection logic that read it (e.g. `ElderlyForm.tsx`, `elderly/new/page.tsx`) in the same change — otherwise the UI silently breaks.

```typescript
// ✅ CORRECT: explicit DTO, business-named id, raw row kept internal
interface InsurerLookupRow { id: number; insurer_no: string; insurer_name_ja: string; } // internal only
interface InsurerMatchResult { insurer_id: number; insurer_no: string; insurer_name_ja: string;
                               confidence: number; match_type: string; candidates: InsurerCandidate[]; }
const result: InsurerMatchResult = {
  insurer_id: row.id, insurer_no: row.insurer_no, insurer_name_ja: row.insurer_name_ja,
  confidence, match_type, candidates,
};

// ❌ WRONG: spreads the raw row → internal PK `id` leaks into the response
return NextResponse.json({ ...row, confidence, match_type, candidates });
```

**Regression test pattern:** assert the response (and each candidate) has **no** bare `id` key and that its key set equals exactly the spec field list — for every result branch (exact, partial, not_found, lookup-by-number).

---

## Apply Validation and Filters Consistently Across ALL Match / Query Branches (MANDATORY)

> 🔴 **Tickets #2028, #2029, #2031:** A lookup service (`insurerMatchService.ts`) had multiple resolution branches — exact-alias, exact-name, partial-LIKE, disambiguate — and a guard added to one branch was missing in the others:
> - **#2028:** the partial-LIKE branch matched `name LIKE '%市%'` **without** the prefecture filter, so a `千葉県市川市` query returned 横浜市/大阪市/etc. as candidates — every city sharing the `市` suffix nationwide, ignoring the supplied prefecture.
> - **#2029:** the exact-match branch checked only *whether* a prefecture was supplied, not whether it **agreed** with the found row — so `prefecture=東京都&city=大阪市` returned the Osaka insurer at `0.95/exact` (higher confidence than omitting the prefecture). The partial branch already had the prefecture-conflict check (#2028); the exact branch didn't.
> - **#2031:** prefix-stripping in `extractPrefecture` removed `大阪`/`福岡` from `大阪市`/`福岡市` because those city stems start with a prefecture abbreviation, leaving a bare `市` token that failed exact matching and fell through to partial/`0.8`.

When a service resolves a value through **several branches** (exact / partial / fallback / disambiguate), a validation, filter, or normalization rule that belongs to the domain MUST be applied in **every** branch, not just the one that happened to be touched.

**MANDATORY:**

1. **Enumerate the resolution branches before editing.** List every path (exact-alias, exact-name, partial-LIKE, disambiguate, lookup-by-number). A fix or filter added to one is a candidate for all.
2. **Push shared guards into a shared helper, then call it from each branch** — e.g. a single `prefectureConflicts(row, suppliedPref)` used by exact AND partial AND disambiguate, rather than an inline check in one place. This makes "applied everywhere" verifiable.
3. **A supplied filter value must constrain results in every branch.** If a `prefecture` is provided, the partial/LIKE query must include `AND prefecture_code = ?`; if no rows match in that prefecture, return `not_found`/confidence 0 — never fall back to cross-prefecture candidates.
4. **Validation must lower confidence on conflict, never raise it.** A *wrong* discriminator (wrong prefecture) must reduce confidence below the auto-fill/candidate threshold (e.g. `0.5`), not bump an exact match to `0.95`. Providing more (incorrect) input can never increase certainty.
5. **Prefix/abbreviation stripping must not consume valid content.** When stripping a known prefix (prefecture abbreviation) whose text overlaps a legitimate stem, guard against over-stripping: if the abbreviation is immediately followed by a municipality suffix (`市`/`区`/`町`/`村`), it's part of the city name, not a standalone prefecture token — leave it intact (`大阪市` stays whole; `大阪堺市` still splits).

```typescript
// ✅ CORRECT: one shared guard, called from EVERY branch
function prefectureConflicts(row: InsurerLookupRow, pref?: string): boolean {
  if (!pref) return false;
  if (row.prefecture_code) return row.prefecture_code !== codeOf(pref);
  return !matchesNameOrAbbrev(row.prefecture_name_ja, pref);
}
// exact-alias, exact-name AND disambiguate all call prefectureConflicts(row, pref)
// and downgrade to partial/0.5 on conflict — not just the partial-LIKE branch.

// partial-LIKE branch — prefecture must constrain the query, not be ignored:
let sql = "SELECT ... WHERE name LIKE ?";
const params: unknown[] = [`%${city}%`];
if (pref) { sql += " AND prefecture_code = ?"; params.push(codeOf(pref)); }
```

**Regression test pattern:** for each branch, add a case proving the shared guard fires — wrong-prefecture exact match downgraded (#2029), prefectured partial query emits `AND prefecture_code = ?` and returns `not_found` when no in-prefecture row exists (#2028), and bare city names that begin with a prefecture abbreviation (`大阪市`, `福岡市`, `京都市`) resolve to `exact`/`0.95` while `大阪堺市` still splits (#2031).

---

# Part 7: Security Best Practices

## Token Security

> 🔴 **Tickets #996, #990, #944:** Tokens in URL query params are exposed in logs/history.

1. **Never accept auth tokens via URL query params** — use headers (`X-Creator-Token`, `Authorization`)
2. **Never return `SELECT *` directly** — destructure to exclude secrets: `const { token, ...safe } = record`
3. **Never log sensitive tokens** — use masked values

## Password Hash — Salt Encoding MUST Match Between hash and verify (MANDATORY)

> 🔴 **Ticket #1848:** `scripts/seed.js`'s `hashPassword()` passed a **hex string** (e.g. `'a3f1...'`, 32 chars) to `crypto.scrypt(password, salt, ...)`. Node.js silently coerced the string to **UTF-8 bytes** (32 bytes — every hex character becomes 1 ASCII byte). But `src/lib/password.ts`'s `verifyPassword()` decoded the stored hex back to a 16-byte `Buffer` and passed THAT to `crypto.scrypt`. Two calls with the same `password` + same stored hex → **different scrypt outputs** (32-byte UTF-8 input vs. 16-byte raw input) → every `admin/admin` login attempt failed. The bug was invisible in unit tests that exercised only one path.

**MANDATORY for any password hash/verify pair (scrypt, pbkdf2, argon2 via crypto, etc.):**

1. **Use the same salt encoding on BOTH sides.** Either:
   - **Pass `Buffer` to `crypto.scrypt` on hash AND verify** (recommended — unambiguous, never UTF-8-coerces):
     ```typescript
     // src/lib/password.ts AND scripts/seed.js
     import crypto from 'node:crypto';
     export function hashPassword(password: string): string {
       const salt = crypto.randomBytes(16);                                  // Buffer
       const hash = crypto.scryptSync(password, salt, 64);                   // ← Buffer salt
       return `${salt.toString('hex')}:${hash.toString('hex')}`;
     }
     export function verifyPassword(password: string, stored: string): boolean {
       const [saltHex, hashHex] = stored.split(':');
       const salt = Buffer.from(saltHex, 'hex');                             // ← decode hex → Buffer
       const expected = crypto.scryptSync(password, salt, 64);               // ← SAME shape as hash side
       return crypto.timingSafeEqual(expected, Buffer.from(hashHex, 'hex'));
     }
     ```
   - **NEVER pass the hex string directly to `crypto.scrypt`** — Node treats it as UTF-8 input. `crypto.scryptSync(password, 'a3f1...', 64)` ≠ `crypto.scryptSync(password, Buffer.from('a3f1...', 'hex'), 64)`.
2. **JS / TS `scripts/*.js` seed files share the same hash function as the runtime auth code.** Either import from a shared module (`src/lib/password.ts` with a CommonJS-compatible export) or copy the function VERBATIM into the script — and add a regression test that proves both produce verify-compatible output for the same `(password, salt)`.
3. **Self-heal previously broken hashes via `ON DUPLICATE KEY UPDATE`** when the runtime auto-creates the admin user. Without this, dev databases with the old broken hash never recover unless someone manually deletes the row:
   ```typescript
   // src/lib/db.ts
   await pool.execute(
     'INSERT INTO users (username, password_hash) VALUES (?, ?) ' +
     'ON DUPLICATE KEY UPDATE password_hash = VALUES(password_hash)',
     ['admin', hashPassword('admin')],
   );
   // Old DBs with broken hashes get auto-fixed on next boot. INSERT IGNORE would leave them broken forever.
   ```

**Regression test pattern** (both paths must be tested):
- `src/test/scripts/seed.test.ts`: cross-verify — generate hash with seed's `hashPassword()`, verify with runtime's `verifyPassword()`. Asserts the two-path contract.
- `src/test/lib/password.test.ts`: hash → verify round-trip for correct password (`true`) and wrong password (`false`).
- `src/test/lib/db.test.ts`: assert the admin INSERT uses `ON DUPLICATE KEY UPDATE password_hash = VALUES(password_hash)` (NOT `INSERT IGNORE`).

## API Keys → Environment Variables

> 🔴 **Tickets #963, #972, #991:** Hardcoded API keys in source code. See "Read Env Vars at Request Time" (TypeScript Patterns, above) for the full rule: never hardcode, always read via `process.env` inside the function body — never at module scope.

## Graceful Degradation for Missing Env Vars

> 🔴 **Tickets #1097-1104:** Missing optional API key → 500/503 → frontend error UI + retry loops → 6 cascading bugs.

```typescript
// ✅ Missing optional env var = HTTP 200 + empty data
export async function GET() {
  const apiKey = process.env.FINLIFE_API_KEY;
  if (!apiKey) {
    logger.debug('FINLIFE_API_KEY not configured');
    return NextResponse.json({ baseList: [], optionList: [] }); // 200, not 503
  }
  try {
    return NextResponse.json(await fetchExternalApi(apiKey));
  } catch (error) {
    logger.warn('External API failed', error);
    return NextResponse.json({ baseList: [], optionList: [] }); // Fallback, not 500
  }
}
```

Frontend: Only treat non-OK HTTP status as errors. Empty data from 200 → show "No data" UI, not error UI. Max 3 retries with backoff.

## Next.js start.sh Rules

> 🔴 **Tickets #993, #1187, #1216:**

1. Check `.next/` exists, run `npm run build` if missing
2. `.env.local` parsing: `key="${line%%=*}"` / `value="${line#*=}"` (handles `=` in values)
3. Port: `PORT="${1:-${PORT:-3000}}"` ($1 param → $PORT env → default 3000)
4. Use `npm install --loglevel=error` to suppress deprecated warnings

## Node.js Runtime Pinning

> 🔴 **Ticket #1719:** Deploy build failed with `You are using Node.js 18.20.8. For Next.js, Node.js version ">=20.9.0" is required.` Nixpacks/nvm default to Node 18 unless the project pins a newer version.
> 🔴 **Ticket #1721 (regression of #1719):** `.nvmrc` and `engines.node` were both pinned to `20.9.0`, but the dev-factory CI runner still ran the build under system Node 18.20.8. Declarative pins do **not** automatically switch the active Node version on hosts where nvm is installed but `nvm use` is never invoked — the CI runner just executes whatever `node`/`npm` is on `PATH`. The pins are necessary but not sufficient; you also need an explicit version-switch step in the build command.

**MANDATORY for every web project** — add ALL THREE pieces (declarative pins alone do NOT switch the active Node version on the dev-factory CI runner):

1. **`package.json`** — declare the runtime requirement and delegate `build` to the wrapper script:
   ```json
   {
     "engines": {
       "node": ">=20.9.0"
     },
     "scripts": {
       "build": "bash scripts/build.sh"
     }
   }
   ```
2. **`.nvmrc`** at the repo root — single line, just the version:
   ```
   20.9.0
   ```
3. **`scripts/build.sh`** — wrapper that activates Node 20+ via nvm before invoking `next build`. Required because `engines.node` only enforces a check (it does not switch versions), and `.nvmrc` is read by `nvm use`/Nixpacks but NOT by a bare `next build` invocation on a host that already has the wrong Node on `PATH`:
   ```bash
   #!/usr/bin/env bash
   set -euo pipefail

   # Activate Node 20+ via nvm if available (dev-factory CI runner has nvm but
   # defaults to system Node 18 unless we explicitly switch).
   if [ -s "$HOME/.nvm/nvm.sh" ]; then
     # shellcheck disable=SC1091
     . "$HOME/.nvm/nvm.sh"
     # Try .nvmrc first; fall back to installing/using 20 if .nvmrc misses
     nvm use 2>/dev/null || nvm install 20 && nvm use 20
   fi
   # Else: nvm not present (e.g. Nixpacks container) — fall through and trust
   # the container image's Node version. Coolify prod builds land here.

   exec npx next build
   ```
   Make it executable: `chmod +x scripts/build.sh` (and verify the executable bit is committed via `git update-index --chmod=+x scripts/build.sh` if needed).

**Verification test** (`src/test/config/standalone-build.test.ts` or similar) — assert all three pieces exist so a future edit doesn't silently regress:
```typescript
import fs from 'fs';
import path from 'path';

test('package.json declares engines.node >=20.9.0', () => {
  const pkg = JSON.parse(fs.readFileSync(path.resolve(process.cwd(), 'package.json'), 'utf8'));
  expect(pkg.engines?.node).toMatch(/>=\s*20\.9\.0/);
});

test('.nvmrc pins Node 20.9.0+', () => {
  const nvmrc = fs.readFileSync(path.resolve(process.cwd(), '.nvmrc'), 'utf8').trim();
  const [major, minor] = nvmrc.split('.').map(Number);
  expect(major).toBeGreaterThanOrEqual(20);
  if (major === 20) expect(minor).toBeGreaterThanOrEqual(9);
});

test('package.json build script delegates to scripts/build.sh', () => {
  const pkg = JSON.parse(fs.readFileSync(path.resolve(process.cwd(), 'package.json'), 'utf8'));
  expect(pkg.scripts?.build).toMatch(/scripts\/build\.sh/);
});

test('scripts/build.sh exists, is executable, sources nvm, calls nvm use, and runs next build', () => {
  const buildSh = path.resolve(process.cwd(), 'scripts/build.sh');
  expect(fs.existsSync(buildSh)).toBe(true);
  // Executable bit (owner)
  expect(fs.statSync(buildSh).mode & 0o100).toBeTruthy();
  const content = fs.readFileSync(buildSh, 'utf8');
  expect(content).toMatch(/nvm\.sh/);    // sources nvm
  expect(content).toMatch(/nvm use/);    // switches version
  expect(content).toMatch(/next build/); // ends in next build
  // nvm-missing fallthrough guard (don't break Nixpacks containers)
  expect(content).toMatch(/if\s+\[\s+-s\s+"\$HOME\/\.nvm\/nvm\.sh"/);
});
```

**Do NOT** downgrade `next` to silence the error — Next.js 14.2+ already warns and 16+ hard-fails on Node 18. Pin Node, not Next.

**Do NOT** rely on `.nvmrc` + `engines.node` alone — they failed on ticket #1721 because the CI runner never ran `nvm use`. The wrapper script is the only piece that actually switches the active runtime. The `if [ -s "$HOME/.nvm/nvm.sh" ]` guard ensures Nixpacks/Coolify prod containers (which have no nvm) fall through cleanly to the container's pinned Node — so this wrapper is safe on every deployment target.

## `prebuild` Lifecycle Guard for Missing `node_modules/.bin/next` (MANDATORY)

> 🔴 **Ticket #1741 (Auto-Bug for #1740):** CI build failed with `sh: line 1: next: command not found`. The build step ran `next build`, but `node_modules/` was empty (CI workspace had not run `npm install`) or partially corrupted. The build crashed at the first command and reported nothing useful — devs had to dig through the failure log to discover the install was missing entirely.

**MANDATORY for every web project — add a `prebuild` script that auto-recovers when `node_modules` is missing/broken:**

```json
{
  "scripts": {
    "prebuild": "test -x node_modules/.bin/next || npm ci || npm install",
    "build": "bash scripts/build.sh"
  }
}
```

How it works:
- `npm run build` triggers npm's `prebuild` lifecycle hook automatically.
- `test -x node_modules/.bin/next` exits 0 if the binary exists → `||` short-circuits, no reinstall.
- If `next` is missing, `npm ci` runs (fast, deterministic, lockfile-bound). If `npm ci` fails (e.g., lockfile drift), `npm install` runs as a last resort.
- Idempotent: if deps are already installed, the prebuild adds zero overhead.

**Do NOT write a unit test for this script** — it's an npm lifecycle config change with no testable business logic. A "test that scans package.json contents" is a meta-test that locks the implementation, not the behaviour. (The guide validation step explicitly forbids such tests.)

## `useSearchParams` Must Be Wrapped in `<Suspense>` (MANDATORY)

> 🔴 **Ticket #1736 (Auto-Bug for #1735):** The `/login` page used `useSearchParams()` directly inside the page component. Static prerender (`next build`) failed with `useSearchParams() should be wrapped in a suspense boundary at page "/login"`. The build aborted; the previously deployed login page kept serving stale code.

**MANDATORY whenever a Client Component reads `useSearchParams()` / `useRouter().query` / `usePathname()` in App Router:**

- Extract the search-params-reading logic into a **child Client Component**, then mount that child inside `<Suspense fallback={...}>` from the page's default export.
- Provide a meaningful fallback (skeleton, blank form scaffold) — `null` is acceptable but only if no layout shift results.
- This applies to ANY page that may be statically prerendered. `/login`, `/register`, `/reset-password`, callback pages — all the usual suspects.

```tsx
// ✅ CORRECT: child reads useSearchParams, parent wraps in Suspense
'use client';
import { Suspense } from 'react';
import { useSearchParams } from 'next/navigation';

function LoginForm() {
  const sp = useSearchParams();
  const redirect = sp.get('redirect') || '/dashboard';
  return <form action="/api/auth/login" method="post">...</form>;
}

export default function LoginPage() {
  return (
    <Suspense fallback={<div data-testid="loginFallback">読み込み中…</div>}>
      <LoginForm />
    </Suspense>
  );
}

// ❌ WRONG: useSearchParams directly in default export → prerender error
export default function LoginPage() {
  const sp = useSearchParams(); // boom: "should be wrapped in a suspense boundary"
  return <form>...</form>;
}
```

**Regression test** — assert the page render shape (`testid="loginFallback"` exists alongside the form). Pure existence test is enough; the build itself is the real check.

## Frontend Interface Verification

> 🔴 **Tickets #1019-1036:** TypeScript interfaces didn't match actual API responses.

Before defining interfaces: `grep -rn "NextResponse.json" src/app/api/` and `grep -rn "CREATE TABLE" src/lib/db.ts`. Match field names and types exactly.

## Set-Cookie Header — Use Explicit Headers, Not `response.cookies.set()` (MANDATORY)

> 🔴 **Tickets #1740 (login), #1758 (logout):** Calls to `response.cookies.set(...)` returned 200 with the right body but the `Set-Cookie` HTTP header was completely **absent** from the response in production. The browser never persisted (#1740) or cleared (#1758) the cookie. Cause: in some Next.js + Coolify/Nixpacks build configurations, the `response.cookies.set()` call mutates an in-memory state that is dropped before the response is serialized. The behaviour is environment-dependent — local dev usually works, production usually doesn't — which makes it a silent killer.

**MANDATORY for ANY auth-cookie write (login, logout, refresh, token rotation):**

- Build the `Set-Cookie` value as a string and pass it via `NextResponse.json(body, { headers: { 'Set-Cookie': value } })`. Never rely on `response.cookies.set()` for security-critical cookies.
- The cookie string MUST include every attribute explicitly: `Path=/; HttpOnly; SameSite=Lax`. `Max-Age=604800` for login (7 days), `Max-Age=0` for logout. Add `Secure` ONLY when the env gate (see below) is on.
- Apply the same pattern to **all three auth routes** — login, logout, AND signup (if signup sets a session cookie). These are mirror operations and must use mirror code. Fix all three in the same commit — a half-fix leaves one route still using `response.cookies.set()` and the next ticket is a near-duplicate (Ticket #2107: signup was fixed alongside login/logout).

```typescript
// ✅ CORRECT: explicit Set-Cookie header — survives serialization across environments
// Use buildCookie() helper (defined in 'Secure Cookie Gate' section below) for attribute building
const setCookie = buildCookie(encodeURIComponent(token), SESSION_TTL_SECONDS);
return NextResponse.json({ user: safeUser }, { headers: { 'Set-Cookie': setCookie } });

// Logout — Max-Age=0 to clear
const expireCookie = buildCookie('', 0);
return NextResponse.json({ ok: true }, { headers: { 'Set-Cookie': expireCookie } });

// ❌ WRONG: cookies.set() — may drop the header silently in production builds
response.cookies.set(SESSION_COOKIE_NAME, '', { httpOnly: true, path: '/', maxAge: 0 });
return response; // user keeps the cookie forever
```

**Regression test** — capture the response and assert `Set-Cookie` is present, names the cookie, includes every required attribute, and (for login) sets `Max-Age` to a positive number. Run the test for both success and revoke-failure paths so the header isn't accidentally tied to the happy path.

## `Secure` Cookie Gate — Use COOKIE_SECURE, Not NODE_ENV (MANDATORY)

> 🔴 **Tickets #1743 (login), #1750 (logout):** Setting `secure: process.env.NODE_ENV === 'production'` looks reasonable but is wrong for **HTTP** dev/prod deployments. Coolify dev exposes apps over plain `http://host:port`, and browsers SILENTLY REJECT `Set-Cookie` headers with `Secure` over HTTP. Result: cookie not stored on login, OR cookie not cleared on logout (old session token kept passing middleware).

**MANDATORY:**

- Gate the `Secure` attribute on a **dedicated environment variable**, not `NODE_ENV`:
  ```typescript
  const secure = process.env.COOKIE_SECURE === 'true';
  ```
- Coolify env settings: `COOKIE_SECURE=false` (or unset) for HTTP deployments, `COOKIE_SECURE=true` once HTTPS is in front of the app. This single switch flips both login and logout consistently.
- Apply identically to every cookie-writing route (login, logout, token rotation). The fix from one ticket ALWAYS needs the sibling route patched in the same commit, or the next ticket is a near-duplicate (#1750 was the logout half of #1743).

```typescript
// ✅ CORRECT: dedicated env var, same gate everywhere
function buildCookie(value: string, maxAge: number): string {
  const parts = [`${SESSION_COOKIE_NAME}=${value}`, 'Path=/', 'HttpOnly', 'SameSite=Lax', `Max-Age=${maxAge}`];
  if (process.env.COOKIE_SECURE === 'true') parts.push('Secure'); // HTTP envs: omit Secure
  return parts.join('; ');
}

// ❌ WRONG: NODE_ENV-based gate breaks HTTP production deployments
const secure = process.env.NODE_ENV === 'production'; // Coolify dev/prod over HTTP both fail
```

**Regression matrix** (one test per row):

| `COOKIE_SECURE` | `NODE_ENV`   | Expected `Secure` in Set-Cookie |
|-----------------|--------------|---------------------------------|
| unset           | development  | absent                          |
| `'false'`       | production   | absent                          |
| `'true'`        | development  | present                         |
| `'true'`        | production   | present                         |

The third row matters: `NODE_ENV` alone must NEVER trigger `Secure`. The TypeScript `read-only NODE_ENV` declaration may require a `Record<string, string | undefined>` cast in tests; restore the env in `afterEach`.

## Edge Runtime: Env Vars Inlined at Build Time (MANDATORY)

> 🔴 **Tickets #1747, #1745:** Coolify/Nixpacks injects `JWT_SECRET` at container start. Next.js **Node-runtime** route handlers read it correctly via `process.env.JWT_SECRET` at request time. Next.js **Edge-runtime** middleware does NOT — the Edge bundle inlines `process.env.*` at **build time**, so any var injected later (deploy-time, container-start-time) appears as `undefined` and the code silently falls back to the warned-against default secret. The login API issues JWTs with the real secret, middleware verifies with the fallback, and every protected page returns 401/307. The smoking gun: `/api/auth/me` (Node runtime, no middleware matcher) works while `/dashboard` and `/api/dashboard` (middleware-matched) fail — same token, same code path, different runtime.

**MANDATORY:**

1. **Do NOT put auth/session validation in Edge-runtime middleware** for cookie-based JWTs that depend on a runtime-injected secret. Keep middleware for:
   - Page-level redirects to `/login` when the cookie is **structurally** missing (presence check only — no signature verification)
   - Static rewrites / locale routing
   - Anything that does NOT need env vars at request time
2. **Move JWT signature verification into Node-runtime route handlers** (`requireSession` called from each `/api/*/route.ts`). Each handler already declares `runtime = 'nodejs'` by default, so `process.env.JWT_SECRET` is read fresh per request.
3. **Match the matcher to this split** — remove `/api/*` from the middleware matcher when the handlers do their own auth. Keep page paths if you still want middleware-level redirect for unauthenticated users.

```typescript
// ✅ CORRECT: middleware does presence-check redirect only, no JWT verify
export function middleware(request: NextRequest) {
  try {
    const cookie = request.cookies.get(SESSION_COOKIE_NAME);
    const isProtectedPage = ['/dashboard', '/residents', '/elderly', '/interviews']
      .some(p => request.nextUrl.pathname.startsWith(p));
    if (isProtectedPage && !cookie) {
      const loginUrl = new URL('/login', request.url);
      loginUrl.searchParams.set('redirect', request.nextUrl.pathname);
      return NextResponse.redirect(loginUrl);
    }
    return NextResponse.next();
  } catch {
    // any throw → safe fallback so we never crash into Next's generic 500
    return NextResponse.next();
  }
}

export const config = {
  matcher: ['/dashboard/:path*', '/residents/:path*', '/elderly/:path*', '/interviews/:path*'],
  // NOTE: no /api/* — those handlers run on Node and do their own requireSession() (Ticket #1747)
};

// ❌ WRONG: middleware verifies JWT with env var → fallback secret on Edge → 401 for every valid token
export function middleware(request: NextRequest) {
  const token = request.cookies.get(SESSION_COOKIE_NAME)?.value;
  const payload = verifyJwt(token); // process.env.JWT_SECRET is undefined in Edge bundle
  if (!payload) return new NextResponse(JSON.stringify({ error: 'Unauthorized' }), { status: 401 });
  return NextResponse.next();
}
```

## Edge-Compatible Web Crypto Buffer Handling (MANDATORY)

> 🔴 **Ticket #1745:** `crypto.subtle.verify(alg, key, signatureBytes.buffer.slice(...) as ArrayBuffer, data)` worked in Node but **rejected every signature** in the Edge runtime. Edge's `BufferSource` type check is stricter — `.buffer.slice()` returns an `ArrayBufferLike` that fails verification. Same JWT, same `verifyJwt`, runtime-only failure.

**MANDATORY when calling Web Crypto from code that may run in Edge runtime (middleware, route handlers tagged `runtime = 'edge'`):**

- Pass `Uint8Array` instances directly to `crypto.subtle.verify` / `digest` / `sign`. They are valid `BufferSource` in both Node and Edge.
- Never pass `someUint8Array.buffer` or `someUint8Array.buffer.slice() as ArrayBuffer` — that is a Node-leniency footgun that silently fails on Edge.
- If you must produce an `ArrayBuffer`, copy the bytes: `new Uint8Array(src).buffer` (creates a fresh, fully-typed ArrayBuffer), not `src.buffer.slice()` (which preserves the SharedArrayBuffer-ish type chain).

```typescript
// ✅ CORRECT: pass Uint8Array directly — works in Node and Edge
const ok = await crypto.subtle.verify(
  { name: 'HMAC' },
  key,
  signatureBytes,             // Uint8Array → BufferSource — Edge accepts
  encoder.encode(signingInput),
);

// ❌ WRONG: .buffer.slice() — Edge rejects, returns false even on valid signatures
const ok = await crypto.subtle.verify(
  { name: 'HMAC' },
  key,
  signatureBytes.buffer.slice(signatureBytes.byteOffset, signatureBytes.byteOffset + signatureBytes.byteLength) as ArrayBuffer,
  encoder.encode(signingInput),
);
```

**Regression test** — spy on `crypto.subtle.verify` and assert the third argument is a `Uint8Array` (i.e., `BufferSource`), not a raw `ArrayBuffer`. Round-trip smoke test (`signJwt` → `verifyJwt`) also belongs in this suite. **Jest runs in Node**, so this regression cannot be caught by a round-trip test alone — the argument-type assertion is what locks the Edge contract.

## JWT Secret Fallback — Warn Loudly, Don't Crash (MANDATORY)

> 🔴 **Tickets #1527, #1529, #1738:** Login returned 500 because `getSecret()` threw in production when `JWT_SECRET` was unset. An earlier "fix" introduced a **hardcoded fallback secret** in production, which passed code review as a security vulnerability — attackers could forge JWT tokens using the publicly visible fallback string. Later, `JWT_SECRET` was not injected into the Coolify dev container; `getSecret()` threw → `signJwt()` threw → every login request 500'd with `サーバー設定エラー`. The app was completely unusable until env was set, with no graceful degradation.

> 🔴 **Ticket #2699 (CODE REVIEW — do NOT reintroduce):** a **string-literal fallback secret** (e.g. `'dev-only-jwt-secret-...'`) is committed to the repo, so it is public. Gating it behind `NODE_ENV === 'production'` is not sufficient — a misconfigured deploy (custom node server, missing/wrong `NODE_ENV`) can serve that branch in what is actually a reachable environment, letting anyone forge a session token for any `userId` using the publicly known string. **Never use a literal string constant as a JWT secret, even for the non-production fallback.**

**Guidance** (production must NEVER allow fallback; non-production may degrade gracefully, but the fallback itself must not be a public, static value):

- **Production (NODE_ENV=production)**: `throw` when `JWT_SECRET` is unset. The fail-fast is intentional — a real prod missing this secret is a deployment misconfiguration that must be fixed, not papered over.
- **Non-production**: emit a `console.warn` **once** (use a module-level flag) and use a fallback secret **generated randomly at process start** (`crypto.randomBytes`) — never a source-code string literal. A random per-boot secret can't be looked up in the repo, so it closes the forgery hole even if `NODE_ENV` ends up misconfigured. (Trade-off: restarting the process invalidates sessions signed with the old fallback — acceptable for a non-production degrade path.)
- **Length check stays**: if `JWT_SECRET` is set but shorter than 16 chars, still throw — that's a configuration error worth catching loudly.

```typescript
import { randomBytes } from 'crypto';

// Generated once per process start — never a hardcoded string literal (Ticket #2699).
let _generatedFallbackSecret: Uint8Array | null = null;
let _warnedFallback = false;

function getSecret(): Uint8Array {
  const secret = process.env.JWT_SECRET;
  if (!secret) {
    if (process.env.NODE_ENV === 'production') {
      throw new Error('JWT_SECRET is required in production');
    }
    if (!_warnedFallback) {
      console.warn('[JWT] JWT_SECRET env var is not set; using a random per-process fallback secret');
      _warnedFallback = true;
    }
    if (!_generatedFallbackSecret) {
      _generatedFallbackSecret = new Uint8Array(randomBytes(32));
    }
    return _generatedFallbackSecret;
  }
  if (secret.length < 16) {
    throw new Error('JWT_SECRET must be at least 16 characters');
  }
  return new TextEncoder().encode(secret);
}
```

## Custom (non-NextAuth) Google OAuth Routes — Server Must Enforce What the Client Only "Intends" (MANDATORY for legacy custom-JWT-cookie projects)

> 🔵 **NextAuth-based projects (the standard) — use `social_login_guide.md` §3 (`[...nextauth]/route.ts`) instead**, which handles the OAuth exchange, state, and PKCE internally. This section applies only to projects with a custom (non-NextAuth) `google-url`/`google-callback` route pair that have not migrated yet — e.g. jang2su-hub's BaaS authentication (see Server-Side JWT Revocation above for the same caveat).

> 🔴 **Tickets #2697, #2698, #2700:** three related auth-bypass bugs were all found in the same custom `google-url`/`google-callback` pair. Every one of them was the server trusting client-side "intent" (a page that only *calls* the demo/OAuth path under condition X) as if it were server-side enforcement. **A route is reachable directly by any HTTP client regardless of which page is supposed to call it** — the login page's own logic is not a security boundary.

1. **Demo-login fallback MUST be gated server-side on the absence of real credentials, every time it runs — not just at the URL-generation step** (Ticket #2697). When `GOOGLE_CLIENT_ID` is unset, `GET /api/auth/google-url` returning a `demo://` sentinel is fine — but the `POST /api/auth/google-callback` handler that actually issues the session on the demo path MUST independently re-check `if (process.env.GOOGLE_CLIENT_ID) return 404 (or 403)` **before any user upsert or cookie issuance**. Otherwise, in a real production deploy with real OAuth configured, an attacker can still `POST` directly to the callback and get a valid session for the hardcoded demo account — the login page never calling that path in that config is irrelevant to a direct HTTP request.
2. **OAuth `state` MUST be a cryptographically random per-attempt nonce, verified with a timing-safe comparison — never just a redirect path** (Ticket #2698). `GET /api/auth/google-url` must generate the nonce (`crypto.randomBytes`) and store it in an **HttpOnly** cookie (e.g. `oauth_state`); the desired post-login redirect path is a **separate** parameter/cookie, never conflated with `state`. `google-callback`'s GET handler must compare the query `state` against the cookie value with a timing-safe equality check (`crypto.timingSafeEqual`, not `===`) and reject (redirect to `/login?error=csrf_error`) on any mismatch or missing cookie, clearing the state cookie either way. Without this, an attacker can complete their own OAuth authorization code and trick a victim into finishing the exchange, logging the victim into the attacker's account (login CSRF / authorization-code injection). **Add PKCE** (`code_verifier`/`code_challenge`) alongside the state nonce for defense in depth — generate and cookie the verifier at `google-url` time, send it with the token exchange in `google-callback`.
3. **A missing `Origin` header is not "same-site browser navigation" — it can also mean "no browser at all"** (Ticket #2700). The shared `assertSameOrigin()` CSRF helper's default behavior of allowing a request with no `Origin`/`Referer` header (to tolerate legitimate top-level browser navigations that omit it) is safe for a route that *also* requires a valid OAuth code and state nonce — but a demo-login POST path has **no other proof of intent**, so treating a header-less request as trusted lets any non-browser HTTP client (curl, a script) walk straight through. Any POST route whose only protection is CSRF (no OAuth code, no state) must use a stricter, opt-in `requireOrigin: true` mode of the CSRF check that **rejects** requests with no `Origin` header at all, rather than the default "allow when absent" behavior used elsewhere for normal browser-navigation POSTs.

## Server-Side JWT Revocation (RECOMMENDED for Sensitive Data)

> 🔵 **NextAuth-based projects (the standard) — use `social_login_guide.md` §3–§5 instead.**
> The canonical pattern is `session: { strategy: 'database' }` + `user_sessions` table +
> custom MySQL adapter — `signOut()` deletes the session row, so revocation is native and
> the `revoked_tokens` / `jti` indirection described below is unnecessary. This section
> applies only to projects with a custom (non-NextAuth) JWT cookie that have not migrated
> yet — e.g. jang2su-hub's BaaS authentication.

> 🔴 **Ticket #1753:** Plain stateless JWT with 7-day TTL means logout is purely client-side — anyone holding a copy of the token (XSS, lost device, traffic capture) stays authenticated for up to 7 days, and password-change / account-disable cannot invalidate active sessions. Cookie-clearing alone does NOT satisfy "logout" for security-sensitive apps.

**When to implement** (default: implement for any app handling user data with privacy obligations — care records, finance, health, etc.):

1. Add a `revoked_tokens` table:
   ```sql
   CREATE TABLE revoked_tokens (
     jti VARCHAR(36) PRIMARY KEY,
     user_id INT NOT NULL,
     revoked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
     expires_at TIMESTAMP NOT NULL,
     INDEX (expires_at)
   );
   ```
2. Add `jti` (random UUID) to JWT payload at sign time. Type it as optional so legacy tokens validate (they just can't be revoked).
3. In `getSessionFromRequest` / `requireSession` — after `verifyJwt` succeeds, check `isRevoked(jti)` and reject if found. **Fail-closed on DB error**: return `null` if the lookup throws, so a temporary DB outage doesn't accidentally accept revoked tokens.
4. In `/api/auth/logout`: extract `jti` from the cookie (via `verifyJwt`), then `INSERT IGNORE` into `revoked_tokens` BEFORE clearing the cookie. Revocation failure is logged but does NOT block logout (best-effort).
5. Schedule cleanup: `DELETE FROM revoked_tokens WHERE expires_at < NOW()` on startup (in `ensureSchema` or `_doInit`) and optionally periodically.
6. Tests: per-request `isRevoked` SELECT consumes a mocked call — update every route test's mysql2 mock to include the revocation lookup, or your existing `mockResolvedValueOnce` for the route's own query will be eaten by the revocation check.

**Performance**: one indexed PK lookup per protected request. With proper indexing on `jti` (the PK), the overhead is negligible — far cheaper than rotating short-lived access tokens.

**Do NOT** make the revocation table FK to `users` — the route's user lookup is a separate concern, and FK enforcement adds little but increases blast radius on cascade.

**Bulk revoke-ALL-sessions-for-a-user (admin-forced password reset, account deactivation) — a DIFFERENT case from single-token logout above:**

> 🔴 **Ticket #3135:** an admin "force reset password" action updated the user's password hash but did nothing to the user's **existing** sessions. The per-`jti` `revoked_tokens` table above only revokes the ONE token that was active at logout time — it has no way to invalidate every OTHER token already issued to that user (other devices, other tabs, tokens issued before the reset). The old password's session(s) kept working after the reset, defeating the reason a forced reset is usually done (compromised account, offboarding).

- Add a `session_version` (or `password_changed_at`) column to `users`, and embed the value **at sign time** into the JWT payload (`{ userId, sessionVersion, jti, ... }`).
- On every action that must invalidate a user's OTHER sessions (admin-forced password reset, self password change, account disable/deactivate), **increment `session_version`** (or set `password_changed_at = NOW()`) in the same transaction as the update — do not add a separate revocation step that can be forgotten.
- In `requireSession`, after `verifyJwt` succeeds, compare the token's `sessionVersion` against the CURRENT value in the `users` row (one indexed PK lookup, same cost profile as the `jti` check — can share the same query if both checks read the same row). Mismatch → reject, same as a revoked token.
- This is orthogonal to per-`jti` revocation, not a replacement — keep both: `jti` for "this exact token was logged out," `session_version` for "everything issued before this moment is now invalid, regardless of which token it is."
- Applies identically to the NextAuth `session: { strategy: 'database' }` track (`social_login_guide.md`) via `DELETE FROM user_sessions WHERE user_id = ?` — same intent (bulk-invalidate on forced reset), different mechanism (row deletion instead of a version compare) because that track already has a server-side session record to delete.

## Invitation / One-Time-Token Links (Admin Seats, Magic Links, Password Resets) — Trusted Base URL, Identity Pinning, Fail-Closed Checks (MANDATORY)

> 🔴 **Tickets #3131, #3132, #3139, #3140:** a cluster of related vulnerabilities were all found in the same invitation-link (admin-seat invite) feature. Individually they read like small bugs; together they describe the full set of things an invite/magic-link/one-time-token flow must get right.

**1. Never derive the link's base URL from request headers (Ticket #3131).** A link containing a non-recoverable one-time token (`https://{host}/invite/accept?token=...`) must never build `{host}` from `X-Forwarded-Host` or the `Host` header — both are attacker-controlled on a request that merely triggers the invite email/SMS. A forwarded-host injection makes the token-bearing link point at an attacker's domain, and the token leaks to them the moment the recipient clicks it.
```typescript
// ✅ CORRECT: base URL from a trusted, deploy-time env var only — fail closed if unset
const base = process.env.APP_BASE_URL; // or NEXTAUTH_URL — set once at deploy, never per-request
if (!base) throw new Error('APP_BASE_URL is not configured'); // do NOT fall back to a request header
const inviteUrl = `${base}/invite/accept?token=${token}`;

// ❌ WRONG: request headers are attacker-controlled
const host = request.headers.get('x-forwarded-host') ?? request.headers.get('host');
const inviteUrl = `https://${host}/invite/accept?token=${token}`; // header-injectable link
```

**2. Invite acceptance must pin the identity the invite was issued to, not just check token validity (Ticket #3132).** A valid-and-unexpired token proves possession of the link, not that the person clicking it is who it was meant for — if acceptance only checks `token valid + seat still open`, anyone who obtains the link (forwarded email, shared inbox, leaked log) can claim it as themselves.
- At issuance, store the intended recipient's identity (email, or the OAuth provider's `sub`/account id if the app uses social login) alongside the token.
- At acceptance, after the user authenticates, compare the authenticated identity against the pinned value — reject on mismatch, even though the token itself is valid.
- **TTL must scale with privilege, not use one constant for every invite type.** A regular-member invite can reasonably last days; an **admin-seat** invite must expire in minutes-to-hours — the blast radius of an intercepted admin invite is much larger, and a short TTL shrinks the interception window.
- **Rate-limit the acceptance endpoint by IP** (reuse the existing rate-limiting pattern earlier in this guide) — without it, an attacker can enumerate/brute-force tokens against the endpoint.
- **Unauthenticated status-check endpoints must return ONE unified rejection reason**, not a distinct message per failure mode. Returning `not_found` vs `expired` vs `already_used` vs `cancelled` as different responses lets an attacker probe which tokens exist/were used (a status oracle) without ever needing a valid token. Return a single generic `invalid_or_expired` (or equivalent) for every rejection case, and log the real reason server-side only.

**3. A security check added via a migrated/nullable column must treat `undefined` and `null` as DIFFERENT things, and fail closed on `undefined` (Ticket #3139).** When retrofitting a check onto an existing table (e.g. adding `expected_provider_id` to pin identity per rule 2 above), a query that doesn't SELECT the new column, or runs against a row from before the migration populated it, returns `undefined` for that field in JS/TS — which is NOT the same as a legitimately-`null` "no check required" row.
- `undefined` (column not selected, or ORM/driver quirk) → **reject/throw**. Never let `undefined` fall through the same branch as an intentional `null`.
- Explicitly verify EVERY query path that reads the security-relevant column actually selects it — including `SELECT ... FOR UPDATE` locking queries that list columns explicitly (it's easy to add a column to the table and to the main SELECT, then forget the same column in a locking/transaction-scoped query elsewhere in the same file).
- A row satisfying the dangerous condition (e.g. `role === 'admin'` AND the identity-pin column is missing/unset) must **unconditionally reject** — do not default-open a privileged path just because the pin happens to be absent.
```typescript
// ✅ CORRECT: undefined (not selected / not migrated) is treated as a hard failure, not "no check"
const row = await db.query('SELECT id, role, expected_provider_id FROM invites WHERE token = ? FOR UPDATE', [token]);
if (row.expected_provider_id === undefined) throw new Error('expected_provider_id not selected — check the query');
if (row.role === 'admin' && row.expected_provider_id == null) return reject('invalid_or_expired'); // fail closed
if (row.expected_provider_id !== null && row.expected_provider_id !== authenticatedProviderId) return reject('invalid_or_expired');

// ❌ WRONG: undefined and null both fall through to "no pin check needed" — silently open
if (row.expected_provider_id && row.expected_provider_id !== authenticatedProviderId) return reject(...);
```

**4. Retrofitting a security check does not protect rows created BEFORE the migration (Ticket #3140).** Tightening the check for newly-issued invites leaves every pre-existing, still-unexpired invite exploitable under the OLD (weaker) rule until it naturally expires. The migration that adds the check must also include a cleanup step for the existing table:
```sql
-- Run once, in the same migration/deploy that adds the new check:
-- Invalidate pre-existing rows that predate the new security column and are still "live"
UPDATE invites SET status = 'cancelled' WHERE expected_provider_id IS NULL AND status = 'pending' AND expires_at > NOW();
```
Re-issuing cancelled invites (if still needed) then goes through the NEW code path and gets the pin populated correctly. Skipping this step means the fix is invisible for the lifetime of every invite issued before it shipped.

**5. Test files exercising this code need `@jest-environment node` even when they are not literal route-handler tests (Ticket #3138).** Any test that constructs `new Request(...)` / touches `Response`, `Headers`, or `fetch` globals — including a plain lib/helper test like a rate-limiter unit test that builds a `Request` to pass into the limiter — needs the Node test environment. See "CRITICAL - API Route Tests" in `unit_test_writing_guide.md` — the rule is not limited to files literally testing a `route.ts` handler.

## Session/Role Cookie Must Never Silently Override a URL Route Param (MANDATORY)

> 🔴 **Ticket #2716:** a shared-device app stored the active identity (nurse ID) in a cookie (`iwm_role`) so users didn't have to re-select on every page. `/[id]/page.tsx` for a dynamic route read the URL's `id` param but then **silently substituted the cookie's id** whenever they differed, redirecting `/nurse/1` → `/nurse/6` with no indication anything changed. On a shared device where multiple users use the same browser, navigating to *your own* URL while someone else's session cookie is still active showed **their** data instead — a data-exposure bug that looked, from the outside, like normal navigation.

**Rule**: when a route has both a URL param that identifies a resource/identity AND a cookie/session that also identifies one, and the two can legitimately diverge (shared devices, stale bookmarks, copy-pasted links), **never let the cookie's value silently win**. On a mismatch:
- Redirect to a neutral, safe default (e.g. the role/account picker, `/`) — the same `redirect()` pattern already used elsewhere in the app for invalid/missing session states — rather than redirecting to *either* the URL's or the cookie's identity.
- Never render page content for one identity while the URL bar shows another.
- Extract the comparison into a small pure/testable function (e.g. `xxxIdMismatch(paramsId, sessionUser)`) so the mismatch behavior has a direct unit test, not just end-to-end coverage.

## Role-Based Redirect/Home-Path Logic Must Enumerate Every Role Explicitly, Never Assume a Binary Split (MANDATORY — Ticket #3110/#3114)

> 🔴 **Ticket #3110/#3114:** `roleHomePath(user)` was written as `user.role === 'admin' ? '/admin' : '/nurse/{id}'` back when the app had exactly two roles. When a third role (guardian/보호자) was added elsewhere in the codebase, this helper was never updated — a guardian's `role` is neither `'admin'` nor mapped to a valid nurse id, so the ternary's `false` branch sent them to `/nurse/{undefined}`, which itself redirected back through the same login-router logic, producing a **redirect loop** instead of a 403 or a guardian-specific home page.

**MANDATORY for any function that maps a user's role to a destination path, permission level, or behavior branch (home-path routers, nav-menu builders, feature-flag checks, permission matrices):**
1. **Never write role branching as a binary ternary/if-else** (`role === 'admin' ? X : Y`) once the app has (or might realistically grow) more than two roles. Enumerate every known role explicitly — a `switch` with a `case` per role, or an object/map keyed by role — so adding a new role without updating every branching site produces a visible gap (a missing `case`) instead of an incorrect fallthrough into "whatever the `else` branch does."
2. **Every such mapping must have an explicit `default`/`else` arm that fails safe** — redirect to a neutral safe page (e.g. `/forbidden`, `/`) or throw, **never** fall through to another role's home path or construct a URL from a field that might be `undefined`/`null` for the actual role in hand.
3. **A redirect target that itself re-runs the same role-routing logic on load is a loop risk** — if the fallback for an unrecognized role points at a path that performs its own role check and redirects again, an unrecognized role produces an infinite bounce instead of a single clear failure. Trace where the fallback path actually leads before shipping it.
4. **When adding a new role anywhere in the app, grep for every existing role-branching site** (`role === 'admin'`, `user.role ===`, ternaries keyed on role, `roleHomePath`-style helpers) and confirm each one has a branch for the new role — the same "audit every reference" discipline as the section below, applied to role enumeration rather than page guards.
5. **Regression test**: call the role-routing helper with each known role AND with an unrecognized/未知 role value, asserting the fallback path is the safe default and does not itself redirect back into the same helper (no loop).

## Restricting a Shared Page to One Role Requires Auditing EVERY Inbound Reference, Not Just Adding the Guard (MANDATORY)

> 🔴 **Tickets #2748-#2756 (7-ticket incident chain):** a page reachable by multiple roles (e.g. `/reports/[id]`) was restricted to admin-only by adding a redirect guard at the top of the component. The guard itself was correct in isolation, but the page was linked from breadcrumbs, a "뒤로가기" back-link, a post-action redirect, and a sibling list page's row click — **none of which were updated**. Non-admin users who reached the page through any of those pre-existing entry points were redirected away with no explanation, and in one case a form submission finished successfully server-side but the user was bounced before seeing the confirmation. Each broken entry point was reported and fixed as its own separate ticket over several days because the original change didn't look for them.

**MANDATORY whenever adding or tightening a role/permission guard on a page or route that previously had broader access:**
1. **Before writing the guard, grep the whole app for every way to reach this route**: `href="/reports/` and template-literal equivalents (`` href={`/reports/${id}`} ``), `router.push(...)`, `redirect(...)`, breadcrumb arrays/config, nav menus, and any hardcoded back-link (`router.back()` is safe; a hardcoded `href="/reports/list"` is not — trace what LED here). Build this list first — do not add the guard and wait for bug reports to enumerate it for you.
2. For every inbound reference found, decide explicitly: does the linking page already filter to admin-only users (safe, no change needed), or can a non-admin reach it (must remove/hide the link, or point it somewhere the guard allows)? Do not leave a visible, clickable dead end.
3. **Also check post-action redirects INSIDE the page being restricted** (e.g. "저장 후 이 페이지로 이동") — a guard added to the destination page can silently strand a user who just performed a legitimate action that redirects there.
4. **TypeScript narrowing after a redirect guard**: a guard of the shape `if (role !== 'admin') { redirect(...); }` followed later by a comparison like `if (role === 'staff')` can make TS infer `role` as narrowed to `'admin'` past the guard (control-flow analysis treats the `redirect()` call as `never`-returning only if it's typed as `never` — otherwise TS may still narrow based on the preceding branch), producing a `"This comparison appears to be unintentional because the types 'admin' and 'staff' have no overlap"` build error on a comparison that is actually reachable at runtime. When adding a role guard, re-check every comparison against that variable further down the same function — don't just silence the error by casting; confirm whether the narrowing is TS being correctly stricter (dead code — remove it) or a false positive from an incompletely-typed role variable (widen the type/annotate explicitly).
5. Write the audit result into the ticket/PR description as a checklist of inbound references found and how each was handled — this is the artifact that would have caught tickets #2748-#2756 as one change instead of seven.

## Authentication Checklist

> 🔴 **Tickets #1220-1229:** 8 cascading security bugs from auth implementation.

| Item | Rule |
|------|------|
| Token generation | `crypto.randomBytes(32)` or JWT with `jose`. Never `mock_token_${user}` or `Math.random()` |
| Middleware | Validate token VALUE (JWT verify), not just existence |
| Session storage | DB-backed or JWT (stateless). Never in-memory `Map` |
| JWT secret | Lazy init inside function. Never module-level `throw`. **Production: MUST throw if unset. Dev: may use fallback** (see Part 7 — JWT Secret Fallback) |
| Cookie settings | `httpOnly: true`, `secure` in prod, `sameSite: 'strict'`, `maxAge`, `path: '/'` |
| Input validation | Model allowlist, reject `system` role, cap `max_tokens` server-side (Tickets #1193-1217) |
| IDOR prevention | Nested resources: `WHERE memo_id = ? AND book_id = ?` |
| Error logging | Every catch block MUST have `logger.error` before returning error response (Ticket #1223) |

```typescript
// JWT with jose (Edge Runtime compatible) — see Part 7 (JWT Secret Fallback) for getSecret() production/dev pattern
import { SignJWT, jwtVerify } from 'jose';
const token = await new SignJWT({ username })
  .setProtectedHeader({ alg: 'HS256' })
  .setExpirationTime('7d')
  .sign(getSecret());
```

---

## Middleware Rules

> 🔴 **Ticket #1338:** A `middleware.ts` file that exists but only has `export {}` (no function export) causes **Turbopack build failure**: `"Middleware is missing expected function export name"`. If `middleware.ts` exists, it MUST export a `middleware` function:
> ```typescript
> // ✅ CORRECT: middleware.ts must export a middleware function
> import { NextResponse } from 'next/server';
> import type { NextRequest } from 'next/server';
>
> export function middleware(request: NextRequest) {
>   return NextResponse.next(); // Pass-through if no logic needed
> }
>
> export const config = { matcher: ['/((?!_next/static|_next/image|favicon.ico).*)'] };
> ```
> If middleware is no longer needed, **delete the file entirely** — do not leave an empty export.

### Authentication Gating: Middleware ≠ Session, and Public Endpoints Stay Public (MANDATORY)

> 🔴 **Recurring Bug (Tickets #2051, #2070):** (a) `middleware.ts` only checks for the *presence* of a session cookie, not its validity. A stale/expired cookie passes the middleware, the page renders, then the first API call returns 401 and the user is stuck on a form showing a raw `"Unauthorized"` banner with no way forward (#2051). (b) A security ticket added a `requireSession()` guard to `/api/chat`, but `/chatbot` is a **public** page advertised as a free tool — logged-out visitors got 401 and a broken chatbot (#2070).

**Rule 1 — Middleware presence-check is NOT authentication.** Cookie-existence middleware is a coarse first gate only. Because an invalid cookie still passes it, every protected page MUST also handle API `401` on the client. With dozens of call sites, use the **shared `apiFetch` helper** (Tickets #2403, #2404 — 38+ files updated):

```typescript
// ✅ src/lib/apiFetch.ts — shared 401 redirect helper (MANDATORY for all authenticated fetches)
export class AuthRedirectError extends Error { constructor() { super('AuthRedirect'); } }
export function isAuthRedirect(err: unknown): err is AuthRedirectError {
  return err instanceof AuthRedirectError;
}

export async function apiFetch(input: RequestInfo, init?: RequestInit): Promise<Response> {
  const res = await fetch(input, init);
  if (res.status === 401) {
    // Full-page navigation so the new session cookie is read fresh by the server.
    window.location.href = '/login?redirect=' + encodeURIComponent(
      window.location.pathname + window.location.search
    );
    throw new AuthRedirectError();   // abort the caller's remaining logic
  }
  return res;
}
```

**Usage pattern in components:**
```tsx
// ✅ CORRECT: use apiFetch everywhere on protected pages
import { apiFetch, isAuthRedirect } from '@/lib/apiFetch';

const res = await apiFetch('/api/user/onboarding/step1', { method: 'PUT', body });
// res.status is guaranteed != 401; handle 2xx/4xx/5xx normally

// In catch blocks, silence AuthRedirectError (the browser is navigating away anyway):
try {
  const res = await apiFetch('/api/elderly');
  // ...
} catch (err) {
  if (isAuthRedirect(err)) return;    // ← swallow; browser is navigating to /login
  setError('データを取得できませんでした');
}

// ❌ WRONG: per-call inline redirect — misses other call sites; hard to audit
const res = await fetch('/api/elderly');
if (res.status === 401) { window.location.href = '/login?redirect=/'; return; }
// ❌ WRONG: surface the raw 401 as an error banner
if (!res.ok) setError(json.error); // → "Unauthorized" with no redirect, dead-end UX
```

**Rules:**
- **Replace ALL `fetch(...)` calls on authenticated pages with `apiFetch(...)`** — the initial boot/status call AND every submit/mutation. One missed call site is a zombie-session trap.
- **Exclude** `/api/auth/*`, `/api/health`, and external URLs — these do not require auth.
- `apiFetch` redirects to the **current path** (`location.pathname + location.search`), not a hardcoded `/`. The user returns to exactly where they were after re-login.
- When `apiFetch` is already imported from `AppShell.tsx` or another global component, do NOT re-implement it in individual pages.
- Write a unit test for `apiFetch`: 401 → `AuthRedirectError` thrown + `window.location.href` set; non-401 → resolved normally.

**Rule 2 — Do NOT add auth guards to endpoints that back public pages.** Before adding `requireSession()` to an API route, check whether any **public** (logged-out-accessible) page calls it. If so, the endpoint must stay public:
- Trace the callers of the route. If a public page (e.g. `/chatbot`, `/stt`, landing-page tools) hits it, adding auth breaks that page.
- When hardening a *batch* of routes for a security ticket, audit each one's callers individually — do not blanket-apply `requireSession()`. Keep abuse-prevention (input validation, model allowlist, `max_tokens` cap, IP rate-limiting) on public routes instead of an auth wall.
- If a route genuinely must be protected but is also linked from a public surface, the fix is to gate the *page/link*, not to 401 anonymous users on a tool they were told is free.
- **Always read `middleware.ts` first** — the middleware `matcher`/`PROTECTED_PREFIXES` determines which paths are intercepted at the edge. A route can have no middleware protection at all and still be blocked only by a `requireSession()` call in the handler. Removing that handler-level guard is the actual change; the middleware is already correct. Conversely, when adding a new public route, confirm it is NOT listed in the middleware matcher so it won't be redirected to login.

**Rule 3 — Never trust forgeable/legacy auth paths.** (Ticket #2065) A hardcoded fallback JWT secret + a legacy cookie path let attackers forge `{role:'admin'}` sessions. Fail closed: remove dead auth paths and hardcoded secrets entirely; do not keep a "just rotate the secret" half-measure.

**Rule 4 — Server-to-server / webhook routes with their OWN auth (e.g. a shared-secret header) must be excluded from the session middleware matcher (Ticket #2489).** A route meant to be called by an external system (mailer, automation, ingest webhook) that validates its own secret header (e.g. `X-Ingest-Secret`) is NOT a session-authenticated route — if it sits under a path the session middleware's matcher/`isPublicPath()` covers, the middleware intercepts the request FIRST and returns its own redirect/login response before the route handler's secret check ever runs. The external caller sees a 200 with login-page HTML (or a redirect) instead of the route's real 401/200, and the header is silently ignored — the endpoint is completely unreachable from outside.
- When adding a new server-to-server endpoint, add its exact path to the middleware's public/excluded-path list (the same pattern already used for `/api/health`) — do this explicitly; don't assume a new route is uncovered by the matcher just because it "looks internal".
- Session-authenticated sibling routes on the same resource (e.g. `/api/inquiries`, `/api/inquiries/[id]`) must stay covered — only the specific webhook/ingest path is excluded.
- Add a regression test asserting the public-path check returns true for the new route and false for its session-guarded siblings, plus a middleware-level test that the new route passes through without a token lookup while siblings still redirect.

**Rule 5 — A broad middleware `matcher` also intercepts `public/*` static asset requests, not just pages/APIs (Ticket #2551).** A `<img src="/logo.svg">` (or any `<img>`/`<link>`/CSS `url(...)` reference to a file under `public/`) is a plain HTTP GET for that exact path. If the middleware's `matcher` is broad (e.g. matches everything except a short exclude list), that GET is intercepted the same as a page request — an unauthenticated visitor requesting `/planof_logo.svg` gets redirected to `/login`, the browser receives login-page HTML instead of image bytes, and the `<img>` fails to load (`naturalWidth/Height === 0`) with no console error pointing at auth.
  - This bites hardest on **public, logged-out-accessible pages** (`/login`, `/register`, landing pages) — pages that only render correctly when logged in never surface the bug, because the static asset request happens to already carry a valid session.
  - **Preferred fix: inline the SVG as a React component** (`import Logo from '@/components/PlanofLogo'` rendering the raw `<svg>` markup) instead of referencing it via `<img src="/*.svg">`. An inlined SVG is bundled into the page's own JS/HTML response and never triggers a separate HTTP request, so it is structurally immune to middleware interception — this is why pages that already inline the logo (e.g. `/onboarding`, `/couple`) never showed the bug while `<img>`-based pages did.
  - **Alternative fix (when inlining isn't practical, e.g. large images/fonts):** explicitly exclude the asset path/extension from the middleware `matcher` (most starter matchers already exclude `_next/static`, `_next/image`, `favicon.ico` — extend the same negative-lookahead group to cover the asset, e.g. `.*\\.(?:svg|png|jpg|jpeg|webp)$`), so static files are never routed through the auth check at all.
  - **Before shipping any page reachable while logged out, check every `<img src="/...">`/`url(/...)` reference on that page against `middleware.ts`'s `matcher`** — if the matcher would catch that exact path, either inline the asset or extend the exclude list. Do not assume "it's just an image" is safe.
  - **Regression test:** a middleware-level test asserting the matcher/public-path check does NOT intercept the specific static asset path used by a public page; component-level test asserting the public page renders an inline `<svg>` (not an `<img>` element) for the logo, so a future edit reintroducing `<img src="/*.svg">` fails the test immediately.

### Rate Limiting for Public (Unauthenticated) Endpoints (MANDATORY)

> 🔴 **Ticket #2316:** The `/api/stt` endpoint was made public (no login required) to support a free tool, but without rate limiting, every anonymous request could trigger an expensive OpenAI API call. Any public endpoint that incurs per-call cost (AI API, SMS, email, transcription) MUST have rate limiting.

**MANDATORY when removing `requireSession()` from a route that calls an external paid API:**

1. **Add IP-based in-memory rate limiting** — single-instance deployments can use a module-level `Map` without Redis. Extract the limit constants so they can be tuned:
   ```typescript
   // ✅ src/lib/rateLimit.ts — in-memory IP rate limiter
   const RATE_LIMIT_WINDOW_MS = 10 * 60 * 1000; // 10 minutes
   const RATE_LIMIT_MAX_REQUESTS = 5; // per IP per window

   const store = new Map<string, { count: number; windowStart: number }>();

   export function checkRateLimit(ip: string): { allowed: boolean; retryAfterMs: number } {
     const now = Date.now();
     const entry = store.get(ip);
     if (!entry || now - entry.windowStart > RATE_LIMIT_WINDOW_MS) {
       store.set(ip, { count: 1, windowStart: now });
       return { allowed: true, retryAfterMs: 0 };
     }
     if (entry.count >= RATE_LIMIT_MAX_REQUESTS) {
       return { allowed: true, retryAfterMs: RATE_LIMIT_WINDOW_MS - (now - entry.windowStart) }; // blocked
     }
     entry.count++;
     return { allowed: true, retryAfterMs: 0 };
   }
   ```

2. **Apply rate limit check as the very first statement** in the handler, before parsing the body or calling any external API. Return 429 immediately on breach:
   ```typescript
   // ✅ CORRECT: rate-limit check before any expensive work
   export async function POST(request: Request) {
     const ip = getClientIp(request);
     const { allowed, retryAfterMs } = checkRateLimit(ip);
     if (!allowed) {
       return NextResponse.json({ error: 'Too many requests' }, {
         status: 429,
         headers: { 'Retry-After': String(Math.ceil(retryAfterMs / 1000)) },
       });
     }
     // ... proceed with expensive operation
   }
   ```

3. **🔴 Take the RIGHT proxy hop of `x-forwarded-for`, never the leftmost (MANDATORY, Ticket #2640):** containers behind Coolify/Traefik always see `127.0.0.1` on `request.ip`, so the client IP must come from `x-forwarded-for` — but that header is a client-supplied request header the caller can freely prepend to. `x-forwarded-for?.split(',')[0]` (the leftmost/first entry) is the **attacker-controlled** end of the chain — a caller sends `X-Forwarded-For: 1.2.3.4, <anything>` and the rate limiter keys off the spoofed `1.2.3.4`, giving unlimited attempts (this is exactly how Ticket #2640's OTP-verification brute-force bypassed its per-IP cap). Only the entry appended by **our own** trusted proxy (Traefik, one hop) is trustworthy — that is the *Nth-from-the-right* entry, not the first:
   ```typescript
   // ✅ src/lib/clientIp.ts — trusted-proxy-hop-aware client IP extraction
   const TRUSTED_PROXY_HOPS = Number(process.env.TRUSTED_PROXY_HOPS ?? '1');

   export function getClientIp(request: Request): string {
     const xff = request.headers.get('x-forwarded-for');
     if (xff) {
       const parts = xff.split(',').map((p) => p.trim()).filter(Boolean);
       // Traefik appends the real peer address as the LAST hop it adds; anything
       // to the left of that may be attacker-supplied. Read from the right.
       const idx = parts.length - TRUSTED_PROXY_HOPS;
       if (idx >= 0) return parts[idx];
     }
     const realIp = request.headers.get('x-real-ip');
     if (realIp) return realIp.trim();
     return 'unknown';
   }
   ```
   Use `getClientIp(request)` everywhere a client IP is needed for security decisions (rate limiting, lockout, audit logging) — never re-derive it inline with `.split(',')[0]`.

4. **Calibrate limits conservatively** (e.g. 5 requests per 10 minutes per IP) and document the reasoning in the constants. A legitimate user completes the flow in 1–2 requests; the cap should comfortably allow retries while blocking scripts.

5. **Write unit tests for the rate limiter separately** from route tests — use fake timers (`jest.useFakeTimers`) to assert window resets:
   - Within window, under limit → allowed
   - Within window, at/over limit → blocked
   - Two different IPs are independent
   - After window expires → counter resets

### Object-Level Ownership Checks (IDOR Prevention) (MANDATORY)

> 🔴 **Recurring Bug (Ticket #2067):** `residential-services` CRUD routes ran `requireSession()` but never verified that the requested record belonged to the caller. Any logged-in user who knew a `patientId`/`docId` could read, modify, or delete *another* user's records (care PII). **Authentication (who you are) is not authorization (what you may touch).**

**MANDATORY**: For any route that accesses a record owned by a specific user, every handler — `GET`, `POST`, `PUT`, `DELETE` — MUST verify ownership *after* `requireSession()`:

```typescript
// ✅ CORRECT: resolve the owner of the target record, then gate
const owner = await getElderlyById(patientId);
if (!owner || !owner.is_active) {
  return NextResponse.json({ error: 'Not found' }, { status: 404 });
}
if (session.role !== 'admin' && session.sub !== owner.assigned_user_id) {
  return NextResponse.json({ error: 'Forbidden' }, { status: 403 });
}
// ...proceed

// ❌ WRONG: session present, but no ownership check → IDOR
const doc = await getDocumentById(docId);   // anyone logged in can read/edit/delete
```

**Rules:**
1. **Gate every verb, not just GET** — POST/PUT/DELETE leak and corrupt data even more than reads. For POST, validate the *body-supplied* owner id (`patient_id`) too — never trust attacker-supplied foreign keys.
2. **404 for missing/inactive, 403 for not-yours** — and keep the `admin` bypass explicit.
3. **Resolve ownership from the record, not the request** — for `[id]` routes, load the record, then load its owner via the record's FK, then compare to `session.sub`. Don't trust an owner id passed in the query string.
4. **Copy an already-safe sibling route's pattern** (e.g. `document-snapshots/[id]`) rather than inventing a new gate — consistency prevents missed handlers.

> 🔴 **Recurring variant — signed-URL / file-serving endpoints (`[CODE REVIEW]` finding):** `GET /api/.../images/url?key=...` issued a presigned S3 URL after only checking `requireSession()` + a format check on `key` (`looksLikeImageKey`). It never verified the session user actually OWNS the record the `key` belongs to. Because the `key` (S3 object key) is exposed in an earlier GET response (`item.images[].s3_key`), any authenticated user who obtained a key — including another tenant's — could fetch a working presigned URL for someone else's private file. This is easy to miss because a "get a signed URL" route doesn't look like CRUD-on-a-record; it feels like a pure utility endpoint, so the ownership gate other record routes have gets skipped.

**MANDATORY for any endpoint that issues a signed/presigned URL, or otherwise serves a file, keyed by a storage key/token rather than a route `[id]`:**
- Reverse-resolve the owning record from the key (e.g. `s3_key → assessment_id` via a DB lookup), then apply the SAME ownership check as the record's own CRUD routes (session user matches the record's owner, or `admin` bypass). Never treat "the caller supplied a valid-looking key" as proof of authorization.
- A format/prefix check on the key (e.g. must start with `assessments/images/`) is a sanity check, not an authorization check — keep it, but it does not replace the ownership lookup.
- Apply this to every signed-URL-issuing route (images, attachments, exports, documents) — audit them as a group, since they share the same easy-to-miss shape.

### Internal Consistency Checks Are Not the Same as Caller-Authorization Checks (MANDATORY — Ticket #3096)

> 🔴 **Ticket #3096 (`[CODE REVIEW]`):** After a prior review fix added an IDOR guard — `SELECT group_id FROM ward_group WHERE ward_id = ? AND group_id IN (?)` before inserting `nurse_group` rows — the query used the **request body's** `input.wardId` as the reference ward. That only proves "this `group_id` belongs to this `ward_id`" (data consistency); it never asks "is the calling admin actually allowed to manage this `ward_id`?" (caller authorization). A ward-A admin could send `wardId=B` together with a `group_id` that genuinely belongs to ward B, pass the check, and reassign a nurse into ward B — a full ward jump the consistency check was never designed to catch.

A query that validates "does X belong to Y" only protects against malformed/cross-linked data. It does **NOT** protect against a caller acting outside their own authorized scope, because Y itself may be attacker-controlled input.

**MANDATORY when validating a client-supplied child ID against a client-supplied parent/scope ID (e.g. `group_id` against `wardId`, `item_id` against `folder_id`):**
1. **Never use a request-body value as the reference point for both the consistency check and the authorization boundary.** Resolve the caller's actually-authorized scope from the session (role, assigned ward(s)/org) BEFORE running any "does X belong to Y" query — the reference value used to enforce the authorization boundary must come from the session, never from the request.
2. **Run two separate checks, not one:** (a) does the target record's parent match what the caller claims (data consistency — request input is fine here), and (b) is the caller authorized over that parent (authorization — MUST use session-derived scope). Passing (a) alone is not sufficient to proceed.
3. **Make the scope-check a named, reusable gate** (e.g. `assertAdminManagesWard(session, wardId)`) so every route touching a scoped resource calls the same function, instead of re-deriving ad hoc logic per route where one route can easily be missed.
4. **Any field whose value determines an authorization boundary (ward, tenant, org, group) must be independently re-verified against the caller's scope every time it appears in a mutating request** — including when the client is "just carrying forward the existing value" (see the partial-update section below); a stale or attacker-modified echo of that field is still an authorization-relevant input.

### A Scope-Authorization Gate Added to Fix One HTTP Verb Must Be Swept to EVERY Verb on That Resource, Especially DELETE (MANDATORY — Ticket #3099)

> 🔴 **Ticket #3099 (`[CODE REVIEW]`):** The same commit that added `assertAdminManagesWard(user, wardId)` to `POST`/`PUT /api/nurses` (fixing Ticket #3096's ward-scope IDOR) left the `DELETE /api/nurses/[id]` handler with only `requireAdmin()` — no check that the target nurse's ward is one the calling admin actually manages. Every review and fix had focused on the verb the finding described; DELETE, which nobody had exploited yet, never got the same gate. It was latent only because every admin in the current dataset happened to have `wardId = null` — the moment a ward-scoped admin role is introduced, DELETE becomes a live horizontal-privilege-escalation path identical to the one already fixed on POST/PUT.

**MANDATORY whenever you add or fix an authorization/scope-check gate on a resource that has more than one HTTP handler (GET/POST/PUT/PATCH/DELETE) in the same route file or sibling `[id]` route:**
1. **Treat the fix's scope as "this resource," not "this verb."** Before closing out the ticket, `grep` the route file(s) for every exported HTTP method and confirm each mutating one (POST/PUT/PATCH/DELETE) calls the same gate function — not a re-derived or partial check.
2. **DELETE is the highest-priority verb to check, and the easiest to skip** — a CODE REVIEW finding is usually phrased around the verb where the vulnerable data flow was spotted (often a read or an update), and DELETE routes are frequently reviewed/tested less because they don't return a body to inspect. A missing DELETE gate is not a lower-severity gap than the verb that was fixed; it is usually the most destructive one.
3. **Reuse the exact same named gate function** (e.g. `assertAdminManagesWard`) across every handler — never write a second, slightly different scope check "for DELETE" that could drift from the original.
4. **Add one test per HTTP verb on the resource**, not just for the verb the original ticket was about: ward-mismatch → 403 + no mutation performed; ward-match → success; missing target → 404 raised before the scope check even runs (see Object-Level Ownership Checks above for the 404-vs-403 ordering).

### Permission-Scoping Fields (Arrays or IDs) — Explicit Intent Only, Never Silent Fail-Open or Cascading Deletes (MANDATORY — Tickets #3089–#3094)

> 🔴 **Tickets #3089–#3094 (`[CODE REVIEW]` chain, same feature):** One feature branch that added ward/group-based access scoping to a nurse-management API produced six consecutive review findings, all variations of one root problem — **a field that determines a user's access scope was treated like an ordinary data field.**
> - **#3089/#3091:** Screens that don't edit `groupIds` (basic-info edit, login-ID change) echoed back `nurse.groupIds` from the screen's load-time snapshot on every `PUT`. When that snapshot was empty or stale, the server either wiped the group scope (fail-open) or clobbered another admin's concurrent change (lost update) — from a save that had nothing to do with groups.
> - **#3092:** The array parser silently `.filter()`-ed out invalid elements (`['abc']`, `[0]`, `[-1]`) instead of rejecting them, so an all-invalid payload quietly became `[]` — which the server interpreted as "explicitly cleared," collapsing the access restriction to unrestricted.
> - **#3090/#3094:** Changing `wardId` (or even leaving `groupIds` unsent while `wardId` drifted) triggered an unconditional `DELETE FROM nurse_group WHERE nurse_id = ?` as a side effect of a request that never intended to touch group scope — in one direction stripping legitimate access the user should have kept (#3090), in the other collapsing to unrestricted access (#3094).
> - **#3093:** The `group_id` values that DID survive validation were still inserted without confirming they belonged to the target ward at all (continued by the IDOR in #3096 above).

The common failure mode: **"key omitted," "key present but empty," and "key present with all-invalid elements" got conflated into the same `[]`, and this schema's convention of "zero rows = no restriction = full access" turned every one of those conflations into a privilege escalation.** Any permission-scoping field with that same "empty = unrestricted" semantic is exposed to the same bug class.

**MANDATORY:**
1. **A screen must never send a field it does not edit.** If a screen edits `name`/`loginId` but not `groupIds`/`wardId`, its save payload must omit those keys entirely — do not "safely" echo the current value back "just in case." An omitted key and an explicitly-empty value MUST stay distinguishable end-to-end; the client is responsible for sending only what it actually changed.
2. **The server must treat "key absent from the body" as "leave unchanged," and "key present but an empty array" as "explicit intent to clear"** — and the two must produce genuinely different SQL (no `UPDATE`/`DELETE` triggered by an omitted key). Never let the array-parsing step collapse "not sent" and "sent empty" into the same `undefined`/`[]` before the handler can tell them apart.
3. **Never let invalid array elements silently disappear via `.filter()`.** For any array field that gates access/permissions, reject the whole request with 400 if any element fails validation — do not silently process the valid subset. Reserve `.filter()`-style leniency for display-only or non-security data.
4. **A change to one field must not cascade-delete an unrelated permission-scoping table unless the request explicitly asked for it.** If changing `wardId` must also reconcile `nurse_group`-style rows, remove only the rows that are now invalid (`... AND group_id NOT IN (SELECT ... WHERE ward_id = ?)`), not the entire set — or require the client to send the replacement set explicitly and reject (400) a scope-changing request that omits it.
5. **Never let "zero rows in a scoping join table" implicitly mean "no restriction."** If the domain genuinely needs an "unrestricted access" state, model it as an explicit column/flag (e.g. `group_restricted: boolean`), not the absence of rows — absence should mean "not yet assigned" (and probably be rejected on write), never be silently interpreted as "everything."
6. **Regression tests for this class of bug must assert the SQL/queries that actually ran, not just the HTTP response** — e.g. assert `DELETE FROM nurse_group` (or equivalent) is NOT called when the scoping field is omitted, IS called (scoped, not blanket) when the parent field legitimately changes, and the route returns 400 (not 200 with `[]`) when every array element fails validation.
7. **A validation guard fixed on one branch of an if/else-if chain does not protect the OTHER branches that can independently reach the same protected state** (Ticket #3101, reproducing this exact vulnerability class after #3089–#3094 were fixed): the fix for #3094 added a "reject if this would leave `groupIds` empty while narrowing `wardId`" check inside `else if (wardChanged) { ... }` — but `if (input.groupIds !== undefined) { ...apply groupIds directly, no check... }` is evaluated FIRST and returns before the `else if` is ever reached, so a request that sends `groupIds: []` directly (instead of triggering it via a `wardId` change) still collapses to unrestricted access, completely bypassing the guard that was just added. When you find yourself fixing a bug by adding a check inside one branch of a conditional chain: (a) enumerate every OTHER branch (and every path that skips the chain entirely) that can produce the same end state the check is meant to prevent, and confirm each one either goes through the identical check or is provably impossible to reach that state, and (b) prefer moving the invariant check OUT of the branch entirely and applying it once, after all branches, against the final computed value — a check against "the value about to be written," not "the code path that changed it," cannot be bypassed by a sibling branch.

## In-Memory Server-Side Caches Keyed by User Input Must Be Bounded (MANDATORY)

> 🔴 **Ticket #2652:** An address-lookup API cached results in a module-level `const cache = new Map<string, Result>()` keyed by the `prefecture` query parameter, to avoid recomputing on repeat requests. Because the key came directly from user input with no validation and no eviction, every distinct (including bogus/typo'd/malicious) `prefecture` value created a new permanent entry — the cache grew without bound and the process's memory usage climbed until OOM.

**MANDATORY for any module-level (or otherwise process-lifetime) cache keyed wholly or partly by a request parameter, query string, or other user-controlled input:**
1. **Prefer allowlist-gated caching when the valid key space is small and known** — only cache (or even process) keys that match a known-valid set, so an attacker cannot inflate the cache with junk keys:
   ```ts
   const VALID_PREFECTURE_NAMES = new Set(['북해도', '아오모리', /* ... all 47 */]);

   function getCached(prefecture: string): Result | undefined {
     if (!VALID_PREFECTURE_NAMES.has(prefecture)) return undefined; // never cache/serve unknown keys
     return cache.get(prefecture);
   }
   ```
2. **When the key space is NOT small/enumerable, cap the cache size with LRU eviction** instead of an allowlist:
   ```ts
   const MAX_CACHE_ENTRIES = 500;

   function setWithLruEviction<K, V>(cache: Map<K, V>, key: K, value: V): void {
     if (cache.has(key)) cache.delete(key); // re-insert to mark as most-recently-used
     cache.set(key, value);
     if (cache.size > MAX_CACHE_ENTRIES) {
       const oldestKey = cache.keys().next().value; // Map preserves insertion order
       cache.delete(oldestKey);
     }
   }
   ```
3. **Never size an in-memory cache assuming "the valid inputs are limited" without actually enforcing that assumption in code** — a `Map` with no cap trusts the caller to only ever send valid keys, which is never a safe assumption for anything reachable from a public route.
4. **Regression test**: assert that after inserting more than the cap (or more than the allowlist size) distinct keys, the cache's `size` never exceeds the configured bound / never contains a non-allowlisted key.

## tsconfig.json Settings

> 🔴 **Ticket #1340:** Next.js requires `"jsx": "preserve"` in `tsconfig.json` and will forcibly rewrite it on every build if set to `"react-jsx"` or any other value, producing a warning: `"jsx was set to preserve (next.js implements its own optimized jsx transform)"`. Always set `"jsx": "preserve"` to avoid this recurring warning.

### Exclude Non-App Test Directories from Compilation

> 🔴 **Ticket #1396:** `tsconfig.json` with `"include": ["**/*.ts", "**/*.tsx"]` pulls in `e2e/` test files that import `@playwright/test` (a devDependency not available at build time), causing build failure: `Cannot find module '@playwright/test'`.

**MANDATORY**: If you create an `e2e/` or `playwright/` directory, add it to `tsconfig.json` `exclude`:
```json
{
  "exclude": ["node_modules", ".next", "e2e"]
}
```
E2E test directories (`e2e/`, `playwright/`, `cypress/`) must NEVER be compiled by `next build`. Only `src/test/` (Jest unit tests) should be in the compilation scope — they use `jest-environment-jsdom`/`node` and don't require external test runners.

### `tsconfig.json` Compiler-Option Values Must Match THIS Project's Pinned TypeScript Version, Not Whatever `tsc` Is on the Verifier's PATH (MANDATORY)

> 🔴 **Ticket #2730:** a `tsconfig.json` was written with `"ignoreDeprecations": "6.0"`. This value only exists starting TypeScript 6.0, but the project's `package.json` pins TypeScript **5.9.3**, whose compiler rejects `"6.0"` as an invalid value for that option — build failed with `TS5103`. The value had been verified as "valid" by running a global/ad hoc `tsc` on the machine, which happened to be version 6.0.3 — a different TypeScript than the one `npm ci`/`next build` actually invokes for this project.

**MANDATORY when setting any version-gated `tsconfig.json` compiler option** (`ignoreDeprecations`, or any option whose accepted values changed across TS releases):
1. **Check the value against the TypeScript version actually pinned in this project's `package.json`** (`typescript` under `devDependencies`), never against a global `tsc --version` or whatever happens to be preinstalled in an ad hoc verification shell — those can silently be a different (often newer) version than what the deploy pipeline's `npm ci` installs.
2. If you must sanity-check a tsconfig by actually invoking `tsc`, invoke the **project-local** binary (`./node_modules/.bin/tsc` or `npx tsc` from inside the project directory after `npm ci`/`npm install`, which resolves to the pinned version) — not a bare `tsc` that could resolve to a globally installed version.
3. When choosing a value for a version-gated option, pick the value valid for the pinned major version as documented for that TS release — do not carry over a value that "worked when I checked" from a different TypeScript version.

---

> See the "MANDATORY - Required Items" list at the top of this file for the consolidated checklist. Per-Part rules above are authoritative; the top-of-file list is the quick-reference summary.

---

# Part 8: Accessibility (ARIA) — MANDATORY

> 🔴 **Recurring Bug Pattern (Tickets #1515-#1528 — 14 tickets in a single sprint):** Forms created without ANY accessibility support — missing labels, missing aria-invalid, missing focus management, missing autocomplete. These bugs cascade: fixing one reveals the next. **Apply ALL rules below when creating ANY form.**

## Form Labels (MANDATORY)

> 🔴 **Ticket #1515:** All form inputs had no `id`, no `<label>`, no `aria-label`. Screen readers could not identify any field.

Every `<input>` MUST have an associated `<label>` with `htmlFor`/`id` pairing:

```tsx
<label htmlFor="login-username" className={styles.label}>아이디</label>
<input id="login-username" type="text" name="username" autoComplete="username" />

<label htmlFor="login-password" className={styles.label}>비밀번호</label>
<input id="login-password" type="password" name="password" autoComplete="current-password" />
```

**Rules:**
- Labels MUST be **visually visible** — do NOT use `sr-only`/screen-reader-only CSS (Ticket #1519). Sighted users lose context once placeholder disappears on typing.
- Each page's `<title>` MUST be unique and descriptive via Next.js metadata: `export const metadata = { title: '로그인' }` with root layout template `{ template: '%s | AppName' }` (Ticket #1516)
- Forms MUST have `method="post"` on credential forms — prevents credential leakage via URL on JS failure (Ticket #1512)
- Inputs MUST have `name` attribute for native form semantics in SSR HTML (Ticket #1514)

## autocomplete Attributes (MANDATORY)

> 🔴 **Ticket #1513:** All inputs had empty `autocomplete=""`, triggering browser warnings and breaking password managers.

| Field | autocomplete Value |
|-------|-------------------|
| Username/email (login) | `username` |
| Password (login) | `current-password` |
| Password (register) | `new-password` |
| Password confirm (register) | `new-password` |

## aria-invalid on Error (MANDATORY)

> 🔴 **Tickets #1520, #1523, #1528:** Form fields not marked `aria-invalid` after validation/server errors. Screen readers could not identify which fields were in error state.

```tsx
const [error, setError] = useState('');
const [isInvalidCredentials, setIsInvalidCredentials] = useState(false);

// On 401 response:
setIsInvalidCredentials(true);

// On 500 response — do NOT set aria-invalid (server error, not user error):
setError('서버 오류가 발생했습니다.');

<input
  id="login-username"
  aria-invalid={isInvalidCredentials}
  aria-describedby={error ? 'login-error' : undefined}
/>
```

**Rules:**
- `aria-invalid="true"` ONLY for user-correctable errors (401 wrong credentials, validation failure)
- `aria-invalid` must NOT be set for server errors (500) — the user's input may be correct (Ticket #1528)
- Clear `aria-invalid` when user starts typing again
- Password confirm field: set `aria-invalid={!!passwordConfirmError}` when passwords don't match (Ticket #1520)

## Error Message Containers (MANDATORY)

> 🔴 **Tickets #1524, #1526:** Error divs had no `id`, preventing `aria-describedby` association with input fields.

```tsx
{error && (
  <div id="login-error" role="alert" tabIndex={-1} ref={errorRef}>
    {error}
  </div>
)}
```

**Rules:**
- Error containers MUST have a stable `id` attribute
- `role="alert"` containers MUST NOT have `aria-live="polite"` — this **overrides** the implicit `aria-live="assertive"`, downgrading announcement urgency (Ticket #1517)
- Input fields MUST have `aria-describedby` pointing to the error container's `id` when error is active
- Remove `aria-describedby` when error clears

## Static aria-live Regions (MANDATORY)

> 🔴 **Ticket #1522:** Dynamically inserting an element with `aria-live` and content simultaneously is NOT reliably announced by screen readers.

Inline validation error containers MUST be **static** (always in DOM), with content updated dynamically:

```tsx
// ✅ CORRECT: Static container, content changes trigger announcement
<p id="register-password-confirm-error" aria-live="polite">
  {passwordConfirmError || ''}
</p>

// ❌ WRONG: Dynamic insertion — screen readers miss the announcement
{passwordConfirmError && (
  <p id="register-password-confirm-error" aria-live="polite">
    {passwordConfirmError}
  </p>
)}
```

## Duplicate ARIA Announcements (MANDATORY)

> 🔴 **Ticket #1525:** Same error text in both `role="alert"` (assertive) and `aria-live="polite"` elements causes double screen reader announcement.

When a server responds with a field-specific error (e.g., 409 duplicate username):
- Set ONLY the **field-level** error (e.g., `usernameError`) — do NOT also set the server error state
- Use `return` after setting field error, do NOT `throw` into catch block that sets a separate `error` state

## Focus Management After Errors (MANDATORY)

> 🔴 **Ticket #1518:** Focus dropped to `<body>` after form submission error. Keyboard users had to re-Tab through entire page.

```tsx
const errorRef = useRef<HTMLDivElement>(null);

useEffect(() => {
  if (error && errorRef.current) {
    errorRef.current.focus();
  }
}, [error]);

<div id="login-error" role="alert" tabIndex={-1} ref={errorRef}>
  {error}
</div>
```

**Rules:**
- After submission error, programmatically focus the error message element
- Error element needs `tabIndex={-1}` to be focusable
- Use `useRef` + `useEffect` for focus management

## Error Message Auto-Clear (MANDATORY)

> 🔴 **Ticket #1510:** Server error messages persisted while user edited fields, showing stale errors alongside new validation.

Clear server error state in ALL input `onChange` handlers:

```tsx
onChange={(e) => {
  setUsername(e.target.value);
  setError('');              // Clear server error
  setIsInvalidCredentials(false); // Clear field invalid state
}}
```

## Password Validation (MANDATORY)

> 🔴 **Ticket #1511:** Register form accepted 1-character passwords with no minimum length enforcement.

- Client-side: Enforce minimum 6 characters, show inline error if shorter
- Disable submit button until all validation passes: `disabled={!username || password.length < 6 || password !== passwordConfirm}`
- Server-side: Always validate independently (defense in depth)

## Korean/CJK Web Font (MANDATORY)

> 🔴 **Ticket #1514 (Korean), #1656 (Japanese, Browser Test):** All Korean/Japanese text invisible on systems without matching system fonts (Linux, CI, headless browsers). Ticket #1656 specifically — the page CSS listed `'Hiragino Sans', 'Hiragino Kaku Gothic ProN'` as the only Japanese fonts; these are macOS-exclusive, so Linux/headless Chromium rendered hero text as blank glyphs. Browser Test flagged it before any user saw it.

**Rule**: If the UI contains Korean or Japanese copy, a **web font** MUST be loaded via a runtime Google Fonts CSS2 `<link>` (or `@font-face`). System-font-only stacks (`-apple-system`, `Hiragino*`, `Apple SD Gothic*`) are NEVER sufficient — they only exist on macOS/iOS.

🚫 **Do NOT use `next/font/google`** (the `import { X } from 'next/font/google'` API) for this — it fetches the font file from `fonts.gstatic.com` at `next build` time, and this factory's build hosts have no outbound network access, so it fails the build 100% of the time (Ticket #3278; full rationale/migration in Part 151). The code samples below use the runtime-`<link>` mechanism directly so this section is not itself a trap.

```tsx
// app/layout.tsx <head> — Korean UI: runtime link, no build-time network fetch
<head>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossOrigin="anonymous" />
  <link
    rel="stylesheet"
    href="https://fonts.googleapis.com/css2?family=Noto+Sans+KR:wght@400;700&display=swap"
  />
</head>
<html lang="ko">
  <body>{children}</body>
</html>
```

```tsx
// app/layout.tsx <head> — Japanese UI (Ticket #1656): runtime link, no build-time network fetch
<head>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossOrigin="anonymous" />
  <link
    rel="stylesheet"
    href="https://fonts.googleapis.com/css2?family=Noto+Sans+JP:wght@400;500;600;700;800&display=swap"
  />
</head>
<html lang="ja">
  <body>{children}</body>
</html>
```

```css
/* globals.css :root — declare a CSS variable so every consumer can reference
   var(--font-noto-sans-jp)/var(--font-noto-sans-kr) instead of hardcoding the font name */
:root {
  --font-noto-sans-jp: 'Noto Sans JP', sans-serif;
  --font-noto-sans-kr: 'Noto Sans KR', sans-serif;
}
body {
  font-family: var(--font-noto-sans-jp), -apple-system, 'Hiragino Sans', sans-serif; /* or --font-noto-sans-kr */
}
```

**Inline `<style>` blocks and page-scoped CSS must also reference the variable at the FRONT of the stack** (Ticket #1656 — `layout.tsx` loaded the font correctly but per-page PAGE_CSS overrode `font-family` with a Hiragino-only stack, so the Noto Sans JP load was ignored on those pages):

```tsx
// ✅ CORRECT: page-level CSS prepends the web font variable + named fallback
body { font-family: var(--font-noto-sans-jp), 'Noto Sans JP', -apple-system, 'Hiragino Sans', sans-serif; }

// ❌ WRONG: per-page CSS overrides layout.tsx font, Hiragino-only → invisible off macOS
body { font-family: -apple-system, 'Hiragino Sans', 'Hiragino Kaku Gothic ProN', sans-serif; }
```

Also set in CSS Modules for any element that sets its own `font-family`: `font-family: var(--font-noto-sans-jp), 'Noto Sans JP', sans-serif;` (or the Korean equivalent) — the variable is only useful where something actually references it.

**The `:root` variable must actually be referenced by `body`'s `font-family`, and form controls must explicitly inherit it (MANDATORY — Tickets #1739, #1762):**

> 🔴 **Ticket #1739:** the web-font CSS variable was declared in `:root` but no rule's `font-family` ever referenced it — the variable existed but was never USED. All Japanese text rendered as invisible glyphs. (Historically this happened via `next/font/google`'s `.variable` being applied to `<html>` with no `.className` on `<body>`; the same failure shape — variable declared but unreferenced — applies equally to the `:root`/CSS2-`<link>` mechanism above if `body { font-family: var(--font-noto-sans-jp), ...; }` is omitted.)
> 🔴 **Ticket #1762:** `<button>` label rendered as blank rectangles. Browsers default `<button>` `font-family` to `Arial` — no CJK glyphs. The body declaration does NOT cascade to `<button>`/`<input>`/`<select>` without explicit `font-family: inherit`.

1. **`body`'s `font-family` MUST actually reference the `--font-*` variable** declared in `:root` (as shown in the code sample above) — declaring the variable alone does nothing; some rule must consume it.
2. **In `globals.css`, force form controls to inherit** — browsers default `<button>`/`<input>`/`<select>` to `Arial`, which has no CJK glyphs, and they do NOT inherit `font-family` from `<body>` by default:
   ```css
   input, textarea, select, button { font-family: inherit; }   /* MANDATORY — UA defaults to Arial */
   ```

**Verification:**
- DevTools computed `font-family` on `<body>` must contain `Noto Sans JP` (or `Noto Sans KR`). `Times New Roman` / `serif` = variable not referenced by any rule, or the CSS2 `<link>` failed to load.
- Confirm in a non-macOS environment (Browser Test covers dev deploys). A green hero block with only Latin/digits visible is the diagnostic signature.

**Regression test** — read `src/app/layout.tsx` and `src/app/globals.css` and assert (1) `layout.tsx`'s `<head>` contains a Google Fonts CSS2 `<link>` (not a `next/font/google` import), (2) `globals.css` `:root` declares a Noto Sans variable AND `body` references it, (3) `button` appears in the `font-family: inherit` selector list.

**Every selector in a page-scoped CSS Module that sets `font-family` must be audited individually — not just the top-level `.page`/`body` rule (MANDATORY — Tickets #2526, #2527, recurrence of #1656):**

> 🔴 **Ticket #2526:** `legal-commerce.module.css` set `font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Hiragino Sans", sans-serif` on its `.page` rule — a brand-new page-scoped module written from scratch rather than copied from `login.module.css`/`globals.css`, so it never inherited the app's CJK font contract. Every Japanese character in the `<h1>` heading and the `ホームに戻る` back-link rendered as a tofu box on the Linux deploy host.
> 🔴 **Ticket #2527 (same page, next day):** Fixing `.page` was not enough — the SAME module file also set the identical bad font stack directly on `.commerce-table dt` and `dd` rules (a two-column definition list). Because these selectors set `font-family` explicitly rather than relying on inheritance from `.page`, the earlier fix to `.page` did not cascade to them, and all `<dt>` term labels rendered as solid-color blocks with invisible text.

- When creating a **new** CSS Module for a **new** page (not editing an existing one), grep the new file for every `font-family` declaration before considering the page done: `grep -n "font-family" src/app/**/*.module.css` for the file you just wrote. **Every single hit** must include the app's web-font variable (`var(--font-noto-sans-jp)` / `var(--font-noto-sans-kr)`) at the front of its stack — not just the outermost container rule.
- Do not assume child-element inheritance covers you: any selector — `dt`, `dd`, `th`, `h1`-`h6`, a button/label class — that sets its OWN explicit `font-family` breaks the cascade from the parent and must repeat the correct web-font stack itself.
- The safest default when writing a brand-new page-scoped CSS Module: **copy the font-family value verbatim from an existing module in the same project** (e.g. `login.module.css`) rather than writing a fresh font stack from memory/training-data defaults (which tend to be the macOS-only `-apple-system, BlinkMacSystemFont, "Segoe UI", "Hiragino Sans"` stack).
- **Regression test**: for every new CSS Module, assert (via reading the file content in the test) that each rule containing `font-family` also contains `Noto Sans JP` (or KR) — not just the rule you happened to fix.

### A Version-Restricted or Subsetted CJK Font Can Silently Cover Kana But NOT Kanji (or Vice Versa) — Verify Real Glyph Coverage, Don't Trust the Config (MANDATORY)

> 🔴 **Ticket #2670 (historical — found via `next/font/google`, but the lesson is about glyph coverage, not that specific API):** A project used `next/font/google`'s `Noto_Sans_JP({ subsets: ['latin'] })` (at the time shown as "CORRECT" elsewhere in this guide — this API is now banned outright, see Part 151). Japanese kana rendered fine, but kanji characters rendered as tofu boxes. Root cause: the requested subset list only actually offered `['cyrillic', 'latin', 'latin-ext', 'vietnamese']` — there was no `'korean'`/`'japanese'` subset to request, so `subsets: ['latin']` never pulled in CJK glyph coverage at all; the font still rendered because the OS/browser silently fell back to a system CJK font for the kanji it couldn't find, which is why kana (present in `latin`'s adjacent ranges in some fallback fonts) partially worked while kanji didn't.

**The unrestricted Google Fonts CSS2 `<link>` this guide now mandates (see the "Korean/CJK Web Font" section above) does not have this specific failure mode** — the CSS2 endpoint serves the full font family rather than a version-restricted JS-API subset. This subsection is kept as a **verification discipline**, because the underlying risk (a CJK font that *appears* to load but is silently missing coverage for part of the script) can resurface with any font source, including a mis-scoped CSS2 `family=` query param or a self-hosted `next/font/local` subset:

1. **Do not trust that "a CJK font is configured" means "all CJK glyphs in this project's text are covered."** Kana and kanji (or Hangul jamo vs. syllable blocks) can have different coverage even within the same nominal font family/version.
2. **When any CJK character in the UI renders as a tofu box (□) or a visibly different fallback typeface despite a web font being loaded**, do not assume the code is correct because it matches this guide's example — verify by inspecting the actually-loaded font's glyph coverage (browser devtools Network tab / Font inspector) for the specific characters in question.
3. **If a font is missing coverage, widen the CSS2 `family=` query to the full family** (drop any narrowing subset/weight-only parameters that might be excluding a script range) rather than reaching for a second, narrower font as a patch.
4. **Regression test**: cannot be purely visual in CI — at minimum, manually verify kanji/hanja rendering in a real browser after any font configuration change, and note in the PR/ticket description which specific CJK characters were checked.

## CJK Text Mixed With ASCII Digits/Units Must Use `word-break: keep-all` on Mobile, Not the Browser Default (MANDATORY)

> 🔴 **Ticket #2727:** Japanese text mixed with ASCII numbers and unit strings (e.g. `約3,620万円`, `第2表`) wrapped mid-word on narrow mobile viewports — the browser default line-breaking treats CJK text as breakable at any character boundary, but a run of ASCII digits/letters embedded inside a CJK sentence got split awkwardly (e.g. across a number, or between a number and its unit), which is both visually broken and, for numeric values, easy to misread. This is a distinct problem from the CJK web-font sections above (glyph availability / tofu boxes) — the font renders fine here; it's the line-wrapping algorithm that's wrong.

**MANDATORY for any container that renders CJK (Korean/Japanese) prose mixed with ASCII numbers, units, or inline Latin terms, especially where it must reflow on mobile widths:**
```css
/* ✅ CORRECT — keep-all avoids breaking mid-word runs of ASCII inside CJK text;
   overflow-wrap still allows breaking an unbreakable long token as a last resort */
.proseWithMixedScript {
  word-break: keep-all;
  overflow-wrap: break-word;
}
```
1. Apply this to any text block where CJK sentences contain embedded numbers/units/Latin abbreviations — not just headings; body copy and table cells are equally affected.
2. `word-break: keep-all` alone can let a genuinely very long unbreakable token overflow its container — always pair it with `overflow-wrap: break-word` (or `word-wrap: break-word`) so long tokens still wrap as a fallback rather than overflowing.
3. Do not use plain `word-break: break-all` for CJK+ASCII mixed content — that is the setting that CAUSES the mid-number/mid-word breaks described above; it's appropriate only for pure-CJK text with no embedded ASCII runs that need protecting.
4. Verify visually at the narrowest supported mobile viewport (this guide's other mobile-table sections use 388px as the reference width) with real mixed-script sample text containing numbers, not lorem-ipsum placeholder text.

## Emoji Glyph Compatibility — Avoid Unicode 7.0+ Emoji in UI Labels (MANDATORY)

> 🔴 **Ticket #1804:** The 🗺 (U+1F5FA WORLD MAP) emoji in a button label rendered as `□` (tofu) on the deployed dev server. Other emoji on the same page — 📞 (U+1F4DE), 🏥 (U+1F3E5) — rendered correctly. The differentiator was Unicode version: 📞 / 🏥 are **Unicode 6.0** (2010), 🗺 is **Unicode 7.0** (2014). The Linux server's default font stack (Noto Color Emoji on the deploy host, or no emoji font at all in some container images) lacks glyphs for Unicode 7.0+ codepoints, so they fall through to tofu.

**The same risk applies to:** ⛑️ (U+26D1, 7.0), 🛒 (U+1F6D2, 9.0), 🛍️ (U+1F6CD, 7.0), 🥲 (U+1F972, 13.0), 🪐 (U+1FA90, 12.0), and basically every emoji added after 2014. macOS/iOS render them via Apple Color Emoji; Linux containers and many headless Chromium builds do NOT.

**MANDATORY when using an emoji as a UI icon (button glyph, list bullet, status badge):**

1. **Prefer Unicode 6.0 (2010) or earlier emoji** for any glyph that ships in production UI. Safe examples that match common UI affordances:
   - 📞 phone, ✉️ mail, 📧 envelope, 🏥 hospital, 🏠 home, 📍 pin / location, 🔍 search, ⭐ star, ❤️ heart, ✅ check, ❌ cross, ⚠️ warning, ℹ️ info, 📅 calendar, 📋 clipboard, 🔔 bell, 📊 chart, 🛠️ tools (6.0), 🚀 rocket, 💬 speech bubble, 📝 memo, 🔒 lock, 🔓 unlock, 🗑️ wastebasket (Unicode 7.0 — replace with ❌ or ✕ if you need 6.0 safety)
2. **Avoid these common Unicode 7.0+ traps** in UI labels (replace with the alternative shown):
   - 🗺 / 🗺️ map (7.0) → use **📍** (pin, 6.0) or a real icon component
   - ⛑️ rescue helmet (7.0) → use ⚠️ (6.0) or icon component
   - 🛒 shopping cart (9.0) → use 🛍️ NO (also 7.0); use a real icon
3. **Prefer a real icon library over emoji for any "non-decorative" UI button.** Emoji are fine for stars/hearts/decoration, but for action buttons (Map / Cart / Settings / Print) use `lucide-react`, `@heroicons/react`, or inline SVG. Icon-font glyphs render deterministically across all environments.
4. **When you must use an emoji glyph, also load a web emoji font** to make rendering deterministic. 🚫 **Do NOT use `next/font/google`'s `Noto_Color_Emoji`** — like every other `next/font/google` font, it fetches at `next build` time and fails on this factory's network-isolated build hosts (Ticket #3278, see Part 151, which explicitly names `Noto_Color_Emoji` as in-scope). Use the same runtime CSS2 `<link>` + `:root` variable mechanism as the CJK web font sections above:

```tsx
// app/layout.tsx <head> — add Noto Color Emoji as a font fallback for emoji-as-UI projects
<head>
  <link
    rel="stylesheet"
    href="https://fonts.googleapis.com/css2?family=Noto+Color+Emoji&display=swap"
  />
</head>
```

```css
/* globals.css :root — then include var(--font-noto-emoji) in the font-family fallback list */
:root {
  --font-noto-emoji: 'Noto Color Emoji';
}
```

**How to verify before merging:**

- Open the deployed dev URL on Linux/Chromium (NOT macOS Safari) and visually confirm every emoji glyph renders. macOS renders almost everything via Apple Color Emoji — it is NOT a reliable preview.
- For each emoji codepoint in the codebase, look it up at https://emojipedia.org and confirm its "Unicode Version" is **6.0** or **6.1**. Anything labeled 7.0+ is suspect.
- Search for likely tofu sources: `rg "🗺|⛑|🛒|🪐|🥲" src` — replace each hit with a safer alternative.

**Regression test pattern (jsdom)** — assert the button textContent does NOT include the unsafe codepoint and DOES include the safe one:

```tsx
import { render, screen } from '@testing-library/react';

it('uses Unicode 6.0 pin emoji, not the 7.0 map emoji (Ticket #1804)', () => {
  render(<FacilityDetail facility={{ ...mock, latitude: 35, longitude: 139 }} />);
  const button = screen.getByTestId('openMapButton');
  expect(button.textContent).not.toContain('\u{1F5FA}'); // 🗺 — Unicode 7.0, breaks on Linux
  expect(button.textContent).toContain('\u{1F4CD}');    // 📍 — Unicode 6.0, renders everywhere
});
```

**Decorative emoji prefixed to field labels — just omit them (MANDATORY — Ticket #1818):**

> 🔴 **Ticket #1818:** A `page.tsx` rewrite prefixed every field in the `その他` section with a decorative emoji. `♿` (U+267F) rendered as a literal `&` ampersand on the deployed page — producing `& 高齢者・障害者同時利用` — because the multi-byte character was mangled (entity-encoded / corrupted) somewhere between source and render. Sibling labels in the same section (`介護保険指定基準`, `備考`) had no emoji and were fine.

- Emoji can fail in **two** distinct ways: render as tofu `□` (missing glyph — see the Unicode-version rule above) **or** render as a stray `&` / mojibake (encoding corruption during file write or HTML-entity handling). The second mode is *not* fixable by font choice.
- For **non-interactive field labels** in a data/detail view (`<dt>`, table headers, definition-list keys), do **not** add a decorative emoji prefix at all. It carries no information, risks corruption, and breaks visual consistency when sibling labels don't have one. Plain text label = zero risk.
- Reserve emoji for genuinely iconographic affordances (a star for favorites, a status badge) — and even then follow the Unicode-6.0 rule above. A label like `高齢者・障害者同時利用` does not need a `♿`.
- If a redesign added emoji to a batch of labels, the fix is to **remove them and keep all sibling labels styled identically** — not to swap one emoji for another.

## IME Composition — `Enter` on a Search/Text Input Must Not Fire While Composing (MANDATORY)

> 🔴 **Ticket #2620:** Three separate search inputs (facility search modal, onboarding facility picker, favorites search popup) all fired the search on every `Enter` keydown, including the `Enter` a Japanese/Korean/Chinese IME user presses to **confirm kanji/hangul conversion** before they have finished typing their actual query. The visible symptom: typing `東京` via IME, pressing `Enter` to commit the conversion, and the search firing on a half-typed or stale query — a "search doesn't work" bug that is invisible to a developer typing in Latin script and only reproduces with an IME enabled.

**Rule**: any `onKeyDown`/`onKeyUp` handler that triggers an action (search, submit, add-tag) on `Enter` for a text input that can contain CJK (or any IME-composed script) MUST ignore the `Enter` fired by IME composition-confirmation.

```tsx
// ✅ CORRECT — ignore Enter while an IME composition is in progress
function handleKeyDown(e: React.KeyboardEvent<HTMLInputElement>) {
  if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
    runSearch();
  }
}

// ❌ WRONG — fires on the IME's conversion-confirm Enter too
function handleKeyDown(e: React.KeyboardEvent<HTMLInputElement>) {
  if (e.key === 'Enter') {
    runSearch();
  }
}
```

- Check `e.nativeEvent.isComposing` (React's synthetic event does not expose `isComposing` directly — it lives on `nativeEvent`). Some browsers additionally fire a spurious `Enter` with `keyCode === 229` right as composition ends; if you support older browsers, also guard `e.keyCode !== 229` alongside the `isComposing` check.
- **Extract one shared helper/hook** (e.g. `useComposingEnter` or a `isEnterWithoutComposition(e)` util) instead of re-typing the same two-line guard in every component — Ticket #2620 required identically fixing three separate components because the pattern wasn't shared, which is exactly the kind of duplication that causes the NEXT new search box to be added without the guard.
- This applies to **every** Enter-triggers-an-action text input, not only dedicated "search" fields: tag input, chat message box, inline add-item field — any place a user composing Japanese/Korean/Chinese text can press Enter mid-conversion.
- **Regression test** (jsdom/RTL): fire a `keydown` with `key: 'Enter'` and `nativeEvent: { isComposing: true }` and assert the action handler was NOT called; fire the same event with `isComposing: false` (or omitted) and assert it WAS called.

---

# Part 9: Fetch Retry Pattern for API Calls

> 🔴 **Recurring Bug (Tickets #1538-#1541 — 4 tickets, including Auto-Bug):** Fetch retry logic only caught network exceptions (`catch` block) but did NOT retry HTTP error responses (500). `fetch()` does NOT throw on HTTP errors — it returns a Response with `ok: false`.

## Correct Fetch Retry Pattern

```typescript
// ✅ CORRECT: Check r.ok INSIDE the loop, retry on both network errors AND HTTP errors
async function fetchWithRetry(url: string, options: RequestInit, maxRetries = 6): Promise<Response> {
  let lastError: Error | null = null;
  for (let attempt = 0; attempt <= maxRetries; attempt++) {
    try {
      const response = await fetch(url, options);
      if (response.ok) return response;           // Success → return
      if (attempt >= maxRetries) return response;  // Max retries → return last response
      // HTTP error (e.g., 500) → retry after delay
    } catch (error) {
      lastError = error instanceof Error ? error : new Error(String(error));
      if (attempt >= maxRetries) throw lastError;  // Max retries → throw
      // Network error (ERR_CONNECTION_REFUSED) → retry after delay
    }
    // Increasing delay: 1s, 2s, 3s, ... up to maxRetries seconds
    await new Promise(resolve => setTimeout(resolve, (attempt + 1) * 1000));
  }
  throw lastError || new Error('Fetch failed');
}
```

**Common mistake:**
```typescript
// ❌ WRONG: break immediately after fetch() — HTTP 500 never retried
try { r = await fetch(...); break; }        // fetch succeeds (HTTP 500 is still a successful fetch)
catch(fe) { if(attempt >= maxRetries) throw fe; } // Only network errors retried
```

**Key insight:** `fetch()` only throws on **network-level** failures (DNS, connection refused). HTTP 500/502/503 are valid responses that `fetch()` returns successfully. You MUST check `response.ok` before breaking out of the retry loop.

> 🔴 **Ticket #1564:** `maxRetries=2` was insufficient — `ERR_CONNECTION_REFUSED` occurred on 6 consecutive attempts before succeeding on the 7th. Use `maxRetries=6` (7 total attempts) as default for API calls that may encounter cold-start or connection-refused scenarios. Apply increasing delay (1s, 2s, ..., up to 7s).

---

# Part 10: Clipboard API — HTTP Fallback Required

> 🔴 **Recurring Bug (Ticket #1551):** `navigator.clipboard.writeText()` throws `TypeError: Cannot read properties of undefined` in non-secure (HTTP) contexts because `navigator.clipboard` is `undefined`. All copy-to-clipboard features are completely broken on HTTP deployments.

**MANDATORY**: All clipboard copy functions MUST check `navigator.clipboard` availability and provide `execCommand('copy')` fallback:

```typescript
// ✅ CORRECT: Clipboard API with HTTP fallback
function copyToClipboard(text: string): boolean {
  if (navigator.clipboard) {
    navigator.clipboard.writeText(text).then(() => {
      showToast('コピーしました');
    }).catch(() => {
      fallbackCopy(text);
    });
    return true;
  }
  return fallbackCopy(text);
}

function fallbackCopy(text: string): boolean {
  const textarea = document.createElement('textarea');
  textarea.value = text;
  textarea.style.position = 'fixed';
  textarea.style.opacity = '0';
  document.body.appendChild(textarea);
  textarea.select();
  let success = false;
  try {
    success = document.execCommand('copy');
    if (success) showToast('コピーしました');
  } catch { /* ignore */ }
  document.body.removeChild(textarea);
  return success;
}
```

**Rules:**
- NEVER call `navigator.clipboard.writeText()` without first checking `if (navigator.clipboard)`
- Always provide `document.execCommand('copy')` fallback via temporary textarea
- Show visual feedback (toast or button text change) on successful copy
- Apply this pattern to ALL pages that have copy buttons

---

# Part 134: Jest `isolateModules()` Creates a Second React Instance — Never Mix It With Component Rendering (MANDATORY — Tickets #3220, #3218)

> 🔴 **Recurring Bug (Ticket #3220, #3218):** A test used `jest.isolateModules(() => { ... })` to reload a module with a different `process.env` value, then rendered a React component obtained from inside that isolated block. The component crashed with `Cannot read properties of null (reading 'useState')` / `useRef`, even though the component code itself was correct and worked fine outside the test.

`jest.isolateModules()` creates a **brand-new module registry** for everything required inside its callback. If a component (or anything that imports React) is `require()`'d inside that block, it binds to a **second, separate copy** of the `react` module — not the one the test file's own top-level `import React from 'react'` uses. React 19's hook implementation is dispatched through `ReactSharedInternals.H`, which is only populated on the copy of `react` that `react-dom`'s renderer actually calls into. The isolated copy's dispatcher is never set, so any hook call (`useState`, `useRef`, `useEffect`, ...) on a component loaded from inside `isolateModules` reads `null` and throws.

```typescript
// ❌ WRONG — component loaded inside isolateModules, rendered with the outer render()
test('shows dev-only banner', () => {
  process.env.NEXT_PUBLIC_FEATURE_X = 'true';
  let Component: typeof import('./Banner').default;
  jest.isolateModules(() => {
    Component = require('./Banner').default;
  });
  render(<Component />); // Cannot read properties of null (reading 'useState')
});

// ✅ CORRECT — pin the isolated require to the SAME react/react-dom/jsx-runtime instances
// the outer test file uses, via jest.doMock, so there is only ever one React module.
test('shows dev-only banner', () => {
  process.env.NEXT_PUBLIC_FEATURE_X = 'true';
  let Component: typeof import('./Banner').default;
  jest.isolateModules(() => {
    jest.doMock('react', () => jest.requireActual('react'));
    jest.doMock('react/jsx-runtime', () => jest.requireActual('react/jsx-runtime'));
    jest.doMock('react-dom', () => jest.requireActual('react-dom'));
    jest.doMock('react-dom/client', () => jest.requireActual('react-dom/client'));
    Component = require('./Banner').default;
  });
  render(<Component />);
});

// ✅ SIMPLER ALTERNATIVE — avoid isolateModules entirely when possible.
// Prefer resetting the module registry for the WHOLE test (jest.resetModules() in
// beforeEach/afterEach + re-require at the top of the test) over mixing isolated
// and non-isolated module graphs inside a single test.
```

**Rules:**
- Before reaching for `jest.isolateModules()` to reload a module under a different `process.env` value, check whether `jest.resetModules()` + a fresh top-level `require()` for the whole test is sufficient — it avoids the dual-instance problem entirely.
- If `isolateModules()` is unavoidable and the module graph inside it touches React (directly or transitively, e.g. any component, hook, or context file), `jest.doMock()` `react`, `react/jsx-runtime`, `react-dom`, and `react-dom/client` to `jest.requireActual(...)` **inside the same isolateModules callback**, so the isolated registry resolves to the SAME module instances as the outer test file.
- A `null` is not `undefined` — `useState`/`useRef` returning `Cannot read properties of null` (not `undefined`) is the specific signature of this dual-React-instance bug; don't mistake it for a missing React import.
- Never render a component obtained from inside `isolateModules` using a `render()`/testing-library instance that was imported outside it, unless the doMock pinning above is in place.

---

# Part 135: `process.env.X = ...` Set Before a Static `import` Runs AFTER the Import, Not Before (MANDATORY — Ticket #3216)

> 🔴 **Recurring Bug (Ticket #3216):** A test set `process.env.SOME_FLAG = 'x'` on the line immediately before `import { doThing } from './module'`, expecting the imported module to read the new env value at its top level. The module always saw the OLD value (or `undefined`), because ES `import` statements are **hoisted** to the top of the file by the module system — they execute before any other statement in the file, regardless of source order.

```typescript
// ❌ WRONG — looks like env is set before the import, but import is hoisted above it
process.env.NEXT_PUBLIC_API_BASE = 'https://staging.example.com';
import { apiClient } from '@/lib/apiClient'; // apiClient module-level code already ran
                                              // with the ORIGINAL process.env.NEXT_PUBLIC_API_BASE

test('uses staging base url', () => {
  expect(apiClient.baseUrl).toBe('https://staging.example.com'); // fails
});

// ✅ CORRECT — use require() AFTER the env assignment; require() is NOT hoisted
test('uses staging base url', () => {
  process.env.NEXT_PUBLIC_API_BASE = 'https://staging.example.com';
  jest.resetModules();
  const { apiClient } = require('@/lib/apiClient');
  expect(apiClient.baseUrl).toBe('https://staging.example.com');
});
```

**Rules:**
- Any test that needs a module to observe a specific `process.env` value at **module-evaluation time** (not read lazily inside a function) MUST set the env var, call `jest.resetModules()`, and then `require()` the module — never rely on statement order with a static `import`.
- Static `import` statements are always hoisted above ALL other top-level statements in the same file, including `process.env` assignments, `beforeAll`, and plain function calls — this is a language-level rule, not a Jest quirk.
- If the module reads `process.env.X` lazily (inside a function/component body rather than at the top level), this hoisting problem does not apply and a normal `import` + env assignment before the test body is fine — check which pattern the target module uses before choosing an approach.

---

# Part 136: Next.js Executes `layout.tsx` BEFORE `page.tsx` — Hard-Hide/Access Guards for a Route MUST Live in the Layout (MANDATORY — Ticket #3215)

> 🔴 **Recurring Bug (Ticket #3215):** A not-yet-released page called `notFound()` at the top of `page.tsx` to hard-hide the route in production. The page still rendered in some cases, because a parent `layout.tsx` in the same route segment ran its own logic (e.g. an auth redirect, or simply rendering `{children}` unconditionally) BEFORE `page.tsx` ever executed, and that parent logic did not short-circuit the way the developer assumed.

Next.js renders a route segment's `layout.tsx` first, then its `page.tsx` (layouts wrap pages, and React evaluates parent-to-child). Any guard that must unconditionally hide or block a route — regardless of what a parent layout does — has to be placed where it is guaranteed to run first: in the layout itself (or the highest layout in the segment tree that wraps every path to that page), not in the page component.

```typescript
// ❌ WRONG — notFound() in page.tsx assumes it's the first thing that runs for this route
// src/app/(dashboard)/beta-feature/page.tsx
import { notFound } from 'next/navigation';

export default function BetaFeaturePage() {
  if (process.env.NEXT_PUBLIC_BETA_FEATURE !== 'true') {
    notFound();
  }
  return <BetaFeatureContent />;
}
// src/app/(dashboard)/layout.tsx already ran first and may render other UI
// (nav links, redirects) before page.tsx's notFound() ever fires.

// ✅ CORRECT — the guard lives in the layout that wraps the route, so it is
// guaranteed to run before any child page, and blocks navigation-level access too.
// src/app/(dashboard)/beta-feature/layout.tsx
import { notFound } from 'next/navigation';

export default function BetaFeatureLayout({ children }: { children: React.ReactNode }) {
  if (process.env.NEXT_PUBLIC_BETA_FEATURE !== 'true') {
    notFound();
  }
  return <>{children}</>;
}
```

**Rules:**
- If a route must be unconditionally hidden/blocked regardless of what any ancestor does, put the guard in a `layout.tsx` for that route segment, not only in `page.tsx`.
- Remember the execution order: layout → page, for every level of nesting from the root layout down. A guard placed too low (in the page) can be reached only after every parent layout above it has already rendered.
- This applies to any hard gate, not just `notFound()` — feature flags, maintenance-mode blocks, and role gates for an entire route tree have the same placement requirement.

---

# Part 137: Mocking `next/navigation`'s `notFound()` in Tests MUST Throw, Not No-Op (MANDATORY — Ticket #3217)

> 🔴 **Recurring Bug (Ticket #3217):** A test mocked `next/navigation`'s `notFound` as `jest.fn()` (a no-op). In production, calling `notFound()` throws a special error (`digest: 'NEXT_NOT_FOUND'`) that Next.js's rendering pipeline catches to stop rendering and show the not-found UI — execution never continues past that call. With the no-op mock, the test kept executing code AFTER the `notFound()` call that is UNREACHABLE in real Next.js rendering, silently testing a code path that can never actually run and missing that the guard itself works correctly.

```typescript
// ❌ WRONG — no-op mock lets execution continue past notFound(), unlike production
jest.mock('next/navigation', () => ({
  notFound: jest.fn(),
  useRouter: () => ({ push: jest.fn() }),
}));

// ✅ CORRECT — mock notFound() to throw, matching real Next.js behavior, so any
// code written after a notFound() call in the component under test is verified
// to be genuinely unreachable (and the test fails loudly if it isn't).
jest.mock('next/navigation', () => ({
  notFound: jest.fn(() => {
    const error = new Error('NEXT_NOT_FOUND');
    (error as any).digest = 'NEXT_NOT_FOUND';
    throw error;
  }),
  useRouter: () => ({ push: jest.fn() }),
}));

test('hides page when feature flag is off', () => {
  expect(() => render(<BetaFeaturePage />)).toThrow('NEXT_NOT_FOUND');
});
```

**Rules:**
- Never mock `notFound()` (or `redirect()`, which has the same throw-to-abort semantics) as a plain no-op `jest.fn()` — it MUST throw with `digest: 'NEXT_NOT_FOUND'` (or `'NEXT_REDIRECT;...'` for redirect) to match production control flow.
- If a test passes with a no-op `notFound()` mock but the component has code after the `notFound()` call, verify that code is not accidentally reachable in production — the no-op mock can hide this.
- Apply the same throwing-mock pattern to any other Next.js control-flow function that aborts rendering via a thrown error (`redirect()`, `permanentRedirect()`), not just `notFound()`.

---

# Part 138: A Fixed Missing-Transaction Bug Is Evidence of a Pattern — Grep for and Fix EVERY Sibling Delete/Cascade Function in the Same Domain (MANDATORY — Tickets #3199, #3200, #3100)

> 🔴 **Recurring Bug (Tickets #3199, #3200; prior instance #3100):** Ticket #3100 fixed `deleteNurse` for running multiple dependent DELETE/UPDATE statements without a transaction, where a partial failure could silently escalate a nurse's access permissions. Ticket #3199, filed separately and later, found the EXACT SAME bug shape in the sibling function `deleteWard` (7 sequential un-transacted `pool.query()` calls, including the same `nurse_group` DELETE + `nurse.ward_id` UPDATE pair that #3100 had already fixed elsewhere) — because fixing `deleteNurse` did not trigger an audit of other `delete*` functions in the same file/domain that shared the same multi-statement shape.

When a bug fix addresses a missing transaction, a missing status-completeness check, or any other structural defect in one function, that defect is a **pattern**, not an isolated incident — other functions performing the analogous operation on sibling/related entities (e.g. `deleteWard` next to `deleteNurse`, `deleteRoom` next to `deleteWard`) were very likely written by the same process and share the same defect.

```typescript
// When fixing deleteX() for a missing-transaction or incomplete-guard bug:
// 1. Identify the FILE the fixed function lives in (e.g. src/lib/queries/structure.ts,
//    src/lib/queries/staff.ts) and any other files with the same query-layer pattern.
// 2. grep for every other `export async function delete*` / `export async function remove*`
//    in that file and any sibling query files in the same domain.
// 3. For each one, check: (a) does it run 2+ dependent DELETE/UPDATE statements without
//    pool.getConnection() + beginTransaction()/commit()/rollback()? (b) does any guard
//    query filter referencing rows by a status/flag subset instead of counting all rows?
// 4. Fix ALL matches in the SAME ticket/commit, not just the one that was reported —
//    do not wait for each sibling to be independently reported as its own bug.
```

**Rules:**
- Treat every transaction-safety or guard-completeness fix as a signal to audit sibling functions in the same domain (same file, same query-layer module, same entity family) for the identical defect shape — see also the existing "Multi-Statement Writes MUST Run in a Single Transaction" rule earlier in this guide, which already states this but has recurred twice (`deleteWard` after `deleteNurse`, and `deleteRoom` flagged-but-not-yet-fixed after `deleteWard`).
- When a ticket description or code review flags a specific function, actively `grep` the codebase for functions with an analogous name/shape (`delete*`, `remove*`, `cancel*`) in the same domain BEFORE closing the ticket, and fix every match found — don't rely on each one being independently caught by a future ticket.
- If a sibling defect is found but is out of scope for the current ticket (e.g. touches a different entity requiring separate review), explicitly document it in the ticket's solution/summary so a follow-up ticket can be filed — never leave it silently unfixed and unmentioned.

---

# Part 139: Deletion/Existence Guards Referencing a Child Table MUST Count ALL Rows Regardless of Status/Soft-Delete Flags, Never a Status Subset (MANDATORY — Ticket #3200)

> 🔴 **Recurring Bug (Ticket #3200):** `deleteWard`'s referencing-row guard only checked `patient WHERE ward_id = ? AND status = 0` (admitted patients) before allowing deletion, ignoring discharged patients (`status = 1`) who still hold a non-null `ward_id`/`room_id` with no FK constraint. Deleting a ward with only discharged patients orphaned them from every patient-lookup query (which all use INNER JOIN on ward), causing 404s and vanished records, while their `guardian` rows stayed FK-RESTRICT-bound to the now-unreachable patient.

In a schema without FK constraints (common in this codebase — "No FK constraints in DB, managed at application level"), a deletion guard is the ONLY thing preventing orphaned rows. If that guard filters candidate referencing rows by a status/flag/soft-delete-state subset instead of counting ALL rows that reference the parent, any row outside that subset is silently orphaned the moment the parent is deleted — with no database-level error to surface the problem.

```typescript
// ❌ WRONG — only blocks deletion if there's an ACTIVE/ADMITTED referencing row;
// a discharged/inactive/archived referencing row is invisible to this guard
async function deleteWard(wardId: number) {
  const [rows] = await pool.query(
    'SELECT COUNT(*) as cnt FROM patient WHERE ward_id = ? AND status = 0',
    [wardId]
  );
  if (rows[0].cnt > 0) {
    throw new ConflictError('입원 중인 환자가 있어 병동을 삭제할 수 없습니다');
  }
  // deletion proceeds — but a discharged patient (status = 1) still references this ward
}

// ✅ CORRECT — count ANY referencing row, regardless of status, unless the ticket/spec
// explicitly says rows in that status are safe to orphan (and even then, document why)
async function deleteWard(wardId: number) {
  const [rows] = await pool.query(
    'SELECT COUNT(*) as cnt FROM patient WHERE ward_id = ?',
    [wardId]
  );
  if (rows[0].cnt > 0) {
    throw new ConflictError('연결된 환자 기록이 있어 병동을 삭제할 수 없습니다');
  }
}
```

**Rules:**
- When writing or reviewing a delete/existence guard against a child table, the default guard is "does ANY row reference this parent" — a `WHERE ... AND status = X` filter on the guard query is a deliberate narrowing that MUST be justified (e.g. "soft-deleted/archived rows are intentionally exempt because they've already been detached elsewhere") and documented in a comment.
- Before narrowing a guard by status, check every query elsewhere in the codebase that reads the child table (`getX`, `listX`, board/dashboard queries) — if ANY of them uses an INNER JOIN (not LEFT JOIN) on the parent, a row outside the guard's status filter will become unreachable/404 the instant the parent is deleted.
- This applies to every entity pair with an unenforced (no-FK) parent-child relationship in this schema, not just ward/patient — audit `delete*` functions for structures, facilities, rooms, groups, and any other parent entity with dependent child rows.

---

# Part 140: Public/Unauthenticated Endpoints Validating Request Arrays MUST Cap BOTH Element Count AND Cumulative Total Size (MANDATORY — Ticket #3198)

> 🔴 **Recurring Bug (Ticket #3198):** `/api/chat` validated each message's `content.length > 10000` (per-item cap) and its `role`, but had no cap on `body.messages.length` and no cumulative content-length check. The endpoint is public and unauthenticated, proxies to a paid external AI API, and only other bound was a generic `30mb` body-size limit at the framework level — allowing a single request with thousands of near-10,000-char messages, causing heap-memory amplification (parse + spread + re-stringify) and unbounded per-request API cost.

A per-item size limit alone does NOT bound the total cost or memory footprint of a request when the item lives inside an array — the array can still have unlimited elements. On any endpoint that is public/unauthenticated, or that proxies to a paid/rate-limited external service, BOTH the element count and the cumulative total size across all elements must be capped, in addition to (not instead of) the existing per-item cap. See also the existing "Unbounded Array Fields ... MUST Be Length-Capped" rule earlier in this guide, which covers the per-element-DB-write case — this rule covers the distinct aggregate-cost case for arrays that don't necessarily hit the DB per element.

```typescript
// ❌ WRONG — per-item cap only; array itself is unbounded
const MAX_CONTENT_LENGTH = 10000;
for (const msg of body.messages) {
  if (msg.content.length > MAX_CONTENT_LENGTH) {
    return NextResponse.json({ error: 'Message too long' }, { status: 400 });
  }
  if (!ALLOWED_ROLES.includes(msg.role)) {
    return NextResponse.json({ error: 'Invalid role' }, { status: 400 });
  }
}
// body.messages could be 50,000 items long — still passes every check above

// ✅ CORRECT — cap array length AND cumulative content size, on top of the per-item cap
const MAX_CONTENT_LENGTH = 10000;
const MAX_MESSAGES = 40;
const MAX_TOTAL_CONTENT_LENGTH = 60000;

if (body.messages.length > MAX_MESSAGES) {
  return NextResponse.json({ error: 'Too many messages' }, { status: 400 });
}

let totalContentLength = 0;
for (const msg of body.messages) {
  if (msg.content.length > MAX_CONTENT_LENGTH) {
    return NextResponse.json({ error: 'Message too long' }, { status: 400 });
  }
  if (!ALLOWED_ROLES.includes(msg.role)) {
    return NextResponse.json({ error: 'Invalid role' }, { status: 400 });
  }
  totalContentLength += msg.content.length;
}
if (totalContentLength > MAX_TOTAL_CONTENT_LENGTH) {
  return NextResponse.json({ error: 'Total message content too large' }, { status: 400 });
}
```

**Rules:**
- On any public/unauthenticated endpoint, or any endpoint proxying to a paid/metered external API, validate THREE things for array-shaped request fields: (1) per-item size, (2) array element count, (3) cumulative total size across all elements. A per-item cap alone is not sufficient.
- Trim client-side history/context arrays sent to such endpoints to a reasonable window (e.g. `slice(-20)`) even when the server also enforces the cap — this reduces both request size and the chance of hitting the server-side rejection during normal use.
- When adding a new array-count or total-size cap, verify against `documents/api_spec.md` (or the equivalent spec doc) whether the limit belongs on this route specifically or a different route — do not widen an unrelated route's limits to "fix" this one.

---

# Part 141: CSS Base Utility Classes With No Visible Styling MUST Always Be Paired With a Color-Supplying Modifier Class (MANDATORY — Ticket #3205)

> 🔴 **Recurring Bug (Ticket #3205):** A structural base class (e.g. `.btn`) was defined with transparent `border-color`/`background-color` by design — it exists only to supply shared layout properties (padding, border-radius, font-weight, transition) and is meant to always be combined with a modifier class (`.btn-primary`, `.btn-outline`, `.btn-dark`) that supplies the actual visible color. An element was written with only the base class and no modifier, so it rendered with transparent border AND transparent background — an invisible, unclickable-looking element — with no error or warning anywhere to reveal the mistake.

A base class that is intentionally unstyled/transparent for composability is a silent trap: unlike a missing class name (which does nothing visible but is easy to spot in devtools as "no styles applied"), an element with ONLY the base class looks like it HAS styles applied (padding, sizing, hover transition) but is simply invisible — much harder to notice in a quick visual check.

```css
/* .btn is intentionally transparent — it's a structural base meant to be paired
   with a color modifier. This is correct AS DESIGNED, but easy to misuse. */
.btn {
  padding: 12px 24px;
  border-radius: 8px;
  border: 1px solid transparent;
  background-color: transparent;
  transition: all 0.2s;
}
.btn-primary { background-color: var(--color-primary); border-color: var(--color-primary); color: #fff; }
.btn-outline { border-color: var(--color-primary); color: var(--color-primary); }
```

```tsx
{/* ❌ WRONG — base class only; renders as an invisible, correctly-sized empty box */}
<button className="btn" onClick={handleSubmit}>제출</button>

{/* ✅ CORRECT — base class + a color modifier class */}
<button className="btn btn-primary" onClick={handleSubmit}>제출</button>
```

**Rules:**
- Any time a CSS base class is intentionally defined with transparent/no-op color properties for composability with modifier classes, add a short comment on the base class stating it MUST be paired with a modifier — future code (AI or human) reusing it won't know the convention otherwise.
- When writing or reviewing JSX/TSX that applies a base utility class (`btn`, `card`, `badge`, etc.), check that a corresponding modifier/variant class is also present; a lone base class name on an interactive or content-bearing element is a strong signal of this bug.
- Prefer visually verifying new buttons/interactive elements in the actual rendered page (not just reading the JSX) before considering a ticket done — an invisible element is easy to miss by code reading alone but obvious on screen.

---

# Part 142: Hiding a Page Section Requires Removing or Hiding EVERY Nav Entry Point That Links To It (MANDATORY — Ticket #3206)

> 🔴 **Recurring Bug (Ticket #3206):** A not-yet-released feature's page section was hidden via the `hidden` attribute, but the header nav link, mobile nav link, and footer link that all pointed to that section/page were left in place — producing dangling links a user could click into a hidden/dead destination.

Hiding content is not the same as removing its entry points. A page, section, or route that is hidden/disabled for a not-yet-released feature has, in this codebase's typical layout, at minimum THREE places that can link to it: the desktop header nav, the mobile nav (often a separate menu component or a responsive variant of the same one), and the footer. All of them must be updated together, or a user following any link that was missed lands on a hidden/broken destination.

```tsx
// ❌ WRONG — section hidden, but every nav entry point still links to it
<section id="beta-feature" hidden>...</section>
// Header.tsx, MobileNav.tsx, Footer.tsx all still render:
<a href="#beta-feature">베타 기능</a>

// ✅ CORRECT — hide/remove the nav link in EVERY location that references the
// hidden section/route, not just the section itself
// Header.tsx / MobileNav.tsx / Footer.tsx:
{process.env.NEXT_PUBLIC_BETA_FEATURE === 'true' && (
  <a href="#beta-feature">베타 기능</a>
)}
```

**Rules:**
- Before marking a ticket that hides a page/section as done, `grep` the codebase for every `href`/`<Link>` that points to that section's anchor or that route's path, across header, mobile nav, footer, and any sitemap/breadcrumb components — and hide/remove all of them behind the same condition used to hide the destination.
- Use the SAME feature-flag/condition expression in every nav location and the destination itself, so they can never drift out of sync (one flipped on while another is still off).
- A hidden destination with a live nav link is worse than no hidden destination at all — it actively invites a user to click into dead/incomplete content, versus simply not offering the path.

---

# Part 143: An OAuth-Only App's E2E/Browser-Test Login Gap Must NEVER Be Closed With `CredentialsProvider` — Mint the Session Directly Instead (MANDATORY — Ticket #3223)

> 🔴 **Recurring Bug (Ticket #3223):** Browser Test reported a deployed app's `/login` page only offers a Google OAuth button, with no way for the automated E2E agent (which must not drive external OAuth pages — see CLAUDE.md's Kakao-ban incident) to sign in. The ticket was closed by adding a `CredentialsProvider` to NextAuth's `providers[]`, gated so it only activates when `E2E_TEST_LOGIN_ENABLED`/`E2E_TEST_EMAIL`/`E2E_TEST_PASSWORD` are all set. This looks safe (opt-in, default-off, still checks the `admin_users` allowlist in `signIn`) but it violates `social_login_guide.md` §11.0's CANONICAL rule: in NextAuth v4, the mere presence of a `CredentialsProvider` in `providers[]` silently forces `session.strategy` to `'jwt'` for the WHOLE app, which is incompatible with this codebase's mandated **database** session strategy (needed for immediate server-side revocation and PII/compliance). Being env-gated does not change this — the moment the env vars are set in any deployed environment, every session issued by the app (OAuth included) is silently reissued under the JWT strategy, not just the E2E test session.

A missing non-OAuth login path for Browser Test is a real gap that must be fixed — but `CredentialsProvider`, gated or not, is never the fix. `social_login_guide.md` §11.5 ("The session seam — mint a NextAuth session cookie directly") already documents the correct pattern: a plain Next.js route handler verifies credentials outside of NextAuth entirely, then directly INSERTs a `user_sessions` row and SETs the exact `Secure`/`__Secure-`-prefixed session cookie NextAuth's database-adapter strategy expects, so the resulting session resolves identically to a normal OAuth session through the existing adapter's `getSessionAndUser` — with zero `CredentialsProvider` involvement and zero effect on `session.strategy`.

```ts
// ❌ WRONG — even env-gated, this flips session.strategy to 'jwt' app-wide
// src/lib/auth/authOptions.ts
providers: [
  GoogleProvider({ ... }),
  ...(process.env.E2E_TEST_LOGIN_ENABLED === 'true' ? [
    CredentialsProvider({ ... })   // presence alone breaks the DB session strategy
  ] : []),
]

// ✅ CORRECT — a separate route handler that never touches NextAuth's providers[],
// mints the session row + cookie directly per social_login_guide.md §11.5
// src/app/api/auth/e2e-login/route.ts (only reachable when gated on)
export async function POST(req: Request) {
  if (process.env.E2E_TEST_LOGIN_ENABLED !== 'true') return new Response(null, { status: 404 })
  // verify against E2E_TEST_EMAIL/E2E_TEST_PASSWORD (or admin_users), then:
  const session = await createPasswordSession(user.id)   // INSERTs into user_sessions
  const cookie = buildSessionCookie(session, isRequestSecure(req))  // §11.5 cookie contract
  return new Response(null, { status: 200, headers: { 'Set-Cookie': cookie } })
}
```

**Rules:**
1. **Never add `CredentialsProvider` to `providers[]` for ANY reason — including "it's opt-in", "it's env-gated", "it's only for E2E/testing", or "it defaults off".** The strategy-forcing behavior is triggered by the provider's mere presence in the array once the gating condition is true in a live deployment; there is no safe way to make this conditional only affect the test path. This closes the loophole left open by `social_login_guide.md` §11.0's existing prohibition, which named production `CredentialsProvider` usage but did not explicitly rule out a gated/test-only instance.
2. **Implement the missing non-OAuth login path as a standalone route handler that mints a session directly**, following `social_login_guide.md` §11.5's exact pattern (`createPasswordSession`/`buildSessionCookie`/`isRequestSecure`) — never register it as a NextAuth provider.
3. **Gate it exactly like the existing Mock Login pattern** (`web_dev_guide.md` Part 1, "Mock Login (Required for Testing)"): guard on `NODE_ENV !== 'production'` and/or an explicit env flag, register the resulting test credentials in `data/browser_test_credentials.json` so the Browser Test agent can use them, and redirect with `window.location.href` (not `router.push()`) after the `Set-Cookie` response so the browser actually applies the new session cookie before the next navigation.
4. **Cookie `Secure`-ness must still be derived per-request from `x-forwarded-proto`** (per Tickets #2199/#2443/#2444/#2445), never from a static env var or `NEXTAUTH_URL` — this applies to the E2E session cookie exactly as it does to every other cookie this app sets, since dev apps are reachable both via plain-HTTP IP:port and VPN-only HTTPS custom domain.
5. **Regression test:** assert `providers[]` (or the compiled `authOptions`) never contains a `CredentialsProvider` entry regardless of env var state, and assert `session.strategy` stays `'database'` in every env combination — a test that only checks "the provider is absent when the flag is off" misses this bug, since the flag being ON was the actual failure condition.

---

# Part 144: A Curated Options Array Derived From a Canonical Enum Map Must Be Generated From It, Never Hand-Copied as a Separate Subset (MANDATORY — Ticket #3222)

> 🔴 **Recurring Bug (Ticket #3222):** `CarePlan1PrintSheet.tsx`'s `CARE_STATE_OPTS` array (used to decide which 要介護状態区分 item gets 丸囲み/circled on the printed 第1表) was hand-written to contain only codes `'21'`〜`'25'` (要介護1〜5), even though the canonical `CARE_STATE_LABELS` map in `src/lib/careState.ts` already included `'06'`/`'12'`/`'13'` (非該当/要支援1/要支援2). Any user whose `care_state_code` was one of the three omitted codes got a print sheet with the entire 要介護状態区分 row blank — no mark, no error, no visual indication anything was wrong.

This is a sibling failure mode to the "Status/Label/Option Constants — One Source of Truth" rule earlier in this guide (Tickets #2086/#2089), but distinct: that rule covers a hardcoded **label string** duplicated out of a `*_LABELS` map. Here the bug is a hardcoded **subset array of option objects** (id + label pairs used to drive a match/render loop, e.g. a print picker, radio group, or checkbox list) that was manually curated from the canonical map at the time it was written and then never updated when the canonical map grew. Because the comparison (`o.key === data.care_state_code`) simply finds no match for an omitted code, there is no crash, no type error, and no visible symptom other than a blank field — the exact "丸囲みが全く表示されない" shape reported here.

```tsx
// ❌ WRONG — a hand-picked subset frozen at write-time; new codes added later
// to CARE_STATE_LABELS never reach this array
const CARE_STATE_OPTS = [
  { key: '21', label: '要介護1' },
  { key: '22', label: '要介護2' },
  // ...only '21'-'25' — '06'/'12'/'13' silently missing
]

// ✅ CORRECT — derive the options array from the canonical source every time,
// so any future addition to the canonical map propagates automatically
import { ALLOWED_CARE_STATE_CODES, CARE_STATE_LABELS } from '@/lib/careState'
const CARE_STATE_OPTS = ALLOWED_CARE_STATE_CODES.map(key => ({ key, label: CARE_STATE_LABELS[key] }))
```

**Rules:**
1. **When a component needs an options array (id/label pairs for a picker, radio group, checkbox list, print mark-selector, etc.) that overlaps a canonical `*_LABELS` map or allowed-codes list, derive it programmatically from that canonical source** (`.map()` over the canonical keys/allowed-codes array) — never write out a separate literal array of the same shape, even if today's intended subset matches exactly.
2. **If the component genuinely needs only a real subset of the canonical codes** (e.g. deliberately excluding a non-printable status), derive that subset with an explicit, named filter against the canonical source (`ALLOWED_CARE_STATE_CODES.filter(c => c !== '06')`) so the exclusion is a visible, intentional decision — not an accidental gap from copying the array by hand.
3. **When a bug report describes a UI element silently rendering nothing/blank for specific data values while working for others, suspect a hand-copied options array first** — check whether a local constant duplicates a subset of a central `*_LABELS`/allowed-codes source, and whether the affected values exist in the central source but not the local copy.
4. **Regression test every code/value the canonical source declares**, not just the ones the component happened to support before the fix — iterate the test cases from the canonical array itself (`ALLOWED_CARE_STATE_CODES.forEach(...)`) so a future addition to the canonical source automatically gets a corresponding test case instead of requiring someone to remember to add one.

---

# Part 145: Hiding an Action for ReadOnly/Permission-Gated Users Requires Updating EVERY Text That Instructs the User to Use It — Not Just Hiding the Button (MANDATORY — Tickets #3225, #3226)

> 🔴 **Recurring Bug (Tickets #3225, #3226 — same pattern, 2nd/3rd occurrence):** For a terminated/read-only user, the アセスメント and ケアプラン (第1表/第2表) empty-state screens hid their "＋ 新規作成" / "直接入力で作成" creation buttons correctly via a `readOnly` check, but the accompanying helper text (`emptyText`/`description`) was a fixed string that still told the user to click a button that was no longer on the screen — e.g. "第1表はまだ作成されていません。「＋ 新規作成」から作成してください" with no such button present. #3225 fixed this for the アセスメント tab; #3226 is the exact same defect surfacing again in the sibling ケアプラン tabs that share the same `PlanListView`/empty-state pattern but were not fixed at the same time.

A `readOnly`/permission check that conditionally removes a button is not complete until every piece of copy referencing that button is *also* made conditional. Text and the control it describes are two separate call sites reading the same permission state, and it is easy to update only the one the ticket happened to be about while missing sibling components that render the identical empty-state message.

```tsx
// ❌ WRONG — button is correctly hidden, but the string still instructs the user to click it
<PlanListView
  emptyText="第1表はまだ作成されていません。「＋ 新規作成」から作成してください。"
  onCreateNew={readOnly ? undefined : startNew}
  ...
/>

// ✅ CORRECT — the copy is derived from the SAME readOnly flag that hides the button
<PlanListView
  emptyText={readOnly
    ? '第1表はまだ作成されていません。'
    : '第1表はまだ作成されていません。「＋ 新規作成」から作成してください。'}
  onCreateNew={readOnly ? undefined : startNew}
  ...
/>
```

**Rules:**
1. **Whenever a button/link/action is conditionally hidden behind `readOnly`, a permission flag, or a feature flag, `grep` for every empty-state, helper, tooltip, or instructional string that names that action** ("작성해 주세요", "선택해 주세요", "◯◯에서" 등) and make each one branch on the exact same condition — a hidden action and a live instruction to use it must never coexist on screen.
2. **This check must be repeated for every sibling component that renders the same empty-state pattern**, not just the one named in the bug report — this exact defect has now recurred twice (アセスメント in #3225, then 第1表/第2表 in #3226) because fixing one occurrence did not trigger a search for structurally identical occurrences elsewhere in the same tab group. Before closing a ticket like this, search the codebase for other `PlanListView`/empty-state call sites in sibling sections (面談記録, サービス担当者会議, 週間サービス計画, etc.) that share the same button-hiding condition and apply the identical fix preemptively.
3. Prefer deriving the message from a single shared helper (e.g. `emptyText(readOnly, baseLabel)`) over hand-writing the conditional in each component, so a future sibling naturally inherits the correct behavior instead of repeating the same oversight a third time.

---

# Part 146: Tab/Wizard "Unsaved Changes" Guards Must Treat Entering Edit Mode as Itself Unsaved — Not Only Field-Level Content Dirty (MANDATORY — Tickets #3230, #3227)

> 🔴 **Recurring Bug (Tickets #3230, #3227 — same root cause, different tabs):** `ElderlyTabs.tsx`'s `hasUnsaved` flag, which drives the leave-confirmation popup on tab switch/back navigation, was wired to fire only when a tab's *content* had been modified (`plan3Dirty`, `carePlanDirty`, `formDirty`). Entering edit/creation mode and then switching tabs or navigating back *without* touching any field produced no warning at all, silently discarding the in-progress edit session. #3227 fixed this for the アセスメント tab (`mode === 'edit'` now feeds `hasUnsaved` via `onCreatingChange`); #3230 is the identical gap in the 週間サービス計画 (`plan3`), ケアプラン, and アセスメント's `cancelForm` back-button path — sibling tabs that needed the same "edit-mode-alone counts as unsaved" treatment but had not received it yet.

Field-level dirty tracking answers "did the user change any value," but a leave-guard needs to answer a different question: "would leaving now lose something the user did." Simply being in edit/creation mode already represents user intent and in-progress state (a partially-filled new record, an open edit session) that silent navigation would discard — so the guard condition must be `inEditMode || contentDirty`, not `contentDirty` alone.

```tsx
// ❌ WRONG — only content changes count; entering edit mode and leaving immediately skips the popup
const plan3InEdit = mode3 === 'edit' && plan3Dirty;
const hasUnsaved = carePlanDirty || plan3InEdit || conferenceDirty;

// ✅ CORRECT — being in edit mode is itself an unsaved condition, independent of field changes
const plan3InEdit = mode3 === 'edit';
const hasUnsaved = carePlanDirty || carePlanInEditMode || plan3InEdit || conferenceDirty;
// discard-on-leave must cover the same widened condition:
if (carePlanDirty || carePlanInEditMode) carePlanRef.current?.discard();
```

**Rules:**
1. **Every tab/section in a shared multi-tab leave-guard (`hasUnsaved`) must expose an "is in edit/creation mode" signal in addition to its content-dirty signal**, and both must feed the guard with OR — not just the dirty one. When adding a new editable tab to an existing `hasUnsaved` guard, check how the *already-correct* sibling tabs do this (e.g. via `onEditModeChange`/`onCreatingChange` callbacks up to the parent) and replicate the same wiring rather than only tracking field dirty state.
2. **The discard/reset path (`handleLeaveDiscard` or equivalent) must be widened to match** — if a tab can trigger the popup purely from being in edit mode, discarding on "leave anyway" must also reset that edit-mode state (not just clear dirty field values), or the tab will still appear mid-edit after a supposedly-discarded navigation.
3. **When one tab in a tab group gets this fix, audit every other tab in the same group for the identical gap** — this bug has now been fixed piecemeal across three separate tabs (アセスメント in #3227, 週間サービス計画/ケアプラン/アセスメントの戻るボタン in #3230) in the same component, which is a sign the fix should have been applied to all editable tabs in `ElderlyTabs.tsx` at once rather than tab-by-tab as each one was independently reported.

---

# Part 147: A "Create New" Save Action Must Reject Empty Input BEFORE the Create/INSERT Call, Not Rely on Downstream Validation (MANDATORY — Ticket #3229)

> 🔴 **Recurring Bug (Ticket #3229):** On the 週間サービス計画表 (第3表) creation screen, clicking [저장] with no fields filled in went straight through `runSave()` → `createRow()` → `POST /api/care-plan3`, inserting an empty record into the DB and navigating into its detail screen. A `plan3Dirty` flag that correctly tracked "has the user typed anything" already existed in the codebase, but nothing checked it before the save handler fired the create call.

Save handlers for a "new record" flow (as opposed to editing an existing record) need an explicit empty-input guard placed before any network/DB call, using whatever dirty/filled tracking already exists for that form. Server-side leniency (e.g. allowing an empty slots array on an *existing* record's update endpoint, which is legitimately used for "clear all slots") must not be confused with permission to create a blank record from scratch — those are different operations with different validity rules.

```ts
// ❌ WRONG — no check for "is there actually anything to save" before the create call
async function handleSavePlan3() {
  await plan3.runSave();  // → createRow() → POST, even with zero input
  ...
}

// ✅ CORRECT — guard before the create call, using the tracking the form already has
async function handleSavePlan3() {
  if (plan3.selectedId == null && !plan3Dirty) {
    plan3.setErrorMessage('内容を入力してから保存してください。');
    return false;  // never reaches runSave()/createRow()
  }
  await plan3.runSave();
  ...
}
```

**Rules:**
1. **Every "create new record" save handler must check a filled/dirty flag and short-circuit BEFORE calling the create/INSERT function** — not after, and not by relying on the server to reject the empty payload (a permissive server-side endpoint designed for a different legitimate case, like clearing an existing record, will silently accept it).
2. **Do not tighten server-side validation as a substitute for the client-side guard** unless you have confirmed the same endpoint has no other legitimate caller relying on the current lenient behavior (per this ticket, the empty-slots-array endpoint is intentionally used by existing-record edits and must be left alone — the fix belongs entirely on the client, before the request is even built).
3. Scope the guard to the "new record, nothing entered" case specifically (`selectedId == null && !dirty`) — do not block saving an *existing* record with no changes (a no-op save on an unchanged existing record is normal and must continue to succeed).

---

# Part 148: Sibling List/Detail Section Components Must Match Each Other's Structural Template Exactly — Header, Button Placement, and Mode Conditions (MANDATORY — Ticket #3228)

> 🔴 **Recurring Bug (Ticket #3228):** `AssessmentSection.tsx`'s list-mode header rendered unconditionally (not gated to `mode === 'list'`) and had no creation button of its own, while `PlanListView` was passed a `title` prop that duplicated the header's `<h2>` AND an `onCreateNew` prop that rendered the "＋ 新規作成" button *inside* `PlanListView` — producing a duplicated "アセスメント" title and a create button in a different location than its sibling sections `InterviewSection`/`CareConferenceSection`, which both render their own header (gated to list mode) with their own button and never pass `title`/`onCreateNew` to `PlanListView` at all.

When a codebase has multiple sibling components implementing the same list/detail/edit pattern (here: several tabs under `ElderlyTabs.tsx`, each backed by the same `PlanListView`), a new sibling — or one being fixed — must be structurally identical to the already-correct ones, not merely functionally equivalent. Two components that both "work" can still diverge in exactly where a title or button lives, which is itself a bug once the pattern is meant to be shared.

```tsx
// ❌ WRONG — AssessmentSection: header always renders, PlanListView owns title + button,
// diverging from InterviewSection/CareConferenceSection's pattern
<div className={styles.sectionHeader}><h2>アセスメント</h2></div>
<PlanListView title="アセスメント" onCreateNew={!readOnly ? startNew : undefined} ... />

// ✅ CORRECT — mirrors the sibling sections exactly: header gated to list mode,
// button lives in the header, PlanListView carries neither title nor onCreateNew
{mode === 'list' && (
  <div className={styles.sectionHeader}>
    <h2>アセスメント</h2>
    {!readOnly && (
      <button className={styles.submitButton} data-testid="assessmentNewButton" onClick={startNew}>
        ＋ 新規作成
      </button>
    )}
  </div>
)}
<PlanListView emptyText={...} columns={...} rows={...} onRowClick={...} testIdPrefix={...} />
```

**Rules:**
1. **Before implementing or fixing a section component that shares a list/detail pattern with existing sibling components, read at least one already-correct sibling first** (e.g. `InterviewSection`/`CareConferenceSection` for anything under `ElderlyTabs.tsx`) and replicate its exact structure — which element owns the header, which owns the create button, and which props the shared child component (`PlanListView`) is and is not given.
2. **A shared child component's optional convenience props (`title`, `onCreateNew`, etc.) existing does not mean every caller should use them** — if the established sibling pattern is "parent renders its own header+button, child gets neither," a new/fixed caller must follow that convention even though the child technically supports doing it the other way.
3. **Preserve existing `data-testid` values when moving an element's location** (here `assessmentNewButton` moved from inside `PlanListView` to the section's own header) so existing tests keep passing without needing to hunt down every assertion that references the old DOM position.

---

# Part 149: CSS "Tokenization"/Cleanup Passes Must Not Delete Scoped Override Rules That Look Redundant — Grep Existing Tests for the Selector First (MANDATORY — Ticket #3234)

> 🔴 **Recurring Bug (Ticket #3234):** While tokenizing `facilities.module.css` (replacing hardcoded values with CSS variables per Ticket #3233), the desktop-scope override rule `.pageHeader .primaryAction { flex: 0 0 auto; width: auto; white-space: nowrap; }` was deleted along with the base `.primaryAction` rule it looked like a duplicate of. That override existed specifically to satisfy a regression test from Ticket #1950 (header action buttons keep content width instead of stretching), plus a second test asserting the override's mobile counterpart appears *later* in source order (so the mobile media query wins the cascade). Deleting it broke both tests, and the failure only surfaced downstream as an `[Auto-Bug] Unit Test failure` ticket rather than at the time of the edit.

A CSS selector that appears to duplicate or narrow a rule already covered elsewhere in the file is not safe to remove just because the visual result looks unchanged at a glance — it may be a scoped override that a specific test (often tied to a past regression ticket) depends on existing, and depends on existing in a specific position relative to other rules (e.g. before a `@media` block, so the media query still wins the cascade).

```css
/* ❌ WRONG — deleting this during a "tokenize hardcoded values" pass because
   .primaryAction already sets flex/width elsewhere in the file */
.primaryAction:hover { ... }
/* .pageHeader .primaryAction { flex: 0 0 auto; width: auto; white-space: nowrap; }  <- removed */
@media (max-width: 768px) {
  .primaryAction { width: 100%; }
}

/* ✅ CORRECT — token values updated in place, the scoped override kept,
   and kept BEFORE the mobile media query so source order still resolves correctly */
.primaryAction:hover { ... }
.pageHeader .primaryAction {
  flex: 0 0 auto;
  width: auto;
  white-space: nowrap;
}
@media (max-width: 768px) {
  .primaryAction { width: 100%; }
}
```

**Rules:**
1. **Before deleting or merging a CSS rule during a refactor/tokenization/cleanup task, grep the project's test directory (`src/test/`) for the class name being touched.** A hit means some prior regression ticket protects that exact selector's presence, properties, or position — read the test to see what invariant it checks before touching the rule.
2. **A scoped override (e.g. `.parent .child { ... }`) is not a duplicate of the base rule (`.child { ... }`) just because both set overlapping properties** — the scoped one exists to win specificity in one context. Removing it silently reverts that context to the base rule's behavior even though the base rule itself looks untouched.
3. **When a rule interacts with a `@media` query via source order (not specificity), preserve its position relative to that query.** Moving a desktop-scope override to *after* a mobile media query — or deleting and re-adding it in the wrong place — flips which one wins the cascade at the same viewport width.
4. **Run the task with the scope it claims** — a "tokenize hardcoded values to CSS variables" ticket should only change value tokens, not remove selectors. If a rule looks redundant enough to warrant removal, that is a separate decision from the ticket's stated scope and should be flagged in the work summary rather than done silently.

---

# Part 150: Never Nest the Same Reusable Wrapper/Card Class Inside Itself — Reused Container Classes Compound Their Padding/Border/Margin (MANDATORY — Ticket #3232)

> 🔴 **Recurring Bug (Ticket #3232):** `CarePlanTab.tsx`'s 週間サービス計画表(第1表) read-view and edit-form both rendered `<div className={detailStyles.infoCard}>` as an *inner* wrapper, while the section was already wrapped in an outer `detailStyles.infoCard` from its parent. Since `.infoCard` carries its own padding and border, nesting it inside itself applied that padding/border twice, producing a visibly different (over-padded, doubled border) layout compared to the reference tabs (보험정보/면담기록/담당자회의), which use the shared `infoCard` exactly once at the outermost level.

A shared container/card class (border + padding + background, applied at a section's outer boundary) is designed to be used **once per visual card**, not at every nesting level that happens to want the same visual treatment. If an inner element needs to sit inside an already-`infoCard`-wrapped section and also needs its own layout container, it needs a **distinct class** for that inner role — even if visually it should look similar — rather than reusing the outer class.

```tsx
// ❌ WRONG — infoCard nested inside a parent that already applies infoCard,
// doubling the padding/border for CarePlanTab's read view and edit form
// (parent, elsewhere): <div className={detailStyles.infoCard}> ... <CarePlanTab /> ... </div>
<div data-testid="carePlan1View" className={detailStyles.infoCard}>
  {/* fields */}
</div>

// ✅ CORRECT — inner container gets its own class (no duplicate padding/border),
// visually tuned to sit correctly inside the already-applied outer infoCard
<div data-testid="carePlan1View" className={detailStyles.carePlanReadView}>
  {/* fields */}
</div>
```

**Rules:**
1. **Before wrapping an element in a shared card/panel class (e.g. `infoCard`, `panel`, `.card`), check whether an ancestor in the render tree already applies that same class.** If so, do not reapply it — either omit the wrapper entirely (if no extra layout is needed) or create a new, distinct class scoped to that inner role.
2. **When unifying a tab/section's look to match a reference tab, compare the FULL class chain (outer wrapper → inner containers), not just "does it use `infoCard` somewhere."** The reference tabs apply `infoCard` exactly once, at the outermost level — matching that means auditing every nested `<div>` in the section being unified for accidental duplication, not just adding the class to whichever element looks unstyled.
3. **A new "inner container" class created to fix double-nesting should be added to the same shared stylesheet (`detail.module.css`) as the class it's replacing**, not scattered into a component-local module, so future sections needing the same "content inside an already-carded section" pattern can reuse it instead of re-nesting `infoCard` again.

---

# Part 151: `next/font/google` Fetches Fonts From the Network at Build Time and MUST NOT Be Used — the Build Host Has No Outbound Internet Access (MANDATORY — Ticket #3278)

> 🔴 **Ticket #3278 (`[Auto-Bug] Build failure`):** `src/app/layout.tsx` used `next/font/google`'s `Noto_Sans_JP({...})` — an outdated pattern this guide's "Korean/CJK Web Font" section (Part 8) has since been corrected to no longer show. The build failed with ~620 font-resolution errors, all variations of Next.js trying and failing to reach `fonts.gstatic.com` to download the `.woff2` files during `next build`. **This factory's build/CI hosts have no outbound network access at build time** — any dependency that fetches a remote resource during the build step (not at runtime, not client-side) will fail the build 100% of the time, unconditionally, regardless of network conditions elsewhere. This is not intermittent or environment-specific; it always fails here.

**The mandated mechanism — a runtime `<link rel="stylesheet">` to the Google Fonts CSS2 endpoint plus a `--font-*` CSS variable declared in `globals.css` `:root`** — is shown in full (code samples, the per-page CSS Module override pitfall, the "variable declared but never referenced" failure, and the `<button>`/`<input>` inherit gotcha) in the "Korean/CJK Web Font" section under Part 8; this section states the ban itself and the migration rules. Do not use the `next/font/google` API (the `import { X } from 'next/font/google'` pattern) in this codebase at all, for any font, CJK or otherwise:

```tsx
// ❌ WRONG — fetches fonts.gstatic.com at `next build` time; build fails on this factory's hosts
import { Noto_Sans_JP } from 'next/font/google';
const notoSansJp = Noto_Sans_JP({ subsets: ['latin'], weight: ['400','500','600','700','800'], display: 'swap' });
<html lang="ja" className={notoSansJp.variable}>
  <body className={notoSansJp.className}>{children}</body>
</html>
```

**Rules:**
1. **Never write `import { ... } from 'next/font/google'` anywhere in this codebase**, for any font. This includes `Noto_Sans_KR`, `Noto_Sans_JP`, `Noto_Color_Emoji`, or any other Google font — all of them trigger the same build-time fetch and the same failure.
2. **If a font is already wired via `next/font/google` (e.g. inherited from the template or an earlier ticket), migrating it to the runtime `<link>` pattern is in-scope for ANY ticket that touches `layout.tsx` or discovers the pattern** — do not leave it in place assuming it "already works"; it only appears to work locally because local dev machines have network access, and will fail the very next build on this factory's hosts.
3. **Preserve the CSS variable name** (`--font-noto-sans-jp` / `--font-noto-sans-kr` / etc.) that `next/font/google`'s `.variable` used to define, by declaring it directly in `globals.css` `:root` instead — this keeps every existing `var(--font-noto-sans-jp)` reference in component CSS Modules working without having to touch each one.
4. **`next/font/local`** (self-hosted font files already committed to the repo, no network fetch) is unaffected by this rule and remains fine to use — the failure is specific to `next/font/google`'s network dependency, not to `next/font` as an API family.
5. **Regression test**: assert (via reading file content) that no `.ts`/`.tsx` file contains `from 'next/font/google'`, that `layout.tsx`'s `<head>` contains a Google Fonts CSS2 `<link>`, and that `globals.css` declares the expected `--font-*` variable in `:root`.
6. **Verify with `npm run build` locally before considering a font change done** — `npx tsc --noEmit` alone will not catch this; the failure only manifests during the Next.js build/compile step, not type-checking.

---

# Part 152: Multi-Table Aggregate Counts Joined Via `LEFT JOIN (SELECT ... GROUP BY ...)` MUST Be Scoped to the Outer Query's Filtered Row Set, Never the Whole Table (MANDATORY — Ticket #3275)

> 🔴 **Ticket #3275 (`[CODE REVIEW]`):** `src/lib/members.ts`'s member-list "생성문서수" (created-document-count) column joined `elderly_persons` (already filtered/paginated by `assigned_user_id IN (...)`) against **five** `LEFT JOIN (SELECT elderly_person_id AS eid, COUNT(*) AS cnt FROM <table> GROUP BY elderly_person_id)` derived tables — one each for `care_plans`, `weekly_service_plans`, `interviews`, `elderly_assessments`, `care_conference_records`. None of those five derived tables' inner `SELECT` was scoped to the outer query's filtered `elderly_persons` rows. Because the filter (`assigned_user_id IN (...)`) only applies to the outer table's columns, MySQL cannot push it down into a derived table that contains a `GROUP BY` — the optimizer is forced to fully materialize each of the 5 derived tables (i.e. `GROUP BY` over the ENTIRE table) on every single request, regardless of how few rows the page actually needs. Cost scales with total document volume across the whole (production-shared) database, not with page size.

**Rule: a `LEFT JOIN` against a `(SELECT ... GROUP BY ...)` derived table is only safe when the derived table's own `WHERE` clause restricts it to the same key set the outer query is already filtered to.** If the outer query's filter cannot be pushed into the derived table (the common case — the filter is on a different table's column, e.g. `assigned_user_id` on `elderly_persons` while the derived table groups by `elderly_person_id`), do **not** aggregate the whole table. Use one of:

```sql
-- ❌ WRONG: derived table has no WHERE — MySQL materializes (full GROUP BY scan of)
-- the ENTIRE care_plans table on every request, no matter how the outer query is filtered
SELECT ep.id, cp_cnt.cnt AS care_plan_count
FROM elderly_persons ep
LEFT JOIN (
  SELECT elderly_person_id AS eid, COUNT(*) AS cnt
  FROM care_plans
  GROUP BY elderly_person_id
) cp_cnt ON cp_cnt.eid = ep.id
WHERE ep.assigned_user_id IN (?, ?, ?);

-- ✅ CORRECT: correlated scalar subquery keyed on the outer (already-filtered) row —
-- MySQL evaluates this only for the rows that survive the outer WHERE/pagination
SELECT ep.id,
  (SELECT COUNT(*) FROM care_plans cp WHERE cp.elderly_person_id = ep.id) AS care_plan_count,
  (SELECT COUNT(*) FROM weekly_service_plans wsp WHERE wsp.elderly_person_id = ep.id) AS weekly_plan_count,
  (SELECT COUNT(*) FROM interviews iv WHERE iv.elderly_person_id = ep.id) AS interview_count,
  (SELECT COUNT(*) FROM elderly_assessments ea WHERE ea.elderly_person_id = ep.id) AS assessment_count,
  (SELECT COUNT(*) FROM care_conference_records ccr WHERE ccr.elderly_person_id = ep.id) AS conference_count
FROM elderly_persons ep
WHERE ep.assigned_user_id IN (?, ?, ?);
```

**Rules:**
1. **Before joining a `(SELECT ... GROUP BY ...)` derived table into a query that already has an outer `WHERE`/pagination filter, check whether that filter's column lives on the outer table or the derived table's source table.** If it's on the outer table (or any table other than the one being aggregated), the derived table as written will NOT be scoped by it — MySQL cannot push a filter through a `GROUP BY` boundary from an unrelated table.
2. **Prefer correlated scalar subqueries keyed on the outer row's already-filtered id** (as shown above) for per-row aggregate counts — this preserves the single-query, no-N+1 contract (one round trip) while ensuring each subquery only scans rows matching one specific `elderly_person_id`, which existing indexes on the FK column (`elderly_person_id`/`user_id`) serve directly.
3. **If a derived table truly must be used** (e.g. aggregating something more complex than a count), give it its own `WHERE elderly_person_id IN (<the same filtered id set as the outer query>)` so the derived table's `GROUP BY` only runs over the relevant rows — never leave a `GROUP BY` derived table unscoped when it's joined against a filtered/paginated outer query.
4. **This applies to every place multiple related "document/record count" aggregates are joined onto a filtered/paginated entity list** — not just this one member-list page. When adding a new "count of X per row" column to any list/table view, check the query shape against this rule before shipping.
5. **Regression/perf test**: assert the query plan (or, at minimum, the SQL text) does not contain an unscoped `GROUP BY` inside a `LEFT JOIN (...)` when the outer query has a `WHERE`/`LIMIT`/pagination clause — and assert the correlated-subquery counts match the previous derived-table counts against identical seed data (no behavior change, only a scoping/plan change).

---

# Part 153: Auto-Triggered Field Enrichment (Postal-Code Lookup, Autofill) Must NEVER Silently Overwrite Already-Populated Fields — Only an Explicit User Action May Force Overwrite (MANDATORY — Ticket #3280)

> 🔴 **Ticket #3280:** `JapaneseAddressInput`'s postal-code lookup auto-fired as soon as the user finished typing a 7-digit postal code, and unconditionally overwrote `prefecture`/`city`/`address` with the API's result — even when those fields were already populated (e.g. by OCR from an uploaded ID/document). A user who OCR-scanned a document, then typed or corrected the postal code, would have their correct OCR-extracted address silently replaced by whatever the postal-code API returned, with no warning and no way to tell it had happened.

**Rule: any auto-triggered enrichment/autofill (fires from a debounce, a field-completion detector, an `onChange`/`onBlur` side-effect — anything the user did not explicitly ask to run right now) must treat already-populated fields as data to preserve, not data to replace.** Only an explicit, user-initiated action (a dedicated "search"/"조회"/"検索" button click, or equivalent unambiguous intent) may force a full overwrite of existing field values.

```tsx
// ✅ CORRECT — overwriteExisting defaults true (explicit action = full overwrite),
// but the auto-triggered call path passes false so it never clobbers OCR/user-entered data
function handleSearch(postalCode: string, overwriteExisting: boolean = true) {
  const result = await lookupAddress(postalCode);
  if (!result) return;
  setPrefecture(prev => (overwriteExisting || !prev) ? result.prefecture : prev);
  setCity(prev => (overwriteExisting || !prev) ? result.city : prev);
  setAddress(prev => (overwriteExisting || !prev) ? result.address : prev);
}

// auto-trigger (debounced onChange once 7 digits are typed): non-destructive
useEffect(() => {
  if (isValidPostalCode(digits)) handleSearch(digits, false);
}, [digits]);

// explicit user action (dedicated search button): full overwrite is the expected behavior
<button onClick={() => handleSearch(digits, true)}>{'郵便番号で検索'}</button>
```

**Rules:**
1. **Identify every autofill/enrichment trigger that fires without a direct, single user click on a dedicated action** (debounced field-completion, `onBlur` lookups, background prefetch-and-populate) and make its write path non-destructive by default — check-before-write (`prev || newValue` / only fill empty fields) or an explicit `overwriteExisting: boolean` parameter that auto-triggers pass as `false`.
2. **An explicit user-initiated trigger (button click, form submit) may still default to full overwrite** — that is the expected behavior when a user deliberately asks the system to look something up, and defaulting it to non-destructive there would silently ignore a correction the user is actively trying to make.
3. **This applies beyond postal-code lookup** — any address/name/company-info autofill sourced from an external API or a barcode/QR/OCR scan that could race with, or fire after, another data-entry path (manual typing, a different scan, a paste) populating the same fields.
4. **Regression test**: assert that triggering the auto-path when a field already has a value leaves that value unchanged, and that triggering the explicit user-action path when a field already has a (possibly different) value replaces it with the lookup result.

---

# Part 154: A Page/Layout's `metadata.title` Must Use `title: { absolute: '...' }` — Not a Plain String — When the Title Already Contains the Brand Name (MANDATORY — Ticket #3322)

> 🔴 **Ticket #3322 (`[재발 2/3]` — this is the SECOND recorded recurrence of this exact bug):** `src/app/legal-commerce/page.tsx` set `metadata.title` to the plain string `'特定商取引法に基づく表記 - みんなのケア'`. The root layout declares `title.template = '%s | みんなのケア'`, and Next.js applies that template to ANY plain-string child title — including one that already spells out the brand name — producing a rendered `<title>` with the brand duplicated (`… - みんなのケア | みんなのケア`). The codebase already has the correct pattern in `help/layout.tsx`, `stt/layout.tsx`, `chatbot/layout.tsx`, and `src/app/page.tsx` (all use `title: { absolute: '...' }`), but `legal-commerce/page.tsx` was written as a plain string and missed it — twice.

**Rule: a plain-string `metadata.title` is ALWAYS run through the nearest ancestor layout's `title.template` if one exists.** The only way to bypass the template and render a page's title exactly as written is `title: { absolute: '...' }`. Any page/layout whose own title string already contains the brand name (or otherwise must not be templated) MUST use the `absolute` form, never a plain string.

```tsx
// ❌ WRONG — plain string still gets the root layout's '%s | みんなのケア' template applied,
// so the brand name that's already IN this string gets duplicated in the rendered <title>
export const metadata: Metadata = {
  title: '特定商取引法に基づく表記 - みんなのケア',
};

// ✅ CORRECT — title.absolute bypasses every ancestor title.template; renders exactly as written
export const metadata: Metadata = {
  title: { absolute: '特定商取引法に基づく表記 | みんなのケア' },
};
```

**Rules:**
1. **Before writing or editing any `metadata.title` in a `page.tsx`/`layout.tsx`, check whether the string already contains the site/brand name.** If it does, it MUST be `title: { absolute: '...' }`, never a plain string — a plain string is only safe when it does NOT already contain the brand (so the ancestor template can safely append it once).
2. **Grep for the existing correct pattern first** (`title: { absolute:` across `src/app/**/{page,layout}.tsx`) and match it — do not reinvent a different bypass mechanism.
3. **This bug has now recurred twice on the same page.** When fixing a recurring `<title>`-duplication bug, also grep every OTHER `page.tsx`/`layout.tsx` whose title string contains the brand name for the same plain-string mistake — fixing only the reported page leaves siblings with the identical defect to be reported one at a time.
4. **Regression test**: render the page's metadata (or assert the `title` export shape directly) and confirm the brand name appears exactly once, not twice, and that it uses the `absolute` object form when the title string contains the brand name.

---

# Part 155: A Hardcoded Fact (Format Lists, Min-Length Values, Limits) Restated in Multiple UI Locations Must Be Updated EVERYWHERE It's Duplicated, Not Just the Screen Directly Touched by the Change (MANDATORY — Tickets #3330, #3325, #3324)

> 🔴 **Ticket #3330:** Ticket #3329 changed `PASSWORD_MIN_LENGTH` from 12 to 8 and updated the signup form's label/hint — but missed 3 other places that hardcoded the literal text `"12文字以上"`: `PasswordChangeModal.tsx`, `ResetPasswordClient.tsx` (both the guidance text and the field label), and the FAQ answer in `helpData.ts`. All three drifted out of sync with the actual `PASSWORD_MIN_LENGTH = 8` constant in `src/lib/auth/validation.ts`.
> 🔴 **Ticket #3325:** The STT help FAQ answer claimed only MP3 is supported (and explicitly said M4A is NOT supported), directly contradicting both help section 13's own "MP3等" wording and the real `ALLOWED_MIME_TYPES`/`ALLOWED_EXTENSIONS` in `src/app/api/stt/route.ts` and `src/app/api/interviews/stt/jobs/route.ts` (which actually accept MP3, M4A, AAC, FLAC, OGG, WAV).
> 🔴 **Ticket #3324:** The document-upload help FAQ answer listed only 3 accepted formats (JPEG/PNG/PDF) while help section 6, elsewhere in the SAME file, correctly lists all 6 (JPEG, PNG, GIF, WebP, HEIC/HEIF, PDF).

**Rule: a fact that is restated as a hardcoded literal (a number, a list of formats, a limit) in more than one place is a duplication liability — every occurrence must be found and updated together whenever the underlying value or source-of-truth code changes.** This is distinct from copying a shared constant: these bugs were all in prose/label strings that could not simply `import` the constant, so the sync has to be done by hand, and hand-syncing is exactly where these regressions happened.

```tsx
// ❌ WRONG — the min-length is hardcoded as prose text in N different files/components,
// with no link back to the one place that actually enforces it
// PasswordChangeModal.tsx:      <p>パスワードは12文字以上で入力してください</p>
// ResetPasswordClient.tsx:      <p>12文字以上の新しいパスワードを設定してください</p>
// helpData.ts (FAQ answer):     "...12文字以上の..."
// (meanwhile) validation.ts:    export const PASSWORD_MIN_LENGTH = 8;

// ✅ CORRECT — every UI string that states the limit interpolates the single source of truth
import { PASSWORD_MIN_LENGTH } from '@/lib/auth/validation';
<p>{`パスワードは${PASSWORD_MIN_LENGTH}文字以上で入力してください`}</p>
```

**Rules:**
1. **When a ticket changes a constant, limit, or supported-format list that is user-facing, grep the ENTIRE codebase for the old literal value/text** (the old number as a string, the old format list's members, etc.) across components, labels, hints, AND `helpData.ts`/FAQ/copy files — not just the screen named in the ticket. `helpData.ts` in particular is a recurring blind spot: it is rarely opened when fixing a form/validation bug, but it restates the same facts in prose.
2. **Prefer interpolating the actual constant/source-of-truth into the string over hardcoding the value a second time** (as shown above) wherever the string lives in a `.tsx`/`.ts` file that can import it. Where a value must live in a pure-data/copy file (like a FAQ answer) that can't easily import app constants, leave a comment noting the source constant so the next change finds it.
3. **When two sections of the SAME document/page state the same fact (e.g. a help page's own body text vs. its own FAQ section), they must already agree with each other** — a contradiction inside one document, not just staleness against code, is a stronger signal something was never grepped.
4. **Regression test**: for a numeric/limit fact, assert the rendered string interpolates the actual constant (so a future constant change can't silently desync the text again); for a list-of-formats fact, assert the FAQ/help text does not contradict the actual `ALLOWED_*`/format-list constant enforced by the relevant API route.

---

# Part 156: Any `<form>` Whose Fields Use HTML5 Native Validation Attributes (`required`, `minLength`, `pattern`) Alongside Custom `onSubmit` Validation MUST Have `noValidate` (MANDATORY — Ticket #3331)

> 🔴 **Ticket #3331:** `SignupClient.tsx` (`signupForm`, `verifyForm`) and `ResetPasswordClient.tsx` (`resetForm`) rendered `PasswordField` with native `minLength`/`required` attributes, but their `<form>` elements did not have `noValidate`. The browser's native HTML5 validation intercepted the submit event and showed its own (English, unlocalized) tooltip BEFORE the form's `onSubmit` handler — which already contained correct Japanese-localized validation logic (`validatePasswordForm`) — ever ran. The working reference pattern already existed in `PasswordChangeModal.tsx` (mypage), which does have `noValidate`.

**Rule: if a `<form>` renders any input with a native HTML5 validation attribute (`required`, `minLength`, `maxLength`, `pattern`, `type="email"`, etc.) AND also relies on custom `onSubmit`/React-state validation to produce localized error messages, the `<form>` MUST have the `noValidate` attribute.** Without it, the browser's native validation UI wins the race and the custom validation code becomes dead code for the invalid-input case — it only ever runs when the input happens to already satisfy the native constraints.

```tsx
// ❌ WRONG — native minLength/required fires the browser's own (English) tooltip
// and blocks the submit event before onSubmit's Japanese validatePasswordForm ever runs
<form onSubmit={handleSubmit}>
  <PasswordField required minLength={8} value={password} onChange={setPassword} />
</form>

// ✅ CORRECT — noValidate disables native validation UI/blocking; the custom
// onSubmit handler (with localized messages) is now the only validation path
<form noValidate onSubmit={handleSubmit}>
  <PasswordField required minLength={8} value={password} onChange={setPassword} />
</form>
```

**Rules:**
1. **Any new `<form>` that uses a shared input component carrying native validation attributes (`PasswordField` or similar) and also has custom `onSubmit` validation logic must add `noValidate` to the `<form>` tag** — check this at the same time the form is written, not after a browser test catches the English tooltip.
2. **Grep for other `<form>` elements using the same shared validated-input components** (`PasswordField` and equivalents) that are missing `noValidate` — this bug pattern repeats per-form, so one report usually means siblings have it too (as seen here: 3 forms across 2 files needed the same fix in one ticket).
3. **`PasswordChangeModal.tsx` is the confirmed-working reference implementation** — when in doubt about the correct pattern for a password-related form, compare against it.
4. **Regression test**: assert the `<form>` element has the `noValidate` attribute, AND assert that submitting the form with input violating the native constraint (e.g. a too-short password) does NOT trigger a network/API call and instead shows the localized (Japanese) validation error from the custom handler.

---

# Part 157: Raw Text Inside a Flex Container Needs an Explicit Wrapping `<span>` with `min-width: 0` — `word-break: keep-all` on the Flex Container Alone Will Clip CJK Text (MANDATORY — Ticket #3315)

> 🔴 **Ticket #3315:** The help page's TOC sidebar (`.tocLink`, a flex container) rendered `entry.title` as a raw text node with no wrapping element, and `.tocLink` had `word-break: keep-all`. A flex item with no explicit width defaults to `min-width: auto` (not shrinkable), `keep-all` treats an unbroken CJK string as one atomic unbreakable token, and the ancestor `.tocList`'s `overflow-y: auto` also computes the cross-axis to `auto` per spec (clipping overflow instead of wrapping it). The combination clipped the final character ("理") off a 12-character TOC label that slightly exceeded the sidebar's ~190px width.

**Rule: any text rendered as a direct child of a flex container, where the text might overflow, must be wrapped in its own element with `min-width: 0; flex: 1;` — a bare text node inside a flex container cannot be individually sized or forced to shrink/wrap.** `word-break: keep-all` on a Japanese/CJK string is safe ONLY when the containing element can actually shrink or wrap the whole token — never combine it with an unconstrained/unwrapped flex item.

```css
/* ❌ WRONG — .tocLink is the flex container AND holds the raw text node directly;
   keep-all + default min-width:auto + ancestor overflow:auto clips the text */
.tocLink {
  display: flex;
  word-break: keep-all;
}

/* ✅ CORRECT — text lives in its own flex-item span that can shrink and wrap */
.tocLink {
  display: flex;
}
.tocLabel {
  min-width: 0;
  flex: 1;
  word-break: normal;
  overflow-wrap: break-word;
}
```
```tsx
// ✅ CORRECT — wrap the text node so it has its own styleable flex-item box
<a className={styles.tocLink} href={entry.href}>
  <span className={styles.tocLabel}>{entry.title}</span>
</a>
```

**Rules:**
1. **Never leave translatable/CJK text as a bare text node directly inside a `display: flex` element if the text's length is dynamic or close to the container's width** — wrap it in a `<span>` (or equivalent) that is itself the sized flex item.
2. **That wrapping element needs `min-width: 0` explicitly** — flex items default to `min-width: auto`, which prevents shrinking and defeats `overflow-wrap`/`word-break: normal` even when they're present.
3. **Do not put `word-break: keep-all` on a flex container that holds unwrapped or unconstrained text** — if CJK text must stay word-break: keep-all for readability, it must be on an element that can also shrink (`min-width: 0`) or that has `overflow-wrap: break-word` as a fallback for the case where a single token still doesn't fit.
4. **This is a style/layout-only fix class — no behavior changes, so a new automated test is not required** when the fix is scoped to CSS + a wrapping span with no logic change (consistent with the guide's existing style-only test-skip exception).

---

# Part 158: When Deleting or Restructuring UI Content/Shared Markup, Grep Tests for Hardcoded Counts and Markup Assertions Against What Was Removed (MANDATORY — Tickets #3321, #3311)

> 🔴 **Ticket #3321** (fixing `[Auto-Bug]` from Ticket #3320, which deleted 書類箱-related help content): `HelpFaqAccordion.test.tsx` had a hardcoded `toHaveLength(26)` that broke when #3320 legitimately reduced the FAQ count from 26 to 24 — the component itself was correct, only the test's hardcoded literal was stale.
> 🔴 **Ticket #3311** (fixing `[Auto-Bug]` from Ticket #3310, which migrated 8 static HTML tool pages off `.topbar` onto a unified `#appHeader`): 4 test suites hardcoded assertions against the now-removed `.topbar`-based global-menu-drawer markup, testids, and JS functions — the source migration was correct and intentional, only the tests still asserted the old markup existed.

**Rule: whenever a ticket intentionally deletes UI content, removes a data item, or migrates shared markup to a new structure, the tests covering that content/markup must be updated in the SAME ticket — search for every hardcoded count, testid, class name, or function name tied to what was removed, not just the primary render path.** A test asserting a stale literal count or asserting the presence of markup that was deliberately deleted is not "protecting" anything — it is guaranteed to fail on the next unrelated ticket and get misattributed as a regression in that ticket's `[Auto-Bug]`.

```tsx
// ❌ WRONG — hardcoded literal count; silently breaks the next time the underlying
// data source's length legitimately changes, and looks like a regression in that ticket
expect(screen.getAllByRole('button', { name: /faq/i })).toHaveLength(26);

// ✅ CORRECT — derive the expected count from the same source-of-truth data
// the component itself renders from, so the assertion tracks intentional changes
import { HELP_FAQ_GROUPS } from '@/constants/helpData';
const expectedCount = HELP_FAQ_GROUPS.flatMap(g => g.questions).length;
expect(screen.getAllByRole('button', { name: /faq/i })).toHaveLength(expectedCount);
```

**Rules:**
1. **Before deleting a UI section, data item, or piece of shared markup, grep the test suite for that item's testid/class name/count/function name** — this is the guide's existing "don't hardcode counts that can change" rule, extended explicitly to cover deletions and structural migrations, not just additions.
2. **Prefer deriving expected counts/lists from the same source-of-truth constant the component renders from** (as shown above) rather than a hardcoded literal — this makes the test track intentional content changes automatically instead of breaking on every one.
3. **When migrating shared markup (e.g. a header/drawer pattern) across multiple pages, update ALL tests referencing the OLD markup/testids in that same ticket** — do not leave it to the next `[Auto-Bug]` ticket to discover and attribute the failure to whatever unrelated work happens to run next.
4. **A test suite asserting "this now-removed thing is absent" is valuable and should be ADDED, not just the stale positive assertion deleted** — e.g. an explicit "no 書類箱 references anywhere in the document" test, or a "old `.topbar`/drawer markup is absent, new unified header is present" test, catches a future accidental revert.
5. **Regression test**: this rule's own compliance check — after any deletion/migration ticket, run the full test suite locally and confirm zero failures reference the removed content before marking the ticket complete.

---

# Part 159: AI Vision Cannot Reliably Read Graphical Selection Marks (Circled/Bolded/Underlined Items) in Scanned Documents — Always Provide an `unreadable_fields`-Style Manual-Entry Fallback for Such Fields (MANDATORY — Ticket #3313)

> 🔴 **Ticket #3313:** 居宅サービス計画書（第1表） is a scanned PDF form where the care level is indicated by a graphical mark (a circle "〇", bold, or underline) around one of several printed options, not as extractable text. AI vision extraction cannot reliably detect which option is marked. The fix added a document-type-specific supplemental prompt (asking the model to look for visual distinguishing marks and return `null` if undeterminable) AND, independently of whether the model itself flagged the failure, a code-level fallback (`buildExtractionNotice`) that adds care-level fields to `unreadable_fields` whenever this document type's care-level value comes back unpopulated — so the user is always told to enter it manually rather than silently getting a blank/wrong field.

**Rule: any AI-vision-based document field extraction feature must assume graphical/positional selection marks (circles, checkmarks, bolding, underlining, "X"s in a box) will sometimes be misread or missed — the extraction result MUST be paired with a manual-entry fallback signal for fields that plausibly came from that kind of mark, not just for fields the model explicitly says it couldn't read.**

```ts
// ❌ WRONG — trusts the model's silence as success; a field that came back empty
// because the model missed a circled mark looks identical to "this document has no such field"
const careLevel = extracted.care_level; // undefined — rendered as blank, no signal to the user

// ✅ CORRECT — a code-level (not just model-reported) check flags likely-graphical fields
// that came back empty, so the user always gets a manual-entry prompt for them
function buildExtractionNotice(sourceType: string, extracted: Record<string, unknown>) {
  const unreadable = [...(extracted.unreadable_fields ?? [])];
  if (sourceType === '居宅サービス計画書（第1表）' && !extracted.care_level) {
    unreadable.push({ field: 'care_level', reason: '選択マークの自動読取に失敗した可能性があります。手動で入力してください。' });
  }
  return unreadable;
}
```

**Rules:**
1. **When adding AI-vision extraction for a new document type, identify which fields are represented by a graphical/positional mark rather than printed text** (circles, checkboxes, underlines, highlighting) and treat them as high-risk for silent extraction failure.
2. **Do not rely solely on the model self-reporting "I couldn't read this"** — add a code-level check (as shown) that flags the field as unreadable/needing-manual-entry whenever it comes back empty for a document type known to encode it graphically, even if the model didn't explicitly say so.
3. **Surface unreadable/low-confidence fields to the user as an explicit manual-entry prompt** (`unreadable_fields`-style notice), never as a silently blank or silently wrong pre-filled value — a wrong pre-filled care level is worse than an empty one the user is asked to fill in.
4. **Regression test**: assert that when the model returns a document of the flagged type with the graphical-mark field empty, `unreadable_fields` contains an entry for it — both when the model itself reports it as unreadable and when the model simply omits it without comment.

---

# Part 160: Validation Rules for a Shared Logical Field Must Be Enforced Identically Across EVERY Entry Point That Collects It — Audit All Locations Before Adding or Removing a Field-Level Validation Rule (MANDATORY — Ticket #3312)

> 🔴 **Ticket #3312:** `OnboardingFlow.tsx` (and its server route `src/app/api/user/onboarding/step1/route.ts`) enforced a katakana-only format restriction on the フリガナ (furigana) field, but no other entry point in the app collecting the same logical field — `ElderlyForm`, `IntakeForm`, `elderlyRepo` — enforced that restriction. A user could pass onboarding's stricter check but then have furigana in a different format accepted everywhere else, making the restriction inconsistent rather than a real system-wide guarantee.

**Rule: before adding (or removing) a validation rule on a field, find every OTHER component and server route in the app that collects the same logical field and confirm they all apply the same rule.** A validation rule enforced at only one of several entry points for the same data does not actually guarantee the invariant it appears to guarantee — it only blocks users unlucky enough to go through that particular entry point, while every other path accepts the "invalid" data anyway.

```ts
// ❌ WRONG — furigana format is validated in OnboardingFlow's client component
// AND its server route, but ElderlyForm / IntakeForm / elderlyRepo accept any string
// for the exact same logical field — the "guarantee" only holds for one entry path
function validateFurigana(value: string) {
  if (!isKatakana(value)) throw new Error('フリガナはカタカナで入力してください');
}

// ✅ CORRECT — either enforce the SAME rule at every entry point for this field,
// or (as this ticket did) remove the inconsistent stricter rule so all entry points agree
// on the same (looser) contract: non-empty, length-bounded, no format restriction
function validateFurigana(value: string) {
  if (value.trim().length === 0) throw new Error('フリガナを入力してください');
  if (value.length > MAX_KANA) throw new Error(`フリガナは${MAX_KANA}文字以内で入力してください`);
}
```

**Rules:**
1. **Before adding a new validation rule to a field on ANY one component/route, grep for every other component and server route that reads/writes the same logical field** and add the identical rule to all of them in the same ticket — a rule added to only one entry point is a latent consistency bug from the moment it ships.
2. **If a validation rule already exists at only SOME entry points for a shared field, resolve the inconsistency by either propagating it everywhere or removing it everywhere** — do not leave it partially enforced. Removing to match the majority (as this ticket did) is a legitimate resolution when the stricter rule was never actually a deliberate system-wide requirement.
3. **This applies to format restrictions, length limits, required/optional-ness, and allowed-character sets** — any per-field rule that could plausibly need to hold system-wide.
4. **Regression test**: assert that submitting the same field value through every entry point (each client form + each server route) produces the same accept/reject outcome — a value accepted by one entry point and rejected by another for the same logical field is the bug this rule prevents.

---

# Part 161: `DROP COLUMN IF EXISTS` Is Also MariaDB-Only Syntax — And One Bad ALTER Statement Can Cascade Into an Unrelated-Looking "Unknown column" Error Later in `ensureSchema()` (MANDATORY — Ticket #3377)

> 🔴 **Ticket #3377:** `src/lib/db.ts`'s `ensureSchema()` ran `ALTER TABLE elderly_persons DROP COLUMN IF EXISTS legacy_status`. This is MariaDB syntax; on MySQL it throws a syntax error and aborts the function immediately — every ALTER statement written AFTER it in the same function never runs. The visible symptom was a later, unrelated error: `Unknown column 'u.purge_after'` from a query against a table whose `ADD COLUMN purge_after` statement was further down in the same `ensureSchema()` and never got a chance to execute. Debugging started by chasing the `purge_after` error as if it were the actual bug, before finding the real cause was the earlier `DROP COLUMN IF EXISTS` statement silently killing the rest of the function.

**Rule:** `IF EXISTS` / `IF NOT EXISTS` clauses on `ALTER TABLE ... DROP COLUMN` / `ADD COLUMN` are **MariaDB-only** — MySQL has no such clause and throws a syntax error (see Part on `ADD COLUMN IF NOT EXISTS`, Ticket #1635, above). This applies identically to `DROP COLUMN`: wrap it in try-catch and ignore the MySQL error code for "column doesn't exist" (`ER_CANT_DROP_FIELD_OR_KEY`) instead of relying on `IF EXISTS`.

```typescript
// ❌ WRONG — MariaDB-only syntax, throws a syntax error on MySQL and
// ABORTS every statement after it in the same ensureSchema() call
await pool.query(`ALTER TABLE elderly_persons DROP COLUMN IF EXISTS legacy_status`);

// ✅ CORRECT — same idempotent-migration pattern already used for ADD COLUMN,
// applied to DROP COLUMN with the matching MySQL error code
try {
  await pool.query(`ALTER TABLE elderly_persons DROP COLUMN legacy_status`);
} catch (err: any) {
  if (err.code !== 'ER_CANT_DROP_FIELD_OR_KEY') throw err;
  // column already dropped (or never existed) — safe to ignore
}
```

**Rules:**
1. **Never use `IF EXISTS` / `IF NOT EXISTS` on `ALTER TABLE ADD COLUMN` or `DROP COLUMN`** — always use try-catch with the matching MySQL error code (`ER_DUP_FIELDNAME` for ADD, `ER_CANT_DROP_FIELD_OR_KEY` for DROP).
2. **When one `ALTER TABLE` statement in `ensureSchema()` throws uncaught, every statement written after it in the same function silently never runs** — a single bad statement near the top of the function can produce error symptoms (e.g. "Unknown column") that look like they belong to a completely different table or feature further down the function.
3. **When debugging an "Unknown column" / "Table doesn't exist" error from a table whose creation/alteration is handled in `ensureSchema()`, check whether an EARLIER statement in the same function is throwing first** — two seemingly-unrelated errors are often one root cause, not two separate bugs.
4. **Regression test**: run `ensureSchema()` against a real MySQL instance (not just check the SQL string) — a syntax error like this only surfaces at actual execution time, and every table/column that `ensureSchema()` is supposed to create after the bad statement should be asserted to exist after the run.

---

# Part 162: Test Selectors Must Scope to Component-Specific Markers, Not Bare Attribute Matches, When Other Elements on the Page Can Share the Same Attribute Value (MANDATORY — Ticket #3372)

> 🔴 **Ticket #3372:** `ticket-1679-ga4-events.test.ts` selected its target link with `container.querySelector('a[href="/tools/some-tool"]')`. This worked until ticket #3371 added a shared `LpHeader` component above the existing page content, and that header ALSO contained a link with `href="/tools/some-tool"` (a nav shortcut). `querySelector` returned the header's link — the first match in document order — instead of the intended `.tool-card` link, and the test started asserting GA4 event wiring against the wrong DOM node.

**Rule:** a test selector built from only a generic HTML attribute (`href`, `data-testid`-less `<a>`/`<button>` tags, plain text content, etc.) is safe only as long as no other element on the page happens to share that attribute value — and that assumption breaks silently the moment an unrelated component (e.g. a shared header/footer/nav) is added elsewhere on the same page. Always scope the selector to a class or `data-testid` that is specific to the component under test.

```typescript
// ❌ WRONG — matches ANY <a> with this href, including a shared header's nav link
const link = container.querySelector('a[href="/tools/some-tool"]');

// ✅ CORRECT — scoped to the component-specific class, so a shared header
// added later (with the same href, for navigation) cannot shadow it
const link = container.querySelector('a.tool-card[href="/tools/some-tool"]');
```

**Rules:**
1. **Never select test targets by a bare generic attribute alone** (`href`, `src`, plain tag name, visible text) when the attribute value is plausible to appear elsewhere on the page (nav links, footer links, breadcrumbs) — always add a component-specific class or `data-testid` to the selector.
2. **When adding a new shared component (header/footer/nav/breadcrumb) that renders links/buttons to existing routes, grep existing tests for selectors matching those same hrefs/labels** — a shared component reusing an existing URL or label can silently shadow an existing test's `querySelector` match.
3. **`querySelector` returns the FIRST match in document order** — if a shared component is rendered before the page's main content (as headers typically are), it wins ties silently; there is no error, just a wrong-but-truthy result.
4. **Regression test**: after adding this specificity, verify the test still fails if the SPECIFIC element under test (not the shared header's copy) is broken — a selector that's merely made unique but happens to match the wrong element again would defeat the purpose.

---

# Part 163: A Variant `:hover` Rule Must Redeclare EVERY Property It Wants to Differ From a Shared Base `:hover` Rule — Adding a New Property Alone Does Not Override an Un-Redeclared One (MANDATORY — Ticket #3365)

> 🔴 **Ticket #3365:** `login.module.css` had a base rule `.socialButton:hover:not(:disabled) { background: #f8f9fb; }` shared by all social login buttons, and a LINE-specific variant `.socialLine:hover:not(:disabled) { box-shadow: ...; }` that only added a `box-shadow` on hover — it never redeclared `background`. The LINE button was expected to turn LINE-brand green (`#06c755`) on hover, but instead showed the shared gray `#f8f9fb` background from the base rule, because CSS only overrides a property when the winning rule explicitly redeclares that SAME property; adding an unrelated new property does not implicitly cancel a property set by another matching rule. (This is a different bug mechanism from the existing hover/`.active` **specificity-tie** Part above, Ticket #2651 — that Part is about which of two rules setting the SAME property wins on a tie; this one is about a rule that never sets the property at all, so there is no tie to resolve.)

**Rule:** when a component variant needs a DIFFERENT value for a property that a shared/base rule already sets for the same state (e.g. `:hover`), the variant rule must explicitly redeclare that property with its own value — it is not enough to add only the NEW properties the variant needs; every property that should differ from the base must be restated.

```css
/* ❌ WRONG — variant hover rule only adds box-shadow; background is never
   redeclared, so the base rule's gray background leaks through on hover */
.socialButton:hover:not(:disabled) {
  background: #f8f9fb;
}
.socialLine:hover:not(:disabled) {
  box-shadow: 0 2px 8px rgba(6, 199, 85, 0.3);
}

/* ✅ CORRECT — variant rule redeclares background explicitly, so it no
   longer depends on (or is shadowed by) the base rule's value */
.socialButton:hover:not(:disabled) {
  background: #f8f9fb;
}
.socialLine:hover:not(:disabled) {
  background: #06c755;
  box-shadow: 0 2px 8px rgba(6, 199, 85, 0.3);
}
```

**Rules:**
1. **When writing a variant/override rule for the same state as an existing base rule, list out every property the base rule sets for that state and explicitly decide, for each one, whether the variant needs its own value** — silently omitting one is not "inheriting the base value on purpose," it just happens to work out that way only if the base rule loses the cascade entirely (which it usually doesn't, if it's still a matching rule).
2. **This is distinct from the specificity-tie problem** (two rules setting the SAME property, decided by specificity/source order) — here, only ONE rule sets the property at all, so it always wins regardless of the other rule's specificity or position, unless explicitly redeclared.
3. **This applies to any state-scoped variant** (`:hover`, `:focus`, `:disabled`, `:active`, modifier classes) layered on top of a shared base rule for the same component family.
4. **Regression test**: assert the actual computed/rendered value (e.g. background color) of the variant element in the relevant state, not just that the variant's own new property (e.g. box-shadow) is present — a passing box-shadow assertion would not have caught this bug.

---

# Part 164: `.not.toContain('forbiddenPattern')`-Style Architecture-Guard Assertions Must Strip Comments Before Checking — A Legitimate Comment Naming the Forbidden Pattern Is a False Positive (MANDATORY — Ticket #3370)

> 🔴 **Ticket #3370:** `legal-commerce-page.test.tsx` had `expect(clientSrc).not.toContain('sanitizeCommerceHtml')` to guard that the client component never re-implements HTML sanitization (sanitization must stay server-side only). Ticket #3369 legitimately added a JSDoc comment to the client component explaining WHY sanitization is NOT done client-side, and that comment named `sanitizeCommerceHtml` in prose to reference the server-side function it deliberately avoids duplicating. The bare substring check failed the test even though the code was correct — the comment, not the code, contained the forbidden string.

**Rule:** an architecture-guard test asserting a source file does NOT contain some forbidden identifier/pattern must strip comments from the source text before running the check — otherwise a comment that legitimately discusses, references, or explains why a pattern is avoided (which is exactly the kind of comment such a guard should encourage) will falsely fail the test.

```typescript
// ❌ WRONG — fails if a comment merely mentions the pattern by name,
// even when explaining why the code correctly avoids it
expect(clientSrc).not.toContain('sanitizeCommerceHtml');

// ✅ CORRECT — strip comments first, so only actual code is checked
function stripComments(source: string): string {
  return source
    .replace(/\/\*[\s\S]*?\*\//g, '')  // block comments (incl. JSDoc)
    .replace(/\/\/.*$/gm, '');          // line comments
}

expect(stripComments(clientSrc)).not.toContain('sanitizeCommerceHtml');
```

**Rules:**
1. **Any `.not.toContain(...)` / `.not.toMatch(...)` architecture-guard assertion checking raw source text must strip comments first** — a naive substring/regex check cannot distinguish "this pattern is used in code" from "this pattern is mentioned in a comment explaining it is NOT used."
2. **Do not respond to this failure mode by removing or shortening the explanatory comment** — a comment documenting why a forbidden pattern is deliberately avoided is valuable; fix the test's check, not the code's documentation.
3. **This applies to any negative source-text assertion**, not just sanitization guards — forbidden-import checks, forbidden-API-usage checks, and similar architecture tests are equally vulnerable once someone adds a comment that names the forbidden thing.
4. **Regression test**: add a comment mentioning the forbidden pattern by name (without using it in actual code) and confirm the guard test still passes — this is the exact scenario `stripComments` must handle.

---

# Part 165: CSS Layout Dimensions (Label-Column Widths, Gaps) Must Reference the Shared Design-Token Custom Property, Never a Hardcoded Literal — Even When the Literal Currently Renders Correctly (MANDATORY — Tickets #3408, #3386, #3400)

> 🔴 **Tickets #3408, #3386:** Two separate `[Browser Test]` bugs, same root cause: a label-column width was hardcoded as a literal pixel value instead of the project's shared token, and it happened to fit the CURRENT label text but wrapped to 2 lines for a longer label. `AssessmentSection.module.css`'s `.readOnlyList` hardcoded `grid-template-columns: 200px 1fr` while every sibling pattern in the same project (`.fieldRow` at 220px, `ElderlyDetailShared.module.css`'s `.infoRow` using `var(--col-label)`) used the shared 220px token — the 20px shortfall wrapped `障害高齢者の日常生活自立度` (13 chars) to 2 lines. Separately, when `ElderlyBasicInfoCard.module.css` was split out of `detail.module.css` (#3407), its `.summaryRow` grid was hardcoded to `72px 1fr`, which fit `介護度` (3 chars) but wrapped `担当ケアマネ`/`認定期間` (4-5 chars + a warning icon) to 2 lines.
> 🔴 **Ticket #3400:** `.heldLocationRow`/`.attendeeRow` in `CareConferenceSection.module.css` used `var(--space-2)` (8px) for their row `gap` while the structurally identical sibling row `.inlineRow` in the same file used `var(--space-4)` (16px) — an inconsistency introduced by not referencing the same spacing token across rows of the same kind.

**Rule:** when writing or copying a CSS rule that sets a layout dimension the project already has a design-token custom property for (label/column width `var(--col-label)`, spacing `var(--space-2)`/`var(--space-4)`/etc., font size `var(--text-sm)`/`var(--text-md)`/`var(--text-lg)`), always reference the token — never hardcode a literal value, even one that "looks about right" or currently renders without wrapping. A literal value only reflects the CURRENT content/font at the moment it was written; it does not adapt when content, font-size, or a sibling component's value changes, and it drifts silently out of sync with every other place in the project that correctly uses the token.

```css
/* ❌ WRONG — hardcoded literal, drifts from the project's actual label-column
   standard (220px) and does not adapt to longer label text */
.summaryRow {
  display: grid;
  grid-template-columns: 72px 1fr;
}

/* ✅ CORRECT — references the same shared token every other label-column
   layout in the project uses */
.summaryRow {
  display: grid;
  grid-template-columns: var(--col-label) 1fr;
}
```

**Rules:**
1. **Before hardcoding ANY pixel width, spacing, or font-size value in a CSS module, check whether the project already defines a design-token custom property for that concept** (search `globals.css`'s `:root` block and sibling CSS modules in the same component family for `var(--col-label)`, `var(--space-*)`, `var(--text-*)`, etc.) and use the token instead of a literal.
2. **This applies even when extracting/splitting a shared CSS file into new per-component modules** — the extraction must carry over the ORIGINAL token reference, not a literal snapshot of whatever pixel value the token currently resolves to. Splitting `detail.module.css` into `ElderlyBasicInfoCard.module.css` is exactly what introduced the `72px` literal in #3408.
3. **When multiple rows/sections within the SAME component serve the same structural role** (e.g. several rows of label+input pairs), they must all reference the identical spacing/width token — an inconsistency between sibling rows (one at `var(--space-2)`, another at `var(--space-4)`) is itself the bug, independent of which value is "more correct."
4. **A literal value that currently fits is not evidence the literal is safe** — verify against the actual widest content the field can hold (longest label text, icon-suffixed labels), not just the specific label visible in the bug report.

---

# Part 166: A CSS/Class Consolidation Refactor Must Be Swept to Completion in One Pass Across Every Consumer — Dead Imports, Duplicate Class Names, and Now-Unused Class Definitions Must All Be Removed, Not Left for Follow-Up Tickets (MANDATORY — Tickets #3409, #3392, #3391, #3389, #3387)

> 🔴 **Tickets #3409, #3392, #3391, #3389, #3387:** A single "consolidate duplicate CSS classes into a shared module" effort on the 이용자 상세 (elderly detail) screen spanned at least 5 separate follow-up tickets, each catching leftovers the previous one missed: `AssessmentSection.tsx`/`DocumentArchiveSection.tsx` kept importing `detail.module.css` after their styles had already moved to a shared module, with zero actual usages left in the file (#3409, dead import); `plan1FieldLabel`/`inlineLabel` were replaced with the shared `viewFieldLabel` class in most but not all places across two tickets (#3391 then #3392, the second discovering the first had left the `.inlineLabel` definition removed but MORE consumer references still on the old classes); `addButton`/`readOnlyTitle`/`sectionHeading` duplicate classes across 4+ component files were consolidated into `submitButton`/`subSectionTitle` over #3387, and dead-code cleanup of the fully-migrated-away `Tabs.module.css` rules (`.list`, `.itemCard`, `.itemHeader`, etc.) only happened in #3389, explicitly noted as "items left over from #3388, #3387, #3386."

**Rule:** a CSS/class consolidation refactor (extracting duplicate classes into a shared module like `ElderlyDetailShared.module.css`, or renaming several near-identical classes to one canonical name) is not complete until a full sweep confirms THREE things across every file in the affected component family, not just the files the current ticket happened to touch: (1) no remaining references to the old/duplicate class name anywhere, (2) no now-unused import of the file the classes moved out of, (3) the old class's CSS definition itself has been deleted once every consumer is confirmed migrated.

```bash
# Before declaring a class-consolidation/CSS-split refactor complete, grep the
# WHOLE component family — not just the files this ticket edited:
grep -rn "oldClassName\b" src/components/elderly/         # any consumer left?
grep -rn "from '@/app/elderly/\[id\]/detail.module.css'" src/components/elderly/  # dead imports?
grep -rn "\.oldClassName" src/components/elderly/*.module.css  # dead definitions?
```

**Rules:**
1. **When a ticket's task is to migrate class X → class Y (or to move styles out of file A into file B), grep the ENTIRE component family for remaining references to X (or imports of A) before finishing** — do not assume the files listed in the ticket description are the only consumers.
2. **A CSS import that is no longer referenced anywhere in the file must be deleted, not left in place** — a dead import silently reads as "this file still depends on that stylesheet" to the next engineer/AI, and multiplies the surface a future consolidation ticket has to re-check.
3. **Do not delete an old class definition until confirming (via grep) that every consumer has migrated to the new class** — deleting too early breaks remaining consumers; leaving it too long after migration accumulates dead CSS that the next ticket has to rediscover and clean up.
4. **If a refactor is too large to complete in one ticket, explicitly note in the work summary which consumers/classes were intentionally left for a follow-up** — an unstated partial migration is what turned this into a 5-ticket cleanup chain instead of a bounded, visible one.

---

# Part 167: New Literal UI Text/Punctuation Must Match the Convention Already Established by Sibling Components in the Same Screen — Check How Equivalent Existing Elements Render the Same Symbol Before Hardcoding an ASCII Default (MANDATORY — Ticket #3401)

> 🔴 **Ticket #3401:** `CareConferenceSection.tsx`'s "신규작성" (new-record) button used the ASCII plus sign `+ 新規作成`, while the other section tabs on the same 이용자 상세 (elderly detail) screen used the full-width plus `＋ 新規作成` for their equivalent buttons. The fix was a literal 2-character string replacement (button text + its `aria-label`), but the underlying miss was writing a plausible-looking ASCII symbol without checking what the sibling components on the same screen actually used for the same UI element.

**Rule:** when writing new literal UI text that includes punctuation/symbols that have both an ASCII and a full-width (or otherwise locale-specific) form (`+`/`＋`, `-`/`－`, `!`/`！`, etc.), check how equivalent existing elements in sibling components on the same screen render that symbol, and match it exactly — do not assume the ASCII/default keyboard character is correct just because it is visually similar.

**Rules:**
1. **Before adding a new button/label/text string containing punctuation, grep sibling components in the same screen/feature area for the same UI pattern** (e.g. other "새로 만들기"/新規作成 buttons in other tabs of the same detail page) and copy their exact character forms, not just their wording.
2. **This is a screen-level consistency check, not a general Unicode-correctness rule** — the "correct" form is whatever the sibling components in the SAME locale/screen context already use, since that is what the user visually compares against.
3. **Apply the same string in every place it appears** — button visible text AND any parallel `aria-label`/`title` attribute carrying the same text must both be updated together (#3401 required both).

---

# Part 168: Derived/Computed State Logic Must Be Mirrored Across EVERY Parallel Initialization Code Path for the Same Data Shape — And a Fix for "Fires Too Eagerly" Must Re-Scope the Triggering Condition, Never Delete the Underlying Behavior (MANDATORY — Tickets #3395, #3397, #3398)

> 🔴 **Tickets #3395 → #3397 → #3398 (three-ticket regression chain, same component, same file):** #3395 fixed "開催場所 dropdown always auto-selects 事業所" by DELETING the auto-select logic entirely from `startNew()`/`applyInjection()`, instead of conditioning it on whether `facilityName` was actually present. #3397 then had to fix the resulting regression — the dropdown NEVER auto-selected even when it correctly should — by reintroducing the logic gated on `facilityName`, i.e. the fix #3395 should have made in the first place. Independently, #3398 found the SAME underlying pattern a third time: `startEditFromView()` (initializes attendee rows when opening an EXISTING saved record for editing) never computed `affiliationDisabled` at all, even though the sibling initialization paths for a NEW record — `startNew()`, `applyInjection()`, and the user-driven `onAttendeeNameSelect()` — all correctly computed it from the same `careManagers` lookup. The ticket's own solution text names this explicitly: "Ticket #3397과 동일한 패턴의 버그" (same bug pattern as #3397) — logic present in the "new record" code paths but missing from the "edit existing record" path.

**Rule:** two related but distinct disciplines, both required when a component has multiple independent state-initialization code paths (`startNew()`, `applyInjection()`, `startEditFromView()`, `onXSelect()`, etc.) that construct the same data shape:
1. When fixing a bug where some derived value/behavior "fires too eagerly" or "fires unconditionally when it shouldn't," the fix must re-scope the CONDITION under which it fires — not delete the behavior outright. Deleting it produces an equal-and-opposite regression (never fires, even when it correctly should).
2. When a derived/computed field (a lookup-based flag like `affiliationDisabled`, a prefilled default, a disabled/hidden state) is added or fixed in one initialization path, grep every SIBLING initialization path in the same component that builds the same data shape and verify the identical computation is present there too — do not assume fixing the one path the bug report pointed at is sufficient.

```typescript
// ❌ WRONG (the #3395 mistake) — bug was "fires unconditionally," fix deletes
// the feature entirely instead of adding the missing condition
function startNew() {
  const { facilityName } = buildPrefill();
  // setHeldLocationSelect('事業所') deleted outright — now NEVER auto-selects
}

// ✅ CORRECT — re-scope the condition, don't remove the behavior
function startNew() {
  const { facilityName } = buildPrefill();
  if (facilityName) {
    setHeldLocationSelect('事業所');
  }
}

// ❌ WRONG (the #3398 mistake) — the SAME `affiliationDisabled` computation
// exists in startNew()/applyInjection()/onAttendeeNameSelect() but was never
// added to this sibling initialization path
function startEditFromView(viewDetail) {
  setAttendees(viewDetail.attendees.map(a => ({ name: a.name /* no affiliationDisabled */ })));
}

// ✅ CORRECT — mirror the identical lookup used by every other init path
function startEditFromView(viewDetail) {
  setAttendees(viewDetail.attendees.map(a => {
    const cm = careManagers.find(c => c.name === a.name);
    return { name: a.name, affiliationDisabled: !!cm?.facility_name };
  }));
}
```

**Rules:**
1. **A bug reported as "X happens when it shouldn't" is a missing/wrong CONDITION bug, not a "remove X" bug** — before deleting a block of logic to fix an over-eager trigger, check whether the correct fix is adding a guard condition instead; removing it entirely will almost always resurface as the opposite bug in the next ticket.
2. **Before finishing a fix that adds or corrects a derived-state computation in one initialization function, grep the same component file for every OTHER function that initializes the same state shape** (other "build attendee list" / "build prefill" / "on select" functions) and confirm each one performs the identical computation — copy-pasted-per-flow business logic is exactly what lets the same fix be "missing" from a third code path after already being fixed twice.
3. **When a component has parallel flows for "create new" vs "load existing for edit" vs "inject from template," treat any derived-field computation as a single piece of logic that must exist identically in ALL of them** — ideally factor it into one shared helper function called from each flow, rather than re-deriving it separately in each initializer where it can drift or go missing.
4. **Regression test coverage must include the SPECIFIC code path the bug occurred in** (e.g. `startEditFromView` for #3398) — a passing test for the "new record" flow does not verify the "edit existing record" flow computes the same derived value, as #3398 demonstrated.

---

# Part 169: Gated UI Fed by Multiple Independent Async Fetches Must Not Render Until ALL of Them Have Settled — A Fail-Open Default on One Fetch Races the Others and Flashes the Wrong Content (MANDATORY — Ticket #3524)

> 🔴 **Ticket #3524:** `AppShell` decided which billing banner to show from two independent, unrelated fetches (`/api/billing/free-period`, `/api/billing/write-access`), each with its own fail-open default state used before the fetch resolved. Whichever fetch resolved first rendered its banner immediately using the OTHER fetch's still-pending default — producing a banner that was wrong for the fraction of a second (sometimes longer, on slow networks) between the two fetches settling, and inconsistent behavior between a fast first load and a slow one.

**Rule:** when a piece of UI is gated by MORE than one independent async source, do not render ANY of the gated content — including a "safe-looking" fail-open default — until EVERY contributing fetch has settled. Track an explicit `loading`/`settled` flag per source (or a combined `allSettled` boolean) and render a neutral placeholder (or nothing) until all are true.

```typescript
// ❌ WRONG — each fetch has its own fail-open default; whichever settles first
// renders using the OTHER's still-pending default, racing the two banners
const [freePeriod, setFreePeriod] = useState({ active: true });   // fail-open default
const [writeAccess, setWriteAccess] = useState({ allowed: true }); // fail-open default
useEffect(() => { fetchFreePeriod().then(setFreePeriod); }, []);
useEffect(() => { fetchWriteAccess().then(setWriteAccess); }, []);
// renders immediately based on whichever state updated first

// ✅ CORRECT — gate rendering on ALL sources having settled
const [freePeriod, setFreePeriod] = useState(null);
const [writeAccess, setWriteAccess] = useState(null);
useEffect(() => { fetchFreePeriod().then(setFreePeriod); }, []);
useEffect(() => { fetchWriteAccess().then(setWriteAccess); }, []);
const settled = freePeriod !== null && writeAccess !== null;
if (!settled) return null; // or a neutral loading placeholder
// only now decide which banner to show, using both resolved values
```

**Rules:**
1. **A "fail-open" default value for a gating fetch is a race condition, not a graceful degradation, when a second independent fetch feeds the same UI decision** — it is guaranteed-wrong for the interval before that fetch resolves, and which banner the user sees becomes a function of network timing rather than actual state.
2. **Combine settlement state explicitly** (`a !== null && b !== null`, or a `Promise.allSettled([...])`) rather than trusting that both `useEffect`s "usually" resolve close together — slow/cached/erroring individual endpoints are exactly when the race is most visible.

---

# Part 170: An App-Wide Gate (Feature Flag, Subscription/Permission Check) Must Be Wired to EVERY Entry Point of the Guarded Action Class — Grep the Whole Codebase, Not Just the Components Named in the Ticket (MANDATORY — Ticket #3523)

> 🔴 **Ticket #3523 (2nd of 3 recurrences of the original gating ticket #3521):** the original ticket introduced a `useWriteBlocked()` hook to disable all write-action buttons when `write-access: false`, but only wired it into the components the ticket description happened to mention. `facilities/page.tsx`, `FavoritesList.tsx`, and four buttons inside `UserInfoCard.tsx` were missed entirely and stayed clickable — the exact same class of bug (an ungated write button) had to be re-reported and re-fixed twice more.

**Rule:** when a ticket introduces a cross-cutting gate meant to apply to "all write actions," "all buttons that submit," "all forms," etc., do not stop at wiring the hook/check into the components explicitly named in the ticket. Grep the entire codebase for every entry point of that action class — every `<button>`/`<Link>`/menu item that opens a create/edit/delete form or dialog, every direct call to a mutating API route — and confirm each one is gated, before considering the ticket complete. A partial rollout of a global gate does not fail loudly; it silently leaves specific buttons live, and each one surfaces as its own separate recurrence ticket.

**Rules:**
1. **Treat "gate all X" tickets as an exhaustive-audit task, not a component-by-component patch** — after wiring the primary components, run a repo-wide grep for the action's signature (the mutating endpoint path, a shared button label, an `onClick` calling a known mutation) to find every remaining unguarded call site.
2. **A gating ticket that recurs once is a signal the audit was incomplete, not that a new one-off bug appeared** — when investigating a "button X still works despite the block" report, immediately check whether it's the same missed-entry-point pattern as prior tickets on the same gate, and if so, re-run the full grep audit rather than patching just the reported button.

---

# Part 171: Never Derive "Today" in a Non-UTC-Timezone App via `new Date().toISOString().slice(0, 10)` — It Computes the UTC Calendar Date, Which Is Wrong for the Local-Timezone Window Around Midnight (MANDATORY — Ticket #3476)

> 🔴 **Ticket #3476:** `CareConferenceSection.tsx` defaulted a date field to "today" using `new Date().toISOString().slice(0, 10)`. `toISOString()` always returns UTC, so for a JST (UTC+9) app this default is one day behind for the entire 00:00–09:00 JST window — exactly the hours a conference held early in the morning would use the default. Fixing the reported instance was not enough: the AI grepped the rest of `src/` for the same `.toISOString().slice(0, 10)` pattern and found it independently reused in **6 separate files**, all with the same latent bug.

**Rule:** in any app targeting a non-UTC local timezone (this factory's apps are JST unless stated otherwise), never compute a date-only "today" value from `new Date().toISOString()`. Use a local-timezone-aware helper (e.g. an existing `todayJst()`-style utility, or `Intl.DateTimeFormat` with an explicit `timeZone`) everywhere a calendar-date default is needed.

```typescript
// ❌ WRONG — toISOString() is UTC; wrong date for the entire JST 00:00–09:00 window
const today = new Date().toISOString().slice(0, 10);

// ✅ CORRECT — compute the date in the app's actual local timezone
function todayJst(): string {
  return new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Tokyo' }).format(new Date());
}
const today = todayJst();
```

**Rules:**
1. **`toISOString()` (and any `Date` method whose name doesn't explicitly say "local") is UTC** — it must never be used to derive a calendar-date-only default in a JST-facing app; use a shared local-timezone date helper instead.
2. **When one instance of this pattern is fixed, grep the entire `src/` tree for the same `.toISOString().slice(0, 10)` (or equivalent UTC-date-extraction) signature before closing the ticket** — this bug is copy-paste-prone, and #3476 confirmed it had already spread to 6 files independently of the one reported.

---

# Part 172: A "Missing Required Info" Banner/Validation Must Only Check Fields That Are Actually Visible or Applicable in the Current UI State — Never Flag a Field the User Structurally Cannot Fill In (MANDATORY — Tickets #3502, #3505)

> 🔴 **Tickets #3502, #3505:** two separate "insurance info missing" / "required field missing" banners kept nagging users whose current state made the underlying field inapplicable or not even shown on screen — #3505 flagged `care_level === 'unknown'` users for a field their state structurally can't provide yet, and #3502 flagged a field that was itself hidden in the current UI branch. In both cases the user had no way to satisfy the banner, so it displayed permanently with no path to dismissal.

**Rule:** a "please complete X" banner/validation check must be scoped to exactly the same condition that determines whether the field is shown/editable. If a field is hidden, disabled, or structurally inapplicable for a given state (an enum value, a plan tier, a flow step not yet reached), the completeness check for that field must be skipped for that state — never flagged as missing.

```typescript
// ❌ WRONG — flags the field regardless of whether the user's state can supply it
const missingInsuranceInfo = !user.insurance_number;

// ✅ CORRECT — only applicable when care_level is actually known
const missingInsuranceInfo = user.care_level !== 'unknown' && !user.insurance_number;
```

**Rules:**
1. **Before adding a required-field check to a "missing info" banner, confirm the exact same condition that hides/disables the field in the form is mirrored in the check** — a check written independently of the field's visibility condition will drift out of sync the moment either one changes.
2. **A banner the user can never dismiss is itself a bug, regardless of whether the underlying data really is "missing"** — if a state exists where the field cannot be filled in, that state must be excluded from the check.

---

# Part 173: Jest Mock Pitfalls — `const` Arrow Functions Referenced Inside `jest.mock()` Factories Hit a TDZ Error, `mockReset()` Must Be Paired With a Reassigned Implementation, and Shared Top-Level Mocks Must Be Cleared Between `describe` Blocks (MANDATORY — Ticket #3522)

> 🔴 **Ticket #3522 (Auto-Bug against #3521's test suite, three distinct causes in one file):**
> 1. A `jest.mock('...', () => ({ fn: mockFn }))` factory referenced a `const mockFn = () => {...}` declared below it. `jest.mock()` calls are hoisted above all imports and top-level `const` declarations by Babel/Jest, so the factory ran before `mockFn` was initialized — a TDZ `ReferenceError`.
> 2. `requireSession.mockReset()` was called in `beforeEach` with no follow-up `.mockResolvedValue(...)` — `mockReset()` clears BOTH the recorded calls AND the implementation, so the mock started returning `undefined`, which the route handler didn't expect, throwing a TypeError that got swallowed into a generic 500.
> 3. A shared top-level mock (`replaceMock`) was never cleared between `describe` blocks (no `clearMocks`/`resetMocks` in the Jest config, no explicit `mockClear()`), so call-count assertions in a later `describe` were polluted by calls made in an earlier one.

**Rule:** three independent, easy-to-miss Jest mocking pitfalls, all present in this one file:

```typescript
// ❌ WRONG — jest.mock() is hoisted above this const, causing a TDZ ReferenceError
const mockGetSession = () => ({ user: { id: 1 } });
jest.mock('@/lib/auth', () => ({ getSession: mockGetSession }));

// ✅ CORRECT — use a function declaration, which IS hoisted, or define the fn
// inline inside the factory itself
jest.mock('@/lib/auth', () => ({ getSession: () => ({ user: { id: 1 } }) }));
function mockGetSession() { return { user: { id: 1 } }; } // also safe if referenced

// ❌ WRONG — mockReset() clears the implementation too; next call returns undefined
beforeEach(() => { requireSession.mockReset(); });

// ✅ CORRECT — reassign a default implementation immediately after reset
beforeEach(() => {
  requireSession.mockReset();
  requireSession.mockResolvedValue({ user: { id: 1 } });
});

// ❌ WRONG — a shared top-level mock's call history leaks into the next describe block
const replaceMock = jest.fn();
describe('A', () => { it('...', () => { replaceMock(); /* asserts call count */ }); });
describe('B', () => { it('...', () => { /* replaceMock still has A's calls recorded */ }); });

// ✅ CORRECT — clear it explicitly, or set clearMocks: true in jest.config
beforeEach(() => { replaceMock.mockClear(); });
```

**Rules:**
1. **Never reference a `const`-declared value from inside a `jest.mock()` factory** — `jest.mock()` calls are hoisted above the entire module body, so any `const`/`let` it references will still be in its temporal dead zone. Define the value inline in the factory, or use a `function` declaration (which IS hoisted with its value).
2. **`mockReset()` clears the implementation, not just call history** — any `beforeEach(() => fn.mockReset())` must be immediately followed by re-establishing a default `mockResolvedValue`/`mockImplementation`, or the mock silently starts returning `undefined` to every caller.
3. **A mock declared at module top-level and used across multiple `describe` blocks must be cleared between tests** (`mockClear()` in a shared `beforeEach`, or `clearMocks: true` in the Jest config) — otherwise call-count/call-argument assertions in a later block are polluted by calls made in an earlier one.

---

# Part 174: When Removing or Renaming a UI Element (Button, `data-testid`, Route), Grep the ENTIRE Test Suite for References to the Old Identifier — Not Just the Test File Co-Located With the Changed Component (MANDATORY — Tickets #3506, #3504)

> 🔴 **Tickets #3504 → #3506:** #3504 unified `OnboardingFlow`'s completion-slide button into a single element with an `onDone` callback prop, replacing the old separate button/testid it superseded. The source change was correct, but the OLD test kept clicking the removed button and asserting its old behavior — the Auto-Bug (#3506) that followed was a pure stale-test fix: replace the assertions on the removed element with an explicit assertion that it's GONE, plus new assertions for the unified element's actual contract.

**Rule:** removing or renaming a `data-testid`, button, or route is not complete until every test file referencing the OLD identifier — not only the test co-located with the component being changed — has been found and updated. Do not just delete the now-invalid assertion; replace it with an explicit absence assertion (`expect(screen.queryByTestId('old-id')).not.toBeInTheDocument()`) so that if the element regresses back in later, CI catches it instead of silently passing because the old assertion was simply removed.

```typescript
// ❌ WRONG — old assertion just deleted; a future regression that reintroduces
// the removed button would pass silently, since nothing asserts its absence
// (assertion for 'old-confirm-button' removed, nothing added in its place)

// ✅ CORRECT — explicitly assert the removed element is gone, in addition to
// asserting the new unified element's behavior
expect(screen.queryByTestId('old-confirm-button')).not.toBeInTheDocument();
fireEvent.click(screen.getByTestId('onboarding-done-button'));
expect(mockOnDone).toHaveBeenCalled();
```

**Rules:**
1. **Grep the whole test suite for the exact old `data-testid`/label string before considering a UI-element removal/unification complete** — a stale test in an unrelated-looking file is a guaranteed Auto-Bug on the next pipeline run.
2. **When a ticket removes a UI element, its test update must add an explicit "not in the document" assertion for that element**, not merely delete the assertions that referenced it — an absence assertion is the only thing that will catch the element silently coming back in a later regression.

---

# Part 175: A Multi-Step Form's "Next" Handler Must Validate EVERY Field the Database Requires (NOT NULL Columns), Not Just the Fields the Ticket Happened to Mention (MANDATORY — Ticket #3501)

> 🔴 **Ticket #3501:** a multi-step registration form's `goNext()` validated the address fields before allowing progression to the next step, but `last_name`/`first_name` — both `NOT NULL` columns in the target table — had no client-side validation at all, letting a user advance (and eventually submit) with those fields empty.

**Rule:** when writing or reviewing a multi-step form's per-step validation, cross-check the fields being validated against the actual DB schema's `NOT NULL` constraints for the table that step's data will be written to. Client-side step validation is not just UX polish — it is the only thing standing between an incomplete step and a submission that will violate a DB constraint (or, worse, succeed by silently coercing the missing value).

**Rules:**
1. **Before finishing a step-transition validator, list every `NOT NULL` column the step's fields map to and confirm each has a corresponding client-side check** — do not validate only the fields explicitly called out in the ticket description.
2. **A multi-step form is a single logical entity for validation purposes even though its fields are split across steps** — a field required by the DB but not present on the step that should collect it is itself a bug, separate from missing validation.

---

# Part 176: A Modal/Dialog Whose Content Height Changes Based on User Selection Must Set an Explicit `min-height` — Otherwise the Dialog Visibly Jumps/Reflows Every Time the Selection Changes (MANDATORY — Ticket #3471)

> 🔴 **Ticket #3471:** a modal's body height changed depending on which option the user had selected inside it (different options rendered different amounts of content), and with no `min-height` set on the modal body, every selection change caused the whole dialog to visibly resize and reflow — jarring, and on some viewports shifted the modal's action buttons out from under the user's cursor.

**Rule:** any modal/dialog whose body content varies in height based on in-modal user interaction (tab switches, option selection, expand/collapse) must set an explicit `min-height` on the content container sized to the tallest variant, so switching between variants never causes the dialog itself to resize.

```css
/* ✅ CORRECT — reserve space for the tallest variant so switching options
   never resizes the dialog around the user */
.modalBody {
  min-height: 320px; /* sized to the tallest option's rendered content */
}
```

**Rules:**
1. **Any conditionally-rendered content inside a fixed-position overlay (modal, popover, drawer) that can change size based on user interaction needs a `min-height` reservation** — without it, every interaction inside the overlay causes a visible layout jump.
2. **Size the reservation to the tallest realistic variant**, not the initially-rendered one — under-sizing still leaves a jump for the remaining, taller variants.

---

# Part 177: A Route That Performs an Unconditional Redirect Silently Drops Any Query String Other Code Navigates to It With — Trace the Full Navigation Chain, Not Just the Immediate `router.push` Target (MANDATORY — Tickets #3500, #3503)

> 🔴 **Tickets #3500 → #3503:** `OnboardingFlow.tsx` pushed to `/elderly?new=1` to open a "new elderly record" modal on arrival. But the `/elderly` page itself performed an unconditional `redirect('/')` (a leftover guard from before the route supported being landed on directly), which fired before the query param could be read — the modal opened for a single frame and then vanished as the redirect discarded the `?new=1` and everything with it. #3500 first tried changing the push target to `/?new=1`; #3503 was the corrected follow-up once it became clear the same unconditional-redirect problem existed at that destination too.

**Rule:** before adding a `router.push`/`router.replace`/`redirect(...)` call that carries query-string state to a target route, open that target route's own code and trace what it does on load — specifically, whether it performs its own unconditional redirect elsewhere. An unconditional `redirect()` at the destination silently discards any query string, and the failure mode (a modal or state that "flashes and disappears") gives no error to debug from.

**Rules:**
1. **A query-string-carrying navigation is only correct if the FULL chain of redirects the target route can trigger preserves or is compatible with that query string** — check the destination's own redirect logic, not just that the destination file exists and reads the expected search param somewhere in its body.
2. **When a page-level redirect is truly meant to be unconditional for direct/bare visits, it must special-case the query params other code depends on** (e.g. skip the redirect, or forward the query string along) rather than assuming nothing ever navigates there with state attached.

---

# Part 178: Adding a Column to a Table That Has a Hardcoded/Computed Minimum-Width Layout Constant Must Update That Constant (and Its Tests) in the SAME Ticket — a New Column Is Not Just New Markup (MANDATORY — Ticket #3541)

> 🔴 **Ticket #3541:** Ticket #3540 added a new "이용자 수" (usage count) column to the member list table and split the care-plan document popover/Drawer into two rows by `plan_kind`. It shipped without updating the table's `BASE_MIN_WIDTH` constant (a hardcoded pixel floor used to decide when the table switches to its horizontal-scroll/responsive layout), which had been sized for the OLD column count. The mismatch didn't throw an error — it silently produced an under-sized layout at the responsive breakpoint boundary. The unit-test baseline caught it only indirectly: two NEW test suites (`members-page.test.tsx`, `members-usage.test.ts`) failed as collateral because they asserted against the stale layout/label, and the [Auto-Bug] fix (#3541) had to raise `BASE_MIN_WIDTH` from 970 to 1050, rewrite the merged "케어플랜" popover assertions into the split "주거서비스계획표1"/"주거서비스계획표2" two-row assertions, and add the missing usage-count column tests — all work that belonged in the original feature ticket.

**Rule:** when a ticket adds (or removes) a column in a table/grid component, treat the column-count-dependent layout constant as part of the same change, not a follow-up. Search the table's own file for any hardcoded or computed minimum-width / breakpoint constant (`BASE_MIN_WIDTH`, `MIN_TABLE_WIDTH`, a sum-of-column-widths literal, etc.) before considering the column addition done, and update both the constant and the tests that assert against it in the same commit.

**Rules:**
1. **A new column changes the table's minimum content width — any constant that was sized for the old column count is now wrong, even though nothing about it "looks related" to the new column you just added.** Grep the component file for width/breakpoint constants before finishing a column-count change, don't wait for a unit-test baseline regression to surface it.
2. **When a ticket also restructures how content is grouped or labeled inside a cell/popover (e.g. splitting one merged label into two rows), the OLD label/testid must be removed from every test that still asserts it, in the same ticket** — a stale assertion against a label that no longer exists is a guaranteed baseline regression, not an edge case.
3. **If the ticket workspace has no `node_modules` installed, a full `tsc --noEmit` / type-check cannot be run to catch this class of drift** — state that limitation honestly in the work summary rather than claiming full verification, and rely on grepping the actual layout constant plus the affected tests instead.

---

# Part 179: A New, Broader Detection/Validation Check Must Be Guarded Against Double-Firing With an Existing Narrower Check That Covers an Overlapping Condition — Don't Just Add the New Check Alongside the Old One (MANDATORY — Ticket #3532)

> 🔴 **Ticket #3532:** A structured-data diagnosis tool had two independent checks in `checks.ts`: `aeoStructureChecks` (narrow — fires `faq-schema-missing` when FAQPage schema specifically is absent) and a newer `directAnswerChecks` (broad — fires `direct-answer-schema-missing` when NO direct-answer-capable schema at all is present, covering FAQPage/QAPage/HowTo). Neither check was aware of the other. For a page with no structured data of any kind, BOTH fired for the exact same underlying condition ("this page has no FAQ-style schema"), producing two redundant issues (one 경고, one 권고) in the same diagnosis report for the same URL. The fix added a shared `hasDirectAnswerSchema()` helper and made the narrower check skip firing when the broader check already covers "no direct-answer schema at all," while still firing standalone when FAQ specifically is missing but another schema type (e.g. HowTo) IS present.

**Rule:** before adding a new check/rule to an existing list of independent detection or validation checks (linters, diagnosis rules, form validators, structured-data checks, etc.), read the existing checks for ones that test an overlapping or subsuming condition. If the new check's failure condition is a superset (or subset) of an existing check's condition, guard one against the other with a shared predicate — do not let both fire independently for the same root cause.

**Rules:**
1. **"Broader" and "narrower" checks for a related condition must be reconciled with a shared helper function, not left to evaluate independently** — independent evaluation is exactly what produces duplicate/redundant findings for a single underlying problem.
2. **The guard must preserve the narrower check's standalone value** — it should still fire when its specific condition is true and the broader check's condition is NOT (e.g. FAQ specifically missing while some other schema type is present); only suppress it when the broader check already fully explains the same failure.
3. **Write regression tests for all three states**: (a) neither condition present — only the broad check fires, (b) the narrow condition specifically resolved but the broad one still applies — appropriate check(s) fire without duplication, (c) an adjacent condition satisfied that resolves the broad check but not the narrow one — only the narrow check fires.

---

# Part 180: A Shared Design-Token CUSTOM PROPERTY Is Not Enough — Sibling Sections With the Same Structural UI Role (e.g. Label/Value Display Rows) Must Reference the SAME Token, Not Merely Some Valid Token (MANDATORY — Ticket #3531)

> 🔴 **Ticket #3531:** The "어세스먼트" (Assessment) section's view-mode label/value styling used `var(--text-sm)` for labels and `var(--text-md)` for values in `AssessmentSection.module.css`, while the established convention from the "이용자 정보"/"담당자회의" sections (`ElderlyDetailShared.module.css`'s shared `.infoRow dt`) used `var(--text-lg)` for labels. Every value involved was a valid design token — none were hardcoded literals — but the TOKENS CHOSEN differed across sibling sections of the same screen that are supposed to look consistent, producing visibly mismatched font sizes between sections a user scrolls through together. The fix aligned all three: `.infoRow dt` `var(--text-lg)` → `var(--text-base)`, `.detailInlineLabel` `var(--text-sm)` → `var(--text-base)`, `.detailInlineValue` `var(--text-md)` → `var(--text-xl)`.

**Rule:** when styling a UI element that plays the same structural role as an element that already exists elsewhere in the same screen/feature (e.g. another section's label/value display row, another tab's summary row), do not just use "a" design token for that property — use the SAME token value the existing sibling section already uses for that role. Using a different-but-still-valid token is itself the bug; this is distinct from (and in addition to) Part 165's rule against hardcoding literals instead of tokens.

**Rules:**
1. **Before choosing a font-size/spacing/color token for a new or modified element, find the sibling element elsewhere in the codebase that plays the same structural role** (same kind of label, same kind of value display, same kind of row) and match its token exactly, rather than picking any token that "looks about right" for the current component in isolation.
2. **This applies across component/module boundaries, not just within a single CSS file** — `AssessmentSection.module.css` and `ElderlyDetailShared.module.css` are separate files styling functionally equivalent label/value rows; the convention must still match across that boundary.
3. **When a ticket's description explicitly names the target files and exact token values to change** (as #3531's did), apply them exactly as specified rather than re-deriving values independently — the ticket description in this case already reflected the correct cross-section audit.

---

# Part 181: A Link/Button/CTA Pointing to a Role-Gated Route Must Independently Check the Same Role Requirement — Never Rely on the Destination Route's Server-Side Redirect (MANDATORY — Tickets #3846, #3797)

> 🔴 **Recurring Bug, 2nd occurrence:** Ticket #3797 fixed `SectionTabs.tsx` so a nav tab pointing to `/crm/templates` (which requires `crm.manage`) was hidden from Viewer-role users, using `requiredRolesForPath('/crm/templates')`. Ticket #3846 (a `[Browser Test]` reproduction 2 tickets later) found the exact same underlying defect one screen over: `CrmTodayClient.tsx` renders two empty-state CTA buttons ("템플릿 만들러 가기" / "확정하러 가기") that also link to `/crm/templates`, but neither checked the role — the button rendered fully styled and clickable for a Viewer, and clicking it silently redirected to the dashboard with no error, toast, or explanation, because the ONLY guard was the destination page's own server-side redirect.

**Rule:** a server-side route guard (a layout/page redirecting unauthorized roles away) is necessary but never sufficient by itself — it protects the destination from being *reached*, but does nothing for the UX of the *link that pointed there*. Every UI entry point that navigates to a role-gated route (nav tabs, sidebar links, empty-state CTAs, breadcrumbs, "go to X" buttons anywhere in the app) must independently evaluate the same role requirement the destination enforces, and either hide itself or show an explicit permission message — never leave a live-looking button whose only outcome is an unexplained bounce.

1. **Reuse the same role-resolution helper the destination route's guard uses** (e.g. `requiredRolesForPath(path)` + `normalizeRole(role)`), not a hand-rolled or duplicated check — a second, drifted copy of the role list is how these silently diverge over time.
2. **Treat this as an exhaustive-audit task once one entry point is found broken**, the same way Part 170 requires for cross-cutting gates: `grep` the whole repo for every `href`/`actionHref`/`router.push` targeting the gated route's path, not just the component named in the bug report. #3846 itself found the defect in TWO call sites inside `CrmTodayClient.tsx` (the 0-templates empty state AND the 0-confirmed empty state), both sharing the same unguarded pattern.
3. **A route-guard ticket that recurs on a sibling UI element (nav tab fixed, then a CTA button breaks the same way) is a signal the original audit only covered one entry-point *class*** (nav items) and missed others (empty-state actions, inline links) — re-run the grep across ALL entry-point classes, not just the one the new ticket names.

---

# Part 182: Alphanumeric Business/Item Codes Combining a Prefix and a Number Must NEVER Be Sorted With a Plain String `ORDER BY`/`.sort()` — Sort by the Extracted Numeric Part (MANDATORY — Ticket #3821)

> 🔴 **Ticket #3821:** A CRM template list stored a human-facing sequence code (`A1`, `A3`, `A7`, `A14`, `A21`, `A30`, …) in a `VARCHAR(64) code` column and sorted with `ORDER BY track ASC, code ASC`. Lexicographic string comparison put `A14` before `A3` and `A21` before `A3` and `A7` (`'1' < '3' < '7'` as characters, ignoring magnitude), so the on-screen order was `A1, A14, A21, A3, A30, A7` instead of the intended send-sequence order `A1, A3, A7, A14, A21, A30`. Because the codes encode a real send-day sequence (day 1 → day 3 → day 7 → day 14 → …), the broken sort made it impossible for an operator to read "what goes out next" off the list — and a track with only 4 rows (`D2, D7, D14, D30`) still broke, showing the two-digit code (`D14`) sorting ahead of the single-digit ones.

**Rule:** any code column that is a fixed prefix + a variable-length number (item codes, coupon codes, ticket/step codes, invoice sequence numbers stored as text) must be sorted by the numeric part **as a number**, never by the raw string — string order and numeric order only coincide when every number in the set happens to have the same digit count, which a growing dataset will eventually violate.

```sql
-- ❌ WRONG — lexicographic: 'A14' < 'A3' because '1' < '3'
ORDER BY track ASC, code ASC

-- ✅ CORRECT — extract and cast the numeric part, keep code ASC only as the tiebreak
ORDER BY track ASC, CAST(REGEXP_SUBSTR(code, '[0-9]+') AS UNSIGNED) ASC, code ASC
```

1. **Decide explicitly what happens to codes with NO numeric part** (e.g. a bare `E` track code) — `REGEXP_SUBSTR` returning an empty string casts to `0`, which sorts such codes FIRST. Verify whether that's the intended position; if not, push them to the end with `COALESCE`/`NULLIF` (`ORDER BY ... CASE WHEN code REGEXP '[0-9]' THEN 0 ELSE 1 END, ...`) instead. State which behavior was chosen and why.
2. **Keep the original string column as the final tiebreak**, not the only sort key — it still needs to resolve ties between equal numeric values or fully-numberless codes deterministically.
3. **The same pattern applies client-side** to any `.sort()` over a list of these codes in TypeScript/JS — extract the number with a regex and compare numerically, don't rely on `Array.prototype.sort()`'s default string comparison.
4. **A missing visible identifier column is a separate but related defect worth checking for at the same time**: if operators are given external instructions by this same code (a wiki/runbook saying "send B1, then C7, then D2"), verify the list UI actually displays the code column — Ticket #3821 also found the `code` column entirely absent from the table, forcing operators to guess the code from the template name.

---

# Part 183: Never Trust a Timestamp Range Helper's Name (`...RangeUtc`) Without Verifying What Timezone the Underlying Column ACTUALLY Stores — Different Tables Can Silently Disagree Even When Written By the Same App (MANDATORY — Ticket #3828)

> 🔴 **Ticket #3828:** A CRM usage dashboard counted four metrics using one shared helper, `crmUsageDayRangeUtc()`/`crmUsageMonthRangeUtc()`, which computed a UTC day/month window and compared it against each table's timestamp column. This was correct for `crm_send_log.sent_at`, because the app writes it explicitly with `new Date().toISOString().slice(0,19)` — a real UTC wall-clock value. It was WRONG for `audit_log.created_at`: that column has no app-supplied value and instead falls back to the schema's `DEFAULT CURRENT_TIMESTAMP`, which MySQL evaluates using the **session/global `time_zone` setting** — `Asia/Tokyo` on this server. So `audit_log.created_at` silently holds JST wall-clock values while the helper's own name promised UTC, producing a 9-hour-wide blind window: anything sent JST 15:00–23:59 fell OUTSIDE the "today" range, and the previous day's 15:00–23:59 fell INSIDE it.

**Rule:** a helper's name is a claim, not a guarantee — before reusing an existing date-range helper against a NEW table/column, verify empirically what timezone that specific column's values are actually written in. Two columns in the same database, even ones the same application writes to, can differ:
1. **A column the application computes and inserts explicitly** (e.g. `new Date().toISOString()`) is UTC only if the code actually does that — check the write path, don't assume.
2. **A column relying on a DDL default** (`DEFAULT CURRENT_TIMESTAMP`, no explicit value in the `INSERT`) is stored in whatever `@@session.time_zone`/`@@global.time_zone` the MySQL server is configured with — run `SELECT @@global.time_zone, @@session.time_zone` and cross-check a real row's value against the wall-clock time it was actually written, don't infer it from a sibling column's behavior or from a helper function's name.
3. **When two columns disagree, do not force one comparison strategy on both** — add a second, explicitly-named helper for the differing timezone (e.g. `crmUsageDayRangeJst()`) rather than converting the well-behaved column's semantics or renaming the correct helper, and route each query to the helper matching its own column's actual storage. Converting storage to be consistent (e.g. migrating existing JST rows to UTC) is a much larger, separate change — don't fold it into a bug fix that only needs the read-side comparison corrected.
4. **Write boundary tests at the exact suspected offset window** (here: local midnight, 1 second before the offset boundary, exactly at the offset boundary, end of day) using the RAW stored value a real row had, not a synthetic value that assumes the fix is already correct.

---

# Part 184: A Shared Notice/Banner Component Used for BOTH Success and Failure Must Visually Distinguish the Outcome AND Must Be Cleared When a Different, Unrelated Action Starts (MANDATORY — Ticket #3839)

> 🔴 **Ticket #3839:** A CRM screen's `notice-banner` was a single CSS class used for every outcome — a blocked "확정으로 전환" (confirm) action rendered its exact, correct failure reasons (`발송조건의 대상이 비어 있습니다` etc.) inside a banner styled with a light-green background and dark-green text (`rgb(230,249,237)` / `rgb(26,92,42)`) — the success color — with only the bullet dots red. Worse, the banner had no lifecycle tied to the action it described: after the failed confirm attempt, the operator performed a DIFFERENT, successful action (archiving another template), and the stale failure banner from the earlier blocked action was still on screen, now appearing to describe the just-completed success. The banner also had neither `role="alert"` nor `aria-live`, so a screen-reader user got no signal at all.

**Rule:** whenever one shared banner/toast/notice component is used to report outcomes of more than one action type or more than one action attempt, both of these must hold:
1. **Success and failure must be visually distinguishable outcomes, not the same styling with a minor accent difference.** Give the component explicit variants (e.g. `success`/`warning`/`error`) selected by the caller based on the actual result, not a single class reused regardless of outcome. A failure rendered in the success color actively misleads the operator into believing a blocked action went through.
2. **Starting a new, different action must clear or replace any banner left over from a PRIOR action**, once that prior action is no longer the relevant context — a banner is tied to the action it reports on, and must not persist to be misread as a verdict on whatever the user does next. Do not scope this only to the same action being retried; a banner announcing action A's failure must not survive into the user having since performed unrelated action B.
3. **Successful state-changing actions should also produce a one-line result notice**, not silence — if failure is the only outcome that ever produces visible feedback, a stale failure banner becomes the ONLY message on screen even after a successful action, compounding problem #2.
4. **Accessibility must match severity**: failure/blocking banners need `role="alert"` (assertive, interrupts); success/informational banners are adequately served by `aria-live="polite"`. Do not use one aria strategy for both.
5. **Do not widen the fix beyond the reported component's outcome-signaling mechanics** — Ticket #3839 explicitly preserved the exact wording of the failure reasons (they were already correct and specific) and did not touch this same CSS class's usage in unrelated, already-correct success banners elsewhere in the app. Fix the color/lifetime/accessibility mechanism, not the copy, and don't let a variant system's introduction accidentally reskin screens that had no reported bug.

---

# Part 185: A Browser Translation Extension Can Crash React's removeChild — Guard the DOM, Do Not Disable Translation (MANDATORY — Ticket #3894)

> 🔴 **Ticket #3894:** With Chrome's page-translate feature ON, opening a document form crashed the entire screen to the top-level error boundary ("重大なエラーが発生しました") with `Failed to execute 'removeChild' on 'Node': The node to be removed is not a child of this node.` Reproduction required THREE conditions together (translation ON, a write-lock banner visible, navigating into the form via a specific modal link) and vanished if any one was removed — which is why it had been misfiled for a long time as an unreproducible "occasional error." Root cause, confirmed with a jsdom harness: Chrome's translator does not edit text nodes in place — it `parentNode.replaceChild()`s each text node with a `<font>`-wrapped replacement. When React later tries to remove ITS OWN text node (because a conditional child like `{show && 'some string'}` or `{show && 3}` unmounts), that node's parent is no longer what React's internal fiber tree expects, and the native `removeChild` throws `NotFoundError`. Measured precisely: this only happens when React is removing a **bare string or number** conditional child — `{cond && '문자열'}`, `{cond && 3}`, and the same inside a `Fragment`, all crashed; `{cond && <span>문자열</span>}`, `{cond ? 'a' : 'b'}`, list-item removal, and key-based remounts were all safe. The exact JSX file responsible could not be pinned down (a repo-wide search for the `{cond && 'literal string'}` pattern found zero matches, and a one-shot mutation cannot reproduce the translator's continuous re-wrapping) — so the fix cannot be "patch this one component."

**Rule:**
1. **Never fix this by disabling translation** (`<html translate="no">`, page- or section-level `notranslate`) — for a non-native-language app with staff who rely on browser translation to read the UI, this removes their ability to use the app at all; it treats the symptom by taking away the workaround for the underlying problem.
2. **Do not "fix" it in an error boundary** (swallow, auto-retry) — the render has already crashed by the time a boundary catches it; the screen has already gone blank once.
3. If the concrete offending JSX cannot be found (bare string/number conditional children are easy to introduce anywhere and hard to grep for exhaustively across a large app), the correct fix is a narrow, well-scoped runtime guard on `Node.prototype.removeChild` (and `insertBefore`, which has the same class of failure) installed once at the app's root client boundary (module body, not inside `useEffect`, so it's active before the first commit/hydration). The **only** condition the guard may special-case is "the node being removed/referenced is no longer actually a child of `this`" — in that case, treat the removal as already-satisfied (no-op) rather than throwing. Any other `NotFoundError`, or any error on a node that IS a genuine child, must still throw exactly as before.
4. Provide an explicit, one-line rollback path (uninstall function or a single guarded `if` block at the install site) and document the blast radius in the work summary — this patches a global `Node.prototype` method, so every other DOM consumer in the page is affected by the same narrowed condition, not just React.
5. Do not use this guard as a template for silencing other `NotFoundError`s or other DOM exceptions "just in case" — scope it to exactly the one condition above.

---

# Part 186: External `fetch()` Calls Need an AbortSignal Timeout AND a Separate Cumulative Budget When Called in a Loop (MANDATORY — Ticket #3860)

> 🔴 **Ticket #3860:** A server-side route made outbound `fetch()` calls to a third-party API with no `AbortSignal`/timeout at all, so each call could hang up to the runtime's own default header timeout (tens of seconds to several minutes depending on the runtime). The same call was also invoked **sequentially inside a loop** processing hundreds of records (delete-then-recreate, up to roughly a thousand calls total), so a single slow upstream response multiplied into an effectively unbounded request-handler hang — the request never resolved and never errored cleanly, it just sat there.

**Rule:**
1. Every server-side `fetch()` to an external/third-party host must pass `signal: AbortSignal.timeout(N_MS)` (or an equivalent `AbortController` + `setTimeout`) — never rely on the runtime's own default socket/header timeout as the only bound.
2. If a call can be retried, **create a fresh `AbortController`/`AbortSignal.timeout()` for each attempt** — reusing a signal from a previous attempt means a retry inherits an already-aborted signal and fails immediately without ever reaching the network.
3. Map the abort case to a distinct, typed error (e.g. a 504-class "upstream timeout") rather than letting a generic `TypeError`/`AbortError` propagate — callers need to distinguish "upstream refused/errored" from "upstream never answered in time."
4. **A per-call timeout alone does not bound a loop that calls this function many times.** If a code path calls the same external endpoint N times sequentially (batch delete/recreate, batch sync, etc.), add a SEPARATE cumulative time budget for the whole loop (check elapsed time each iteration, or use `Promise.race` against an overall deadline) — otherwise `N × per-call-timeout` can still make the request handler hang far longer than any single caller expects.
5. Prefer a single choke-point request function that every call site in the same module routes through, so the timeout/retry/typed-error behavior isn't duplicated (and doesn't drift) across call sites.

---

# Part 187: A Boolean/Gating State Set by Only One Branch of a Condition Gets Stuck Until Full Page Reload (MANDATORY — Ticket #3875)

> 🔴 **Ticket #3875:** A piece of UI state was updated by `if (condition) setState(true)` with **no accompanying `else setState(false)`** anywhere on the same code path. Once the condition became true, the state flipped to `true` and stayed there — even after the underlying condition that triggered it became false again — because nothing in the app ever set it back. The only way the affected UI recovered was a full page reload, which reset the state to its `useState` default. This exact shape occurred more than once in the same change set, in different components, all missing the same "reverse" branch.

**Rule:**
1. Any state setter that gates visible behavior (a lock, a banner, a disabled flag, a "pending" indicator) based on a boolean/derived condition **must set both outcomes** — the `true` branch and the `false`/reset branch — on every code path that re-evaluates the condition. A one-directional `if (x) setX(true)` with no matching `else`/reset is a bug shape, not a style choice, unless the state is provably one-shot and never needs to reverse.
2. When reviewing or writing an effect/handler that calls a boolean setter, explicitly check: "what sets this back to its OTHER value, and under what condition?" If the answer is "nothing, only a full reload," that is the bug.
3. This shape is easy to miss in code review because each individual `if` block reads correctly in isolation — the omission is only visible when tracing the state's full lifecycle across ALL the places that touch it, not just the one that was being edited.
4. Prefer deriving such gating flags directly from source data on every render (or reducing to a single `useEffect` that recomputes both outcomes from the same inputs) over scattered imperative `setState(true)` calls in multiple handlers, since the latter makes it easy to add a "set true" call without a matching "set false" elsewhere.

---

# Part 188: A CSS Modules `:global()` Override Cannot Match Another Component's Dynamically-Constructed Class Name (MANDATORY — Ticket #3868)

> 🔴 **Ticket #3868:** A CSS rule used `:global(.some-class-name)` intending to override styling on a shared `Button` component when it appeared in a specific context. It silently never matched. The `Button` component builds its variant class dynamically, e.g. `styles[\`variant-${variant}\`]`, which CSS Modules compiles to a single opaque, hashed, combined token such as `Button-module__Q0e3aa__variant-text` — there is no separate, un-hashed `variant-text` class present in the DOM to target. A `:global()` selector written against the human-readable source name can never match the compiled token it turns into.

**Rule:**
1. Before writing a `:global(.className)` override targeting another CSS-Modules component's dynamically-built class (`styles[\`prefix-${var}\`]`, `styles[cond ? 'a' : 'b']`, etc.), inspect the ACTUAL rendered class name in the DOM (devtools, or the component's compiled output) — the source-level class name and the runtime DOM class name are different strings once CSS Modules hashes them.
2. If the target component's class is dynamically constructed, `:global()` from an unrelated stylesheet cannot reliably override it. Prefer one of: (a) the target component itself exposing a variant/prop specifically for this context, (b) composing the override via the target component's own CSS Modules file (so the hashing is consistent), or (c) a wrapper element with a stable, non-hashed class that scopes a plain (non-`:global`) selector using CSS specificity/cascade order instead of reaching across module boundaries.
3. Do not assume a `:global()` selector "should" work just because the source class name looks like a plain string in the JSX/CSS you're reading — CSS Modules' hashing happens at build time and is invisible in source.

---

# Part 189: Reading a DATETIME Value for Display Must Go Through a Canonical Stringifier, Never Bare `String(dateValue)` — and a Write Path Choosing `NOW()` vs. `new Date().toISOString()` Is a Timezone Decision (MANDATORY — Tickets #3912, #3913)

> 🔴 **Tickets #3912, #3913:** Building on the "a helper's name is a claim, not a guarantee" lesson in Part 183 (Ticket #3828), this pair surfaced two further concrete failure shapes from the same underlying MySQL `DATETIME`-as-local-`Date`-object behavior. (1) One code path read a `Date` value with the bare `String(value)` coercion, producing `"Mon Aug 10 2026 12:06:59 GMT+0900 (...)"` — a downstream regex expecting `YYYY-MM-DD HH:MM:SS` could not parse this, silently yielding `NaN`/`null` and a wrong user-facing rejection reason, with no thrown error to reveal the mismatch. (2) A SEPARATE code path wrote one table's timestamp via `NOW()` (landing in the DB session's configured timezone) while another table's timestamp for what a human considered "the same event" was written via `new Date().toISOString()` (landing in UTC) — the two ended up 9 hours apart, and two screens sharing the same formatter displayed different times for the same logical send.

**Rule:**
1. **Never call bare `String(dateValue)`** on a value read from a DB driver's `Date` object when a specific wall-clock string format is needed downstream (regex-matched, compared, or displayed) — a `Date`'s default `String()` conversion is a verbose, locale-formatted string, not a stable machine-parseable format. Route the read through the column's canonical stringification helper (see Part 183) instead.
2. **Choosing how to write a new timestamp column (`NOW()` vs. `new Date().toISOString()` vs. an explicit conversion) IS a timezone decision, not an arbitrary style choice** — before adding a new INSERT that writes "the same kind of event" as an existing column elsewhere in the schema, check what convention that existing column uses and match it, rather than picking whichever syntax is closest at hand in that file.
3. When two screens render values from different columns through the SAME formatter and a user reports "these should be the same time but aren't," suspect a write-path timezone mismatch between the columns before suspecting the formatter.

---

# Part 190: An Async External API's "Accepted/Queued" Response Is Not "Sent" — Confirm the Terminal Status Before Declaring Success or Freeing a Resource (MANDATORY — Tickets #3911, #3895)

> 🔴 **Ticket #3911:** A batch-send integration treated a `200 OK` from the external provider's "dispatch" endpoint as proof the send succeeded — but that endpoint only means "queued," and the provider's actual delivery queue can still fail the send afterward with no separate notification for a batch/broadcast-style send (per-recipient webhook events never fire when the whole batch fails). In production, roughly half of a rapid run of sends silently failed while the UI showed "발송 완료"(sent) for all of them, and the failure was recorded in a way that made the record indistinguishable from "already successfully sent" — blocking any legitimate retry. > 🔴 **Ticket #3895 (related, same system):** a cleanup step reclaimed a scarce, capacity-limited external resource (a "segment"/audience slot) immediately after the dispatch call returned 200 — before confirming the send actually went through — and that reclaim itself needed a slot from the SAME limited pool to create the next batch. Once the pool filled up, the app could not create a new batch to trigger the very cleanup that would free a slot: a self-inflicted deadlock.

**Rule:**
1. Never render "success" to the user, record a status as terminal, or free/reclaim a limited resource based solely on an async external API's "accepted/queued" response. Poll or otherwise confirm the ACTUAL terminal status (`sent`/`delivered` vs. `failed`) before doing any of those things.
2. Model the intermediate state explicitly (`queued`/`pending`) distinct from both the eventual success and failure states, and only reclaim resources or mark "received" once the terminal state is confirmed.
3. A failed send must remain visibly retryable — do not let a failure get recorded in the same field/shape as "already sent," or the recipient becomes permanently unreachable through that code path.
4. **When a resource-reclaiming step is placed strictly AFTER a step that can itself fail due exhausting that same resource, this is a deadlock waiting to happen.** Reorder so cleanup of already-confirmed-complete resources runs BEFORE the resource-constrained step attempts to acquire a new one — not after — so a full pool can still self-recover.
5. If the same batch/queue is going to receive many sequential dispatches in a short window, serialize them (wait for confirmation of the previous one) rather than firing several in a burst — a burst multiplies the odds of the race between "resource freed" and "next resource needed."

---

# Part 191: A Fail-Closed Legal/Compliance Field Check Is a Single Shared Function Called Immediately Before Every Send Path — Not a 6th Item in an Existing "Stop Conditions" List (MANDATORY — Ticket #3886)

> 🔴 **Ticket #3886:** Two settings fields that a settings screen itself labeled as legally required notices were allowed to be empty (including the all-environments-default of "row doesn't exist yet" resolving to an empty string), and if empty, the code silently DROPPED the corresponding line from the outgoing message rather than erroring — no code path checked for this before sending, so a message legally required to carry those two lines could go out without them with zero warning, indefinitely, until someone happened to look at a rendered copy.

**Rule:**
1. A legally/contractually required field being empty is a **"not entitled to send"** condition, semantically different from an operational safety trip-wire (e.g. "too many failures recently, pause and let a human look"). Do not implement it as one more entry appended to an existing enumerated list of "auto-send stop reasons" — those exist to be reviewed and resumed by an operator; a missing legal field cannot be "resumed," only fixed at its source.
2. Implement the check as **one pure function** that takes the current settings/content and returns exactly which required field(s) are missing (trim whitespace before checking — a value that is only spaces must count as empty). Every send path (manual send, "test send to myself," scheduled/automatic send) must call this SAME function, immediately before constructing the outgoing payload — not a re-implementation per path, and not a check performed against a value read separately from the one actually used to build the payload (a duplicate read invites a race between "checked" and "sent").
3. Block BEFORE the expensive/irreversible part of the send begins (before creating any external campaign/batch object), not after — checking post-hoc after the external call already happened is too late to prevent the non-compliant send.
4. Do not block SAVING the field as empty — an empty value is normal for a not-yet-configured environment; the failure is sending while it's empty, not having it empty.
5. Do not let a generic "check your settings" message replace a specific one — tell the caller which named field(s) are empty and, ideally, where to go fix them, so the block is actionable rather than a dead end.
6. "Test send to myself" must go through the exact same gate as a real send to real recipients — a compliance gap that only blocks the production path but waves through self-tests will not be caught during review/QA before it reaches production.

---

# Part 192: Webhook Reconciliation for Batch/Campaign-Style Async Sends Needs a Fallback Matching Key When the Primary ID Isn't Returned at Creation Time (MANDATORY — Ticket #3893)

> 🔴 **Ticket #3893:** A per-recipient send-status webhook handler matched incoming events strictly by a per-message ID that the code recorded at send time. For an individual/transactional send, that ID comes back synchronously and matching works. For a BATCH/campaign-style send API, the creation call does NOT return a per-recipient ID at all (only a batch/campaign ID) — so every row created via the batch path had that ID column permanently NULL, and 100% of delivery/open/bounce webhook events for those rows arrived with nothing to match against. They were silently dropped, and the affected UI showed "0 delivered / 0 opened / 0 bounced" — visually indistinguishable from "recipients received it but didn't engage," when the true state was "we never received a single event for this batch."

**Rule:**
1. Before wiring a webhook/reconciliation handler for a send API, confirm what identifying fields the creation call ACTUALLY returns per-recipient vs. only at the batch/campaign level — do not assume every send type returns the same identifiers, and do not guess the webhook payload shape; confirm it against the provider's real payload (or explicitly flag in the work summary if only doc-derived, not a captured real payload, was available to test against).
2. When the primary per-item ID isn't available at creation time for one send mode (batch/campaign), add a FALLBACK composite matching key using fields you DO have at creation time (e.g. batch/campaign ID + recipient address) — as an ADDITION alongside the existing primary-key matching path, tried first, falling back only when the primary key isn't present. Do not remove or alter the existing primary-key path, which is still correct for the send mode that does return it.
3. Backfill the missing per-item ID from the first webhook event that successfully fallback-matches, so subsequent events for the same item can use the faster/more specific primary-key path.
4. Ensure the fallback-matching logic is idempotent under repeated/duplicate webhook delivery (a provider may retry the same event) — status transitions should not regress (e.g. a late "sent" event must not overwrite an already-recorded "delivered").
5. A dashboard/metric that can silently read "0 events received" identically to "0 engagement despite events received" is itself a smell — if a reconciliation gap like this is discovered, note in the work summary whether the affected metric should distinguish those two states going forward.

---

# Part 193: Surface the Upstream API's Actual Status/Message on Failure — But Never Forward the Raw Error Object (Secret-Leak Risk) (MANDATORY — Ticket #3892)

> 🔴 **Ticket #3892:** A sync/dispatch route that calls a third-party API collapsed every possible upstream failure into one generic error code shown to the user and logged, with no detail about WHAT the upstream actually rejected (rate limit vs. plan/quota limit vs. transient outage vs. rejected content) — an operator seeing the failure had no way to judge whether to retry, wait, or escalate, and a developer investigating had to resort to guessing from external documentation rather than reading a log.

**Rule:**
1. When a call to a third-party API fails, capture and surface that API's own status code and human-readable error message — both to the user-facing error response and to the server log — instead of a single generic internal error code. Keep the existing generic error code too if other code/tests branch on it; ADD the detail, don't replace the code.
2. **Never serialize and forward the raw error/response object** (e.g. a blanket `JSON.stringify(error)`) into a log line or API response — this risks leaking the API key, auth headers, or full request/response bodies that may contain other sensitive data. Extract only the specific fields needed (status code, message) and construct the log/response from those explicit fields.
3. Watch for incidental leakage of OTHER sensitive data riding along in the upstream error payload (e.g. a user's email address embedded in a roster/validation error) — omit fields from the surfaced message that aren't necessary for the operator to act on it.
4. When a shared low-level API-calling module is used by several different call sites (sync, create, send, lookup, delete), check whether the other call sites have the SAME generic-error-swallowing problem while you're in there — you don't have to fix every one in the same change, but note in the work summary which ones you found and left, so the gap doesn't need re-discovering later.

---

# Part 194: A Frontend `fetch()` Call's URL Must Be Verified Against the Actual Route Files, Never Invented By Analogy (MANDATORY — Ticket #3921)

> 🔴 **Ticket #3921:** A component POSTed to `/api/elderly/{userId}/interviews` — a URL that looked plausible by analogy with other nested resource routes in the same app — but no such route file existed. The real, already-implemented endpoint was the flat `/api/interviews`, which takes the parent ID as a `elderly_person_id` field in the request body instead of a URL segment. Every call silently 404'd and the save never happened.

**Rule:**
1. Before wiring a `fetch`/`apiFetch` call to a new or unfamiliar endpoint path, locate the actual route file (`src/app/api/.../route.ts`) and read its accepted method, URL shape, and body/query contract. Do not construct the URL by pattern-matching against how OTHER resources in the app happen to be nested — nesting conventions are not guaranteed to be consistent across every route.
2. If the endpoint you expect doesn't have a matching route file, that is a signal to search for the correct existing endpoint (grep for the resource name across `src/app/api/`) before assuming one needs to be created — most save/list actions already have a handler somewhere.
3. A 404/400 on every attempt with no exception thrown client-side (fire-and-forget `fetch` with no response check) can hide this class of bug for a long time — pair any endpoint-URL fix with a check that the caller actually inspects `res.ok`/status rather than assuming success.

---

# Part 195: `CONCAT()`/String-Building a Display Title From Multiple Columns Goes Fully NULL If Any One Column Is NULL — Wrap With `COALESCE` and a Fallback Column (MANDATORY — Ticket #3933)

> 🔴 **Ticket #3933:** A list-item title was built as `CONCAT('面談記録 ', DATE_FORMAT(i.interview_date, '%Y/%m/%d'))`. MySQL's `CONCAT()` returns `NULL` for the **entire expression** if any one argument is `NULL` — it does not skip or blank just that piece. Rows saved through a newer code path that legitimately leaves `interview_date` unset (e.g. an auto-save flow) got a fully-`NULL` title and vanished from the list entirely, even though every other column on the row was populated and the row itself was valid.

**Rule:**
1. Before using `CONCAT()` (or JS template-literal string building fed by a DB column) to construct a display title/label, check whether every source column is guaranteed `NOT NULL` for every insertion path that can produce that row — not just the path the ticket happens to be about. If any path can leave the column `NULL`, the naive concat silently nukes the whole string for those rows.
2. When a column CAN be `NULL`, wrap the date/value formatting in `COALESCE(<preferred-column-expression>, <fallback-column-expression>)` so a missing preferred value falls back to another always-present column (e.g. `created_at`) rather than producing `NULL`.
3. A row that silently disappears from a list (not: errors, not: shows blank) because of a `NULL` in an otherwise-valid row is a strong signal to check title/label-building `CONCAT`/`DATE_FORMAT` expressions first — this failure mode produces no error anywhere in the stack.

---

# Part 196: A Component Reused Across Multiple Contexts Must Not Ship With Copy-Pasted Text Hardcoded From Its Original Context — Add a Prop (MANDATORY — Ticket #3932)

> 🔴 **Ticket #3932:** A 3-choice "how do you want to create this" modal was built for one section (assessment) with its title text hardcoded inside the component (`'アセスメントの作成方法を選択'`). It was then reused, unchanged, as the "new document" entry point for two other, unrelated sections (a conference record and two care-plan documents). All three showed the assessment-specific title, because the component had no way to say otherwise.

**Rule:**
1. When reusing an existing shared component in a NEW section/context that it wasn't originally built for, check every hardcoded user-visible string inside it (titles, labels, `aria-label`s) for whether it names the ORIGINAL context by name — if so, that string cannot be correct in the new context as-is.
2. Add an optional prop (with the original hardcoded string as its default, so the original call site needs no change) rather than duplicating the component or leaving the wrong text in place. Thread the prop through every intermediate wrapper component between the page and the shared component.
3. This is easy to miss because the component "works" in the new context — it opens, the choices function correctly, tests may even pass if they don't assert the title text. The defect is only visible by actually reading (or screenshotting) what the modal says, not by exercising its behavior.

---

# Part 197: After a Successful Save/Mutation, Wire an Explicit Refresh Callback to Every Sibling View That Displays the Same Data — Do Not Rely on the User Reloading the Page (MANDATORY — Ticket #3928)

> 🔴 **Ticket #3928:** A component saved a new record via `POST` successfully, but called no callback afterward. A sibling tab elsewhere in the same page displayed a list of exactly this kind of record, fed by a prop from a `refreshInterviews`-style function defined higher up the tree — but nothing connected the save's success to that refresh function, so the new record was invisible in the list tab until a full page reload.

**Rule:**
1. When a save/create/delete action can affect data ALSO displayed in a different part of the currently-mounted page (a sibling tab, a list panel, a summary count), do not treat the action as complete once its own local UI updates — trace whether another mounted component reads the same data and, if so, thread an `on<Thing>Saved`-style optional callback prop from the page/data-owning ancestor down through every intermediate component to the point of the mutation.
2. Prefer reusing an existing refresh function already defined at the page level (e.g. one already passed to a sibling for its own reload button) over inventing a new one — check the page component for an existing `refreshX` before adding a second, parallel data-fetching path.
3. Verify the fix by exercising the actual cross-tab flow (save in tab A, switch to tab B, confirm the new item is present without a reload) rather than only confirming tab A's own success state.

---

# Part 198: An `AbortSignal.timeout()` Guard Wrapped Only Around the `fetch()` Call Does Not Cover Response-Body Reading — a Slow Body Stream Times Out AFTER `fetch()` Resolves, Outside the try/catch (MANDATORY — Ticket #3919)

> 🔴 **Ticket #3919:** A `try { res = await fetch(url, { signal: AbortSignal.timeout(N) }) } catch { ...map to typed timeout error... }` block correctly converted a connection-phase timeout into a typed error. But `res.json()` was called AFTER that try/catch, wrapped only in `.catch(() => ({}))`. `AbortSignal.timeout()` aborts the ENTIRE request lifecycle, including body streaming that happens after `fetch()` already resolved with response headers — so a timeout that fired while the body was still arriving threw an `AbortError` from `res.json()`, which the blanket `.catch(() => ({}))` silently turned into `{}` and treated as a successful-but-empty response, rather than the intended typed timeout/failure error.

**Rule:**
1. When a `signal: AbortSignal.timeout(N)`/`AbortController` guard exists on a `fetch()` call specifically to convert timeouts into a typed error, that conversion logic must wrap the body-reading step (`res.json()`/`res.text()`) too, not just the `fetch()` call itself — either by extending the same `try/catch` to cover both, or by wrapping body reading in its own `try/catch` that re-checks the same timeout-detection helper (e.g. `isTimeoutError(error)`).
2. A blanket `.catch(() => ({}))` (or `.catch(() => null)`) around body parsing is only safe for the case it was originally written for (an error-status response with an empty/malformed error body) — audit whether it also silently swallows an abort/timeout on a 2xx response, which turns "the upstream never actually answered" into "the upstream returned nothing," a much more dangerous failure mode for any caller that treats an empty-but-`ok` response as success.
3. Trace what a swallowed body-read failure actually causes downstream — in this case it caused a "no active subscription found" fallback to fire for users who WERE actively subscribed, overwriting their stored status. A `.catch(() => ({}))` on an external API response is never just a parsing convenience; it is a business-logic decision about what "the read failed" should mean to every caller.

---

