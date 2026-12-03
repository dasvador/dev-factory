# Authentication Guide (NextAuth.js — Google + LINE + Kakao + Email/Password)

> 🔵 **CANONICAL STANDARD.** This is the single source of truth for authentication in web
> projects — both **social login** (Google / LINE / Kakao) and **email/password** login. All
> projects MUST follow this exact pattern (library, providers, callback convention, env var
> names, DB schema) so every project is identical. Do NOT hand-roll OAuth (manual
> authorize/callback/token exchange) — use NextAuth.js as shown here. Email/password login
> is added **alongside** OAuth on the SAME `users` / `user_sessions` tables and the SAME
> session cookie (§11).

## Overview

Authentication is implemented with **NextAuth.js (v4)**. Two login methods, one session model:
**Google**, **LINE**, **Kakao** (OAuth, §3–§10), and **email/password** (§11).

- **Session strategy**: **Database** (`user_sessions` table) — enables server-side revocation
  on logout, force-logout-on-suspicion, "log out all devices", and tighter audit. JWT
  strategy is FORBIDDEN for our projects (handles PII / sensitive data — APPI-equivalent
  compliance requires immediate session invalidation).
- **User persistence**: a MySQL `users` table, upserted on the `signIn` callback. This gives
  a stable `user_id` that other features (e.g. payments / `subscriptions`) join against.
- **Session persistence**: a MySQL `user_sessions` table, written/read by the **custom
  MySQL adapter** (§5). Each row is one logged-in session; `signOut()` deletes the row,
  so revocation is immediate (no manual `router.refresh()` required for SSR pages).
- **DB**: MySQL via `lib/db.ts` (`p{project_id}_db`) — see Web Development Guide, Part 0.

---

## 1. Credentials come from the environment (NEVER hardcode)

OAuth credentials are **runtime configuration**, injected as environment variables at deploy
time from the project's settings. The code reads them via `process.env`.

| Env var | Source | Notes |
|---------|--------|-------|
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | project settings (Google) | Google Cloud console credentials |
| `LINE_CLIENT_ID` / `LINE_CLIENT_SECRET` | project settings (LINE) | LINE Login **Channel ID** / **Channel Secret** |
| `KAKAO_CLIENT_ID` / `KAKAO_CLIENT_SECRET` | project settings (Kakao) | Kakao Developers **REST API key** (client_id) / **Client Secret** (Kakao Login → 보안 → Client Secret; optional in Kakao but register it here) |
| `NEXTAUTH_SECRET` | injected by platform | JWT signing secret (like `JWT_SECRET`) |
| `NEXTAUTH_URL` | injected by platform | Deployment origin, e.g. `https://<app>.apps.jan2s.ai` (local: `http://localhost:3000`) |

**Rules:**
- NEVER create `.env` / `.env.local` with real keys, and NEVER hardcode credentials.
- A provider whose credentials are absent simply stays disabled — NextAuth returns the
  configured providers only. Do **not** `throw` at module load if a key is missing
  (that crashes the whole server). Conditionally include the provider instead (Section 3).

---

## 2. Dependencies

Add to `package.json` (do NOT run `npm install`; edit the file only):

```json
{
  "dependencies": {
    "next-auth": "^4.24.0"
  }
}
```

---

## 3. API Route: `src/app/api/auth/[...nextauth]/route.ts`

NextAuth owns the entire auth surface under `/api/auth/*`, including the callback. Do **NOT**
create separate `[provider]/route.ts` or `[provider]/callback/route.ts` handlers.

```typescript
import NextAuth, { type AuthOptions } from 'next-auth';
import GoogleProvider from 'next-auth/providers/google';
import LineProvider from 'next-auth/providers/line';
import KakaoProvider from 'next-auth/providers/kakao';
import { initDb, getPool } from '@/lib/db';
import { logger } from '@/utils/logger';
import type { RowDataPacket, ResultSetHeader } from 'mysql2/promise';
import { MySQLAdapter } from '@/lib/auth/mysql-adapter';

// Only register providers whose credentials are present — a missing provider
// stays disabled gracefully instead of crashing the server.
const providers: AuthOptions['providers'] = [];
if (process.env.GOOGLE_CLIENT_ID && process.env.GOOGLE_CLIENT_SECRET) {
  providers.push(
    GoogleProvider({
      clientId: process.env.GOOGLE_CLIENT_ID,
      clientSecret: process.env.GOOGLE_CLIENT_SECRET,
    })
  );
}
if (process.env.LINE_CLIENT_ID && process.env.LINE_CLIENT_SECRET) {
  providers.push(
    LineProvider({
      clientId: process.env.LINE_CLIENT_ID,
      clientSecret: process.env.LINE_CLIENT_SECRET,
    })
  );
}
if (process.env.KAKAO_CLIENT_ID && process.env.KAKAO_CLIENT_SECRET) {
  providers.push(
    KakaoProvider({
      clientId: process.env.KAKAO_CLIENT_ID,
      clientSecret: process.env.KAKAO_CLIENT_SECRET,
    })
  );
}

/** Upsert the signed-in user into MySQL and return the stable user_id. */
async function upsertUser(
  provider: string,
  providerId: string,
  email: string | null,
  name: string | null,
  image: string | null
): Promise<number> {
  await initDb();
  const pool = getPool();
  // MANDATORY (Ticket #2594): `name` is set on INSERT only, never on the
  // ON DUPLICATE KEY UPDATE (re-login) branch. If the app has its own
  // "enter your name" step (onboarding, profile edit), a user who set a
  // different name there would have it silently overwritten by the
  // provider's display name on every subsequent login otherwise. `email`
  // and `image` are safe to keep syncing — they aren't user-editable.
  await pool.execute(
    `INSERT INTO users (provider, provider_id, email, name, image)
       VALUES (?, ?, ?, ?, ?)
     ON DUPLICATE KEY UPDATE
       email = VALUES(email), image = VALUES(image),
       updated_at = CURRENT_TIMESTAMP`,
    [provider, providerId, email, name, image]
  );
  const [rows] = await pool.execute<RowDataPacket[]>(
    `SELECT user_id FROM users WHERE provider = ? AND provider_id = ?`,
    [provider, providerId]
  );
  return rows[0].user_id as number;
}

export const authOptions: AuthOptions = {
  providers,
  secret: process.env.NEXTAUTH_SECRET,
  adapter: MySQLAdapter(),                  // see §5 — custom MySQL adapter
  session: { strategy: 'database' },        // FORBIDDEN: 'jwt' (see Overview)
  callbacks: {
    async signIn({ user, account }) {
      if (!account) return false;
      try {
        // Upsert idempotently — handles both first-time signup and repeat sign-in
        // (adapter.getUserByAccount will then find this row).
        await upsertUser(
          account.provider,
          account.providerAccountId,
          user.email ?? null,
          user.name ?? null,
          user.image ?? null
        );
        return true;
      } catch (error) {
        logger.error('signIn upsert failed', error instanceof Error ? error : String(error));
        return false;
      }
    },
    // NOTE: no `jwt` callback — database strategy does not call it.
    async session({ session, user }) {
      // `user` is the AdapterUser returned by adapter.getSessionAndUser(sessionToken).
      // Expose our internal user_id (used by payments, etc.) and the provider.
      // NOTE: `user.id` is a string per the AdapterUser contract — convert to number
      // for the app-internal `users.user_id` shape that downstream code expects.
      (session.user as { id?: number }).id = Number(user.id);
      (session as { provider?: string }).provider = (user as { provider?: string }).provider;
      return session;
    },
  },
};

const handler = NextAuth(authOptions);
export { handler as GET, handler as POST };
```

> ⚠️ `export const dynamic = 'force-dynamic';` is NOT used here — NextAuth's catch-all
> route manages its own runtime. Apply `force-dynamic` to your *own* API routes only.

---

## 3.0a 🔴 Never Let a Repeat Login Overwrite a User-Edited `name` (MANDATORY — Ticket #2594)

> 🔴 **Ticket #2594:** the app has its own onboarding step where the user enters their real name (used for `care_managers.name` etc.), separate from the OAuth provider's display name. Because `upsertUser`'s `ON DUPLICATE KEY UPDATE` (and the adapter's `updateUser`) included `name = VALUES(name)` / `name = ?`, EVERY subsequent login re-synced `users.name` from the provider profile — silently discarding whatever the user had entered in the app. Verified with deliberately mismatched values (provider display name vs. onboarding-entered name): after a logout/login cycle, the header reverted to the provider's name.

**Rule: `name` (and any other field the app lets the user edit itself after account creation) is written on INSERT only — never included in the `ON DUPLICATE KEY UPDATE` / `updateUser` UPDATE clause.** `email` and `image` are fine to keep syncing since the app doesn't offer its own editor for those. If a future field becomes user-editable in-app, remove it from the UPDATE clause the same way. This is already reflected in the `upsertUser` (§3) and `updateUser` (§5) code blocks above — do not add `name` back when copying this pattern into a new project.

**Regression test:** create a user via OAuth, change `name` directly (simulating an in-app edit), sign in again with the SAME provider account asserting a DIFFERENT display name, and assert `users.name` still holds the edited value, not the provider's.

---

## 3.1 🔴 SECURITY: Email-based account linking requires a VERIFIED email (MANDATORY)

