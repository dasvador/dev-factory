# AI API Development Guide

## 🚨 CRITICAL: Do NOT use `openai` npm package in Next.js projects

**When developing features that require an AI API, use the OpenAI API via direct `fetch` calls.**

**The `openai` npm package causes 404 errors in Next.js production builds.**

### Root Cause

The `openai` npm package uses Node.js-specific internals (native HTTP agent, filesystem shims) that webpack cannot properly bundle in Next.js production mode. During dependency tracing, internal shim modules (`openai/_shims/agent.mjs`) are missing, causing the route handler to crash silently at runtime — resulting in 404 instead of a proper error.

**Symptoms**:
- `npm run dev` (local) → works fine (TypeScript compiles on-the-fly, no webpack bundling)
- `npm run build` + `npm run start` (production) → API Route returns 404 (route crashes silently)
- `output: "standalone"` mode makes it worse (dependency tracing misses more files)
- Build succeeds, route appears in `routes-manifest.json`, but runtime cannot load the handler

**Known Issues**:
- https://github.com/openai/openai-node/issues/296 — Module not found: Can't resolve 'openai/_shims/agent.mjs'
- https://github.com/openai/openai-node/issues/203 — Next.js compatibility issues
- https://github.com/vercel/next.js/discussions/43776 — Works locally, 404 in production
- https://github.com/vercel/next.js/issues/49283 — Standalone mode 404

### Why `fetch` is better than `serverExternalPackages`

| | serverExternalPackages | fetch direct call |
|---|---|---|
| Dependencies | openai package required | None |
| Bundle size | openai + sub-dependencies included | 0 |
| Compatibility risk | Can break again on openai version updates | None |
| Code complexity | Same | Same (fetch is a few lines) |
| standalone mode | Requires node_modules copy | No issues |

### Solution

Use `fetch` to call OpenAI API directly — no npm package needed.

```
❌ BANNED:  import OpenAI from 'openai'
❌ BANNED:  npm install openai
❌ BANNED:  Adding openai to dependencies/devDependencies
✅ USE:     fetch('https://api.openai.com/v1/chat/completions', ...)
```

**If `openai` package already exists in the project**:
```bash
npm uninstall openai
```
Then replace all `import OpenAI from 'openai'` with direct `fetch` calls.

---

## 🔴 CRITICAL - Graceful Degradation for Missing OPENAI_API_KEY (MANDATORY)

