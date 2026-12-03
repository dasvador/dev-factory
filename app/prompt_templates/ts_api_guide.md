# TypeScript API Guide (Fastify)

Rules for the `api/` workspace of projects built from the TypeScript template
(`dasvador/project-default-ts`): **SPA + API** (`api/` + `web/`) and **API only** (`api/`).
The server is Fastify 5 + TypeScript (CommonJS), MySQL through `mysql2`, tests with Vitest.

## 1. Layout and pre-built files (import them — do not recreate)

```
api/src/app.ts                     buildApp() — registers every route under /api, serves web/dist if present
api/src/server.ts                  listen on PORT (default 3000) / HOST 0.0.0.0
api/src/routes/health.ts           GET /api/health — PRE-BUILT, do not modify or delete
api/src/lib/db.ts                  getPool() / initDb() / ensureSchema() — tables go in _doInit()
api/src/lib/password.ts            hashPassword / verifyPassword (scrypt)
api/src/lib/auth/csrf.ts           assertSameOrigin(req) for cookie-authenticated state changes
api/src/lib/auth/breached-password.ts  isBreachedPassword (HIBP k-anonymity, fail-open)
api/src/utils/logger.ts            logger.info / warn / error
api/test/*.test.ts                 Vitest — app.inject against buildApp()
```

- **Every API lives under `/api`.** Add a file `api/src/routes/<resource>.ts` exporting
  `async function <resource>Routes(app: FastifyInstance)` and register it inside the `/api`
  block of `buildApp()` (the comment marks the spot). Never register routes outside that block —
  the SPA fallback answers every other GET with `index.html`.
- The deploy runs `npm run build` then `npm start` at the repository root — one process, one
  port. Do not add a second server, a second port, or a process manager.

## 2. Request validation — every route declares a schema (MANDATORY)

Use Fastify's JSON schema on `body`, `params` and `querystring`, with
`additionalProperties: false`, and type the handler with the matching generic:

```ts
app.post<{ Body: { title: string; dueDate?: string } }>('/todos', {
  schema: {
    body: {
      type: 'object',
      required: ['title'],
      additionalProperties: false,
      properties: {
        title: { type: 'string', minLength: 1, maxLength: 200 },
        dueDate: { type: 'string', format: 'date' },
      },
    },
  },
}, async (req, reply) => { /* req.body is validated here */ });
```

- An undeclared field is **rejected with 400**, not dropped: `buildApp` sets
  `ajv: { customOptions: { removeAdditional: false } }`. Keep it — Fastify's default
  (`removeAdditional: true`) silently strips the field and lets the request through. If the
  project's `api/src/app.ts` predates that line, add it.
- Numeric path ids: `params: { type: 'object', properties: { id: { type: 'integer', minimum: 1 } } }`.
- List endpoints take `limit` (default 20, **maximum 100**) and `offset`; never return an
  unbounded table.

## 3. Database

- Get connections only through `getPool()` after `await initDb()`. Create tables in
  `_doInit()` with `CREATE TABLE IF NOT EXISTS …` (and idempotent `ALTER` guarded by an
  `information_schema` check). There is no migration tool — the schema is created lazily, the
  same way as the Next.js template.
- **Never hardcode or default the schema name** — it comes from `DB_NAME` only (see the comment
  in `db.ts`; a hardcoded name once made a derived project write into its parent's DB).
- Parameterized queries only (`?` placeholders). Never build SQL from request values with
  string concatenation — for dynamic `ORDER BY`, map the request value through a fixed allowlist.
- Multi-statement writes: `const conn = await getPool().getConnection()`, `beginTransaction`,
  `commit`, `rollback` in `catch`, and `conn.release()` in `finally`.
- `DATE` columns come back as `'YYYY-MM-DD'` strings (`dateStrings: ['DATE']`) — keep it that way.
- `utf8mb4` everywhere.

## 4. Responses and errors

- JSON bodies, camelCase field names, ISO-8601 timestamps.
- Errors are `{ "error": "<message for the client>" }` with the right status: 400 validation,
  401 not signed in, 403 not allowed, 404 not found, 409 conflict. Unexpected errors → 500 with a
  generic message; log the detail with `logger.error(...)`. Never send a stack trace or SQL error
  text to the client.
- Return 404 for another user's resource rather than 403 when existence itself is private.

## 5. Authentication (only when the ticket asks for it)

- Passwords: `hashPassword` / `verifyPassword` from `lib/password.ts`; reject breached
  passwords on sign-up with `isBreachedPassword`.
- Browser sessions (SPA + API): an opaque random session id in an **httpOnly, Secure (except
  plain-http dev), SameSite=Lax** cookie, sessions stored in a table with an expiry. Add
  `@fastify/cookie` for this. Call `assertSameOrigin(req)` first in every cookie-authenticated
  POST/PUT/PATCH/DELETE handler (catch `CsrfError` → 403).
- Mobile clients (a Flutter app connected to this API): a bearer token in the
  `Authorization` header, stored hashed server-side, with an expiry. Token-authenticated
  requests need no CSRF check.
- Put the auth check in a Fastify `preHandler` shared by the protected routes — not copied into
  each handler.
- Never put secrets in code or in responses. Configuration comes from environment variables;
  the deploy injects `PORT`, `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`.

## 6. Cache policy

Do NOT add any caching layer (Redis, in-memory caches, response caching) unless the ticket
explicitly asks for it. Read from the database directly.

## 7. CORS

The SPA is served by this same server (same origin) and a native Flutter app does not need
CORS — so do not enable CORS. If a ticket needs another web origin, allow exactly that origin.

## 8. Tests and build (must pass before you finish)

- The test runner is **Vitest** (already configured). The Jest / `next/jest` setup in the unit
  test guide is for Next.js projects — do not add Jest, `jest.config.*` or `@types/jest` here.
- Test routes through `buildApp({ webDist: null })` and `app.inject(...)`; mock `../src/lib/db`
  with `vi.mock` for unit tests. Close every app in `afterEach`.
- Run at the repository root: `npm run build` (TypeScript must compile — `tsc` errors fail the
  deploy) and `npm test`.