> 🔴 **Recurring Bug (Ticket #2068 — account takeover):** When the `(provider, provider_id)` lookup misses, some implementations fall back to linking by **email** (`SELECT user_id FROM users WHERE email = ?`). LINE (and many providers) do **not** guarantee the email is verified — a user can claim any email on their LINE profile. An attacker logs in with LINE asserting the victim's email, gets auto-linked to the victim's existing account, and inherits their data and **role** (including admin).

**The upsert pattern in §3 keys purely on `(provider, provider_id)` — keep it that way.** If you add ANY email-based fallback linking, it MUST be gated on a verified email:

1. **Only auto-link an existing account by email when the provider asserts `email_verified === true`.** Otherwise (false, missing, or unknown), do NOT look up by email — create a fresh account instead.
2. **Trust verification per-provider, not blindly:**
   - **Google**: `profile.email_verified === true` (also accept the string `'true'`) → verified.
   - **LINE / Kakao** (and any provider without a guaranteed-verified email): treat as **always unverified** — never link by email. Kakao's `account_email` is optional (may be absent) and its verification is not guaranteed to the relying app, so it is in the same bucket as LINE.
   - Centralize this in a helper, e.g. `isOAuthEmailVerified(provider, profile)`, so the rule is uniform.
3. **The `(provider, provider_id)` direct-match path is unaffected** — it is the secure identity and does not depend on `email_verified`.

```typescript
// ✅ CORRECT: email linking gated on verified email; LINE never links by email
function isOAuthEmailVerified(provider: string, profile: any): boolean {
  if (provider === 'google') return profile?.email_verified === true || profile?.email_verified === 'true';
  return false; // LINE / Kakao etc. — email is NOT guaranteed verified
}

const existing = await findByProviderAndProviderId(provider, providerId);
if (existing) return existing;                       // secure identity match — always OK
if (email && isOAuthEmailVerified(provider, profile)) {
  const byEmail = await findByEmail(email);          // ONLY when verified
  if (byEmail) { await linkProvider(byEmail, provider, providerId); return byEmail; }
}
return await createNewUser({ email, provider, providerId });  // unverified → fresh account

// ❌ WRONG: link by email regardless of verification → LINE account takeover
const byEmail = await findByEmail(email);
if (byEmail) return byEmail;                          // attacker claims victim's email on LINE
```

**Test coverage (MANDATORY):**
- [ ] Verified Google email matching an existing user → links to that user
- [ ] Unverified LINE / Kakao email matching an existing user → does NOT link, creates a new account
- [ ] Google `email_verified=false` → does NOT link
- [ ] `(provider, provider_id)` direct match → logs in regardless of `email_verified`

---

## 4. MySQL tables (add to `lib/db.ts` `_doInit()`)

Follow the Web Development Guide Part 0 `lib/db.ts` pattern. Add **both tables** to
`_doInit()` (NO `FOREIGN KEY` — user lacks REFERENCES privilege):

### 4.1 `users`

```sql
CREATE TABLE IF NOT EXISTS users (
  user_id     INT AUTO_INCREMENT PRIMARY KEY,
  provider    VARCHAR(32)  NOT NULL,
  provider_id VARCHAR(255) NOT NULL,
  email       VARCHAR(255),
  name        VARCHAR(255),
  image       VARCHAR(512),
  created_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uniq_provider_account (provider, provider_id)
)
```

### 4.2 `user_sessions` (database session strategy)

```sql
CREATE TABLE IF NOT EXISTS user_sessions (
  session_token VARCHAR(255) PRIMARY KEY,
  user_id       INT NOT NULL,
  expires       DATETIME NOT NULL,
  created_at    DATETIME DEFAULT CURRENT_TIMESTAMP,
  INDEX idx_user_id (user_id),
  INDEX idx_expires (expires)
)
```

- `session_token` is the cookie value NextAuth issues; it is the primary key the adapter
  reads on every authenticated request via `getSessionAndUser`.
- `idx_user_id` enables "log out all devices" (`DELETE FROM user_sessions WHERE user_id = ?`)
  and admin force-revoke.
- `idx_expires` enables cheap periodic cleanup of expired rows (optional job — out of scope
  for the initial setup).
- No FK — `user_id` is validated by the JOIN in `getSessionAndUser`; a deleted user's rows
  become orphans which fail the JOIN and are naturally invalid (rejected as unauthenticated).

---

## 5. Custom MySQL Adapter (`src/lib/auth/mysql-adapter.ts`)

NextAuth v4 has no first-party MySQL adapter. Implement the minimal subset for our
OAuth-only + database-session flow. The `signIn` callback (§3) already upserts the user, so
`createUser`/`linkAccount` only need to be no-op compatible — the real lookups happen via
`getUserByAccount`. Verification tokens are not used (no magic-link / email login).

```typescript
// src/lib/auth/mysql-adapter.ts
import type { Adapter, AdapterUser, AdapterSession } from 'next-auth/adapters';
import { getPool } from '@/lib/db';
import type { RowDataPacket, ResultSetHeader } from 'mysql2/promise';

interface UserRow extends RowDataPacket {
  user_id: number;
  provider: string;
  provider_id: string;
  email: string | null;
  name: string | null;
  image: string | null;
}
interface SessionRow extends RowDataPacket {
  session_token: string;
  user_id: number;
  expires: Date;
}

function rowToUser(row: UserRow): AdapterUser {
  return {
    id: String(row.user_id),
    email: row.email ?? '',
    emailVerified: null,
    name: row.name ?? null,
    image: row.image ?? null,
    // Custom fields surfaced to the session callback:
    provider: row.provider,
  } as AdapterUser & { provider: string };
}

export function MySQLAdapter(): Adapter {
  return {
    // --- Users ---
    async createUser(user) {
      // signIn callback already upserted by (provider, provider_id). If NextAuth still
      // calls createUser (race / unknown account), insert a stub keyed by email.
      const pool = getPool();
      const [res] = await pool.execute<ResultSetHeader>(
        `INSERT INTO users (provider, provider_id, email, name, image)
         VALUES (?, ?, ?, ?, ?)`,
        ['pending', `pending-${Date.now()}`, user.email ?? null, user.name ?? null, user.image ?? null],
      );
      return { ...user, id: String(res.insertId) };
    },
    async getUser(id) {
      const pool = getPool();
      const [rows] = await pool.execute<UserRow[]>(
        `SELECT user_id, provider, provider_id, email, name, image FROM users WHERE user_id = ? LIMIT 1`,
        [Number(id)],
      );
      return rows[0] ? rowToUser(rows[0]) : null;
    },
    async getUserByEmail(email) {
      const pool = getPool();
      const [rows] = await pool.execute<UserRow[]>(
        `SELECT user_id, provider, provider_id, email, name, image FROM users WHERE email = ? LIMIT 1`,
        [email],
      );
      return rows[0] ? rowToUser(rows[0]) : null;
    },
    async getUserByAccount({ provider, providerAccountId }) {
      const pool = getPool();
      const [rows] = await pool.execute<UserRow[]>(
        `SELECT user_id, provider, provider_id, email, name, image
         FROM users WHERE provider = ? AND provider_id = ? LIMIT 1`,
        [provider, providerAccountId],
      );
      return rows[0] ? rowToUser(rows[0]) : null;
    },
    async updateUser(user) {
      const pool = getPool();
      // MANDATORY (Ticket #2594): do NOT overwrite `name` here — see the matching
      // note on §3's `upsertUser`. This adapter method is also invoked by
      // NextAuth on repeat sign-in; overwriting `name` from the provider on
      // every login clobbers any name the user set through the app's own UI.
      await pool.execute<ResultSetHeader>(
        `UPDATE users SET email = ?, image = ? WHERE user_id = ?`,
        [user.email ?? null, user.image ?? null, Number(user.id)],
      );
      const current = await (this as Adapter).getUser!(user.id as string);
      return current!;
    },

    // --- Accounts (no separate accounts table — provider/provider_id live on users) ---
    async linkAccount(account) {
      // signIn already wrote the row; no-op. Returning the account is fine.
      return account;
    },

    // --- Sessions ---
    async createSession(session) {
      const pool = getPool();
      // Single active session per user: delete any pre-existing sessions BEFORE inserting.
      // Without this, account-switch (password↔social) leaves the old session alive and
      // /api/user/me returns the previous account's data (Ticket #2402).
      await pool.execute<ResultSetHeader>(
        `DELETE FROM user_sessions WHERE user_id = ?`,
        [Number(session.userId)],
      );
      await pool.execute<ResultSetHeader>(
        `INSERT INTO user_sessions (session_token, user_id, expires) VALUES (?, ?, ?)`,
        [session.sessionToken, Number(session.userId), session.expires],
      );
      return session;
    },
    async getSessionAndUser(sessionToken) {
      const pool = getPool();
      const [rows] = await pool.execute<(SessionRow & UserRow)[]>(
        // MANDATORY: include `AND s.expires > NOW()` — rejects expired sessions at the DB layer
        // (belt-and-suspenders alongside app-level expiry check; prevents stale sessions from
        // appearing valid after a clock-skew or missed cleanup — Ticket #2405).
        `SELECT s.session_token, s.user_id, s.expires,
                u.provider, u.provider_id, u.email, u.name, u.image
         FROM user_sessions s
         JOIN users u ON u.user_id = s.user_id
         WHERE s.session_token = ? AND s.expires > NOW() LIMIT 1`,
        [sessionToken],
      );
      if (!rows[0]) return null;
      const r = rows[0];
      const session: AdapterSession = {
        sessionToken: r.session_token,
        userId: String(r.user_id),
        expires: r.expires,
      };
      return { session, user: rowToUser(r) };
    },
    async updateSession({ sessionToken, expires }) {
      const pool = getPool();
      if (!expires) return null;
      await pool.execute<ResultSetHeader>(
        `UPDATE user_sessions SET expires = ? WHERE session_token = ?`,
        [expires, sessionToken],
      );
      const [rows] = await pool.execute<SessionRow[]>(
        `SELECT session_token, user_id, expires FROM user_sessions WHERE session_token = ? LIMIT 1`,
        [sessionToken],
      );
      if (!rows[0]) return null;
      return { sessionToken: rows[0].session_token, userId: String(rows[0].user_id), expires: rows[0].expires };
    },
    async deleteSession(sessionToken) {
      const pool = getPool();
      await pool.execute<ResultSetHeader>(
        `DELETE FROM user_sessions WHERE session_token = ?`,
        [sessionToken],
      );
    },

    // Verification tokens are not used (OAuth-only). Leave undefined; NextAuth won't call them.
  };
}
```

> 💡 **Why `signIn` still upserts**: with `getUserByAccount` returning the existing row for
> every repeat sign-in, NextAuth skips `createUser`/`linkAccount` on the happy path. Keeping
> the upsert in `signIn` (§3) means a single source of truth for the provider/provider_id
> link, and `createUser` only ever runs as a defensive stub for unknown-account races.

> ⚠️ **Force-logout (admin / suspicious account)**: simply `DELETE FROM user_sessions WHERE
> user_id = ?` — the next protected request fails `getSessionAndUser` and the layout guard
> redirects to `/login`. No code change required to support this.

---

## 6. SessionProvider + UI

`src/app/providers.tsx`:

```typescript
'use client';
import { SessionProvider } from 'next-auth/react';
export default function Providers({ children }: { children: React.ReactNode }) {
  return <SessionProvider>{children}</SessionProvider>;
}
```

Wrap `app/layout.tsx`'s `<body>` with `<Providers>`. Login/logout button:

```typescript
'use client';
import { signIn, signOut, useSession } from 'next-auth/react';
import { useRouter } from 'next/navigation';

export default function AuthButton() {
  const { data: session, status } = useSession();
  const router = useRouter();
  if (status === 'loading') return <div>Loading...</div>;
  if (session) {
    return (
      <div>
        <span data-testid="user-name">{session.user?.name}</span>
        <button
          data-testid="logout-btn"
          onClick={async () => {
            // Full MANDATORY sequence (§6.3 + §6.1):
            await fetch('/api/auth/logout', { method: 'POST' }); // server: delete row + expire cookies
            await signOut({ redirect: false });                  // client: clear NextAuth session state
            router.refresh();                                    // §6.1 — evict App Router cache
            router.push('/');
          }}
        >로그아웃</button>
      </div>
    );
  }
  return (
    <div>
      <button data-testid="login-google" onClick={() => signIn('google')}>Google로 로그인</button>
      <button data-testid="login-line" onClick={() => signIn('line')}>LINE으로 로그인</button>
      <button data-testid="login-kakao" onClick={() => signIn('kakao')}>카카오로 로그인</button>
    </div>
  );
}
```

### 6.1 Logout MUST invalidate the Next.js router cache (MANDATORY — Ticket #1998)

> 🔴 **Ticket #1998:** After clicking ログアウト, the session cookie was deleted and the `user_sessions` DB row was gone, but typing a protected URL (`/facilities`) directly into the address bar still rendered the **previously authenticated HTML** — the header still showed the logout button, and only the inner API calls returned 401. **Ctrl+Shift+R (hard reload) worked correctly**, which is the smoking-gun symptom of a stale **Next.js App Router client-side cache** (NOT HTTP cache, NOT NextAuth, NOT the server). Calling `signOut({ callbackUrl: '/' })` alone — or `signOut()` followed by a plain `router.push('/')` — does NOT evict the router cache; the cached RSC payload for the protected route keeps serving the authenticated tree until the cache TTL expires (~30s) or a hard reload happens.

**MANDATORY logout sequence in every logout handler:**

```typescript
const router = useRouter();
const handleLogout = async () => {
  await signOut({ redirect: false });   // 1. delete session cookie + user_sessions row
  router.refresh();                      // 2. ← REQUIRED — evict the App Router client cache
  router.push('/');                      // 3. navigate to a public landing
};
```

**Rules:**
- NEVER call `signOut()` without an explicit `{ redirect: false }` AND a follow-up `router.refresh()`. The auto-redirect path skips `router.refresh()` and leaves the SPA-cached protected route renderable.
- The order matters: `signOut()` must finish (so the DB row is gone) BEFORE `router.refresh()` (so the refresh re-fetches against the now-empty session) BEFORE `router.push()` (so the next render starts on a fresh cache).
- Do NOT rely on a plain `<a href="/">` reload as a workaround — it works but breaks the SPA UX everywhere ELSE the logout button lives.
- The same sequence applies to **force-logout from another tab / admin-revoke flows** (anything that mutates `user_sessions`): call `router.refresh()` after detecting the revocation, or the stale RSC payload keeps rendering.
- This is the client-side cache-eviction portion. §6.3 (Ticket #2402) adds a required step BEFORE `signOut()` — a call to the unified `/api/auth/logout` endpoint — so the full production sequence is `fetch('/api/auth/logout') → signOut({ redirect: false }) → router.refresh() → router.push('/')` (see the `AuthButton` example in §6 and §6.3's endpoint). The three-step form here isolates the `router.refresh()` requirement that Ticket #1998 specifically fixed.

**Regression test (jsdom):**
```ts
import { signOut } from 'next-auth/react';
const refresh = jest.fn();
const push    = jest.fn();
jest.mock('next/navigation', () => ({ useRouter: () => ({ refresh, push }) }));
(signOut as jest.Mock).mockResolvedValue(undefined);

await user.click(screen.getByTestId('logout-btn'));

expect(signOut).toHaveBeenCalledWith({ redirect: false });   // not the auto-redirect form
expect(refresh).toHaveBeenCalledTimes(1);                    // router cache eviction
expect(push).toHaveBeenCalledWith('/');                      // navigation last
// Order: signOut → refresh → push
const signOutOrder = (signOut as jest.Mock).mock.invocationCallOrder[0];
const refreshOrder = refresh.mock.invocationCallOrder[0];
const pushOrder    = push.mock.invocationCallOrder[0];
expect(signOutOrder).toBeLessThan(refreshOrder);
expect(refreshOrder).toBeLessThan(pushOrder);
```

### 6.2 Service Worker MUST NOT cache HTML / page responses (MANDATORY — Ticket #2003)

> 🔴 **Ticket #2003 (follow-up to #1998):** Even after §6.1's `router.refresh()` was applied, the bug came back in production. Diagnosis trail: session cookie deleted ✅, `user_sessions` row deleted ✅, `curl -I /facilities` from outside the browser → `307` + `Cache-Control: no-store` ✅, DevTools "Disable cache" enabled ❌ still reproduced. The culprit was **`public/sw.js`** — a `stale-while-revalidate` Service Worker registered for PWA support. The fetch handler bypassed `/api/*` but cached every other GET response (including authenticated HTML), then served the cached HTML on next navigation regardless of cookie state. DevTools "Disable cache" disables HTTP cache only — Service Worker `caches.put()` storage is independent.

**Rules for `public/sw.js` (or any `serviceWorker.register()` target):**

1. **Service Workers cache STATIC ASSETS ONLY.** Never cache HTML / page document responses. Whitelist by path prefix and extension; do NOT cache by `response.ok && contentType.includes('text/html')` or by a `stale-while-revalidate` catch-all on `GET`.
2. **Bypass — not cache — every non-asset request.** In the `fetch` listener, if the URL is not a static asset, `return` from the listener WITHOUT calling `event.respondWith()`. The browser then handles the request normally (cookies, redirects, Cache-Control all work correctly).
3. **Never put HTML routes in the SW's `install`-time pre-cache list (`STATIC_ASSETS`).** That array is for warming up assets that never change per-user (fonts, icons). Including `'/'` or any page route there will serve a stale, possibly-authenticated snapshot to logged-out users post-deploy.
4. **Bump `CACHE_NAME` (e.g., `app-v1` → `app-v2`) on every SW logic change** — the `activate` listener's cleanup loop deletes the old cache, evicting any rows poisoned by the previous (buggy) policy. Without the bump, returning users keep being served the contaminated cache.
5. **The `/api/*` bypass alone is NOT sufficient** — page HTML and API responses are different cache keys. Authenticated page HTML cached by the SW will keep serving even after the API responses correctly return 401.

```javascript
// ✅ CORRECT: public/sw.js — assets only, page navigations bypass SW entirely
const CACHE_NAME = 'app-v2';   // ← bump on every logic change
const STATIC_ASSETS = [
  // Pre-cache only universally-public assets; NEVER add '/', '/dashboard', etc.
  '/icons/icon-192x192.png',
  '/icons/icon-512x512.png',
  '/manifest.json',
];

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE_NAME).then((c) => c.addAll(STATIC_ASSETS)));
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((names) =>
      Promise.all(names.filter((n) => n !== CACHE_NAME).map((n) => caches.delete(n))),
    ),
  );
});

function isStaticAsset(url) {
  if (url.pathname.startsWith('/_next/static/')) return true;
  return /\.(png|jpg|jpeg|gif|webp|svg|woff|woff2|ico)$/i.test(url.pathname);
}

self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET') return;        // bypass non-GET
  if (url.pathname.startsWith('/api/')) return;       // bypass API
  if (!isStaticAsset(url)) return;                    // ← bypass HTML / pages / RSC payloads
  event.respondWith(
    caches.open(CACHE_NAME).then(async (cache) => {
      const cached = await cache.match(event.request);
      const network = fetch(event.request).then((res) => {
        if (res.ok) cache.put(event.request, res.clone());
        return res;
      });
      return cached || network;
    }),
  );
});

// ❌ WRONG (Ticket #2003): catch-all stale-while-revalidate caches authenticated HTML
self.addEventListener('fetch', (event) => {
  if (event.request.url.includes('/api/')) return;
  // Everything else — including authenticated /facilities, /dashboard HTML — gets cached.
  // Logout deletes the cookie but the SW keeps serving the cached authenticated tree.
  event.respondWith(/* stale-while-revalidate over every GET */);
});
```

**Verification (DevTools → Application → Cache Storage):**
1. Login → visit `/facilities`, `/dashboard` (protected pages).
2. Open the SW cache: it should contain **zero HTML entries** — only `/_next/static/*` and image/font assets.
3. Logout → type a protected URL directly: must redirect to `/login` (or the public landing) — never render the previously-authenticated tree.
4. Network panel → toggle Offline → page loads should fail for HTML (no SW fallback for HTML is the *correct* behavior), but cached fonts/icons should still load.

---

### 6.3 Unified logout endpoint — `src/app/api/auth/logout/route.ts` (MANDATORY — Ticket #2402)

> 🔴 **Ticket #2402:** When a user logged in with a different account (password→social or vice
> versa), the old `user_sessions` row survived because neither path deleted it first. After the
> account switch, `/api/user/me` still returned the **previous** account's data for any client
> that still held the original session cookie. Root fix: enforce single-active-session on
> `createSession` (§5) and `createPasswordSession` (§11.5) above. The second required fix:
> provide a **unified logout endpoint** that properly expires both possible cookie names
> (`next-auth.session-token` and `__Secure-next-auth.session-token`) so stale cookies can never
> silently resurrect a deleted session.

The social `signOut()` and the password logout must both funnel through the same server-side
endpoint to avoid the two-cookie-name confusion:

```typescript
// src/app/api/auth/logout/route.ts
export const runtime = 'nodejs';
import { NextResponse } from 'next/server';
import { getPool } from '@/lib/db';
// SESSION_COOKIE_NAMES, expiredCookieHeaders, and readCookieToken are all defined in
// password-session.ts (see §6.4) — the cookie-value regex lives in ONE place (readCookieToken)
// and is shared with the session reader below, instead of being re-implemented per call site.
import { SESSION_COOKIE_NAMES, expiredCookieHeaders, readCookieToken } from '@/lib/auth/password-session';

export async function POST(req: Request) {
  const cookieHeader = req.headers.get('cookie') ?? '';
  // Parse all session cookie values present in the request.
  const tokens = SESSION_COOKIE_NAMES
    .map((name) => readCookieToken(cookieHeader, name))
    .filter((t): t is string => t !== null);
  // Delete matching session rows — idempotent, no error if missing.
  if (tokens.length) {
    const pool = getPool();
    for (const token of tokens) {
      await pool.execute(`DELETE FROM user_sessions WHERE session_token = ?`, [token]);
    }
  }
  // Expire BOTH cookie names unconditionally using the shared helper (see §6.4).
  return NextResponse.json({ ok: true }, {
    headers: expiredCookieHeaders().map((v) => ['Set-Cookie', v] as [string, string])
      .reduce<Record<string, string>>((h, [k, v]) => { h[k] = v; return h; }, {}),
  });
}
```

> ⚠️ When building the response headers, use `new Headers()` with `append` (or a `Headers`
> multi-value form) if you need multiple `Set-Cookie` headers — `NextResponse.json(..., { headers: {
> 'Set-Cookie': value } })` only accepts one value per key. Pass an array or use `response.headers.append`.

**Usage in `AppShell` (or any logout button):** call this endpoint FIRST, then `signOut()` to
evict the client cache — see the `AuthButton`'s `onClick` in §6 for the exact four-line sequence
(`fetch('/api/auth/logout')` → `signOut({ redirect: false })` → `router.refresh()` → `router.push('/')`).

**Rules:**
- This endpoint MUST expire **both** cookie names regardless of the request protocol — because a
  user might have a cookie under the bare name from one access path and the `__Secure-` name
  from another (§11.5 — Secure-ness is now derived per-request, not from a static env var).
- The endpoint returns `200 { ok: true }` even when no matching row is found (idempotent — the
  goal is "you are now logged out", not "a row was deleted").
- Do **not** put this route behind the `[...nextauth]` catch-all (`/api/auth/logout` with the
  explicit path avoids NextAuth's 400 for unsupported GET/DELETE — see §7.8).
- Add the route to the middleware exclusions (`matcher`) if your middleware intercepts
  `/api/auth/*` — an unauthenticated POST to `/api/auth/logout` MUST succeed (you can't require
  auth to log out).
- `export const runtime = 'nodejs'` is required (DB access).

**Regression test:**
```ts
// src/test/logout.test.ts
it('expires both cookie names regardless of which was set', async () => {
  const req = new Request('http://localhost/api/auth/logout', {
    method: 'POST',
    headers: { cookie: 'next-auth.session-token=abc123' },
  });
  const res = await POST(req);
  expect(res.status).toBe(200);
  const setCookieHeaders = res.headers.getAll?.('Set-Cookie') ??
    [res.headers.get('Set-Cookie')].filter(Boolean);
  // Both names must be expired
  expect(setCookieHeaders.some((h) => h.includes('next-auth.session-token=;'))).toBe(true);
  expect(setCookieHeaders.some((h) => h.includes('__Secure-next-auth.session-token=;'))).toBe(true);
  expect(setCookieHeaders.every((h) => h.includes('Max-Age=0'))).toBe(true);
});
```

---

### 6.4 🔴 Login Route MUST Expire Both Cookie Names Before Issuing a New One — Asymmetric Clear = 401 After Re-login (MANDATORY — Ticket #2405)

> 🔴 **Ticket #2405:** After Ticket #2402 (single active session), a regression appeared: re-login still returned 401 in some scenarios. Two bugs were compounded:
> 1. The password login route (`/api/auth/password/login`) picked the cookie **name** to issue
>    (bare vs `__Secure-` prefixed) based on whichever source was in play at the time. But it only
>    expired the cookie name it was about to reissue — leaving the **other** cookie name alive if
>    a previous session existed under it. A user who previously had an `__Secure-` session (HTTPS
>    access path) and then re-logged-in over HTTP (bare cookie issued) still had a stale
>    `__Secure-next-auth.session-token` cookie pointing to the deleted session row → 401. This
>    remains true today with request-protocol-based naming (§11.5) — the same user can hit both
>    access paths across logins, so both names must always be expired.
> 2. `src/lib/session.ts` always read `__Secure-next-auth.session-token` first and broke out on the first cookie match — so the stale `__Secure-` cookie was found first, its now-deleted `user_sessions` row returned null, and the valid bare-name session was never checked.

**Rule: The password login route MUST expire BOTH cookie names before issuing the new one.** Reuse the same `expiredCookieHeaders()` helper used by the unified logout endpoint (§6.3):

```typescript
// src/app/api/auth/password/login/route.ts — on successful login
import { expiredCookieHeaders, createPasswordSession } from '@/lib/auth/password-session';
import { isRequestSecure } from '@/lib/auth/cookieSecure';

// After verifying password and resetting lock fields:
const newCookie = await createPasswordSession(user.user_id, isRequestSecure(req.headers));

// Expire BOTH names first — symmetric clear, regardless of which access path this request came in on.
// This evicts any stale cookie left from a previous session under the other name.
const expireHeaders = expiredCookieHeaders();  // returns array of Set-Cookie strings for both names

return NextResponse.json({ ok: true }, {
  headers: [
    ...expireHeaders.map(v => ['Set-Cookie', v] as [string, string]),
    ['Set-Cookie', newCookie],          // ← new session cookie last (same key, last wins)
  ].reduce((h, [k, v]) => { h.append(k, v); return h; }, new Headers()),
});

// ❌ WRONG: only sets the new cookie without expiring the other name
return NextResponse.json({ ok: true }, { headers: { 'Set-Cookie': newCookie } });
```

**Export `SESSION_COOKIE_NAMES` and `expiredCookieHeaders()` from `password-session.ts`** so both logout (§6.3) and login share the same implementation:

```typescript
// src/lib/auth/password-session.ts — add these exports
export const SESSION_COOKIE_NAMES = [
  'next-auth.session-token',
  '__Secure-next-auth.session-token',
] as const;

/** Returns Set-Cookie strings that expire BOTH possible session cookie names. */
export function expiredCookieHeaders(): string[] {
  return SESSION_COOKIE_NAMES.map(
    (n) => `${n}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0`,
  );
}

/** Extracts one cookie's value from a raw Cookie header, or null if absent. The single
 *  implementation of this parse — reused by the logout route (§6.3 above) and the session
 *  reader (below) instead of each re-implementing the same regex. */
export function readCookieToken(cookieHeader: string, name: string): string | null {
  const match = cookieHeader.match(new RegExp(`(?:^|;\\s*)${name}=([^;]+)`));
  return match?.[1] ? decodeURIComponent(match[1]) : null;
}
```

**Rule: Session reading MUST iterate all present tokens and return the first VALID session** — not the first cookie that matches the preferred name. A stale `__Secure-` cookie must not shadow a valid bare-name session:

```typescript
// src/lib/session.ts — CORRECT pattern (Ticket #2405), naming per §11.5
import { isRequestSecure, sessionCookieName } from '@/lib/auth/cookieSecure';
import { readCookieToken } from '@/lib/auth/password-session';   // shared cookie parser, see §6.3/§6.4 above

export async function getSessionFromCookies(cookieHeader: string, headers: Headers) {
  // Sort so THIS request's access path comes first (preferred, not exclusive) —
  // still check the other name, since the same user may have logged in via the other path.
  const preferred = sessionCookieName(isRequestSecure(headers));
  const other = preferred === '__Secure-next-auth.session-token'
    ? 'next-auth.session-token'
    : '__Secure-next-auth.session-token';
  const COOKIE_NAMES = [preferred, other];
  for (const name of COOKIE_NAMES) {
    const token = readCookieToken(cookieHeader, name);
    if (!token) continue;
    const result = await getSessionAndUser(token);  // returns null for expired/missing rows
    if (result) return result;                       // first VALID session wins
    // continue — try the next cookie name (stale/expired rows return null)
  }
  return null;
}

// ❌ WRONG: first-match break with fixed ordering — stale __Secure- shadows valid bare session
for (const name of COOKIE_NAMES) {
  const match = ...;
  if (match) return getSessionAndUser(match[1]);  // break on first cookie found, not first valid
}
```

**Regression tests (MANDATORY):**
- Stale `__Secure-` cookie + valid bare cookie → session resolves (no 401)
- Clean login after prior `__Secure-` session → stale `__Secure-` cookie expired in response
- `expiredCookieHeaders()` emits both names with `Max-Age=0`

---

## 7. Protected routes

### 7.1 API routes — guard in the Node runtime (NOT middleware)

Always validate the session **inside each protected API route handler** with
`getServerSession`, which runs in the Node runtime where env vars (incl. the secret)
are read at request time:

```typescript
import { getServerSession } from 'next-auth';
import { authOptions } from '@/app/api/auth/[...nextauth]/route';

const session = await getServerSession(authOptions);
if (!session) return NextResponse.json({ error: 'unauthorized' }, { status: 401 });
const userId = (session.user as { id?: number }).id; // internal user_id
```

Do **NOT** route protected API requests through Edge middleware — see 7.3.

### 7.2 ⚠️ Edge can't verify a runtime-injected secret (read this first)

Middleware runs in the **Edge runtime**, which **inlines `process.env.*` at build time**. On
deploy platforms that inject env at **container start** (Coolify/Docker — our standard), the
Edge bundle sees `NEXTAUTH_SECRET` as `undefined`. So **any secret-based session verification
in Edge fails** (`getToken` can't decode) → **every protected page redirects to /login even when
logged in**. (Verified empirically — same class as the JWT_SECRET Edge/Node split.) Only
`NEXT_PUBLIC_*` vars are baked at build time; secrets are not.

**Rule: do all cryptographic session verification in the Node runtime, never in Edge.**

### 7.3 Page gating — Node server-component layout (PRIMARY)

Gate protected pages with `getServerSession` in a **server-component layout** (Node runtime —
reads the runtime secret correctly), redirecting unauthenticated users. The current request
path is read from the **`x-pathname`** header that the middleware injects (§7.4) — App Router
SSR does NOT populate `x-invoke-path` / `x-pathname` on its own.

```typescript
// src/app/(protected)/layout.tsx  (or each protected segment's layout)
import { redirect } from 'next/navigation';
import { headers } from 'next/headers';
import { getServerSession } from 'next-auth';
import { authOptions } from '@/app/api/auth/[...nextauth]/route';

export default async function ProtectedLayout({ children }: { children: React.ReactNode }) {
  const session = await getServerSession(authOptions);
  if (!session) {
    const h = headers();
    // Read the middleware-injected x-pathname FIRST (§7.4). x-invoke-path is a legacy
    // fallback only — App Router SSR never sets it, but Pages Router did.
    const path = h.get('x-pathname') || h.get('x-invoke-path') || '/';
    redirect(`/login?redirect=${encodeURIComponent(path)}`);
  }
  return <>{children}</>;
}
```

> 🔴 **Ticket #1997 — layout.tsx WITHOUT a sibling page.tsx returns 404 before the guard runs.**
> When you add `src/app/<seg>/layout.tsx` to gate a route prefix, Next.js does NOT render the
> route unless **`src/app/<seg>/page.tsx` also exists**. Without it, the framework returns its
> generic `This page could not be found.` page BEFORE the layout component executes — so the
> auth guard never has a chance to redirect. The 404 is identical for authenticated and
> unauthenticated users; users hit a dead-end with no path to `/login`.
>
> **Rule:** every `layout.tsx` you add for auth gating MUST be accompanied by a `page.tsx` in
> the same directory in the SAME commit. If the route has no real content (the prefix is just
> a redirect target), use the minimum stub:
>
> ```tsx
> // src/app/<seg>/page.tsx — minimal stub so the layout guard can execute
> import { redirect } from 'next/navigation';
> export default function Page() { redirect('/'); }
> ```
>
> **Pre-commit audit:**
> ```bash
> for f in $(git diff --name-only --diff-filter=A | grep -E 'src/app/.*/layout\.tsx$'); do
>   dir=$(dirname "$f")
>   [ -f "$dir/page.tsx" ] || echo "❌ $f added without $dir/page.tsx — route will 404 before guard runs (Ticket #1997)"
> done
> ```

### 7.4 Middleware MUST inject `x-pathname` (MANDATORY — Ticket #1995)

> 🔴 **Ticket #1995:** Eight protected layouts (`/dashboard`, `/mypage`, `/inquiries`,
> `/facilities`, `/elderly`, `/interviews`, `/residents`, `/care-plans`) read the request path
> via `headers().get('x-invoke-path') || headers().get('x-pathname')`. **Neither header is
> populated by Next.js App Router SSR** — Pages Router used to set `x-invoke-path`, App Router
> does not, and `x-pathname` is not a Next.js convention at all. So the path always fell
> through to the `|| '/'` default, and every protected route redirected to
> `/login?redirect=%2F`. After a successful login the user was bounced to the homepage instead
> of the original destination — the entire `?redirect=` round-trip was broken.

**Rules:**
1. The middleware MUST attach an `x-pathname` request header to every protected request — App
   Router layouts can read it via `headers().get('x-pathname')`. Use
   `NextResponse.next({ request: { headers } })` to **forward modified request headers** to
   the route handler / RSC. Plain `response.headers.set(...)` only changes the *response*
   headers and won't reach the layout.
2. Add bare protected paths AND their subtrees to the matcher. **Next.js 16's `path-to-regexp`
   v8 stopped matching `/dashboard` against the pattern `/dashboard/:path*`** (zero segments
   no longer match `:path*`). The matcher needs both `'/dashboard'` and `'/dashboard/:path*'`,
   otherwise `/dashboard` itself escapes the middleware.
3. The layout's path-resolution order is **`x-pathname` first, `x-invoke-path` second (legacy
   Pages Router fallback), `'/'` last**. Don't read `x-invoke-path` first — it's never set in
   App Router and treating it as primary masks middleware bugs.
4. The Edge middleware does a **cookie-PRESENCE check only** (no decode, no secret — secret-based
   verification fails in Edge per §7.2); real enforcement lives in the Node layout/API. Do **NOT**
   `export { default } from 'next-auth/middleware'` (fails to build on Next 15/16; Next 16 renames
   `middleware` → `proxy`); write the function explicitly as shown here.
5. 🔴 **Ticket #2446 (regression):** an unrelated `middleware.ts` edit (e.g. adding/renaming RBAC
   checks) dropped the `url.searchParams.set('redirect', pathname + search)` line below, so the
   unauthenticated redirect became a bare `/login` with no post-login destination — every deep
   link silently landed users on the homepage after login. **Any time you touch `middleware.ts`
   for a reason unrelated to the redirect flow, verify this line (or the `redirect`/`callbackUrl`
   param §7.7's `LoginClient.tsx` reads) is still present** — it's easy to delete by accident
   while restructuring the function, and nothing fails loudly when it's missing.

```typescript
// ✅ CORRECT: src/middleware.ts — inject x-pathname so layouts can read it
import { NextResponse, type NextRequest } from 'next/server';

const PROTECTED = ['/dashboard', '/mypage', '/inquiries', '/facilities'];
const COOKIES = ['next-auth.session-token', '__Secure-next-auth.session-token'];

export function middleware(req: NextRequest) {
  const { pathname, search } = req.nextUrl;
  const protectedHit = PROTECTED.some((p) => pathname === p || pathname.startsWith(`${p}/`));

  // ALWAYS attach x-pathname — the layout uses it for redirect param even when authenticated.
  const requestHeaders = new Headers(req.headers);
  requestHeaders.set('x-pathname', pathname + search);

  if (protectedHit && !COOKIES.some((c) => req.cookies.has(c))) {
    const url = new URL('/login', req.url);
    url.searchParams.set('redirect', pathname + search);
    return NextResponse.redirect(url);
  }
  return NextResponse.next({ request: { headers: requestHeaders } });   // ← forward to RSC
}

export const config = {
  matcher: [
    // Bare paths AND subtrees — Next.js 16 path-to-regexp v8 requires both (Ticket #1995)
    '/dashboard', '/dashboard/:path*',
    '/mypage',    '/mypage/:path*',
    '/inquiries', '/inquiries/:path*',
    '/facilities','/facilities/:path*',
  ],
};

// ❌ WRONG (Ticket #1995a): no x-pathname injected → layout always redirects to /login?redirect=%2F
return NextResponse.next();   // request headers not forwarded; layout sees no path

// ❌ WRONG (Ticket #1995b): matcher misses the bare path on Next.js 16
matcher: ['/dashboard/:path*']   // /dashboard itself bypasses the middleware
```

**Regression test (`src/test/middleware.test.ts`):**
```ts
import { middleware } from '@/middleware';

for (const path of ['/dashboard', '/mypage', '/inquiries', '/facilities']) {
  const req = new NextRequest(new URL(`http://localhost${path}`));
  const res = middleware(req);
  // 1. Unauthenticated → redirects to /login?redirect=<encoded path including search>
  expect(res.headers.get('location')).toBe(`http://localhost/login?redirect=${encodeURIComponent(path)}`);
  // 2. Authenticated → x-pathname is forwarded to the RSC
  req.cookies.set('__Secure-next-auth.session-token', 'x');
  const ok = middleware(req);
  expect(ok.headers.get('x-middleware-request-x-pathname')).toBe(path);
}
```

### 7.5 `next.config.ts` redirects() runs BEFORE middleware — audit them when adding auth (MANDATORY — Ticket #1996)

> 🔴 **Ticket #1996:** `/elderly` and `/interviews` were supposed to redirect to `/login` for
> unauthenticated users (auth boundary via middleware + layout). Instead they redirected to
> the homepage `/` with no indication that auth was required. Root cause: stale
> `next.config.ts` redirects (`{ source: '/elderly', destination: '/', permanent: true }`,
> same for `/interviews`) added in earlier tickets (#1893 / #1936) for a different reason had
> never been removed. **Next.js evaluates `next.config.ts` `redirects()` BEFORE middleware**,
> so the auth boundary was bypassed and unauthenticated users were silently dumped on the
> public landing. The same redirects also broke the layout's `?redirect=` param for
> authenticated users who bookmarked `/elderly`.

**Rules whenever you add a `layout.tsx` auth guard to a route prefix `<seg>`:**

1. **Audit `next.config.ts` `redirects()` for `<seg>` BEFORE writing the guard.** Any rule with
   `source: '/<seg>'` (or a wildcard catching `<seg>`) will pre-empt the middleware AND the
   layout — the guard you're about to write will never run for those paths.
2. **For "redirect authenticated users to home" semantics**, move the redirect into a
   server-component `page.tsx` inside the guarded prefix — the layout's auth guard runs first
   (redirects unauthenticated → `/login`), then `page.tsx` runs for authenticated users and
   redirects them to `/`. This preserves the auth boundary AND the bookmark-compatibility
   behaviour of the original `next.config.ts` redirect.
   ```tsx
   // src/app/elderly/page.tsx — runs only AFTER the layout's auth guard passes
   import { redirect } from 'next/navigation';
   export default function ElderlyIndex() { redirect('/'); }
   ```
3. **Delete the `next.config.ts` entry in the SAME commit** as the layout.tsx addition. Leaving
   both in place means the redirect wins and the guard is dead code.

**Order of evaluation in Next.js** (memorise — it's the source of three different bug classes
this codebase has hit):

```
next.config.ts redirects()           ← runs first; can pre-empt EVERYTHING below
        ↓ (no match)