> 🔴 **Recurring Bug (Ticket #1152):** The OpenAI API route returned HTTP 503 when `OPENAI_API_KEY` was missing. This triggered frontend error UI and retry loops instead of graceful degradation. **Missing API key is NOT a server error** — it is expected behavior in environments where AI features are disabled.

**Rules:**
1. **Missing `OPENAI_API_KEY` = return HTTP 200 with `{ choices: [] }`** (NOT 503)
2. **Use `logger.debug`** (not `warn` or `error`) — avoid log noise in production
3. **Frontend must handle empty `choices` array gracefully** — show "AI feature unavailable" or disable the feature, NOT error UI
4. **Same pattern as all optional env vars** — see `web_dev_guide.md` Graceful Degradation section

---

## ⚠️ Security Rules by Project Type

### 🔴 Web Projects (Next.js / React)

**Strictly Prohibited**: Calling the OpenAI API directly from frontend code

**Required Architecture**:
```
React Frontend → Own Backend API Route → OpenAI API (via fetch)
                (No API key)            (API key from env var)
```

**Frontend Example**:
```javascript
// ✅ Correct: Call your own backend API
async function generateContent(prompt) {
  const response = await fetch('/api/openai', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ messages: [{ role: 'user', content: prompt }] })
  });
  return await response.json();
}
```

**Next.js API Route Example** (Backend — uses fetch, NOT openai package):
```typescript
// src/app/api/openai/route.ts
import { NextRequest, NextResponse } from "next/server";
import { logger } from "@/utils/logger";
export const dynamic = "force-dynamic";

export async function POST(request: NextRequest) {
  const apiKey = process.env.OPENAI_API_KEY;
  if (!apiKey) {
    // ✅ Graceful degradation (see "Graceful Degradation for Missing OPENAI_API_KEY" above)
    logger.debug("OPENAI_API_KEY not configured");
    return NextResponse.json({ choices: [] });
  }

  // ✅ MANDATORY (Ticket #2441) — see "Every OpenAI fetch() call MUST have an AbortController
  // timeout" below for the full rule; this route may also be called as a fan-out target
  // (once per item from the frontend/another route).
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 9000);

  try {
    const body = await request.json();
    const res = await fetch("https://api.openai.com/v1/chat/completions", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Authorization": `Bearer ${apiKey}`,
      },
      body: JSON.stringify({
        model: body.model || "gpt-4o-mini",
        messages: body.messages,
        temperature: body.temperature ?? 0.7,
        max_tokens: body.max_tokens ?? 4000,
      }),
      signal: controller.signal,
    });

    if (!res.ok) {
      const error = await res.json().catch(() => ({ error: res.statusText }));
      return NextResponse.json(error, { status: res.status });
    }

    const data = await res.json();
    return NextResponse.json(data);
  } catch (error) {
    // ✅ Use instanceof Error check for consistent error serialization
    // AbortError (timeout) lands here too — return a 504 so the caller can distinguish
    // "OpenAI took too long" from a generic 500 and apply its own fallback.
    const timedOut = error instanceof Error && error.name === "AbortError";
    if (error instanceof Error) {
      logger.warn("OpenAI API request failed", error);
    } else {
      logger.warn(`OpenAI API request failed: ${String(error)}`);
    }
    return NextResponse.json(
      { error: timedOut ? "OpenAI request timed out" : "Internal server error" },
      { status: timedOut ? 504 : 500 },
    );
  } finally {
    clearTimeout(timeout);
  }
}
```

---

## 🔴 CRITICAL - Proxy Message Length Limit (MANDATORY)

> 🔴 **Recurring Bug (Ticket #1715):** The `/api/openai` proxy rejected messages with `content.length > 10000` and returned HTTP 400. When the frontend prompt grew past this arbitrary ceiling (e.g., adding new rules/guidelines), every AI call started failing even though the real OpenAI request was still well under model token limits. Making matters worse, the frontend error parser assumed `e.error` was always an object with `.message`, so the string error body `"Message content too long"` surfaced as a blank / `"API error"` toast.

**Rules for `/api/openai`-style proxy routes:**

1. **Set the length cap at 30,000 chars minimum** — a single prompt can legitimately exceed 10,000 chars once rule lists, JSON schemas, or few-shot examples are injected. Use `30000` (or model-appropriate value) to avoid tripping on normal growth:
   ```typescript
   // ✅ CORRECT: 30,000 char limit + echoed in the error message
   const MAX_MESSAGE_LENGTH = 30000;
   for (const msg of body.messages ?? []) {
     if (typeof msg?.content === 'string' && msg.content.length > MAX_MESSAGE_LENGTH) {
       return NextResponse.json(
         { error: `Message content too long (max ${MAX_MESSAGE_LENGTH} chars)` },
         { status: 400 },
       );
     }
   }

   // ❌ WRONG: arbitrary 10,000 cap with a hard-coded error string
   if (msg.content.length > 10000) {
     return NextResponse.json({ error: 'Message content too long' }, { status: 400 });
   }
   ```
2. **Never hard-code a length that disagrees with the error message** — if the limit changes, update both the check and the user-facing string in the same edit. The error MUST state the actual limit (so guide-compliant callers can adjust).
3. **If the upstream model has a hard input-token limit**, size the char cap so that `char_cap × ~4 chars/token` stays under the model's input window (e.g., gpt-4o-mini: 128K tokens → ~500K chars, so 30K is very conservative). Do not use arbitrary round numbers "because they feel safe."
4. **Prefer upstream error surfacing** — if the length check is only a guardrail, let OpenAI's real 400 bubble up via the existing `if (!res.ok)` branch rather than pre-rejecting. Pre-rejection is useful only to prevent obvious runaway prompts.

**Frontend error parsing for `/api/openai` responses — MANDATORY fallback chain:**

> Proxy routes can return `{ error: { message: "..." } }` (object), `{ error: "..." }` (string — used by the length-check branch above), or neither on network failure. A single-arm parser that only reads `e.error?.message` swallows the string form and displays `"API error"`.

```javascript
// ✅ CORRECT: Three-step fallback covers object, string, and missing-error cases
const res = await fetch('/api/openai', { method: 'POST', body: JSON.stringify(payload) });
if (!res.ok) {
  const e = await res.json().catch(() => ({}));
  throw new Error(e.error?.message || e.error || 'API error');
}

// ❌ WRONG: drops the string-error branch — user sees 'API error' with no real cause
throw new Error(e.error?.message || 'API error');
```

**Checklist for AI-proxy length handling:**
- [ ] Proxy allows at least 30,000 chars per message (or a documented model-specific value)
- [ ] Error response echoes the actual char limit (not a stale number)
- [ ] Frontend error parser handles both `e.error.message` (object) and `e.error` (string)
- [ ] Test added that sends a 30,000-char message and asserts 200, plus a 30,001-char message asserting 400

---

## 🔴 CRITICAL - Server-Side AI API Calls MUST Retry on Transient Failures (MANDATORY — Ticket #2304)

> 🔴 **Ticket #2304:** `POST /api/elderly/[id]/care-plans/reflect-from-conference` called the AI API once and immediately returned HTTP 500 `AI_PARSE_ERROR` to the client when the AI returned a non-JSON or malformed response. The second attempt (~2 minutes later) succeeded. No retry logic existed — the user was required to manually click the button again just to recover from a transient model response glitch.

**Why this happens:** Reasoning models (`gpt-5`, `o1`, `o3`) and even standard models occasionally return a malformed, truncated, or empty response on the first attempt. Without retries, every such glitch surfaces as a user-visible error requiring a manual retry.

**MANDATORY — wrap the full AI fetch + parse sequence in a retry loop:**

```typescript
// ✅ CORRECT: retry the entire AI call on transient failures
const MAX_AI_RETRIES = 3; // up to 4 total attempts (attempt 0, 1, 2, 3)

async function callAIWithRetry(messages: { role: string; content: string }[]): Promise<Record<string, unknown>> {
  let lastError: Error | null = null;

  for (let attempt = 0; attempt <= MAX_AI_RETRIES; attempt++) {
    if (attempt > 0) {
      // Exponential backoff: 1s, 2s, 3s between retries
      await new Promise(resolve => setTimeout(resolve, attempt * 1000));
    }

    // MANDATORY — see "Every OpenAI fetch() call MUST have an AbortController timeout" below
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 9000); // 8-10s — see rule below

    try {
      const res = await fetch('https://api.openai.com/v1/chat/completions', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Authorization': `Bearer ${process.env.OPENAI_API_KEY}`,
        },
        body: JSON.stringify({ model: 'gpt-5', messages, max_completion_tokens: 4000 }),
        signal: controller.signal,
      });

      // Non-2xx → retry (fetch() does NOT throw on HTTP errors)
      if (!res.ok) {
        lastError = new Error(`AI API returned ${res.status}`);
        continue;
      }

      const data = await res.json();
      const content = data?.choices?.[0]?.message?.content;

      // Empty content → retry
      if (!content) {
        lastError = new Error('AI returned empty content');
        continue;
      }

      // Use defensive JSON parse (see "Defensive JSON.parse" section below)
      return parseAIJson(content);  // throws if both parse attempts fail
    } catch (err) {
      // Network error, AbortError (timeout), OR JSON parse failure → retry
      lastError = err instanceof Error ? err : new Error(String(err));
    } finally {
      clearTimeout(timeout); // always clear — prevents timer leak on the success path
    }
  }

  // All attempts exhausted
  throw lastError ?? new Error('AI_PARSE_ERROR');
}

// ❌ WRONG: no retry — any transient failure surfaces immediately to the user
const res = await fetch('https://api.openai.com/v1/chat/completions', { ... });
const data = await res.json();
const content = data?.choices?.[0]?.message?.content;
const parsed = JSON.parse(content);  // throws on first malformed response → HTTP 500
```

**What to retry:**
- Non-2xx HTTP responses from the AI API (`!res.ok`)
- Empty or missing `choices[0].message.content`
- JSON parse failure (after the two-stage repair attempt — see "Defensive JSON.parse" below)
- Network errors (`fetch()` throws)

**What NOT to retry:**
- `400` from the AI API caused by invalid parameters (wrong model params) — these will fail every time; fix the request, do not retry
- Application logic errors (e.g., missing required fields in the request body)

**Retry constants:**
- `MAX_AI_RETRIES = 3` (4 total attempts) — sufficient for transient model response glitches
- Delay: `attempt * 1000 ms` (0ms before attempt 1, 1s before attempt 2, 2s before attempt 3, 3s before attempt 4)
- Only return `AI_PARSE_ERROR` / rethrow after ALL attempts are exhausted

**This pattern composes with "Defensive JSON.parse":** first try strict `JSON.parse`, then try control-char repair, then if both fail treat as a transient error and retry the entire fetch. The outer retry loop catches the error thrown by `parseAIJson` on both parse attempts failing.

### 🔴 Every OpenAI `fetch()` call MUST have an AbortController timeout — non-negotiable in fan-out code paths, and equally MANDATORY for single one-off calls (MANDATORY — Tickets #2441, #2545)

> 🔴 **Ticket #2441:** `callOpenAI()` in a caregiver-matching route was called **once per caregiver**
> in parallel (`간병인 수만큼 병렬 호출`) with no `AbortController`/timeout on its `fetch()`. Node's
> `fetch` has no default timeout, so whenever OpenAI slowed down, every one of those parallel
> requests hung indefinitely — exhausting the event loop / outbound connections and stalling the
> entire matching flow, even though a cheap `heuristicSuitability` fallback already existed and
> was never reached.

> 🔴 **Ticket #2545 (recurrence — CODE REVIEW, single-call route this time, not fan-out):** A
> `callOpenAi()` helper inside a **single, non-fan-out** route
> (`reflect-to-assessment/route.ts`) still had no `AbortController`/timeout on its
> `fetch('https://api.openai.com/v1/chat/completions', ...)`. Because the surrounding service is
> self-hosted on Coolify/Docker (`export const runtime='nodejs'` + `force-dynamic`), there is no
> platform-enforced function timeout to fall back on — a slow/hung OpenAI response left the request
> handler blocking indefinitely, and under concurrent load this accumulates into connection-pool /
> worker exhaustion. **This is the same bug as #2441 recurring in a route shape the rule's own
> wording ("non-negotiable in fan-out code paths") reads as if it were the primary case** — the
> rule already said "even for quick one-off calls" but the section title and the worked example
> are both fan-out, and that framing is exactly where a reviewer's/implementer's eye slides past a
> single-call route. The absence of a platform timeout on self-hosted deployments makes the rule
> below MORE important for single-call routes, not less.

**Rules:**
- Every server-side `fetch()` to `api.openai.com` (or any external AI API) MUST pass an
  `AbortController.signal` with a `setTimeout(() => controller.abort(), ms)` guard — no exceptions,
  even for "quick" one-off calls. There is no such thing as a fetch that can't hang.
- **Timeout budget**: 8-10s for a single synchronous chat-completion call (see the retry example
  above); scale down further, not up, when the call is one of many issued in parallel (fan-out) —
  a single hung leg should never be allowed to hold up the group longer than the slowest acceptable
  leg. The STT/Whisper implementation later in this guide uses a longer `WHISPER_TIMEOUT_MS`
  because transcription is a single long-running call, not a fan-out — match the timeout to the
  call shape, not a single fixed constant across the whole codebase.
- **Scale the timeout UP (not just down) when a single non-fan-out call generates a large,
  multi-part output** (Ticket #2591): a route that asks the model to generate an entire nested
  structure in one response (e.g. a full plan tree: needs → long-term goals → short-term goals →
  services) produces far more output tokens than a route that fills in a handful of flat fields,
  and needs proportionally more time to stream/complete. Do not reuse the 8-10s single-field
  budget for a whole-tree-generation call — size the timeout to the actual output shape:
  ```typescript
  // ✅ CORRECT: a small number of flat fields → short budget
  const OPENAI_REQUEST_TIMEOUT_MS = 9_000;

  // ✅ CORRECT: whole-tree / multi-section generation in one call → longer budget
  // 이 루트는 트리 전체(니즈→장기목표→단기목표→서비스)를 생성하므로 단일 필드 생성보다
  // 출력량이 훨씬 많아 더 긴 타임아웃이 필요하다.
  const OPENAI_REQUEST_TIMEOUT_MS = 120_000;
  ```
  When bumping a timeout for one route because its output shape is unusually large, **change only
  that route's constant** — do not raise the timeout on sibling routes that generate smaller output
  just because they call the same model, and do not introduce a new timeout on a route that
  previously had none. Each route's timeout should reflect its own output size, not a shared
  default.
- **On timeout/abort, do NOT retry the same fan-out leg** — retrying inside a fan-out multiplies the
  exact connection-exhaustion risk the timeout exists to prevent. Fall back immediately to a
  cheaper deterministic path (e.g. a heuristic scorer) if one exists; only apply the retry-loop
  pattern above to non-fan-out, single-shot calls where a hung leg doesn't compound.
- Always `clearTimeout()` in a `finally` block — an uncleared timer on the success path is a
  resource leak that accumulates under load.
- Test coverage: assert the `fetch` call receives an `AbortSignal`, assert the fallback path is
  taken on abort (not a retry), and assert `clearTimeout` fires on the success path.

**Test coverage (MANDATORY):**
```typescript
describe('AI call retry logic (Ticket #2304)', () => {
  it('succeeds on 2nd attempt when 1st returns non-JSON', async () => {
    mockFetch
      .mockResolvedValueOnce({ ok: true, json: async () => ({ choices: [{ message: { content: 'not json' } }] }) })
      .mockResolvedValueOnce({ ok: true, json: async () => ({ choices: [{ message: { content: '{"ok":true}' } }] }) });
    const result = await callAIWithRetry(messages);
    expect(result).toEqual({ ok: true });
    expect(mockFetch).toHaveBeenCalledTimes(2);
  });

  it('returns error after all retries exhausted', async () => {
    mockFetch.mockResolvedValue({ ok: true, json: async () => ({ choices: [{ message: { content: '' } }] }) });
    await expect(callAIWithRetry(messages)).rejects.toThrow();
    expect(mockFetch).toHaveBeenCalledTimes(4); // MAX_AI_RETRIES + 1
  });

  it('retries on non-2xx HTTP response', async () => {
    mockFetch
      .mockResolvedValueOnce({ ok: false, status: 500 })
      .mockResolvedValueOnce({ ok: true, json: async () => ({ choices: [{ message: { content: '{"result":"ok"}' } }] }) });
    const result = await callAIWithRetry(messages);
    expect(result).toEqual({ result: 'ok' });
  });
});
```

---

## 🔴 CRITICAL - Defensive JSON.parse for AI Responses (MANDATORY)

> 🔴 **Recurring Bug (Ticket #1720, 19 GA-collected errors over 4/29–4/30):** A care-plan generator parsed the OpenAI response with a bare `JSON.parse(content)`. The AI returned JSON whose **string values** contained literal newline characters (`\n` as actual `0x0A` bytes, not the two-character escape `\\n`) inside long-form fields like `issueAnalysis` (200–400 chars). `JSON.parse` rejected these with `"Expected ',' or ']' after array element in JSON at position X"`, the catch block surfaced a generic `"AI 응답 파싱에 실패했습니다"` toast, and the user saw nothing. Same pattern hits any `response_format: json_object` flow when the model emits prose containing real newlines.

**Why this happens:** OpenAI's `response_format: { type: 'json_object' }` does NOT guarantee strict JSON-spec compliance for control characters inside strings. The model frequently emits `0x0A`/`0x0D`/`0x09` bytes verbatim inside string values when the prose it's generating contains line breaks. JSON spec requires those to be escaped (`\n`, `\r`, `\t`); the AI output is technically invalid but extremely common.

**MANDATORY when parsing any AI-returned JSON (OpenAI, Anthropic, etc.) — regardless of `response_format`:**

1. **Two-stage parse with control-char repair as fallback** — never trust `response_format: json_object` to produce strict JSON:
   ```javascript
   // ✅ CORRECT: try strict parse, then repair-and-retry, then surface the failure
   function fixJsonControlChars(str) {
     // State machine — only escape control chars that fall INSIDE string values.
     // Outside strings, control chars are insignificant whitespace.
     let out = '';
     let inString = false;
     let escaped = false;
     for (let i = 0; i < str.length; i++) {
       const ch = str[i];
       if (escaped) { out += ch; escaped = false; continue; }
       if (ch === '\\' && inString) { out += ch; escaped = true; continue; }
       if (ch === '"') { inString = !inString; out += ch; continue; }
       if (inString) {
         if (ch === '\n') { out += '\\n'; continue; }
         if (ch === '\r') { out += '\\r'; continue; }
         if (ch === '\t') { out += '\\t'; continue; }
         // Other control chars (0x00-0x1F): drop or \\u-escape
         const code = ch.charCodeAt(0);
         if (code < 0x20) { out += '\\u' + code.toString(16).padStart(4, '0'); continue; }
       }
       out += ch;
     }
     return out;
   }

   function parseAIJson(rawContent) {
     try {
       return JSON.parse(rawContent);
     } catch (firstErr) {
       try {
         return JSON.parse(fixJsonControlChars(rawContent));
       } catch (secondErr) {
         // Both attempts failed — fire telemetry, surface a clear message
         if (typeof gtag === 'function') {
           gtag('event', 'tool_error', {
             error_type: 'json_parse_error',
             error_message: String(firstErr).slice(0, 200),
           });
         }
         throw new Error('AI 응답을 해석할 수 없습니다. 다시 시도해주세요.');
       }
     }
   }
   ```

2. **Never single-pass parse** — `try { JSON.parse(content) } catch { showError() }` loses 19/19 of the recoverable cases above. The repair step fixes the vast majority because the AI's only deviation is unescaped control chars.

3. **Do NOT use `String.replace(/\n/g, '\\n')` as a shortcut** — that escapes newlines that legitimately appear *outside* strings (between key-value pairs), producing invalid JSON. The state-machine approach is required because it tracks whether the current cursor is inside a string literal.

4. **Always emit a GA4 `tool_error` event with `error_type: 'json_parse_error'`** when both parses fail, so the rate of unrecoverable cases is visible. (Guard with `typeof gtag === 'function'` per `web_dev_guide.md` Part 11.)

5. **Surface a user-facing message that suggests retry**, not the raw `SyntaxError`. The first-error message includes the exact character position, which is meaningless to end users.

**Test coverage (MANDATORY)** — add to `src/test/components/<feature>-json-parse.test.ts` or equivalent:
- Strict valid JSON → returns parsed object
- JSON with literal `\n` inside a string value → returns parsed object (repair path)
- JSON with literal `\r`, `\t`, and `0x00-0x1F` inside string values → returns parsed object
- JSON with unescaped quote inside a string → throws (genuinely unrecoverable)
- Malformed JSON (missing brace) → throws
- Empty / non-string input → throws with the user-facing message
- A `gtag` spy verifies the `tool_error` event fires once on unrecoverable failure

> If the response is rendered into the DOM, also apply the relevant Layer-2 sanitizers from `web_dev_guide.md` Part 21 (label echo, empty-string descriptors).

---

## 🔴 CRITICAL - AI Field Values May Arrive as Array/Object — Coerce, Never Drop (MANDATORY)

> 🔴 **Recurring Bug (Ticket #2078):** A care-plan generator mapped the AI's JSON object into DB fields with a filter like `if (typeof value === 'string')` — only string-valued keys were persisted. GPT-5 returned the list-shaped fields (利用者及び家族の意向, 課題(ニーズ), 介護認定審査会の意見, 生活援助中心型の算定理由) as **arrays or nested objects**, while the single narrative field (総合的な援助の方針) came back as a plain string. The string-only filter silently skipped every array/object value, so those fields saved **empty** with no error — the user saw a half-populated form and no indication anything was lost.

**Why this happens:** even with a fixed prompt and `response_format: json_object`, the model chooses a per-field shape based on the content. A field described as "list the family's wishes" naturally comes back as `["…", "…"]` or `[{ "text": "…" }]`; a field described as "summarize the policy" comes back as a string. The shape is **not stable across requests** and differs per field — a parser that assumes one JS type for every value loses data the moment the model picks a different shape.

**MANDATORY when mapping an AI JSON object into typed fields (DB columns, form fields, props):**

1. **Never gate field extraction on `typeof value === 'string'`.** That filter silently drops every array/object value. Coerce instead of skip.
2. **Use a `coerceToString(value)` helper** that flattens any shape to a string:
   - `string` → as-is
   - `array` → join elements (each coerced) with `\n`
   - `object` → recursively pull a known text field (`text` / `content` / `value` / `opinion` / …), else `JSON.stringify` as a last resort
   - `null` / `undefined` → see rule 3
   ```typescript
   // ✅ CORRECT: every shape becomes a string; nothing is silently dropped
   function coerceToString(v: unknown): string {
     if (v == null) return '';
     if (typeof v === 'string') return v;
     if (typeof v === 'number' || typeof v === 'boolean') return String(v);
     if (Array.isArray(v)) return v.map(coerceToString).filter(Boolean).join('\n');
     if (typeof v === 'object') {
       const o = v as Record<string, unknown>;
       for (const k of ['text', 'content', 'value', 'opinion']) {
         if (k in o) return coerceToString(o[k]);
       }
       return JSON.stringify(v);
     }
     return String(v);
   }

   // ❌ WRONG: array/object fields vanish, saved as empty with no error (#2078)
   for (const [key, value] of Object.entries(aiData)) {
     if (typeof value === 'string') fields[key] = value;   // skips lists silently
   }
   ```
3. **Distinguish "key absent" from "value empty".** Skip a field only when the key is **missing** (`!(key in data)`) — an explicit `""` is a deliberate value and MUST overwrite (so re-generation can clear a stale field). Never use truthiness (`if (data[key])`) to decide whether to write — that conflates `""`, `0`, `[]`, and `undefined`.
4. **Constrain the output shape in the prompt too — belt and suspenders.** Add an explicit instruction: each value MUST be a single string, arrays/objects/null are forbidden, and no key may be omitted. The coercion handles violations; the prompt reduces how often they happen.
   ```
   出力は次のキーをすべて含むJSONオブジェクト。各値は必ず1個の文字列にすること
   （配列・オブジェクト・nullは禁止）。該当内容がなければ空文字 "" を入れ、キーの省略は禁止。
   ```
5. **This applies to UPSERT/existing-record paths too.** The #2078 symptom was worse on the "update existing plan" branch (all fields empty), because the same string-only filter ran there. Audit every code path that maps AI output → fields, not just the create path.

**Test coverage (MANDATORY):**
- [ ] AI value as a **string** → saved as-is
- [ ] AI value as an **array of strings** → saved as newline-joined string (no field empty)
- [ ] AI value as a **nested object** (`{ text: "…" }`) → text extracted, saved non-empty
- [ ] AI value explicitly `""` → overwrites (not skipped); a **missing key** → skipped (prior value preserved)
- [ ] UPSERT/existing-record path → all spec-listed fields non-empty after a multi-shape response

---

## 🔴 CRITICAL - Prompts That Generate User-Facing Text From DB-Backed Fields Must Never Expose Internal Column Names, and Must Guard Against Invented Proper Nouns (MANDATORY — Tickets #2559, #2561, #2575)

> 🔴 **Recurring bug family, same feature:** A care-plan generation prompt built its field list and its "cite your reasoning" instruction by writing the internal DB column name next to the Japanese label, e.g. `利用者が望む生活（user_wish）`, and telling the model to "quote `user_wish` / `family_wish` etc. as the basis." The model's generated basis text then echoed the raw column identifier (`user_wish`) directly into what the end user reads — an internal implementation detail leaking through AI-generated prose. Separately (#2559), the same generator would occasionally invent specific named third parties (a named 民生委員, a specific 社会福祉協議会, a specific 成年後見人) that never appeared anywhere in the source assessment data — plausible-sounding but fabricated specifics, distinct from category-level suggestions like "visiting care service" which are fine. And (#2575) the human-readable labels used inside the prompt file were hand-typed a second time instead of importing the same constants the UI already renders from, so the two copies could — and did — drift apart.

**MANDATORY when building a prompt that turns structured/DB-backed data into AI-generated text a user will read:**

1. **Never put a raw DB column/field identifier where the model can see it as something to cite, quote, or echo back.** Reference fields to the model **by their existing human-readable UI label only** — never `label（column_name）`. If the model is allowed to quote its own instructions back into output (a "cite the source field" pattern), any identifier visible in the instruction is a leak candidate.
   ```
   ❌ WRONG: 「利用者が望む生活（user_wish）」と「家族が望む生活（family_wish）」を...
   ✅ CORRECT: 「利用者が望む生活」と「家族が望む生活」を...
   ```
2. **Source those human-readable labels from the SAME place the UI already defines them — import/reuse, never retype.** If a component already renders a field's display label (e.g. a section heading in the form/detail view), the prompt-building code must reference that identical string, not a hand-typed copy. A second hand-typed copy is a dual-maintenance trap: when the UI label is renamed, the prompt copy silently goes stale and the model keeps citing the old wording. This is the same "one source of truth" rule as `web_dev_guide.md`'s *Status/Label/Option Constants* section, applied to prompt-building code.
3. **When a prompt asks the model to propose or reference real-world people, institutions, or service providers, explicitly forbid inventing specific named entities not present in the source data — but do not forbid category-level suggestions.** Add a guard sentence next to any existing "don't fabricate numbers/facts" instruction:
   ```
   アセスメントに登場しない固有の関係者・機関・サービス事業者名を特定・創作しないこと
   （民生委員、社会福祉協議会、成年後見人等を含む）。ただしサービスの種別・範疇レベルの
   提案は妨げない。
   ```
   The "category level is fine, specific invented names are not" distinction matters — an overly broad guard (banning any mention of institution *types*) would suppress legitimate, useful suggestions the feature depends on.
4. **Audit every prompt constant that builds a "cite the source" or "quote the basis" instruction for leaked identifiers** — grep the prompt file for the internal field/column names used elsewhere in the codebase (`grep -n 'user_wish\|family_wish\|...'` etc.) and confirm none of them appear in a string that the model is told to echo into output.

---

## 🔴 CRITICAL - Reasoning-Model Parameter Compatibility (gpt-5 etc.) (MANDATORY)

> 🔴 **Recurring Bug (Tickets #2054, #2057 — same error reproduced twice):** Routes calling a **reasoning model** (`gpt-5`, `o1`, `o3`, and successors) sent `temperature: 0.7` and `max_tokens: N` in the request body. Reasoning models **reject** these parameters and return `HTTP 400`, which surfaced to the user as `AI呼び出しに失敗しました (400)` with no content saved. The earlier fix (#2054) only capped input length, so the 400 returned the moment a `gpt-5` route was hit again — the root cause (unsupported params), not input size.

**Two hard rules for reasoning models (`gpt-5` / `o1` / `o3` family):**

1. **Do NOT send `temperature`** — reasoning models only accept the default (`1`). Any other value (including `0.7`) → 400. Omit the field entirely; do not send `temperature: 1` either.
2. **Do NOT send `max_tokens`** — use `max_completion_tokens` instead. `max_tokens` is rejected → 400.

```typescript
// ✅ CORRECT: reasoning model (gpt-5) — omit temperature, use max_completion_tokens
body: JSON.stringify({
  model: "gpt-5",
  messages,
  max_completion_tokens: 4000,   // NOT max_tokens
  // no temperature field at all
}),

// ❌ WRONG: gpt-5 rejects BOTH of these → HTTP 400
body: JSON.stringify({
  model: "gpt-5",
  messages,
  temperature: 0.7,   // ← 400: only default (1) allowed
  max_tokens: 4000,   // ← 400: use max_completion_tokens
}),
```

**How to stay safe:**
- **Branch on the model family.** Standard chat models (`gpt-4o`, `gpt-4o-mini`) still take `temperature` + `max_tokens`; reasoning models do not. Pick the request shape by model, e.g.:
  ```typescript
  const isReasoning = /^(gpt-5|o1|o3)/.test(model);
  const payload = isReasoning
    ? { model, messages, max_completion_tokens: maxTokens }
    : { model, messages, temperature, max_tokens: maxTokens };
  ```
- **Copy the shape of a working call in the same project.** Before adding a `gpt-5` call, grep for an existing `gpt-5`/`o1` request that already works (e.g. an image-analysis route) and mirror exactly which params it sends — do not blindly copy a `gpt-4o` call's params onto a reasoning model.
- **Surface the upstream error body, not a bare status.** When `!res.ok`, include OpenAI's JSON error message so a param-rejection 400 is diagnosable instead of an opaque `(400)`.

**Test coverage (MANDATORY):**
- [ ] A reasoning-model (`gpt-5`) call asserts the request body has **no** `temperature` and **no** `max_tokens` (and uses `max_completion_tokens` if a token cap is needed)
- [ ] A regression test reproduces the real failing input (e.g. the long mixed 漢字/かな interview transcript) and asserts the route returns 200, not 400
- [ ] A standard-model (`gpt-4o`) call still asserts `temperature`/`max_tokens` are sent (no cross-contamination)

---

### 🟢 Mobile Projects (Flutter/React Native)

**Allowed**: Calling the OpenAI API directly from app code is permitted.

```dart
// Flutter — use http package with direct fetch
import 'dart:convert';
import 'package:http/http.dart' as http;
import 'package:flutter_dotenv/flutter_dotenv.dart';

Future<String> callOpenAI(String prompt) async {
  final apiKey = dotenv.env['OPENAI_API_KEY']!;
  final response = await http.post(
    Uri.parse('https://api.openai.com/v1/chat/completions'),
    headers: {
      'Content-Type': 'application/json',
      'Authorization': 'Bearer $apiKey',
    },
    body: jsonEncode({
      'model': 'gpt-4o-mini',
      'messages': [{'role': 'user', 'content': prompt}],
    }),
  );
  final data = jsonDecode(response.body);
  return data['choices'][0]['message']['content'];
}
```

---

### 🟢 API/Backend Projects (Python/Node.js)

**Python**: The `openai` Python library is safe to use (no webpack bundling).

```python
import os
from openai import OpenAI

client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])

response = client.chat.completions.create(
    model="gpt-4o-mini",
    messages=[{"role": "user", "content": "Hello!"}]
)
```

**Node.js (Express/Fastify — NOT Next.js)**: Use `fetch` for consistency.

```javascript
app.post('/api/ai/generate', async (req, res) => {
  const apiKey = process.env.OPENAI_API_KEY;
  const response = await fetch("https://api.openai.com/v1/chat/completions", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "Authorization": `Bearer ${apiKey}`,
    },
    body: JSON.stringify({
      model: "gpt-4o-mini",
      messages: req.body.messages,
    }),
  });
  const data = await response.json();
  res.json(data);
});
```

---

## API Key Configuration

**CRITICAL**: NEVER hardcode API keys in source code. Always use environment variables.

**The API key for this project is**: `{api_key}`

**How to configure**:
1. **DO NOT put API keys in any file** (`.env`, `.env.local`, `.env.production`, etc.) — the deployment pipeline automatically injects `process.env.OPENAI_API_KEY` at runtime
2. In code, always read from `process.env.OPENAI_API_KEY` (Node.js) or `os.environ["OPENAI_API_KEY"]` (Python)
3. `.env.example` may contain placeholder keys for documentation only (no real keys)

---

## Checklist

**Must verify when implementing AI features**:
- [ ] `openai` npm package is NOT installed in Next.js projects — remove it with `npm uninstall openai` if present, use `fetch` instead
- [ ] API key is read from `process.env.OPENAI_API_KEY` — never hardcoded, never in `.env*` files (deployment injects it)
- [ ] Frontend does not call the OpenAI API directly (Web projects)
- [ ] Backend API Route uses `fetch` to call `https://api.openai.com/v1/chat/completions`
- [ ] `export const dynamic = 'force-dynamic'` added to API Route file
- [ ] Missing OPENAI_API_KEY returns HTTP 200 with `{ choices: [] }` (graceful degradation, NOT 503) and uses `logger.debug` (not `warn`/`error`)
- [ ] Catch blocks use `instanceof Error` check before logging (consistent error serialization)
- [ ] Import and use `logger` from `@/utils/logger` (do NOT use raw `console.error`)
- [ ] All `JSON.parse` of AI responses uses a two-stage parse with control-char repair (see "Defensive JSON.parse for AI Responses" above) — bare `JSON.parse(content)` is BANNED for any code path that consumes a model's text output

---

## STT (Speech-to-Text) — OpenAI Whisper API

음성 파일을 텍스트로 변환하는 STT 기능 구현 가이드.

### 🚨 CRITICAL: 반드시 ffmpeg로 mp3 변환 후 Whisper API에 전송

삼성 갤럭시 등 일부 기기의 녹음 앱이 실제로는 3GP 포맷으로 녹음하면서 확장자만 `.m4a`로 저장함. OpenAI Whisper API는 확장자가 아닌 파일의 실제 매직 바이트로 포맷을 검증하므로, 확장자와 내부 포맷이 다르면 `Invalid file format` 에러 반환.

**해결**: 모든 오디오 파일을 ffmpeg로 mp3로 변환한 후 Whisper API에 전송.

### 🚨 CRITICAL: Whisper API 25MB 하드 리밋

OpenAI Whisper API는 요청당 최대 **25MB** 파일만 허용함. 이 한도는 **변환된 mp3 기준**이며, 업로드 원본이 25MB 이내여도 긴 오디오(64kbps mono 16kHz mp3로 변환해도 ~52분이면 25MB 근접; 128kbps 스테레오는 ~26분이면 초과)에서 초과 가능.

**필수 대응**: 클라이언트 측 사전 검증(`file.size > 25 * 1024 * 1024` 차단), 서버 측 재검증(413 반환), 변환 후 mp3가 24MB 초과면 시간 기반 청크 분할(아래 "대용량/장시간 오디오 처리" 섹션 참조).

### 🚨 CRITICAL: Next.js 16+ 에서 `proxyClientMaxBodySize` 설정 필수

**증상**: 10MB 초과 파일(예: 22MB m4a) 업로드 시 수 초 내 500 `変換に失敗しました`. 작은 파일은 정상 동작. 서버 로그에 아래 두 줄이 함께 기록됨:

```
Request body exceeded 10MB for /api/stt. Only the first 10MB will be available unless configured.
TypeError: Failed to parse body as FormData.
```

**원인**: Next.js 16부터 **미들웨어가 걸린 라우트의 request body 가 기본 10MB 로 제한**. 프로젝트에 `middleware.ts` 파일이 존재하면 (내용이 `NextResponse.next()` passthrough 여도) 모든 라우트에 적용됨. 10MB 초과분은 절단되고, 절단된 multipart 본문이 `request.formData()` 파싱에서 즉시 throw → outer catch → 500. formData 이후 단계(변환·청크·백그라운드 잡 등)는 실행 기회조차 없음.

**해결**: `next.config.ts` 에 `experimental.proxyClientMaxBodySize: '30mb'` 추가 (Whisper 25MB 한도 수용 + 여유분 포함 30mb 권장). 전체 설정 예시는 아래 "next.config 설정 (Next.js 버전별)" 섹션 참조.

**주의사항**:

- 설정은 **`experimental` 하위**에 위치. top-level 에 두면 TypeScript 타입 에러 발생
- Next 16.2.1 현재 런타임 에러 메시지는 옛 이름 `middlewareClientMaxBodySize` 를 안내하지만, 이는 **deprecated**. 정식 이름은 `proxyClientMaxBodySize`
- `middleware.ts` 를 삭제하거나 matcher 로 `/api/stt` 제외해도 우회 가능하지만, 일반적으로 설정값 올리는 편이 영향 범위 작음
- **dev 모드(`next dev`, Turbopack)에선 이 제한이 적용되지 않음**. 로컬 dev 만 테스트하면 문제 발견 불가. 반드시 `npm run build && npm start` 로 프로덕션 빌드에서 검증할 것

**실패 히스토리** (minnanocare-jp Ticket #1673, #1676, 2026-04-20):
- #1673: 변환된 mp3 가 Whisper 25MB 초과 가정 → 청크 분할 로직 추가. 청크는 변환·formData 파싱 이후 단계라 이 문제와 무관 → 미해결
- #1676: 업로드/변환을 백그라운드 잡으로 분리 + 폴링. 여전히 POST /api/stt 가 formData 파싱 단계에서 500 → 미해결
- **교훈**: STT 500 디버깅 시 항상 서버 로그에서 `Failed to parse body as FormData.` 혹은 `Request body exceeded 10MB` 키워드 먼저 확인할 것. 있으면 설정 누락이 원인.

### 패키지 설치

```bash
npm install ffmpeg-static fluent-ffmpeg
npm install -D @types/fluent-ffmpeg
```

> ⚠️ **시스템 패키지(apt)로 ffmpeg 설치 금지** — nixpacks `aptPkgs`로 설치 시 Coolify 빌드 hang 발생. 반드시 npm 패키지만 사용.

### next.config 설정 (Next.js 버전별)

**Next.js 15+** (현재 권장):
```typescript
// next.config.ts
import type { NextConfig } from 'next';

const nextConfig: NextConfig = {
  serverExternalPackages: ['ffmpeg-static', 'fluent-ffmpeg'],
  experimental: {
    // Next.js 16+: 미들웨어 body size 기본 10MB 제한 해제 (25MB 오디오 업로드용)
    proxyClientMaxBodySize: '30mb',
  },
};

export default nextConfig;
```

**Next.js 14 (legacy)**:
```javascript
const nextConfig = {
  experimental: {
    serverComponentsExternalPackages: ['ffmpeg-static', 'fluent-ffmpeg'],
  },
};
```

> ⚠️ 이 설정 없으면 Next.js가 ffmpeg 바이너리 경로를 `.next/server/chunks/`로 번들링하면서 `spawn ENOENT` 에러 발생.
> ⚠️ Next 15+에서 `experimental.serverComponentsExternalPackages`는 deprecation 경고 발생. 최상위 `serverExternalPackages`로 이관.

---

### 구현 A: 소형 파일 동기 처리 (권장 상한 ~10MB 업로드)

업로드가 작고 변환·Whisper 호출이 수 초 내 끝나는 경우에만 단일 HTTP 요청에 전부 처리해도 무방. 초과 시 구현 B 사용.

```typescript
// src/app/api/stt/route.ts
export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

import { type NextRequest, NextResponse } from 'next/server';
import Ffmpeg from 'fluent-ffmpeg';
import ffmpegStatic from 'ffmpeg-static';
import fs from 'fs';
import os from 'os';
import path from 'path';
import { logger } from '@/utils/logger';

if (ffmpegStatic) Ffmpeg.setFfmpegPath(ffmpegStatic);

// 기기별 MIME 변형 대응 — 확장자만으로 결정하지 말 것
const ALLOWED_MIME_TYPES: Record<string, string> = {
  'audio/mpeg': 'mp3',
  'audio/mp3': 'mp3',
  'audio/mp4': 'm4a',
  'audio/x-m4a': 'm4a',
  'audio/m4a': 'm4a',
  'audio/aac': 'm4a',
  'audio/mp4a-latm': 'm4a',
  'audio/3gpp': 'm4a',
  'audio/3gpp2': 'm4a',
  'audio/flac': 'flac',
  'audio/x-flac': 'flac',
  'audio/ogg': 'ogg',
  'audio/wav': 'wav',
  'audio/x-wav': 'wav',
  'audio/webm': 'webm',
  'video/webm': 'webm',
};

const ALLOWED_EXTENSIONS: Record<string, string> = {
  mp3: 'mp3', mp4: 'm4a', m4a: 'm4a', aac: 'm4a',
  '3gp': 'm4a', '3gpp': 'm4a', flac: 'flac',
  ogg: 'ogg', oga: 'ogg', wav: 'wav', webm: 'webm',
  mpeg: 'mp3', mpga: 'mp3',
};

const MAX_UPLOAD_BYTES = 25 * 1024 * 1024;
const WHISPER_TIMEOUT_MS = 4 * 60 * 1000;

function resolveFormat(mimeType: string, fileName: string): string | null {
  const mimeKey = (mimeType || '').toLowerCase().split(';')[0].trim();
  if (mimeKey && ALLOWED_MIME_TYPES[mimeKey]) return ALLOWED_MIME_TYPES[mimeKey];
  const ext = (fileName || '').split('.').pop()?.toLowerCase() ?? '';
  if (ext && ALLOWED_EXTENSIONS[ext]) return ALLOWED_EXTENSIONS[ext];
  return null;
}

// 공유 오디오 인코딩 설정 (근거: 아래 "공통 체크리스트" 섹션의 "ffmpeg 설정" 참조).
// 구현 B의 청크 추출(extractChunk, 아래 "구현 B" 섹션)도 동일 파라미터를 이 헬퍼로 재사용한다 —
// 같은 route 파일 내 공용 함수이므로 인코딩 설정을 두 곳에 따로 정의하지 않는다.
function applyAudioEncoding(cmd: Ffmpeg.FfmpegCommand): Ffmpeg.FfmpegCommand {
  return cmd
    .audioCodec('libmp3lame')
    .audioFrequency(16000)
    .audioChannels(1)
    .audioBitrate('64k');
}

async function convertToMp3(inputPath: string): Promise<string> {
  const outPath = path.join(os.tmpdir(), 'stt_' + Date.now() + '.mp3');
  return new Promise<string>((resolve, reject) => {
    applyAudioEncoding(Ffmpeg(inputPath))
      .output(outPath)
      .on('end', () => resolve(outPath))
      .on('error', (err: Error) => {
        if (fs.existsSync(outPath)) fs.unlinkSync(outPath);
        reject(err);
      })
      .run();
  });
}

export async function POST(request: NextRequest) {
  const apiKey = process.env.OPENAI_API_KEY;
  if (!apiKey) {
    logger.debug('OPENAI_API_KEY not configured');
    return NextResponse.json({ text: '' });
  }

  let tmpInput: string | null = null;
  let tmpConverted: string | null = null;

  try {
    const formData = await request.formData();
    const file = formData.get('file') as File | null;
    if (!file) return NextResponse.json({ error: 'ファイルがありません' }, { status: 400 });
    if (file.size === 0) return NextResponse.json({ error: '音声ファイルが空です' }, { status: 400 });
    if (file.size > MAX_UPLOAD_BYTES) {
      return NextResponse.json({ error: 'ファイルサイズが大きすぎます' }, { status: 413 });
    }

    const ext = resolveFormat(file.type ?? '', file.name ?? '');
    if (!ext) return NextResponse.json({ error: '対応していない音声形式です' }, { status: 400 });

    tmpInput = path.join(os.tmpdir(), 'stt_upload_' + Date.now() + '.' + ext);
    fs.writeFileSync(tmpInput, Buffer.from(await file.arrayBuffer()));

    tmpConverted = await convertToMp3(tmpInput);

    const mp3Buffer = fs.readFileSync(tmpConverted);
    const mp3File = new File([new Uint8Array(mp3Buffer)], 'audio.mp3', { type: 'audio/mpeg' });

    const whisperForm = new FormData();
    whisperForm.append('file', mp3File);
    whisperForm.append('model', 'whisper-1');
    whisperForm.append('language', 'ja'); // 다국어 서비스면 요청 시 전달

    // 타임아웃 필수 — undici 기본은 무제한, 프록시가 먼저 끊으면 원인 파악 곤란
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), WHISPER_TIMEOUT_MS);

    let res: Response;
    try {
      res = await fetch('https://api.openai.com/v1/audio/transcriptions', {
        method: 'POST',
        headers: { Authorization: 'Bearer ' + apiKey },
        body: whisperForm,
        signal: controller.signal,
      });
    } catch (err) {
      const isAbort = err instanceof Error && (err.name === 'AbortError' || err.message.includes('aborted'));
      if (isAbort) return NextResponse.json({ error: '音声認識がタイムアウトしました' }, { status: 504 });
      return NextResponse.json({ error: '通信エラーが発生しました' }, { status: 502 });
    } finally {
      clearTimeout(timeoutId);
    }

    if (!res.ok) {
      const bodyText = await res.text().catch(() => '');
      logger.warn('Whisper API error', { status: res.status, body: bodyText.slice(0, 2000) });
      if (res.status === 413) {
        return NextResponse.json({ error: 'ファイルサイズが大きすぎます' }, { status: 413 });
      }
      return NextResponse.json({ error: '音声認識に失敗しました' }, { status: 500 });
    }

    const data = (await res.json().catch(() => ({}))) as { text?: string };
    return NextResponse.json({ text: data.text ?? '' });
  } catch (error) {
    if (error instanceof Error) {
      logger.error('STT processing failed', { message: error.message });
    } else {
      logger.error('STT processing failed: ' + String(error));
    }
    return NextResponse.json({ error: '変換に失敗しました' }, { status: 500 });
  } finally {
    if (tmpInput && fs.existsSync(tmpInput)) fs.unlinkSync(tmpInput);
    if (tmpConverted && fs.existsSync(tmpConverted)) fs.unlinkSync(tmpConverted);
  }
}
```

---

### 구현 B: 대용량/장시간 오디오 — 백그라운드 잡 + 청크 분할 (필수 패턴)

**다음 중 하나라도 해당하면 구현 A로는 실패 가능. 반드시 구현 B 사용:**

- 업로드 파일이 10MB 초과 — 위 "Next.js 16+ 에서 `proxyClientMaxBodySize` 설정 필수" 섹션의 500 에러(예: 22MB m4a 업로드 시 수 초 내 `変換に失敗しました`)와 동일 증상·동일 원인. `proxyClientMaxBodySize` 설정으로 body 절단 문제는 해소되지만, 그 설정만으로는 아래 두 조건(대용량 변환·장시간 처리)까지 해결되지 않으므로 해당 시 구현 B가 필요.
- 변환 후 mp3가 24MB 초과 가능성 (긴 오디오)
- ALB/리버스 프록시 idle timeout(일반 60초)을 전체 처리 시간이 넘길 가능성

**아키텍처**:
```
[Client] --POST /api/stt--> [Server]
                            - 파일을 영속 디스크에 저장
                            - jobId 생성, 상태 저장
                            - fire-and-forget 으로 워커 시작
         <--201 {jobId}----  (즉시 응답)

[Client] --GET /api/stt/jobs/[jobId]--> [Server]
         <--{status, progress, text?, error?}-- (폴링, 1~2초 간격)
```

**핵심 원칙**:

1. **업로드 엔드포인트는 파일 수신과 잡 생성만 수행 후 즉시 응답**
2. **저장 경로는 `path.join(process.cwd(), 'uploads')`** — `os.tmpdir()` (tmpfs)는 용량·영속성 이슈 있음
3. **변환 mp3가 24MB 초과하면 시간 기반 청크로 분할** (ffprobe로 duration 취득 → `setStartTime`/`setDuration`으로 추출)
4. **각 청크를 순차적으로 Whisper 호출**하고 결과 텍스트를 공백으로 조인
5. **잡 상태는 단일 인스턴스면 메모리 Map**, 멀티 인스턴스면 파일/Redis/DB 중 선택
6. **완료/실패/취소 시 원본 + 변환 + 청크 파일 전부 정리**
7. **오래된 고아 잡 파일 청소**: 업로드 디렉터리에서 생성 후 N시간 초과한 파일을 주기적으로 삭제

**참고 로직 (청크 분할)**:
```typescript
const WHISPER_SIZE_LIMIT = 24 * 1024 * 1024; // 25MB에서 multipart overhead 여유
const CHUNK_DURATION_SECONDS = 10 * 60;       // 64kbps mono 기준 10분 ≒ 4.8MB

function probeDuration(inputPath: string): Promise<number> {
  return new Promise<number>((resolve, reject) => {
    Ffmpeg.ffprobe(inputPath, (err, data) => {
      if (err) return reject(err instanceof Error ? err : new Error(String(err)));
      const d = data?.format?.duration;
      if (typeof d !== 'number' || !Number.isFinite(d) || d <= 0) {
        return reject(new Error('Unable to determine audio duration'));
      }
      resolve(d);
    });
  });
}

function extractChunk(inputPath: string, startSeconds: number, durationSeconds: number, outputPath: string): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    // applyAudioEncoding() = 구현 A에서 정의한 공유 헬퍼(위 참조) — 인코딩 파라미터를 여기서
    // 다시 나열하지 않고 그대로 재사용한다.
    applyAudioEncoding(Ffmpeg(inputPath).setStartTime(startSeconds).setDuration(durationSeconds))
      .output(outputPath)
      .on('end', () => resolve())
      .on('error', (err) => {
        if (fs.existsSync(outputPath)) fs.unlinkSync(outputPath);
        reject(err);
      })
      .run();
  });
}

async function splitIntoChunks(mp3Path: string, uploadsDir: string): Promise<string[]> {
  const duration = await probeDuration(mp3Path);
  const chunks: string[] = [];
  const baseTs = Date.now();
  for (let start = 0; start < duration; start += CHUNK_DURATION_SECONDS) {
    const chunkDur = Math.min(CHUNK_DURATION_SECONDS, duration - start);
    if (chunkDur <= 0) break;
    const chunkPath = path.join(uploadsDir, 'stt_chunk_' + baseTs + '_' + Math.round(start) + '.mp3');
    await extractChunk(mp3Path, start, chunkDur, chunkPath);
    chunks.push(chunkPath);
  }
  return chunks;
}
```

**업로드 + 잡 생성 엔드포인트 골격**:
```typescript
// src/app/api/stt/route.ts
export async function POST(request: NextRequest) {
  const apiKey = process.env.OPENAI_API_KEY;
  if (!apiKey) return NextResponse.json({ text: '' });

  // 파일 수신 + 검증은 구현 A와 동일한 규칙(formData 파싱 → 빈 파일/크기 상한 체크 →
  // resolveFormat) — 같은 route 파일 내 공용 함수이므로 위에서 정의한 헬퍼를 그대로
  // 재사용하고 여기서 다시 정의하지 않는다. 실패 시 구현 A와 동일한 상태 코드/에러 메시지.

  const uploadsDir = path.join(process.cwd(), 'uploads');
  if (!fs.existsSync(uploadsDir)) fs.mkdirSync(uploadsDir, { recursive: true });
  const jobId = Date.now() + '_' + Math.random().toString(36).slice(2, 10);
  const filePath = path.join(uploadsDir, jobId + '.' + ext);
  fs.writeFileSync(filePath, Buffer.from(await file.arrayBuffer()));

  jobStore.set(jobId, { status: 'pending', progress: 0 });

  // fire-and-forget
  processJob(jobId, filePath, apiKey).catch((err) => {
    logger.error('STT job failed', { jobId, err: err instanceof Error ? err.message : String(err) });
    jobStore.set(jobId, { status: 'error', progress: 0, error: '変換に失敗しました' });
  });

  return NextResponse.json({ jobId }, { status: 201 });
}
```

**진행률 조회 엔드포인트**:
```typescript
// src/app/api/stt/jobs/[jobId]/route.ts
export async function GET(
  _request: NextRequest,
  { params }: { params: Promise<{ jobId: string }> }
) {
  const { jobId } = await params;
  const job = jobStore.get(jobId);
  if (!job) return NextResponse.json({ error: 'Job not found' }, { status: 404 });
  return NextResponse.json(job);
}
```

**클라이언트 폴링 (React)**:
```typescript
useEffect(() => {
  let cancelled = false;
  let timer: ReturnType<typeof setInterval> | null = null;

  async function start() {
    const form = new FormData();
    form.append('file', file);
    const res = await fetch('/api/stt', { method: 'POST', body: form });
    if (!res.ok) { setError('...'); return; }
    const { jobId } = await res.json();

    timer = setInterval(async () => {
      if (cancelled) return;
      const r = await fetch('/api/stt/jobs/' + jobId);
      const job = await r.json();
      setProgress(job.progress);
      if (job.status === 'done') {
        if (timer) clearInterval(timer);
        onDone(job.text);
      } else if (job.status === 'error') {
        if (timer) clearInterval(timer);
        setError(job.error);
      }
    }, 1500);
  }
  start();

  return () => {
    cancelled = true;
    if (timer) clearInterval(timer);
  };
}, []);
```

---

### 공통 체크리스트 (구현 A/B 모두 적용)

추가 참고사항:
- **fetch AbortController 타임아웃**: 4분 권장 (15분 오디오 Whisper가 1~2분 소요)
- **ffmpeg 설정**: 음성 STT면 `libmp3lame` + `16kHz mono 64kbps`가 크기·품질 균형 최적. 고음질 음악이면 `128k` 스테레오 유지.
- **Whisper prompt 옵션**: `以下は繰り返しを含む音声です。` (반복 음성 누락 방지, 일본어 서비스)
- **로그**: ffmpeg 실패 시 stderr tail을 함께 기록 (원인 파악 핵심)

- [ ] `ffmpeg-static`, `fluent-ffmpeg` npm 설치 (시스템 패키지 금지)
- [ ] Next 15+면 `serverExternalPackages`, Next 14면 `experimental.serverComponentsExternalPackages`
- [ ] FormData에 `new File()` 사용, 모든 오디오를 mp3로 변환 후 전송
- [ ] 임시 파일 `finally` 에서 정리
- [ ] 클라이언트에서 25MB 사전 차단, 서버에서 `file.size` 재검증 + 413 반환
- [ ] MIME 타입 매핑 테이블로 m4a 변형 대응
- [ ] 에러 상태 코드 분화 (400/413/500/502/504)
- [ ] **10MB 초과 업로드 또는 장시간 오디오는 반드시 구현 B (백그라운드 잡 + 청크 분할)** 사용 — ffprobe로 duration 취득 → 10분 단위 추출 → 순차 Whisper 호출 → 결과 조인
- [ ] 파일 저장은 `process.cwd()/uploads` (영속 디스크), `os.tmpdir()` 금지
- [ ] `.gitignore` 에 `uploads/` 추가 (업로드된 오디오 원본/변환본/청크 파일이 리포지토리에 커밋되지 않도록)
- [ ] 잡 상태 저장소 선택 (단일 인스턴스 메모리 Map / 멀티 인스턴스 파일·Redis·DB)
- [ ] Missing OPENAI_API_KEY는 HTTP 200 + `{ text: '' }` 반환
- [ ] **Next.js 16+ 프로젝트**: `experimental.proxyClientMaxBodySize: '30mb'` 설정 + 프로덕션 빌드(`npm run build && npm start`)로 검증 (위 "Next.js 16+" 섹션 참조)