next.config.ts rewrites/headers
        ↓
middleware.ts                         ← presence-check redirect, x-pathname injection
        ↓
src/app/<seg>/layout.tsx              ← getServerSession() auth guard
        ↓
src/app/<seg>/page.tsx                ← only renders after layout guard passes
```

**Pre-commit audit** when adding `src/app/<seg>/layout.tsx`:
```bash
# Confirm no next.config.ts redirect would pre-empt the new guard
rg -n "source:\s*['\"]/${seg}\b" next.config.ts \
  && echo "❌ next.config.ts has a redirect for /${seg} — delete it in this commit (Ticket #1996)"
```
Also run §7.3's audit (the `page.tsx`-sibling check, Ticket #1997) — both checks apply any
time you add a `layout.tsx` auth guard.

### 7.6 `/login` MUST auto-redirect already-signed-in users (MANDATORY — Ticket #1989)

> 🔴 **Ticket #1989:** A logged-in user hitting `/login` directly (typed in address bar,
> stale browser history, or follow-up after `signOut` from a tab where session cookie is
> already restored elsewhere) saw the full login screen — including the social buttons that
> would silently re-sign them in. The login page MUST mirror the protected layouts' guard
> in reverse: if a session exists, redirect immediately.

**Convert `/login` into a server component** that reads the session and forwards `?redirect=`
to the originally-requested protected path:

```typescript
// src/app/login/page.tsx — server component
import { getServerSession } from 'next-auth';
import { redirect } from 'next/navigation';
import { authOptions } from '@/app/api/auth/[...nextauth]/route';
import LoginClient from './LoginClient';

type SearchParams = { redirect?: string };

export default async function LoginPage({ searchParams }: { searchParams?: SearchParams }) {
  const session = await getServerSession(authOptions);
  if (session) {
    const target = searchParams?.redirect && searchParams.redirect.startsWith('/')
      ? searchParams.redirect    // accept only same-origin relative paths
      : '/';
    redirect(target);
  }
  return <LoginClient />;        // ← actual login UI extracted to a client component
}
```

**Rules:**
- Extract the client-side login UI (buttons, signIn() handlers) into a sibling `LoginClient.tsx`
  with `'use client'` — the page itself stays a server component so the session check runs
  before any HTML is sent.
- **Whitelist the `?redirect=` target** — accept only relative paths starting with `/`. NEVER
  pass external URLs into `redirect()` or you have an open-redirect vulnerability.
- `searchParams.redirect` may be `undefined`, an empty string, or an array (multiple
  `?redirect=` query params). Treat anything that isn't a non-empty string starting with `/`
  as "no target" and fall back to `/`.

### 7.7 Cross-origin sign-in (NEXTAUTH_URL mismatch) — Ticket #1987

> 🔴 **Ticket #1987:** When a user hits the app via a host that does NOT match `NEXTAUTH_URL`
> (e.g., the direct dev IP `http://13.192.236.136:3080` while `NEXTAUTH_URL` is
> `https://minnanocare-jp-dev.dev.jan2s.ai`), clicking Google/LINE buttons silently failed.
> NextAuth's CSRF token is issued against the `NEXTAUTH_URL` host; the cross-origin POST
> failed CSRF validation; NextAuth fell back to `pages.signIn` (`/login`) without ever
> redirecting to Google/LINE. From the user's view: button click → flash → back on login page.
> **The error is silent — there is no console log, no toast, no redirect-back error param.**

**Fix pattern (client-side):**

1. Expose the canonical origin to the client via a `NEXT_PUBLIC_NEXTAUTH_URL` env var (mirror
   of `NEXTAUTH_URL`; `NEXT_PUBLIC_*` is needed because secrets are not visible to client JS).
2. On click, compare `window.location.origin` against `NEXT_PUBLIC_NEXTAUTH_URL`. If they
   match → call `signIn(provider)` directly. If they don't → `window.location.href` to the
   canonical origin's `/login?signin=<provider>[&redirect=...]`, and a `useEffect` on the
   canonical-origin login page auto-fires `signIn()` once the query param is seen.

```typescript
// src/app/login/LoginClient.tsx
'use client';
import { signIn } from 'next-auth/react';
import { useEffect } from 'react';
import { useSearchParams } from 'next/navigation';

function canonicalOrigin(): string | null {
  const raw = process.env.NEXT_PUBLIC_NEXTAUTH_URL;
  if (!raw) return null;
  try { return new URL(raw).origin; } catch { return null; }
}
function isOnCanonicalOrigin(): boolean {
  const c = canonicalOrigin();
  return c !== null && typeof window !== 'undefined' && window.location.origin === c;
}

export default function LoginClient() {
  const sp = useSearchParams();

  // After a cross-origin bounce, auto-fire signIn() on the canonical origin
  useEffect(() => {
    const provider = sp?.get('signin');
    if (!provider || !['google', 'line'].includes(provider)) return;
    if (!isOnCanonicalOrigin()) return;                       // defensive — never loop
    const redirect = sp.get('redirect') ?? '/';
    signIn(provider, { callbackUrl: redirect });
  }, [sp]);

  const onSocial = (provider: 'google' | 'line') => {
    const canonical = canonicalOrigin();
    if (!canonical || isOnCanonicalOrigin()) {                // same origin OR no env → direct
      signIn(provider, { callbackUrl: sp?.get('redirect') ?? '/' });
      return;
    }
    // Cross-origin → bounce to canonical origin's /login with ?signin= to auto-fire there
    const url = new URL('/login', canonical);
    url.searchParams.set('signin', provider);
    const r = sp?.get('redirect');
    if (r) url.searchParams.set('redirect', r);
    window.location.href = url.toString();
  };

  return (
    <>
      <button data-testid="login-google" onClick={() => onSocial('google')}>Googleでログイン</button>
      <button data-testid="login-line"   onClick={() => onSocial('line')}>LINEでログイン</button>
    </>
  );
}
```

**Rules:**
- ALL deploys that may be reached via multiple hostnames (direct IP for testing, canonical
  domain for users) MUST set both `NEXTAUTH_URL` (server) and `NEXT_PUBLIC_NEXTAUTH_URL`
  (client) to the canonical origin. They are mirrors — never drift.
- The `?signin=<provider>` auto-fire path is the entire reason the bounce works without an
  extra click. Do not skip the useEffect.
- Gracefully degrade: if `NEXT_PUBLIC_NEXTAUTH_URL` is unset/malformed, fall back to direct
  `signIn()` so local dev (no env set) still works.
- Whitelist the provider name in the `useEffect` (`['google', 'line']`) so a poisoned
  `?signin=` cannot trigger a phantom signIn for an unregistered provider.
- The cross-origin signIn problem CANNOT be fixed by adding `trustHost` to NextAuth alone —
  CSRF still requires same-origin cookies; the bounce-to-canonical-then-auto-fire is the only
  reliable pattern.

---

### 7.8 Deleting legacy auth routes = sweep ALL fetchers in the SAME commit (MANDATORY — Ticket #1992)

> 🔴 **Ticket #1992:** During the OAuth migration, `src/app/api/auth/me/route.ts` was deleted because `useSession()` now provides the user. The landing page (`src/app/page.tsx`) still called `fetch('/api/auth/me')` in a `useEffect`. NextAuth's catch-all `/api/auth/*` intercepted the deleted path and returned `400 Bad Request: 'Error: This action with HTTP GET is not supported by NextAuth.js'` — on **every single page load**. The `/login` page worked (it called `/api/auth/session`), so a casual "click around the app" did NOT surface the regression; only the home page did. A separate page (`/facilities/[id]`) had the same `fetch('/api/auth/me')` and was also broken silently.

**MANDATORY when deleting any legacy auth endpoint** (`/api/auth/me`, `/api/auth/login`, `/api/auth/logout`, custom JWT routes) **in the same migration PR that introduces NextAuth:**

1. **Grep every caller across the entire repo BEFORE deleting the route.** Both `src/app/**/*` AND `src/components/**/*` AND `src/lib/**/*` AND tests:
   ```bash
   for route in '/api/auth/me' '/api/auth/login' '/api/auth/logout'; do
     echo "=== $route ==="
     rg -n "fetch\([^)]*['\"]${route}['\"]" src/
     rg -n "['\"]${route}['\"]"             src/test/
   done
   ```
   Every match must be addressed — converted to `useSession()` / `signIn()` / `signOut()` — in the SAME PR as the route deletion. A "sweep in next sprint" plan ships as a 400-per-load production regression.
2. **NextAuth's catch-all `/api/auth/[...nextauth]/route.ts` INTERCEPTS deleted sibling paths.** A `fetch('/api/auth/me')` against the new app does NOT 404 — it returns NextAuth's 400 error page, which looks like a routing problem but is actually a "you forgot to update this caller" problem. The 400 happens for EVERY caller that wasn't migrated; it's not a single root cause.
3. **Replacement patterns** (apply mechanically — these are the only three legacy routes the migration needs to clear):

   | Deleted route | Replace with |
   |---------------|--------------|
   | `fetch('/api/auth/me')` returning `{ user }` | `const { data: session } = useSession();` then read `session?.user` |
   | `fetch('/api/auth/login', { method: 'POST', body: {…} })` | `signIn(provider, { callbackUrl })` (provider buttons), or remove the form entirely if password login is being dropped |
   | `fetch('/api/auth/logout', { method: 'POST' })` | `signOut({ redirect: false }) → router.refresh() → router.push('/')` (§6.1) |
4. **If the legacy route's response shape is the same as a non-auth endpoint that still exists, switch the fetch URL** instead of re-architecting the caller. Ticket #1992's secondary fix flipped `fetch('/api/auth/me')` to `fetch('/api/user/me')` in `/facilities/[id]/page.tsx` because the comment-ownership logic only needed `{ id, role }` and the `/api/user/me` shape matched 1:1 — far cheaper than converting that path to `useSession()`.
5. **Regression test (per page)** — every page that previously called the deleted route MUST get a jsdom test that mounts the page and asserts the deleted URL is NOT fetched:
   ```ts
   const fetchSpy = jest.spyOn(global, 'fetch');
   render(<HomePage />);
   await waitFor(() => expect(fetchSpy).toHaveBeenCalled());
   for (const call of fetchSpy.mock.calls) {
     const url = String(call[0]);
     expect(url).not.toBe('/api/auth/me');
     expect(url).not.toBe('/api/auth/login');
     expect(url).not.toBe('/api/auth/logout');
   }
   ```
   Without this, the next refactor that re-introduces a stale `fetch('/api/auth/me')` (from a copy-pasted template, or a stale comment) ships as a regression.
6. **Update stale comments referencing deleted routes.** A comment like `// AppShell calls /api/auth/me to fetch user info` is itself a future-regression risk — the next maintainer reads it and re-introduces the call.

**Pre-merge audit:** before merging the OAuth migration PR, run the grep from step 1 — expected result is zero matches in `src/app/`, `src/components/`, `src/lib/`. Matches in `src/test/` are allowed only if they exercise the *new* behaviour (e.g., asserting the deleted route is NOT called).

---

## 7b. Brownfield migration (replacing an existing custom auth)

When a project already has custom auth (its own JWT cookie, middleware, `requireSession`-style
guards), migrating to NextAuth means more than adding login — but you usually do **NOT** rewrite
every route.

### 7b.1 ⭐ Prefer the seam: swap the session SOURCE, not every consumer

If the app reads the session through a **single abstraction** (e.g. `lib/session.ts` exporting
`getSessionFromRequest()` / `requireSession()` that dozens of routes call), migrate by
**reimplementing that one function's internals** to read the NextAuth session, returning the
**same payload shape** the consumers already expect. Then every downstream guard and every
role check keeps working untouched.

```typescript
// lib/session.ts — internals now source from NextAuth; the exported API is unchanged.
import { getToken } from 'next-auth/jwt';
import type { NextRequest } from 'next/server';

export async function getSessionFromRequest(request: NextRequest | Request) {
  const token = await getToken({ req: request as NextRequest, secret: process.env.NEXTAUTH_SECRET });
  if (!token) return null;
  // Map NextAuth token → the existing payload shape the app already consumes.
  return {
    sub: token.userId as number,
    email: (token.email as string) ?? null,
    name: (token.name as string) ?? null,
    role: 'user',            // default for self-signup; preserve the app's role field
  };
}
// requireSession(), unauthorizedResponse(), and all 40+ callers stay as-is.
```

This turns a 100+ file refactor into a handful of files (the session lib + login route +
middleware). **Inventory first** (`grep` for the guard function) to confirm there is exactly one
seam and that nothing reads the raw cookie/JWT directly outside it; only fall back to per-route
`getServerSession` migration (7.1) for call sites that bypass the seam.

### 7b.2 Remaining migration points

- **Page gating** (7.3): preserve the exact protected path prefixes, but enforce in a Node
  server-component layout (`getServerSession`); any Edge middleware is presence-only (no secret).
- **Login redirect flow**: keep the `?redirect=` round-trip via `signIn(provider, { callbackUrl })`.
- **Token revocation now works out of the box**: with the database session strategy (§3, §5),
  `signOut()` deletes the `user_sessions` row, so server-side revocation, force-logout, and
  password-change kill are native — no separate blacklist table needed. (Legacy JWT-strategy
  projects had to reimplement this; you do not.)
- **Roles/claims**: default the role for social-signup users inside the seam (above) so the
  existing role reads keep working; don't leave dangling reads.
- Remove the old login/session-issuing code (custom `signJwt`, password login) only after the new
  gate covers every entry point.

---

## 8. Callback URLs (register in provider consoles)

NextAuth's callback path is fixed as `/api/auth/callback/{provider}`. Register the full URL
(origin = `NEXTAUTH_URL`) in each console:

| Provider | Callback URL | Console |
|----------|--------------|---------|
| Google | `{NEXTAUTH_URL}/api/auth/callback/google` | https://console.cloud.google.com/apis/credentials |
| LINE | `{NEXTAUTH_URL}/api/auth/callback/line` | https://developers.line.biz/console/ (LINE Login channel) |
| Kakao | `{NEXTAUTH_URL}/api/auth/callback/kakao` | https://developers.kakao.com/ (내 애플리케이션 → 카카오 로그인 → Redirect URI) |

- Local dev: `http://localhost:3000/api/auth/callback/{provider}`.
- Multiple redirect URIs may be registered per provider (local + deployed) — add both.
- **LINE notes**: `clientId`=Channel ID, `clientSecret`=Channel Secret. Email is only returned
  if the channel has the email permission approved; `user.email` may be `null` — never assume
  it is present.
- **Kakao notes**: `clientId`=**REST API 키** (NOT the JavaScript/Admin key), `clientSecret`=Client Secret
  (Kakao Login → 보안 → Client Secret 활성화 후 발급 — optional on Kakao's side but keep it set so the
  `if (KAKAO_CLIENT_ID && KAKAO_CLIENT_SECRET)` guard in §3 enables the provider). Enable **카카오 로그인**
  and activate the 동의항목 (닉네임; `account_email` needs a 비즈 앱 + user consent). `user.email` may be
  `null` (email not consented / not a business app) — never assume it is present, same as LINE.

---

## 9. TypeScript type extensions

```typescript
// src/types/next-auth.d.ts
import 'next-auth';
declare module 'next-auth' {
  interface Session { user: { id?: number; name?: string | null; email?: string | null; image?: string | null }; provider?: string; }
}
declare module 'next-auth/jwt' {
  interface JWT { userId?: number; provider?: string; }
}
```

---

## 10. Testing (mock NextAuth)

```typescript
// src/test/setup.ts
jest.mock('next-auth/react', () => ({
  useSession: jest.fn(() => ({ data: null, status: 'unauthenticated' })),
  signIn: jest.fn(),
  signOut: jest.fn(),
  SessionProvider: ({ children }: { children: React.ReactNode }) => children,
}));
```

Authenticated state in a test:

```typescript
import { useSession } from 'next-auth/react';
(useSession as jest.Mock).mockReturnValue({
  data: { user: { id: 1, name: 'Test User', email: 'test@example.com' }, expires: '2099-01-01' },
  status: 'authenticated',
});
```

---

## 11. Email / Password Authentication (parallel to OAuth)

> 🔵 **CANONICAL.** Email/password login is added **alongside** Google/LINE on the SAME
> `users` and `user_sessions` tables and the SAME NextAuth session cookie. After a successful
> password login, the user is indistinguishable from an OAuth user — `getServerSession`,
> every §7 guard, and `signOut()` all work unchanged. Only ADD email/password where the
> product needs it; OAuth-only projects skip this section entirely.

### 11.0 🔴 Core structural constraint — DO NOT use `CredentialsProvider`

> 🔴 **This is the single most important rule in §11.** NextAuth v4's `CredentialsProvider`
> **forces the JWT session strategy** (`session.strategy` is silently overridden to `'jwt'`
> for credential logins). Our standard MANDATES the **database** strategy (§Overview — immediate
> server-side revocation for PII/compliance). The two are mutually exclusive. Therefore:

- **NEVER add `CredentialsProvider` to §3's `providers[]`.** It would split the app into two
  incompatible session models (OAuth=DB rows, password=JWT) — `signOut()` revocation, "log out
  all devices", and force-logout would silently stop working for password users.
- **This holds even if the provider is env-gated / opt-in / "only for E2E testing" (Ticket
  #3223).** A Browser Test agent blocked by an OAuth-only login page was "fixed" by adding a
  `CredentialsProvider` that only activates when `E2E_TEST_LOGIN_ENABLED` etc. are all set —
  reasoning that default-off makes it safe. It does not: the strategy-forcing behavior triggers
  on the provider's mere **presence** in `providers[]` the moment the gate is true in any live
  deployment, silently reissuing every session in that environment (OAuth included) under JWT,
  not just the test session. There is no gating condition that makes `CredentialsProvider` safe
  to add. An OAuth-only app's missing non-OAuth/E2E login path must be closed with the §11.5
  session-seam route handler below — see `web_dev_guide.md` Part 143 for the full pattern.
- **Instead, own the password surface in plain Next.js route handlers** under
  `/api/auth/password/*`. They verify the password themselves and then **mint a `user_sessions`
  row + set the NextAuth session cookie directly** (§11.5). The existing §5 adapter's
  `getSessionAndUser` reads that row on every request — so a password session resolves
  **identically** to an OAuth session. One session model, one cookie, one revocation path.
- `/api/auth/[...nextauth]/route.ts` (§3) is **unchanged** except the one-line `email_verified`
  addition in `upsertUser` (§11.2).

### 11.1 Dependencies

> ✅ **PRE-BUILT in the template — `nodemailer` (`^7.0.0`) + `@types/nodemailer` are already in
> `jang2su-prototype`'s `package.json` (#2168 fix baked in).** For a project cloned from the
> current template you do NOT need to add them. Only add them (below) if they are genuinely
> absent from `package.json` (older project predating the boilerplate).

Add to `package.json` if absent (do NOT run `npm install`; edit the file only — see Web Dev Guide
on keeping `package-lock.json` in sync):

```json
{
  "dependencies": { "nodemailer": "^7.0.0" },
  "devDependencies": { "@types/nodemailer": "^6.4.0" }
}
```

> 🔴 **`nodemailer` is a REAL runtime dependency — it MUST be in `package.json` `dependencies`
> (Ticket #2168).** Do NOT treat it as "optional" and load it only via a lazy
> `require('nodemailer')` without adding the dependency. The deploy pipeline runs `npm install` /
> `npm ci`, so a `require('nodemailer')` with no matching dependency throws **`MODULE_NOT_FOUND`
> at runtime** — and because `lib/email.ts` catches send errors (so a mail outage can't break
> signup), the failure is **silent**: signup returns 200, the user sees "code sent", but **no mail
> is ever delivered**. Use a top-level `import nodemailer from 'nodemailer'` (§11.4) backed by the
> dependency above. If `next-auth` warns about an optional peer (it currently wants
> `nodemailer@^7`), bump to the version it requests rather than removing the dependency.

Password hashing uses Node's built-in `crypto` (no `bcrypt` / `argon2` — avoids native-build
failures in the Nixpacks/Docker pipeline).

### 11.2 Schema — extend `users`, add `auth_tokens` (in `lib/db.ts` `_doInit()`)

A password account is just a `users` row with **`provider = 'password'`** and
**`provider_id` = the normalized email** (lowercased, trimmed). The existing
`UNIQUE KEY uniq_provider_account (provider, provider_id)` then guarantees one password
account per email for free. Add these to `_doInit()` AFTER the §4.1 `CREATE TABLE users`:

```sql
-- Idempotent column adds (run every boot; harmless if columns already exist).
-- `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` is MariaDB-only — MySQL throws. Per the Web Dev
-- Guide migration rules: wrap EACH ALTER in its OWN try-catch and ignore `ER_DUP_FIELDNAME`
-- (Ticket #1635). Do NOT chain multiple ALTERs in one try block — a duplicate-column error on
-- the first would skip the rest (Ticket #1509).
ALTER TABLE users ADD COLUMN password_hash         VARCHAR(255) NULL;
ALTER TABLE users ADD COLUMN email_verified        TINYINT NOT NULL DEFAULT 0;
ALTER TABLE users ADD COLUMN failed_login_attempts INT     NOT NULL DEFAULT 0;
ALTER TABLE users ADD COLUMN locked_until          DATETIME NULL;

-- Single-use, expiring tokens for email-verify + password-reset. The raw token lives ONLY
-- in the emailed link; the DB stores its sha256 so a DB leak can't be replayed.
CREATE TABLE IF NOT EXISTS auth_tokens (
  token_hash CHAR(64)    PRIMARY KEY,        -- sha256(raw token), hex
  user_id    INT         NOT NULL,
  type       VARCHAR(20) NOT NULL,           -- 'verify_email' | 'reset_password'
  expires    DATETIME    NOT NULL,
  used_at    DATETIME    NULL,               -- set on consume → single-use
  created_at DATETIME    DEFAULT CURRENT_TIMESTAMP,
  INDEX idx_user_type (user_id, type),
  INDEX idx_expires (expires)
)
```

**`email_verified` semantics:** it gates **password** login only (§11.7 login). OAuth users
never hit the password path, so set their rows to verified — patch §3's `upsertUser` INSERT to
include `email_verified = 1`:

```sql
INSERT INTO users (provider, provider_id, email, name, image, email_verified)
  VALUES (?, ?, ?, ?, ?, 1)                       -- OAuth identities are provider-authenticated
ON DUPLICATE KEY UPDATE
  email = VALUES(email), image = VALUES(image),   -- name intentionally excluded — see §3 note (Ticket #2594)
  updated_at = CURRENT_TIMESTAMP;
```

> ⚠️ Do NOT confuse this app-level `users.email_verified` (TINYINT, our gate) with the
> AdapterUser's `emailVerified: null` field in §5 `rowToUser` (a NextAuth-internal `Date|null`
> we don't use). They are unrelated — leave `rowToUser` as-is.

### 11.3 Password hashing — `src/lib/password.ts` (scrypt)

> ✅ **PRE-BUILT in the template — DO NOT recreate.** `src/lib/password.ts` already exists in
> `jang2su-prototype` (the verified minnanocare implementation, with the #1848 Buffer-salt fix
> baked in). Just `import { hashPassword, verifyPassword } from '@/lib/password'`. The block
> below is the reference contract — only fall back to creating it if the file is genuinely
> absent (older project predating the boilerplate).

```typescript
// src/lib/password.ts
import { scrypt, randomBytes, timingSafeEqual } from 'crypto';
import { promisify } from 'util';

const scryptAsync = promisify(scrypt);
const KEYLEN = 64;

/** Returns "scrypt$<saltHex>$<hashHex>" — self-describing, salt embedded. */
export async function hashPassword(password: string): Promise<string> {
  const salt = randomBytes(16);                                    // Buffer — see ⚠️ below
  const derived = (await scryptAsync(password, salt, KEYLEN)) as Buffer;
  return `scrypt$${salt.toString('hex')}$${derived.toString('hex')}`;
}

export async function verifyPassword(password: string, stored: string): Promise<boolean> {
  const [scheme, saltHex, hashHex] = (stored ?? '').split('$');
  if (scheme !== 'scrypt' || !saltHex || !hashHex) return false;
  const salt = Buffer.from(saltHex, 'hex');                        // Buffer — see ⚠️ below
  const expected = Buffer.from(hashHex, 'hex');
  const derived = (await scryptAsync(password, salt, KEYLEN)) as Buffer;
  return derived.length === expected.length && timingSafeEqual(derived, expected);  // constant-time
}
```

> ⚠️ **Recurring bug (Ticket #1848):** the scrypt `salt` argument MUST be a **Buffer**, not a
> hex string. Passing the hex string makes scrypt derive over the *string bytes* of the hex,
> so `verifyPassword` (which Buffer-decodes the salt) computes a different key and **every
> login fails**. Always `randomBytes()` / `Buffer.from(hex, 'hex')` for the salt.

### 11.4 Email sending — `src/lib/email.ts` (provider-agnostic SMTP)

Email is sent over **plain SMTP via nodemailer** — provider-agnostic. **Resend is the default
provider** and needs no special code: it speaks SMTP (`smtp.resend.com:465`, user `resend`,
pass = the Resend API key). Switching a high-volume project to SES later is an **env-only**
change (zero code). All config is env vars; **if SMTP is unconfigured the sender degrades
gracefully (logs + returns `disabled`) instead of throwing** — so a project without mail set up
still builds and runs (OAuth login keeps working; only password-verify/reset mails are skipped).

| Env var | Example (Resend) | Notes |
|---------|------------------|-------|
| `SMTP_HOST` | `smtp.resend.com` | unset → sender disabled (graceful) |
| `SMTP_PORT` | `465` | `465` ⇒ implicit TLS; `587` ⇒ STARTTLS |
| `SMTP_SECURE` | `true` | **injected by the platform** (`true` when port=465, else `false`). The transport MUST honor it — see 🔴 below |
| `SMTP_USER` | `resend` | Resend's fixed SMTP username |
| `SMTP_PASS` | `re_xxx` (API key) | the Resend API key |
| `SMTP_FROM` | `no-reply@<verified-domain>` | MUST be on a Resend-verified domain |

> **Campaign / bulk mail (Resend Broadcasts) uses a different env pair** — `RESEND_API_KEY` +
> `CRM_MAIL_FROM`, over REST, not SMTP. See `campaign_mail_guide.md`.

> 🔴 **Recurring bug — `secure` must match the port (Ticket #2165).** Resend's port **465 requires
> implicit TLS** (`secure: true`). If the transport sets `secure: false` on port 465 (e.g. by reading a
> `SMTP_SECURE` env that was never set, defaulting to false), the TLS handshake fails and **every send
> throws** — caught silently, so signup "succeeds" but **no mail is delivered**. Derive `secure` from
> BOTH the injected `SMTP_SECURE` and the port, never from one optional source alone:
> `const secure = process.env.SMTP_SECURE === 'true' || Number(process.env.SMTP_PORT) === 465;`

```typescript
// src/lib/email.ts
import nodemailer from 'nodemailer';   // 🔴 MUST be a real package.json dependency (§11.1) —
                                       //    a lazy require() without the dep → runtime MODULE_NOT_FOUND (#2168)
import { logger } from '@/utils/logger';

export interface SendResult { ok: boolean; disabled?: boolean; rateLimited?: boolean; }

function getTransport() {
  const { SMTP_HOST, SMTP_PORT, SMTP_SECURE, SMTP_USER, SMTP_PASS } = process.env;
  if (!SMTP_HOST || !SMTP_PORT) return null;                       // graceful disable
  const port = Number(SMTP_PORT);
  // 🔴 secure MUST be true for port 465 (implicit TLS) — see note above. Honor the
  // injected SMTP_SECURE, and fall back to the port so it's correct even if unset.
  const secure = SMTP_SECURE === 'true' || port === 465;          // 465=implicit TLS, 587=STARTTLS
  return nodemailer.createTransport({
    host: SMTP_HOST,
    port,
    secure,
    auth: SMTP_USER && SMTP_PASS ? { user: SMTP_USER, pass: SMTP_PASS } : undefined,
  });
}

export async function sendEmail(to: string, subject: string, html: string): Promise<SendResult> {
  const transport = getTransport();
  if (!transport) {
    logger.warn(`[EMAIL_DISABLED] SMTP not configured — skipped "${subject}" to ${to}`);
    return { ok: false, disabled: true };
  }
  try {
    await transport.sendMail({ from: process.env.SMTP_FROM ?? 'no-reply@example.com', to, subject, html });
    return { ok: true };
  } catch (e) {
    const msg = e instanceof Error ? e.message : String(e);
    // Fixed grep marker for rate-limit detection (memory: 3-layer detection, layer 2).
    const rateLimited = /\b(rate|quota|429|too many|limit)\b/i.test(msg);
    logger.error(`[EMAIL_SEND_FAILED]${rateLimited ? '[RATE_LIMIT]' : ''} "${subject}" to ${to}: ${msg}`);
    return { ok: false, rateLimited };
  }
}
```

> 🟢 **Rate-limit detection (3 layers, memory plan):** ① Resend dashboard/usage-alert mails
> (zero code, primary). ② the fixed `[EMAIL_SEND_FAILED][RATE_LIMIT]` log marker above
> (grep-detectable). ③ (optional) an `email_send_failures` counter table for auto-response.
> Layers ①+② are sufficient for normal operation. Resend free tier = 3,000/mo, 100/day; a
> single project exceeding 100/day is the only case that needs Pro ($20) or SES — an env swap.

### 11.5 🔴 The session seam — mint a NextAuth session cookie directly

This is what lets a hand-rolled password login share the OAuth session model. After verifying
the password, **insert a `user_sessions` row and set the exact cookie NextAuth's database
strategy uses** — then `getSessionAndUser` (§5) resolves it on the next request with zero
NextAuth involvement.

> 🔴 **Tickets #2199 → #2443 → #2444 → #2445 (CRITICAL — this bug keeps recurring, read the
> whole chain before touching cookie logic):** dev apps behind this factory are reachable via
> **two different protocols at the same time** — a plain-HTTP IP:port (`http://13.x.x.x:3080`,
> used by Browser Test / internal QA) **and** a VPN-only HTTPS custom domain
> (`https://{sub}.dev.jan2s.ai`). Every attempt to pick the `Secure`/`__Secure-` cookie
> attribute from a **single static source** broke one of the two paths:
> 1. `NEXTAUTH_URL.startsWith('https://')` (#2199) — wrong whenever the access URL and
>    `NEXTAUTH_URL` disagree (the IP:port case, since `NEXTAUTH_URL` is always the https domain).
> 2. `COOKIE_SECURE` env var with no auto-injection (#2443/#2444) — either the deploy pipeline
>    forgets to set it (defaults `false` → HTTPS domain leaks session tokens over non-Secure
>    cookies, a real security regression) or it's pinned `true` (→ browsers silently drop
>    `Secure`/`__Host-` cookies on the plain-HTTP IP:port, breaking OAuth/Browser-Test login
>    entirely — confirmed via `cookiesInBrowser: []`).
> 3. `COOKIE_SECURE` falling back to `NEXTAUTH_URL` protocol when unset (#2444's fix) — better,
>    but still a **static, deploy-time** decision; it cannot be correct for both access paths on
>    the *same running instance* at once.
>
> **The only correct fix (#2445): derive `Secure`-ness per request from the actual request
> protocol (`x-forwarded-proto`, set by the Traefik/ALB proxy), never from an env var or
> `NEXTAUTH_URL`.** This works because both access paths terminate at the same proxy, which sets
> `x-forwarded-proto` accurately for whichever path the browser used. Treat everything below as
> the canonical pattern — do not reintroduce `COOKIE_SECURE`/`NEXTAUTH_URL`-based branching.

```typescript
// src/lib/auth/cookieSecure.ts
/**
 * Per-request Secure/__Secure- decision. Reads x-forwarded-proto ONLY — no NEXTAUTH_URL
 * fallback, no env var. Missing/unknown header → false (fail to non-Secure, never to a Secure
 * cookie a browser might silently drop — see Ticket #2445).
 */
export function isRequestSecure(headers: Headers): boolean {
  return headers.get('x-forwarded-proto') === 'https';
}

export function sessionCookieName(secure: boolean): string {
  return secure ? '__Secure-next-auth.session-token' : 'next-auth.session-token';
}
```

```typescript
// src/lib/auth/password-session.ts
import { randomBytes } from 'crypto';
import { getPool } from '@/lib/db';
import { sessionCookieName } from '@/lib/auth/cookieSecure';

const SESSION_MAX_AGE_S = 30 * 24 * 3600;   // mirror NextAuth's default 30-day session

/** Create a DB session row and return the Set-Cookie header value for the login response.
 *  `secure` MUST come from `isRequestSecure(req.headers)` in the calling route — never hardcode. */
export async function createPasswordSession(userId: number, secure: boolean): Promise<string> {
  const sessionToken = randomBytes(32).toString('hex');           // opaque PK; high entropy
  const expires = new Date(Date.now() + SESSION_MAX_AGE_S * 1000);
  const pool = getPool();
  // Single active session: delete any pre-existing sessions for this user BEFORE inserting.
  // Mirrors the adapter's createSession (Ticket #2402 — account-switch session leak).
  await pool.execute(`DELETE FROM user_sessions WHERE user_id = ?`, [userId]);
  await pool.execute(
    `INSERT INTO user_sessions (session_token, user_id, expires) VALUES (?, ?, ?)`,
    [sessionToken, userId, expires],
  );
  // Returns the Set-Cookie header value; login route sets it on the response:
  //   const cookie = await createPasswordSession(userId, isRequestSecure(req.headers));
  //   return NextResponse.json({ ok: true }, { headers: { 'Set-Cookie': cookie } });
  return buildSessionCookie(sessionToken, secure);
}

/** Build the Set-Cookie string for the login response header. */
export function buildSessionCookie(sessionToken: string, secure: boolean): string {
  const expires = new Date(Date.now() + SESSION_MAX_AGE_S * 1000);
  const attrs = [
    `${sessionCookieName(secure)}=${sessionToken}`,
    'Path=/',
    'HttpOnly',
    'SameSite=Lax',
    `Max-Age=${SESSION_MAX_AGE_S}`,
    `Expires=${expires.toUTCString()}`,
  ];
  if (secure) attrs.push('Secure');
  return attrs.join('; ');
}
```

**ALSO REQUIRED — `authOptions` must be request-scoped, not a static module export:**

NextAuth's own `cookies.sessionToken` decides the `Secure` flag/name it reads. Since that must
now vary per-request (same instance, two access paths), `authOptions` can no longer be a single
static object built once at module load — build it from a `secure` flag, and resolve that flag
fresh on every request via `next/headers`:

```typescript
// src/lib/auth/authOptions.ts
import { headers } from 'next/headers';
import { isRequestSecure, sessionCookieName } from '@/lib/auth/cookieSecure';

export function buildAuthOptions(secure: boolean): AuthOptions {
  return {
    // ... providers, adapter, callbacks ...
    cookies: {
      sessionToken: {
        name: sessionCookieName(secure),   // ← MUST match password-session.ts's `secure` input
        options: {
          httpOnly: true,
          sameSite: 'lax' as const,
          path: '/',
          secure,
        },
      },
    },
  };
}

/** Use this in every real request path (API routes, Server Components). */
export function getRequestAuthOptions(): AuthOptions {
  return buildAuthOptions(isRequestSecure(headers()));
}

/** Static fallback — tests and non-request contexts ONLY. Never call in a request handler. */
export const authOptions: AuthOptions = buildAuthOptions(false);
```

```typescript
// src/app/api/auth/[...nextauth]/route.ts — NextAuth v4's dynamic-options pattern so the
// cookie Secure flag/name is computed per-request, not once at module load
import NextAuth from 'next-auth';
import { getRequestAuthOptions } from '@/lib/auth/authOptions';

const handler = (req: Request, ctx: { params: { nextauth: string[] } }) =>
  NextAuth(req as any, ctx as any, getRequestAuthOptions());

export { handler as GET, handler as POST };
```

Every `getServerSession(authOptions)` call site — API routes AND Server Component pages —
must import `getRequestAuthOptions()` and call `getServerSession(getRequestAuthOptions())`
instead of importing the static `authOptions`. Same for `middleware.ts`:

```typescript
// src/middleware.ts
import { isRequestSecure } from '@/lib/auth/cookieSecure';

const token = await getToken({ req, secureCookie: isRequestSecure(req.headers) });
```

**Why this is safe and complete:**
- `getSessionAndUser(sessionToken)` (§5) JOINs `user_sessions`→`users` exactly as for OAuth, so
  the §3 `session` callback runs and `session.user.id` is populated identically.
- `signOut()` deletes the `user_sessions` row → revocation, "log out all devices", and §6.1's
  `router.refresh()` cache-eviction all work for password sessions with **no extra code**.
- The request-protocol check works identically for both access paths on the same instance —
  no per-environment env var to set, forget, or get wrong.
- §7.4's middleware presence-checks **both** cookie names (`next-auth.session-token` and
  `__Secure-next-auth.session-token`), so it remains unaffected either way.

**Regression test** — assert `isRequestSecure(headers)` returns `true` only when
`x-forwarded-proto: https` is present, `false` for `http`/missing/any other value. Assert
`sessionCookieName(true/false)` returns the matching prefix, and that the login route's
`Set-Cookie` name always equals what `getRequestAuthOptions()` would read back for the same
request (build a `Headers` fixture once, pass it through both).

**Coolify env vars**: `NEXTAUTH_SECRET` / `NEXTAUTH_URL` are already covered in §1's table — the
only addition here is a scope clarification: `NEXTAUTH_URL` drives OAuth callback URL
construction ONLY; it does NOT determine cookie Secure-ness or naming (that's
`isRequestSecure()`'s job, above). **`COOKIE_SECURE` is deprecated — do not add it back** (see
the ticket chain above for why every attempt at a static/env-derived Secure flag broke one of
the two access paths).

### 11.6 CSRF — `assertSameOrigin` on every password POST (fail-closed)

The `/api/auth/password/*` routes are state-changing POSTs not covered by NextAuth's built-in
CSRF token. Guard each with an Origin/Referer check against `NEXTAUTH_URL`, **rejecting when the
Origin is absent** (fail-closed):

> ✅ **PRE-BUILT in the template — DO NOT recreate.** `src/lib/auth/csrf.ts` already exists in
> `jang2su-prototype`. The shipped version also derives the expected origin from the forwarded
> host headers (so same-origin requests on the direct container IP:port still pass) and throws a
> `CsrfError` instead of returning a boolean — call `assertSameOrigin(req)` as the first
> statement of every password POST handler (it throws on mismatch; catch → 403). The block below
> is the reference contract; only recreate if the file is absent.

```typescript
// src/lib/auth/csrf.ts
export function assertSameOrigin(req: Request): boolean {
  const expected = (() => { try { return new URL(process.env.NEXTAUTH_URL!).origin; } catch { return null; } })();
  if (!expected) return true;                                      // local dev w/o NEXTAUTH_URL → allow
  const origin = req.headers.get('origin')
    ?? (req.headers.get('referer') ? new URL(req.headers.get('referer')!).origin : null);
  return origin === expected;                                      // missing origin on https → reject
}
```

> 🔴 **Never add a per-route CSRF exemption — especially not for `/api/auth/login` (MANDATORY).**
> A real ticket chain did exactly this and had to be reverted: a boot-time misconfiguration
> (`APP_ORIGIN`/`NEXTAUTH_URL` unset in a deployed env) made `assertSameOrigin` fail-closed on
> every request including login, which a Browser Test correctly reported as "login blocked". The
> WRONG fix was adding a `CSRF_EXEMPT_PATHS` list containing `/api/auth/login` to
> `src/middleware.ts` and deleting `assertSameOrigin`/`CsrfError` handling from the login route —
> this reopens CSRF-based credential submission on the one route attackers care about most. The
> CORRECT fix (and the one that stayed in the codebase) is **boot-time fail-fast validation**: at
> startup (`src/instrumentation.ts` `register()`), assert the origin env var is actually
> configured and `process.exit(1)` if not when `NODE_ENV=production`. That way a misconfigured
> deployment never comes up at all, instead of coming up with a hole in it. If you encounter an
> "Origin mismatch" / CSRF-blocked report on login, logout, or any auth route: fix the
> misconfiguration or add boot-time validation, never carve out an exemption path. Same rule
> applies to any other state-changing route (logout, password reset, etc.) — CSRF protection must
> be uniform across every POST that changes state, with zero path-based carve-outs.
>
> 🔴 **Never leak the `CsrfError` diagnostic message into the HTTP response body (MANDATORY).**
> `assertSameOrigin`'s internal reasoning (e.g. the literal string `"Origin mismatch"`) is a
> debugging detail, not user-facing text — a real ticket had the login page render this raw
> English string directly in the Korean UI because a route's catch block put `error.message`
> straight into the JSON response. Every route that catches `CsrfError` must respond with a fixed,
> generic public message (e.g. a `CSRF_RESPONSE_MESSAGE` constant such as `'서버 오류가 발생했습니다.'`)
> — never `error.message`, never the exception's own text — and the frontend must branch on HTTP
> status code, not render the response `message` field verbatim. Apply this to every route that
> calls `assertSameOrigin` (login, logout, password reset, and any nurse/admin state-changing
> route), not just the one a report happens to name — grep the repo for `CsrfError`/
> `assertSameOrigin` callers and fix all of them together, not just the reported route.

### 11.7 Routes (`src/app/api/auth/password/*`)

All routes: `export const runtime = 'nodejs'` (scrypt + cookies need Node), `assertSameOrigin`
first, normalize email = `email.trim().toLowerCase()`, enforce the **password policy** on any
new password (signup / reset / change), **validated server-side (not just in the UI)**: **min 12
chars** (NIST SP 800-63B; no composition rules) **AND reject known-breached passwords** via the
PRE-BUILT `import { isBreachedPassword } from '@/lib/auth/breached-password'` (HIBP k-anonymity —
sends only the SHA-1 prefix, fail-open on API outage, already in the template; **do NOT recreate
it**). Max length is not part of the policy — only cap extreme input (e.g. 1024 chars) to avoid a
scrypt-hashing DoS. Below are the contracts + the non-obvious security rules; implement each as a
`route.ts` with a `POST` handler. `DUMMY_HASH` (used in the `login` row below) is any precomputed
`hashPassword('…')` constant — `login` verifies against it on an unknown-email attempt so response
timing can't distinguish "no such account" from "wrong password".

| Route | Body | Behaviour & security rules |
|-------|------|----------------------------|
| `signup` | `{email,password,name}` | Validate (min 12 + `isBreachedPassword` reject), then branch on the existing account by email — **never collapse "exists" into one case** (Ticket #2167): **(a) Absent** → `hashPassword`, INSERT user (`email_verified=0`), issue a `verify_email` token, email it, proceed to the verify step. **(b) Exists & `email_verified=1`** → do NOT modify the row; "already registered" (generic 200 + a "you already have an account / sign in or reset" mail for enumeration-safety, or a 409 message if the product reveals existence). **(c) 🔴 Exists & `email_verified=0`** → **NEVER dead-end the unverified account**: re-hash the submitted password onto the row, re-issue the `verify_email` token (respect the resend cooldown), email it, and continue to the verify step **exactly like a fresh signup**. An unverified account that returns 409 can never be verified, logged into, or recovered — the user is stuck forever. |
| `login` | `{email,password}` | **Lockout first**: if `locked_until > now` → generic 401 ("이메일 또는 비밀번호가 올바르지 않습니다"). Fetch user; if missing, still run `verifyPassword(password, DUMMY_HASH)` to equalize timing, then the same generic 401. On wrong password → `failed_login_attempts++`; at ≥5 set `locked_until = now + 15min`; generic 401. **Only after the password is correct**, check `email_verified` — if 0, return a distinct "이메일 인증이 필요합니다" (safe: requires the correct password). On success → reset `failed_login_attempts=0, locked_until=NULL`, `createPasswordSession(user_id)` (§11.5), 200. |
| `verify-email` | `{token}` | sha256 the token, look up `auth_tokens` (`type='verify_email'`, `used_at IS NULL`, `expires>now`). Set `users.email_verified=1`, mark token `used_at=now` (single-use) in one transaction. Generic result; invalid/expired → 400. |
| `resend-verification` | `{email}` | **Cooldown** (§11.8). If an unverified password user exists, issue a fresh `verify_email` token + mail. **Generic 200 always** (enumeration). |
| `forgot` | `{email}` | **Cooldown** (§11.8). If a password user exists, issue a `reset_password` token (expiry **1h**) + mail the reset link. **Generic 200 always**. |
| `reset` | `{token,password}` | Consume a `reset_password` token (single-use, unexpired). `hashPassword`, update `password_hash`, reset lock fields. **Revoke ALL sessions**: `DELETE FROM user_sessions WHERE user_id=?` (a reset implies possible compromise). Do NOT auto-login — redirect to `/login`. |
| `change` | `{currentPassword,newPassword}` | **Requires an authenticated session** (`getServerSession`). `verifyPassword(currentPassword)`; on success update hash and **revoke OTHER sessions** — `DELETE FROM user_sessions WHERE user_id=? AND session_token<>?` (current cookie) so the user stays logged in here but every other device is killed. |

Token TTLs: `verify_email` = **24h**, `reset_password` = **1h**. Raw token = `randomBytes(32).toString('hex')`; store `sha256(raw)`; put the raw only in the link
`{NEXTAUTH_URL}/verify-email?token=<raw>` / `/reset-password?token=<raw>`.

> 🔴 **Tickets #2721, #2722, #2725, #2726 (CODE REVIEW chain, referencing prior #2695) — `reset`/`change`/`verify-email` password writes MUST be ownership-scoped and transactional, not "verify token, then separately trust a user_id":**
> 1. **Derive `user_id` from the token lookup itself, never from a request body/param.** `reset`'s handler must get `user_id` from the `auth_tokens` row matched by `sha256(token)`, and the subsequent `UPDATE users SET password_hash=? WHERE id=?` must use THAT `user_id` — never a client-supplied one. This is what "OTP-verification binding to the specific request that submitted the password" means in practice: the password being set and the token being consumed must be tied together by one lookup, not verified as two independently-trusted facts (e.g. "token is valid" + "here is the user_id to update", passed separately) that could be mismatched by a bug or a malicious request.
> 2. **Check `affectedRows` (or the equivalent) on every `password_hash`/`auth_tokens.used_at` write and treat 0 as failure, not success.** A `token_hash`/`used_at IS NULL`/`expires > NOW()` WHERE clause that matches zero rows (already consumed, expired, or forged) must return the same generic error the route returns for "invalid token" — do not proceed to report success, and do not run the password UPDATE at all if the token consume affected 0 rows.
> 3. **Consume the token and update the password in the same transaction.** `UPDATE auth_tokens SET used_at=NOW() WHERE token_hash=? AND used_at IS NULL AND expires>NOW()` and `UPDATE users SET password_hash=? WHERE id=<token's user_id>` must both commit or both roll back — a partial success (token consumed but password unchanged, or vice versa) leaves the account in an inconsistent, unrecoverable-without-support state.
> 4. **Error responses stay generic** (consistent with §11.8's enumeration-resistance rule) — an invalid/expired/already-used token and a genuinely malformed request should not be distinguishable from the response, even though the ownership-proof check above is now stricter.

### 11.8 Security rules (summary — all MANDATORY)

Full detail for each of these lives in §11.7's route table and its preamble — this is a
cross-cutting audit view, one line per property, spanning the routes that implement it:

- **Enumeration resistance:** `signup` / `login` / `forgot` / `resend-verification` all return a
  generic response that can't distinguish "account exists" from "it doesn't" (see each route's
  row in §11.7 for the exact response and the `DUMMY_HASH` timing-equalization detail).
- **Lockout:** see §11.7's `login` row (5 attempts → 15-minute `locked_until`, reset on success).
- **Password policy:** see §11.7's preamble (min 12 chars, breached-password rejection via
  `isBreachedPassword`, server-side validated, length-capped against scrypt DoS).
- **Session policy on credential change:** see §11.7's `reset` (revoke **ALL** sessions) and
  `change` (revoke **all but the current** session) rows.
- **Send cooldown (mail-bomb / quota protection):** for `forgot` + `resend-verification`,
  refuse to issue a new token if an **unexpired token of that type was created < 60s ago**
  (stateless — query `auth_tokens` by `user_id`+`type`, no extra table). Optionally add a
  per-IP counter for a second layer.
- **CSRF:** `assertSameOrigin` (§11.6), fail-closed, on every password POST.
- **OAuth + password with the same email = SEPARATE accounts by default** — consistent with
  §3.1's security stance (an unverified-email collision must never silently merge identities).
  A password row is `(provider='password', provider_id=email)`; a Google row is
  `(provider='google', provider_id=<google sub>)` — different `UNIQUE` keys, two rows. Linking
  them is an explicit, separately-verified future feature, never automatic.

### 11.9 UI

Extend the §7.7 `LoginClient` with an email/password form (the social buttons stay). Keep the
page a server component (§7.6) so the already-signed-in redirect still runs.

```typescript
// inside src/app/login/LoginClient.tsx — add alongside the social buttons
async function passwordLogin(email: string, password: string) {
  const res = await fetch('/api/auth/password/login', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password }),
  });
  if (res.ok) { window.location.href = redirectTarget(); return; } // full nav → fresh session cookie read
  // show generic error from res for non-200
}
```

- **Pages to add:** `/signup`, `/forgot-password`, `/reset-password` (reads `?token=`),
  `/verify-email` (reads `?token=`, calls `verify-email`, shows result). All are public; do NOT
  put them behind the §7 guards.
- After a successful password login, navigate with **`window.location.href`** (a full
  navigation) rather than `router.push` — the new session cookie must be read fresh by the
  server on the next request.
- `data-testid`s: `login-email`, `login-password`, `login-submit`, `signup-email`,
  `signup-password`, `signup-submit`, `forgot-email`, `forgot-submit`, `reset-password`,
  `reset-submit`.

### 11.10 Testing

- **Unit (`src/test/`):** `password.ts` round-trip (`hash`→`verify` true; wrong password false;
  tampered/garbage `stored` false — covers the #1848 Buffer-salt regression). `csrf.ts`
  (missing origin on https → false; matching origin → true).
- **Route tests (mock `getPool`):** signup is generic for existing vs new email; login lockout
  after 5 fails; login blocked while `email_verified=0`; reset revokes all sessions; change
  revokes other-but-current. Assert the unknown-email login path still calls `verifyPassword`
  (timing-equalization).
- **Session seam:** after `createPasswordSession`, a `getSessionAndUser` over the inserted token
  returns the user (the OAuth and password paths converge here).
- Email is mocked: `jest.mock('@/lib/email', () => ({ sendEmail: jest.fn().mockResolvedValue({ ok: true }) }))`.

---

## 12. Checklist

- [ ] `next-auth` in `package.json` (no `npm install`)
- [ ] `src/app/api/auth/[...nextauth]/route.ts` with **Google + LINE + Kakao** providers, conditionally registered (`KakaoProvider` is built into `next-auth/providers/kakao` — no extra dependency)
- [ ] Session strategy **`database`** (NOT `jwt`); `adapter: MySQLAdapter()` wired; `signIn` callback upserts user; `session` callback reads from `user` (not `token`); no `jwt` callback
- [ ] `users` AND `user_sessions` tables added to `lib/db.ts` `_doInit()` (no FK)
- [ ] `src/lib/auth/mysql-adapter.ts` implements `getUserByAccount`, `createSession`, `getSessionAndUser`, `updateSession`, `deleteSession` (others are no-op stubs)
- [ ] `SessionProvider` wraps `layout.tsx`; login/logout UI with `data-testid`
- [ ] **Logout handler calls `signOut({ redirect: false }) → router.refresh() → router.push('/')` in that exact order** (§6.1 — Ticket #1998)
- [ ] **`public/sw.js` (if present) caches static assets ONLY — no HTML pages, no RSC payloads; `CACHE_NAME` bumped on any logic change** (§6.2 — Ticket #2003)
- [ ] **`src/app/api/auth/logout/route.ts` exists and expires BOTH cookie names (`next-auth.session-token` + `__Secure-next-auth.session-token`); logout UI calls this endpoint before `signOut()`** (§6.3 — Ticket #2402)
- [ ] **`MySQLAdapter.createSession` DELETEs existing `user_sessions` rows for the same `userId` before INSERT** (§5 — Ticket #2402)
- [ ] **`MySQLAdapter.getSessionAndUser` query includes `AND s.expires > NOW()`** (§5 — Ticket #2405)
- [ ] **`createPasswordSession` DELETEs existing `user_sessions` rows for the same `userId` before INSERT** (§11.5 — Ticket #2402)
- [ ] **Password login route emits `expiredCookieHeaders()` for BOTH cookie names before the new session cookie** (§6.4 — Ticket #2405)
- [ ] **`expiredCookieHeaders()` exported from `password-session.ts` and shared between login and logout routes** (§6.4 — Ticket #2405)
- [ ] **Session reading iterates all present tokens and returns first VALID session** — not first cookie of preferred name (§6.4 — Ticket #2405)
- [ ] **Every `src/app/<seg>/layout.tsx` auth guard has a sibling `src/app/<seg>/page.tsx`** (§7.3 — Ticket #1997)
- [ ] **`middleware.ts` injects `x-pathname` via `NextResponse.next({ request: { headers } })`; matcher lists BOTH bare path AND `:path*` for each protected prefix** (§7.4 — Ticket #1995)
- [ ] **`next.config.ts` `redirects()` audited for the protected prefixes; any conflicting rule removed in the same commit** (§7.5 — Ticket #1996)
- [ ] **`/login` is a server component that redirects logged-in users to `searchParams.redirect` (whitelisted to `/`-prefixed paths) or `/`** (§7.6 — Ticket #1989)
- [ ] **If reachable from non-canonical hosts (direct IP, etc.), `NEXT_PUBLIC_NEXTAUTH_URL` is set AND `LoginClient` bounces non-canonical origins to canonical `/login?signin=<provider>`** (§7.7 — Ticket #1987)
- [ ] Credentials via `process.env` only — no hardcoding, no `.env*` with real keys, no module-level `throw`
- [ ] Callback URLs `{NEXTAUTH_URL}/api/auth/callback/{google,line,kakao}` registered in consoles (Kakao `clientId`=REST API key; `user.email` may be `null` — treat as unverified, never link by email §3.1)
- [ ] `src/types/next-auth.d.ts` type extensions
- [ ] NextAuth mocked in `src/test/setup.ts`; tests cover login UI + protected routes
- [ ] Revocation verified: deleting a `user_sessions` row makes the next protected request 401/redirect (no need to wait for JWT expiry)
- [ ] **Logout cache eviction verified**: login → visit protected page → logout → directly type protected URL → redirected to `/login` (NOT cached authenticated tree) (Tickets #1998 + #2003)

**Email/Password (§11 — only if the product uses email/password login):**

- [ ] **NO `CredentialsProvider`** anywhere — password login is `/api/auth/password/*` route handlers that mint a `user_sessions` row + NextAuth cookie (§11.0, §11.5)
- [ ] `users` extended (`password_hash`, `email_verified`, `failed_login_attempts`, `locked_until`) + `auth_tokens` table in `_doInit()`; OAuth `upsertUser` sets `email_verified = 1` (§11.2)
- [ ] `src/lib/password.ts` scrypt with **Buffer salt** — **PRE-BUILT in template, import don't recreate** (round-trip test covers the #1848 regression) (§11.3)
- [ ] `src/lib/email.ts` provider-agnostic SMTP (Resend via env), **graceful-disable when unset**, `[EMAIL_SEND_FAILED][RATE_LIMIT]` marker (§11.4)
- [ ] **`nodemailer` IS in `package.json` dependencies** (top-level import, NOT a lazy `require` without the dep) — else runtime `MODULE_NOT_FOUND` → mail silently never sends (§11.1, §11.4 — Ticket #2168)
- [ ] **Signup branches existing accounts by `email_verified`**: unverified re-signup **re-issues the OTP and continues to verify** (never 409 dead-ends an unverified account) (§11.7 — Ticket #2167)
- [ ] `src/lib/auth/password-session.ts` mints the cookie with the scheme-correct name (`__Secure-` on https) so `getSessionAndUser` resolves it (§11.5)
- [ ] `assertSameOrigin` (fail-closed) on every password POST — **PRE-BUILT `src/lib/auth/csrf.ts`, import don't recreate** (§11.6)
- [ ] **Password policy: min 12 chars + reject breached via PRE-BUILT `isBreachedPassword` (`src/lib/auth/breached-password.ts`, HIBP, import don't recreate)** on signup / reset / change (§11.7–§11.8)
- [ ] 7 routes: signup / login / verify-email / resend-verification / forgot / reset / change — with enumeration-resistance, lockout (5/15min), the password policy above, reset=revoke-all / change=revoke-others, send-cooldown (§11.7–§11.8)
- [ ] **`reset`/`verify-email` derive `user_id` from the token lookup itself (never a client-supplied id); the token-consume + password/verify UPDATE happen in one transaction; a 0-`affectedRows` token match is treated as failure, not success** (§11.7 — Tickets #2721, #2722, #2725, #2726)
- [ ] `email_verified=0` blocks password login (checked AFTER password is correct); resend supported (§11.7)
- [ ] OAuth + password same email → **separate accounts** (no auto-merge) (§11.8)
- [ ] Public pages `/signup`, `/forgot-password`, `/reset-password`, `/verify-email` (NOT behind §7 guards); successful password login navigates via `window.location.href` (§11.9)
- [ ] Tests: password round-trip, login lockout, unverified-block, reset/change session revocation, session-seam convergence (§11.10)
