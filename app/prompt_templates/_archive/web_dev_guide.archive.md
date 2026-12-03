# Part 11: GA4 Event Tracking Best Practices

> 🔴 **Recurring Bug (Tickets #1550, #1553):** `gtag()` called without existence check causes runtime error when GA4 script hasn't loaded yet.

**MANDATORY**: All `gtag()` calls MUST be guarded with `typeof gtag === 'function'`:

```typescript
// ✅ CORRECT: Guard before calling
if (typeof gtag === 'function') {
  gtag('event', 'tool_error', {
    tool_name: 'my_tool',
    error_type: 'api_error',
    error_message: err.message
  });
}
```

### Prevent Duplicate Event Firing

> 🔴 **Ticket #1553:** HTTP error in `if(!r.ok)` block fired `tool_error` event, then threw an Error caught by outer `catch` block which fired a second `tool_error` event — 2 events per 1 error.

> 🔴 **Ticket #1722 (regression):** Fix from #1553 was applied only to the `api_error` path. The `json_parse_error` inner catch block did NOT set `_errHandled=true`, so when JSON parsing failed and the error rethrew, the outer catch fired a second `tool_error` event with `error_type:'unknown'` — same double-fire bug, different inner path.

**Pattern**: Use a flag to prevent double-firing when `throw` propagates from an inner block to an outer catch.

**MANDATORY rule — every inner error path that fires `tool_error` AND can rethrow MUST set `_errHandled=true` BEFORE the throw**, no exceptions. Common inner paths to audit:
- `if (!r.ok)` HTTP-error branch
- `try { JSON.parse(...) } catch` (json_parse_error)
- Schema/shape validation failures (`missing_field`, `invalid_response`)
- Timeout / abort branches
- Any other inner `catch` that fires GA and rethrows

```typescript
let _errHandled = false;
try {
  const r = await fetch(url);
  if (!r.ok) {
    _errHandled = true;                                              // (1) api_error path
    if (typeof gtag === 'function') {
      gtag('event', 'tool_error', { error_type: 'api_error' });
    }
    throw new Error(`HTTP ${r.status}`);
  }

  const rawText = await r.text();
  let parsed;
  try {
    parsed = JSON.parse(fixJsonControlChars(rawText));
  } catch (jsonErr) {
    _errHandled = true;                                              // (2) json_parse_error path — DO NOT FORGET
    if (typeof gtag === 'function') {
      gtag('event', 'tool_error', { error_type: 'json_parse_error' });
    }
    throw jsonErr;
  }

  if (!parsed?.result) {
    _errHandled = true;                                              // (3) shape-validation path
    if (typeof gtag === 'function') {
      gtag('event', 'tool_error', { error_type: 'invalid_response' });
    }
    throw new Error('missing result field');
  }
} catch (e) {
  if (!_errHandled && typeof gtag === 'function') {
    gtag('event', 'tool_error', { error_type: 'unknown' });
  }
}
```

**Review checklist before pushing a GA `tool_error` change:**
1. Grep the file for every `gtag('event', 'tool_error'` call.
2. For each call inside an inner `try`/`if` block that rethrows, confirm a `_errHandled = true;` line precedes the gtag (or the `throw`).
3. Add/extend a regression test that spies on `window.gtag` and asserts `tool_error` is called **exactly once** per simulated failure (HTTP error, JSON parse error, schema violation). Counting matters — `toHaveBeenCalledTimes(1)`, not just `toHaveBeenCalledWith`.
4. Also patch sibling AI-tool files (see **"Cross-file Consistency"** rule below).

### Cross-file Consistency for AI Tool Pages

> 🔴 **Ticket #1722:** GA `tool_error` double-fire was fixed in `careplan_form.html` for the `api_error` path but the same fix was never applied to the parallel `assessment_tool.html` file, AND the `json_parse_error` path was never patched in either file. The recurrence cost an extra ticket.

**Rule:** When fixing a bug in one AI-tool page, treat all sibling pages that share the structure (same fetch → JSON.parse → render flow) as part of the same fix. Concretely:

1. Before declaring a GA / AI-tool fix complete, run `grep -l "tool_error" public/*.html src/**/*.tsx` (or equivalent) to enumerate sibling files.
2. Diff each sibling against the fixed file for the patterns covered by the fix (`_errHandled` flags, JSON sanitizers, gtag guards).
3. Apply the same fix to every sibling that has the same vulnerability — one commit, one regression test per file.
4. The commit message should list every file touched so reviewers can verify completeness.

### JSON Parse Safety for AI Responses (Literal Control Chars)

> 🔴 **Ticket #1722:** AI sometimes returned JSON containing **literal** newline / tab / carriage-return characters inside string values (e.g., `"summary": "line1\nline2"` where `\n` is a real 0x0A byte, not the two-character escape). `JSON.parse()` rejects this with `SyntaxError: Bad control character in string literal`. In `careplan_form.html` this was sanitized via `fixJsonControlChars`; in `assessment_tool.html` it was not, so JSON parse failures cascaded into GA `tool_error` events tagged `error_type:'unknown'`.

**MANDATORY when parsing JSON from any AI/LLM response (Claude, OpenAI, Gemini, etc.):**

1. Sanitize literal control characters inside string values before `JSON.parse`.
2. Use a two-stage parse: try the raw text first, fall back to the sanitized text.
3. On both stages failing, fire `tool_error` with `error_type:'json_parse_error'` (NOT `unknown`) so GA reports stay diagnosable.

```typescript
// ✅ CORRECT: minimal sanitizer — escapes literal 0x0A / 0x0D / 0x09 inside JSON string values
function fixJsonControlChars(s) {
  let out = '';
  let inStr = false;
  let escape = false;
  for (let i = 0; i < s.length; i++) {
    const c = s[i];
    if (escape) { out += c; escape = false; continue; }
    if (c === '\\') { out += c; escape = true; continue; }
    if (c === '"') { inStr = !inStr; out += c; continue; }
    if (inStr) {
      if (c === '\n') { out += '\\n'; continue; }
      if (c === '\r') { out += '\\r'; continue; }
      if (c === '\t') { out += '\\t'; continue; }
    }
    out += c;
  }
  return out;
}

// Two-stage parse
let parsed;
try { parsed = JSON.parse(rawText); }
catch {
  try { parsed = JSON.parse(fixJsonControlChars(rawText)); }
  catch (e2) {
    _errHandled = true;
    if (typeof gtag === 'function') {
      gtag('event', 'tool_error', { error_type: 'json_parse_error' });
    }
    throw e2;
  }
}
```

**Do NOT** strip control characters wholesale (`s.replace(/[\x00-\x1F]/g, '')`) — that destroys formatting inside string values. Always escape, never delete.

### jsonrepair CDN: Use `JSONRepair.jsonrepair`, NOT Bare `jsonrepair` (MANDATORY)

> 🔴 **Ticket #1737:** The `jsonrepair@3` UMD bundle from jsdelivr was loaded via `<script src="https://cdn.jsdelivr.net/npm/jsonrepair@3/lib/umd/jsonrepair.js">`, and the code guarded with `if (typeof jsonrepair === 'function')`. The guard was ALWAYS false — jsonrepair@3 registers as `window.JSONRepair.jsonrepair` (capitalized namespace), not as a bare `jsonrepair` global. The entire jsonrepair fallback branch was dead code; every malformed AI response fell straight to the weak `fixJsonControlChars` fallback, defeating the whole point of adding the CDN.

**MANDATORY when integrating jsonrepair (or any UMD library) via CDN:**

- Verify the actual global the UMD bundle exposes **in DevTools console** before writing the guard. For jsonrepair@3:
  - `typeof jsonrepair` → `'undefined'`
  - `typeof JSONRepair` → `'object'`
  - `typeof JSONRepair.jsonrepair` → `'function'`
- The guard MUST match: `if (typeof JSONRepair !== 'undefined' && typeof JSONRepair.jsonrepair === 'function')`.
- Apply to ALL pages that use jsonrepair — sister HTML files (`careplan_form.html` ↔ `assessment_tool.html`) must be patched in the same commit. Diverged sister pages was the proximate cause of #1737 going un-noticed.

```javascript
// ✅ CORRECT: jsonrepair@3 namespace
let fixed = jm[0];
if (typeof JSONRepair !== 'undefined' && typeof JSONRepair.jsonrepair === 'function') {
  try { fixed = JSONRepair.jsonrepair(jm[0]); } catch (_) { /* fall through to Stage 3 */ }
}

// ❌ WRONG: bare global — jsonrepair@3 does not expose this
if (typeof jsonrepair === 'function') {                  // always false
  try { fixed = jsonrepair(jm[0]); } catch (_) {}
}
```

**Regression test pattern:**
- Mock `(global as any).JSONRepair = { jsonrepair: jest.fn() }` to match the real CDN shape, then assert `JSONRepair.jsonrepair` was called when JSON.parse fails on raw text.
- Assert that a bare `jsonrepair` global is NOT used: `expect(typeof (globalThis as any).jsonrepair).not.toBe('function')` (the test should explicitly document the absence).
- Assert partial-load fallback: when `JSONRepair` exists but `JSONRepair.jsonrepair` is missing, code proceeds to Stage 3 (`fixJsonControlChars`) instead of throwing.

### Prevent Sibling-Event Cross-Firing (inline `onclick` + function body)

> 🔴 **Ticket #1680:** `public/bcp_generator.html` had `<button onclick="copySampleAll()">` with the correct `bcp_sample_copy_click` event fired inline, but `copySampleAll()` itself also called `gtag('event', 'bcp_copy_all_click', ...)` — the sibling "copy all" button's event. Every sample-copy click fired BOTH events, polluting GA4 reports.

**Rule — one button, one event**: When multiple buttons fire *different* GA events (e.g., "copy all" vs "copy sample", "submit" vs "submit-and-continue"), each handler must fire EXACTLY ONE event. Never mix events across sibling handlers.

**Decide ONE place to fire the event per button** — either the HTML inline `onclick` attribute OR the function body, never both:

```html
<!-- ✅ CORRECT: Inline onclick fires the event, function body does NOT re-fire -->
<button onclick="if(typeof gtag==='function'){gtag('event','bcp_sample_copy_click');} copySampleAll();">
  Sample 복사
</button>

<script>
function copySampleAll() {
  // ... copy logic only. NO gtag call here.
}
function copyAll() {
  if (typeof gtag === 'function') gtag('event', 'bcp_copy_all_click');
  // ... copy logic
}
</script>
```

```html
<!-- ❌ WRONG: Event fired in BOTH the inline attribute AND the function -->
<button onclick="gtag('event','bcp_sample_copy_click'); copySampleAll();">Sample 복사</button>
<script>
function copySampleAll() {
  gtag('event', 'bcp_copy_all_click', {...}); // sibling event — DO NOT fire here
  // ... copy logic
}
</script>
```

**Review checklist when adding/modifying a GA event in a file with multiple similar buttons:**
1. Grep the file for every `gtag('event'` call and map them to the buttons that trigger them.
2. Confirm each button's click path fires its intended event **exactly once** and does NOT fire any sibling button's event.
3. If a helper function (e.g., `copySampleAll()`) is called from multiple entry points, the gtag call belongs at the entry point (the onclick handler), not inside the helper — otherwise the helper can't tell which entry point invoked it.
4. Add a regression test that spies on `window.gtag` and asserts the exact event name list per button click.

### Verify Button-to-Event Binding in Tests (Positional Assertion)

> 🔴 **Ticket #1709:** GA event code existed and the event names were present in the source file, but no test verified *which* button fired *which* event. When sibling buttons exist (e.g., "케어플랜 작성" and "어세스먼트 작성"), a test that only asserts "both event names appear in the file" cannot catch a swapped binding — event A wired to button B, event B wired to button A.

**MANDATORY when multiple sibling buttons each fire a distinct GA event in the same file:**

For React/Next.js components where the test inspects source-file text (static analysis style tests), add **positional assertions** that lock down each event to its specific button:

```typescript
// ✅ CORRECT: Position-based test that binds event → button
import fs from 'fs';
import path from 'path';

it('wires stt_careplan_click to carePlanButton only', () => {
  const src = fs.readFileSync(
    path.join(process.cwd(), 'src/app/convert/result/page.tsx'),
    'utf8'
  );
  const carePlanIdx = src.indexOf('"carePlanButton"');
  const assessmentIdx = src.indexOf('"assessmentButton"');
  const carePlanEventIdx = src.indexOf("'stt_careplan_click'");
  const assessmentEventIdx = src.indexOf("'stt_assessment_click'");

  expect(carePlanIdx).toBeGreaterThan(-1);
  expect(assessmentIdx).toBeGreaterThan(-1);
  // careplan event appears AFTER carePlanButton and BEFORE assessmentButton
  expect(carePlanEventIdx).toBeGreaterThan(carePlanIdx);
  expect(carePlanEventIdx).toBeLessThan(assessmentIdx);
  // assessment event appears AFTER assessmentButton
  expect(assessmentEventIdx).toBeGreaterThan(assessmentIdx);
});
```

**For runtime-style tests (@testing-library/react + user-event)** — preferred when the handler can be exercised:

```typescript
// ✅ CORRECT: Click each button and assert the exact event fired
const gtagSpy = jest.fn();
(window as unknown as { gtag: typeof gtagSpy }).gtag = gtagSpy;

it('ケアプラン button fires only stt_careplan_click', async () => {
  render(<ResultPage ... />);
  await userEvent.click(screen.getByTestId('carePlanButton'));
  expect(gtagSpy).toHaveBeenCalledWith('event', 'stt_careplan_click', expect.anything());
  expect(gtagSpy).not.toHaveBeenCalledWith('event', 'stt_assessment_click', expect.anything());
});
```

**Rule:** Whenever a ticket adds or changes GA events on sibling buttons, the test suite MUST contain assertions that would fail if the event-to-button wiring were swapped. A test that merely checks "event string exists somewhere in the file" is insufficient and will be rejected by guide validation.

---

# Part 12: Markdown Rendering for AI-Generated Content

> 🔴 **Recurring Bug (Tickets #1558, #1563, #1794):** AI responses containing markdown syntax (`#`, `##`, `-`, `**bold**`, `|table|`) displayed as raw text instead of formatted HTML.

When displaying AI-generated text that may contain markdown:
1. **NEVER use `.textContent =`** to insert AI responses — this strips all formatting
2. **Implement a `renderMarkdown()` function** that converts markdown to HTML
3. **Use `.innerHTML = renderMarkdown(content)`** with proper HTML escaping

**Minimum markdown conversion must handle:**
- Headings: `#` → `<h1>`, `##` → `<h2>`, `###` → `<h3>`, `####` → `<h4>`
- Lists: `- item` → `<li>`, including **nested/indented** sub-lists (`  - sub-item`)
- Bold: `**text**` → `<strong>text</strong>`
- Italic: `*text*` → `<em>text</em>` (after `**bold**` has been handled, to avoid splitting `**a**` into `*<em>a</em>*`)
- Tables: `|col|col|` → `<table><tr><td>` (with header detection via `|---|`)
- Code blocks: `` ``` `` → `<pre><code>`

**CRITICAL — Nested Sub-Lists:**
> 🔴 **Ticket #1563:** Indented sub-list items (`  - item`) rendered as `<p>- item</p>` (raw dash visible). Regex for list items must match **both** top-level AND indented patterns: `/^\s*[-*]\s+/`.

**CRITICAL — `.textContent =` Sneaks Back In (Ticket #1794):**

> 🔴 **Ticket #1794:** A new "🤖 AI 総合意見" panel was added to the assessment tool's Step 4 sheet view. The author wired the OpenAI response with `contentEl.textContent = text` because the surrounding pattern in that file used `esc()` + `nl()` for user-typed content, and they followed the local convention. The OpenAI response contained `**利用者の現在の主な課題・リスク**` which rendered as literal asterisks. The general "use innerHTML for AI" rule (this section) existed but the new panel reused the wrong helper.

**Whenever you add a new surface that displays an AI/OpenAI response:**
- **Search for sibling renderers first** — `grep -n 'innerHTML\s*=\|textContent\s*=\s*.*ai\|textContent\s*=\s*.*response\|textContent\s*=\s*.*message\.content' src/ public/`. Use the *existing* `mdToHtml` / `renderMarkdown` helper rather than re-deriving from `esc`/`nl`.
- **If no helper exists yet, add a minimal one *in the same file as the renderer*** with at least HTML-escape → `**bold**` → `*italic*` → newline-preserving (`white-space: pre-wrap` CSS, no manual `<br>` insertion). Order matters: escape first, then strong, then em.
- **Audit *every* call site that consumes the AI response** when introducing the helper — a fresh panel that uses `textContent` silently regresses the formatting. Add a regression test asserting the new panel's element receives `innerHTML = mdToHtml(text)`, NOT `textContent = text`.

```javascript
// ✅ CORRECT: minimal in-file markdown helper for AI panels
function mdToHtml(s) {
  if (!s) return '';
  return esc(s)                                          // 1. HTML-escape first → XSS safe
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')  // 2. bold BEFORE italic
    .replace(/\*([^*]+)\*/g, '<em>$1</em>');             // 3. italic
  // Newlines preserved by CSS: .ai-panel { white-space: pre-wrap }
}
contentEl.innerHTML = mdToHtml(text);                    // ← NOT textContent

// ❌ WRONG: AI response in textContent → literal "**heading**" on screen
contentEl.textContent = text;
```

**XSS Prevention:** Always HTML-escape user/AI content before inserting as innerHTML:
```javascript
function escapeHtml(str) {
  return str.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
            .replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}
```

**Pre-commit grep audit** for new AI-display code paths:
```bash
# Find any textContent assignment near an AI/OpenAI response — these are usually bugs
grep -rn 'textContent\s*=\s*.*\(message\.content\|choices\[0\]\|aiResponse\|summary\|content\)' src/ public/
```

---

# Part 13: Third-Party Script Initialization

> 🔴 **Recurring Bug (Tickets #1565, #1566):** External analytics/survey scripts inserted via simple `<script src="...">` tag instead of proper IIFE initialization snippet, causing global objects (`window._sva`, etc.) to be `undefined`.

**Rules for third-party scripts:**
1. **Follow the vendor's official initialization snippet** — most require an IIFE that creates the script element dynamically and initializes a queue object
2. **Never use plain `<script src="...">` tags** for scripts that require client-side initialization
3. **Use Next.js `<Script>` component** with `strategy="afterInteractive"` for the initialization code
4. **Initialize the queue object** (e.g., `window._sva = window._sva || {}`) BEFORE the external script loads — this ensures API calls made before script load are queued

```tsx
// ✅ CORRECT: IIFE with queue initialization
<Script id="vendor-init" strategy="afterInteractive">
  {`(function(w) {
    var s = document.createElement('script');
    s.src = 'https://vendor.com/sdk.js';
    s.async = true;
    var e = document.getElementsByTagName('script')[0];
    e.parentNode.insertBefore(s, e);
    // Initialize queue BEFORE script loads
    w._vendorQueue = w._vendorQueue || {};
    w._vendorQueue.track = w._vendorQueue.track || function() {
      (w._vendorQueue.q = w._vendorQueue.q || []).push(arguments);
    };
  })(window);`}
</Script>

// ❌ WRONG: Simple script tag — no queue initialization
<script src="https://vendor.com/sdk.js" async />
```

### GTM-Managed Script Deduplication

> 🔴 **Recurring Bug (Tickets #1577, #1578):** A Survicate script was loaded both via a hardcoded `<script src="...">` in `<head>` AND dynamically by GTM (Google Tag Manager), causing duplicate execution. The hardcoded tag persisted across all pages despite GTM already managing the script.

**MANDATORY when adding or reviewing third-party scripts:**
1. **Check if the script is already managed by GTM** — search for the vendor name/URL in GTM configuration
2. **If GTM manages it**: Remove ALL static `<script>` tags for that vendor from HTML/layout files
3. **Search comprehensively**: `grep -rn 'vendor-name\|vendor-url' src/ public/` across layout.tsx, _document.tsx, and ALL public HTML files
4. **One source of truth**: Each third-party script should load from exactly ONE mechanism (GTM OR static tag, never both)
5. After removal, verify via DevTools Elements search that only the GTM-inserted script remains

---

# Part 14: PWA Implementation Checklist

> 🔴 **Recurring Bug (Tickets #1542-#1547 — 6 cascading bugs from a single PWA feature):** PWA implementation generated multiple follow-up bugs: build failure from webpack plugin, wrong icon sizes, missing service worker, broken install prompt.

**When implementing PWA features, follow this complete checklist:**

### manifest.json
- Place in `public/manifest.json`
- Link via `app/layout.tsx` metadata: `manifest: '/manifest.json'`
- Include icons at **correct pixel sizes**: 192x192 and 512x512 (verify actual dimensions, not just filename)

### Icons
> 🔴 **Ticket #1544:** Icon files named `icon-192x192.png` were actually 32x32 pixels — just renamed copies of favicon.

- **MUST verify actual pixel dimensions** after generating icons
- If resizing from a smaller source (e.g., 32x32 favicon), use proper image resizing (LANCZOS/bicubic), not just file copy/rename
- Use `sharp`, `Pillow`, or canvas API for resizing

### Service Worker
> 🔴 **Ticket #1545:** `sw.js` was missing entirely — returned 404.
>
> 🔴 **Ticket #2003 (cache-scope variant — CRITICAL for any auth-gated app):** A naïve `stale-while-revalidate` fetch handler that bypassed only `/api/*` cached authenticated HTML for protected routes (`/facilities`, `/dashboard`). After logout, the SW kept serving the cached authenticated tree — even after the session cookie AND DB session row were deleted. DevTools "Disable cache" does NOT disable SW caches; they are independent of HTTP cache. Logout looked broken end-to-end despite NextAuth + middleware working correctly.

- Create `public/sw.js` manually (see Build Compatibility below — no webpack plugins)
- Register in `app/layout.tsx`:
  ```tsx
  <Script id="sw-register" strategy="afterInteractive">
    {`if ('serviceWorker' in navigator) { navigator.serviceWorker.register('/sw.js'); }`}
  </Script>
  ```
- Service worker should cache **static assets ONLY** — never HTML / page documents / RSC payloads. Whitelist `/_next/static/*` and image/font extensions; `return` (without `event.respondWith()`) for everything else so the browser handles the request normally.
- **Exclude API routes** from caching (`/api/` paths) — BUT that alone is NOT sufficient if the SW caches HTML pages. The auth bug class (#2003) requires the cache scope to exclude ALL non-asset GETs, not just API routes.
- **Bump `CACHE_NAME`** (e.g., `app-v1` → `app-v2`) on any logic change so the `activate` listener evicts the old (possibly poisoned) cache.
- **Never include HTML routes** (`'/'`, `'/dashboard'`, etc.) in the `install`-time `STATIC_ASSETS` pre-cache list — that pre-fills the cache with a possibly-authenticated snapshot that will leak to other users / sessions.
- For auth-gated apps, see **`social_login_guide.md` §6.2** for the canonical SW fetch handler — it has the full pattern with `isStaticAsset()` whitelist, cache-version bump, and verification steps.

### Install Banner
> 🔴 **Ticket #1546:** Install button showed keyboard shortcut modal instead of native PWA prompt.

- Listen for `beforeinstallprompt` event and save the deferred prompt
- On install button click: **check deferred prompt FIRST** (before platform detection)
  ```javascript
  // ✅ CORRECT: Check deferredPrompt before platform-specific fallback
  function handleInstallClick() {
    if (deferredPrompt) {
      deferredPrompt.prompt();  // Native PWA install
      return;                    // Early return — skip fallbacks
    }
    // Platform-specific fallback only if no native prompt available
    if (isIOS) { /* iOS instructions */ }
    else { /* Desktop bookmark instructions */ }
  }
  ```

### Build Compatibility
> 🔴 **Ticket #1543:** `next-pwa` webpack plugin caused Turbopack build failure in Next.js 16+.

- **Do NOT use `next-pwa` or similar webpack-based PWA plugins** — they conflict with Turbopack (Next.js 16+ default)
- Implement PWA manually: `manifest.json` + `sw.js` + install banner component
- No changes needed to `next.config.ts`

---

# Part 15: Data Structure Refactoring Safety

> 🔴 **Recurring Bug (Tickets #1569, #1573):** When creating optimized/lite versions of data files (reducing array fields), all consuming code that references array indices broke silently — wrong data appeared in wrong fields (e.g., ward name displayed as phone number).

**MANDATORY when changing data array structures:**

1. **Map ALL index references** before modifying: `grep -rn 'D\[i\]\[' src/` or `grep -rn 'd\[' src/` to find every array index access
2. **Create an index mapping table** documenting old→new index for each field
3. **Update ALL consuming code** to use new indices — including:
   - Display/rendering code
   - Filter/validation logic (e.g., `badCoords` detection)
   - Detail view popups
   - Copy/export functions
4. **Verify no orphaned references** remain to old indices that now point to different data

```
// Example index mapping (facility_data.js → facility_data_lite.js):
// Original d[5] = phone    → Lite d[8] = phone
// Original d[16] = ward    → Lite d[5] = ward
// ⚠️ If code still reads d[5] expecting phone, it gets ward instead!
```

### Never Use Placeholder Return Values in Column Mappings

> 🔴 **Ticket #1595:** A survey table defined column render functions as `fn:(d,r)=>'-'` (hardcoded dash) for 6 columns including 法人名, FAX, 事業所番号. The data fields existed (d[12], d[11], d[13]) but were never referenced. All 20 rows showed '-' for these columns.

**MANDATORY**: When defining column/field mapping arrays for data display:
- **Every column MUST reference its actual data index** — never use `() => '-'` as a placeholder
- Before writing the mapping, verify the data structure comment/documentation to identify correct indices
- Use the fallback pattern `d[N] ? esc(d[N]) : '-'` — show real data when available, dash only when truly empty

```javascript
// ✅ CORRECT: Reference actual data indices with fallback
{ label: '法人名', fn: (d) => d[12] ? esc(d[12]) : '-' }
{ label: 'FAX',    fn: (d) => d[11] ? esc(d[11]) : '-' }

// ❌ WRONG: Hardcoded placeholder ignores real data
{ label: '法人名', fn: (d,r) => '-' }
{ label: 'FAX',    fn: (d,r) => '-' }
```

### Verify Grouping/Filter Fields Use Correct Indices

> 🔴 **Tickets #1597, #1598:** After a data structure change, `computeBadCoords` grouped facilities by `d[5]` (phone number) instead of `d[16]` (city). IQR outlier detection failed completely, leaving wrong coordinates unfiltered. A separate display bug showed city duplicated (`札幌市北区 札幌市北区`) because the pref fallback read `d[16]` (city) and then concatenated `d[16]` again.

**MANDATORY after ANY data index change:**
- Verify that **grouping keys** (e.g., group-by-city for outlier detection) reference the semantically correct field index
- Verify that **display concatenation** doesn't duplicate fields when fallback logic kicks in
- Test with data where the fallback/edge path is triggered (e.g., address missing prefecture prefix)

### Preserve ALL Fields When Splitting Data Files

> 🔴 **Ticket #1594:** A 68MB data file with 19 fields (d[0]~d[18]) was split into 47 prefecture files, but only 9 fields were preserved. This silently broke detail views across 4 tools — FAX, 運営法人名, 事業所番号, 利用可能曜日 all showed empty.

**MANDATORY when splitting/partitioning data files:**
- **Preserve 100% of fields** — never drop columns during a split operation
- **Verify field count** in output matches the source: `head -c 1000 output.js | grep -o ',' | wc -l`
- **Sample-check** at least one record from the split output against the original to confirm all indices map correctly
- The split operation should ONLY change the grouping — never the schema

---

# Part 16: AI Prompt Context — Dynamic Values

> 🔴 **Ticket #1562:** AI calculated age-based birth year using a hardcoded/wrong base year instead of the current year (75歳 → 1973年 instead of 1951年).

**When constructing prompts for AI/LLM API calls that involve date calculations:**
- **Always inject the current year dynamically**: `const currentYear = new Date().getFullYear();`
- Include explicit calculation instructions: `「現在は${currentYear}年です。年齢から生年月日を計算する場合: ${currentYear} − 年齢 = 生年」`
- Provide concrete examples in the prompt for the most common cases
- AI models do NOT reliably know the current date — always provide it explicitly

```javascript
// ✅ CORRECT: Inject current year into AI prompt
const currentYear = new Date().getFullYear();
const prompt = `現在は${currentYear}年です。利用者が75歳の場合、生年は${currentYear} - 75 = ${currentYear - 75}年です。`;
```

Request complete date formats in the prompt (e.g., `「生年月日は必ず○○年○月○日の形式で出力」`) to reduce year-only or malformed responses. For post-parse validation and fallback handling of incomplete AI responses, see Part 21.

---

# Part 18: Programmatic UI Selection — Visual Feedback Required

> 🔴 **Ticket #1580:** AI-parsed input auto-selected service chips internally, but chips appeared visually unselected. When users clicked a chip to "select" it, they actually deselected it (toggling off the hidden internal state). Users received incorrect results because visible state was inverted from internal state.

**MANDATORY when programmatically selecting/toggling UI elements (chips, checkboxes, toggles, radio buttons):**

1. **Always provide immediate visual feedback** matching the internal selection state — never leave auto-selected elements looking unselected
2. **Add a visual indicator** (pulse animation, highlight, checkmark, distinct background color) to distinguish AI/system-selected items from user-selected items
3. **Show a hint message** explaining auto-selections: e.g., `「自動検出: サービスA、サービスB（タップで選択解除できます）」`
4. **Ensure toggle behavior is intuitive** — if an element appears selected, clicking it should deselect it; if it appears unselected, clicking it should select it

```tsx
// ✅ CORRECT: Visual feedback for programmatic pre-selection
chips.forEach(chip => {
  if (aiSelectedServices.includes(chip.dataset.service)) {
    chip.classList.add('selected', 'ai-selected'); // Visual: selected + distinct style
    chip.setAttribute('aria-pressed', 'true');
  }
});
// Show hint about auto-selections
hintEl.textContent = `自動検出: ${aiSelectedServices.join('、')}（タップで選択解除できます）`;

// ❌ WRONG: Internal state set but no visual update
selectedServices = aiSelectedServices; // Internal array updated
// Chips still look unselected → user clicks to "select" → actually deselects
```

**Key insight:** When AI/parsing logic pre-selects options, the visual state and internal state MUST be synchronized before user interaction begins. A mismatch causes every subsequent user action to produce the opposite of expected behavior.

---

# Part 18.5: Disabled / Inactive Controls Must Look Disabled (MANDATORY)

> 🔴 **Ticket #1819:** A facility-detail comment form's `投稿` (submit) button was correctly `disabled` in the DOM when the textarea was empty — the accessibility tree confirmed it. But `detail.module.css` gave `:disabled` only an `opacity: 0.6` rule. On a solid green button, 60% opacity is barely perceptible — the button looked fully enabled and clickable. Users got no feedback that they had to type something first.

**MANDATORY whenever a control has a `disabled` (or otherwise inactive) state:**

1. **`opacity` alone is NOT a sufficient disabled style** — on solid-colored buttons a slight opacity drop is nearly invisible. The `:disabled` rule MUST change at least one *high-contrast* property: `background-color` (to a muted/grey surface token), `color` (to a muted text token), and `cursor: not-allowed`. Opacity may be layered on top, but never used by itself.
2. **Every CSS Module that styles a button/input MUST include the matching `:disabled` rule.** When you add a `.commentSubmitBtn` class, add `.commentSubmitBtn:disabled` in the same change. A `disabled` attribute with no `:disabled` CSS is the bug.
3. **When you update `:disabled` CSS for ANY button class, audit ALL other button classes in the same file and add missing `:disabled` rules.** A partial update (fixing `.submitButton:disabled` but leaving `.cancelButton:disabled` missing) causes visually-enabled disabled buttons on all un-fixed classes. See Part 78 for the full pattern and grep commands.
4. **Use the project's design tokens** so the disabled look matches the rest of the app — e.g. `background: var(--clr-surface-secondary); color: var(--clr-text-secondary);` — don't invent ad-hoc greys.
5. **The disabled *state* and the disabled *attribute* are driven by the same condition.** If the button is `disabled={!content.trim()}`, the `:disabled` style updates automatically the instant `content` changes — don't track a separate `isDisabled` style flag that can drift from the real attribute.

```css
/* ✅ CORRECT: high-contrast disabled state, not opacity-only */
.commentSubmitBtn:disabled {
  background: var(--clr-surface-secondary);
  color: var(--clr-text-secondary);
  cursor: not-allowed;
  opacity: 0.6; /* fine as an extra cue, never the only one */
}

/* ❌ WRONG: invisible on a solid-colored button */
.commentSubmitBtn:disabled { opacity: 0.6; }
```

**Regression test pattern (jsdom):** render the form and assert the submit button has the `disabled` attribute when the input is empty / whitespace-only, that it clears when valid text is entered, and that it returns when the field is emptied again. jsdom can't assert computed opacity/colour, so also read the `.module.css` and assert the `:disabled` selector sets `background` and `color` — not just `opacity` (same CSS-file assertion pattern used elsewhere in this guide).

---

# Part 18.6: Async Action Feedback — Loading, Success, Error, and Dismissal (MANDATORY)

> 🔴 **Recurring Bugs (Tickets #1836, #1843, #1844, #1845 — 4 tickets, same sprint, same elderly-detail and interviews pages):**
> - **#1843**: Three reflect buttons (アセスメント/担当者会議/ケアプラン) called a ~10s AI API and stayed **fully enabled with original labels** during the wait. The page looked frozen; users clicked the same button multiple times.
> - **#1844**: An STT error alert (`STT変換に失敗しました`) had **no close button and no auto-dismiss**. It persisted forever — through other interactions, modal opens, scrolling — until page navigation.
> - **#1845**: Assessment-reflect draft modal showed a `アセスメントに保存しました` success message **inside the still-open modal**, with `保存` still active. Users could (and did) save the same draft 2-3 times.
> - **#1836**: ケアプラン `+ 新規作成` button hit `POST /api/.../care-plans` which returned 500. The page showed the same `データベースエラー` it had on load — **no banner**, no feedback that the click did anything, no separation between "load failed" and "create failed".

**MANDATORY for any button that triggers an async operation (form submit, API call, AI call, file upload):**

1. **In-flight state on the clicked button** — set `disabled={loading}`, `aria-busy={loading}`, and **swap the label** to `生成中…` / `保存中…` / `作成中…`. The DOM `disabled` attribute alone is not enough; users do not inspect ARIA. The visible label change is what they read.
2. **Disable sibling buttons that race the same resource.** When the user clicks `アセスメント反映`, the other two reflect buttons (`担当者会議反映`, `ケアプラン反映`) must also be `disabled={loading}` — but their `aria-busy` stays `false` and their labels stay original. Pattern: track `loadingTarget: 'assessment' | 'conference' | 'care_plan' | null`; `disabled = loadingTarget !== null`, `aria-busy = loadingTarget === thisTarget`.
3. **`:disabled` CSS must visibly de-emphasise the button** (see Part 18.5). A `disabled` attribute with no `:disabled` style is invisible feedback. Pair with `cursor: not-allowed` and a muted background/colour — `opacity` alone is invisible on solid-coloured buttons during a 10s wait.
4. **Restore state in `finally{}`**, not just `then{}`. A network error must release the in-flight state too; otherwise the button stays disabled forever after a 500.
   ```typescript
   const onReflect = async (target: ReflectTarget) => {
     setLoadingTarget(target);
     try {
       const res = await fetch(`/api/interviews/${id}/reflect`, { method: 'POST', body: JSON.stringify({ target }) });
       if (!res.ok) throw new Error(await res.text());
       // ...handle draft...
     } catch (e) {
       setErrorMessage((e as Error).message);
     } finally {
       setLoadingTarget(null);                                                      // ← always
     }
   };
   ```

**MANDATORY for success/failure feedback on mutation endpoints (POST/PUT/DELETE):**

5. **Every mutation MUST render a distinct success or error banner**, separated from any page-load error banner. Bug #1836's load-error and create-error both showed `データベースエラー` from the same banner — users had no clue whether their click did anything. Use distinct `data-testid`s (`carePlanLoadError` vs `carePlanCreateMessage`) and distinct tone styling (success-green vs error-red):
   ```tsx
   {loadError && <div data-testid="carePlanLoadError" data-tone="error">{loadError}</div>}
   {createMessage && (
     <div data-testid="carePlanCreateMessage" data-tone={createMessage.kind}>
       {createMessage.kind === 'success' ? '新規作成しました' : `新規作成に失敗しました: ${createMessage.text}`}
     </div>
   )}
   ```
6. **Success banner phrasing must say what happened**, not echo the page state. `アセスメントに保存しました` (action result) beats `保存済み` (state). The user clicked → they want acknowledgement of THAT click.
7. **Network failure (`fetch` rejected) is a distinct path from HTTP-error-body failure** — both must produce an error banner, but the message differs (`ネットワークエラーが発生しました` vs the server's `error` body).

**MANDATORY for modals that contain a save/submit action (MANDATORY — Ticket #1845):**

8. **After a successful save, the modal must either close OR transform the action bar.** Three acceptable patterns:
   - **Auto-close** (1-2s after success — simplest, but the user may miss the success message)
   - **Hide the `保存` button, rename `キャンセル` to `閉じる`** (recommended for "I want to see what was saved" flows — the `キャンセル` label is misleading after a successful save because the data is already written)
   - **Disable `保存` + render an inline ✓ success indicator** (when the modal is heavyweight and dismissal must be explicit)
9. **Track a `draftSaved` (or `saved`) state**; on success → `setSaved(true)`. Reset on modal open and on entry of a NEW draft (so a fresh `アセスメント反映` click after a prior save shows the `保存` button again).
   ```tsx
   const [draftSaved, setDraftSaved] = useState(false);
   const openDraft = (target) => { setDraft(...); setDraftSaved(false); /* fresh modal */ };
   const onSave = async () => {
     try { await save(); setDraftSaved(true); }
     catch (e) { /* keep 保存 button visible for retry */ }
   };
   // In JSX:
   {!draftSaved && <button data-testid="draft-save-button" onClick={onSave}>保存</button>}
   <button data-testid="draft-cancel-button" onClick={closeDraft}>
     {draftSaved ? '閉じる' : 'キャンセル'}
   </button>
   ```
10. **On save failure, keep `保存` visible and re-enabled** so the user can retry. The "duplicate prevention" goal is preventing duplicate *successful* saves, not preventing all clicks.

**MANDATORY for error alerts / status messages anywhere in the page (MANDATORY — Ticket #1844):**

11. **Every transient alert MUST be dismissible** — either an explicit close (×) button or a timed auto-dismiss. Persistent alerts that only clear on page navigation are a UX bug. Use a close button for errors (users need time to read them); auto-dismiss (3-5s) is acceptable only for benign success toasts.
12. **Close-button accessibility:** `aria-label="閉じる"` (or `Close`), reachable via keyboard tab, and a real `<button>` element — not a `<div onClick>` (screen readers won't announce it).
   ```tsx
   {transcribeMessage && (
     <div role="alert" data-tone={transcribeMessage.kind}>
       <span>{transcribeMessage.text}</span>
       <button
         type="button"
         data-testid="transcribeMessageDismiss"
         aria-label="閉じる"
         onClick={() => setTranscribeMessage(null)}
       >×</button>
     </div>
   )}
   ```
13. **The same close pattern applies to BOTH success and error tones** — don't only dismiss errors. Users want to clear "saved" toasts to see the data underneath.

**Regression test pattern** (jsdom, deferred-promise pattern for in-flight states):
- For loading state: use a `Promise` that doesn't resolve immediately (`new Promise(r => { externalResolve = r; })`) so you can assert disabled+label state mid-flight, then call `externalResolve()` and `act(() => promise)` and assert the restored state.
- For each clicked button: assert `disabled=true`, `aria-busy="true"`, label `生成中…`. Sibling buttons: `disabled=true`, `aria-busy="false"`, original label.
- After resolution: all buttons re-enabled, labels restored.
- Failure path (`fetch` rejects / 502): same in-flight assertions + restored state in `finally`.
- For modals: assert `draft-save-button` disappears post-success, `draft-cancel-button` text becomes `閉じる`, and that opening a fresh draft resets both back.
- For dismissible alerts: assert clicking the close button removes the alert from the DOM (both error and success tones).
- For create feedback: assert `carePlanCreateMessage` with `data-tone="success"` on 200 and `data-tone="error"` on 500, and that it is a DIFFERENT testid from the page-load error banner.

---

# Part 19: Derived/Computed Field Cleanup — MANDATORY

> 🔴 **Ticket #1592:** Age field auto-computed a birthdate, but clearing the age field left the stale birthdate visible. The early-return guard (`if (isNaN(a)) return;`) skipped the cleanup path.

**MANDATORY when a form field auto-computes/derives values in other fields:**

1. **Clear derived fields when the source is cleared or invalid** — early-return guards for invalid input MUST clear dependent fields before returning
2. **Reset ALL derived representations** — hidden fields, formatted displays, and raw values

```javascript
// ✅ CORRECT: Clear derived fields on invalid/empty input
function onSourceInput(value) {
  const parsed = parseInt(value, 10);
  if (isNaN(parsed) || parsed < 0 || parsed > MAX) {
    // MUST clear derived fields before returning
    derivedField.value = '';
    hiddenField.value = '';
    formattedDisplay.textContent = '';
    return;
  }
  // Compute and set derived values...
}

// ❌ WRONG: Early return skips cleanup
function onSourceInput(value) {
  const parsed = parseInt(value, 10);
  if (isNaN(parsed) || parsed < 0 || parsed > MAX) return; // Stale derived values remain!
  // ...
}
```

**Checklist for auto-compute fields:**
- Identify ALL fields that are derived from the source input
- In the validation/guard clause, clear every derived field before `return`
- Include hidden fields (`type="hidden"`) that store formatted or raw versions
- Test: enter valid value → verify derived fields populate → clear source → verify derived fields also clear

---

# Part 19.5: Never Render Raw Enum / Code Values in the UI — Always Translate via a Central LABELS Map (MANDATORY)

> 🔴 **Recurring Bugs (Tickets #1838, #1849):**
> - **#1838**: Care-plan detail header rendered `要介護状態(スナップショット): 22` — the raw `care_state_code` from `user_certifications`. The 認定情報 tab on the same elderly's page correctly showed `要介護2` because it used a different translation path. POST `/api/elderly/[id]/care-plans` had `snapshotFromCurrentCertification()` write the raw code into `care_state_snapshot`, and the detail page rendered the column as-is.
> - **#1849**: Assessment form's 利用者情報 (読み取り専用) section rendered `性別: female` and `介護度: care2` — raw enum strings from the elderly API. `src/app/elderly/[id]/page.tsx` did the right translation via `GENDER_LABELS[v] ?? v`, but `AssessmentSection.tsx` (which calls the same API) skipped the lookup.

**MANDATORY whenever the schema uses a coded value (enum, lookup code, status int) that maps to a display label:**

1. **Centralise the mapping in `src/lib/labels.ts`** (or equivalent) — one `Record<Code, Label>` per coded column. Export it for re-use across every render site:
   ```typescript
   // src/lib/labels.ts — single source of truth
   export const GENDER_LABELS: Record<string, string> = {
     male: '男性',
     female: '女性',
     other: 'その他',
   };
   export const CARE_LEVEL_LABELS: Record<string, string> = {
     support1: '要支援1', support2: '要支援2',
     care1: '要介護1',   care2: '要介護2',   care3: '要介護3',   care4: '要介護4',   care5: '要介護5',
     independent: '自立',
   };
   export const CARE_STATE_LABELS: Record<string, string> = {
     '11': '要支援1', '12': '要支援2',
     '21': '要介護1', '22': '要介護2', '23': '要介護3', '24': '要介護4', '25': '要介護5',
     '01': '自立',
   };
   ```
2. **At EVERY render site that shows the column, apply the lookup:** `value ? LABELS[value] ?? value : '-'`. The `?? value` fallback preserves unknown codes for debugging (NEVER swallow with `'-'` — that hides data-quality bugs). The `value ? ... : '-'` outer guard renders `-` for `null` / `undefined` / empty string, matching the rest of the read-only-form convention.
   ```tsx
   // ✅ CORRECT: apply at EVERY render site, even if other tabs do the same
   import { GENDER_LABELS, CARE_LEVEL_LABELS, CARE_STATE_LABELS } from '@/lib/labels';
   <span data-testid="assessmentReadOnly-gender">
     {elderly.gender ? GENDER_LABELS[elderly.gender] ?? elderly.gender : '-'}
   </span>
   <span data-testid="assessmentReadOnly-careLevel">
     {elderly.care_level ? CARE_LEVEL_LABELS[elderly.care_level] ?? elderly.care_level : '-'}
   </span>
   <span data-testid="careStateSnapshot">
     {plan.care_state_snapshot ? CARE_STATE_LABELS[plan.care_state_snapshot] ?? plan.care_state_snapshot : '-'}
   </span>

   // ❌ WRONG: raw enum/code reaches the DOM
   <span>{elderly.gender}</span>                  {/* renders "female" */}
   <span>{plan.care_state_snapshot}</span>        {/* renders "22" */}
   ```
3. **Translate at the EARLIEST point — prefer the repository / API layer** over the render layer. Bug #1838 stored the raw code in the `care_state_snapshot` column itself; the right fix translates inside `snapshotFromCurrentCertification()` so the persisted value IS the label. Page-level fallback translation (`CARE_STATE_LABELS[snapshot] ?? snapshot`) is still required as a safety net for rows persisted before the fix:
   ```typescript
   // src/lib/repositories/carePlanRepo.ts — translate at the source of truth
   export async function snapshotFromCurrentCertification(userId: number): Promise<string | null> {
     const [rows] = await pool.query<RowDataPacket[]>(
       'SELECT care_state_code FROM user_certifications WHERE user_id = ? AND is_current = 1 LIMIT 1',
       [userId],
     );
     if (!rows.length) return null;
     const code = rows[0].care_state_code as string;
     return CARE_STATE_LABELS[code] ?? code;                          // ← store the LABEL, not the code
   }
   ```
4. **Sister-renderer audit when adding/changing a coded column** — `grep -rn "elderly.gender\|elderly.care_level\|care_state_snapshot"` across `src/` and confirm every JSX hit uses the LABELS lookup. Pages frequently get added later (assessment form, care-plan detail, conference dialog) and each new page is a fresh opportunity to leak the raw code.
5. **Test every page that shows the column.** Add `data-testid` to every renderer that goes through the LABELS map and write a regression test asserting label text appears (`要介護2`), not the code (`22`) or the enum (`care2`). Include the `null` → `-` case and the unknown-code → fallback case.

**Lockstep test pattern:**
```typescript
// src/test/lib/userCertificationValidation.test.ts
describe('CARE_STATE_LABELS / CARE_LEVEL_LABELS lockstep (Ticket #1838)', () => {
  it('every CARE_STATE_LABELS entry has a matching CARE_LEVEL_LABELS entry', () => {
    // Both maps describe the same domain — keep them in lockstep so renderers can use either.
    const carePlanCodes = new Set(Object.values(CARE_STATE_LABELS));
    const careLevelLabels = new Set(Object.values(CARE_LEVEL_LABELS));
    for (const label of carePlanCodes) expect(careLevelLabels.has(label) || label === '自立').toBe(true);
  });
});
```

---

# Part 20: Cross-Component Consistency — MANDATORY

> 🔴 **Recurring Bug (Tickets #1586, #1587 — 2 tickets, same root cause):** Multiple HTML tools (`bcp_generator.html`, `concentration_calc.html`, `social_resource_survey.html`, `nearby_care_finder.html`) all needed to load facility data by zipcode, but used different approaches — some called `FacilityLoader.loadByZipcode()` (correct, loads 1 file), others called `FacilityLoader.loadAll()` (wrong, loads all 47 files). This caused 11-second load times on Slow 4G for 3 of 4 tools.

**MANDATORY when multiple pages/components perform the same operation:**

1. **Audit ALL consumers before finishing** — when fixing a data-loading, API-calling, or shared-utility pattern in one file, `grep` for the same operation across ALL files:
   ```bash
   grep -rn 'loadAll\|loadByZipcode\|loadByLatLng' public/ src/
   ```
2. **Unify the calling pattern** — all consumers of a shared utility MUST use the same method/options for equivalent operations
3. **Prefer scoped loading over bulk loading** — when data can be filtered server-side or by category:
   - Zipcode → load only the relevant region file(s)
   - GPS coordinates → load only nearby region file(s)
   - Free-text search (no location context) → full load is acceptable as last resort
4. **Check for stale inline implementations** — older files may have copy-pasted loading logic that bypasses the shared utility

```javascript
// ✅ CORRECT: All 4 tools use the same scoped loading
// bcp_generator.html, concentration_calc.html, social_resource_survey.html, nearby_care_finder.html
const data = await FacilityLoader.loadByZipcode(zipcode);  // Loads 1-2 files

// ❌ WRONG: Some tools use bulk load for the same operation
const data = await FacilityLoader.loadAll();  // Loads 47 files unnecessarily
```

---

# Part 21: AI/LLM Response Parsing Robustness — MANDATORY

> 🔴 **Recurring Bug (Tickets #1600, #1601, #1602, #1610 — 4 tickets from one project):** AI-generated responses contained incomplete, malformed, or incorrect values: missing month/day in dates (`昭和14年` without `1月1日`), wrong era-year calculations (82歳 → 昭和14年 instead of 昭和19年), incomplete pattern recognition (`才` kanji variant missing from regex), and wrong category assignments (all services marked `その他` instead of `介護保険`).

## Parsing Robustness Rules

**1. Always validate and correct AI-computed values against known inputs:**
```javascript
// ✅ CORRECT: Cross-validate AI birth year against stated age
const expectedYear = currentYear - age;
if (Math.abs(aiBirthYear - expectedYear) > 1) {
  birthYear = expectedYear; // Override AI's wrong calculation
}
```

**2. Handle incomplete structured responses with fallback defaults:**
```javascript
// ✅ CORRECT: AI may return "昭和14年" without month/day
// Fallback regex matches year-only pattern and appends 1月1日
if (/^(明治|大正|昭和|平成|令和)\d+年$/.test(birthStr)) {
  birthStr += '1月1日'; // Append default month/day
}
```

**3. Cover ALL common variants when matching Japanese text patterns:**
```javascript
// ✅ CORRECT: Both formal and informal kanji for age
const agePatterns = [
  /(\d+)\s*歳/,  // Formal: 82歳
  /(\d+)\s*才/,  // Informal: 82才 (common in handwritten/casual text)
];
```

**4. Normalize AI category outputs with fuzzy matching:**
```javascript
// ✅ CORRECT: AI may return partial service names — normalize to official names
const SERVICE_NAMES = ['訪問介護', '通所介護', '訪問リハビリテーション', ...];
function normalizeServiceName(aiName) {
  const match = SERVICE_NAMES.find(s => aiName.includes(s) || s.includes(aiName));
  return match || aiName; // Fallback to original if no match
}
```

**5. Include explicit examples and constraints in AI prompts:**
- Inject current year and provide calculation examples (see Part 16 for full pattern)
- List valid output values: `種別区分は「介護保険」または「その他」のみ。以下のサービスは「介護保険」: 訪問介護, 通所介護, ...`

**6. AI must return empty string (not label text) when a value cannot be extracted — MANDATORY:**

> 🔴 **Recurring Bug (Ticket #1712):** When asked to extract a person's name from text that contained no name, the AI filled `userName` with the literal field label `"利用者氏名"` and `careManager` with `"ケアマネジャー氏名"`. These strings were then rendered verbatim in the printed preview (`利用者名 利用者氏名 殿`), making the document look broken.

**Prompt-side rules (Layer 1 — what the AI is told):**

1. **Use placeholder descriptors, not bare labels, in your JSON schema.** The AI copies whatever appears in the example. If you write `"userName": "利用者氏名"`, it will return `"利用者氏名"` when it has nothing real to put there.
   ```javascript
   // ✅ CORRECT: descriptor inside angle brackets signals "replace with real value"
   const schemaExample = {
     userName: '<利用者の氏名。入力に氏名がなければ "" を返す>',
     careManager: '<ケアマネジャーの氏名。入力になければ "" を返す>',
   };

   // ❌ WRONG: bare label — AI echoes it back verbatim
   const schemaExample = {
     userName: '利用者氏名',
     careManager: 'ケアマネジャー氏名',
   };
   ```
2. **State the empty-string rule explicitly** in the prompt, with a blocklist of forbidden values:
   ```
   氏名フィールドの特例（userName / careManager）:
   - 入力テキストに実名が一切ない場合は空文字列 "" を返すこと
   - 次の値は氏名として出力してはならない:
     - フィールドラベル名そのもの（例: "利用者氏名", "ケアマネジャー氏名", "氏名", "名前"）
     - 「(記載なし)」「(要アセスメント)」「不明」等のプレースホルダ表現
     - 「患者」「利用者」「対象者」「本人」等の一般呼称
   ```

**JS-side defense (Layer 2 — sanitize before assigning to DOM):**

Prompts can drift; always sanitize the AI response before it reaches the form field. A single-pass sanitizer with a blocklist prevents label echoes from being rendered even if the prompt regresses.

```javascript
// Blocklist covers label text + placeholder phrases + generic nouns
const NAME_LABEL_BLOCKLIST = new Set([
  '利用者氏名', 'ケアマネジャー氏名', 'ケアマネ氏名', '氏名', '名前',
  '(記載なし)', '（記載なし）', '(要アセスメント)', '（要アセスメント）',
  '不明', '患者', '利用者', '対象者', '本人',
]);

function sanitizeNameField(v) {
  if (typeof v !== 'string') return '';
  const trimmed = v.trim();
  if (!trimmed) return '';
  if (NAME_LABEL_BLOCKLIST.has(trimmed)) return '';
  return trimmed;
}

// Apply before assigning to the DOM — leaves the field empty on label echo so the user can type manually
const userName = sanitizeNameField(aiResponse.userName);
if (userName) document.getElementById('f_name').value = userName;
// (else: leave existing value / empty placeholder — do NOT assign the echoed label)
```

**Testability:** Give each AI-populated name field a stable `data-testid` (`userName`, `careManagerName`, …) so a unit test can drive `sanitizeNameField` end-to-end through the DOM. The test MUST cover:
- Label echo → field stays empty
- Real name → field populated
- `null` / `undefined` / non-string → field stays empty
- Prompt body assertion (the schema in the HTML contains the `<…>` descriptor, not the bare label)

**Rule of thumb:** any AI output that becomes a user-visible string on a printed/exported document needs both layers. Prompt alone is not enough; JS-only sanitization is not enough. Do both.

**7. AI may return wrong-type values (empty string, array, object) for a "string" field — coerce defensively (MANDATORY — Ticket #1842):**

> 🔴 **Ticket #1842:** The 担当者会議反映 prompt asked `gpt-4o-mini` for `minutes: "議事内容（要点を箇条書き）"`. The model interpreted the ambiguous wording and returned `minutes: ""` (empty) some calls, `minutes: ["項目1", "項目2", ...]` (array of strings) other calls, and `minutes: [{text: "..."}]` (array of objects) on yet other calls. The `parseDraft` code did `typeof minutes === 'string' ? minutes : ''` and silently dropped everything that wasn't a plain string → the 議事録 field was empty in the UI every time.

**Prompt-side rules — be explicit about the type AND format of every output field:**
- For string fields, write `"minutes": "string — 必須・空文字禁止・配列ではなく文字列のみ・改行区切り・3項目以上"`. Naming the type and the failure modes inline cuts the model's degrees of freedom.
- For "bulleted text" outputs, demand a specific delimiter and pin an example: `"minutes": "・項目1\n・項目2\n・項目3 形式の文字列"`. Without an example, the model picks JSON arrays.
- Add explicit prohibitions: `「配列やオブジェクトではなく必ず文字列で返すこと」`, `「空文字列禁止 — 内容を必ず3項目以上書くこと」`. Negative constraints work as well as positive ones for `gpt-4o`-class models.
- Capture the prompt body in tests (`expect(capturedPrompt).toContain('空文字禁止')`) so a future refactor that softens the wording fails CI.

**Parsing-side defense — coerce arrays/objects into the expected string shape:**
```typescript
// ✅ Helper: turn whatever the model returned into a usable string
function coerceListLikeToString(value: unknown, joiner = '\n'): string {
  if (typeof value === 'string') return value;
  if (!Array.isArray(value))     return '';
  return value
    .map(item => {
      if (item == null) return '';
      if (typeof item === 'string') return item;
      if (typeof item === 'object') {
        const obj = item as Record<string, unknown>;
        return String(obj.text ?? obj.content ?? obj.minute ?? obj.item ?? obj.value ?? '');
      }
      return String(item);
    })
    .map(s => s.trim())
    .filter(Boolean)
    .join(joiner);
}

// At every place that consumes a string-typed AI field
const minutes      = coerceListLikeToString(ai.minutes, '\n');
const participants = coerceListLikeToString(ai.participants, ', ');
```
The helper covers four model failure modes in one place: missing (undefined/null), wrong primitive (number/boolean), array of strings, array of objects with a known shape. Apply the helper to every prompt field whose type is `string` but whose contract is "list-like."

**Regression test fixtures**: feed the parser (a) a normal string response, (b) an array of strings, (c) an array of `{text}` / `{content}` / `{minute}` objects, (d) `null`, (e) `42`. Assert the parser always returns a non-empty trimmed string for cases (a)-(c) and an empty string for (d)-(e). Then capture the actual prompt sent to the model and assert the negative constraints are still present.

**8. When a field's value is knowable from the DB, prefer the DB over the AI's inference (MANDATORY — Ticket #1846):**

> 🔴 **Ticket #1846:** Assessment-reflect draft's `評価者` (evaluator) field came back as `'-'`. The prompt asked the AI to infer `assessor` from the interview text. The DB already had `interviews.conducted_by_name` populated from `users.name` JOIN — the AI was being asked to re-derive a value that was sitting one query away. When the AI couldn't pattern-match a name in the transcript, it returned null and the form rendered a literal dash. The user record was lost.

**Rule:** When the API route has a column from the DB that maps directly to a user-visible draft field, **inject that DB value AFTER the AI call** and let it OVERRIDE whatever the AI returned for that key. The AI gets to fill the "unknown" fields; the DB gets to fill the "known" fields.

```typescript
// ✅ CORRECT: DB injects authoritative values, AI fills the rest
async function buildDraft(interviewId: number, target: ReflectTarget) {
  const [rows] = await pool.query<RowDataPacket[]>(
    `SELECT i.id, i.transcript, i.conducted_by_name
     FROM interviews i WHERE i.id = ?`, [interviewId],
  );
  if (!rows.length) return null;
  const interview = rows[0];

  const aiResponse = await callOpenAi(buildPrompt(interview.transcript, target));
  const parsed     = parseDraft(aiResponse, target, /* conductedByName */ interview.conducted_by_name);
  return parsed;
}

function parseDraft(raw: string, target: ReflectTarget, conductedByName: string | null) {
  const ai = safeParseJson(raw) ?? {};
  if (target === 'assessment') {
    return {
      // ...other AI fields...
      assessor: conductedByName ?? null,                                   // ← DB overrides AI
    };
  }
}

// ❌ WRONG: AI gets to invent the assessor; DB value is unused
return { assessor: ai.assessor };                                          // null when AI can't pattern-match
```

**Apply when:**
- The field is a structured DB column (FK display name, status, owner, timestamp).
- The DB value is fresh enough to be correct (created/updated on the same record the AI is processing).
- Hallucinating the value has business consequences (accountability, audit trail, clinical record).

**Don't apply when:**
- The DB column is itself populated FROM the AI's prior pass (you'd just re-feed yesterday's hallucination).
- The user's intent is to have the AI re-extract / re-summarise the field from text.

**Regression test pattern:**
- Stub `pool.query` to return `conducted_by_name: 'admin'`.
- Stub the AI client to return `{assessor: null}` (model failed to extract) → assert the route's response has `assessor: 'admin'` (DB won).
- Then stub AI to return `{assessor: 'ケアマネ'}` (AI invented a different name) → assert the route's response is still `'admin'` (DB wins over AI).
- Stub DB `conducted_by_name: null` → assert response `assessor: null` (no name fabrication when DB is also empty).

---

# Part 21.5: Render All Rows With a Placeholder — Never Skip Empty Items on Preview/Print (MANDATORY)

> 🔴 **Tickets #1780, #1787:** Two parallel section renderers in `public/assessment_tool.html` had inconsistent empty-item handling: `adlSec()` always rendered every row (with `-` fallback for empty values), but `sec()` (NO.1 基本情報 / NO.2 課題分析 / NO.5 認知) used `if(r[1]){...}` to **skip the entire `<div class="pv-row">`** when the value was empty. On the preview/sheet view, the user saw a column of only the items they had filled in — looking like a checkmark-list of "active" items rather than the full structured form. Worse, #1780 had the same bug in `adlSec` previously (`if(val||note)`) which silently hid uninspected ADL/IADL rows so the preview looked like only "checked" items existed. Both fixes converged on the same rule: **always render the row, fall back to a placeholder for empty cells**.

**MANDATORY for preview / print / read-only / "確認" views that aggregate structured form data:**

1. **Render every defined row unconditionally** — do NOT guard a row's emit on `if (value)` / `if (val || note)` / `if (r[1])`. The schema-defined set of fields is the contract; missing user input is not a reason to drop the row.
2. **Use a single, consistent placeholder for empty cells** — `'-'` (full-width dash `'－'` is also acceptable for Japanese-heavy UIs, but pick one and use it everywhere).
3. **Keep the SAME placeholder across sibling renderers** — when one renderer (e.g., `adlSec`) and another (e.g., `sec`) describe the same kind of document, they MUST handle empties the same way. A divergence (one fills `-`, the other skips) is itself the bug.
4. **Preserve special-state styling** (e.g., `pv-na` for `'該当なし'`) — placeholder-fallback applies only to *missing* input, not to *intentionally answered* "not applicable" states.

```javascript
// ✅ CORRECT: Row always emitted, '-' fallback for missing value
function sec(title, rows) {
  let h = `<h3>${title}</h3>`;
  rows.forEach(r => {
    const nc = r[1] === '該当なし' ? ' pv-na' : '';     // preserve N/A styling
    const val = nl(esc(r[1])) || '-';                   // fallback for empty
    h += `<div class="pv-row${nc}"><span class="pv-label">${r[0]}</span><span class="pv-val">${val}</span></div>`;
  });
  return h;
}

// ❌ WRONG: empty rows skipped — preview looks like a filtered list
function sec(title, rows) {
  let h = `<h3>${title}</h3>`;
  rows.forEach(r => {
    if (r[1]) {                                          // ← skips empty rows entirely
      const nc = r[1] === '該当なし' ? ' pv-na' : '';
      h += `<div class="pv-row${nc}"><span class="pv-label">${r[0]}</span><span class="pv-val">${nl(esc(r[1]))}</span></div>`;
    }
  });
  return h;
}
```

**Sister-function audit rule:** when you find one renderer with `if (value)` skipping, **search every other renderer in the same file** (`grep -n 'if (r\[1\])\|if (val' file.html`) and apply the same fix in the same commit. Half-fixed parity is itself a follow-up bug (Ticket #1780 was filed because #1775 fixed only one of the renderers).

**Regression test pattern**:
- Read the HTML source with `fs.readFileSync`, locate the renderer function with regex, and assert the body **does NOT** contain `if (r[1])` / `if (val || note)` / equivalent guards.
- Assert the value expression contains an `|| '-'` fallback (or whatever placeholder you standardised on).
- Assert `pv-na` class wiring is preserved.

## Part 21.5.1: React/TSX View-Mode — Never Gate an Entire Row on `array.length > 0` (MANDATORY — Ticket #2160)

> 🔴 **Ticket #2160:** `CareConferenceSection.tsx`'s 閲覧モード (read-only view) wrapped the entire `会議出席者一覧` table row inside `{attendees.length > 0 && <tr>...</tr>}`. When a conference record had zero attendees registered, the row vanished from the DOM entirely — indistinguishable from "this field doesn't exist". All other scalar null/empty fields displayed `'-'` consistently. The array-backed row silently disappeared instead. Fix: always render the row; show `'-'` when the array is empty or null.

**MANDATORY for React/TSX 閲覧モード / detail-view / read-only panels:**

1. **Never guard a detail row on `array.length > 0`** — the label row belongs to the schema, not to the data. An empty array means "no items registered", which MUST be visually distinguishable from "this field is not shown here".
2. **Always render the row structure (`<tr>`, `<div>`, or equivalent)**; conditionally render only the *cell content* — show `'-'` when the array is `null`, `undefined`, or `.length === 0`.
3. **Never let React render the literal string `"null"` or `"undefined"`** — guard with `attendees && attendees.length > 0 ? ... : '-'`, not a bare `{attendees}` or `{String(attendees)}`.
4. **This applies to every array-backed field** (attendees, tags, items, certifications, co-signatories, etc.) — if you write `{list.length > 0 && <row>}` in a view-mode block, replace it with the pattern below.

```tsx
// ❌ WRONG: Row vanishes when array is empty — users can't tell "none registered" from "not supported"
{attendees.length > 0 && (
  <tr data-testid="careConferenceViewAttendeesRow">
    <th>会議出席者一覧</th>
    <td>{attendees.map(a => a.name).join('、')}</td>
  </tr>
)}

// ✅ CORRECT: Row always in the DOM; '-' for empty/null
<tr data-testid="careConferenceViewAttendeesRow">
  <th>会議出席者一覧</th>
  <td>
    {attendees && attendees.length > 0
      ? attendees.map(a => a.name).join('、')
      : '-'}
  </td>
</tr>
```

**Regression test**: add three test cases — empty array (`[]`), `null`/`undefined`, and a populated array. Assert the row is **always present in the DOM** (`getByTestId` must not throw), shows `'-'` for the empty cases, shows names for the populated case, and never renders the literal `"null"` or `"undefined"`.

---

# Part 21.6: "AI-generated" / "Reflects your input" Routes MUST Actually Call the AI AND Persist the User Input (MANDATORY — Tickets #1983, #1984)

> 🔴 **Ticket #1983 (`/api/care-plans/from-interview`):** The UI advertised "面談記録から自動生成" (AI-generated care plan from interview record). The route had a `mode='auto'` branch (probe) and a `mode='new_version'` branch (create). **Neither branch actually called OpenAI.** Both INSERTed an empty `care_plans` row with all 7 content fields = `null` and returned `201 Created`. The success toast `面談記録からケアプランを作成しました` was displayed — but the user opened the draft to an entirely blank form. The feature shipped as a placeholder that pretended to do AI work.
>
> 🔴 **Ticket #1984 (`/api/elderly/{id}/care-plans` "memo" flow):** The "簡単メモから自動生成" dialog text **explicitly stated** "入力内容は利用者及び家族の意向欄に反映されます。" The frontend collected memo text in `memoText`, but `handleCreateFromMemo` POSTed `{ plan_kind: 1 }` — `memoText` was NEVER in the body. The server-side route had no `memoText` parameter, so even if the body had carried it, the value would have been dropped. The user typed text, saw a success toast, and got an empty draft. The dialog's promise was a complete lie.
>
> **Shared root cause:** the UI promises a transformation (AI generation, "reflects your input"). The server-side handler either skips the transformation entirely, or never receives the input it needs to perform it. Both ship as 201 success responses with empty content — the silent worst-case for user trust.

**MANDATORY whenever you build a server route invoked by a UI affordance whose label or dialog text promises a transformation of user input (AI generation, "auto-populate from X", "reflect your data", "use template Y"):**

1. **Trace the user input from form → fetch body → route handler signature → DB write in the SAME PR.** Every named field on the dialog ("memo", "interview record", "source plan") must appear in:
   - the form's `useState` / form values,
   - the `fetch()` body the handler sends,
   - the route's input schema / `validateXxxInput`,
   - the SQL `INSERT … (…, memo_col, …) VALUES (?, …, ?)` bind list,
   - the response shape returned to the client.
   Any gap in this chain — the field is in the form but not the body, in the body but not the route signature, in the route signature but not the INSERT — is the bug. Grep the field name across all five layers; every layer should match.
2. **If the affordance says "AI generates X", the route MUST call the LLM and write the LLM's output to the persisted columns.** Empty draft + success toast is a data-correctness bug, not a graceful degradation. The route's `_doExecute` (or equivalent) signature looks like:
   ```ts
   const aiContent = await generateAIDraftContent({ sourceRecord, userMemo, plan_kind });
   if (!aiContent) {
     // Graceful fallback (Section 7 below) — but the response MUST tell the UI
     return NextResponse.json({ item, aiGenerated: false }, { status: 201 });
   }
   await updateCarePlan(insertId, { ...buildPlan1UpdateFromAI(aiContent) });
   return NextResponse.json({ item, aiGenerated: true }, { status: 201 });
   ```
3. **Return an `aiGenerated: boolean` flag in the response** so the frontend can pick the correct toast text. Without the flag, the UI cannot distinguish a real AI fill from a graceful-failure empty draft — and the user is misled either way.
4. **Whitelist the columns the AI is allowed to write to.** Define `buildPlan1UpdateFromAI(ai): Partial<CarePlanRow>` that returns ONLY the fields you intend the AI to populate (e.g., 7 specific columns for `plan_kind=1`). Never spread the raw AI JSON into the DB — the model will invent extra keys (`status`, `version`, `id`) and corrupt sibling columns.
5. **`mode='auto'` (probe) must NOT write empty drafts that look like the "real" thing.** The probe returns `{ alreadyExists: true | false }` and only INSERTs after a real branch decision. If the probe creates a placeholder row, the user has no way to tell "AI never ran" from "AI ran and produced no content".
6. **Make AI failure paths graceful AND visible.** When the OpenAI call fails (no key, network error, non-2xx, JSON parse error), catch and return `aiGenerated: false`. The frontend MUST show a different toast in that case (`空の下書きを作成しました。内容を直接入力してください。`), NOT the same success message.
7. **One unit-test-per-promise.** For every promise the UI makes about what an action will do, write one integration test that asserts the persisted row has the promised content. The Ticket #1983/#1984 regressions both ship past a "201 returned" test; they only fail a "row has memo text in `living_aspiration`" test.

```ts
// ✅ CORRECT: end-to-end wiring + graceful AI failure flag

// Frontend (CarePlanTab.tsx) — memo flows from the form into the POST body
async function handleCreateFromMemo(memoText: string, officeName: string, officeAddress: string) {
  if (!memoText.trim()) { showToast('メモを入力してください', 'error'); return; }
  const res = await fetch(`/api/elderly/${elderlyId}/care-plans`, {
    method: 'POST',
    body: JSON.stringify({
      plan_kind: 1,
      living_aspiration: memoText,            // ← memo lands in the persisted column
      office_name_snapshot: officeName,       // ← parallel prefill fields
      office_address_snapshot: officeAddress,
    }),
  });
  const json = await res.json();
  if (json.aiGenerated === false) {           // ← UI honors the graceful-fallback flag
    showToast('空の下書きを作成しました。内容を直接入力してください。', 'warn');
  } else {
    showToast('メモからケアプランを作成しました。内容を確認して保存してください。', 'ok');
  }
  setSelectedId(json.item.id);
}

// Route (src/app/api/care-plans/from-interview/route.ts) — AI is invoked AND content is written
async function generateAIDraftContent({ interview, plan_kind }: Args): Promise<AIContent | null> {
  if (!process.env.OPENAI_API_KEY) return null;
  try {
    const r = await fetch('https://api.openai.com/v1/chat/completions', { /* ... */ });
    if (!r.ok) return null;
    const body = await r.json();
    return JSON.parse(body.choices[0].message.content);
  } catch { return null; }
}

if (mode === 'new_version') {
  const insertId = await insertEmptyDraft({ user_id, plan_kind });
  const ai = await generateAIDraftContent({ interview, plan_kind });
  if (ai) {
    // Whitelisted columns only — never spread raw AI JSON
    await updateCarePlan(insertId, buildPlan1UpdateFromAI(ai));
  }
  const item = await getCarePlanById(insertId);
  return NextResponse.json({ item, aiGenerated: ai !== null }, { status: 201 });
}

// ❌ WRONG (Ticket #1983): "AI generation" path doesn't call AI
if (mode === 'new_version') {
  const insertId = await insertEmptyDraft({ user_id, plan_kind });   // empty row
  const item = await getCarePlanById(insertId);
  return NextResponse.json({ item }, { status: 201 });                // success, but blank
}

// ❌ WRONG (Ticket #1984): form input never reaches the body
async function handleCreateFromMemo(memoText: string) {
  await fetch('/api/elderly/{id}/care-plans', {
    method: 'POST',
    body: JSON.stringify({ plan_kind: 1 }),     // ← memoText vanished here
  });
}
```

**Field-trace grep audit (run for every "uses X" promise the UI makes):**
```bash
field=memoText                    # or interview_id, source_plan_id, etc.
target_col=living_aspiration      # the persisted column the field should populate

# 1. UI handler captures the field
rg -n "\b$field\b" src/components/

# 2. fetch body carries the field
rg -nE "body:\s*JSON\.stringify\([^)]*\b$field\b" src/components/

# 3. Route handler reads the field
rg -n "\b$field\b" src/app/api/

# 4. SQL writes the field to the promised column
rg -n "\b$target_col\b" src/lib/repositories/

# Any layer with zero matches = broken contract
```

**Regression test pattern** (one per UI promise — these belong in the API route test file):
```ts
// Test 1: AI generation path writes AI-derived content (Ticket #1983)
jest.spyOn(global, 'fetch').mockResolvedValue(new Response(JSON.stringify({
  choices: [{ message: { content: JSON.stringify({ living_aspiration: 'AIの本文', care_policy: '方針' }) } }],
})));
const res = await POST(new NextRequest('/api/care-plans/from-interview', {
  method: 'POST', body: JSON.stringify({ interview_id: 421, plan_kind: 1, mode: 'new_version' }),
}));
const body = await res.json();
expect(body.aiGenerated).toBe(true);
expect(body.item.living_aspiration).toBe('AIの本文');     // ← not null, not undefined, real AI content
expect(body.item.care_policy).toBe('方針');

// Test 2: Memo flow persists the memo to the promised column (Ticket #1984)
const res = await POST(new NextRequest('/api/elderly/124/care-plans', {
  method: 'POST',
  body: JSON.stringify({ plan_kind: 1, living_aspiration: '在宅希望、週2回リハビリ' }),
}));
const row = await getCarePlanById((await res.json()).item.id);
expect(row.living_aspiration).toBe('在宅希望、週2回リハビリ');   // ← dialog's promise verified

// Test 3: Graceful AI failure → aiGenerated: false (so UI can show correct toast)
jest.spyOn(global, 'fetch').mockResolvedValue(new Response('', { status: 500 }));
const res = await POST(/* same as Test 1 */);
const body = await res.json();
expect(body.aiGenerated).toBe(false);
expect(body.item.living_aspiration).toBeNull();          // empty draft, not corrupted
```

**Generalisation:** the same rule applies to any "AI assist" / "auto-fill from template" / "import from spreadsheet" / "summarize this conversation" affordance. The promise the user reads on the dialog button MUST be exactly what the route does — and the response body MUST carry a flag the UI can use to pick the right toast when the transformation gracefully fails. Empty success is worse than visible failure.

---

# Part 22: Conditional Status/Success Banners — MANDATORY

> 🔴 **Recurring Bug (Tickets #1611, #1612 — same page, same banner):** A "data auto-reflected" banner appeared unconditionally whenever `?from=careplan` was in the URL, regardless of whether actual data (services, care level, address) was reflected. Users saw "services reflected" when zero services were transferred.

**MANDATORY for status/confirmation banners and success messages:**

1. **Never show success banners based solely on URL params or data presence** — validate that the operation actually produced results
2. **Check the actual outcome**, not just that the trigger condition existed:
   ```javascript
   // ✅ CORRECT: Show banner only when data was actually reflected
   const entriesBefore = getServiceEntries().length;
   loadServicesFromData(cpData.services);
   const entriesAfter = getServiceEntries().length;
   const hasValidCareLevel = cpData.careLevel >= 1 && cpData.careLevel <= 5;
   const hasAddress = cpData.address && cpData.address.trim() !== '';

   if (entriesAfter > entriesBefore) {
     banner.textContent = 'サービス内容を自動反映しました';
     banner.style.display = 'block';
   } else if (hasValidCareLevel || hasAddress) {
     banner.textContent = '要介護度・住所を反映しました';
     banner.style.display = 'block';
   }
   // No data reflected → no banner

   // ❌ WRONG: Unconditional banner on URL param
   if (url.includes('from=careplan')) {
     banner.style.display = 'block'; // Shows even when nothing was reflected
   }
   ```
3. **Differentiate banner messages** based on what was actually reflected (services vs. metadata only vs. nothing)

---

# Part 23: Multi-Source Field Fallback — MANDATORY

> 🔴 **Ticket #1609:** Address was read exclusively from a readonly field (`f_addr_auto`) populated only by zip-code lookup. In the primary AI-assisted flow, AI populated the editable field (`f_addr`) instead, leaving `f_addr_auto` empty. No fallback existed, so address was always empty in the AI flow.

**MANDATORY when form fields can be populated from multiple sources (API lookup, AI parsing, manual entry):**

1. **Implement a fallback chain** reading from the most authoritative source first, falling back to alternatives:
   ```javascript
   // ✅ CORRECT: Fallback chain for address
   const address = document.getElementById('f_addr_auto').value  // Source 1: API lookup (most reliable)
                || document.getElementById('f_addr').value        // Source 2: AI-populated or user-typed
                || '';                                             // Source 3: empty default
   ```
2. **Document the population sources** for each field in comments when multiple paths exist
3. **Test all population paths** — if a field can be set by API, AI, or user, verify data flows correctly from each source

---

# Part 24.5: List/Search Counter Zero-State and Boundary Math — MANDATORY

> 🔴 **Ticket #1802:** The search-results counter on `/facilities` displayed `0 件中 1〜0 件を表示` when a keyword matched zero rows. The start index was computed as `(page - 1) * pageSize + 1` and rendered unconditionally, so even with `total === 0` the user saw the nonsensical range `1〜0`. The "naive arithmetic + render-always" pattern produces invalid output for every empty-result state.

**MANDATORY whenever you render a "showing X to Y of N items" / "N 件中 X〜Y 件を表示" counter:**

1. **Clamp the start index to 0 when `total === 0`.** The formula `(page - 1) * pageSize + 1` is only valid when there is at least one row. With zero rows, both the start AND end must be `0`.
2. **Clamp the end index with `Math.min`, never assume `page * pageSize` rows exist on the final page.** On a partial last page, `end = Math.min(page * pageSize, total)`.
3. **Same rule applies in any language stack** — Next.js client component, API route response, server-rendered HTML, and email templates all need this clamp.

```tsx
// ✅ CORRECT: clamp both ends, valid for total=0, partial last page, single page, etc.
const start = total === 0 ? 0 : (page - 1) * pageSize + 1;
const end   = Math.min(page * pageSize, total);
const label = `${total} 件中 ${start}〜${end} 件を表示`;
// total=0 → "0 件中 0〜0 件を表示"
// total=1, page=1, size=20 → "1 件中 1〜1 件を表示"
// total=45, page=3, size=20 → "45 件中 41〜45 件を表示"

// ❌ WRONG: no clamp → "0 件中 1〜0 件を表示" on empty result
const start = (page - 1) * pageSize + 1;
const end   = page * pageSize;
const label = `${total} 件中 ${start}〜${end} 件を表示`;
```

**Required regression test cases (boundary value coverage)** — every paginated list page MUST have a test asserting the counter label for all four:

| `total` | `page` | `pageSize` | Expected label                       |
| ------- | ------ | ---------- | ------------------------------------ |
| 0       | 1      | 20         | `0 件中 0〜0 件を表示`                |
| 1       | 1      | 20         | `1 件中 1〜1 件を表示`                |
| 40      | 1      | 20         | `40 件中 1〜20 件を表示` (full page)  |
| 45      | 3      | 20         | `45 件中 41〜45 件を表示` (partial)   |

**Audit pattern** — when implementing any new list/search/table page, grep for sibling pagination components and verify they share the same clamp:

```bash
rg -n "件中.*〜.*件を表示|of \\d+ items|showing \\d+ to" src
rg -n "\\(page - 1\\) \\* pageSize \\+ 1" src       # find every start-index calc
# Each hit should be immediately preceded or replaced by a `total === 0 ? 0 :` clamp.
```

**Also clamp the "next page" navigation button.** A page index can drift past the last valid page if the user is on page N and a filter change drops the result count. Compute `totalPages = Math.max(1, Math.ceil(total / pageSize))` and clamp `page = Math.min(page, totalPages)` on every render.

---

# Part 25: Polling UI — Terminal State Handling (MANDATORY)

> 🔴 **Recurring Bug (Tickets #1620, #1622, #1630, #1632 — 4 tickets from polling UIs):** Progress/status pages that poll an API failed to handle terminal states correctly: progress stuck at 50% on failure, `completed_at` not set, infinite loading on 404, no navigation after completion.

## State Machine Completeness for Status Fields

**MANDATORY when updating a record to a terminal status (failed, completed, canceled):**

1. **Reset ALL progress indicators** on failure — set `progress = 0` (or 100), not just `status = FAILED`. Frontend should also defensively reset: `if (status === FAILED) progress = 0` (Ticket #1620)
2. **Set ALL terminal timestamps** — `completed_at` MUST be set for both success AND failure terminal states, not just success (Ticket #1622)
3. **Update ALL related fields atomically** — when transitioning to a terminal state, update status + progress + timestamps + error_message in a SINGLE SQL statement:
   ```typescript
   // ✅ CORRECT: All terminal fields updated together
   await pool.execute(
     'UPDATE scripts SET status = 3, progress = 0, error_message = ?, completed_at = NOW() WHERE id = ?',
     [sanitizedError, scriptId]
   );

   // ❌ WRONG: Only status updated — progress stays at 50%, completed_at stays NULL
   await pool.execute('UPDATE scripts SET status = 3, error_message = ? WHERE id = ?', [error, scriptId]);
   ```

## Polling Page Edge Cases

**MANDATORY for pages that poll an API endpoint:**

1. **Handle 404 responses** — stop polling immediately and show "not found" UI with navigation. Never keep polling a 404 endpoint indefinitely (Ticket #1630)
2. **Provide navigation on completion** — when polling detects a terminal state (success), either auto-redirect to the result page OR show a prominent "View Result" button. Never strand the user on a completed progress page with only a "Back to list" option (Ticket #1632)
3. **Frontend defensive rendering** for failure states:
   ```tsx
   // ✅ CORRECT: Override progress display for failure status
   const displayProgress = data.status === 3 ? 0 : data.progress;
   // Show failure-specific UI
   if (data.status === 3) {
     return <FailureUI error={sanitizeDisplayError(data.error_message)} />;
   }
   // Auto-redirect on completion
   if (data.status === 2) {
     router.push(`/scripts/${id}`);
   }
   ```

---

# Part 26: Retry Buttons Must Retry, Not Navigate (MANDATORY)

> 🔴 **Ticket #1646:** The `🔄 もう一度試す` retry button on `/convert/loading`'s error state called `router.push('/stt')`, forcing users to re-select their file. The pending audio was already in storage — the retry just needed to re-call `/api/stt`.

**MANDATORY for retry buttons shown on in-page error states:**
- **Retry means re-execute the failed operation** in the current page using the already-available inputs — not navigate back to the source/form page
- Keep a separate "go back" / "choose different file" link if users need to change inputs; do NOT conflate "retry" with "back to start"
- Retry handler pattern: reset error state + reset progress/message + re-invoke the same async function that originally failed

```tsx
// ✅ CORRECT: retry re-runs the failed call in place
const [pageState, setPageState] = useState<'loading' | 'error'>('loading');
const [error, setError] = useState<string | null>(null);
const run = useCallback(async () => { /* calls /api/stt */ }, []);
const handleRetry = () => {
  setError(null);
  setProgress(0);
  setMessage('');
  setPageState('loading');
  run(); // re-call the same operation
};

return <>
  <button data-testid="retryButton" onClick={handleRetry}>🔄 もう一度試す</button>
  <Link href="/stt">STTページに戻る</Link> {/* separate "change input" path */}
</>;

// ❌ WRONG: retry discards state by navigating back to source
const handleRetry = () => router.push('/stt'); // user must re-upload
```

---

# Part 27: Edit Mode Cancel Must Reset Local State (MANDATORY)

> 🔴 **Ticket #1642:** `TranscriptView`'s cancel button exited edit mode but did NOT reset `editedText` back to the original `script.transcript`. The DB value was preserved, but the UI kept showing the dirty edited value until a full page reload. Users thought their edits had been saved.

**MANDATORY for any edit-in-place UI (edit → modify → save/cancel):**
- **On cancel, reset the draft state to the original server value** — don't just flip an `isEditing` flag
- Also reset any derived "has unsaved changes" indicator (`hasChanges`, `isDirty`)
- When re-entering edit mode later, the draft state must initialize from the current server value, not the last-abandoned draft

```tsx
// ✅ CORRECT: cancel resets content to server-side original
const [content, setContent] = useState(script.content);
const [isEditing, setIsEditing] = useState(false);
const [hasChanges, setHasChanges] = useState(false);

const handleCancel = () => {
  setContent(script.content);  // reset draft to original
  setHasChanges(false);         // clear dirty flag
  setIsEditing(false);
};
const handleEdit = () => {
  setContent(script.content);  // re-initialize from current server value
  setIsEditing(true);
};

// ❌ WRONG: only toggles mode, leaves edited value in UI
const handleCancel = () => setIsEditing(false); // content still shows the edited text
```

**MANDATORY when the edit form lives inside a tabbed detail page (Ticket #1932):**

> 🔴 **Ticket #1932:** On `/elderly/[id]`, cancelling 基本情報 edit jumped the user from 基本情報 tab to 面談記録 tab. The tabs component owned `activeTab` internally and re-derived it from URL `?tab=` query params on re-render. The cancel handler unmounted the edit form, which triggered an `?tab=` reset to a stale default, landing the user on the wrong tab. The user's mental model — "I opened this from the 基本情報 tab, cancel should keep me here" — was violated.

- **The tabbed container component MUST accept `tabIndex` / `onTabChange` props from the parent page** when the page also drives tab transitions (cancel / save / navigation). Internal `useState` for `activeTab` is fine only when the page has zero other tab transitions.
- **Lift `activeTab` to the parent page** (initialized from URL `?tab=`) so cancel/save handlers can call `setActiveTab(N)` explicitly. The tabs component becomes a controlled component when `tabIndex` prop is provided, falls back to internal state when omitted (so other call sites still work).
- **`handleCancel` on edit forms inside tabs MUST explicitly set the tab index** to the tab the form was opened from — do NOT rely on the tabs component to "remember" which tab was active. Mount/unmount cycles re-derive from URL and clobber implicit state.
- **Regression test pattern**: simulate edit → cancel on each editable tab; assert the active tab after cancel matches the tab the edit was opened from. Use `getByRole('tab', { name: ..., selected: true })` to check the post-cancel tab without relying on internal state.

```tsx
// ✅ CORRECT: parent owns activeTab, cancel explicitly returns to the originating tab
const searchParams = useSearchParams();
const [activeTab, setActiveTab] = useState(() => Number(searchParams.get('tab') ?? 0));

return (
  <ElderlyTabs
    tabIndex={activeTab}
    onTabChange={setActiveTab}
    onCancelBasicEdit={() => setActiveTab(0)}   // ← explicit return to 基本情報
    onCancelCareEdit={() => setActiveTab(1)}    // ← explicit return to 介護情報
  />
);

// ❌ WRONG: relies on the tabs component's internal state to "stay" on cancel
function ElderlyTabs() {
  const [active, setActive] = useState(0);
  // Cancel handler re-renders the tabs from URL params → active resets unpredictably
}
```

**MANDATORY when an edit form lives inside a SUB-tab inside a parent tab (Ticket #1955):**

> 🔴 **Ticket #1955:** `/elderly/[id]` → ケアプラン tab → `居宅サービス計画書 1` sub-tab → click 編集. Switching to the `居宅サービス計画書 2` sub-tab then back to sub-tab 1 left sub-tab 1 **still in edit mode** with all textboxes visible and the user's stale draft populated. `switchSubTab(tab)` only updated `activeSubTab` and `saveMessage`; the per-sub-tab `editing1`/`editing2` flags and `form1`/`form2` drafts were never reset on tab departure.

- **Sub-tab navigation is an implicit cancel for the leaving sub-tab.** When the user clicks a different sub-tab, treat the departing sub-tab the same as if they pressed 編集 → キャンセル: reset `editingN` to `false`, roll `formN` back to the server-side value via your `toFormShape(serverData)` helper. Otherwise stale drafts re-appear on re-entry and look like a save bug.
- **Re-clicking the active sub-tab MUST be a no-op** — early-return from `switchSubTab` when `tab === activeSubTab`. Otherwise clicking the current tab unintentionally exits edit mode and discards in-progress text.
- **Sub-tab navigation must NEVER fire a PUT/POST on its own.** Reset is a pure client-side rollback. Regression test: `await user.click(sub2); await user.click(sub1); expect(fetchSpy).not.toHaveBeenCalled();`.
- **Same rule applies to every "switch sub-view" UX**: pill tabs, segmented controls, accordions toggling sibling panels, modal step navigation. The fact that the new view re-mounts does NOT reset the sibling view's state — sibling state stays in the parent's `useState`.

```tsx
// ✅ CORRECT: sub-tab switch resets the leaving sub-tab's draft + edit flag
const switchSubTab = (next: 1 | 2) => {
  if (next === activeSubTab) return;                       // ← re-click is a no-op
  // Roll the LEAVING sub-tab back to server values
  if (activeSubTab === 1 && planDetail) {
    setForm1(toPlan1Form(planDetail));
    setEditing1(false);
  } else if (activeSubTab === 2 && planDetail) {
    setForm2(toPlan2Form(planDetail, weekly));
    setEditing2(false);
  }
  setActiveSubTab(next);
  setSaveMessage(null);
};

// ❌ WRONG: only updates activeSubTab — stale edit form re-appears on return
const switchSubTab = (next: 1 | 2) => {
  setActiveSubTab(next);
  setSaveMessage(null);
  // editing1/editing2 + form1/form2 untouched → leaking state across sub-tabs
};
```

**Regression test pattern (sub-tab round-trip):**
1. Render the parent tab; activate sub-tab 1; click 編集; type into a field.
2. Click sub-tab 2 → assert sub-tab 1 is no longer mounted as the active panel, that no PUT/POST was fired, that the user's typed text was discarded (the typed-into field re-mounts with server values on return).
3. Click sub-tab 1 → assert it is in **view mode** (no 保存/キャンセル buttons, no edit textboxes), and that the field shows the server value, not the discarded draft.
4. Re-click the active sub-tab → assert no state mutation (open edit forms stay open, no rollback fires).
5. Run the same test in reverse (sub-tab 2 → 1 → 2) so both branches are covered.

---

# Part 27.5: List-Item CRUD Completeness — Render Edit, Delete, AND Detail Affordances (MANDATORY)

> 🔴 **Tickets #1778, #1790:** Two parallel list-item bugs in the same release:
> - **#1778:** Resident care-plan records were rendered read-only — no `編集` / `削除` buttons. The sibling list on `/elderly/<id>` already had them; the new section was copy-pasted without the action row. There was no way to fix a typo once a care plan was created.
> - **#1790:** The `ケアプラン` tab on `/elderly/<id>` had `編集` / `削除` but no `詳細` link. The `/care-plans/[id]` page existed and held 8 sub-tabs (居宅サービス計画書, 週間サービス計画表, etc.) but was unreachable from any UI — only by typing the URL.

**MANDATORY whenever you render a list of user-created records that the user can return to and modify:**

1. **For every list row, render the full affordance set the record type supports**:
   - **`詳細` (or equivalent)** when a dedicated detail page exists (`/<resource>/[id]`). MUST be a `<Link href="/<resource>/${id}">`, NOT a `<button onClick={router.push()}>` (see Navigation Rules, Ticket #838).
   - **`編集` button** when the record is editable (opens an in-place form or modal).
   - **`削除` button** when the record is deletable, with `window.confirm()` before firing DELETE.
2. **Cross-check sibling list components** before shipping a new one — if `ListA` over the same entity shows `編集` / `削除`, the new `ListB` MUST also show them. A `git grep -n 'carePlanDelete-\|carePlanEdit-'` finds the existing pattern; mirror it.
3. **Detail-page reachability test** — for every page under `app/<resource>/[id]/page.tsx`, there MUST be at least one UI surface (list, card, sidebar) that links to it. If a detail page exists but no list links to it, the page is dead (Ticket #1790).
4. **testid conventions** — use `<verb><Entity>-<id>` so tests, debugging, and Browser Test all find the same handles:
   - `data-testid={`carePlanDetail-${p.id}`}`
   - `data-testid={`carePlanEdit-${p.id}`}`
   - `data-testid={`carePlanDelete-${p.id}`}`
5. **The supporting API route must exist** — a `削除` button calling `fetch('/api/.../<id>', { method: 'DELETE' })` is useless if the route is GET/POST only. When adding edit/delete to a list, audit `app/api/<resource>/[id]/route.ts` for `PUT`/`DELETE` exports (see "All HTTP Methods Must Survive Route Refactors", Part 6).

```tsx
// ✅ CORRECT: complete row with Detail Link + Edit + Delete + matching testids
<li className={styles.item} key={p.id}>
  <div className={styles.itemBody}>{p.title}</div>
  <div className={styles.itemActions}>
    <Link href={`/care-plans/${p.id}`} data-testid={`carePlanDetail-${p.id}`} className={styles.detailLink}>
      詳細
    </Link>
    <button data-testid={`carePlanEdit-${p.id}`} onClick={() => onEdit(p)}>編集</button>
    <button data-testid={`carePlanDelete-${p.id}`} onClick={() => onDelete(p.id)}>削除</button>
  </div>
</li>

// ❌ WRONG: read-only list — user has no way to fix mistakes or open the full record
<li>{p.title}</li>
```

**Pre-commit grep audit** for new resource-list components:
```bash
# If the file references a list of records but has no Edit/Delete/Detail, flag it
git diff --name-only | xargs grep -l 'map.*\.id' | while read f; do
  echo "=== $f ==="; grep -nE 'Detail|Edit|Delete|削除|編集|詳細' "$f" || echo "  ⚠️  no action affordances found"
done
```

**Regression test pattern**:
- Render the list with at least two items. For each item, assert `getByTestId(`<verb><Entity>-${id}`)` exists for *every* supported verb (Detail / Edit / Delete).
- For the Detail link: assert it is an `<a>` (not `<button>`) and `getAttribute('href')` matches `/<resource>/${id}`.
- For the Delete button: spy on `window.confirm`, click, assert `fetch(`/api/.../<id>`, { method: 'DELETE' })` was called.
- A test that only checks Edit while the bug is missing Delete still passes — assert the **full triple** per row.

---

# Part 27.6: Detail Page Must Mirror Every List Column AND Every API Field (MANDATORY)

> 🔴 **Ticket #1803:** The facility list view (`/facilities`) displayed a `種別` column with the facility's `facility_type` value, and `GET /api/facilities/[id]` returned the same `facility_type` field. But the detail page at `/facilities/[id]` did NOT render a `施設種別` row anywhere — the field was simply missing from the JSX. All other nullable fields (都道府県, 市区町村, 郵便番号, 定員) had rows with `'-'` placeholders, only `facility_type` had no row at all. The bug shipped because the detail page was built by reading the schema but not cross-referencing the list view or the API response shape.

**MANDATORY whenever you build or modify a detail page (`app/<resource>/[id]/page.tsx`):**

1. **Open the corresponding list view (`app/<resource>/page.tsx`) and the API route (`app/api/<resource>/[id]/route.ts`) BEFORE you start.** Make a side-by-side checklist of fields from each source. The detail page MUST render every field from both — fewer fields than the list is a regression, fewer fields than the API is a leaky integration.
2. **Treat nullable fields like every other field — render the label and use a `'-'` (or chosen) placeholder when null/undefined.** Conditional rendering (`{value && <Row>}`) is the primary failure mode: the page looks "tidy" but is actually missing rows the schema promised.
3. **Match list-view column labels.** If the list shows `種別` and the API returns `facility_type`, the detail page row label MUST be the same user-facing label users learned in the list (here: `施設種別` was acceptable because the design vocabulary in this codebase prefixes detail labels with `施設` for context; do not invent a new label like `カテゴリ` that doesn't appear in either source).
4. **Keep coexisting badge + row.** If the list shows a value as a badge (e.g., `facilityTypeBadge`), the detail page may also show that badge — but it MUST also include the labeled row so users on a screen reader / desktop scan can find the field by name. Badge-only is not a substitute for a row.
5. **Stable `data-testid` per row.** Use `data-testid="<fieldName>"` on the row container so detail-page parity can be asserted in tests. For Ticket #1803 the new row got `data-testid="facilityType"`.

```tsx
// ✅ CORRECT: every API field rendered, nullable fields get '-' placeholder, badge + row coexist
return (
  <dl className={styles.grid}>
    {item.facility_type ? (
      <span data-testid="facilityTypeBadge" className={styles.badge}>{item.facility_type}</span>
    ) : null}
    <div data-testid="facilityType" className={styles.row}>
      <dt>施設種別</dt><dd>{item.facility_type || '-'}</dd>
    </div>
    <div data-testid="prefecture" className={styles.row}>
      <dt>都道府県</dt><dd>{item.prefecture || '-'}</dd>
    </div>
    <div data-testid="city" className={styles.row}>
      <dt>市区町村</dt><dd>{item.city || '-'}</dd>
    </div>
    {/* ...every other API field, in the same order as the list table columns ... */}
  </dl>
);

// ❌ WRONG: nullable field omitted entirely — user can't see "this facility has no type" vs "this page doesn't support type"
return (
  <dl>
    {item.facility_type && <Badge>{item.facility_type}</Badge>}
    {/* no 施設種別 row at all — list & API have the field, detail page silently drops it */}
    <div><dt>都道府県</dt><dd>{item.prefecture || '-'}</dd></div>
  </dl>
);
```

**Pre-commit parity audit:**

```bash
# Extract API response field names from the detail route
rg -n "^\s*\w+:" src/app/api/<resource>/\[id\]/route.ts

# Extract column accessors / displayed fields from the list page
rg -n "item\.\w+|row\.\w+" src/app/<resource>/page.tsx

# Confirm every field shows up in the detail page JSX
rg -n "item\.\w+" src/app/<resource>/\[id\]/page.tsx
```

Every field that appears in the API response or the list-view accessor MUST also appear in the detail page output. Drop nothing; placeholder everything.

**Regression test pattern (jsdom)** — three cases per nullable field:

```tsx
import { render, screen } from '@testing-library/react';

it('renders 施設種別 row when value is present (Ticket #1803)', () => {
  render(<FacilityDetail facility={{ ...mock, facility_type: '特養' }} />);
  const row = screen.getByTestId('facilityType');
  expect(row).toHaveTextContent('施設種別');
  expect(row).toHaveTextContent('特養');
});

it('renders 施設種別 row with "-" when value is null', () => {
  render(<FacilityDetail facility={{ ...mock, facility_type: null }} />);
  const row = screen.getByTestId('facilityType');
  expect(row).toHaveTextContent('施設種別');
  expect(row).toHaveTextContent('-');
});

it('badge and row coexist when value is present', () => {
  render(<FacilityDetail facility={{ ...mock, facility_type: '特養' }} />);
  expect(screen.getByTestId('facilityTypeBadge')).toBeInTheDocument();
  expect(screen.getByTestId('facilityType')).toBeInTheDocument();
});
```

**The detail-vs-list-vs-API field parity check is now part of every Browser Test review** — Browser Test reads the API response and flags any field present in the list or response but missing from the detail DOM.

## Part 27.6.1: Repository Detail Queries MUST LEFT JOIN to Expose FK Display Names (MANDATORY — Ticket #1823)

> 🔴 **Ticket #1823:** `/elderly/[id]` detail view did not display `担当ケアマネージャー` (assigned care manager) at all, even though `PUT /api/elderly/[id]` correctly saved `care_manager_id=1` and the edit form re-opened with the right pre-selected value. Two compounding gaps:
> 1. `elderlyRepo.getElderlyById()` selected only the raw `care_manager_id` FK — it did NOT LEFT JOIN `care_managers` to expose a human-readable `care_manager_name`.
> 2. The detail page JSX had no `担当ケアマネージャー` row to render even if the name had been present.
> The data was correctly *stored* and correctly *editable*, but never *displayable*, because the read path silently dropped it.

This part extends Part 27.6 — the parity rule (list ⇄ API ⇄ detail) only works if the API response actually CARRIES the displayable name. FK columns by themselves are not displayable; integer IDs in the UI are user-hostile.

**MANDATORY when a detail page references a foreign key:**

1. **Identify every FK column in the detail row** (`*_id` suffix is the strong signal: `care_manager_id`, `insurer_id`, `category_id`, `assigned_user_id`, etc.).
2. **For each FK, the detail repository query MUST LEFT JOIN the referenced table and SELECT its display column(s)** — typically `name`, `display_name`, `code+name`, or the equivalent. **LEFT JOIN, never INNER JOIN** — a NULL FK (unassigned) must still return the parent row with a NULL name, not drop the row entirely.
3. **The response interface (`ElderlyRow`, etc.) MUST add the joined display column** so the API contract is honored at the type level and frontend autocomplete catches missing fields. Without the interface update, the JOIN succeeds silently but TypeScript callers think the field doesn't exist.
4. **The detail page MUST render a row per FK display name** — see Part 27.6 — using the placeholder `'-'` when null, so the row is visible on screen even for unassigned records.

```ts
// ✅ CORRECT: src/lib/repositories/elderlyRepo.ts
//    LEFT JOIN every FK to its master/parent table, alias as <fk_root>_name
export interface ElderlyRow {
  id: number;
  name: string;
  care_manager_id: number | null;
  care_manager_name: string | null;   // ← exposed via JOIN, NOT just care_manager_id
  insurer_id: number | null;
  insurer_name: string | null;        // ← same pattern for every FK
  // ...
}

export async function getElderlyById(id: number): Promise<ElderlyRow | null> {
  const [rows] = await pool.query<RowDataPacket[]>(`
    SELECT
      e.*,
      cm.name AS care_manager_name,
      mi.name AS insurer_name
    FROM elderly_persons e
    LEFT JOIN care_managers cm ON cm.id = e.care_manager_id   -- LEFT, not INNER
    LEFT JOIN m_insurers    mi ON mi.id = e.insurer_id        -- LEFT, not INNER
    WHERE e.id = ?
    LIMIT 1
  `, [id]);
  return (rows[0] as ElderlyRow) ?? null;
}

// ❌ WRONG: only FK IDs returned — frontend has no displayable name without a second round trip
const [rows] = await pool.query(`SELECT * FROM elderly_persons WHERE id = ? LIMIT 1`, [id]);
```

**Same rule for list endpoints** — `GET /api/elderly` must also JOIN if the list view shows the manager name; do NOT make the frontend issue N+1 queries for `/api/care-managers/{id}` per row.

**Pre-commit grep audit:**
```bash
# Find every *_id FK referenced in detail page JSX...
rg -nE "\\b\\w+_id\\b" src/app/<resource>/\\[id\\]/page.tsx

# ...and confirm the matching *_name is selected in the repository
rg -nE "LEFT JOIN|AS \\w+_name" src/lib/repositories/<resource>Repo.ts
```

**Regression tests (Ticket #1823 patterns):**
1. **Repo test**: insert a row with `care_manager_id=1`, insert a `care_managers` row id=1 name=`'admin'`, call `getElderlyById(...)`, assert `care_manager_name === 'admin'`. Then set `care_manager_id=null`, assert the parent row still returns (LEFT JOIN check) with `care_manager_name === null`.
2. **API contract test (jest)**: mock the DB, call the route handler, assert `body.care_manager_name` is in the response keys (not just `care_manager_id`).
3. **Detail page test (jsdom)**: render the detail page with `care_manager_name: 'admin'` → assert `getByTestId('elderlyInfoCareManager')` shows `担当ケアマネージャー` label + `admin` value. Render again with `care_manager_name: null` → assert the row still renders with `-` placeholder (matches Part 27.6 rule).

---

# Part 27.7: UI Must Surface Every Backend Capability — API Response Fields AND Available Routes (MANDATORY)

> 🔴 **Tickets #1807, #1808:** Two pages shipped backend features the UI never exposed:
> - **#1808:** `GET /api/facilities` was changed to return `is_favorited` for every list item, but the `/facilities` table had no favorite column — the field arrived in every response and was simply unused. Users could not see or toggle favorites from the list.
> - **#1807:** `/facilities/[id]` rendered only static info fields, even though `GET /api/facilities/[id]` returned `is_favorited` and a full comments CRUD API (`GET/POST /api/comments`, `PUT/DELETE /api/comments/[id]`) was implemented and working. The favorites toggle and the comments section existed only as backend code with no UI surface.

Part 27.6 covers rendering API fields as **read-only rows**. This part covers the rest: when an API field or route implies an **interactive capability**, the UI must provide the control for it.

**MANDATORY when building or modifying a page backed by an API:**

1. **Every field in the API response must be either displayed or deliberately used.** A field like `is_favorited` is not informational text — it implies a toggle. If the response carries it, the page must render the affordance (a ★/☆ button), wire it to the mutating route, and reflect the boolean as initial state. An unused response field is a missing feature, not dead weight.
2. **Audit the route directory for the resource before you finish.** For a page about `facility`, list every implemented route and verb: `grep -rE '^export async function (GET|POST|PUT|DELETE)' src/app/api/facilities src/app/api/comments src/app/api/favorites`. Every implemented verb implies a UI surface — `POST /api/comments` ⇒ a comment form; `DELETE /api/comments/[id]` ⇒ a delete button; `POST/DELETE /api/favorites` ⇒ a toggle. A working route with no caller is a half-shipped feature.
3. **List view and detail view must expose the same capability.** If the detail page has a favorites toggle, the list rows should have one too (and vice versa) — `is_favorited` is returned by *both* endpoints. Don't let a capability appear on one surface and silently vanish on the other.
4. **Wire mutations optimistically with rollback**, consistent with the rest of this guide: update local state immediately, call the route, and on failure revert state + `logger.warn` (no toast unless the page already uses one). Treat a `409` from a duplicate-favorite POST as "already in the desired state", not an error (see Part 6, POST/INSERT section).
5. **`data-testid` on every new affordance** — `favoriteToggle-${id}`, `commentSubmit`, `commentDelete-${id}` — so Browser Test and unit tests can assert the capability is actually reachable.

**Pre-commit audit:**
```bash
# Fields the API returns ...
rg -n "is_favorited|created_at|updated_at" src/app/api/facilities
# ... must each be referenced by the page that consumes that API
rg -n "is_favorited" src/app/facilities/page.tsx src/app/facilities/\[id\]/page.tsx
# Routes that exist ...
rg -lE "^export async function (POST|PUT|DELETE)" src/app/api/comments src/app/api/favorites
# ... must each have a caller in the UI
rg -n "/api/comments|/api/favorites" src/app
```

**Regression test pattern:** for each consumed API field, render the page with the field `true` and `false` and assert the affordance reflects it; for each mutation, click the control and assert `fetch` was called with the right route + method; assert the rollback path on a mocked non-2xx response.

---

# Part 28: Single Source of Truth for Action Buttons (MANDATORY)

> 🔴 **Ticket #1648:** `/convert/result` rendered two sets of copy/download buttons — `result-actions-top` (labeled `📋 コピー` / `⬇️ ダウンロード`) and `result-actions-bottom` (labeled `📋 テキストをコピー` / `⬇️ テキストをダウンロード`). Both called identical handlers. The label divergence confirmed unintentional duplication, not intentional top/bottom UX.

**MANDATORY for pages with action buttons (copy, download, delete, submit):**
- **Render each action exactly once** unless there is a deliberate UX reason (e.g., top + bottom for very long lists). Deliberate duplication must use **identical labels** and be called out in the component's comment.
- If you find yourself copy-pasting a button row, extract it into a single component and mount it once
- When writing regression tests, assert counts: `expect(screen.getAllByTestId('copyButton')).toHaveLength(1)`
- Before committing, search the rendered output for duplicate handlers: `grep -n 'onClick={handle' src/app/path/page.tsx`

```tsx
// ✅ CORRECT: single action row with canonical testids
<div className={styles.actionsRow}>
  <button data-testid="copyButton" onClick={handleCopy}>📋 テキストをコピー</button>
  <button data-testid="downloadButton" onClick={handleDownload}>⬇️ テキストをダウンロード</button>
</div>

// ❌ WRONG: two rows, same handlers, different labels
<div className={styles.resultActionsTop}>
  <button onClick={handleCopy}>📋 コピー</button>
  <button onClick={handleDownload}>⬇️ ダウンロード</button>
</div>
/* ...textarea... */
<div className={styles.resultActionsBottom}>
  <button onClick={handleCopy}>📋 テキストをコピー</button>
  <button onClick={handleDownload}>⬇️ テキストをダウンロード</button>
</div>
```

---

# Part 24: Inter-Page Data Transfer Completeness — MANDATORY

> 🔴 **Ticket #1608:** When passing care plan data to a calculator page via `sessionStorage`, the `address` field was omitted from the payload. The calculator needed the address for regional pricing lookup but received only `careLevel` and `services`. The feature worked after manually adding `address` to the payload.

**MANDATORY when transferring data between pages via sessionStorage, URL params, or postMessage:**

1. **List ALL fields the destination page needs** before building the payload — check the destination's `load` function to see what it reads
2. **Build the payload explicitly** with all required fields:
   ```javascript
   // ✅ CORRECT: Include all fields the destination uses
   const payload = {
     careLevel: getCareLevel(),
     services: getServices(),
     address: getAddress(),   // Don't forget non-obvious fields!
   };
   sessionStorage.setItem('cp_unit_data', JSON.stringify(payload));
   ```
3. **Validate completeness** by checking the destination's parsing code for all field references: `grep -n 'cpData\.' public/destination_page.html`
4. When adding new features to a destination page that need additional data, **update ALL source pages** that build the transfer payload

---

# Part 29: File Upload API Route — Guards, Timeouts, Error Body Parsing (MANDATORY)

> 🔴 **Ticket #1659:** User uploaded a 14.9MB MP3 → UI showed only `"エラーが発生しました / 変換に失敗しました"`. Root cause: the STT API route (`/api/stt`) was missing empty-file / oversize guards, the Whisper `fetch()` had no timeout (hung until Next.js killed it), and the error-body parser assumed JSON (Whisper sometimes returns HTML/text on 5xx → `response.json()` threw and the frontend fell back to the generic message). Plus a deprecated `experimental.serverComponentsExternalPackages` key was polluting the log with warnings that hid the real cause.

**Apply whenever building an API route that accepts uploads and forwards them to an external service (Whisper, OpenAI Files, S3 multipart, ffmpeg, etc.):**

1. **Guard empty and oversize uploads FIRST, before any external call**
   ```typescript
   const MAX_BYTES = 25 * 1024 * 1024; // match the upstream (Whisper: 25MB)
   if (!file || file.size === 0) {
     return NextResponse.json({ error: '音声ファイルが空です' }, { status: 400 });
   }
   if (file.size > MAX_BYTES) {
     return NextResponse.json({ error: 'ファイルサイズが大きすぎます' }, { status: 413 });
   }
   ```
   Return the specific allowlisted message (see User-Facing Error Message Sanitization) — the sanitizer must also include these strings, or the user still sees the generic fallback.

2. **Wrap every external `fetch()` in an AbortController with an explicit timeout** — Next.js will eventually kill a hung request, but by then the client has already shown a generic timeout. Pick a budget slightly under your route's effective deadline (Whisper: ~4 minutes).
   ```typescript
   const ac = new AbortController();
   const t = setTimeout(() => ac.abort(), 4 * 60 * 1000);
   try {
     const upstream = await fetch(WHISPER_URL, { method: 'POST', body: form, signal: ac.signal, headers });
     // ... handle response
   } catch (err) {
     if ((err as Error)?.name === 'AbortError') {
       return NextResponse.json({ error: '音声認識がタイムアウトしました' }, { status: 504 });
     }
     logger.error('whisper fetch failed', { error: (err as Error).message });
     return NextResponse.json({ error: '通信エラーが発生しました' }, { status: 502 });
   } finally {
     clearTimeout(t);
   }
   ```
   Distinguish `AbortError` → 504 from any other network throw → 502 so retries and user messaging can differ.

3. **Read upstream error bodies text-first, THEN try JSON** — upstream services return HTML error pages, plain text, or truncated JSON on failure. `response.json()` on those throws and the route crashes into a 500 with no signal.
   ```typescript
   if (!upstream.ok) {
     const rawText = await upstream.text();
     let parsed: unknown = null;
     try { parsed = JSON.parse(rawText); } catch { /* upstream returned non-JSON */ }
     const message = (parsed as any)?.error?.message || rawText.slice(0, 500);
     logger.warn('upstream non-ok', { status: upstream.status, body: rawText.slice(0, 500) });
     // Pass-through for 413 so the client can show the oversize message without re-translating
     if (upstream.status === 413) {
       return NextResponse.json({ error: 'ファイルサイズが大きすぎます' }, { status: 413 });
     }
     return NextResponse.json({ error: sanitizeDisplayError(message) }, { status: 502 });
   }
   ```

4. **Capture ffmpeg / subprocess stderr and log it** (Ticket #1659 — ffmpeg failures were silent because stderr was discarded). Use `spawn` and attach a `data` listener on `stderr`, or `execFile` with `{ encoding: 'utf8' }` and log the captured `stderr` on non-zero exit. Never swallow it — the stderr string is usually the only clue.

5. **Frontend: wrap `fetch()` in try/catch AND guard `response.json()`** — the client-side loader (e.g., `convert/loading/page.tsx`) must survive both transport errors and non-JSON error bodies.
   ```typescript
   let res: Response;
   try {
     res = await fetch('/api/stt', { method: 'POST', body: formData });
   } catch {
     setError('通信エラーが発生しました'); // transport-level failure (DNS, offline, CORS)
     return;
   }
   const text = await res.text();
   let payload: any = null;
   try { payload = JSON.parse(text); } catch { /* non-JSON error body */ }
   if (!res.ok) {
     setError(mapStatusToMessage(res.status, payload?.error));
     return;
   }
   ```
   Extract a helper like `mapStatusToMessage(status, message)` — do not duplicate the 400/413/502/504 → Japanese-string mapping across pages (same reason as `sanitizeDisplayError`).

6. **Update `sanitizeDisplayError`'s allowlist whenever you add a new API error string** — the API returning `'音声ファイルが空です'` is useless if the sanitizer maps it to `'処理に失敗しました'`. After step 1 above, add each new string to `KNOWN_API_MESSAGES` in the same change (Ticket #1659: required adding `音声ファイルが空です`, `ファイルサイズが大きすぎます`, `音声認識がタイムアウトしました`, `通信エラーが発生しました`).

7. **Use stable Next.js config keys** — `experimental.serverComponentsExternalPackages` was renamed to top-level `serverExternalPackages` (stable). Deprecated keys log warnings on every request and drown out real error logs.
   ```typescript
   // ✅ next.config.ts (current)
   const nextConfig = { serverExternalPackages: ['fluent-ffmpeg'] };

   // ❌ deprecated — emits warning on every start
   const nextConfig = { experimental: { serverComponentsExternalPackages: ['fluent-ffmpeg'] } };
   ```

**Checklist** (add these tests whenever you touch an upload route):
- Empty file (`new File([], 'x.mp3')`) → 400 with specific error
- Oversize file (size just above `MAX_BYTES`) → 413 with specific error
- Upstream returns non-JSON 500 body → route returns 502 with sanitized message (no parser crash)
- Upstream takes >timeout → `AbortError` path → 504 with timeout message
- ffmpeg exits non-zero → stderr captured in logs
- 413 passthrough preserves the user-facing message end-to-end

---

# Part 30: SEO Metadata — Canonical, Open Graph, Sitemap, Robots (MANDATORY)

> 🔴 **Recurring Bug Pattern (Tickets #1723–#1729 — 7 SEO tickets in one sprint):** Multiple compounding issues in Next.js App Router metadata: missing canonical, mismatched og:url, sub-page metadata bleeding from root, sitemap conflicts, CSR-hidden tool links, and orphan pages. **Apply ALL rules below when adding/editing pages with metadata.**

## 30.1 Home Page Must Be a Server Component (CRITICAL for SEO)

> 🔴 **Ticket #1724:** Home page (`src/app/page.tsx`) had `'use client'` + `<Suspense fallback="Loading...">`. Googlebot only saw `Loading...` — every tool-card link was invisible to crawlers, leaving all tool pages orphan. The fix was removing `'use client'` and rendering tool links statically.

**Rules:**
- The root home page (`src/app/page.tsx`) MUST be a **Server Component** (no `'use client'` directive at top of file).
- Tool/navigation lists rendered on the home page MUST be **module-level constants** (e.g., `const TOOLS = [...]` outside the component) — NEVER fetched via `useEffect` / `useState`.
- If interactive widgets are needed (carousels, dropdowns, animations), extract them into separate `'use client'` components and import — keep the page shell server-rendered.
- Use `<h1>` for the hero headline and `<h2>` for section titles — semantic hierarchy improves SEO.
- **Verification before completing the ticket:**
  1. Run `npm run build && npm run start`.
  2. `curl -s http://localhost:3000/ | grep -F '<a href='` — confirm every tool link appears in the **raw server-rendered HTML** (before any JS executes).
  3. Confirm `<h1>` text is present in the raw HTML (not inside a `Loading...` Suspense fallback).

## 30.2 Canonical & openGraph.url Must Match Byte-for-Byte (Trailing Slash Trap)

> 🔴 **Ticket #1729:** Home page had `alternates.canonical: '/'` and `openGraph.url: 'https://www.minnanocare.jp/'` in `app/layout.tsx`. Next.js's metadata API auto-stripped the trailing slash because `trailingSlash` defaults to `false`, producing `<meta property="og:url" content="https://www.minnanocare.jp">` (no slash) while the browser's `link.href` getter normalized canonical to `https://www.minnanocare.jp/` (with slash). Result: byte-mismatch broke social-sharing crawlers.

**Rules:**
- Canonical and `openGraph.url` for the **same page** MUST be byte-identical strings — including the trailing slash.
- The metadata API's `alternates.canonical` and `openGraph.url` will be **rewritten** by Next.js (trailing slash stripped, query params dropped). Do not assume the string you pass is the string that ships.
- For the home page (`/`), either:
  - **Option A (recommended)**: Remove `alternates.canonical` and `openGraph.url` from `app/layout.tsx` entirely, and render them as raw JSX in `src/app/page.tsx`:
    ```tsx
    export const HOME_CANONICAL_URL = 'https://www.minnanocare.jp/';
    export default function HomePage() {
      return (
        <>
          <link rel="canonical" href={HOME_CANONICAL_URL} />
          <meta property="og:url" content={HOME_CANONICAL_URL} />
          {/* ...rest of home page... */}
        </>
      );
    }
    ```
    React 19 hoists `<link>` / `<meta>` to `<head>` automatically and preserves the exact string.
  - **Option B**: Set `trailingSlash: true` in `next.config.ts` globally — but this affects ALL routes and may break existing links. Only choose this if the whole site uses trailing slashes.
- **Always add a regression test** verifying canonical and og:url are byte-equal:
  ```ts
  import { HOME_CANONICAL_URL } from '@/app/page';
  expect(HOME_CANONICAL_URL).toBe('https://www.minnanocare.jp/');
  // After rendering page, query the rendered HTML:
  const canonical = container.querySelector('link[rel="canonical"]')?.getAttribute('href');
  const ogUrl = container.querySelector('meta[property="og:url"]')?.getAttribute('content');
  expect(canonical).toBe(ogUrl);  // byte-equal, including trailing slash
  ```

## 30.3 Every Sub-Page layout.tsx Must Set canonical, openGraph.url, openGraph.images, AND a full twitter block

> 🔴 **Ticket #1728:** New sub-page layouts (`src/app/chatbot/layout.tsx`, `src/app/stt/layout.tsx`, `src/app/convert/loading/layout.tsx`, `src/app/convert/result/layout.tsx`) set `alternates.canonical: '/chatbot'` etc., but omitted `openGraph.url`. The root layout's `openGraph.url: 'https://www.minnanocare.jp/'` propagated to every sub-page — LINE/Twitter previews of `/chatbot` URLs went to the home page.
>
> 🔴 **Ticket #1825 (same recurring class of bug):** The same sub-page layouts overrode `openGraph` but did NOT set a `twitter` block. The root layout's `twitter.title` / `twitter.description` (`'みんなのケア｜ケアマネジャー向け無料AI業務支援ツール'`, `'…7つのツールが…'` — already stale since the site now has 9 tools) propagated to every sub-page. `og:title` and `og:description` were page-specific, but `twitter:title` / `twitter:description` were wrong on every sub-page. **Next.js's metadata API does NOT auto-derive `twitter` from `openGraph`** — they are independent fields, just like `openGraph.url` vs. `alternates.canonical`.
>
> 🔴 **Ticket #1985 (images variant of the same trap):** The home page (`src/app/page.tsx`) redeclared `openGraph: { title, description, type }` but **omitted `images`**. When a child Metadata object overrides the `openGraph` key, Next.js does NOT merge — the **entire `openGraph.images` array from the parent layout is dropped**. Result: note.com/Twitter/LINE shares of the home page rendered with no OG image at all (the SNS card was blank). Same trap for `twitter.images` — they do not auto-derive from `openGraph.images`.

**Rule:** When a sub-page (or the home page) overrides any subset of `{title, description, image, url}`, it MUST override the SAME fields on **all three surfaces** that Google/LINE/X consume:
1. Top-level `title` / `description` (rendered as `<title>` and `<meta name="description">`)
2. `alternates.canonical` + `openGraph.url` + **`openGraph.images`** (and full `openGraph` block: title, description, images)
3. `twitter` block (`card`, `title`, `description`, **`images`**)

Missing any one of the three leaks root-layout values onto the sub-page — OR, in the `images` case, drops them entirely. **Child-level `openGraph` / `twitter` Metadata objects REPLACE the parent's, not merge.** Sub-page layouts can NOT rely on inheritance to propagate page-specific values from one field into another, and re-declaring `openGraph` without `images` deletes the inherited images even when the parent set them. Always use **absolute URLs** for `openGraph.images` and `twitter.images` on any page that re-declares `openGraph` — `metadataBase` resolution does not always apply once you've overridden the parent's `openGraph` object.

```tsx
// ✅ CORRECT: src/app/chatbot/layout.tsx — all three surfaces explicitly overridden
const CHATBOT_OG_IMAGE = 'https://www.minnanocare.jp/og/chatbot.png';   // absolute URL
export const metadata: Metadata = {
  title: 'AIチャットボット｜みんなのケア',         // see 30.9 for the title.template trap
  description: '介護AIアシスタント — ...',
  alternates: { canonical: '/chatbot' },
  openGraph: {
    url: 'https://www.minnanocare.jp/chatbot',  // ← MUST be set, not inherited
    title: 'AIチャットボット',
    description: '介護AIアシスタント — ...',
    images: [{ url: CHATBOT_OG_IMAGE, width: 1200, height: 630, alt: 'みんなのケア AIチャットボット' }],
    //         ↑ MUST be set on every page that re-declares openGraph — parent's images are NOT merged in (Ticket #1985)
  },
  twitter: {                                     // ← MUST also be set, not derived from openGraph
    card: 'summary_large_image',
    title: 'AIチャットボット',
    description: '介護AIアシスタント — ...',
    images: [CHATBOT_OG_IMAGE],                  // ← absolute URL; twitter does NOT auto-derive from openGraph.images
  },
};

// ❌ WRONG: missing openGraph.url → root's og:url bleeds through (Ticket #1728)
//          missing twitter block → root's twitter:* bleeds through (Ticket #1825)
//          missing openGraph.images → root's images are DROPPED, SNS shares render blank (Ticket #1985)
export const metadata: Metadata = {
  alternates: { canonical: '/chatbot' },
  openGraph: { title: 'AIチャットボット' },  // og:url falls back to root, twitter:* falls back to root, og:image GONE
};
```

**Regression test pattern** — add to a single shared test file like `src/test/app/sub-page-layout-metadata.test.ts`. Assert presence AND non-equality to root values for every leak-prone field:
```ts
const ROOT_TWITTER_TITLE = 'みんなのケア｜ケアマネジャー向け無料AI業務支援ツール';
const ROOT_OG_URL = 'https://www.minnanocare.jp/';
const SUB_PAGES = ['chatbot', 'stt', 'convert/loading', 'convert/result'];
for (const slug of SUB_PAGES) {
  const { metadata } = await import(`@/app/${slug}/layout`);
  // Canonical / og:url
  expect(metadata.alternates?.canonical).toBe(`/${slug}`);
  expect(metadata.openGraph?.url).toBe(`https://www.minnanocare.jp/${slug}`);
  expect(metadata.openGraph?.url).not.toBe(ROOT_OG_URL);
  // OG images (Ticket #1985) — child must declare images when it re-declares openGraph;
  //                            absolute URLs only; both og:image and twitter:image must agree.
  const ogImages = (metadata.openGraph?.images ?? []) as Array<string | { url: string }>;
  expect(ogImages.length).toBeGreaterThan(0);
  const ogUrl = typeof ogImages[0] === 'string' ? ogImages[0] : ogImages[0].url;
  expect(ogUrl).toMatch(/^https:\/\//);                          // absolute URL — not '/og/...'
  const twImages = (metadata.twitter?.images ?? []) as Array<string | { url: string }>;
  expect(twImages.length).toBeGreaterThan(0);
  const twUrl = typeof twImages[0] === 'string' ? twImages[0] : twImages[0].url;
  expect(twUrl).toBe(ogUrl);                                     // og:image and twitter:image identical
  // Twitter (Ticket #1825) — must be a real object, not undefined; must NOT equal root's stale values
  expect(metadata.twitter).toBeTruthy();
  expect(metadata.twitter?.card).toBe('summary_large_image');
  expect(typeof metadata.twitter?.title).toBe('string');
  expect(metadata.twitter?.title).not.toBe(ROOT_TWITTER_TITLE);
  // And, crucially, the stale "7つのツール" copy must NEVER reach a sub-page description
  const twDesc = (metadata.twitter?.description ?? '') as string;
  expect(twDesc).not.toMatch(/7つのツール/);
}
```

**Pre-commit grep audit** — after editing any sub-page `layout.tsx` (or the home page), confirm `openGraph` declares `images`, and that `twitter` exists with its own `images`:
```bash
for f in src/app/page.tsx src/app/*/layout.tsx src/app/**/layout.tsx; do
  has_og=$(grep -lE '^\s*openGraph\s*:' "$f" || true)
  has_tw=$(grep -lE '^\s*twitter\s*:'   "$f" || true)
  [ -n "$has_og" ] && [ -z "$has_tw" ] && echo "❌ $f overrides openGraph but not twitter — stale root twitter:* will leak (Ticket #1825)"
  # Ticket #1985 — re-declaring openGraph without images drops the inherited images
  if [ -n "$has_og" ]; then
    awk '/openGraph\s*:\s*\{/,/^\s*\}/' "$f" | grep -qE '\bimages\s*:' \
      || echo "❌ $f overrides openGraph but omits images — root og:image is DROPPED, SNS shares render blank (Ticket #1985)"
    awk '/twitter\s*:\s*\{/,/^\s*\}/'   "$f" | grep -qE '\bimages\s*:' \
      || echo "❌ $f overrides twitter but omits images — twitter:image does NOT derive from openGraph.images (Ticket #1985)"
  fi
done
```

## 30.4 sitemap.ts vs public/sitemap.xml — Single Source of Truth

> 🔴 **Ticket #1726:** `public/sitemap.xml` (static, 7 .html tools) and `src/app/sitemap.ts` (dynamic, included `/stt`/`/chatbot`) both responded to `/sitemap.xml`. The static file in `public/` won — `/stt` and `/chatbot` were never advertised to Google despite being present in `sitemap.ts`.

**Rules:**
- Pick **exactly one** source of truth for `sitemap.xml`: either `src/app/sitemap.ts` (dynamic, recommended) **or** `public/sitemap.xml` (static). NEVER both.
- When migrating to dynamic `sitemap.ts`, **DELETE `public/sitemap.xml` in the same commit**. Files in `public/` are served by Next.js with priority over App Router routes.
- Same rule for `robots.txt` — choose `src/app/robots.ts` OR `public/robots.txt`, never both.
- `sitemap.ts` MUST include every user-reachable canonical URL: home, sub-routes, AND any `.html` files in `public/` that are linked from the UI. Test it.
- `sitemap.ts` MUST exclude:
  - Pages with `<meta name="robots" content="noindex">` in their HTML
  - Deprecated/redirected pages
  - Transient flow pages (e.g., `/convert/loading`, `/convert/result`)
  - Query-parameterized URLs

```ts
// ✅ src/app/sitemap.ts — single source of truth
import type { MetadataRoute } from 'next';

// Intentionally excluded (document why — prevents Browser Test bot false positives):
//   - public/concentration_calc.html (Ticket #1710 noindex)
//   - public/meeting_notes_tool.html (Ticket #1681 deprecated → redirect)
//   - /convert/loading, /convert/result (transient processing pages)
const BASE = 'https://www.minnanocare.jp';

export default function sitemap(): MetadataRoute.Sitemap {
  const now = new Date();
  return [
    { url: `${BASE}/`,                              priority: 1.0, changeFrequency: 'weekly' },
    { url: `${BASE}/stt`,                           priority: 0.8, changeFrequency: 'monthly' },
    { url: `${BASE}/chatbot`,                       priority: 0.8, changeFrequency: 'monthly' },
    { url: `${BASE}/careplan_form.html`,            priority: 0.8, changeFrequency: 'monthly' },
    { url: `${BASE}/assessment_tool.html`,          priority: 0.8, changeFrequency: 'monthly' },
    { url: `${BASE}/unit_calc.html`,                priority: 0.8, changeFrequency: 'monthly' },
    { url: `${BASE}/nearby_care_finder.html`,       priority: 0.8, changeFrequency: 'monthly' },
    { url: `${BASE}/minor_change.html`,             priority: 0.8, changeFrequency: 'monthly' },
    { url: `${BASE}/bcp_generator.html`,            priority: 0.8, changeFrequency: 'monthly' },
    { url: `${BASE}/social_resource_survey.html`,   priority: 0.8, changeFrequency: 'monthly' },
    { url: `${BASE}/terms.html`,                    priority: 0.3, changeFrequency: 'yearly' },
    { url: `${BASE}/privacy.html`,                  priority: 0.3, changeFrequency: 'yearly' },
  ].map(item => ({ ...item, lastModified: now }));
}
```

```ts
// ✅ src/app/robots.ts — pair with sitemap.ts
import type { MetadataRoute } from 'next';
export default function robots(): MetadataRoute.Robots {
  return {
    rules: { userAgent: '*', allow: '/' },
    sitemap: 'https://www.minnanocare.jp/sitemap.xml',
  };
}
```

**Regression tests** (`src/test/sitemap.test.ts`):
- Asserts presence of every UI-linked URL.
- Asserts absence of every intentionally-hidden page (noindex / deprecated). When Browser Test flags one of these as orphan in the future, this test prevents an "auto-fix" from re-adding it.

## 30.5 URL Mapping — Verify Filenames Against `public/` Before Linking

> 🔴 **Ticket #1727:** Tool cards on home page linked to `careplan.html`, `assessment.html`, `bcp.html`, `stt.html`, `chatbot.html`, etc. — but the actual files in `public/` were `careplan_form.html`, `assessment_tool.html`, `bcp_generator.html`, and `/stt`/`/chatbot` were Next.js routes (no `.html`). All 7 tool links were 404.

**Rules:**
- Before linking to a `public/*.html` file, **verify the file exists**: `ls public/` or `git ls-files public/`. Do not assume short names — many tools have suffixes (`_form`, `_tool`, `_generator`).
- Static `.html` files MUST be linked with plain `<a href="/file.html">` — NEVER `<Link>` (Next.js `<Link>` only works for App/Pages Router routes).
- Next.js routes (`/stt`, `/chatbot`) MUST be linked WITHOUT `.html` extension. They can use either `<Link href="/stt">` or `<a href="/stt">`.
- **All hrefs MUST start with `/`** — relative `careplan_form.html` resolves against the current path and breaks on sub-pages.
- Add a regression test that all home-page tool-card hrefs start with `/`:
  ```tsx
  const cards = screen.getAllByTestId(/^toolCard_/);
  for (const card of cards) {
    const href = card.querySelector('a')?.getAttribute('href');
    expect(href).toMatch(/^\//);  // absolute path
  }
  ```

## 30.6 Browser Test Bot False Positives — Don't Auto-"Fix" Hidden Pages

> 🔴 **Ticket #1725:** Browser Test reported `concentration_calc.html` as orphan (not linked from home, not in sitemap). It was **intentionally** hidden — Ticket #1710 added `<meta name="robots" content="noindex">`, Ticket #1671 removed it from the home grid, and `sitemap.test.ts` already asserted exclusion. Following the bot's suggestion would have caused a delete → test fail → revert → flag-as-orphan loop.

**Triage rules** when an `[Auto-Bug]` or `[Browser Test]` ticket says "page X is orphan / missing from sitemap":
1. **Check the page's own HTML for `<meta name="robots" content="noindex">`** — if present, it's intentionally hidden. Do NOT add it to sitemap or home links.
2. **`git log --all -- <file>`** to look for prior tickets that intentionally removed it (search for "noindex", "deprecated", "redirect").
3. **Check existing tests** (`src/test/sitemap.test.ts`, home page tests) for assertions that the page is excluded — these are intentional regression guards.
4. If 1–3 confirm the hidden state is intentional, **document the false-positive** instead of "fixing" it:
   - Add a top-of-file comment block in `sitemap.ts` listing intentionally-excluded pages and the ticket numbers that excluded them.
   - Update the existing exclusion test description with the ticket number of the false-positive.
   - Add a regression test that the home page does NOT link to the hidden page.
5. If 1–3 are silent (the orphan is a real oversight), then yes — add to sitemap and home links per Part 30.4 / 30.5.

## 30.7 metadataBase Must Be Set in Root Layout

> 🔴 **Ticket #1723:** Without `metadataBase` in `app/layout.tsx`, Next.js cannot resolve relative `alternates.canonical: '/foo'` to absolute URLs — Google Search Console reports "Duplicate without user-selected canonical" for every page.

```tsx
// ✅ src/app/layout.tsx
export const metadata: Metadata = {
  metadataBase: new URL('https://www.minnanocare.jp'),  // ← REQUIRED for relative canonicals
  // ...
};
```

Once `metadataBase` is set, sub-pages can use relative paths in `alternates.canonical` (`'/chatbot'`) — Next.js resolves them. But `openGraph.url` must still be an absolute string (see 30.3).

## 30.8 SEO Verification Checklist (Run Before Marking SEO Tickets Done)

After any SEO-related change, run all of these:

```bash
# 1. Build succeeds
npm run build

# 2. Home page raw HTML contains tool links (Googlebot view)
curl -s http://localhost:3000/ | grep -E '<a [^>]*href="/[a-z_]+\.html"'   # static tools
curl -s http://localhost:3000/ | grep -E '<a [^>]*href="/(stt|chatbot)"'   # Next.js routes

# 3. canonical and og:url byte-equal on home page
curl -s http://localhost:3000/ | grep -E '(rel="canonical"|property="og:url")'

# 4. Each sub-page has its own og:url (not the root's)
for path in chatbot stt convert/loading convert/result; do
  echo "=== /$path ==="
  curl -s "http://localhost:3000/$path" | grep -E 'property="og:url"'
done

# 5. sitemap.xml contains all UI-linked URLs and excludes hidden ones
curl -s http://localhost:3000/sitemap.xml

# 6. robots.txt references sitemap
curl -s http://localhost:3000/robots.txt

# 7. No conflicting static files
ls public/sitemap.xml public/robots.txt 2>/dev/null && echo "❌ delete these — they conflict with src/app/sitemap.ts and src/app/robots.ts"
```

**Pre-commit checklist:**
- [ ] `metadataBase` set in root layout
- [ ] Home page is a Server Component (no `'use client'`)
- [ ] Home page canonical and og:url are byte-equal (including trailing slash)
- [ ] Every sub-page `layout.tsx` sets `alternates.canonical`, `openGraph.url`, AND a full `twitter` block (Tickets #1728, #1825)
- [ ] Every sub-page `<title>` renders the brand exactly once (Ticket #1828 — check 30.9)
- [ ] `src/app/sitemap.ts` includes every UI-linked URL
- [ ] `src/app/sitemap.ts` excludes noindex / deprecated / transient pages with a comment explaining each
- [ ] `public/sitemap.xml` and `public/robots.txt` deleted (use dynamic versions only)
- [ ] All home-page tool-card hrefs start with `/` and match real `public/*.html` filenames or Next.js routes
- [ ] Regression tests added: canonical/og:url parity, sub-page metadata, sitemap inclusion/exclusion

## 30.9 Sub-Page Titles vs `title.template` — Use `title.absolute` When the Brand Is Already in the String

> 🔴 **Ticket #1828:** Root `app/layout.tsx` declared `title: { template: '%s | みんなのケア', default: '...' }`. A new `src/app/stt/layout.tsx` then set `title: '面談録音をAIで文字起こし｜ケアマネ向け音声テキスト化ツール｜みんなのケア'` — a plain string that already ends with `｜みんなのケア`. Next.js applied the parent `template` and rendered `<title>…｜みんなのケア | みんなのケア</title>` — the brand appeared twice. `og:title` / `twitter:title` were unaffected (the `title.template` only applies to the `<title>` tag).

**Rule:** A sub-page's metadata `title` interacts with the root layout's `title.template` in three modes — pick the right one:

| Sub-page `title` value | What `<title>` renders | When to use |
|---|---|---|
| `title: '介護AIアシスタント'` (plain string) | `'介護AIアシスタント | みんなのケア'` (template applied) | The string is JUST the page topic with NO brand suffix. The template adds the brand. |
| `title: { absolute: '面談録音をAIで…｜みんなのケア' }` | `'面談録音をAIで…｜みんなのケア'` (template bypassed) | The string already contains the brand, or you want full SEO control of the literal `<title>`. |
| (no `title` field) | `default` from root template | Inheriting the site-wide default is the intent. |

**Heuristics for picking the mode:**
1. **If the string already ends with `みんなのケア`, `| AppName`, or any other brand suffix → use `title: { absolute: '...' }`.** Plain string + template will always duplicate.
2. **If the string is just a short topic (`'ログイン'`) → use a plain string** so the root template's `%s | AppName` formatting stays consistent across the site.
3. **Never set the same brand suffix in both the page string AND the template.** Pick one place to own the brand: either every sub-page does it (use `absolute`) or only the template does (use plain page strings).

```tsx
// ✅ CORRECT (Ticket #1828 fix): src/app/stt/layout.tsx
//    Long SEO-tuned title already ends with brand → bypass the parent template.
const STT_TITLE = '面談録音をAIで文字起こし｜ケアマネ向け音声テキスト化ツール｜みんなのケア';
export const metadata: Metadata = {
  title: { absolute: STT_TITLE },   // <title> = STT_TITLE verbatim
  description: '…',
  openGraph: { title: STT_TITLE, /* openGraph.title is NEVER touched by title.template */ },
  twitter:   { card: 'summary_large_image', title: STT_TITLE /* same — independent */ },
};

// ❌ WRONG: brand appears twice in the rendered <title>
export const metadata: Metadata = {
  title: '面談録音をAIで文字起こし｜ケアマネ向け音声テキスト化ツール｜みんなのケア',
  //              ↑ root layout's `title.template: '%s | みんなのケア'` appends a 2nd brand:
  //              <title>…｜みんなのケア | みんなのケア</title>
};
```

**`og:title` / `twitter:title` are NOT affected by `title.template`.** The template only rewrites the document `<title>` tag. So:
- The same value can appear in `title.absolute`, `openGraph.title`, and `twitter.title` without any duplication concern on the social-card side.
- Conversely, if you ONLY change `openGraph.title` you do NOT change `<title>` — make sure you actually want them to diverge.

**Regression test pattern** — extend `src/test/app/sub-page-layout-metadata.test.ts`:
```ts
// 1. Sub-page using `absolute` must declare it as an object (catches "I forgot to use absolute" regressions)
const { metadata: sttMeta } = await import('@/app/stt/layout');
expect(typeof sttMeta.title).toBe('object');
expect((sttMeta.title as { absolute: string }).absolute).toContain('みんなのケア');

// 2. The brand suffix must appear EXACTLY ONCE in the rendered <title> string.
//    Reproduce template application manually:
const ROOT_TEMPLATE = '%s | みんなのケア';
function renderedTitle(meta: Metadata): string {
  const t = meta.title;
  if (t && typeof t === 'object' && 'absolute' in t) return (t as { absolute: string }).absolute;
  if (typeof t === 'string') return ROOT_TEMPLATE.replace('%s', t);
  return '';
}
const rendered = renderedTitle(sttMeta);
expect(rendered.match(/みんなのケア/g)?.length).toBe(1);   // exactly once
expect(rendered).not.toMatch(/みんなのケア\s*\|\s*みんなのケア/);  // never duplicated
```

**Pre-commit grep audit:**
```bash
# Find any sub-page layout that uses a plain-string title AND embeds the brand in it
grep -rEn "title:\s*['\"][^'\"]*みんなのケア" src/app/*/layout.tsx src/app/**/layout.tsx \
  | grep -v 'absolute' \
  && echo "❌ above files use plain-string titles containing 'みんなのケア' — root template will duplicate. Use title: { absolute: ... } (Ticket #1828)"
```

## 30.10 JSON-LD Structured Data — Exactly One Block Per Page, Per-Page applicationCategory, Brand Suffix in `name`

> 🔴 **Recurring Bugs (Tickets #1833, #1834, #1837):**
> - **#1833**: All 5 standalone HTML tools (`nearby_care_finder.html`, `unit_calc.html`, `assessment_tool.html`, `minor_change.html`, `bcp_generator.html`) had JSON-LD `name` missing the brand suffix `（みんなのケア）`. `minor_change.html` also had a kanji typo (`判断` instead of `判定`).
> - **#1834**: The fix for #1833 *added* a new corrected JSON-LD block instead of *updating* the existing one — leaving **TWO** `<script type="application/ld+json">` blocks per page, near-duplicate but with conflicting `applicationCategory` (block 0 = `HealthApplication`, block 1 = `BusinessApplication`). Google Search Console flags this as duplicate structured data.
> - **#1837**: The cleanup for #1834 picked the wrong block to keep — `BusinessApplication` was forced onto every page, but `assessment_tool.html` (health assessment sheet creator) and `nearby_care_finder.html` (care facility finder) should be `HealthApplication`. A SEO regression from a sloppy de-dup.

**MANDATORY for any HTML page with `<script type="application/ld+json">` SoftwareApplication metadata:**

1. **Exactly ONE JSON-LD SoftwareApplication block per page**, placed in `<head>` (not before `</body>`). Two blocks of the same `@type` on the same page is a schema.org violation.
2. **When updating JSON-LD, EDIT the existing block** — never append a "new corrected" block. Google indexes both, picks one nondeterministically, and the wrong values can win.
3. **`applicationCategory` must match the page's domain**, not be copy-pasted across all pages. Apply this taxonomy:
   - Health tools (assessment sheets, care facility finders, medical calculators) → `"HealthApplication"`
   - Business / planning / admin tools (BCP generators, unit calculators, minor-change checkers) → `"BusinessApplication"`
   - Educational / reference tools → `"EducationalApplication"`
   When in doubt, default to the more specific category — Google Rich Results prefers narrower types.
4. **`name` MUST end with the brand suffix** if the site convention is to do so (e.g., `（みんなのケア）`). Pin the expected name per page in a test array — diverging names dilute brand recognition in rich results.
5. **Validate kanji / spelling in `name`** — JSON-LD is a primary text surface in rich results. Bug #1833 shipped `軽微変更判断ツール` instead of `軽微変更判定ツール` because the JSON-LD was assembled by hand without reference to a centralised label table.

```html
<!-- ✅ CORRECT: single JSON-LD block in <head>, per-page applicationCategory, brand suffix in name -->
<head>
  <script type="application/ld+json">
  {
    "@context": "https://schema.org",
    "@type": "SoftwareApplication",
    "name": "アセスメントシート作成（みんなのケア）",
    "applicationCategory": "HealthApplication",
    "operatingSystem": "Any (Web)",
    "description": "...detailed SEO description with verification keywords (ADL・IADL・認知 ...)..."
  }
  </script>
</head>
<body>
  <!-- NO second <script type="application/ld+json"> block here -->
</body>

<!-- ❌ WRONG: two blocks (head + body), conflicting applicationCategory, missing brand suffix -->
<head>
  <script type="application/ld+json">
  { "@type": "SoftwareApplication", "name": "アセスメントシート作成", "applicationCategory": "HealthApplication" }
  </script>
</head>
<body>
  <!-- Stale duplicate from a prior "fix" -->
  <script type="application/ld+json">
  { "@type": "SoftwareApplication", "name": "アセスメントシート作成", "applicationCategory": "BusinessApplication" }
  </script>
</body>
```

**Regression test pattern** (`src/test/components/html-page-seo.test.ts`):
- Build a table `PAGES = [{ file, name, applicationCategory }]` listing the expected values for EACH page — health tools as `HealthApplication`, business tools as `BusinessApplication`. Per-page expectations, not a global `toContain` check.
- For each page, parse the HTML and `querySelectorAll('script[type="application/ld+json"]')` — assert `length === 1` (catches duplicate blocks from sloppy "fixes").
- Parse the first/only block with `JSON.parse` and assert `name`, `applicationCategory`, `operatingSystem`. Pin the brand suffix: `expect(name.endsWith('（みんなのケア）')).toBe(true)`.
- Pin spelling regressions: `expect(name).not.toContain('判断')` for `minor_change.html` (only `判定` is correct).
- When **adding a new HTML tool page**, the test list MUST be extended in the same commit — a new page without an entry is invisible to the regression check.

**Pre-commit grep audit:**
```bash
# Catch pages with more than one JSON-LD block
for f in public/*.html; do
  count=$(grep -c 'type="application/ld+json"' "$f")
  [ "$count" -gt 1 ] && echo "❌ $f has $count JSON-LD blocks — Tickets #1834 says exactly one"
done

# Catch pages where the body still has a JSON-LD block (must live in <head>)
grep -l 'type="application/ld+json"' public/*.html | xargs -I{} sh -c '
  awk "/<\/head>/{seen=1; next} /type=\"application\/ld\+json\"/&&seen{print FILENAME\": JSON-LD block found in <body> — move to <head>\"}" "{}"
'

# Catch pages missing the brand suffix in JSON-LD name
for f in public/{nearby_care_finder,unit_calc,assessment_tool,minor_change,bcp_generator}.html; do
  grep -E '"name"\s*:\s*"[^"]*"' "$f" | grep -v 'みんなのケア' \
    && echo "❌ $f JSON-LD name missing （みんなのケア） brand suffix — Ticket #1833"
done
```

**Cross-reference for site-wide consistency:** the `name` value in JSON-LD should match the `<title>` value and the home-page tool-card label. A 3-way diff between `<title>` / `og:title` / JSON-LD `name` (all on the same page) is the most common SEO regression after a copy-edit. When changing one, grep for the others on the same page and update in lockstep.

---

# Part 31: Edit-Form Dropdowns MUST Inject the Currently-Assigned FK Value Even When Filtered Out (MANDATORY — Ticket #1882)

> 🔴 **Ticket #1882:** `GET /api/care-managers` was correctly scoped to `added_by_user_id = currentUserId` (Ticket #1880), but seed-data residents had `care_manager_id=8` pointing to a manager added by a different user. The edit form's `<select>` rendered `(未選択)` because the assigned ID was not in the option list. Saving the form without touching the dropdown silently wrote `care_manager_id=NULL` — **a silent data-loss bug** for every legacy resident.

This is the canonical "scoped dropdown + orphan FK" hazard. The dropdown query is intentionally narrow (per-user, per-facility, `is_active = 1`, etc.), but the record being edited can legitimately reference a value outside that scope. Three independent things must all be true to prevent silent data loss:

**MANDATORY whenever an edit form renders a `<select>` for an FK and the option list is scoped/filtered:**

1. **Pass the assigned-value display name into the form component** — the detail/edit page already knows it (Part 27.6.1 LEFT JOIN gives you `care_manager_name`). Add an optional `assignedX?: { id: number; name: string } | null` prop to the form so the parent can inject the legacy assignment.

2. **Merge the assigned value into the options list at render time** — `useMemo` over the fetched options + the injected assignment. Deduplicate by `id` (don't add a duplicate if the assignment is already inside the scope).

3. **Pre-select the assigned id even if it was not in the fetched options** — `<select value={assignedId ?? ''}>` so the dropdown shows the human name immediately instead of `(未選択)`.

```tsx
// ✅ CORRECT: Inject the assigned manager even if it's outside the fetched scope
interface ElderlyFormProps {
  elderly: ElderlyRow;
  assignedCareManager?: { id: number; name: string } | null;   // ← from detail page
}

export function ElderlyForm({ elderly, assignedCareManager }: ElderlyFormProps) {
  const { data: scopedManagers } = useSWR<CareManager[]>('/api/care-managers', fetcher);

  const careManagerOptions = useMemo(() => {
    const base = scopedManagers ?? [];
    if (!assignedCareManager) return base;
    if (base.some(m => m.id === assignedCareManager.id)) return base;    // already inside scope
    return [...base, { id: assignedCareManager.id, name: assignedCareManager.name }];
  }, [scopedManagers, assignedCareManager]);

  return (
    <select name="care_manager_id" defaultValue={elderly.care_manager_id ?? ''}>
      <option value="">(未選択)</option>
      {careManagerOptions.map(m => (
        <option key={m.id} value={m.id}>{m.name}</option>
      ))}
    </select>
  );
}

// In the page: feed the JOIN'd display name back into the form
<ElderlyForm
  elderly={detail}
  assignedCareManager={
    detail.care_manager_id != null
      ? { id: detail.care_manager_id, name: detail.care_manager_name ?? `ID:${detail.care_manager_id}` }
      : null
  }
/>

// ❌ WRONG: silent data loss path
<select defaultValue={elderly.care_manager_id ?? ''}>
  {scopedManagers.map(m => <option key={m.id} value={m.id}>{m.name}</option>)}
  {/* ↑ care_manager_id=8 not in scoped list → renders (未選択) → save NULLs the FK */}
</select>
```

**Apply to ALL of these patterns**, not just care managers:
- `担当者` / `assigned_user_id` filtered by team/department
- `所属施設` / `facility_id` filtered by region or `is_active=1`
- `カテゴリ` / `category_id` filtered by `is_archived=0`
- Any tag/label picker filtered by ownership

**Pre-commit grep audit:**
```bash
# Find every <select> bound to an *_id field
rg -nE '<select[^>]*name="\w+_id"' src/app src/components
# For each match, confirm the parent page passes an assigned*<Name> prop carrying the *_name from the JOIN
```

**Regression test pattern** (jsdom):
1. Render the form with `assignedCareManager={ id: 8, name: '原田 美樹' }` AND a fetched options list that does NOT contain id=8 — assert `<option value="8">原田 美樹</option>` exists in the DOM AND `select.value === '8'`.
2. Re-render with the assignment **inside** the fetched list — assert id=8 appears exactly once (no duplicate).
3. Render with `assignedCareManager={null}` and id=null — assert `select.value === ''` and no injection happens.
4. Submit without interacting with the dropdown — assert the FormData sends `care_manager_id=8`, not empty.
5. **Integration test** the detail → edit flow: open detail page with `care_manager_id=8` outside scope, click `編集`, assert the dropdown shows the name and the option exists. This catches the regression in the page-form wiring even when each component test passes.

**Why every layer matters:** the option list, the `<select value>`, and the FormData submit are three independent failure points. A test that only checks "option appears" will pass while the bug (submit silently NULLs) still ships. Always assert the full chain: option exists → preselected → submit carries the original id.

---

# Part 32: Detail Page Derived/Computed Values MUST Match the Edit Form's Auto-Population (MANDATORY — Ticket #1871)

> 🔴 **Ticket #1871:** `/elderly/64` (田村 幸子, address 東京都 世田谷区) showed `保険者: '-'` on the detail page because `insurer_id` was NULL in the DB. The edit form, however, auto-derived `保険者` from the address's municipality code and pre-selected `131121 世田谷区` in the `<select>`. A user who opened edit and saved without modifying anything would silently write `insurer_id=131121` into the record — and from the detail-page perspective the change was invisible. The fix derived the same value on the detail page with a `(住所から自動推定)` hint, so the saved-value vs derived-value distinction is visible BEFORE the user clicks 編集.

**MANDATORY whenever the edit form pre-populates a field from another field (address → municipality → insurer, age → birth-year-bucket, zip code → prefecture, etc.):**

1. **Detail page MUST run the same derivation when the persisted value is null/empty.** If the edit form derives `insurer_name` from `city`, the detail page must do the same lookup and render the derived label.
2. **Visually distinguish a saved value from a derived value.** Add a small inline hint such as `(住所から自動推定)` / `(自動推定)` after derived values so the user can tell at a glance which fields will be silently written on save vs which fields are user-set. Saved values render without the hint.
3. **Saved value ALWAYS wins** — derivation runs only when the saved value is null/empty/falsy. Never override an explicit user-set value with a derived one. The derivation is a display fallback, not a replacement.
4. **Share the derivation helper between detail and form** — extract `deriveInsurerFromCity(city)` (or equivalent) into a pure helper used by both `ElderlyDetailPage` and `ElderlyForm`. Hand-duplicated derivation logic in two places drifts — once one side adds a special case (Tokyo wards, designated cities), the other silently disagrees.
5. **`-` placeholder only when derivation also fails** (e.g., city is null OR municipality is not in the lookup table). Don't render `-` while the edit form is busy showing a value — that's the exact silent-write trap.

```tsx
// ✅ CORRECT: detail page mirrors edit-form derivation with explicit hint
import { getMunicipalityCode } from '@/lib/municipalityLookup';

export default function ElderlyDetailPage({ detail }: { detail: ElderlyRow }) {
  const [derivedInsurer, setDerivedInsurer] = useState<string | null>(null);

  useEffect(() => {
    if (detail.insurer_name) return;                       // saved value wins — skip derivation
    if (!detail.city) return;                              // no source to derive from
    const code = getMunicipalityCode(detail.city);
    if (!code) return;
    fetch(`/api/insurers?municipality_code=${code}`)
      .then(r => r.json())
      .then(rows => rows[0] && setDerivedInsurer(rows[0].name));
  }, [detail.insurer_name, detail.city]);

  const insurerDisplay = detail.insurer_name
    ? detail.insurer_name
    : derivedInsurer
      ? `${derivedInsurer} (住所から自動推定)`
      : '-';

  return <div data-testid="elderlyInsurer">保険者: {insurerDisplay}</div>;
}

// ❌ WRONG: detail page shows '-' while edit form will silently write the derived value on save
return <div>保険者: {detail.insurer_name ?? '-'}</div>;
```

**Regression test pattern** (jsdom + msw or fetch mock):
1. `insurer_name` present → assert displayed value matches saved name, no `(自動推定)` hint, no `/api/insurers` call fires.
2. `insurer_name=null` + `city='世田谷区'` → mock `/api/insurers?municipality_code=131121` returns `[{name:'世田谷区'}]`, assert `世田谷区 (住所から自動推定)` renders.
3. `city='unmapped'` → no API call, render `-`.
4. `city=null` → no API call, render `-`.
5. `/api/insurers` returns `[]` → render `-` (not `undefined (自動推定)`).

**Audit checklist when adding any edit-form auto-derivation:**
- Open the matching detail page in the same PR.
- Grep `src/app/<resource>/[id]/page.tsx` for the source field (e.g., `city`, `address`, `birth_date`) — confirm the derivation is mirrored.
- If the detail page predates the edit-form derivation, the silent-write bug is already live in production — open a fix-forward ticket.

---

# Part 33: List Endpoint JOIN Parity With Single-Item / PATCH Response (MANDATORY — Ticket #1874)

> 🔴 **Ticket #1874:** `GET /api/care-managers` called `listAllCareManagers()` which did NOT join `facilities`, so the response carried no `facility_name`. `PATCH /api/care-managers/[id]` used `getCareManagerById()` which DID join — so the response DID carry `facility_name`. The UI rendered `所属: [facility name]` only when `facility_name` was truthy; on page load the label disappeared, but immediately after the user changed the dropdown the PATCH response repopulated it. Two endpoints, same entity, different response shapes → DOM structure mutated between "just-added" and "loaded-from-DB" states.

This is the list-side companion to Part 27.6.1. **If a render path branches on `entity.foreign_name`, every endpoint that returns that entity must include the JOIN — otherwise the same component renders differently depending on which endpoint loaded the data.**

**MANDATORY whenever multiple endpoints return the same entity type and the UI consumes both:**

1. **List, GET-by-id, PATCH/PUT, and POST response shapes MUST match.** A field that exists on the PATCH response but is absent on the list response is a guaranteed UI inconsistency. The reverse is also true — don't strip fields on PATCH that the list returns.
2. **Single shared select-fragment per entity.** Define one `SELECT ... LEFT JOIN ...` SQL string in the repository module and reuse it for `list*`, `get*ById`, and `update*` return-the-row helpers. Drift between hand-written queries is the root cause of this class of bug.
   ```ts
   // src/lib/repositories/careManagerRepo.ts — single source of truth for response shape
   const CARE_MANAGER_SELECT = `
     SELECT cm.*, f.name AS facility_name
     FROM care_managers cm
     LEFT JOIN facilities f ON f.id = cm.facility_id
   `;
   export async function listCareManagersForUser(userId: number) {
     const [rows] = await pool.query<RowDataPacket[]>(
       `${CARE_MANAGER_SELECT} WHERE cm.added_by_user_id = ? AND COALESCE(cm.is_employed, 1) = 1
        ORDER BY (cm.user_id = ?) DESC, cm.name ASC`, [userId, userId]);
     return rows;
   }
   export async function getCareManagerById(id: number) {
     const [rows] = await pool.query<RowDataPacket[]>(
       `${CARE_MANAGER_SELECT} WHERE cm.id = ? LIMIT 1`, [id]);
     return rows[0] ?? null;
   }
   ```
3. **Server, not client, is responsible for ownership filtering AND display joins.** The client should not have to do `clientList.filter(m => m.added_by === me)` AND `if (!m.facility_name) fetch('/api/facilities/'+m.facility_id)`. When you pull a filter or join into the server, **delete the client-side compensation** in the same PR — otherwise drift remains hidden.
4. **`?owned=1` style flags** are acceptable to distinguish "dropdown candidates" (`/api/care-managers`) from "owned-by-me list with full join" (`/api/care-managers?owned=1`). When you add such a flag, BOTH responses must include the display columns the UI's render branches read.

**Regression test pattern** (route handler tests):
1. Default GET — assert the issued SQL includes `LEFT JOIN facilities` AND `facility_name` AS column. Assert the returned JSON contains `facility_name` (use a mocked pool that returns a fake `facility_name` value).
2. `?owned=1` GET — same assertions, plus `added_by_user_id = ?` with `session.sub` bound.
3. PATCH `/api/.../:id` — assert response carries `facility_name`.
4. **Component test on initial load (jsdom)**: render `<CareManagerSection>` with a mock fetch returning rows WITH `facility_name`. Assert `所属: <name>` is rendered without ANY user interaction. The bug ships because the only test was "click dropdown → label appears."

---

# Part 34: Client-Side Form Validation MUST Block the API Submission (MANDATORY — Ticket #1870)

> 🔴 **Ticket #1870:** `/admin/insurers` `新規登録` modal fired `POST /api/insurers` every time the user clicked `保存`, even with all fields empty. The server returned 400 with `保険者番号は6桁の数字で入力してください` and the client displayed it — but only after a network round-trip. Worse, the same handler ran the client-side validator AFTER the fetch had already started, so the network call was unstoppable. Validation existed; it just ran in the wrong order.

**MANDATORY for every form submit handler that calls an API:**

1. **Validate BEFORE `fetch()`.** Compute the validation result first, render the error message into local state, and `return` early. The fetch must be inside the `if (validation.ok)` branch, never beside it.
2. **Export the validator as a pure function** (not just inline inside the handler) so it can be unit-tested with boundary inputs (5 / 6 / 7 digit codes, empty strings, > 200-char strings, whitespace, optional-field formats).
3. **Mirror the server validator's rules exactly.** Use the same regex, same length cap, same required-field list. When you add a server-side rule (e.g., new format for postal codes), update the client validator in the same PR. Drift = the user clicks 保存, sees no error, then sees a generic 400 with a different message.
4. **Disable the submit button while a request is in-flight** so a fast double-click can't fire two POSTs (related to Part 18.6).
5. **Show field-level errors at the field**, not just a banner — the `aria-invalid` + error-message pattern in Part 8.

```tsx
// ✅ CORRECT: validator is a pure exported function; submit gates on it
export function validateInsurerForm(values: InsurerInput): { ok: true } | { ok: false; error: string; field?: keyof InsurerInput } {
  if (!/^\d{6}$/.test(values.code)) return { ok: false, field: 'code', error: '保険者番号は6桁の数字で入力してください' };
  if (!values.name.trim())          return { ok: false, field: 'name', error: '保険者名は必須です' };
  if (values.name.length > 200)     return { ok: false, field: 'name', error: '保険者名は200文字以内で入力してください' };
  if (values.prefecture_code && !/^\d{2}$/.test(values.prefecture_code))   return { ok: false, field: 'prefecture_code',   error: '都道府県コードは2桁の数字で入力してください' };
  if (values.municipality_code && !/^\d{5}$/.test(values.municipality_code)) return { ok: false, field: 'municipality_code', error: '市区町村コードは5桁の数字で入力してください' };
  return { ok: true };
}

async function handleSubmit(e: FormEvent) {
  e.preventDefault();
  setFormError(null);
  const v = validateInsurerForm(values);
  if (!v.ok) {
    setFormError(v.error);                                  // shown in <p role="alert">
    setFieldErrors({ [v.field!]: v.error });                // shown next to <input aria-invalid>
    return;                                                 // ← fetch never fires
  }
  setSubmitting(true);
  try {
    const r = await fetch('/api/insurers', { method: 'POST', body: JSON.stringify(values), headers: { 'Content-Type': 'application/json' } });
    // ...
  } finally { setSubmitting(false); }
}

// ❌ WRONG: validator returns the error but the fetch already fired
async function handleSubmit() {
  fetch('/api/insurers', { method: 'POST', body: JSON.stringify(values) });   // ← fires unconditionally
  if (!validateInsurerForm(values).ok) { setFormError(...); return; }         // ← too late
}
```

**Regression test pattern** (jsdom + `jest.spyOn(global, 'fetch')`):
- Click submit with all fields empty → assert `fetch` was called **0 times** and the validation message renders.
- Click submit with valid 6-digit code but empty name → assert `fetch` was called 0 times AND the field-specific message renders.
- Click submit with valid 5-digit code (off-by-one) → 0 fetch calls.
- All-valid input → assert `fetch` is called exactly **1** time with the expected JSON body.
- Pure-function tests on `validateInsurerForm`: boundary values for every rule (5/6/7 digit codes, empty/whitespace name, 200/201 char name, optional codes empty vs malformed).

**The "called 0 times" assertion is the safety net.** A test that only checks "error message renders" will pass even when the bug — unconditional fetch — is still present.

---

# Part 35: Bulk-Delete / Reset Endpoints MUST Preserve the Caller's Own User Row (MANDATORY — Ticket #1860)

> 🔴 **Ticket #1860:** `DELETE /api/admin/clear-dummy-data` ran `DELETE FROM users`, `DELETE FROM care_managers`, etc., with no `WHERE` clause. The endpoint is designed to clear seed data — but it also deleted the admin user who was *currently signed in and calling it*. The caller's JWT remained valid (server doesn't revoke tokens), so navigation still worked, but every page that looked up `users WHERE id = session.sub` returned 404 for the rest of the session. `/mypage` showed a permanent red error banner.

**MANDATORY for every endpoint that bulk-deletes from tables that include user accounts or the caller's own related rows (favourites, comments, settings, etc.):**

1. **Extract `callerId = Number(session.sub)` at the top of the handler**, before any DELETE statement.
2. **Add `WHERE id != ?` (or `WHERE user_id != ?`) on every DELETE that touches a user-keyed table.** Bind `callerId`. The handler should refuse to issue a bare `DELETE FROM users` — that statement form should not appear in the file at all.
3. **Audit tables that have `user_id` even if the table is "dummy data only".** `revoked_tokens`, `facility_favorites`, `facility_comments`, etc., all link to users — leaving them unfiltered orphans the caller's relations and can violate FK constraints (if any are added later). Apply the same `!= callerId` filter.
4. **Tables WITHOUT a user FK** (`elderly_persons`, `inquiries`, etc.) can be fully cleared — those rows have nothing to do with the caller's session.
5. **Document the protected scope** in the route's top comment: list the tables that filter caller, the tables that don't, and why.

```ts
// ✅ CORRECT: caller's own rows preserved across every user-keyed table
export async function DELETE(req: NextRequest) {
  const session = await requireAdmin(req);
  if ('error' in session) return session.error;
  const callerId = Number(session.sub);

  const p = getPool();
  // FK-safe order: child tables first, then parent
  await p.execute('DELETE FROM facility_favorites WHERE user_id != ?', [callerId]);
  await p.execute('DELETE FROM facility_comments  WHERE user_id != ?', [callerId]);
  await p.execute('DELETE FROM revoked_tokens     WHERE user_id != ?', [callerId]);
  await p.execute('DELETE FROM care_managers      WHERE user_id != ?', [callerId]);
  await p.execute('DELETE FROM elderly_persons');                       // no user FK — safe to clear
  await p.execute('DELETE FROM inquiries');                             // no user FK — safe to clear
  await p.execute('DELETE FROM users              WHERE id != ?',      [callerId]);

  return NextResponse.json({ ok: true });
}

// ❌ WRONG: bare DELETE wipes the calling admin's own account
await p.execute('DELETE FROM users');
await p.execute('DELETE FROM care_managers');
```

**Regression test pattern** (route handler tests):
- For every user-keyed table in the handler, assert the issued SQL is `DELETE FROM <table> WHERE (id|user_id) != ?` AND the bound parameter is `[callerId]`.
- Assert that the literal string `DELETE FROM users` (without WHERE) is **not** present in any SQL the handler issues (catches a "I removed one WHERE clause" regression).
- Mock `session.sub = 42`, assert every DELETE-with-WHERE binds `[42]`.
- Existing tests (FK ordering, total DELETE count, response shape) should keep passing — add the `!= ?` assertions on top, don't replace them.

**Related guard — DON'T leak data**: a bulk-clear endpoint should also confirm `session.role === 'admin'` (or equivalent) BEFORE any DELETE. See Part 6 (Auth Guard MUST Run BEFORE Any DB Query).

---

# Part 36: `GET /api/user/me` MUST Fall Back to JWT Payload When the DB Row Is Missing (MANDATORY — Ticket #1866)

> 🔴 **Ticket #1866:** After Ticket #1860's bulk-clear deleted the test admin's `users` row, `/api/user/me` returned 404 `ユーザーが見つかりません`. The JWT was still valid (`/api/auth/me` returned 200 from the JWT payload alone), so the user was "logged in" but `/mypage` was permanently broken — only a logout-and-relogin cycle could fix it. Many bug-fix tickets are bigger if a single auth endpoint can return 200 while a sibling returns 404 for the same session.

**MANDATORY for the `/api/user/me`-style endpoint that reads the user from the DB:**

1. **When `SELECT FROM users WHERE id = ?` returns 0 rows, do NOT return 404.** Instead, fall back to the validated JWT payload (`id`, `name`, `email`, `role` — whatever your token carries) plus `created_at: null` for fields the JWT doesn't carry. Return 200 with the payload-only object.
2. **Never leak fields that aren't in the JWT and aren't in the DB row.** `password_hash`, `last_login_at`, etc., must not appear in the fallback path. The fallback object is built field-by-field, not by spreading.
3. **Match `/api/auth/me` behaviour.** If `/api/auth/me` already returns 200 from the JWT alone, `/api/user/me` must do the same — otherwise the UI's "session valid" gate (`/auth/me`) disagrees with the "user info" gate (`/user/me`).
4. **Widen frontend types to allow `created_at: string | null`.** A returned `null` must not break the consumer — most date renderers already handle `null` as `-` (Part 27.6); confirm and adjust the type signature.
5. **Logout-clear path is a separate concern.** This rule does NOT mask a true logged-out session — token verification still runs first and a missing/invalid token still returns 401.

```ts
// ✅ CORRECT: graceful fallback to JWT payload
export async function GET(req: NextRequest) {
  const session = await verifyJwt(req);                 // returns { sub, name, email, role } or null
  if (!session) return NextResponse.json({ error: 'unauthorized' }, { status: 401 });

  await initDb();
  const [rows] = await getPool().query<RowDataPacket[]>(
    'SELECT id, name, email, role, created_at FROM users WHERE id = ? LIMIT 1',
    [Number(session.sub)],
  );
  if (rows[0]) return NextResponse.json(rows[0]);

  // DB row missing (e.g., wiped by clear-dummy-data) but JWT valid → keep the session usable
  return NextResponse.json({
    id: Number(session.sub),
    name: session.name,
    email: session.email,
    role: session.role,
    created_at: null,
  });
}

// ❌ WRONG: 404 here breaks every page that calls /api/user/me for the rest of the session
if (!rows[0]) return NextResponse.json({ error: 'ユーザーが見つかりません' }, { status: 404 });
```

**Regression test pattern**:
- Mock pool to return `[]` (no row) for the SELECT → assert response status 200 AND body contains `id/name/email/role` from the mocked JWT payload AND `created_at: null`.
- Same fallback path → assert response body does **not** contain `password_hash`.
- Mock pool to return a real user row → assert response is that row (no fallback applied).
- JWT verification fails → assert 401 (fallback only kicks in for valid JWT + missing row).
- Existing "DB row present" test stays as-is; ADD the new "missing row → 200 fallback" test alongside.

---

# Part 37: `package.json scripts.seed` Canonical File (MANDATORY — Ticket #1862)

> 🔴 **Ticket #1862:** `package.json scripts.seed` pointed at the legacy `scripts/seed.js` (30 test rows, `テスト` prefixed names). The new `scripts/seed_dummy_users.js` (25 rows, realistic Japanese names) was the intended source. `npm run seed` quietly ran the wrong script and shipped 30 wrong-named records.

> See **Part 0 — "Sample/Seed Data — Auto-Seed Inside `_doInit()`"** for the full seed/master-data/lockstep ruleset (backfill-before-early-exit, `<seedArray>.length` thresholds, INSERT/backfill column parity, master-table seeding, TS/JS lockstep).

**Unique rule (Ticket #1862):**

1. **`package.json scripts.seed` MUST point at the canonical seed file.** When you replace a legacy seed file, update `package.json` in the same PR — leaving the old shortcut wired up means `npm run seed` silently ships the wrong data.
2. **Add a regression test that reads `package.json`** and asserts `scripts.seed === 'node scripts/seed_dummy_users.js'` (or your canonical path).

```json
// ✅ CORRECT
{
  "scripts": {
    "seed": "node scripts/seed_dummy_users.js",
    "seed-sample-data": "node scripts/seed_sample_data.js"
  }
}

// ❌ WRONG: shortcut still points at the legacy file the team has retired
{ "scripts": { "seed": "node scripts/seed.js" } }
```

---

# Part 38: List-Endpoint Default Scope for User-Owned Resources (MANDATORY — Ticket #1880)

> 🔴 **Ticket #1880:** `GET /api/care-managers` defaulted to `listAllCareManagers()` (system-wide, including seed data added by other users). The ElderlyForm dropdown is supposed to show only "this user's care managers + the external managers this user added" — but the default behaviour leaked every user's data into every dropdown. The fix changed the default branch to `listCareManagersForUser(Number(session.sub))`.

**MANDATORY for every list endpoint that backs a per-user form, picker, or "my X" view:**

1. **The default branch (no query params) scopes to the calling user.** Compute `addedByUserId = Number(session.sub)` at the top of the handler and bind it into the WHERE clause. "Return everything" should require an explicit `?scope=all` flag AND an explicit admin-role check.
2. **Extract a `listXForUser(userId)` repo function** instead of branching on a parameter inside `listAllX()`. Two named functions with different SQL are easier to test, easier to grep for, and harder to accidentally swap.
3. **Self-record-first ordering** — the caller's own record (`user_id = addedByUserId`) sorts ahead of records they merely added on behalf of others. `ORDER BY (cm.user_id = ?) DESC, cm.name ASC`.
4. **`is_employed` / `is_active` filter** must run server-side. `COALESCE(is_employed, 1) = 1` (treat NULL as employed, the historical default) — clients should not need to filter `is_employed === 0` rows out themselves.
5. **Document the legacy-broad function only as `listAllX()` for seed/migration scripts.** Leave it in place but mark it as not-for-API-use, or the next refactor will accidentally wire it back into a route.

```ts
// ✅ CORRECT: per-user scope by default
export async function listCareManagersForUser(addedByUserId: number) {
  const [rows] = await pool.query<RowDataPacket[]>(`
    SELECT cm.*
    FROM care_managers cm
    WHERE cm.added_by_user_id = ? AND COALESCE(cm.is_employed, 1) = 1
    ORDER BY (cm.user_id = ?) DESC, cm.name ASC
  `, [addedByUserId, addedByUserId]);
  return rows;
}

// route.ts
export async function GET(req: NextRequest) {
  const session = await requireSession(req);
  if ('error' in session) return session.error;
  const url = new URL(req.url);
  if (url.searchParams.get('owned') === '1') return NextResponse.json(await listExternalCareManagersForUser(Number(session.sub)));
  return NextResponse.json(await listCareManagersForUser(Number(session.sub)));      // ← scoped by default
}

// ❌ WRONG: default leaks everyone's data
return NextResponse.json(await listAllCareManagers());
```

**Regression test pattern**:
- Default GET, mock `session.sub = 5` → assert SQL contains `added_by_user_id = ?` AND bound params include `5`.
- `?owned=1` GET → assert the alternate path fires AND also binds the session id.
- The legacy `listAllCareManagers()` is no longer called from any route — `rg -n 'listAllCareManagers\(' src/app` must return zero hits inside `src/app/api/`. (Inside `src/lib/seed*.ts` is acceptable.)

**Cross-cutting reminder for Part 31:** narrowing a default scope WILL leave orphan FKs in records owned by users outside the scope. Apply Part 31 (inject currently-assigned value) to every edit form that consumes the newly-scoped endpoint, in the SAME PR — otherwise you ship Ticket #1882 as a regression of this fix.

---

# Part 39: New DB Column = End-to-End Wiring in the SAME PR (MANDATORY — Tickets #1898, #1899)

> 🔴 **Tickets #1898 and #1899:** A new column `self_payment_ratio` was added to `user_certifications`. The repository INSERT/UPDATE/SELECT statements and the TypeScript `CertificationInput` type were all updated — but two layers were silently skipped:
> - **#1898:** `validateCertificationInput()` had no `self_payment_ratio` branch. The request body value was discarded before it ever reached the INSERT, so `POST /api/elderly/{id}/certifications` returned `201` with `self_payment_ratio: null` and the value was lost. The endpoint looked like it accepted the field; it just dropped it.
> - **#1899:** The `保険情報` display section on `/elderly/[id]` had no `利用者負担割合` row, and the resident edit form had no `<select>` for it. The persisted value was invisible to users and there was no UI to set it — the only way to change the field was via direct API call.
>
> Both tickets are regressions of the same "add column without wiring every layer" mistake. The schema was added, the repo wrote it, but the validator dropped it and the UI never displayed it.

This part is a checklist. **A new persisted field MUST touch every layer below in the same PR — skipping any one of them ships a silent data-loss bug or an invisible field.**

**MANDATORY layer checklist whenever a new column / field is added to a persisted entity:**

| # | Layer | What MUST change | Failure mode if skipped |
|---|-------|------------------|-------------------------|
| 1 | **DDL / migration** | `ALTER TABLE … ADD COLUMN` with correct type + NULL semantics + default | Field doesn't exist in DB |
| 2 | **Repository INSERT** | Column listed in `INSERT INTO ... (col1, col2, NEW_COL) VALUES (?, ?, ?)` and the bind array | Row created with NULL even though the input had a value |
| 3 | **Repository UPDATE** | Column listed in the `allowed` whitelist / `SET col = ?` clause | PATCH/PUT silently ignores the field |
| 4 | **Repository SELECT** | Column listed in the `SELECT col1, col2, NEW_COL` projection (or `SELECT e.*` confirmed to cover it) | API response doesn't carry the field |
| 5 | **TypeScript row interface** | `NEW_COL: type` added to `XxxRow` / response interface | Frontend autocomplete misses the field, JOIN columns disappear |
| 6 | **Validator** (`validateXxxInput`) | Branch added that normalises, enum-checks, and copies the value from `body` to `value`. **`body` key undefined → leave `value` key absent** (preserve partial-update semantics) | **Ticket #1898 repeats** — validator strips the field before INSERT reaches it |
| 7 | **API request body type** | `XxxInput`/`Create<X>Body` type extended | Caller can't type the new field |
| 8 | **List view column / badge** (if appropriate) | Render the new field where the list shows the entity | Field invisible at the list level |
| 9 | **Detail page row** (Part 27.6) | Add a `<dt>/<dd>` row with `data-testid` and `-` placeholder for null | **Ticket #1899a repeats** — persisted value is invisible to users |
| 10 | **Edit form input** (Part 27.6 + Part 31) | Add `<input>` / `<select>` (with a11y `<label htmlFor>`) bound to the new field; preselect the persisted value | **Ticket #1899b repeats** — no UI to set the value |
| 11 | **Form submit payload** | New key included in the FormData / JSON body sent to the API | UI shows the field but submitting wipes it |
| 12 | **LABELS map** (Part 19.5) | If the field is an enum (`1`/`2`/`3`), add a central `XXX_LABELS` + `XXX_OPTIONS` constant — never inline string literals | UI shows raw codes, dropdown options drift across pages |
| 13 | **Validation rule mirror** (Part 34) | Client-side validator mirrors server-side enum/regex/length | Client lets invalid values through; server 400 with no field-level error |
| 14 | **Tests** | (a) Validator pure test — valid values carry through, invalid values rejected, undefined-in-body → key absent in `value`. (b) Repository test — INSERT bind values contain the field. (c) Route integration test — POST repro from the bug ticket (request body → re-SELECT response). (d) Detail page jsdom test — row renders with persisted value and with `-` for null. (e) Form jsdom test — `<select>` exists, pre-selects, and submit payload carries the value | All four bugs above ship undetected |

**The "POST repro from the bug ticket" is the single most important test.** Build the exact request body from the failing bug report, hit the route handler, then re-SELECT the row and assert the new column equals the input value. This single test would have caught both #1898 (validator drop) and the API half of #1899 (silent NULL).

```ts
// ✅ CORRECT — validator carries the new field, INSERT writes it, UI renders + edits it

// src/lib/repositories/userCertificationRepo.ts — validator branch (Ticket #1898)
export function validateCertificationInput(body: unknown): { ok: true; value: CertificationInput } | { ok: false; error: string } {
  const b = body as Record<string, unknown>;
  const value: CertificationInput = {};
  // ... existing fields ...
  if ('self_payment_ratio' in b) {                                    // key present?
    const raw = b.self_payment_ratio;
    if (raw === null || raw === '') {
      value.self_payment_ratio = null;                                // explicit clear
    } else if (raw === 1 || raw === 2 || raw === 3) {                 // strict enum
      value.self_payment_ratio = raw;
    } else {
      return { ok: false, error: '利用者負担割合は 1 / 2 / 3 のいずれかで入力してください' };
    }
  }                                                                   // omit → no key, partial-update friendly
  return { ok: true, value };
}

// src/lib/labels.ts — central enum labels (Part 19.5)
export const SELF_PAYMENT_RATIO_LABELS: Record<string, string> = { '1': '1割', '2': '2割', '3': '3割' };
export const SELF_PAYMENT_RATIO_OPTIONS = [
  { value: '1', label: '1割' },
  { value: '2', label: '2割' },
  { value: '3', label: '3割' },
];

// Detail page row (Ticket #1899a)
<div data-testid="insuranceSelfPaymentRatio" className={styles.row}>
  <dt>利用者負担割合</dt>
  <dd>{cert?.self_payment_ratio ? SELF_PAYMENT_RATIO_LABELS[String(cert.self_payment_ratio)] : '-'}</dd>
</div>

// Edit form input (Ticket #1899b)
<label htmlFor="selfPaymentRatioInput">利用者負担割合</label>
<select id="selfPaymentRatioInput" name="self_payment_ratio" value={values.self_payment_ratio ?? ''} onChange={onChange}>
  <option value="">(未設定)</option>
  {SELF_PAYMENT_RATIO_OPTIONS.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
</select>
```

```ts
// ❌ WRONG — schema added, repo writes it, but validator strips it (Ticket #1898)
export function validateCertificationInput(body: unknown) {
  const value: CertificationInput = {};
  // ... existing fields copied ...
  // self_payment_ratio handling MISSING — body value never reaches `value` → INSERT writes null
  return { ok: true, value };
}
```

**Pre-commit grep audit for a newly added column `<col>`:**
```bash
# The new column name MUST appear in EVERY layer below
rg -n "\b<col>\b" src/lib/repositories/                     # INSERT + UPDATE + SELECT + interface
rg -n "\b<col>\b" src/app/api/                              # route handler + types
rg -n "validate.*Input"                                     # confirm validator updated
rg -n "\b<col>\b" src/app/<resource>/\[id\]/page.tsx       # detail page row
rg -n "\b<col>\b" src/components/<resource>/<Form>.tsx     # edit form input
rg -n "\b<col>\b" src/test/                                 # regression tests
```
If any of these greps returns zero matches, the layer is missing — finish wiring it before opening the PR.

**Why a checklist and not a smarter test:** the seven-or-more layers above are owned by different files, often in different packages (repo / route / page / form). No single existing test sees them all. The checklist plus the "POST repro" test is the cheapest way to make the wiring tree-shake-able by humans.

---

# Part 40: Removing a Route = Add a Redirect Rule (MANDATORY — Ticket #1894)

> 🔴 **Ticket #1894:** `src/app/elderly/page.tsx` was intentionally deleted (its function was absorbed by the home page `/`). The delete shipped with no `next.config.ts` redirect, so visiting `/elderly` from a bookmark/old link returned a bare Next.js 404 page — no header, no back button, no path to recovery. Sibling routes (`/elderly/new`, `/elderly/[id]`, `/elderly/[id]/care-plans`) were still live and unrelated.

**MANDATORY whenever you delete or rename a route under `src/app/`:**

1. **Add a redirect in `next.config.ts`'s async `redirects()` function** in the SAME PR as the route deletion. A bare `git rm src/app/<path>/page.tsx` is incomplete — Next.js doesn't auto-redirect, it 404s.
2. **Use `permanent: true` (308) for intentional removals** (the page is gone for good — search engines should drop the old URL). Use `permanent: false` (307) only for short-lived A/B / feature-flag flips.
3. **Use an EXACT `source` match — never a wildcard / segment pattern when sibling routes are still live.** `source: '/elderly'` matches `/elderly` only; `source: '/elderly/:path*'` would swallow `/elderly/new`, `/elderly/124`, and break the alive routes. Same trap with `:slug` and `(.*)`.
4. **The destination must be a 2xx page** — redirecting to another 404 just chains the error. Confirm the destination renders in the same auth state (`/elderly` is reachable by both authenticated and unauthenticated users → redirect target must match).
5. **Redirects run BEFORE middleware** in Next.js — auth middleware can't intercept a redirect. If the destination is auth-protected, middleware on the destination still enforces auth; that's fine. But don't try to gate the *redirect itself* with middleware.

```ts
// ✅ CORRECT: next.config.ts after deleting src/app/elderly/page.tsx
import type { NextConfig } from 'next';

const nextConfig: NextConfig = {
  async redirects() {
    return [
      { source: '/elderly', destination: '/', permanent: true },   // exact match, 308
      // ↑ /elderly/new, /elderly/[id], /elderly/[id]/care-plans NOT touched
    ];
  },
};

export default nextConfig;
```

```ts
// ❌ WRONG: wildcard swallows still-alive sibling routes
{ source: '/elderly/:path*', destination: '/', permanent: true }   // breaks /elderly/124 and /elderly/new

// ❌ WRONG: route deleted with no redirect at all → bare 404 page
// (Ticket #1894 was this — next.config.ts had no redirects() function)
```

**Pre-commit audit when you delete `src/app/<seg>/page.tsx`:**
```bash
# 1) Confirm the file is gone
ls src/app/<seg>/page.tsx     # should be: No such file

# 2) Confirm next.config.ts has an exact-match redirect for that path
rg -n "source: ['\"]/<seg>['\"]" next.config.ts

# 3) Confirm no over-broad pattern was added that would catch sibling routes
rg -n "source: ['\"]/<seg>/:" next.config.ts && echo "REVIEW: wildcard may break sibling routes"

# 4) Confirm sibling routes still exist on disk
ls src/app/<seg>/
```

**Regression test pattern** (`src/test/redirect/<seg>-redirect.test.ts`):
1. `import nextConfig from '../../../next.config'` — assert `typeof nextConfig.redirects === 'function'`.
2. Call `await nextConfig.redirects()` and assert one entry has `source: '/<seg>'`, `destination: '/'`, `permanent: true`.
3. Assert **no** entry has a broad pattern like `/<seg>/:path*` or `/<seg>/(.*)` (that would catch sibling routes).
4. Filesystem assertions: `src/app/<seg>/page.tsx` does NOT exist; `src/app/<seg>/new/page.tsx` and `src/app/<seg>/[id]/page.tsx` (or whichever sibling routes you kept) DO exist.

**Same rule applies to:** route group renames (`(public)` → `(marketing)`), folder splits (`/users` → `/admin/users`), tool URL cleanups (Tickets #1681, #1727 in Part 30). Any URL that previously rendered a 2xx page MUST keep doing so after the refactor — via redirect, not by leaving the old page in place.

---

# Part 41: Fixed `max-height` on Overflow Containers MUST Render a Visible Scrollbar (MANDATORY — Ticket #1895)

> 🔴 **Ticket #1895:** `MultiSelectDropdown.module.css` introduced `max-height: 280px` on `.optionList`. The `介護度` dropdown has 8 care-level options (`要支援1`, `要支援2`, `要介護1`–`5`, `未認定`) + a `全て含む` row — roughly 320px of content. The last two options (`要介護5`, `未認定`) were clipped off the bottom AND the browser's auto-hidden scrollbar gave the user no signal that more options existed. Programmatic scrolling worked; humans had no way to discover it.

Part 2's "Wide Table Horizontal Scroll" / "Mobile Tables Stacked-Card" sections already cover horizontal overflow. This part covers **vertical overflow inside dropdowns, popovers, modals, sidebars, and any fixed-height list panel**.

**MANDATORY whenever you set `max-height` + `overflow-y: auto` on a list/panel that can hold more items than the height allows:**

1. **Force a visible scrollbar cross-browser.** The default `overflow-y: auto` scrollbar is hidden on iOS/macOS Safari and modern Chrome on touch devices until the user starts scrolling — but the user has no reason to start scrolling if they can't see there's more content. Add the rules below.
2. **Size the panel relative to the viewport** (`min(<absolute>, calc(100vh - <chrome>))`) so the panel grows on a tall desktop screen and shrinks on a short mobile one. A naked `max-height: 280px` clips on every device regardless of viewport.
3. **Don't put a fixed `max-height` on the list AND its container** — pick one. The pattern below uses `max-height` on the outer `.panel` and `flex: 1 1 auto; min-height: 0` on the inner `.optionList` so the list naturally absorbs the panel's height budget.
4. **Re-verify after adding options.** A dropdown that fit 6 options at default height will clip when option #7 and #8 are added. The Ticket #1895 regression was triggered by extending the care-level enum without re-checking dropdown height.

```css
/* ✅ CORRECT: visible scrollbar, viewport-relative panel, flex-managed inner list */
.panel {
  display: flex;
  flex-direction: column;
  max-height: min(440px, calc(100vh - 120px));   /* grows on big screens, shrinks on small */
}

.optionList {
  flex: 1 1 auto;
  min-height: 0;                                  /* lets flex item shrink below content size */
  overflow-y: auto;

  /* Firefox */
  scrollbar-width: thin;
  scrollbar-color: #c1c1c1 #f5f5f5;
}

/* WebKit / Chromium — always-visible scrollbar */
.optionList::-webkit-scrollbar { width: 8px; }
.optionList::-webkit-scrollbar-thumb { background: #c1c1c1; border-radius: 4px; }
.optionList::-webkit-scrollbar-track { background: #f5f5f5; }

@media (max-width: 768px) {
  .panel { max-height: min(400px, calc(100vh - 100px)); }   /* leave room for keyboard + chrome */
}
```

```css
/* ❌ WRONG: fixed inner max-height clips, default scrollbar hides on touch — last items invisible */
.optionList {
  max-height: 280px;       /* clips at exactly 280px regardless of viewport */
  overflow-y: auto;        /* iOS/macOS auto-hides the scrollbar → no visual signal */
}
```

**Apply this pattern everywhere a vertically-scrolling fixed-height list lives:**
- Filter dropdowns (`MultiSelectDropdown`, `SelectDropdown`, autocomplete suggestion panels)
- Comment threads / notification panels with `max-height`
- Sidebars and side-sheets with internal scroll
- Modal bodies whose content can exceed the modal height (Part 18.6 may already cover the spinner inside)
- Date pickers, time pickers (their year/month lists also clip)

**Optional UX-enhancement (recommended for >5 items below the fold):** add a top/bottom fade-mask via `mask-image: linear-gradient(...)` on `.optionList`, OR a small `▼` peek indicator below the panel, so even when the scrollbar is hidden mid-pause the affordance survives. Pure-color themes can use a 1px gray bottom border on the panel as a minimal fallback.

**Pre-commit grep audit:**
```bash
# Find every fixed-pixel max-height on a scrollable element
rg -n "max-height: \d+px" src/components src/app -g '*.module.css' -g '*.css'

# For each hit, confirm the same selector (or a parent it inherits from) has scrollbar styling
rg -n "::-webkit-scrollbar" src/components src/app -g '*.module.css' -g '*.css'
rg -n "scrollbar-width: thin" src/components src/app -g '*.module.css' -g '*.css'
```
Any `max-height: <N>px` on an `overflow-y: auto|scroll` element WITHOUT a sibling `::-webkit-scrollbar` rule is a Ticket #1895 candidate.

**Regression test pattern** (`*.test.tsx`, jsdom + `fs.readFileSync`):
1. **DOM check:** render the component with the longest realistic enum (e.g., all 8 care-levels + `全て含む`) → assert every option `<input type="checkbox">` exists in the DOM. jsdom doesn't apply CSS, so this confirms the data layer renders all rows.
2. **Click-through:** click the last two options, then `確認`, then assert `onConfirm` receives both values (catches the data-layer regression even if a future CSS change clips again).
3. **CSS source check:** `fs.readFileSync` the `.module.css` file and assert: (a) the `.optionList` block does NOT contain a fixed-pixel `max-height: \d+px`; (b) it DOES contain `min-height: 0` AND `overflow-y: auto|scroll`; (c) the file contains `scrollbar-width: thin`, `scrollbar-color:`, `::-webkit-scrollbar`, AND `::-webkit-scrollbar-thumb`; (d) `.panel`'s `max-height` is either a `min(…)` / `calc(…)` expression OR ≥400px (no naked `max-height: 280px` regression).

The CSS-source assertions are critical — jsdom skips real layout, so the only way to lock in the fix is to read the stylesheet bytes and grep for the bad pattern.

---

# Part 42: Adding a JOIN-Backed Column? Anchor Its User-Facing Label to the JOIN Source — Don't Reuse a Label Already Used on the Detail Page With a Different Meaning (MANDATORY — Tickets #1890, #1891)

> 🔴 **Tickets #1890 and #1891:** Ticket #1889 added `LEFT JOIN users u ON u.id = ep.assigned_user_id` to `elderlyRepo.listElderly()` and exposed `assigned_user_name`. Ticket #1890 wired a list column called `担当者` to that value. But the detail page's `担当者: -` row was bound to `care_manager_name` (an entirely different JOIN — `LEFT JOIN care_managers`). So:
> - **List view:** `担当者` column showed `admin` for every row (the user who created the record).
> - **Detail view:** `担当者` field showed `-` (no care manager assigned).
> - **Filter:** `担当者 = admin` returned all 30 rows because the list column was the wrong column. `admin` was never actually a care manager.
>
> Two different DB columns + one Japanese label = silent semantic collision. The fix was to revert the whole `assigned_user_name` exposure (Ticket #1891).

**The root cause is label-reuse, not the JOIN itself.** Multiple JOINs are fine — but each JOINed display column must have its OWN unique user-facing label, and labels must mean the same thing on every page that uses them.

**MANDATORY when you expose a new JOIN-backed display column AND the entity already has a detail page or list view:**

1. **Open the existing detail page first.** Grep every `<dt>`/`<th>` label that already appears (`担当者`, `保険者`, `所属`, etc.) — those labels are RESERVED for the column they currently bind to. Picking the same Japanese label for a different DB column is a Ticket #1890/#1891 in waiting.
2. **Anchor the new label to the JOINed source table.** `LEFT JOIN users` → `登録者` / `作成者`, not `担当者`. `LEFT JOIN care_managers` → `担当ケアマネジャー`, not just `担当者`. The label should be unambiguous about *which* relationship it's surfacing — if a non-developer can't tell from the label alone which table the value came from, the label is wrong.
3. **Cross-reference list ⇄ detail labels in the SAME PR.** If you add `assigned_user_name` to the list, you MUST also add it to the detail page with the same label, OR not add it to the list at all. Asymmetric exposure (list-only) is exactly how Ticket #1890 shipped.
4. **A filter named `担当者` MUST drive the same field that the column named `担当者` displays.** The dropdown options, the filter predicate, and the column accessor must all read the same key. Different `担当者`s means the filter does nothing OR filters the wrong field — both ship as "filter is broken".
5. **Revert is sometimes the right answer.** If the new JOIN duplicates a capability that already exists under a clearer label (`担当ケアマネジャー` filter already filters `care_manager_id`), the cheapest fix is to remove the new code entirely. Adding a second column with a more disambiguated label is acceptable, but only if there is a real user-facing reason to surface both.

```ts
// ✅ CORRECT: each JOIN gets a label anchored to its source table; no label collision
export interface ElderlyListRow {
  id: number;
  name: string;
  care_manager_id: number | null;
  care_manager_name: string | null;     // ← 担当ケアマネジャー (LEFT JOIN care_managers)
  assigned_user_id: number | null;
  assigned_user_name: string | null;    // ← 登録者 (LEFT JOIN users)
}

// JSX — same labels used on detail page
<th>担当ケアマネジャー</th>
<th>登録者</th>

// Filter dropdown — driven by the same key as the column
<MultiSelectDropdown label="担当ケアマネジャー" options={careManagerOptions} value={filters.careManagers} ... />
// `filters.careManagers` is checked against `row.care_manager_id` — NOT `row.assigned_user_id`
```

```ts
// ❌ WRONG (Ticket #1890/#1891 shape): list calls it 担当者, detail's 担当者 means something else
<th>担当者</th>   {/* binds to row.assigned_user_name = 'admin' for every row */}

// Meanwhile on /elderly/[id]/page.tsx:
<dt>担当者</dt><dd>{detail.care_manager_name ?? '-'}</dd>
//    ↑ same label, different DB column → silent semantic conflict
```

**Pre-commit grep audit:**
```bash
# 1) List every user-facing label already used on the detail page for this entity
rg -nE '<(dt|th)>([^<]+)</(dt|th)>' src/app/<resource>/\[id\]/page.tsx

# 2) Confirm your new list column label is NOT in that list, OR if it is, that it binds to the SAME DB field
rg -n '"担当者"|>担当者<' src/components/<resource>/ src/app/<resource>/

# 3) Confirm the filter dropdown name matches the column it filters
rg -nE 'label="[^"]+"' src/components/<resource>/<SearchFilter>.tsx
```

**Regression test pattern:**
1. **Label uniqueness** (component test): for each JOIN column added, assert the rendered `<th>` label is NOT identical to any `<dt>` label on the matching detail page (read both files at test time, or pass labels as constants and assert they don't collide).
2. **Worst-case data** (jsdom): render the list with a fixture where `assigned_user_name === 'admin'` for every row AND `care_manager_name === null` for every row. Assert that `tbody.textContent` does NOT contain `'admin'` under any `担当者` header that's supposed to mean "care manager". This is the exact Ticket #1891 repro — it ships when a tester reads "every row says admin" and doesn't realise admin is from a different JOIN.
3. **Filter coherence** (integration): apply the `担当ケアマネジャー = admin` filter → assert the rendered list reads from `care_manager_name`, not `assigned_user_name`. Apply the filter when no row has `care_manager_id` set → assert 0 results (the Ticket #1890 expectation).

**The "revert is the fix" lesson:** when a feature ships as a confusing duplicate of an existing one, the cheap fix is `git revert`, not a label patch. Add the column back only when there's a clear user story for why both names need to be visible.

---

# Part 43: Reverting a UI Change MUST Sweep Every Dependent Guard / Flag / Disabled-State (MANDATORY — Ticket #1887)

> 🔴 **Ticket #1887:** Ticket #1885 reverted #1844 (removing a `transcribeMessage` dismiss button) but the same revert also removed the audio file upload UI (~26 lines). Two tickets later, Ticket #1886 added `hasRecordingFile = !!detail?.recording_url` to disable the `STT変換` button when no recording was registered. After #1885's revert removed the only UI that could *set* `recording_url`, the STT button became **permanently disabled on every interview page**. The feature was non-functional from the moment the revert merged — Browser Test caught it on the next run.

When a revert removes UI controls, **every guard, disabled-flag, conditional rendering, or feature flag that depended on those controls becomes unreachable**. The revert author owns auditing them.

**MANDATORY whenever you `git revert` a commit that touches UI:**

1. **Read the diff of the revert (not just the original commit) and list every UI control / form input / button / file picker the revert removes.** A revert that touches `*.tsx` removes UI by definition — write down which controls disappeared.
2. **For each removed control, grep the codebase for downstream guards that depend on its output.** Examples:
   - File upload removed → grep for `recording_url`, `audio_url`, `attachment_id`, `upload_complete` — any state these controls set.
   - Form submit removed → grep for `submitted`, `is_complete`, `awaiting_*` — any state the form transitions.
   - Toggle removed → grep for the boolean it flipped.
3. **Check whether any of those grep hits is now `false` / `null` / `undefined` for the entire app's lifetime.** A `disabled={!hasRecordingFile}` guard with no path to set `recording_url` is a permanent dead state. Either re-add the missing UI in the same PR OR remove the guard (and confirm the dependent code path is acceptable in the always-`false` state).
4. **Run the affected feature end-to-end before declaring the revert done.** Open the page in a browser (or Browser Test), click the button the revert kept, and confirm it still does what its label says. A revert that compiles is not necessarily a revert that ships a working app.
5. **The regression test for the revert itself is NOT enough.** Ticket #1885 added a regression test asserting "the dismiss button is gone" — and that test passed. The test for the dependent feature (`STT変換 button is reachable from a fresh interview page with the upload UI`) was what would have caught #1887.

```tsx
// ✅ CORRECT: revert sweeps the dependent guard
// Original commit (#1844): added <button data-testid="transcribeMessageDismiss"> AND audio upload UI
// Revert PR: removes ONLY the dismiss button, keeps the audio upload UI, keeps hasRecordingFile guard

// ❌ WRONG (Ticket #1885 shape): revert removed unrelated upload UI
// → Ticket #1886's `disabled={!hasRecordingFile}` becomes permanently true
//   because there's no UI left to set recording_url
<button disabled={!hasRecordingFile} onClick={onTranscribe}>STT変換</button>
//        ↑ never becomes false in production — STT feature dead
```

**Pre-revert audit checklist:**
```bash
# 1) See the full diff of the revert
git show <revert-commit> --stat                            # which files
git show <revert-commit> -- '*.tsx' '*.jsx'                # what UI disappears

# 2) For every removed control, find downstream state and guards
rg -n 'recording_url|audio_url|hasRecording' src/

# 3) For every disabled={...} flag in the affected page,
#    confirm there is still a UI path that flips it to enabled
rg -n 'disabled=\{!' src/app/<page>/page.tsx
```

**Regression test pattern** (jsdom, in the revert PR):
1. Existing "thing-X is gone" assertion stays (Ticket #1885 already had this).
2. ADD a "the dependent feature still works" assertion. For #1887 this would be: render the interview page, simulate `recording_url=null` → assert STT button is disabled (still correct); then simulate the upload flow (mock the file input + POST) → assert `recording_url` is set → assert STT button becomes enabled. Without this test, the revert ships an always-disabled feature.
3. **Integration check:** in the revert PR description, list every `disabled=` / `hidden=` / `aria-disabled=` flag in the affected page tree and confirm each one has a reachable path to its opposite state. If any flag is "dead" (always-true or always-false), the revert is incomplete.

**Generalization:** the same rule applies to **rollbacks via feature flag**, not just `git revert`. Flipping a flag that hides a UI control will starve downstream guards just as effectively. Audit them before the flag flip.

---

# Part 44: Migration SQL Files MUST Be Mirrored in `ensureSchema()` ALTER Loop (MANDATORY — Ticket #1917)

> 🔴 **Ticket #1917:** Migration `011_interviews_schema_change.sql` added `input_type`, added `summary`, dropped `next_plan`, and added a FULLTEXT index on the `interviews` table. The repository (`interviewRepo.ts`) was updated to SELECT/INSERT/UPDATE with the new column set — but the migration file was **never executed against the deployed dev DB**. Coolify deploy ships the container; it does **not** run `migrations/*.sql`. Every `/api/interviews` route returned HTTP 500 with `Unknown column 'input_type'`. The entire 面談 feature was unusable on prod.

**The migration SQL file is documentation. The actual runtime schema is whatever `ensureSchema()` produces on container boot.** A migration file with no matching `ensureSchema()` ALTER block is dead code that lies to readers about what columns exist.

**MANDATORY whenever you add a file under `migrations/*.sql` or otherwise change a deployed table's column set:**

1. **Add the same ADD/DROP/MODIFY statements to `ensureSchema()` in `src/lib/db.ts` in the SAME PR.** Each statement gets its own `try/catch` that swallows `ER_DUP_FIELDNAME` (column already exists), `ER_CANT_DROP_FIELD_OR_KEY` (column already gone), and `ER_DUP_KEYNAME` (index already exists). See "DB Rules Summary" rule about independent migrations — each ALTER must be in its OWN try-catch.
2. **Order matters for inter-dependent statements** — e.g., FULLTEXT index that references `summary` must be added AFTER `ADD COLUMN summary`. Place the ALTER block strictly in dependency order; don't rely on MySQL to retry.
3. **DROP COLUMN is the most dangerous step** — it's the only one that destroys data. Wrap it in its own try-catch AND verify that `git grep -nw <colname> -- 'src/**'` returns zero hits before the DROP runs. Same rule as the existing "Dropping or Renaming a DB Column" section: the drop and the code-reference sweep must ship together.
4. **The `migrations/NNN.sql` file is still useful as a human-readable changelog** — keep it, but its purpose is documentation, not execution. Add a one-line header comment: `-- Mirrored in src/lib/db.ts ensureSchema(); migration NOT auto-run by deploy.`
5. **Don't write a new `if (process.env.RUN_MIGRATIONS === '1')` runner** — that just creates another step nobody remembers to perform. The `ensureSchema()` boot-time self-heal pattern is the single execution path; everything else is config drift.

```typescript
// ✅ CORRECT: ensureSchema() picks up migration 011 idempotently
async function ensureSchema(): Promise<void> {
  // ... existing CREATE TABLE IF NOT EXISTS for interviews ...

  // Migration 011: interviews schema change (Ticket #1917)
  try {
    await pool.execute(
      "ALTER TABLE interviews ADD COLUMN input_type ENUM('manual','recording') NOT NULL DEFAULT 'manual' AFTER interview_date"
    );
  } catch (err: unknown) {
    const e = err as { code?: string };
    if (e.code !== 'ER_DUP_FIELDNAME') throw err;
  }
  try {
    await pool.execute('ALTER TABLE interviews ADD COLUMN summary LONGTEXT NULL AFTER transcript');
  } catch (err: unknown) {
    const e = err as { code?: string };
    if (e.code !== 'ER_DUP_FIELDNAME') throw err;
  }
  // FULLTEXT index DEPENDS on `summary` column existing — must come AFTER the ADD COLUMN above
  try {
    await pool.execute('ALTER TABLE interviews ADD FULLTEXT KEY ft_interview_search (content, transcript, summary)');
  } catch (err: unknown) {
    const e = err as { code?: string };
    if (e.code !== 'ER_DUP_KEYNAME') throw err;
  }
  // DROP COLUMN — only after `git grep -nw next_plan -- 'src/**'` returned zero hits
  try {
    await pool.execute('ALTER TABLE interviews DROP COLUMN next_plan');
  } catch (err: unknown) {
    const e = err as { code?: string };
    if (e.code !== 'ER_CANT_DROP_FIELD_OR_KEY') throw err;
  }
}
```

```typescript
// ❌ WRONG: migration file added, ensureSchema() unchanged
// migrations/011_interviews_schema_change.sql exists with the ALTERs
// src/lib/db.ts ensureSchema() still has only the original CREATE TABLE
// Result: deployed DB stays on old schema; repo SELECTs new columns → 500 on every request
```

**Pre-commit grep audit for any new `migrations/NNN_*.sql`:**
```bash
# 1) Every ALTER in the migration MUST appear in ensureSchema()
grep -E '^(ALTER|CREATE|DROP)' migrations/011_interviews_schema_change.sql
# 2) Each ALTER's column name must be findable in src/lib/db.ts
rg -n 'ALTER TABLE interviews' src/lib/db.ts
# 3) DROP COLUMN sweep — confirm zero source references remain
git grep -nw next_plan -- 'src/**' 'scripts/**'
```

**Regression test pattern** (`src/test/lib/db.test.ts`):
- Assert each ALTER from the migration appears in the DDL list `ensureSchema()` executes.
- Assert FULLTEXT/index statements come AFTER their dependency `ADD COLUMN` statements (use `indexOf` on the captured query list).
- Make one ALTER throw `ER_DUP_FIELDNAME` → assert `ensureSchema()` continues to the next ALTER (independent try/catch contract).
- Assert the `CREATE TABLE` definition emitted by `ensureSchema()` does NOT contain the dropped column name (e.g., `next_plan`) — so fresh DBs and migrated DBs converge on the same shape.
- Route smoke test: `GET /api/interviews` returns 200 (not 500) after `_doInit()` runs against an in-memory mock pool — catches the original bug shape end-to-end.

**Why both files exist:** `migrations/NNN.sql` is for code review and for human DBAs running ad-hoc against staging. `ensureSchema()` is what the deployed app actually runs. They serve different audiences but must agree byte-for-byte on the schema shape. Diverging the two is the Ticket #1917 bug.

---

# Part 45: API Field Renames / Splits MUST Sweep Every UI Consumer in the Same Commit (MANDATORY — Tickets #1918, #1921)

> 🔴 **Ticket #1918:** `/api/elderly` was changed (Ticket #1867) to return residents with split `last_name` + `first_name` fields instead of a single `name`. Two pages — `InterviewForm.tsx` (new + edit) and `/interviews` filter — still rendered `<option>{item.name}</option>`, an undefined property → every dropdown option showed as blank. Users saw the IDs in the dropdown but no names, making the 利用者 selector unusable across three pages.
>
> 🔴 **Ticket #1921 (sibling):** The same schema-change PR also removed the `担当者` (`conducted_by`) `<select>` from `InterviewForm.tsx` outright — losing both create-time and edit-time ability to assign a care manager. The form went from a 4-field form to a 3-field form in a commit that was titled "schema cleanup".

The pattern: a server-side change (renamed/split field on an API response, or removed schema column) ships without sweeping the components that consume the old shape. The route returns a 200; the UI silently breaks.

**MANDATORY whenever an API response field is renamed, split, or removed (Part 39 is the DB-column analogue; this section is the API-response analogue):**

1. **Treat every change to a route's response shape as a breaking change** — even a "compatible" addition of a split field (`last_name` + `first_name` while `name` still exists) is a regression magnet for any future cleanup. List the consumers BEFORE the rename, not after the breakage:
   ```bash
   # Find every consumer of the field about to change
   rg -n '\.name\b' src/components/Interview* src/app/interviews/
   rg -n 'item\.name|elderly\.name|resident\.name' src/
   ```
2. **Update every consumer in the SAME commit as the API change.** A "rename in API now, update UI next sprint" plan ships as a blank-dropdown bug on the deploy in between. There is no acceptable "next sprint" — the rename and the sweep are one atomic change.
3. **For split fields (`name` → `last_name` + `first_name`), provide a tiny formatter helper and use it everywhere a display name is rendered:**
   ```ts
   // src/lib/formatPersonName.ts — single source of truth
   export function formatPersonName(p: { last_name?: string | null; first_name?: string | null }): string {
     return [p.last_name ?? '', p.first_name ?? ''].filter(Boolean).join(' ').trim();
   }
   ```
   Every `<option>`, every `<td>`, every greeting label imports the same helper. This converts "five places to update" into "one place to test" and makes the next rename (suffix → honorific, etc.) cheap.
4. **Never silently delete an existing form field during a schema-change PR.** If the column behind the field is staying, the field stays — even if the new schema has new fields too. If the column is going, the deletion needs its own line in the PR description that calls it out explicitly, AND a check that no upstream consumer (auto-save, ticket auto-register) depends on the field being submittable. The Ticket #1921 PR removed `担当者` as a side-effect of refactoring the form for new fields — there was never a deliberate decision to drop the feature.
5. **Browser Test is the catch-all backstop, not the primary defense.** Browser Test caught both #1918 and #1921 within minutes of the dev deploy — but only because the bot exists. In repos without it, both bugs would have shipped to users. Write the per-component jsdom regression test so a non-bot CI also catches the next one.

```tsx
// ✅ CORRECT: use the shared formatter, no inline property reads
import { formatPersonName } from '@/lib/formatPersonName';

<select name="elderly_person_id">
  {residents.map(r => (
    <option key={r.id} value={r.id}>{formatPersonName(r) || `ID:${r.id}`}</option>
  ))}
</select>

// ❌ WRONG: reads `.name` which no longer exists on the API response
<option key={r.id} value={r.id}>{r.name}</option>
// ↑ renders as blank, dropdown becomes ID-only
```

**Pre-commit grep audit when renaming/splitting an API field `X` → `X1` + `X2`:**
```bash
# Every old reference must be replaced or use the formatter helper
rg -n '\b\.X\b|\["X"\]' src/
# Confirm no <option> / <td> / <span> still consumes the old shape
rg -nE '<(option|td|span|li)[^>]*>\s*\{?\s*\w+\.X' src/
# Confirm the formatter helper is the only place that joins the two new fields
rg -n 'last_name.*first_name|first_name.*last_name' src/
```

**Regression test pattern**:
1. **Per-component jsdom test** for each dropdown / list that consumes the changed API: mock the route to return the NEW shape (`{id: 1, last_name: '佐藤', first_name: '君江'}` — no `name`), render, assert `option.textContent === '佐藤 君江'`. Repeat with `first_name: ''` → expect `'佐藤'` (no trailing space).
2. **Filter-page test** for list/index pages that also use the same dropdown — they almost always exist (filter on `/interviews` mirrors selector on `/interviews/new`).
3. **Negative test:** assert the rendered text does NOT contain `'undefined'` (the literal string) — the silent-blank-option failure mode shows up as either empty text OR `'undefined undefined'` depending on the formatter.
4. **Form-completeness test** for any "schema cleanup" PR: snapshot the set of `<input name="...">` / `<select name="...">` on the form BEFORE the change, assert the AFTER set is a superset (no field deletions), UNLESS the PR explicitly lists the field in a "fields removed" comment.

---

# Part 46: Nullable DB Columns + `<select>` Initial Values — The `String(null)` → `"null"` Trap (MANDATORY — Ticket #1923)

> 🔴 **Ticket #1923:** Legacy interviews created before the `conducted_by` column existed had `conducted_by = NULL`. The edit page bound the form's initial value via `String(detail.conducted_by)`. **`String(null)` evaluates to the literal string `"null"`** — not the empty string. The `<select>` had no `<option value="null">`, so the browser silently dropped the value and the dropdown showed the placeholder `選択してください`. The field had `required`, so clicking `更新する` triggered browser-native required-field validation and BLOCKED the submission — and any other edits (面談内容, 面談日, 利用者) on the form were lost. **Users could not edit any legacy interview at all.**

This is a one-line bug with a wide blast radius: every legacy row with a NULL FK becomes uneditable, and the user has no error message — only a focus jump to the dropdown. The pattern keeps showing up because `String()` is the obvious-looking type coercion and the trap is invisible until production data has NULLs.

**MANDATORY whenever feeding a nullable DB column into a `<select>` / `<input>` initial value:**

1. **Never use bare `String(x)` to coerce a possibly-null value for a form control.** `String(null)` is `"null"`, `String(undefined)` is `"undefined"` — both are non-empty strings that no `<option>` matches. Use a null-safe converter:
   ```ts
   // ✅ CORRECT: null/undefined → empty string, otherwise stringified
   const toFormString = (v: unknown): string => (v == null ? '' : String(v));
   <select defaultValue={toFormString(detail.conducted_by)}>
   ```
   Or inline: `detail.conducted_by != null ? String(detail.conducted_by) : ''`.
2. **For `required` selects bound to a nullable FK, auto-pick a sensible default when the persisted value is null** — typically the first option in the fetched list (which the API can sort by "self-record first" for `担当者`-style fields). This is the Ticket #1923 fix: the helpful default unblocks the submit AND records a value, instead of silently re-NULLing the field.
3. **Never combine a `required` attribute with a value that won't match any option.** Either drop `required` (and let the API treat null as a valid update), or guarantee an in-range default via auto-pick. Browser-native required validation is silent — there's no banner, just a focus jump — which is why this bug feels like "the button doesn't work."
4. **The two repairs (a) accept-NULL and (b) auto-pick differ in semantics.** Repair (a) requires changing the API to allow null on update; repair (b) leaves the API strict and only changes the UI. Ticket #1923 chose (b) because the `担当者` field is meaningful and a blank value is bad data. Pick deliberately, document the choice in the ticket.
5. **Test against legacy NULL data, not freshly-created rows.** Most test fixtures populate every field, masking the bug entirely. Add an explicit "legacy row with NULL FK" fixture to the form's jsdom suite.

```tsx
// ✅ CORRECT: null-safe initial value + auto-pick default for required select
interface InterviewFormProps {
  initial?: { conducted_by?: number | null };
}

export function InterviewForm({ initial }: InterviewFormProps) {
  const { data: careManagers } = useSWR<CareManager[]>('/api/care-managers', fetcher);
  // Null-safe coercion — '' matches a placeholder option AND lets the auto-pick below win
  const initialConductedBy = initial?.conducted_by != null ? String(initial.conducted_by) : '';
  const [conductedBy, setConductedBy] = useState(initialConductedBy);

  // Auto-pick first option when nothing was persisted (sensible default for required field)
  useEffect(() => {
    if (!conductedBy && careManagers?.length) setConductedBy(String(careManagers[0].id));
  }, [conductedBy, careManagers]);

  return (
    <select required value={conductedBy} onChange={e => setConductedBy(e.target.value)}>
      <option value="">選択してください</option>
      {careManagers?.map(m => <option key={m.id} value={m.id}>{m.name}</option>)}
    </select>
  );
}

// ❌ WRONG: String(null) → "null" → no option matches → required validation blocks submit
const initialConductedBy = String(initial?.conducted_by);  // "null" when legacy data
<select required defaultValue={initialConductedBy}>...</select>
```

**Pre-commit grep audit:**
```bash
# Find every String(...) coercion feeding a form control
rg -n 'String\(' src/components/ src/app/ | rg -i 'initial|default|value'
# Inspect each hit — does the inner expression have a `?` / `| null` / `| undefined` in its type?
# If yes, replace with the null-safe pattern.
```

**Regression test pattern** (`src/test/components/<Form>.test.tsx`):
1. **Legacy NULL fixture**: render with `initial={{ conducted_by: null }}` + mocked options list → assert `select.value` ends up as the first option's id (NOT `'null'`, NOT `''`).
2. **Submit without touching dropdown** on legacy fixture → assert the POST/PUT body contains the auto-picked integer id (not empty, not the string `'null'`).
3. **Undefined too**: render with `initial={{}}` (key absent) → same assertions as above.
4. **Required + no options yet** (async fetch hasn't resolved): assert the form does not allow submit (no false-positive empty write) and shows no error toast (the loading state is normal).
5. **Integration test** the detail → edit flow on legacy rows: `GET /api/interviews/<legacy-id>` returns `conducted_by: null` → page opens edit → submit → re-GET → assert `conducted_by` is now the auto-picked id (heals legacy data on the first edit).

**Generalization:** the trap is `String()` on anything potentially null/undefined. Same risk for `<input type="number" value={String(x)}>` (renders the string `"null"`), `<input value={String(date)}>` (renders `"null"` instead of an ISO date), and JSON.stringify of a coerced value (silently emits `"null"` as a string). When in doubt, route through a `toFormString()` helper and unit-test it once.

---

# Part 47: `disabled` Prop on Reusable Form Inputs MUST Be Conditional, Not Constant (MANDATORY — Ticket #1920)

> 🔴 **Ticket #1920:** The same `InterviewForm.tsx` is rendered by both `/interviews/new` (create — needs the 利用者 dropdown editable AND optionally URL-presettable) and `/interviews/[id]` (edit — needs the dropdown editable so a wrongly-assigned resident can be reassigned). The schema-change PR added `disabled` unconditionally to the 利用者 `<select>` inside the shared form. The dropdown was locked in BOTH modes — including edit mode, where the entire purpose is to fix a wrong assignment. The 面談日 and 面談内容 fields stayed editable, masking the bug as "this one field is broken" rather than "the form has lost edit capability."

A shared form component reused across multiple pages is the most common place for `disabled` regressions. The bug is invariably "I needed it disabled in ONE call site and put the `disabled` attribute on the JSX directly instead of plumbing a prop." The next render path inherits the disablement and the feature dies silently.

**MANDATORY whenever a reusable form component renders an input/select/button with `disabled`:**

1. **`disabled` must be driven by a prop with a default of `false`** — never a hardcoded `disabled` attribute, never `disabled={true}`. The default means "all existing call sites keep working unchanged"; the prop means "the one call site that needs it can opt in":
   ```tsx
   // ✅ CORRECT: opt-in prop with safe default
   interface InterviewFormProps { disableElderlySelect?: boolean }
   export function InterviewForm({ disableElderlySelect = false }: InterviewFormProps) {
     return <select disabled={disableElderlySelect}>...</select>;
   }
   // Call sites:
   <InterviewForm disableElderlySelect />                 // /interviews/new?elderly_id=123 (URL-preset)
   <InterviewForm />                                       // /interviews/new (normal)
   <InterviewForm />                                       // /interviews/[id] (edit)
   ```
2. **A `disabled={true}` literal in shared component JSX is almost always wrong.** During code review, every such literal must be questioned: "Which call site needed this?" If the answer is "only one of N call sites", refactor to a prop. If the answer is "always", reconsider whether the control should even render.
3. **When you SWAP a `disabled={someProp}` for `disabled` (unconditional) during a refactor, you are removing the call-site's ability to enable the control. This is a destructive change masquerading as cleanup.** Treat it the same as removing a public API method — sweep every call site first.
4. **The edit-mode handler MUST NOT pass `disabled` props for fields that the edit flow needs to change.** When the detail page renders the form for edit mode, audit every `disable*` prop it passes — every one of them costs the user a piece of edit capability. If the field's value is in the PUT body, the control must be enabled.
5. **The PUT body schema is the contract.** If `<select disabled>` and the PUT body still includes that field, the user can never change it but the field is still written from `initial` — that's a confusing read-only-but-not-really state. Either drop `disabled` AND keep the field in PUT, or drop both and convert to a read-only display.

```tsx
// ✅ CORRECT: edit page passes no disable* props for editable fields,
//            and the PUT body includes every editable field
export default function InterviewDetailPage({ detail }: { detail: InterviewRow }) {
  return (
    <InterviewForm
      initial={detail}
      onSubmit={async values => {
        await fetch(`/api/interviews/${detail.id}`, {
          method: 'PUT',
          body: JSON.stringify({
            elderly_person_id: values.elderly_person_id,    // ← in body because select is enabled
            conducted_by: values.conducted_by,
            interview_date: values.interview_date,
            content: values.content,
          }),
        });
      }}
    />
  );
}

// ❌ WRONG: unconditional disabled in shared component — kills every call site's ability to edit
export function InterviewForm() {
  return <select disabled>...</select>;       // /interviews/[id] edit mode now broken
}

// ❌ WRONG: edit page passes disableElderlySelect, AND the PUT body omits elderly_person_id
<InterviewForm disableElderlySelect ... />
// Result: user can see resident but can never change it AND a bug fix that adds the field to PUT
//         won't actually work — the dropdown is locked
```

**Pre-commit grep audit:**
```bash
# Every `disabled` (without an `={` expression) in a shared component is suspect
rg -nE '<(input|select|button|textarea)[^>]*\bdisabled\b(?!=)' src/components/
# Every `disabled={true}` literal is suspect
rg -n 'disabled=\{true\}' src/components/ src/app/
# Every disable* prop passed by an edit page must be intentional
rg -n 'disable\w+' src/app/<resource>/\[id\]/page.tsx
```

**Regression test pattern** (`src/test/components/<Form>.test.tsx`):
1. Render with no props → assert every `<select>` / `<input>` is NOT disabled.
2. Render with `disable<Field>={true}` → assert ONLY that field is disabled, others remain enabled.
3. Render with `disable<Field>={false}` explicitly → identical to no-props case (sanity check on the default).
4. **Edit-page integration test:** simulate `/interviews/[id]` edit flow → open form → assert every field the PUT body sends has an enabled control. Iterate the PUT body keys, query the form for `<input name={key}>` / `<select name={key}>`, assert `!disabled`. This catches future regressions where someone adds a `disable*` prop on the page without also dropping the key from PUT.
5. **Submit a changed value on each previously-disabled-by-mistake field**: simulate a `change` event on the 利用者 select → submit → assert PUT body's `elderly_person_id` matches the new value (not the original). This is the Ticket #1920 repro shape.

---

# Part 48: External URLs — Validate Before Linking; Invalid → Render Disabled Affordance, Don't Hide the Section (MANDATORY — Tickets #1906, #1907, #1909)

> 🔴 **Ticket #1906:** A "アンケートに協力する" survey button on the home page was wired to `https://forms.gle/minnanocare-simple-survey` — a slug-style URL that LOOKS like a real Google Forms short link but is not (forms.gle uses a random alphanumeric ID like `AbCdEfGhIjKlMnOp`). Clicking the button took users to Google's "Dynamic Link Not Found" error page. The placeholder had been hardcoded as the default value of `SURVEY_URL`.
>
> 🔴 **Ticket #1907 (overcorrection of #1906):** The #1906 fix added a validator that hid the entire survey CTA section when the URL was invalid. Result: on the home page, the entire survey banner disappeared (because the env var was unset and the placeholder default was correctly rejected). The user filed a new bug — "the link from #1905 isn't visible on the homepage" — because nobody could tell that the absence was intentional.
>
> 🔴 **Ticket #1909 (third bug in the chain):** The #1907 fix left the default `SURVEY_URL = ''` — so even after deploying the real Google Forms URL became known, the home page kept showing the disabled state because nobody updated the constant. Three tickets to fix one URL.

**This is a recurring "URL configuration" failure pattern.** It chains across tickets because each fix addresses a symptom — never the root cause that a public-facing URL is being treated as a free-form string instead of a configuration value with a validator and a known-good default.

**MANDATORY whenever a UI control links to an external URL (survey, support form, partner site, etc.):**

1. **Never hardcode a slug-style placeholder that LOOKS like the real URL.** `forms.gle/minnanocare-simple-survey`, `bit.ly/our-product`, `tinyurl.com/team-page` all look real but typically aren't — and they pass code review because nobody clicks every URL in every PR. Use one of:
   - The **actual** verified URL (preferred — clicked and reached the destination during implementation), OR
   - An obviously-fake placeholder like `https://forms.gle/PLACEHOLDER` AND a renderer-level validator that rejects the literal string `PLACEHOLDER`, OR
   - The empty string `''` AND a renderer that disables the affordance.

   The middle option is best for "we know the URL exists but not what it is yet" — the validator stops the placeholder from leaking to prod, and the obviously-fake string makes the gap visible at code-review time.

2. **Add a validator that checks the URL is well-formed AND from an expected host.** Don't just check `url.length > 0` — `'broken'` and `'forms.gle/typo'` both pass that. Validate:
   ```ts
   // src/lib/validateExternalUrl.ts
   export function isValidGoogleFormUrl(url: string): boolean {
     if (!url) return false;
     try {
       const u = new URL(url);
       // forms.gle short link: /<alphanumeric ID, no slashes>
       if (u.hostname === 'forms.gle') return /^\/[A-Za-z0-9_-]{8,}$/.test(u.pathname);
       // docs.google.com long form: /forms/d/e/<id>/viewform
       if (u.hostname === 'docs.google.com') return u.pathname.startsWith('/forms/');
       return false;
     } catch { return false; }
   }
   ```
   One validator per URL family (Google Forms, Slack invite, Calendly, etc.). Reject placeholder slugs deliberately (`minnanocare-simple-survey` etc. fail the alphanumeric-only check because they contain hyphens used in slug style — adjust the regex per the real format).

3. **When the URL is invalid, render the affordance in a DISABLED state — never hide it.** Hiding the section makes it look like the feature doesn't exist, which generates a new bug report (Ticket #1907 was exactly this). Disabled state communicates: "this feature exists and is intentionally unavailable right now." Render `<button disabled>` with the same label, or `<a>` with `aria-disabled="true"` and `pointer-events: none`, or grayed-out copy.

   ```tsx
   // ✅ CORRECT: always render the section; toggle link vs disabled button
   const SURVEY_URL = process.env.NEXT_PUBLIC_SURVEY_URL ?? '';
   const isValid = isValidGoogleFormUrl(SURVEY_URL);
   return (
     <section className={styles.surveyCta}>
       <p>実際に使ってみた方を対象に、簡単なアンケートを実施しています。</p>
       {isValid ? (
         <a className={styles.surveyBtn} href={SURVEY_URL} target="_blank" rel="noopener noreferrer">
           アンケートに協力する
         </a>
       ) : (
         <button className={styles.surveyBtn} disabled aria-disabled="true">
           アンケート準備中
         </button>
       )}
     </section>
   );
   ```

4. **The fallback default for `process.env.NEXT_PUBLIC_*_URL` should be the empty string `''`, not a placeholder slug.** Empty string explicitly triggers the disabled state; a placeholder slug triggers a broken external link. The user-supplied env var (or a known-good hardcoded default) is the only source of a working URL.

5. **Every URL constant needs a regression test.** The test asserts (a) the validator rejects placeholders (`'forms.gle/our-survey'`, `''`, `'broken'`, `'http://malformed'`), (b) accepts the real form (`'https://forms.gle/AbCdEfGh12'`, `'https://docs.google.com/forms/d/e/xxx/viewform'`), and (c) the rendered component shows the disabled-button branch when the validator says `false` and the working `<a>` branch when it says `true`. Without these tests, the placeholder slug ships again on the next refactor.

6. **External link safety in BOTH branches:** the `<a>` MUST carry `target="_blank"` AND `rel="noopener noreferrer"`. The `<button>` fallback doesn't navigate so it needs no `rel` — but it must NOT have an `onClick` handler that navigates (otherwise it's a fake-disabled button). Pure `disabled`; no handlers; visibly grayed.

7. **Don't combine `<a target="_blank">` with `window.open()` in the same handler** — see existing "No `<a target="_blank">` + `window.open()` Together" section in Part 3. The link branch handles navigation; the disabled branch does nothing.

```ts
// ❌ WRONG: placeholder slug that doesn't validate as a real forms.gle ID
const SURVEY_URL = process.env.NEXT_PUBLIC_SURVEY_URL ?? 'https://forms.gle/our-survey';
// User clicks → "Dynamic Link Not Found"

// ❌ WRONG (Ticket #1907 shape): hide the section when URL is invalid
{isValid && <section className={styles.surveyCta}>...</section>}
// Result: user files "the link disappeared from the homepage" bug

// ❌ WRONG (Ticket #1909 shape): empty-string fallback never updated to real URL
const SURVEY_URL = process.env.NEXT_PUBLIC_SURVEY_URL ?? '';
// If the real URL is known and stable, hardcode it as the default — env var is the override, not the source
```

**Pre-commit grep audit:**
```bash
# Every hardcoded external URL — confirm the host matches the URL family expected
rg -nE 'https?://[^\s"]+' src/ --type tsx --type ts | rg -v 'localhost|127\.0\.0\.1|example\.com'
# Every NEXT_PUBLIC_*_URL — confirm the file has a validator import for that URL family
rg -n 'NEXT_PUBLIC_\w+_URL' src/ | rg -v 'isValid'
# Pure URL strings of forms.gle / bit.ly / tinyurl with slug-style paths → suspicious
rg -nE '(forms\.gle|bit\.ly|tinyurl\.com)/[a-z][a-z-]+' src/
```

**Regression test pattern**:
1. **Validator pure unit tests** — assert rejection of the original placeholder (`'forms.gle/minnanocare-simple-survey'`), empty string, malformed URL, wrong-host URL; assert acceptance of a real form (`'https://forms.gle/AbCdEfGh12'`).
2. **Component default-state test** — render with no env var → assert the disabled `<button>` is in the DOM AND the working `<a>` is NOT.
3. **Component valid-env test** — `jest.isolateModules(() => { process.env.NEXT_PUBLIC_SURVEY_URL = 'https://forms.gle/AbCdEfGh12'; ... })` (use `isolateModules` because the module reads the env var at import time) → assert the `<a>` is rendered with the correct `href` and `target="_blank"` + `rel="noopener noreferrer"`.
4. **Component invalid-env test** — same isolate pattern but with `'https://forms.gle/typo-slug'` → assert the disabled button branch fires (not the link).
5. **Always-rendered test** — across all three env-var states, assert the surrounding `<section>` is in the DOM (the section visibility regression of #1907 must not re-occur).

**Why three bugs for one URL:** each fix addressed the most-recent symptom in isolation. Treating the URL as a configuration value (validator + fallback + UI affordance contract) collapses the three bugs into one design that catches future failures automatically. Apply this pattern preemptively to every external URL the moment it's added — retroactive cleanup is much more expensive.

---

# Part 49: Page Redesigns MUST Delete the Old UI Block Completely — Don't Leave Stale Render Branches Beside the New One (MANDATORY — Tickets #1927, #1928)

> 🔴 **Ticket #1925 (redesign) → three follow-up bugs in one day:**
> - **#1928:** The redesign added `削除` to the new `面談内容` card header but did NOT remove the original `この面談内容を削除` text-link button (`.dangerZone` wrapper) at the bottom of the page. Two delete triggers shipped on the same screen; users hit "delete" twice or panicked at the duplication.
> - **#1927:** The redesign was supposed to hide `音声認識 (STT)` for Case 1 interviews (no `audio_file` / `recording_url`). The new conditional path was added but the old `{!isSTT && (...)}` block (~108 lines including the "録音ファイルは登録されていません。" message + file input + transcript box) was left in place, so the section kept rendering for every Case 1 interview the redesign explicitly wanted to remove it from.
>
> **Both bugs were caught by Browser Test on the next dev deploy.** They share a single root cause: a redesign that added new UI without deleting the corresponding old UI in the same diff.

A "redesign" or "refactor of layout X" ticket whose diff is **net additive** is almost always a bug. UI replacements must be net-zero (old removed, new added) or net-negative (consolidation). If the line count only goes up, audit the page rendered output — the old version is almost certainly still there.

**MANDATORY whenever a ticket replaces, restyles, or relocates an existing UI element ("redesign", "redo layout", "move the delete button to the header", "consolidate buttons into the card"):**

1. **List every render path of the element being replaced BEFORE writing new JSX.** For a button being moved into a header, that means: grep the page file (and any imported sub-components) for every `<button>` / `<a>` / handler that does the same thing the new control does. Each one is a candidate for deletion.
   ```bash
   # Example: redesign moves the "delete interview" trigger into the section header
   rg -nE '(削除|delete|onDelete|handleDelete|dangerZone|deleteBtn|deleteInterview)' \
      src/app/interviews/\[id\]/ src/components/interview*
   # Each hit is either: (a) the new control, (b) a stale duplicate to delete, or (c) intentionally separate (rare — must justify in PR description)
   ```
2. **The diff for a redesign MUST show deletions, not only additions.** If your final `git diff --stat` for the redesigned file is `+150 -0` (or `+150 -2`), stop and re-audit. A genuine UI replacement of N lines should show roughly `+M -N` where N > 0. Pure additions on a "replace X with Y" ticket are a structural smell.
3. **For conditional render blocks (`{!cond && (...)}`, `{cond ? A : B}`), audit which branches are still reachable after the redesign.** Ticket #1927's bug was a `{!isSTT && (...)}` block that the new design rendered nothing into — but the JSX block itself was never deleted, so the old children kept rendering. When you change the conditional behavior, delete the dead branch entirely; don't leave `{!isSTT && (<old children>)}` next to the new `{isSTT && (<new children>)}`.
   ```tsx
   // ❌ WRONG (Ticket #1927 shape): redesign added new card, old conditional block left in place
   {isSTT && (
     <section className={styles.sttCard}>...new audio UI...</section>
   )}
   {!isSTT && (
     // ↑ This block is the OLD design for "no audio" — redesign should have deleted it.
     //   Instead it keeps rendering "録音ファイルは登録されていません。" + file input + transcript box
     //   for every Case 1 interview, exactly the case the redesign was meant to clean up.
     <section className={styles.sttCard}>
       <p>録音ファイルは登録されていません。</p>
       <input type="file" />
       <textarea defaultValue={transcript} />
     </section>
   )}

   // ✅ CORRECT: only the new branch renders; the old branch was deleted as part of the redesign
   {isSTT && (
     <section className={styles.sttCard}>...new audio UI...</section>
   )}
   ```
4. **For "moved into the header / card" redesigns, delete the standalone wrapper (and its CSS rules) in the SAME PR.** Ticket #1928 also left orphan CSS (`.dangerZone`, `.deleteTextButton`, hover/disabled rules) in `detail.module.css` after the bottom button was finally removed in the fix. Stale CSS doesn't break the page but it (a) confuses the next reader, (b) keeps re-applying styles to any `className={styles.dangerZone}` that gets added by accident, and (c) means the next grep for `dangerZone` returns hits in two files when the answer should be zero.
   ```bash
   # After deleting the JSX, sweep the CSS module for orphaned class rules
   rg -n '\.dangerZone|\.deleteTextButton' src/app/interviews/\[id\]/detail.module.css
   # Each hit must correspond to a `className={styles.X}` somewhere in the live JSX, else delete it
   ```
5. **Regression tests for redesign PRs MUST be negative assertions, not positive ones.** A test that "the new header delete button renders" passes whether or not the old footer button is also still there. The test that catches #1928 is:
   ```ts
   // ✅ CORRECT: explicit absence assertion for the OLD trigger
   expect(screen.queryByText('この面談内容を削除')).not.toBeInTheDocument();
   expect(screen.queryByTestId('deleteInterviewBtn')).not.toBeInTheDocument();
   // AND the new control still renders
   expect(screen.getByTestId('interviewDeleteButton')).toBeInTheDocument();
   ```
   For Ticket #1927: assert the `音声認識` section, file input, "録音ファイルは登録されていません。" text, and transcript box are ALL absent when `recording_url` is null/`input_type='manual'`. Re-test for Case 2 (audio present) that the new section IS rendered. Browser Test caught both bugs because it loaded the actual page and saw the duplicate / leftover element — the equivalent jsdom assertion would have caught it pre-merge.
6. **Each existing regression test from earlier tickets on the same file must be re-read during the redesign.** If a prior ticket added `expect(getByTestId('deleteInterviewBtn')).toBeInTheDocument()`, your redesign that removes that button will fail that test — and that failure is the signal, not a nuisance to silence. The fix is to update the test to assert the new control AND assert the absence of the old one (not just to delete the prior assertion).

```tsx
// ❌ WRONG (Ticket #1928 shape): redesign added header delete button, kept the bottom dangerZone
<section className={styles.interviewCard}>
  <header className={styles.cardHeader}>
    <h2>面談内容</h2>
    <button data-testid="interviewDeleteButton" onClick={onDelete}>削除</button>  {/* new */}
  </header>
  <p>{content}</p>
  <div className={styles.actions}>
    <button>ケアプランに反映</button>
    <button>アセスメント</button>
    <button>担当者会議録</button>
  </div>
</section>

{/* ↓ OLD delete trigger — the redesign should have deleted this block entirely */}
<div className={styles.dangerZone}>
  <button
    data-testid="deleteInterviewBtn"
    className={styles.deleteTextButton}
    onClick={onDelete}
  >
    この面談内容を削除
  </button>
</div>

// ✅ CORRECT: only the new control survives; the old `.dangerZone` block and its CSS rules are deleted
```

**Pre-PR audit checklist for any ticket titled "redesign", "redo layout", "rework UI", "consolidate", "move X into Y":**
```bash
# 1) Diff stats — a "replace" should have both additions and deletions
git diff --stat HEAD~1 -- 'src/app/<page>/page.tsx' 'src/**/*.module.css'

# 2) For the affected element, count occurrences before and after — should be net-zero or net-negative
git show HEAD:'src/app/<page>/page.tsx' | grep -c '削除\|onDelete\|deleteBtn'   # before
grep -c '削除\|onDelete\|deleteBtn' 'src/app/<page>/page.tsx'                    # after

# 3) Stale CSS classes — every class in the module file must be used in JSX
rg -oE '\.\w+' 'src/app/<page>/detail.module.css' | sort -u > /tmp/classes
rg -oE 'styles\.\w+' 'src/app/<page>/page.tsx' | sort -u > /tmp/used
diff /tmp/classes /tmp/used   # extras in /tmp/classes are candidates for deletion
```

**Why this is a recurring class of bug:** redesigns are written additively because the new layout is what the ticket describes, and the old layout is "implicit" — the engineer reads the new spec, writes new JSX, and forgets that the page already has working JSX for the same controls. Browser Test catches the duplication eventually, but only after the bug ships to dev and a screenshot is generated. The cheap defense is the diff-stats audit above plus the negative-assertion regression tests: both run in <10 seconds and catch the pattern at the time of the original commit.

---

# Part 49.5: "Hide" / "Remove UI" Tickets Are JSX-Deletion Tickets — Never CSS-Hide; Read the Prior Attempt's Diff Before Re-Trying (MANDATORY — Tickets #1971, #1972)

> 🔴 **Ticket #1971** asked to hide the `編集対象のケアプラン` selector and the `週間スロット・ニーズ/目標/サービスの詳細編集` link on the care-plan edit screen. The fix attempted did not take effect — both elements kept rendering on the deployed page. **Ticket #1972** was filed as the follow-up; the actual fix was to (a) **delete the JSX blocks entirely** (not `display:none`, not `{cond && ...}`), (b) remove the now-orphan `import Link from 'next/link'`, (c) remove 7 stale tests that referenced the deleted UI (`carePlanSelector` assertions, the selector change `describe` block, a CSS-contract test for `carePlanListWrap`, two option-render tests, a history-detail selector test), and (d) replace the final `describe` block with a regression test asserting both elements are absent from the DOM.

A ticket titled "hide X", "remove X", "X 숨김 처리", "X を非表示にする" is a **JSX-deletion ticket**, not a styling ticket. CSS `display: none` and dead conditional render branches both leave the element in the source tree, the imports, the handlers, the CSS module, AND the tests — and every one of those surfaces is where the next bug comes back from.

**MANDATORY whenever a ticket asks to hide, remove, or no-longer-show a UI element:**

1. **Delete the JSX block. Do not `display: none` it. Do not wrap it in `{false && (...)}` or in a `{flag && (...)}` whose `flag` is hardcoded to `false`.** If the requirement is "this element must never render again", the only correct diff is one that removes the JSX (and any imports / helper functions / state / CSS module rules / tests that exist solely to support it).
   ```tsx
   // ❌ WRONG: CSS-hide leaves the JSX, the import, the handler, and the test in place
   <div className={styles.editTarget} style={{ display: 'none' }}>
     <label>編集対象のケアプラン</label>
     <select value={selectedId} onChange={onChange}>...</select>
   </div>

   // ❌ WRONG: dead conditional — `false &&` and `{showEditTarget && (...)}` with no toggle path are equivalent
   {false && (
     <div className={styles.editTarget}>...</div>
   )}

   // ✅ CORRECT: delete the block entirely
   // (the <div>, the <label>, the <select>, AND any now-unused state / handlers / imports above it)
   ```
2. **Sweep the file for orphan imports, state, handlers, and CSS classes after deletion.** Ticket #1972's solution explicitly called out an unused `import Link from 'next/link'` left behind by the previous attempt. The same sweep applies to `useState` hooks whose only setter was inside the deleted block, `onChange` handlers no one calls anymore, and `styles.editTarget`-style CSS module rules whose JSX consumers are now gone.
   ```bash
   # After deleting the JSX, audit the same file for now-unused symbols
   rg -n 'styles\.editTarget|carePlanSelector|onSelectCarePlan|styles\.carePlanListWrap' src/components/elderly/CarePlanTab.tsx
   # Zero hits in live JSX = the import / CSS rule / handler is dead — delete it in the same commit
   ```
3. **Update the test file in the SAME commit. Tests that asserted the element's presence are now wrong, not flaky — delete them, do not `.skip` them.** Ticket #1972 had to remove 7 stale tests (`carePlanSelector` assertions, the change-event `describe` block, a CSS-contract test for `carePlanListWrap`, two option-render tests, a history-detail selector test) before the test file passed. If your removal commit doesn't touch the test file, you almost certainly left dead assertions behind.
4. **Add a negative regression test that asserts the element is absent.** Positive assertions ("the new design renders") pass whether or not the old element is also still there. Only `queryByText` / `queryByTestId` + `.not.toBeInTheDocument()` will catch the next attempt to revive the block.
   ```ts
   it('does not render the 編集対象のケアプラン selector or the 詳細編集 link', () => {
     render(<CarePlanTab {...props} />);
     expect(screen.queryByText('編集対象のケアプラン')).not.toBeInTheDocument();
     expect(screen.queryByText(/週間スロット・ニーズ\/目標\/サービスの詳細編集/)).not.toBeInTheDocument();
   });
   ```
5. **If the ticket references a prior ticket ("in #N we asked to hide X but it is still showing"), read the prior attempt's diff FIRST.** The prior commit usually shows the exact failure mode: `display: none` instead of deletion, a conditional that never fires, the wrong file edited, two render sites and only one updated. Reproduce the still-rendering element by loading the deployed dev URL, then trace from the visible DOM back to the source — the renderer that actually emits the text/testid is the file to edit.
   ```bash
   # Find the prior attempt's commit on the same area
   git log --oneline --all -- src/components/elderly/CarePlanTab.tsx | head -20
   git show <prior-sha> -- src/components/elderly/CarePlanTab.tsx
   # If the prior diff used `display:none` / `{flag && (...)}` / left old JSX → you're re-doing it correctly: delete the JSX, don't repeat the prior pattern
   ```
6. **Search for OTHER renderers of the same element before declaring the fix done.** The element may render from a shared component, a `[tab]` route variant, or a duplicate page (see Part 50). The user-visible bug is "I still see X"; the JSX you need to delete is "wherever X comes from" — verify with a grep against the visible text, the testid, AND the CSS class name, all three.
   ```bash
   rg -n '編集対象のケアプラン|carePlanSelector|styles\.editTarget' src/
   # Zero hits across the repo after the fix
   ```

**Pre-PR audit checklist for any ticket titled "hide", "remove UI", "숨김 처리", "非表示":**
```bash
# 1) The diff MUST be net-negative on JSX lines for the affected file
git diff --stat HEAD~1 -- 'src/<path>/<file>.tsx'

# 2) Zero occurrences of the visible text, testid, AND CSS class across the repo
rg -n '<japanese-or-korean-label-from-the-ticket>' src/
rg -n '<data-testid-of-the-removed-element>' src/
rg -n 'styles\.<className-of-the-removed-element>' src/

# 3) No `display: none` / `visibility: hidden` / `{false && ` / `{showFoo && ` (with showFoo hardcoded to false) introduced in this commit
git diff HEAD~1 | rg 'display\s*:\s*none|visibility\s*:\s*hidden|\{false\s*&&|hidden\s*=\s*\{true\}'

# 4) The test file was touched in the same commit
git diff --stat HEAD~1 -- 'src/test/**/<file>.test.tsx'
```

**Why this is a recurring class of bug:** "hide" feels like a smaller, safer change than "delete", so the first attempt reaches for `display: none`, a `{flag && ...}` wrapper, or a CSS visibility tweak. Browser Test then loads the actual page and the element is still there (CSS may not apply, the flag may flip, a duplicate renderer may exist). The follow-up ticket is filed; the correct fix is always "delete the JSX, sweep dead imports/state/CSS, update tests, add a negative assertion." Start from deletion on the first attempt — there is no failure mode where deletion renders something that CSS-hiding doesn't.

---

# Part 50: Same UI Pattern in Multiple Components MUST Be Updated Together (MANDATORY — Ticket #1926)

> 🔴 **Ticket #1926:** The `/interviews` list page got a CSS rule (`overflow: hidden; text-overflow: ellipsis; white-space: nowrap`) added to `.interviewContent` in `interviews.module.css` to truncate each item's description to a single line. The SAME interview list (same item shape, same content field) was ALSO rendered inside `ElderlyTabs.tsx` under `/elderly/[id]?tab=interview` with its own `.interviewContent` class in `detail.module.css` — that class never received the truncation rule. Result: the `/interviews` page rendered correctly; the `/elderly/[id]` resident-detail tab kept rendering the same data as multi-line wrapped paragraphs, expanding each list row to the full text height. A user filed a follow-up bug because the "interview list looks broken on the resident page".

The pattern is "a list of X" rendered in two places: the dedicated index page (`/X`) AND an embedded tab on a related resource page (`/Y/[id]?tab=X`). Both render the same item shape from the same API, but they live in different files with their own CSS modules. Fixes applied to one almost always need to apply to the other.

**MANDATORY whenever you fix the styling, layout, truncation, or grid of a list/list-item:**

1. **Before declaring the fix done, grep for every component that renders the same item shape.** Use the content field name (`it.content`, `interview.content`) and the loop pattern (`.map(it =>`) — anchored on the data, not the styles, because the styling is what differs across the duplicate renderers:
   ```bash
   # Find every renderer of the interview list item shape
   rg -nE '(interview|it)\.content' src/components/ src/app/
   rg -nE '<.+ className=\{[^}]*interview[A-Z]' src/components/ src/app/
   # Every file that loops a list of interviews and renders `.content` is in scope
   ```
2. **A truncation / overflow CSS rule applied to one renderer almost always belongs on every renderer of the same shape.** The whole point of single-line truncation is "every row of this list is one line." If `/interviews/page.tsx` has it and `ElderlyTabs.tsx` doesn't, the user's mental model that "interview rows are one line" breaks the moment they navigate from one to the other.
3. **Grid / flex parent must cooperate with the truncation child.** Ticket #1926 also needed the grid template fix: `.interviewLink` was `grid-template-columns: 110px 100px 1fr` (3 tracks) for a 2-child row, so the content child ended up in the 100px middle track and overflowed into the `1fr` track without participating in its width. The truncation rule on the child does nothing if the parent doesn't constrain the available inline-size:
   ```css
   /* ✅ CORRECT: parent track is flexible AND the child has min-width: 0 so ellipsis can engage */
   .interviewLink {
     display: grid;
     grid-template-columns: 110px minmax(0, 1fr);   /* matches the actual child count */
   }
   .interviewContent {
     min-width: 0;          /* MANDATORY for ellipsis inside grid/flex — without this, the child refuses to shrink */
     max-width: 100%;
     overflow: hidden;
     text-overflow: ellipsis;
     white-space: nowrap;
   }
   ```
   `min-width: 0` on the truncation child is the recurring trap inside grid/flex — the browser default `min-width: auto` lets the child grow to fit its content, defeating `overflow: hidden`. Always add `min-width: 0` (or `min-inline-size: 0`) on the truncated child within a grid/flex parent.
4. **Don't paper over with JS `string.slice(0, 80) + '…'` — CSS truncation is the correct primitive.** A JS-side `content.slice(0, N)` truncation:
   - Cuts at a byte/char offset that's blind to width (one wide CJK character can fill the row while 80 ASCII can't).
   - Always produces an ellipsis even when the text fits — the row of `"短い"` reads `"短い…"`.
   - Loses the full text from the DOM (no `title` tooltip, no select-to-copy of the full content).
   - Doesn't compose with the responsive container (resize the window → still cut at 80 chars).
   When you find a JS slice during the sweep, replace it with the CSS truncation rule and pass the FULL string to the renderer.
5. **Add a `data-testid` to every renderer of the shared shape, named after the shape — not after the file.** Ticket #1926's fix added `data-testid="interviewItemContent-{id}"` to the ElderlyTabs renderer. Use the same testid name in BOTH renderers (`/interviews/page.tsx` AND `ElderlyTabs.tsx`) so future regression tests can iterate over all renderers with one query and assert the same invariants. Diverging testids defeats the cross-file sweep test.
6. **Cross-component regression test (mandatory after the first sibling-renderer bug on a shape):** add a jsdom test that mounts EACH renderer with the same fixture (one short content, one long multi-line content) and asserts identical truncation behavior:
   ```ts
   describe.each([
     { name: 'InterviewsPage',  Component: InterviewsPage,  props: {} },
     { name: 'ElderlyTabs(tab=interview)', Component: ElderlyTabs, props: { tab: 'interview', elderlyId: 1 } },
   ])('interview list truncation — $name', ({ Component, props }) => {
     it('renders full content text in the DOM (no JS slice)', () => {
       render(<Component {...props} />);
       expect(screen.getByText(/全文がここに入る/)).toBeInTheDocument();
     });
     it('applies the single-line truncation CSS', () => {
       render(<Component {...props} />);
       const item = screen.getByTestId(/^interviewItemContent-/);
       const cs = getComputedStyle(item);
       expect(cs.whiteSpace).toBe('nowrap');
       expect(cs.textOverflow).toBe('ellipsis');
       expect(cs.overflow).toBe('hidden');
     });
   });
   ```
   `describe.each` over the renderer list is what catches the next sibling renderer added in a future ticket — the test fails until the new renderer also applies the truncation.

```tsx
// ❌ WRONG (Ticket #1926 shape): truncation applied to /interviews only, ElderlyTabs left wrapping
// src/app/interviews/page.tsx — CSS module has the truncation rule
// src/components/elderly/ElderlyTabs.tsx — different CSS module, no truncation rule, AND uses JS slice
{interviews.map(it => (
  <Link key={it.id} href={`/interviews/${it.id}`} className={detailStyles.interviewLink}>
    <span>{it.interview_date}</span>
    <span className={detailStyles.interviewContent}>
      {(it.content ?? '').slice(0, 80)}…   {/* JS slice fights the CSS that isn't there */}
    </span>
  </Link>
))}

// ✅ CORRECT: full content rendered, CSS handles truncation, grid template matches child count
{interviews.map(it => (
  <Link key={it.id} href={`/interviews/${it.id}`} className={detailStyles.interviewLink}>
    <span>{it.interview_date}</span>
    <span
      className={detailStyles.interviewContent}
      data-testid={`interviewItemContent-${it.id}`}
    >
      {it.content}
    </span>
  </Link>
))}
```

**Pre-merge sweep when fixing list-item styling:**
```bash
# 1) Identify every renderer of the same item shape
rg -nE '\bmap\(\s*\w+\s*=>\s*[<(]' src/ | rg -i 'interview|list'

# 2) For each match, check whether the truncation CSS is present in its CSS module
for f in $(rg -lE 'interview.*\.map' src/); do
  css=$(dirname "$f")/$(basename "$f" .tsx).module.css
  echo "=== $css ==="
  rg -n 'text-overflow|white-space|interviewContent' "$css" 2>/dev/null
done

# 3) JS slice anti-pattern — any `.slice(0, [0-9]+)` on content/text/description is suspect
rg -nE '\.(content|text|description|body)\.slice\(0,\s*\d+' src/
```

**Generalization beyond truncation:** the same "two renderers, one shape" trap applies to date formatting, name formatting (see Part 45's `formatPersonName`), empty-state placeholders, sort order, and "show N more" affordances. It also applies to **sibling edit-form button rows on the same detail page** (Ticket #1932): on `/elderly/[id]`, the 基本情報 edit form's action row used `justify-content: flex-start` with a primary-styled 갱신 button, while the 介護情報 edit form on the same page used `justify-content: flex-end` with a flat-white 갱신 button. Two action rows, one detail page, divergent styles — users perceive the second form as "less important" or "broken". When you fix one edit form's action row styling, sweep every sibling edit form on the same detail page and align `justify-content`, button class names, and primary/secondary roles. Whenever you fix one of those on a list, run the renderer sweep before declaring the fix done — the second renderer is almost always there, and the second bug ticket is one Browser Test cycle away.

---

# Part 51: Modal-Triggered Form Variants MUST Have Symmetric "Back to Method Selection" Affordances (MANDATORY — Ticket #1931)

> 🔴 **Ticket #1931:** `/interviews/new` opens an `InterviewInputMethodModal` with two choices: `📝 直接入力` (manual form) and `🎙️ 録音ファイルから変換` (STT form). The STT form correctly renders a `← 入力方法を選び直す` button that reopens the modal. The manual form has no such button — the only navigation out is `← 一覧に戻る` in the page header, which **abandons the creation flow entirely** and navigates to `/interviews`. A user who clicked `📝 直接入力` by mistake has to restart the whole creation flow to switch to STT.

When a single page presents N input methods via a modal/selector, the N resulting form variants MUST all expose the same "go back to method selection" affordance. Asymmetric forms train users to distrust the back affordances they DO see ("I have to abandon the page to switch — better not pick yet"), which is the opposite of the modal's purpose.

**MANDATORY whenever a page renders multiple form variants behind a chooser (modal, tabs, segmented control, radio group, etc.):**

1. **All variants share a `← <return to selection>` affordance with identical placement, label, and `data-testid` shape.** Place it inside the form, not in the page header — the header back button has a different meaning (`← 一覧に戻る` = leave the page entirely).
2. **Reusable form components accept an optional `onBack?: () => void` prop.** The chooser page passes it (so the button renders and reopens the modal); other pages that reuse the form (e.g., `/interviews/[id]` edit page) omit it (no chooser → no back-to-chooser button). The form renders the button **only when `onBack` is provided** — keeps non-chooser call sites unchanged.
3. **The back button MUST have `type="button"`** to prevent accidental form submission. The default `<button>` inside a `<form>` is `type="submit"`.
4. **The back button MUST NOT trigger page navigation** (`router.push`, `router.back`, `<Link>`). It calls `onBack()` only — which reopens the modal in place, preserving any URL state and form drafts on other variants.
5. **Modal reopening MUST NOT reset the form draft** of the variant the user came from. If the user types into manual, clicks back-to-selection, picks STT, and clicks back-to-selection again, returning to manual should restore the typed text (use `useState` lifted to the page, not inside the form).

```tsx
// ✅ CORRECT: shared form accepts onBack, renders the button only when provided
interface InterviewFormProps {
  onBack?: () => void;
  // ... other props
}

export function InterviewForm({ onBack, ...props }: InterviewFormProps) {
  return (
    <form>
      {/* ... fields ... */}
      <div className={styles.actions}>
        {onBack && (
          <button
            type="button"                                          // ← MUST be type=button
            data-testid="backToMethodSelectButton"
            onClick={onBack}                                       // ← only call onBack, NO router/Link
            className={styles.backButton}
          >
            ← 入力方法を選び直す
          </button>
        )}
        <button type="submit" data-testid="submitInterview">記録する</button>
      </div>
    </form>
  );
}

// Page passes onBack to BOTH variants:
function NewInterviewPage() {
  const [method, setMethod] = useState<'manual' | 'stt' | null>(null);
  const reopenSelector = () => setMethod(null);                    // ← shared between both
  return (
    <>
      {method === null && <InterviewInputMethodModal onPick={setMethod} />}
      {method === 'manual' && <InterviewForm onBack={reopenSelector} />}
      {method === 'stt'    && <STTInterviewForm onBack={reopenSelector} />}
    </>
  );
}

// Edit page omits onBack — no chooser, no button:
function EditInterviewPage({ interview }) {
  return <InterviewForm initial={interview} />;                    // ← no onBack
}

// ❌ WRONG: only the STT form has the back button — asymmetry traps the user
{method === 'manual' && <InterviewForm />}                          {/* no back button */}
{method === 'stt'    && <STTInterviewForm onBack={reopenSelector} />}
```

**Regression test pattern**:
1. Render each form variant with no `onBack` prop → assert `queryByTestId('backToMethodSelectButton')` is `null`.
2. Render each form variant with `onBack={fn}` → assert the button exists, has `type="button"`, label matches the agreed label across variants, and click fires `fn` exactly once.
3. **Integration test the page flow**: render the page → pick variant A → click back → assert modal is open again → pick variant B → click back → assert modal is open again. Use form stubs that expose an `onBack` trigger button so the integration test doesn't need to render the full forms.
4. **Cross-variant label assertion** — read each variant's JSX and assert all `backToMethodSelectButton` instances render the same visible text (so renaming one doesn't silently desync them).

**Pre-commit grep audit when adding a new form variant to an existing chooser:**
```bash
# Every form variant under a chooser must reference the back affordance
rg -n 'backToMethodSelectButton' src/components/ src/app/
# Any onBack prop should be plumbed through to BOTH/ALL variants under the same chooser
rg -n 'onBack' src/app/interviews/new/  # all paths should reference it
```

---

# Part 52: Detail Page Back Links MUST Be Context-Aware — Don't Hardcode From a Foreign Key (MANDATORY — Ticket #1929)

> 🔴 **Ticket #1929:** `/interviews/[id]` detail page is reachable from two places: (a) the resident profile's 面談 tab (`/elderly/[id]?tab=interview`) and (b) the global interview list (`/interviews`). The redesign in #1925 set `backHref = '/elderly/${interview.elderly_person_id}?tab=interview'` — hardcoded from the interview row's foreign key. Users who arrived from `/interviews` and clicked `← 一覧に戻る` were taken to the resident profile, NOT back to the global list. The label "一覧に戻る" implied the latter; the URL did the former.

A detail page reachable from multiple list pages MUST preserve the user's navigation context. Hardcoding the back URL from the entity's foreign key works ONLY when there's a single canonical list — and even then, the next time someone adds a second list, the back link silently misbehaves for half the users.

**MANDATORY whenever a detail page (`/<resource>/[id]`) is linkable from more than one list / parent page:**

1. **Tag the entry point with a `?from=<source>` query parameter** on every list that links to the detail page. Choose a short, stable source name: `list`, `elderly`, `dashboard`, `search`. Add it to the `<Link href>` on the list row:
   ```tsx
   // /interviews list page
   <Link href={`/interviews/${row.id}?from=list`}>{row.title}</Link>
   // /elderly/[id] profile, 面談 tab
   <Link href={`/interviews/${row.id}?from=elderly&elderlyId=${elderlyId}`}>{row.title}</Link>
   ```
2. **Read `from` via `useSearchParams()` on the detail page and branch the `backHref`.** Do NOT use `router.back()` — it breaks on direct URL access, hard refresh, and external links (the back-stack entry doesn't exist). Always render an explicit `<Link>` whose href is computable from current state.
3. **Default to the "canonical owning entity" page when `from` is missing or unrecognized** — e.g., `/elderly/[id]?tab=interview` for an interview without a `from`. This preserves direct-URL-access behavior and bookmarks.
4. **Apply the SAME branching to post-action redirects** (after delete / save / cancel). If `from=list`, redirect to `/interviews`; otherwise to the owning entity. Otherwise the user deletes a row from `/interviews` and lands on a resident profile — same disorientation as the back link.
5. **The `from` value is untrusted user input** — whitelist it. Treat unknown values as "missing" and fall through to the default. Never echo it into an open redirect or interpolate it directly into an href without validation.

```tsx
// ✅ CORRECT: detail page reads from, branches backHref + post-action redirect
'use client';
import { useSearchParams, useRouter } from 'next/navigation';

const ALLOWED_FROM = ['list', 'elderly', 'dashboard'] as const;
type FromSource = typeof ALLOWED_FROM[number];

function resolveBackHref(from: string | null, interview: Interview): string {
  const safeFrom = (ALLOWED_FROM as readonly string[]).includes(from ?? '') ? (from as FromSource) : null;
  switch (safeFrom) {
    case 'list':      return '/interviews';
    case 'dashboard': return '/';
    case 'elderly':
    default:          return `/elderly/${interview.elderly_person_id}?tab=interview`;
  }
}

export default function InterviewDetailPage({ interview }: { interview: Interview }) {
  const searchParams = useSearchParams();
  const router = useRouter();
  const from = searchParams.get('from');
  const backHref = resolveBackHref(from, interview);

  const handleDelete = async () => {
    await fetch(`/api/interviews/${interview.id}`, { method: 'DELETE' });
    router.push(backHref);   // ← same destination as the back link
  };

  return (
    <>
      <Link href={backHref} data-testid="backToListLink">← 一覧に戻る</Link>
      {/* ... */}
    </>
  );
}

// ❌ WRONG: hardcoded back URL from the entity's foreign key — wrong for half the users
const backHref = `/elderly/${interview.elderly_person_id}?tab=interview`;   // global list users land on the wrong page
```

**Regression test pattern**:
1. Render the detail page with no `from` param → assert backHref equals the default (canonical owning entity).
2. Render with each allowed `from` value → assert backHref equals the expected target for each source.
3. Render with `from=<unknown-value>` → assert backHref falls back to the default (defense against whitelist bypass).
4. Simulate delete → assert `router.push` target equals the backHref (same branching, not a separate constant).
5. **Linker test** — for every list page that links to this detail page, assert each row's `href` contains the agreed `?from=...` value. Catches the "added a new list but forgot to tag it" regression.

**Pre-commit grep audit:**
```bash
# Every <Link href="/<resource>/${id}..."> from a list page should carry ?from=
rg -nE 'href=.*/(interviews|elderly|care-plans)/\$\{[^}]+\}(?!\?from=)' src/app/

# resolveBackHref / from= reads should be co-located in the detail page
rg -n 'useSearchParams|from=' src/app/interviews/\[id\]/page.tsx
```

**Generalization to deletion / save redirects:** the same "where did the user come from" question applies to any post-action navigation. The `from` query param is the single source of truth — read it once at the top of the component, derive `backHref`, and reuse `backHref` for the back link, the post-delete redirect, the post-save redirect, and any cancel handler. One value, four use sites; do not let them drift.

---

# Part 53: "＋ Add Item" Buttons MUST Create a Local Draft — Never POST Empty Content (MANDATORY — Ticket #1960)

> 🔴 **Ticket #1960:** Clicking `＋ ニーズを追加` on `/elderly/124/care-plans/12` immediately fired `POST /api/care-plans/12/needs` with empty `need_text`. The server returned `400 ニーズ内容は必須です`, an error toast appeared, and **no input block was added to the UI**. The user could neither fill in a new need nor recover — a single button click broke the whole creation flow. The author had wired the button straight to a network call, treating "add item" as "save item" with empty content.

When a user clicks "＋ Add" on a list of editable records, the expected mental model is:
1. A new empty input block appears immediately in the UI.
2. The user fills it in.
3. The user clicks 保存 → POST fires with the typed content.

A button that POSTs at step 1 violates this contract and produces a 400 every single time the server validates required fields.

**MANDATORY whenever you render a list of editable rows with an `＋ <Item> を追加` / `+ Add <Item>` button at the bottom:**

1. **The add button MUST be a synchronous local-state mutation. Zero network calls fire on click.**
2. **Use a temporary negative ID** (`Math.min(prevMinId - 1, -1)`) for the new draft so renders, key props, and DELETE/UPDATE handlers can disambiguate it from server rows. Negative IDs do not collide with any DB auto-increment.
3. **Track an `isNew: true` flag on each draft.** The save handler branches:
   - `isNew === true` → POST to create, on success: swap the temp ID for the server ID and flip `isNew` to `false`.
   - `isNew === false` → PUT to update.
   - Empty `content.trim()` and `isNew === true` → block locally with an error message, zero network calls.
4. **Removing an un-saved draft is local-only.** Don't fire `DELETE /api/.../-1` — the server doesn't know about negative IDs. Splice it out of state.
5. **Disable downstream "add child" affordances on un-saved drafts.** For Plan2Section, `+ 短期目標` on an `isNew: true` need fires a guard message ("ニーズを保存してから短期目標を追加してください") — otherwise the child POST hits `/needs/-1/...` and 404s.
6. **The success path of the save POST MUST replace the temp ID across all references** (sibling drafts that point to it as a parent, child draft `parent_id` fields). Do an in-place state merge, not a `setItems([...items, server])` append.

```tsx
// ✅ CORRECT: add creates a local draft, save promotes it to server
type NeedDraft = { id: number; need_text: string; isNew: boolean };

const [needs, setNeeds] = useState<NeedDraft[]>([]);

const addNeed = () => {
  setNeeds(prev => {
    const minId = prev.reduce((m, n) => Math.min(m, n.id), 0);
    return [...prev, { id: Math.min(minId - 1, -1), need_text: '', isNew: true }];
  });
};

const saveNeed = async (draft: NeedDraft) => {
  if (!draft.need_text.trim()) {
    setError('ニーズ内容は必須です');                                  // ← local guard, NO fetch
    return;
  }
  if (draft.isNew) {
    const res = await fetch(`/api/care-plans/${planId}/needs`, {
      method: 'POST',
      body: JSON.stringify({ need_text: draft.need_text }),
    });
    const { id: serverId } = await res.json();
    setNeeds(prev => prev.map(n =>
      n.id === draft.id ? { ...n, id: serverId, isNew: false } : n   // ← swap temp ID
    ));
  } else {
    await fetch(`/api/care-plans/${planId}/needs/${draft.id}`, {
      method: 'PUT',
      body: JSON.stringify({ need_text: draft.need_text }),
    });
  }
};

const removeNeed = (id: number) => {
  setNeeds(prev => prev.filter(n => n.id !== id));                   // ← local only, no DELETE
  // (No DELETE fetch for isNew drafts — server doesn't know they exist)
};

// ❌ WRONG: add button immediately POSTs empty body → 400 every time
const addNeed = async () => {
  const res = await fetch(`/api/care-plans/${planId}/needs`, { method: 'POST' });  // 400 ニーズ内容は必須です
  // No block added, user sees an error for a click they intended as "give me a blank input"
};
```

**Regression test pattern**:
1. Render the list; click `＋ <Item> を追加` → assert a new empty row is in the DOM, `fetchSpy` has zero calls.
2. Type into the new row → click 保存 → assert exactly one POST fired with the typed body, and the row's id changed from negative to the server id.
3. Click `＋ <Item> を追加` → leave it blank → click 保存 → assert the validation message appears AND fetchSpy was NOT called.
4. Click `＋ <Item> を追加` → click 削除 on the unsaved draft → assert it is removed from the DOM AND no DELETE was fired.
5. Click `＋ <Item> を追加` → click any "add child" affordance on the unsaved draft → assert the guard message appears AND no child POST was fired.

**Pre-commit grep audit:**
```bash
# Suspicious: "Add" buttons that contain a fetch call in their handler
rg -nE 'onClick=\{?\s*\(?\)?\s*=>\s*\{?\s*[^}]*fetch\(' src/ | rg -i '追加|add'
# Suspicious: handler named addX that returns a Promise (likely fires a POST on add)
rg -nE 'const\s+add\w+\s*=\s*async\s*\(' src/components/
```

---

# Part 54: Optional Dependent Rows MUST Be Lazy-Created — Never Permanently Disable a Button (MANDATORY — Tickets #1958, #1959)

> 🔴 **Ticket #1959:** `Plan2Section`'s `＋ 短期目標` button on `/elderly/124/care-plans/12` had `disabled={!need.goal}`. For any `need` whose `care_plan_goals` row (`goal_no=1`) didn't exist — every legacy plan created before Ticket #1957 — the button was **permanently disabled**. Short-term goals were unreachable through the UI, period.
> 🔴 **Ticket #1958:** The same `Plan2Section` `保存` handler wrapped its long-term-goal PUT in `if (need.goal)`. For the same legacy needs, the 長期目標 text and 期間 silently failed to save — the user saw `保存しました` but a reload showed empty fields.

When a parent row (`needs`) has an optional dependent row (`care_plan_goals` with `goal_no=1`) and the UI needs to mutate the dependent row, the existence of that dependent row is a **server-side data accident**, not a feature of the UX. The UI MUST tolerate both states.

**MANDATORY whenever a UI control mutates a dependent row that may or may not exist:**

1. **NEVER gate the affordance on the dependent row's existence.** No `disabled={!need.goal}`, no `if (need.goal) { ... }` wrapping the save logic, no "this need has no goal yet" empty-state that swallows the user's typed text.
2. **Implement a single `ensureXForY(parentId)` lazy helper** that POSTs the dependent row if missing, then returns the (existing or new) child ID. The helper stitches the new row into local state so subsequent renders see it.
3. **All UI handlers that touch the dependent row MUST call `ensureXForY` first.** The save handler, the "add grand-child" handler, the inline edit handler — every entry point.
4. **Errors from `ensureXForY` surface to the user via the existing error banner**, and downstream POSTs MUST NOT fire. The handler short-circuits.
5. **The lazy POST seeds the new row with the user's current draft values** when they exist (e.g., the typed long-term goal text and selected period) — so the save and the lazy-create become a single semantic operation.

```tsx
// ✅ CORRECT: lazy-create the optional dependent row on demand
async function ensureGoalForNeed(needId: number, draft: NeedDraft): Promise<Goal> {
  const existing = needs.find(n => n.id === needId)?.goal;
  if (existing) return existing;
  const res = await fetch(`/api/care-plans/${planId}/needs/${needId}/goals`, {
    method: 'POST',
    body: JSON.stringify({
      goal_no: 1,
      long_term_text: draft.long_term_text ?? null,         // ← seed with user input
      period: draft.period ?? null,
    }),
  });
  if (!res.ok) throw new Error('長期目標行の作成に失敗しました');
  const goal: Goal = await res.json();
  setNeeds(prev => prev.map(n => n.id === needId ? { ...n, goal } : n));   // ← stitch into state
  return goal;
}

const addShortTermGoal = async (needId: number) => {
  try {
    const goal = await ensureGoalForNeed(needId, draftForNeed(needId));    // ← lazy ensure first
    await fetch(`/api/care-plans/${planId}/goals/${goal.id}/services`, {   // ← then create service
      method: 'POST',
      body: JSON.stringify({}),
    });
  } catch (e) {
    setPlan2Error((e as Error).message);                                   // ← banner, no service POST
  }
};

const saveNeed = async (draft: NeedDraft) => {
  try {
    const goal = await ensureGoalForNeed(draft.id, draft);                 // ← also ensures on save
    await fetch(`/api/care-plans/${planId}/goals/${goal.id}`, {
      method: 'PUT',
      body: JSON.stringify({ long_term_text: draft.long_term_text, period: draft.period }),
    });
  } catch (e) {
    setPlan2Error((e as Error).message);
  }
};

// ❌ WRONG: button permanently disabled on legacy data
<button disabled={!need.goal} onClick={() => addShortTermGoal(need.id)}>＋ 短期目標</button>

// ❌ WRONG: save guard silently swallows typed text on legacy data
const saveNeed = async (draft) => {
  if (draft.goal) {                                                        // ← legacy needs fall through
    await fetch(`/api/.../goals/${draft.goal.id}`, { method: 'PUT', ... });
  }
  // 保存しました shown anyway → user thinks save succeeded → reload reveals lost data
};
```

**Regression test pattern**:
1. Render with a need that has NO goal → assert `＋ 短期目標` button is NOT `disabled`.
2. Click `＋ 短期目標` on a goal-less need → assert exactly two POSTs fire in order: first to `/goals`, then to `/services`.
3. Click `＋ 短期目標` on a need that already has a goal → assert exactly one POST (to `/services`), no duplicate goal-create.
4. Mock the `/goals` POST to return 500 → assert the error banner appears AND the `/services` POST did NOT fire.
5. Save a long-term-goal text on a goal-less need → assert the lazy `/goals` POST fires with the typed text in the body, followed by a `/goals/{id}` PUT (or that the lazy POST already carries the text and no follow-up PUT is needed).
6. Reload the page → assert the saved long-term-goal text and period are loaded back into the fields (end-to-end persistence, the real failure mode of Ticket #1958).

**Pre-commit grep audit:**
```bash
# Buttons disabled based on a server-side optional FK row
rg -nE 'disabled=\{!?\w+\.(goal|plan|profile|address|settings)\b' src/components/
# Save handlers that wrap the WHOLE save body in if (need.goal) / if (parent.child)
rg -nE 'if\s*\(\s*\w+\.(goal|plan|profile|address)\s*\)\s*\{' src/components/
```

---

# Part 55: Dropdown Options AND Any List of User Records MUST Have Distinguishable Labels — Disambiguate Duplicates (MANDATORY — Tickets #1953, #1969, #1980)

> 🔴 **Ticket #1953:** On `/elderly/124` → ケアプラン tab, the `編集対象のケアプラン` `<select>` rendered both drafts created on `2026-05-24` with the **identical** option text `2026-05-24 / 下書き`. With two indistinguishable options the user could not tell which plan they were about to edit. Clicking the wrong row meant editing — and potentially overwriting — the wrong plan.
>
> 🔴 **Ticket #1969 (recurrence on a `<ul>` instead of a `<select>`):** Same elderly detail page, **履歴バージョン** list inside the same ケアプラン tab. Every `<li>` rendered `YYYY-MM-DD - 居宅サービス計画書 第1表`; when multiple versions shared a date, all the `詳細` buttons looked identical and users couldn't tell which version each one pointed to. The original #1953 fix wasn't applied here because the developer treated "dropdown option labels" as a `<select>`-only rule. **It is not.** Any rendered list of user-created records whose label is derived from non-unique fields (date, status, name) has this problem — `<select>`, `<ul>`, `<table>` rows, autocomplete result lists, sidebar entries, radio groups, all of them.
>
> 🔴 **Ticket #1980 (recurrence inside a modal record picker):** Same elderly detail page, but now the offender is the **面談記録を選択** modal opened from `ケアプラン tab → + 新しいバージョンを作成 → 面談記録から自動生成`. Every interview-record `<button>` rendered only `interview_date` (e.g. `2026-05-23`). When 3 interviews existed on `2026-05-23` and 4 on `2026-05-22`, every entry for each date looked identical and the user had no way to pick the right interview. The previous fixes (#1953, #1969) covered version-history `<select>`/`<ul>` but missed modal pickers — proving once more that **the container is irrelevant**: any visible label derived from non-unique fields needs disambiguation, including modals, dialogs, autocomplete dropdowns, and "select source" pickers opened from a flow. The #1980 fix went beyond numeric `(1)/(2)` suffixes: because each interview record carried richer distinguishing data (`created_at` timestamp, `input_type=録音/手入力`, `summary`/`content` excerpt), the row now renders a two-line layout `YYYY-MM-DD HH:MM · 録音` + a 60-char summary/content excerpt — far more informative than a bare numeric suffix.

When **any** list (`<select>`, `<ul>`, `<table>`, autocomplete dropdown, radio group, sidebar) shows user-created records and the natural label is derived from non-unique fields (date, status, name), duplicate labels MUST be disambiguated. Falling back to "the second one is below the first one" is not a UX — users do not count rows. The container element (`<select>` vs `<ul>` vs `<table>`) is irrelevant to the rule — only the *labels rendered to the user* matter.

**MANDATORY for every `<select>` whose option labels are derived from record fields:**

1. **Detect duplicates per (label group key).** Group by the *visible* label key (date + status, name + role, etc.) — NOT by `id`.
2. **Only suffix duplicates.** Singleton groups keep the natural label — adding `(1)` to every label is noise. Multi-member groups sort the conflicting rows by `created_at` (then `id` as tiebreaker) and append ` (1)`, ` (2)`, … in that order.
3. **The suffix is stable across renders.** A render-order-dependent suffix (e.g., based on JS object iteration) will flip `(1)` ↔ `(2)` when a new draft is created, confusing users. Always sort by an immutable field.
4. **The disambiguator is the *last* part of the label**, after any leading marker like `★ ` (current selection). Marker → natural label → ` (N)`.
5. **Extract the labeller as a pure helper and unit-test it.** `buildOptionLabels(records: T[]): Map<id, string>` — takes the records, returns the rendered label for each id. The component renders via `optionLabels.get(record.id) ?? fallback`.

```tsx
// ✅ CORRECT: pure helper, only duplicates get suffixed, stable sort
export function buildCarePlanOptionLabels(
  plans: CarePlan[],
): Map<number, string> {
  const groups = new Map<string, CarePlan[]>();
  for (const p of plans) {
    const key = `${p.plan_creation_date ?? ''}|${p.status}`;
    (groups.get(key) ?? groups.set(key, []).get(key)!).push(p);
  }
  const labels = new Map<number, string>();
  for (const group of groups.values()) {
    const sorted = [...group].sort((a, b) => {
      const ac = a.created_at ?? '';
      const bc = b.created_at ?? '';
      if (ac !== bc) return ac.localeCompare(bc);
      return a.id - b.id;                                          // ← stable tiebreaker
    });
    sorted.forEach((p, i) => {
      const base = `${p.plan_creation_date ?? '日付未設定'} / ${statusLabel(p.status)}`;
      labels.set(p.id, sorted.length > 1 ? `${base} (${i + 1})` : base);
    });
  }
  return labels;
}

// In the component:
const optionLabels = buildCarePlanOptionLabels(plans);
return (
  <select id="carePlanSelector" value={selectedId} onChange={...}>
    {plans.map(p => (
      <option key={p.id} value={p.id}>
        {p.id === currentId ? '★ ' : ''}{optionLabels.get(p.id)}
      </option>
    ))}
  </select>
);

// ❌ WRONG: label derived per-row, no duplicate detection
{plans.map(p => (
  <option key={p.id} value={p.id}>
    {p.plan_creation_date} / {p.status === 'draft' ? '下書き' : '確定'}
  </option>
))}
```

**Regression test pattern (test the pure helper):**
1. Singleton group → unsuffixed label.
2. Unique-key pair → both unsuffixed.
3. Duplicate pair → `(1)` and `(2)` assigned by `created_at` ascending.
4. Triplicate → `(1)`, `(2)`, `(3)`.
5. Same date but DIFFERENT status → NOT disambiguated (different label groups).
6. `created_at` ties → `id` ascending as tiebreaker.
7. `null plan_creation_date` rows → grouped together (key is the empty string).
8. DOM-level render test: two same-date drafts produce two distinct visible `<option>` text contents.
9. The `★ ` current-selection marker coexists with the disambiguator (marker is prepended, suffix preserved).

**Generalization (reinforced by #1969):** the same disambiguation pattern applies to *any* duplicate-prone label — autocomplete suggestion lists, sidebar nav, breadcrumbs of cloned entities, "select recipient" pickers, `<ul>`/`<li>` history lists, `<table>` rows whose only visible identifier is a date column. If two rows can render with byte-identical visible text, the user cannot reliably choose between them. When you add a new list-of-records UI, run this check before merging:

```sh
# Find every map(...) that builds list items from records and emits a label string
rg -nE '\.map\(\s*\(?\w+\)?\s*=>\s*\(?<(li|option|tr|a|div)\b' src/
```

For each hit, ask: "if two records had the same date/status/name, would the rendered labels be byte-identical?" If yes, route the labels through a `buildXxxLabels(records): Map<id, string>` helper of the same shape as `buildCarePlanOptionLabels` (group → sort by `created_at` then `id` → suffix duplicates with `(N)`) and pull labels via `labels.get(record.id)`. Don't re-implement the algorithm per call site — extract a generic `disambiguateLabels(records, getKey, getCreatedAt, getId)` helper if a project has 3+ of these.

**Prefer meaningful fields over numeric `(N)` suffixes when richer data is available (added in #1980).** A `(1) / (2)` suffix tells the user *which* row was created first but tells them nothing about *what's in the row*. When the record has richer distinguishing data already loaded from the API — `created_at` precise to the second, an `input_type` enum, a `summary`/`content`/`title` excerpt — render that instead of (or in addition to) a numeric counter. Order of preference:

1. **Precise timestamp** — for date-grouped records, append `HH:MM` (extracted from `created_at`) to the date. Two records on the same calendar day almost always differ by minutes.
2. **Categorical marker** — input method (`録音`/`手入力`), source (`API`/`Manual`), kind (`新規`/`変更`). One word, immediately decoded by the user.
3. **Content excerpt** — `summary ?? content`, whitespace-normalised (`replace(/\s+/g, ' ').trim()`), truncated to ~60 chars with an ellipsis. The 60-char cap keeps the row from wrapping unpredictably on mobile.
4. **Numeric `(N)` suffix** — last resort, when the record exposes nothing else distinguishing.

Two-line layout is the standard for modal pickers: `{date} {time} · {marker}` on line 1, `{excerpt}` on line 2. Extract pure helpers (`formatInterviewTime(createdAt: string | null): string`, `interviewSelectorExcerpt(record): string`) so the formatting is unit-testable independently of the modal. Helpers MUST tolerate missing data gracefully — `null created_at` → `''`, missing `summary` → fall back to `content`, missing both → empty excerpt (don't crash, don't render the literal string `"null"`).

**Test-hook `data-testid` per disambiguator field (added in #1980).** When the row renders multiple disambiguating fields, give each its own `data-testid` (`interviewSelectButtonMeta-{id}`, `interviewSelectButtonExcerpt-{id}`) so regression tests can assert specifically that "three records on the same date produce three different meta strings AND three different excerpts" — a single test-id concatenating everything makes the assertion vague and hides regressions when one field works but another reverts.

---

# Part 56: Tab / Sub-Tab Clicks MUST NOT Auto-Scroll the Tab Bar Off-Screen (MANDATORY — Ticket #1951)

> 🔴 **Ticket #1951:** On `/elderly/[id]`, clicking any tab (基本情報 / 面談記録 / アセスメント / ケアプラン / サービス担当者会議) triggered `tabBarRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' })`. The `AppShell` header was `position: sticky; z-index: 10`. `scrollIntoView({ block: 'start' })` aligned the tab bar to viewport top — **directly behind the sticky header** — so its `getBoundingClientRect().top` ended up at ≈ `-0.2px`. The tab bar was hidden under the header on every click; users couldn't switch to another tab without manually scrolling.

**MANDATORY whenever you add scroll-behavior on a tab/sub-tab click:**

1. **Do NOT call `scrollIntoView()` on the tab bar itself.** The user just clicked a tab — the tab bar is, by definition, already in their viewport. The only legitimate scroll target on tab click is the **content panel below the tabs**, and even that should be conditional (scroll only when the panel content overflows the viewport).
2. **`scrollIntoView({ block: 'start' })` is incompatible with `position: sticky` headers.** Any element scrolled to viewport top lands behind a sticky header that occupies the same top region. If you genuinely need to scroll, use `block: 'center'` or compute an offset from the sticky header's height.
3. **Do NOT auto-scroll on initial mount.** Even with no sticky header, scrolling on first paint is jarring — it disorients users who landed mid-page from a deep link with a fragment.
4. **If you must scroll on tab click, scroll the PANEL, not the tab bar.** And use `scrollTo({ top: 0 })` on the panel's own scroll container, not page-level scroll.
5. **Audit every `useRef` + `scrollIntoView` pair after a redesign.** Refs left behind from a previous layout are the most common source of "tab disappears" regressions.

```tsx
// ✅ CORRECT: no scroll on tab click — tab bar stays visible
function ElderlyTabs({ tabs }: { tabs: Tab[] }) {
  const [active, setActive] = useState(0);
  const switchTab = (i: number) => setActive(i);              // ← no scrollIntoView
  return (
    <>
      <nav role="tablist">{tabs.map((t, i) => (
        <button role="tab" aria-selected={active === i} onClick={() => switchTab(i)}>{t.label}</button>
      ))}</nav>
      <section role="tabpanel">{tabs[active].content}</section>
    </>
  );
}

// ❌ WRONG: scrollIntoView hides the tab bar behind the sticky AppShell header
const switchTab = (i: number) => {
  setActive(i);
  tabBarRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' });  // ← lands at top=-0.2px
};
```

**Regression test pattern (jsdom + scrollIntoView spy):**
1. Replace `Element.prototype.scrollIntoView` with `vi.fn()` BEFORE rendering.
2. Render the tabs component → assert spy NOT called on initial mount.
3. Click three different tabs in sequence → assert spy NOT called.
4. Assert `aria-selected` and `hidden` attributes toggle correctly after each click — UX behavior is intact, only the auto-scroll is gone.

**Pre-commit grep audit:**
```bash
# Every scrollIntoView call near a tab handler is suspect
rg -nE 'scrollIntoView\s*\(' src/components/ -A1 -B5 | rg -i 'tab|switch|onClick'
# Refs paired with tab containers should not exist
rg -nE 'useRef.*null.*tab|tabBarRef|tablistRef' src/components/
```

---

# Part 57: Shared CSS Action-Button Classes MUST Be Sized at Their Usage Site (MANDATORY — Ticket #1950)

> 🔴 **Ticket #1950:** On `/facilities` desktop (1280×720), the `+ お気に入り追加` button rendered **972px wide** (76% of the viewport), stretching to fill the entire flex row next to the `一緒に働く施設` heading. The shared `.primaryAction` class declared `flex: 1 1 160px`, originally for a legacy `.filterActions` row where buttons SHOULD grow to fill horizontal space. Reusing the same class inside a `justify-content: space-between` `.pageHeader` made the button grow until it consumed all leftover space.

When a shared utility class (`.primaryAction`, `.actionButton`, `.btn`) carries layout sizing (`flex`, `width`, `min-width`), every usage inherits those sizing rules — even when the usage context wants the opposite behavior. Sizing belongs to the **parent row's scope**, not to the button class.

**MANDATORY whenever a CSS class is reused across multiple parent containers:**

1. **Sizing properties (`flex`, `width`, `min-width`, `max-width`, `align-self`) MUST live on a parent-scoped selector**, not on the shared class:
   - ✅ `.pageHeader .primaryAction { flex: 0 0 auto; width: auto; }`
   - ✅ `.filterActions .primaryAction { flex: 1 1 160px; }`
   - ❌ `.primaryAction { flex: 1 1 160px; }`   (every consumer is now sized the same way)
2. **Shared button classes carry color, padding, typography, hover/disabled state ONLY.** No `flex`, no `width`. The "what color and font" lives in the class; the "how wide in this row" lives at the use site.
3. **Mobile overrides survive parent scoping.** A `@media (max-width: 768px) .pageHeader .primaryAction { width: 100% }` rule still works — same specificity, source-order wins on equal specificity. Verify the cascade order: desktop overrides go FIRST in the file so mobile media query (declared later) wins on small viewports.
4. **`white-space: nowrap` on action buttons** prevents label wrap on narrow flex children. Add it at the parent-scoped override.
5. **Audit shared classes after every new reuse site.** When you copy `.primaryAction` into a new `<header>`/`<section>`, immediately ask "does this parent want the same sizing as the original?" If no, add a parent-scoped override in the same change.

```css
/* ✅ CORRECT: shared class carries visuals; parent scopes size */
.primaryAction {
  background: var(--clr-primary);
  color: white;
  padding: 0 16px;
  border-radius: 4px;
  font-weight: 600;
}
.filterActions .primaryAction {
  flex: 1 1 160px;                       /* legacy filter-row buttons grow to fill */
}
.pageHeader .primaryAction {
  flex: 0 0 auto;                        /* header buttons size to content */
  width: auto;
  white-space: nowrap;
}
@media (max-width: 768px) {
  .pageHeader .primaryAction {
    width: 100%;                         /* mobile stack — full width */
  }
}

/* ❌ WRONG: shared class carries layout sizing → every consumer stretches */
.primaryAction {
  flex: 1 1 160px;                       /* fine for filter row, disastrous for page header */
}
```

**Regression test pattern (CSS source assertion):**
1. `fs.readFileSync` the CSS module → assert the parent-scoped override exists with `flex: 0 0 auto`, `width: auto`, and `white-space: nowrap`.
2. Assert the mobile media query `@media (max-width: 768px)` still has its `width: 100%` override for the same selector.
3. Assert source order: desktop override appears BEFORE the mobile media query so the cascade resolves correctly on narrow viewports.
4. DOM-level assert: the button has the shared class token AND is a descendant of the expected parent container.

**Pre-commit grep audit:**
```bash
# Sizing properties on bare shared classes are suspect
rg -nE '^\s*\.(primaryAction|actionButton|btn|button)\s*\{[^}]*\b(flex|width|min-width|max-width):' src/**/*.module.css
# A shared class declared with flex-grow at the top level is a code smell
rg -nE '\.(primaryAction|actionButton)\s*\{[^}]*flex:\s*1' src/**/*.module.css
```

---

# Part 58: Form Validation Pseudo-Classes (`:valid` / `:invalid`) MUST NOT Fire Before User Interaction (MANDATORY — Tickets #1940, #1941)

> 🔴 **Ticket #1940:** On `/interviews/new` direct-input form, the `担当者` `<select>` rendered with a **green validation border on initial page load** — because it was pre-selected with the logged-in user's value, the `:valid` pseudo-class matched immediately. The pre-filled `面談日` `<input type="date">` did NOT show the same green border (different UA default styling for date inputs), creating a confusing asymmetry: half the pre-filled fields looked "validated", half looked neutral.
> 🔴 **Ticket #1941:** On the same form, leaving `利用者` blank and submitting triggered native browser validation — which auto-focused the empty required `<select>`. The `:focus` CSS rule applied the brand green border, making the **invalid field that the browser was actively reporting as invalid** appear in the **success color**.

The browser's `:valid` and `:invalid` pseudo-classes match from the moment the form mounts, irrespective of whether the user has interacted with the field. Styling them with success-green or error-red colors paints the UI with validation feedback before the user has done anything wrong — or right.

**MANDATORY for every form input that declares `required` (or any other native validity constraint):**

1. **Neutralize `:valid` and `:invalid` on the base `.input` class.** Pin the border to the neutral token, clear any box-shadow. The user has not interacted yet; do not award validation feedback.
2. **`:focus:invalid` MUST override `:focus`.** When the browser auto-focuses an invalid required field after a failed submit, the focus ring MUST be neutral (or red), not the brand-success green. CSS specificity: `:focus:invalid` (0,2,0) wins source-order ties against `:focus` (0,1,0).
3. **Cascade order matters.** Declare `.input` → `.input:invalid, .input:valid` neutral reset → `.input:hover` → `.input:focus` → `.input:focus:invalid`. The final-state focus-with-invalid rule should be the last declaration so it wins on equal specificity.
4. **Validation feedback belongs to explicit user state**, not native pseudo-classes. Track `touched` / `dirty` / `submitAttempted` in component state and add `aria-invalid="true"` + an error class only after one of those flips true (see Part 8 ARIA).
5. **Same rule applies to `<select>`, `<input>`, `<textarea>`.** A `<select>` with a `required` attribute matches `:valid` the instant a non-empty option is the default — pre-filled selects are the most common offender.

```css
/* ✅ CORRECT: pseudo-classes neutralised, focus-invalid handled */
.input {
  border: 1px solid var(--clr-border);
  /* …padding, font, etc… */
}
.input:invalid,
.input:valid {
  border-color: var(--clr-border);    /* ← neutral, even when pre-filled or required-empty */
  box-shadow: none;
}
.input:hover {
  border-color: var(--clr-border-hover);
}
.input:focus {
  border-color: var(--clr-primary);   /* ← green focus ring on user interaction */
  box-shadow: 0 0 0 2px var(--clr-focus-glow);
}
.input:focus:invalid {
  border-color: var(--clr-border);    /* ← but NOT green when the field is invalid */
  box-shadow: none;
}

/* ❌ WRONG: pre-filled valid <select> renders with green border on mount */
.input:focus {
  border-color: var(--clr-primary);
  /* no :focus:invalid override → invalid focused field looks "valid" */
}
.input { border: 1px solid var(--clr-border); }
/* missing the :valid / :invalid neutralisation → pre-filled selects already green */
```

**Regression test pattern (CSS source assertion + DOM-level):**
1. `fs.readFileSync` the CSS module → assert:
   - `.input:invalid, .input:valid` selector exists with `border-color: var(--clr-border)` and `box-shadow: none`.
   - `.input:focus:invalid` selector exists with the same neutralisation.
   - Source order: `.input` → `:invalid,:valid` reset → `:hover` → `:focus` → `:focus:invalid`.
2. DOM-level: render the form → assert the pre-filled `<select>` and the empty required `<select>` share the **same className string** and that NO `touched` / `dirty` / `error` marker class is on either field on initial render.
3. Submit empty form → assert the auto-focused invalid field still does NOT carry a "success" indicator class, and that `aria-invalid="true"` is set on the field once a validation attempt has happened (consistent with Part 8).

**Pre-commit grep audit:**
```bash
# Inputs with :focus styling but no :focus:invalid override
for f in $(rg -lE '\.input:focus\s*\{' src/**/*.module.css); do
  grep -q ':focus:invalid' "$f" || echo "⚠️  $f has :focus but no :focus:invalid"
done
# Modules that style :valid / :invalid as success/error without the neutralising reset
rg -nE ':(valid|invalid)\s*\{[^}]*var\(--clr-(primary|error)' src/**/*.module.css
```

---

# Part 59: All User-Facing Text MUST Be in the Project's Target Language (MANDATORY — Ticket #1948)

> 🔴 **Ticket #1948:** `/facilities` shipped with the page `<h1>` rendering as `함께 일하는 시설` (Korean: "Facilities working together"), the main action button as `+ 즐겨찾기 추가` (Korean: "+ Add to favorites"), and the search modal title `즐겨찾기 추가` / heading `즐겨찾기 시설 추가` — all in **Korean** inside an otherwise **Japanese** UI. The `Noto_Sans_JP` font was correctly loaded but doesn't carry full Hangul glyphs, so the button label displayed as **tofu boxes** in the viewport. The rest of the modal UI (`+ お気に入り追加`, `★ 登録済み`, filter dropdowns) was correct Japanese, so the regression was clearly localised to a few hand-typed strings inherited from a sibling project.

When you copy a component or page from a sibling project (or a previous customer's repo), every hardcoded string is a potential language-mismatch. The compiler doesn't catch it. Type checks don't catch it. The bug ships and renders as garbage characters because the loaded font doesn't carry the wrong language's glyphs.

**MANDATORY whenever you author or modify user-facing text in this project:**

1. **All text rendered to users MUST be in the project's target language.** For this project: **Japanese**. No Korean (한글), no English-only labels in places where Japanese is expected, no untranslated stub text from a sibling project.
2. **When porting components from another repo, sweep ALL string literals.** `<h1>`, `<button>` children, `aria-label`, `placeholder`, `title`, `alt`, modal headings, empty-state messages, toast text, validation errors. Anything inside JSX text nodes or string-valued JSX attributes.
3. **Comments matter too.** Keep code comments in the team's working language (Japanese or English), but when a comment is going to drive copy-paste of nearby string literals into a feature, the comment must NOT contain text in the wrong language.
4. **`aria-label` and visible label MUST match in language.** Screen-reader users hearing Korean inside a Japanese UI is just as confusing as the visual bug.
5. **The fix for "garbled boxes / tofu" is almost always the source string, NOT the font.** Loading a multi-language font like `Noto Sans CJK` masks the underlying language bug — fix the text first.

```tsx
// ✅ CORRECT: Japanese strings throughout, aria-label matches visible label
<h1>{`一緒に働く施設`}</h1>
<button
  data-testid="addFavoriteButton"
  aria-label="お気に入り追加"
>
  + お気に入り追加
</button>

// ❌ WRONG: Korean strings inherited from a sibling project
<h1>{`함께 일하는 시설`}</h1>                     {/* Korean: "Facilities working together" */}
<button aria-label="즐겨찾기 추가">+ 즐겨찾기 추가</button>  {/* Korean — renders as tofu */}
```

**Regression test pattern:**
- For every page rendered, assert the visible h1/main-button text matches the expected Japanese string literally. The test's assertion text MUST be the target-language string; do not weaken it to `expect(text.length).toBeGreaterThan(0)`.
- For modal/popup components, assert the heading + primary action label in Japanese.

**Pre-commit grep audit (sweep before merging any port from a sibling project):**
```bash
# Hangul Unicode block (한글) in source files
rg -nE '[가-힯]' src/ app/ --type tsx --type ts --type css
# Stray Korean particles / common words
rg -nE '추가|즐겨찾기|시설|함께|일하는|관리' src/ app/
# Visible label vs aria-label mismatch — find every aria-label and eyeball the adjacent text
rg -nE 'aria-label=' src/ -A1 -B1
```

---

# Part 60: Profile-Field Updates MUST Sync Every Denormalized Copy in Other Tables (MANDATORY — Ticket #1947)

> 🔴 **Ticket #1947:** `PUT /api/user/profile` updated `users.last_name` / `users.first_name` etc., but **NOT** the corresponding `care_managers` self-row (where `user_id = added_by_user_id`). The 担当ケアマネジャー dropdown on the 面談記録 form continued to show the old name long after the user had renamed themselves on `/mypage`. The dropdown's label came from the `care_managers` table, not from `users`, and nobody synced the two.

Whenever the user-facing display of a name (or any profile field) reads from a denormalized column in a non-`users` table, every update to that field MUST cascade into the denormalized copy in the SAME database transaction / route handler. There is no "stale row will catch up next nightly job" pattern — users see the stale row immediately and report it as a bug.

**MANDATORY whenever `users.*` columns are also stored in another table:**

1. **Identify every table that denormalizes the column.** For names: `care_managers` (self-records keyed by `user_id = added_by_user_id`), `comments.author_name`, `notifications.actor_name`, audit-log snapshots. Audit by `git grep` for the column name across `src/lib/repositories/`.
2. **Add a `sync<Resource><Field>(userId, newValues)` repository function** for each denormalized table. The function executes a single UPDATE keyed on `user_id` and is a no-op when the row doesn't exist.
3. **The `PUT /api/user/profile` route MUST call every sync function after updating `users`.** Sequential awaits in a single handler — do not background them with `setImmediate` / fire-and-forget. The user's next GET must see the synced data.
4. **Audit-log / historical snapshots are EXEMPT from sync.** A 2024-01-05 comment author column should retain "the name at the time the comment was posted." Only sync live denormalized columns where the UI expects "current name".
5. **Add an integration test** that PUTs `/api/user/profile`, then GETs the consuming endpoint (e.g. `/api/care-managers`) and asserts the new name is reflected. Without this test, the sync silently breaks the next time a developer adds a denormalized column.

```ts
// ✅ CORRECT: care_managers self-record sync helper
// src/lib/repositories/careManagerRepo.ts
export async function syncSelfCareManagerName(
  userId: number,
  values: { last_name: string; first_name: string;
            last_name_kana: string | null; first_name_kana: string | null; },
): Promise<void> {
  await execute(
    `UPDATE care_managers
        SET name = ?, last_name = ?, first_name = ?,
            last_name_kana = ?, first_name_kana = ?
      WHERE user_id = ? AND user_id = added_by_user_id`,
    [`${values.last_name} ${values.first_name}`,
     values.last_name, values.first_name,
     values.last_name_kana, values.first_name_kana,
     userId],
  );
  // No-op when no self-record exists — that's fine
}

// src/app/api/user/profile/route.ts
export async function PUT(req: Request) {
  const userId = await requireAuth(req);
  const body = await req.json();
  await usersRepo.updateProfile(userId, body);
  await syncSelfCareManagerName(userId, body);   // ← sync IMMEDIATELY after users update
  return NextResponse.json({ ok: true });
}

// ❌ WRONG: only users is updated → care_managers stays stale
export async function PUT(req: Request) {
  await usersRepo.updateProfile(userId, body);
  return NextResponse.json({ ok: true });        // ← dropdown shows old name forever
}
```

**Regression test pattern**:
1. SQL-shape test on `syncSelfCareManagerName`: assert the generated UPDATE statement contains the right column list and the `user_id = added_by_user_id` guard.
2. Verify null-kana is passed through (some users have no kana).
3. Verify the sync is a no-op when no self-row exists (does NOT throw).
4. Route-level test: spy on `usersRepo.updateProfile` AND on `syncSelfCareManagerName` → PUT profile → assert both were called, in that order, with the same name fields.
5. End-to-end: PUT profile, GET `/api/care-managers`, assert the self-record name reflects the new value.

**Pre-commit grep audit:**
```bash
# Every table that stores a column with the same name as a users column is a sync candidate
rg -nE 'last_name|first_name|name VARCHAR' src/lib/repositories/ --type sql
# Confirm /api/user/profile calls every sync helper
rg -n 'sync\w+' src/app/api/user/profile/route.ts
```

---

# Part 61: API Response Unwrapping MUST Match the Server's Actual Wrap Shape (MANDATORY — Ticket #1944)

> 🔴 **Ticket #1944:** `GET /api/facilities/{id}` returns `{ item: { name, ... } }`. The 施設情報 modal on `/mypage` unwrapped the response with `json?.facility ?? json`, so it stored the entire `{ item: {...} }` envelope into state and `.name` was `undefined`. The modal opened with the `施設名` label but no value beside it. The same pattern existed in `CareManagerSection.tsx` — same bug, same source file pair, different consumer.

Server response shapes are a **contract** between routes and consumers. When a route wraps its payload as `{ item: {...} }` (or `{ data: {...} }`, `{ facility: {...} }`, etc.), every consumer MUST unwrap with the exact key the server uses. Defensive `??` fallbacks (`json?.facility ?? json`) **silently mask wrap mismatches** by storing the envelope itself into state — every downstream access of `.name` / `.id` resolves to `undefined`.

**MANDATORY whenever you read from a JSON API:**

1. **Use the canonical unwrap pattern the existing detail page uses.** Before unwrapping in a new caller, grep for an existing caller of the same route (`rg -n '/api/facilities/'` etc.) and copy the exact `json?.<key> ?? json` chain. Drift is the source of the bug.
2. **If you must write a defensive chain, the FIRST key MUST be the one the server actually returns.** `json?.item ?? json?.facility ?? json` — put `item` first because that's what the route returns. The chain only kicks in for legacy routes returning the bare object.
3. **Type the response shape at the fetch site.** `const json: { item: Facility } = await res.json();` forces the unwrap to match the declared shape. TypeScript flags `json?.facility` as a typo.
4. **Verify with one curl during dev.** A 30-second `curl http://localhost:3000/api/facilities/1 | jq` prevents an hour of "why is the modal blank?" debugging.
5. **Apply the fix to ALL callers, not just the reporting one.** When you fix the unwrap in `UserInfoCard.tsx`, grep for the same pattern in sibling components (`CareManagerSection.tsx`) and fix them too. Per Part 50, "same UI pattern in multiple components MUST be updated together".

```ts
// ✅ CORRECT: unwrap matches server shape exactly
const res = await fetch(`/api/facilities/${id}`);
const json: { item: Facility } = await res.json();
const facility = json?.item ?? null;                            // ← server returns { item: {...} }
setFacility(facility);

// ✅ ALSO CORRECT: defensive chain — server's actual key first
const facility = json?.item ?? json?.facility ?? json ?? null;

// ❌ WRONG: defensive chain with the WRONG first key — stores envelope into state
const facility = json?.facility ?? json;
// json was { item: {...} } → facility now IS { item: {...} } → facility.name === undefined
```

**Regression test pattern:**
1. Mock `fetch` to return `{ item: { id: 1, name: 'ケアプラン栞' } }` (the REAL server shape).
2. Render the component, click the trigger that opens the modal/section.
3. Assert the rendered `data-testid={...Name}` element has `textContent === 'ケアプラン栞'`.
4. Add an explicit regression test name `'renders 施設名 from wrapped { item } API response (Ticket #1944 regression)'` so the future maintainer sees the bug history.

**Pre-commit grep audit:**
```bash
# Find every fetch().then(r=>r.json()) and confirm the unwrap matches the route's actual shape
rg -nE 'await\s+res\.json\(\)' src/
# Defensive chains that put fallback keys ahead of the real key are suspect
rg -nE 'json\?\.\w+\s*\?\?\s*json' src/
# Cross-check against route handlers
rg -nE 'NextResponse\.json\(\s*\{\s*(item|facility|data):' src/app/api/
```

---

# Part 62: Shared Domain Types MUST Have a Single Source of Truth (MANDATORY — Ticket #1943)

> 🔴 **Ticket #1943 (Auto-Bug from #1942):** The build failed with `Type 'UserInfo' is not assignable to parameter of type 'SetStateAction<UserInfo | null>'. Two different types with this name exist, but they are unrelated.` Both `src/app/mypage/page.tsx` and `src/components/mypage/UserInfoCard.tsx` declared a local `UserInfo` interface — but with `role` typed as `'admin' | 'caregiver'` in one and `'admin' | 'caregiver' | undefined` in the other. TypeScript's structural compatibility check rejected `setUser(next)` because `undefined` was assignable to one shape but not the other.

When the same domain entity appears as a TypeScript type in more than one file, the types WILL drift. Different optional/required flags, different field unions, different name → mismatch errors appear at the moment a callback is plumbed between the two files. The fix is not "make the types more permissive" — it is "have one type."

**MANDATORY whenever an interface/type describes a domain entity used in 2+ files:**

1. **Move shared domain types to `src/types/<entity>.ts`** (or `src/lib/types/<entity>.ts`). The file exports ONE canonical `interface UserInfo { ... }` / `type Facility = { ... }`.
2. **Every file that touches the entity imports from the canonical location.** `import type { UserInfo } from '@/types/user'`. No `interface UserInfo` redeclared anywhere else.
3. **Required vs optional fields mirror the API contract.** If `GET /api/user/me` always returns `role: 'admin' | 'caregiver'` (NOT NULL ENUM column in DB), the type is required: `role: 'admin' | 'caregiver'` — NOT `role?: 'admin' | 'caregiver'`. The "make it optional just in case" reflex causes the drift.
4. **When you find two duplicate type defs, pick the one that matches the actual API/DB contract** (not the most permissive one) and converge the other call site on it.
5. **Boilerplate / utility types (Result, Option, Paginated<T>) also belong in a shared file**, not redeclared per-page.

```ts
// ✅ CORRECT: single canonical type
// src/types/user.ts
export interface UserInfo {
  id: number;
  email: string;
  last_name: string;
  first_name: string;
  role: 'admin' | 'caregiver';            // ← required, matches DB NOT NULL ENUM
}

// src/app/mypage/page.tsx
import type { UserInfo } from '@/types/user';
const [user, setUser] = useState<UserInfo | null>(null);

// src/components/mypage/UserInfoCard.tsx
import type { UserInfo } from '@/types/user';
export function UserInfoCard({ user, onUserChange }: { user: UserInfo; onUserChange: (u: UserInfo) => void }) { ... }

// ❌ WRONG: two local UserInfo interfaces drift apart
// src/app/mypage/page.tsx
interface UserInfo { role: 'admin' | 'caregiver'; ... }
// src/components/mypage/UserInfoCard.tsx
interface UserInfo { role?: 'admin' | 'caregiver'; ... }  // ← optional → unrelated type
// setUser(next) now fails type-check
```

**Build verification:**
- Run `npx tsc --noEmit` after every change that introduces or modifies a shared callback signature. Surface duplicate-type errors immediately, before commit.
- The Auto-Bug fix path (clone, build, re-fix) is expensive — catch this locally instead.

**Pre-commit grep audit:**
```bash
# Same interface name declared in multiple files = drift candidate
rg -nE '^(export\s+)?(interface|type)\s+\w+' src/ --type ts --type tsx | sort -k2 -t: | awk -F: '{print $3}' | sort | uniq -d
# Any file that re-declares a type name found in src/types/
for t in $(rg -oE 'export\s+(interface|type)\s+(\w+)' -r '$2' src/types/); do
  rg -n "interface\s+$t\b|type\s+$t\b" src/ | rg -v 'src/types/'
done
```

---

# Part 63: Master / Fallback Seed Data MUST Have Complete Non-Null Codes (MANDATORY — Ticket #1961)

> 🔴 **Ticket #1961:** `GET /api/master/service-types` returned all 14 service types with `"code": null`. The bug was introduced by `serviceTypeRepo.ts`'s `DEFAULT_SERVICE_TYPE_OPTIONS` array, where every entry was seeded with `code: null` and the actual `m_service_types` master table was empty in both dev and prod, so the fallback always fired. Downstream consumers expecting `code` for filtering / display had nothing to map against — the whole service-category feature was non-functional.

Default / fallback arrays for master data are **production-reachable code paths** the instant the master table is empty (which it is for every new project). Treating them as throwaway stubs — with `null` codes, placeholder names, `id: 0` — ships broken behavior on day one.

**MANDATORY whenever you seed a fallback array for master/category/enum data:**

1. **Every required field MUST have a real, non-null value.** Look up the industry-standard code (国保連 介護給付費単位数等サービスコード表, ISO country codes, IETF language tags, ICD-10, etc.) — don't invent your own and don't leave them null.
2. **Codes MUST satisfy the DB schema's column constraints.** If the column is `VARCHAR(2)` and the schema expects 2-digit codes (`11`, `12`, …), the fallback codes must conform. A `code: 'visit_care_long'` in a VARCHAR(2) column will fail the eventual real INSERT.
3. **Codes MUST be unique within the fallback array.** Two entries with the same code break downstream `groupBy(code)` / `Map<code, item>` consumers.
4. **The fallback array MUST match the production master table's expected row count.** If `m_service_types` is documented to hold 14 entries, the fallback has 14 entries — not 3 stubs labelled "TODO".
5. **Add a unit test asserting every required field is non-null and schema-shaped.** Catches the "I'll fill the codes later" regression at PR time.

```ts
// ✅ CORRECT: every entry has a real, schema-conformant code
// src/lib/repositories/serviceTypeRepo.ts
export const DEFAULT_SERVICE_TYPE_OPTIONS: ServiceTypeOption[] = [
  { code: '11', name: '訪問介護' },
  { code: '12', name: '訪問入浴介護' },
  { code: '13', name: '訪問看護' },
  { code: '14', name: '訪問リハビリテーション' },
  { code: '15', name: '通所介護' },
  { code: '16', name: '通所リハビリテーション' },
  { code: '17', name: '福祉用具貸与' },
  { code: '21', name: '短期入所生活介護' },
  { code: '22', name: '短期入所療養介護' },
  { code: '24', name: '特定施設入居者生活介護' },
  { code: '31', name: '居宅療養管理指導' },
  { code: '43', name: '居宅介護支援' },
  { code: '44', name: '特定福祉用具販売' },
  { code: '45', name: '住宅改修' },
];

// ❌ WRONG: every code is null → downstream feature non-functional
export const DEFAULT_SERVICE_TYPE_OPTIONS: ServiceTypeOption[] = [
  { code: null, name: '訪問介護' },
  { code: null, name: '訪問入浴介護' },
  // ... 14 nulls ...
];
```

**Regression test pattern:**
1. Iterate the fallback array → assert every required field (`code`, `name`, `id` if present) is non-null and a non-empty string.
2. Assert code shape matches the DB schema: `/^[0-9]{1,2}$/` for VARCHAR(2) integer codes, `/^[A-Z]{2}$/` for ISO 3166-1 alpha-2, etc.
3. Assert all codes are unique: `new Set(arr.map(x => x.code)).size === arr.length`.
4. Assert the array length matches the canonical master row count (14 for 介護給付費 service types, 47 for 都道府県, etc.).
5. If standard codes apply (国保連, ISO), spot-check 3-5 well-known mappings (`11 → 訪問介護`, `JP → Japan`, …).

**Pre-commit grep audit:**
```bash
# Default arrays with null required fields are suspect
rg -nE 'DEFAULT_\w+\s*[:=]\s*\[' src/lib/repositories/ -A30 | rg ':\s*null'
# Repos that fall back to a constant array when the table is empty
rg -nE 'rows\.length\s*===\s*0\s*\?\s*DEFAULT_' src/lib/repositories/
```

**Generalisation:** the same rule applies to seed data scripts (`scripts/seed.ts`), test fixtures, and prompt-template enums. Anywhere the system reads "the canonical list of X", the values MUST be real, schema-shaped, and unique.

---

# Part 64: Multi-Version Record Mutations MUST Map 1:1 to Explicit User Intent — "Replace" Means User Pressed "Replace", Not "Maybe Replace" (MANDATORY — Tickets #1977, #1979)

> 🔴 **Ticket #1977:** `POST /api/care-plans/from-interview` with `mode='new_version'` detected an existing draft and unconditionally returned `409 Conflict { error: '同じ計画書区分のdraftがすでに存在します' }` — even though the user had already clicked the explicit `新バージョンとして作成` button on the resolution dialog. The dialog had no path forward: the user could not create a new version because the API rejected the only request the dialog could send. Fix: `new_version` now archives the existing draft (`archiveDraftByUserAndKind`) + archives the currently-confirmed plan + INSERTs a new draft, returning `201`. The 409 path is gone — by the time `new_version` is requested, the user has explicitly consented to overwriting.
>
> 🔴 **Ticket #1979 (the inverse failure):** On `/elderly/124` → ケアプラン tab → `+ 新しいバージョンを作成` → `面談記録から自動生成`, clicking ANY interview record fired `POST /api/care-plans/from-interview` with `mode='new_version'` (hardcoded in `CarePlanTab.handleCreateFromInterview`). The API's `new_version` path silently archived the unconfirmed draft (version 5) **and** demoted the previously-confirmed plan to archived, without any explicit `確定` button press from the user. The rule `確定は確定ボタンを明示的に押したときのみ確定状態に変更` was violated by an unrelated click that incidentally hit a mutation. Fix: (a) frontend probes with `mode='auto'` first; on `alreadyExists` it opens an ARIA `replaceDraftModal` (`role="dialog" aria-modal="true"`) — only the explicit `置き換える` button re-sends with `mode='new_version'`. (b) API `new_version` path no longer archives the confirmed plan — confirmed→archived demotion is reachable ONLY via `POST /api/care-plans/{id}/confirm`, whose name maps 1:1 to the user pressing the 確定 button.

**The shared root cause is the same in both directions:** the system conflated two distinct user intents — "create when safe" vs "create and replace what's there" — into a single API call whose behavior depended on hidden DB state. When that ambiguity collides with "explicit confirmation required" UX rules, either the user clicks a confirm button and the API rejects (#1977), or the user clicks an unrelated button and the API silently archives confirmed data (#1979). Both ship as data-correctness bugs.

**MANDATORY whenever an API mutates multi-version records (drafts, revisions, status-tracked entities like care plans, contracts, blog posts, configurations):**

1. **One mutation `mode` per UI button — never share.** Every destructive `mode` value (`new_version`, `confirm`, `replace`, `force_overwrite`, `archive`) MUST correspond to exactly one button the user can press. Do NOT reuse a mutation mode for both an "explicit click" and a "probe call" — the same string can't carry both consent semantics.
2. **Add a non-mutating probe mode (`mode='auto'` or equivalent).** The frontend's *first* call after an adjacent gesture (selecting an interview record, picking a source plan) sends the probe mode. The probe is read-mostly and either creates when no conflict exists OR returns a structured `alreadyExists`/`conflict` response with the conflicting row's id+kind+status. Probes MUST NOT archive, demote, or overwrite anything.
3. **On `alreadyExists`, render an explicit-consent modal.** Use a proper ARIA dialog (`role="dialog"`, `aria-modal="true"`, focusable close button, focus trap). The modal text MUST name the destructive consequence in concrete terms: "下書きを置き換えます" / "確定済みの計画書はアーカイブされます", not "OK?". Only after the user clicks the explicit destructive button (e.g. `置き換える`) does the frontend re-send with the destructive `mode`.
4. **Each destructive transition lives in exactly ONE endpoint.** Confirmed→archived demotion belongs to `POST /confirm` because that's the route whose name matches the user's `確定` button click. `POST /from-interview` (or any other "create a draft from a source" endpoint) MUST NOT also archive the confirmed plan as a side effect — that overloads consent across unrelated buttons. **Grep your repo: every `archiveCurrentConfirmed()` call should appear in exactly one route handler, and that handler's name should match a UI button the user pressed.**
5. **The destructive `mode` MUST succeed when called — no `409` reject path.** By the time `mode='new_version'` arrives, the consent dialog has been shown and answered. Returning `409` after explicit consent leaves the user stuck (no further escalation exists). Implement the mode as "archive whatever needs archiving, then INSERT" — never as "INSERT and reject on conflict".
6. **Never hardcode a destructive `mode` in a handler bound to an adjacent gesture.** If `handleCreateFromInterview` (called on row click) sends `mode='new_version'` unconditionally, the row click *is* the confirmation in the API's eyes — even though no confirmation UI was shown. Always probe first when the handler runs in response to anything other than a destructive-button click.

```ts
// ✅ CORRECT: probe → modal → explicit-confirmation re-send
async function handleCreateFromInterview(interviewId: number) {
  const probe = await fetch('/api/care-plans/from-interview', {
    method: 'POST',
    body: JSON.stringify({ interview_id: interviewId, mode: 'auto' }),
  });
  const json = await probe.json();
  if (probe.status === 200 && json.alreadyExists) {
    setReplaceDraftModal({                            // ← ARIA dialog with focus trap
      open: true,
      interviewId,
      existingDraftKind: json.plan_kind,
      onConfirm: async () => {
        await fetch('/api/care-plans/from-interview', {
          method: 'POST',
          body: JSON.stringify({ interview_id: interviewId, mode: 'new_version' }),
        });
        setReplaceDraftModal({ open: false });
      },
    });
    return;
  }
  // No conflict — probe already created the draft, navigate to it
  router.push(`/care-plans/${json.id}`);
}

// ✅ CORRECT: new_version path archives draft + INSERTs; does NOT touch confirmed
// src/app/api/care-plans/from-interview/route.ts
if (mode === 'new_version') {
  await archiveDraftByUserAndKind(userId, plan_kind);    // ← user consented to draft replacement
  // NOTE: confirmed→archived demotion belongs to POST /confirm, not here
  const { insertId } = await insertDraftFromInterview({ user_id: userId, plan_kind, ... });
  const row = await getCarePlanById(insertId);
  return NextResponse.json(row, { status: 201 });        // ← no 409; user already said yes
}

// ❌ WRONG (#1977): explicit "replace" click still gets rejected
if (mode === 'new_version') {
  const existingDraft = await getDraftByUserAndKind(userId, plan_kind);
  if (existingDraft) {
    return NextResponse.json({ error: 'DRAFT_EXISTS' }, { status: 409 });  // user is stuck
  }
  // ...
}

// ❌ WRONG (#1979): hardcoding new_version on an adjacent gesture
async function handleCreateFromInterview(interviewId: number) {
  // No probe, no modal — just fires the destructive mode straight from a row click
  await fetch('/api/care-plans/from-interview', {
    method: 'POST',
    body: JSON.stringify({ interview_id: interviewId, mode: 'new_version' }),
  });
}

// ❌ WRONG (#1979): new_version path silently demotes confirmed plans
if (mode === 'new_version') {
  await archiveDraftByUserAndKind(userId, plan_kind);
  await archiveCurrentConfirmed(userId, plan_kind);     // ← user never pressed 確定
  // ...
}
```

**Regression test pattern (both layers):**

*API layer* (`src/test/app/api/.../version-management.test.ts`):
1. `mode='new_version'` with existing draft → assert response is `201` (NOT `409`) AND the existing draft was archived AND a new draft was INSERTed.
2. `mode='new_version'` with NO existing draft → assert `archiveDraftByUserAndKind` is still called (no-op is fine, but the call should happen so the path is uniform) AND a new draft is INSERTed.
3. `mode='new_version'` → assert `archiveCurrentConfirmed` is **never** called. The confirmed→archived transition belongs to `POST /confirm` only. (Concretely: spy on `archiveCurrentConfirmed`, expect `toHaveBeenCalledTimes(0)`.)
4. `mode='auto'` with existing draft → assert `{ alreadyExists: true, plan_kind, draft_id }` response AND no mutation occurred.

*Component layer* (`src/test/components/.../CarePlanTab.test.tsx`):
5. Click an interview row → assert one `mode='auto'` fetch fired AND zero `mode='new_version'` fetches.
6. `mode='auto'` returns `alreadyExists` → assert `replaceDraftModal` opens with `role="dialog"` AND `aria-modal="true"`.
7. Click the modal's 置き換える button → assert exactly one `mode='new_version'` fetch fired AND the modal closes.
8. Click the modal's × close button → assert NO `mode='new_version'` fetch fired AND the existing draft / confirmed plan are unchanged in subsequent GET calls.

**Pre-commit grep audit:**

```bash
# Find handlers that hardcode a destructive mode on a non-confirmation gesture
rg -nE "mode:\s*['\"](new_version|replace|force_overwrite|archive)['\"]" src/components/ \
  | rg -v 'onConfirm|handleReplaceConfirm|handleConfirm'

# Find API routes that archive confirmed/current rows from more than one place
rg -nl 'archiveCurrentConfirmed|archiveCurrent\(' src/app/api/
# → result MUST list exactly one file (the confirm route). More than one = consent leak.
```

**Generalisation:** the same probe → modal → explicit-confirmation pattern applies to *any* "create and possibly overwrite" gesture — duplicate-file uploads (probe → "ファイルを置き換えますか?" → re-upload with `mode=replace`), renaming into an existing slug (`mode=auto` → 409 → "URLが既に存在します。上書きしますか?" → `mode=force`), importing seed data over a populated table (`mode=preview` → row-diff → "N rows will be overwritten" → `mode=apply`). The container changes, the contract doesn't: **one destructive `mode` per explicit user button, probe-then-confirm whenever the same gesture could be either safe or destructive depending on hidden state, and each destructive transition lives in exactly one endpoint whose name matches the button the user pressed.**

---

# Part 65: One-Shot URL Trigger Params MUST Be Consumed-and-Cleared, and the Triggered Effect Must Not Re-Fire (MANDATORY — Tickets #2080, #2081)

> 🔴 **Ticket #2080:** Navigating 面談 → `第1表に反映` redirected to `/elderly/122?tab=care-plan&from_interview=1`. `from_interview=1` is a **one-shot signal** meant to open the AI-prefilled edit form + "AIが生成した内容です" banner once. But after the user clicked キャンセル — or reloaded / pressed browser back — the param was **still in the URL**, so the `useEffect([searchParams])` re-fired and re-opened a **blank** edit form with the misleading AI banner (no AI content was re-fetched). The signal was read but never cleared.
> 🔴 **Ticket #2081 (same root cause, save path):** After 保存, `handleSavePlan1` called `setEditing1(false)` but left `aiNotice` true. The very next `refreshDetail()` replaced `planDetail` with a new object, which re-ran the auto-open effect (deps `[aiNotice, planDetail]`) and flipped `editing1` back to `true`. The form never closed — the user was stuck in edit mode after a successful save.

A query param (or any trigger flag) that means *"do X once, just now"* — open a prefilled form, show a one-time banner, autoscroll to an anchor, fire a welcome toast — is a **one-shot signal**. It must be consumed and erased the instant it's acted on, and the effect it drives must not survive into the next render cycle. If it persists, every reload / back-forward / sibling-state refresh replays it.

**MANDATORY whenever a URL param or flag triggers a one-time UI state transition:**

1. **Consume-and-clear in the same effect that acts on it.** The moment you read the signal and apply its effect, strip it from the URL with `router.replace(pathname + remainingParams)` — preserve other params (`tab=care-plan`), remove only the one-shot one. Use `router.replace` (NOT `push`) so the browser history entry is rewritten too — otherwise back/forward re-surfaces it.
   ```tsx
   // ✅ CORRECT: one-shot signal consumed, URL cleaned, history entry replaced
   const router = useRouter();
   const pathname = usePathname();
   const searchParams = useSearchParams();

   const clearFromInterviewParam = useCallback(() => {
     const next = new URLSearchParams(searchParams.toString());
     next.delete('from_interview');               // remove ONLY the one-shot param
     router.replace(`${pathname}?${next.toString()}`);  // keep tab=, replace history
   }, [router, pathname, searchParams]);

   useEffect(() => {
     if (searchParams.get('from_interview') !== '1') return;
     openAiPrefilledForm();          // act on the signal
     clearFromInterviewParam();      // ← consume immediately, in the same effect
   }, [searchParams, clearFromInterviewParam]);
   ```
2. **Reset the trigger STATE on every exit path, not just the URL.** If an effect's dependency array includes a flag like `aiNotice` plus a server object like `planDetail`, then refreshing `planDetail` after save re-runs the effect. The save AND cancel handlers MUST both clear the flag (`setAiNotice(false)`) — symmetric with each other — before/around the refetch, or the auto-open effect re-fires and re-opens the form (#2081).
   ```tsx
   // ✅ CORRECT: save clears the trigger flag (symmetric with cancel) before the refetch re-fires the effect
   const handleSave = async () => {
     await putPlan();
     setEditing1(false);
     setAiNotice(false);              // ← without this, refreshDetail() re-opens the form
     clearFromInterviewParam();       // ← and clear the URL signal too
     await refreshDetail();
   };
   const handleCancel = () => {
     setEditing1(false);
     setAiNotice(false);
     clearFromInterviewParam();       // ← cancel must clean up identically
   };

   // ❌ WRONG (#2081): save leaves aiNotice true → refreshDetail() re-triggers auto-open effect
   const handleSave = async () => {
     await putPlan();
     setEditing1(false);             // form briefly closes…
     await refreshDetail();          // …then the [aiNotice, planDetail] effect re-opens it
   };
   ```
3. **An effect that auto-opens a form on a signal MUST guard against re-firing.** Either (a) the signal is gone from the deps after step 1's clear, or (b) use a `useRef(false)` one-shot latch so the effect body runs exactly once per mount even if deps churn. Do not rely on the form-open flag alone — server-object refreshes mutate the dep and re-run it.
4. **Never show a "generated content" affordance backed by empty data.** If the one-shot signal persists and re-opens a form with no re-fetched content, the AI banner becomes a lie (#2080). Tie the banner's visibility to the one-shot flag, and clear the flag when the signal is consumed.

**Regression test pattern** (with a configurable `next/navigation` mock — `mockReplace`, settable `mockSearchParams`):
1. Mount with `from_interview=1` → assert the prefilled form/banner opens AND `router.replace` was called with the `from_interview` param removed but `tab` preserved.
2. After mount, simulate a reload (re-render with the cleaned `searchParams`) → assert the form/banner does **not** re-appear AND `router.replace` is not called again.
3. Click キャンセル → assert banner + form close AND the URL is cleaned.
4. Click 保存 (the #2081 case) → after the save + refetch, assert the edit form and AI banner are gone and the read-only view is shown (the auto-open effect did not re-fire), success toast remains.

**Pre-commit grep audit:**
```bash
# A param read in an effect with no corresponding clear is a one-shot leak
rg -n "searchParams.get\('(from_\w+|welcome|card_updated|just_\w+)'\)" src/
# Each match's component should also call router.replace / a clear helper to consume it
rg -n 'router\.replace|delete\(' src/components/ src/app/
```

---

# Part 66: Creation-Method Selection MUST NOT Persist — Defer the Write, and Drafts Need a Delete Affordance (MANDATORY — Ticket #2079)

> 🔴 **Ticket #2079:** On `/elderly/122?tab=care-plan`, clicking `+ 新しいバージョンを作成` then picking **any** creation method (`直接入力` or `面談記録から自動生成`) immediately fired a `POST` that persisted a **blank** draft version to the DB. The previously-confirmed care plan (with real AI content) was demoted to `履歴バージョン`, and the new blank draft had only 編集/確定/印刷 buttons — **no 削除**. A user who picked the wrong method, or generated then cancelled, was left with an irreversible blank draft superseding their confirmed plan, with no way to remove it.

This is Part 53 (deferred save) applied to a **creation-method picker**, plus Part 27.5 (delete affordance) applied to **drafts**. Selecting *how* to create something is not the same gesture as *saving* it. The picker must open a local editor; persistence happens only when the user presses 保存.

**MANDATORY for any "new version / new record" flow with a method-picker step:**

1. **Selecting a creation method is a local-state transition — zero network calls.** Picking 直接入力 / 自動生成 sets a `creatingNewVersion` draft in `useState` and opens the editor. It MUST NOT POST. (For 自動生成 the AI content is fetched into local state, still not persisted.)
2. **Persist only on 保存.** The save handler branches: a brand-new version does `POST /api/.../care-plans` (create) → `POST /api/care-plans/{newId}/confirm` (snapshot) in one logical operation; an existing version does PUT. Retrying a failed save MUST NOT create duplicate rows.
3. **Cancel is a pure local discard.** No DELETE call. The previously-confirmed plan stays the current version untouched — because the blank draft was never persisted in the first place (rule 1).
4. **Any persisted draft MUST have a 削除 affordance** (Part 27.5). A draft-status plan gets a `削除` button + confirm dialog (ARIA `role="dialog"`) → `DELETE /api/care-plans/{id}` → list refresh restores the prior confirmed version as current. Do not render delete on a confirmed/active plan that would orphan the user.
5. **Do not let method-selection demote the confirmed record.** Because nothing is persisted until 保存, the confirmed plan is never demoted by a mere method pick or a cancel. (This composes with Part 64 rule 4: confirmed→archived demotion belongs only to the explicit 確定 path.)

```tsx
// ✅ CORRECT: method pick opens a local draft; save persists; cancel discards
const handleDirectInput = () => {
  setCreatingNewVersion({ source: 'direct' });   // local only — NO fetch
  setEditing1(true);
};
const handleCreateFromMemo = () => {
  setCreatingNewVersion({ source: 'memo' });      // local only — NO fetch
  setEditing1(true);
};
const handleSavePlan1 = async (form) => {
  if (creatingNewVersion) {
    const { id } = await postCreate(form);        // persist ONLY on save
    await postConfirm(id);
    setCreatingNewVersion(null);
  } else {
    await putUpdate(form);
  }
  await refreshList();
};
const handleCancelNewVersion = () => {
  setCreatingNewVersion(null);                    // local discard — NO delete
  setEditing1(false);
};

// ❌ WRONG (#2079): method pick POSTs a blank draft, demotes confirmed plan, no way back
const handleDirectInput = async () => {
  const { id } = await fetch('/api/.../care-plans', { method: 'POST' });  // blank draft persisted
  router.push... // confirmed plan now 履歴, draft has no 削除
};
```

**Regression test pattern:**
1. Click `+ 新しいバージョン` → pick a method → assert `fetchSpy` has **zero** calls and the editor is open.
2. Fill the form → 保存 → assert exactly the create + confirm calls fired, in order.
3. Pick a method → キャンセル → assert no POST and no DELETE fired, and the prior confirmed plan is still the current version.
4. For a draft-status plan → assert a `削除` button renders, clicking it (+ confirm) fires `DELETE` and the prior confirmed version becomes current again.
5. Assert a confirmed/active plan does **not** render the draft `削除` button.

---

# Part 67: The Row You Write MUST Be the Row the UI Reads — Selection Criteria Must Be Consistent Across Queries (MANDATORY — Ticket #2082)

> 🔴 **Ticket #2082:** Saving a care plan via 面談→第1表 reflection persisted correctly, but the screen showed a **blank** form. `upsertCarePlan1FromInterview`'s update path wrote AI content into a target row **without ensuring that row was `is_current=1`** (e.g. a delayed direct-input POST had inserted it as `is_current=0`). Meanwhile `CarePlanTab` selected the plan to display by `is_current`. So the row that got the content and the row shown on screen were **different rows**. Compounding it, `listCarePlansForUser` had no `id` tiebreak, so when `created_at` collided to the same second its ordering diverged from `getCurrentCarePlanForUser` — the two queries disagreed on which row was "current".

When a write targets "the current record" and a read selects "the current record", **both sides must agree on what current means**, and the write must guarantee the row it touched satisfies the read's selection predicate. Otherwise the save succeeds, the UI reads a sibling row, and the user sees stale/empty data — indistinguishable from a save bug.

**MANDATORY whenever a record set has a "current/active" flag and multiple rows per owner:**

1. **A write that should become the displayed current MUST promote its target row to current.** If the UI selects by `is_current=1`, the update path must set the target row `is_current=1` AND clear the flag on the owner's other rows (single-current invariant) — within the same transaction. Don't assume the target row already holds the flag; a parallel/earlier insert may have created it as non-current.
2. **Every query that picks "the current row" MUST use identical ORDER BY / selection criteria.** If `getCurrentCarePlanForUser` orders by `is_current DESC, created_at DESC, id DESC`, then `listCarePlansForUser` (and any other "which one is current" reader) MUST use the same trailing keys. **Always add a unique `id` tiebreak** as the last ORDER BY term — `created_at` alone is non-deterministic when two rows share a timestamp to the second.
3. **Make the selection a single shared helper, not copy-pasted SQL.** Two hand-written `ORDER BY`s drift. Centralize "the current row for owner X" so list and detail can't disagree.
4. **After a save, the refetch MUST resolve to the row just written.** Verify the post-save read returns the content you wrote — either by promoting the flag (rule 1) or by passing the written row's id explicitly to the view rather than re-deriving "current".

```sql
-- ✅ CORRECT: identical trailing keys + unique id tiebreak in BOTH readers
-- getCurrentCarePlanForUser AND listCarePlansForUser:
ORDER BY is_current DESC, created_at DESC, id DESC

-- ❌ WRONG (#2082): no id tiebreak — same-second created_at makes ordering non-deterministic,
-- and the two readers can pick different rows
ORDER BY created_at DESC
```

```ts
// ✅ CORRECT: update path guarantees the written row is the current one (single-current invariant)
async function upsertCarePlan1FromInterview(userId, planId, fields) {
  await writeFields(planId, fields);
  const row = await getPlan(planId);
  if (!row.is_current) {
    await clearCurrentFlag(userId, row.plan_kind);   // demote siblings
    await setCurrentFlag(planId);                     // promote the row we just wrote
  }
}

// ❌ WRONG (#2082): writes content but leaves the row is_current=0 → UI reads a different row
async function upsertCarePlan1FromInterview(userId, planId, fields) {
  await writeFields(planId, fields);   // content lands on a non-current row; screen stays blank
}
```

**Regression test pattern:**
1. Seed a confirmed `is_current=1` row + a non-current sibling for the same owner → run the reflection write against the non-current row → assert it is promoted to `is_current=1`, the sibling demoted, and a fresh "current" read returns the written content.
2. If the target was already `is_current=1` → assert no redundant promotion UPDATE fires (idempotent).
3. Seed two rows with the **same `created_at` second** → assert `getCurrentCarePlanForUser` and `listCarePlansForUser` pick the **same** row (id tiebreak agreement).
4. Component test: mount with `from_interview=1` where a blank sibling exists → assert the form shows the `is_current` reflected content, not the blank sibling.

**Pre-commit grep audit:**
```bash
# "current row" selectors that lack an id tiebreak are non-deterministic on created_at ties
rg -n 'ORDER BY .*created_at DESC' src/lib/repositories/ | rg -v 'id DESC|id ASC'
# More than one place deriving "current" by hand = drift risk; centralize it
rg -n 'is_current\s*=\s*1|is_current DESC' src/lib/repositories/
```

# Part 68: Entity DELETE MUST Cascade to All Child Records — No FK = Manual Cascade (MANDATORY — Ticket #2098)

> 🔴 **Ticket #2098:** `DELETE /api/elderly/[id]` only called `deactivateElderly()` (set `is_active=0`). Because the DB has **no FK REFERENCES** (the project lacks REFERENCES privilege), the engine performed zero cascade operations. All child rows — care plans, care plan needs/goals/services, weekly plans, care conferences, care conference attendees, support logs, assessments — remained live in the DB forever. Deleting a user left orphaned rows that: (a) re-appeared on a re-created user with the same `elderly_id`, (b) polluted aggregation queries, and (c) caused the app to behave as if the user was never deleted.

The project deliberately omits FK constraints (`Ticket #1189`). **The cascade logic must therefore live in the application code.**

**MANDATORY whenever a DELETE / deactivate route exists for a parent entity:**

1. **Enumerate every child table before writing the handler.** Run:
   ```bash
   grep -rn 'elderly_id\|user_id\|care_plan_id' src/lib/repositories/ src/lib/db.ts | grep 'CREATE TABLE\|INSERT INTO'
   ```
   Build the full parent → child dependency tree. Include grandchildren (care_plan → care_plan_needs → care_plan_goals → ...).

2. **Soft-delete children in dependency order (leaves first, root last).** For soft-delete tables (`deleted_at` column):
   ```typescript
   // ✅ CORRECT: soft-delete in dependency order (deepest children first)
   await softDeleteAllCarePlansForUser(userId);    // care_plan_needs → goals → services → care_plans
   await softDeleteAllAssessmentsForElderly(userId);
   await deactivateElderly(userId);                // parent last
   ```
   For hard-delete tables: `DELETE FROM child WHERE parent_id = ?` before `DELETE FROM parent WHERE id = ?`.

3. **Wrap the whole sequence in a single repository function (one transaction).** Do NOT scatter the deletes across multiple route-level `await` calls — a partial failure leaves data half-deleted:
   ```typescript
   // ✅ CORRECT: one function, all-or-nothing
   export async function deleteElderlyWithCascade(userId: number): Promise<void> {
     const pool = getPool();
     const conn = await pool.getConnection();
     try {
       await conn.beginTransaction();
       const now = new Date();
       await conn.execute('UPDATE care_plan_services SET deleted_at = ? WHERE care_plan_id IN (SELECT id FROM care_plans WHERE user_id = ?)', [now, userId]);
       // ... remaining children ...
       await conn.execute('UPDATE elderly_persons SET is_active = 0 WHERE id = ?', [userId]);
       await conn.commit();
     } catch (err) {
       await conn.rollback();
       throw err;
     } finally {
       conn.release();
     }
   }
   ```

4. **Add a cascade test that counts rows in each child table before and after.** Assert every child table returns 0 live rows for the deleted user:
   ```typescript
   it('deletes all child records on user delete', async () => {
     // Seed user + related records ...
     await DELETE(new Request(`http://localhost/api/elderly/${userId}`, { method: 'DELETE' }));
     const [carePlans] = await pool.execute<RowDataPacket[]>('SELECT id FROM care_plans WHERE user_id = ? AND deleted_at IS NULL', [userId]);
     expect(carePlans.length).toBe(0);
     // Repeat for all child tables ...
   });
   ```

5. **Verify the order in the test** — assert the route calls the cascade function BEFORE the parent deactivate, and that each child table is touched in dependency order (prevents foreign-key-like constraint violations if they're ever added later).

---

# Part 69: Parallel UI Panels MUST Use Parameterized Functions — Never Wire Panel 2 to Panel 1's Handlers (MANDATORY — Tickets #2100, #2103, #2104)

> 🔴 **Tickets #2100, #2103, #2104:** A component had two parallel panels — 居宅サービス計画書 1 (Plan 1) and 居宅サービス計画書 2 (Plan 2). All three bugs were caused by the same root pattern: **Plan 2's code directly called Plan 1's handlers and data**:
> - #2103: Plan 2 history section called `buildHistoryVersionLabels(historyRows)` (which hardcoded '第1表') → showed Plan 1 labels in Plan 2's history.
> - #2104: Plan 2 history detail button called `setActiveSubTab('plan1')` + `openHistoryDetail()` (Plan 1's handler) → clicking a Plan 2 history entry switched to the Plan 1 tab.
> - #2100: Plan 2 history section was only rendered inside the `plan2ShowForm` (draft-only) block — it used the wrong condition, while Plan 1's history was rendered in both confirmed-view and draft-edit modes (asymmetric render conditions).

**MANDATORY when a component contains two or more parallel panels (Tab 1/Tab 2, Plan 1/Plan 2, Step A/Step B, etc.):**

1. **All functions shared between parallel panels MUST accept a discriminator parameter**, not hard-code which panel they operate on:
   ```typescript
   // ✅ CORRECT: parameterized — Plan 2 passes '第2表'
   function buildHistoryVersionLabels(rows: HistoryRow[], planLabel: '第1表' | '第2表' = '第1表') {
     return rows.map(r => `${planLabel} (${r.version}) ...`);
   }
   // Plan 1 call: buildHistoryVersionLabels(plan1Rows, '第1表')
   // Plan 2 call: buildHistoryVersionLabels(plan2Rows, '第2表')

   // ❌ WRONG: hardcoded '第1表' in a function called from both panels
   function buildHistoryVersionLabels(rows: HistoryRow[]) {
     return rows.map(r => `第1表 (${r.version}) ...`); // wrong when called from Plan 2
   }
   ```

2. **Each panel MUST have its own state, handlers, and render conditions** — never wire panel 2's button `onClick` to panel 1's state-setter or handler:
   ```typescript
   // ✅ CORRECT: Plan 2 has its own state and handlers
   const [plan2View, setPlan2View] = useState<Plan2View>({ mode: 'current' });
   function openPlan2HistoryDetail(planId: number) { setPlan2View({ mode: 'history-detail', planId }); }
   function closePlan2HistoryDetail() { setPlan2View({ mode: 'current' }); }

   // ❌ WRONG: Plan 2 detail button calls Plan 1's handler
   <button onClick={() => { setActiveSubTab('plan1'); openHistoryDetail(row.id); }}>詳細</button>
   ```

3. **Render conditions MUST be symmetric across all parallel panels.** If Panel 1's section renders in both view-mode and edit-mode, Panel 2's section MUST use the same render condition — not a narrower one that only fires in edit-mode:
   ```typescript
   // ✅ CORRECT: symmetric — both panels use the same presence condition
   const plan1ShowHistory = planDetail != null && selectedId != null && !creatingNewVersion;
   const plan2ShowHistory = planDetail != null && selectedId != null && !creatingNewVersion; // same
   {plan1ShowHistory && historyRows.length > 0 && <section data-testid="carePlan1HistorySection">...}
   {plan2ShowHistory && historyRows.length > 0 && <section data-testid="carePlan2HistorySection">...}

   // ❌ WRONG: Plan 2 uses a narrower condition → history disappears in confirmed-view
   {plan2ShowForm && historyRows.length > 0 && <section data-testid="carePlan2HistorySection">...}
   //              ↑ only fires when the draft form is open
   ```

4. **After implementing Panel 2, diff it against Panel 1's code.** Every state variable, handler, and render block in Panel 1 must have a Panel 2 counterpart that uses Panel 2's own data and state:
   - Panel 1 has `plan1View` → Panel 2 must have `plan2View`
   - Panel 1 `setActiveSubTab('plan1')` → Panel 2 `setActiveSubTab('plan2')`
   - Panel 1 `historyRows` → Panel 2 uses its own `plan2HistoryRows` (or a filtered subset)
   - Panel 1's fallback label string (`'第1表'`) → Panel 2 uses `'第2表'`

**Regression test pattern:**

```typescript
it('Plan 2 history entries show Plan 2 labels, not Plan 1', async () => {
  render(<CarePlanTab ... />);
  await userEvent.click(screen.getByTestId('carePlanTab2'));
  const historyItems = screen.getAllByTestId(/carePlan2HistoryRow/);
  historyItems.forEach(item => {
    expect(item.textContent).toContain('第2表');
    expect(item.textContent).not.toContain('第1表');
  });
});

it('Plan 2 history detail stays on Plan 2 tab', async () => {
  render(<CarePlanTab ... />);
  await userEvent.click(screen.getByTestId('carePlanTab2'));
  await userEvent.click(screen.getByTestId('carePlan2HistoryDetailButton-1'));
  expect(screen.getByTestId('carePlanTab2')).toHaveAttribute('aria-selected', 'true');
  expect(screen.getByTestId('carePlanTab1')).toHaveAttribute('aria-selected', 'false');
});

it('Plan 2 history section renders in confirmed-view (not only in draft edit)', async () => {
  // Mount with a confirmed active plan — plan2ShowForm is false
  render(<CarePlanTab planDetail={confirmedPlan} ... />);
  await userEvent.click(screen.getByTestId('carePlanTab2'));
  expect(screen.getByTestId('carePlan2HistorySection')).toBeInTheDocument();
});
```

---

# Part 70: Status-Conditional Action Buttons MUST Handle All Statuses Explicitly (MANDATORY — Ticket #2102)

> 🔴 **Ticket #2102:** The care-plan history detail view showed the plan data correctly but only rendered a single "← 現在のバージョンに戻る" button. The 編集, 確定, プレビュー, and 削除 buttons specified for draft plans were completely absent. Root cause: the history detail view rendered a read-only card for **all** plan statuses without checking `historyDetail.status`. The draft-specific action buttons were never wired.

When a UI view can receive records of different statuses (e.g., draft vs confirmed, active vs archived, pending vs completed), **each status combination MUST have its action buttons explicitly defined**:

1. **List every status value the record can have** and define the expected affordances for each:

   | Status | Expected Buttons |
   |--------|-----------------|
   | `draft` / `作成中` | 編集, プレビュー, 確定, 削除 |
   | `confirmed` / `確定` | プレビュー (read-only) |
   | `archived` | — (or restore) |

2. **Implement the status check explicitly** — a read-only fallback that shows NO action buttons is wrong for records the user should be able to edit:
   ```tsx
   // ✅ CORRECT: explicit status branching
   {historyDetail.status === 'draft' && (
     <>
       <button data-testid={`carePlanEdit-${historyDetail.id}`} onClick={handleEditHistoryDraft}>編集</button>
       <button data-testid={`carePlanPreview-${historyDetail.id}`} onClick={handlePreview}>プレビュー</button>
       <button data-testid={`carePlanConfirm-${historyDetail.id}`} onClick={handleConfirmHistoryDraft}>確定</button>
       <button data-testid={`carePlanDelete-${historyDetail.id}`} onClick={handleDeleteHistoryDraft}>削除</button>
     </>
   )}
   {historyDetail.status === 'confirmed' && (
     <button data-testid={`carePlanPreview-${historyDetail.id}`} onClick={handlePreview}>プレビュー</button>
   )}
   // ❌ WRONG: single "Back" button for all statuses — draft records have no way to be edited
   <button onClick={handleBack}>← 現在のバージョンに戻る</button>
   ```

3. **Test each status branch independently:**
   ```typescript
   it('shows edit/confirm/delete buttons for draft history', () => {
     render(<HistoryDetailView plan={{ id: 1, status: 'draft' }} />);
     expect(screen.getByTestId('carePlanEdit-1')).toBeInTheDocument();
     expect(screen.getByTestId('carePlanConfirm-1')).toBeInTheDocument();
     expect(screen.getByTestId('carePlanDelete-1')).toBeInTheDocument();
   });

   it('shows only preview button for confirmed history', () => {
     render(<HistoryDetailView plan={{ id: 2, status: 'confirmed' }} />);
     expect(screen.queryByTestId('carePlanEdit-2')).not.toBeInTheDocument();
     expect(screen.getByTestId('carePlanPreview-2')).toBeInTheDocument();
   });
   ```

4. **Derive the status table from the spec/ticket** — enumerate every possible status value in the ticket description and map each to its affordances before writing the first line of JSX. A view that silently shows no buttons for an actionable status is harder to catch than a crash.

---

# Part 71: New Pages MUST Inherit All Navigation and Layout Components From Existing Pages (MANDATORY — Ticket #2108)

> 🔴 **Ticket #2108:** Five new pages (`/budget-items`, `/categories`, `/payments`, `/alerts`, `/settings`) were added without the bottom navigation bar that every existing page (`/`) had. Users navigating to these pages had no in-page way to return home or switch sections — only the browser back button worked. The navigation component was present on the home page but never added to the new pages.

**MANDATORY when adding new pages to a project:**

1. **Before creating a new page, audit what shared UI elements ALL existing pages have:**
   ```bash
   grep -rn 'BottomNav\|TopNav\|Navbar\|Header\|Footer\|Sidebar' src/app/ src/components/
   ```
   Any component that appears in the majority of page files is a **shared layout component** — new pages MUST include it unless there is an explicit reason to exclude it (e.g., a fullscreen modal, print view, or error page).

2. **Prefer `layout.tsx` for navigation that appears on every page.** If the bottom nav (or any persistent navigation) is currently duplicated across individual page files, refactor it into the nearest `layout.tsx` so new pages automatically inherit it:
   ```tsx
   // ✅ CORRECT: app/(main)/layout.tsx — all pages under (main)/ automatically get BottomNav
   export default function MainLayout({ children }: { children: React.ReactNode }) {
     return (
       <>
         {children}
         <BottomNav />
       </>
     );
   }

   // ❌ WRONG: each page imports BottomNav individually — new pages miss it
   // page.tsx: import BottomNav from '@/components/BottomNav'; ... <BottomNav />
   ```

3. **If per-page inclusion is unavoidable** (e.g., different pages need different nav variants), add a checklist to your PR:
   - [ ] Does this page need BottomNav / TopNav / Sidebar?
   - [ ] Is the padding-bottom/margin-top that accounts for fixed nav elements present in this page's CSS?
   - [ ] Are all navigation items' `data-testid`s covered in the new page's test?

4. **Also add padding/margin for fixed navigation.** A fixed bottom nav overlaps content if the page doesn't account for its height:
   ```css
   /* ✅ CORRECT: add padding-bottom equal to nav height so content isn't obscured */
   .pageContainer {
     padding-bottom: 104px; /* matches fixed BottomNav height */
   }
   ```

5. **Regression test pattern** — add a test that renders each new page and asserts the shared navigation components are present:
   ```typescript
   it.each(['/budget-items', '/categories', '/payments'])('renders BottomNav on %s', async (path) => {
     render(<Page />); // whichever page component
     expect(screen.getByTestId('bottom-nav')).toBeInTheDocument();
   });
   ```

---

# Part 72: Empty State Messages and CTAs Must Match the Actions Available in the Current State (MANDATORY — Tickets #2124, #2127)

> 🔴 **Ticket #2127:** The 第2表 confirmed view showed an empty-state hint "ニーズはまだ登録されていません。「編集」ボタンから入力できます。" — but in confirmed state there is **no 編集 button**. The only available action is "+ 新しいバージョンを作成". Users were misled to look for a button that does not exist.
>
> 🔴 **Ticket #2124:** The same 第2表 tab showed empty-state text but rendered **no action button at all** in confirmed state. Users had no way to create Plan 2 content even though the confirmed-state action (create new version) was valid — the button was simply never wired.

An empty state has two obligations that must each be fulfilled per-state:
1. **The message must only reference controls that are actually present** in the current state.
2. **The CTA button must be present** if any action is valid in the current state.

**MANDATORY:**

1. **Audit every empty-state message for each status the component can be in.** If the message mentions a control (e.g., "「編集」ボタンから入力できます"), confirm that control exists in that exact state. Separate the message string by state, the same way you separate action buttons:
   ```tsx
   // ✅ CORRECT: message and CTA tailored to each state
   {items.length === 0 && (
     status === 'draft' ? (
       <div>
         <p>まだ登録されていません。「編集」ボタンから入力できます。</p>
         <button data-testid="editDraftButton" onClick={handleEdit}>編集</button>
       </div>
     ) : (
       // confirmed state: no edit button — reference "新しいバージョン" instead
       <div>
         <p>このバージョンにはデータが登録されていません。</p>
         <button data-testid="newVersionButton" onClick={handleNewVersion}>+ 新しいバージョンを作成</button>
       </div>
     )
   )}

   // ❌ WRONG: single message for all states — references 編集 which doesn't exist in confirmed
   {items.length === 0 && (
     <p>まだ登録されていません。「編集」ボタンから入力できます。</p>
     // no button at all
   )}
   ```

2. **Never render an empty state with only text and no action button if the user can do something from that state.** Identify the valid action for the current state (edit, create new version, request access, etc.) and always include its CTA button in the empty state. A text-only empty state traps users.

3. **Use a boolean prop to pass state context to child components** when the child renders the empty state but doesn't own the state machine:
   ```tsx
   // parent knows the state; child renders the empty state
   <Plan2Section isConfirmed={plan.status === 'confirmed'} ... />

   // child uses the prop to pick the correct message + CTA
   function Plan2Section({ isConfirmed }: { isConfirmed: boolean }) {
     if (needs.length === 0) {
       return isConfirmed
         ? <ConfirmedEmptyState onNewVersion={...} />
         : <DraftEmptyState onEdit={...} />;
     }
   }
   ```

4. **Regression tests must cover both the message text and the button presence for each state:**
   ```typescript
   it('confirmed empty state shows version-creation message, not edit hint', () => {
     render(<Plan2Section isConfirmed={true} needs={[]} />);
     expect(screen.queryByText(/編集/)).not.toBeInTheDocument();
     expect(screen.getByTestId('newVersionButton')).toBeInTheDocument();
   });

   it('draft empty state shows edit hint and edit button', () => {
     render(<Plan2Section isConfirmed={false} needs={[]} />);
     expect(screen.getByText(/編集.*ボタン/)).toBeInTheDocument();
     expect(screen.getByTestId('editDraftButton')).toBeInTheDocument();
   });
   ```

---

# Part 73: State Transitions Must Re-fetch ALL Affected Data, Not Just the Primary Record (MANDATORY — Ticket #2121)

> 🔴 **Ticket #2121 (Bug 1):** Clicking 契約 (contract) triggered a status-transition API call and closed the modal — but the interview record list was NOT re-fetched. The pre-contract memo had been migrated to an interview record server-side, yet the UI still showed the old memo list. Users needed a full page reload to see the migrated interview.
>
> 🔴 **Ticket #2121 (Bug 2):** After saving insurance info, the `cert` data was not re-fetched. The edit form's initial values and the display fields both read from a stale local state, so saving → re-opening the edit form showed the OLD values. Only a page reload revealed the saved data.

A state transition or save affects more than the record you POST/PUT. Any data that the server READS, DERIVES, or MIGRATES as a side effect of the transition MUST be re-fetched on the client immediately after the API call succeeds.

**MANDATORY:**

1. **After every state-transition API call, identify all server-side side effects and re-fetch each affected data slice:**
   ```typescript
   // ✅ CORRECT: contract transition → re-fetch interviews (server migrated memo → interview)
   async function onContractComplete() {
     await fetch(`/api/elderly/${id}/contract`, { method: 'POST' });

     // re-fetch the primary record
     const updated = await fetch(`/api/elderly/${id}`).then(r => r.json());
     setElderly(updated);

     // ALSO re-fetch interviews — server migrated pre-contract memo into interview records
     try {
       const interviews = await fetch(`/api/elderly/${id}/interviews`).then(r => r.json());
       setInterviews(interviews);
     } catch (e) {
       // non-fatal: modal closes regardless; user sees fresh data on next navigation
       logger.warn('interview re-fetch after contract failed', e);
     }
   }

   // ❌ WRONG: only the primary record is re-fetched; related interview list stays stale
   async function onContractComplete() {
     await fetch(`/api/elderly/${id}/contract`, { method: 'POST' });
     setContractStatus('contracted'); // or close modal without refetch
   }
   ```

2. **After a save (PUT/PATCH), re-fetch the saved record into ALL display and form state that reads from it.** If the edit form initializes its values from a local state variable, that variable MUST be updated after save so that re-opening the form shows the newly saved values:
   ```typescript
   // ✅ CORRECT: save → re-fetch → update both display state and form init source
   async function handleInsuranceSave(data: InsuranceFormData) {
     await fetch(`/api/elderly/${id}/insurance`, { method: 'PUT', body: JSON.stringify(data) });

     // re-fetch the full record so cert state reflects what was just written
     const cert = await fetch(`/api/elderly/${id}/cert`).then(r => r.json());
     setCurrentCert(cert);        // drives the read-only display
     // form re-initializes from currentCert on next open → shows saved values
   }

   // ❌ WRONG: no refetch; currentCert is stale; form shows pre-save values on reopen
   async function handleInsuranceSave(data: InsuranceFormData) {
     await fetch(`/api/elderly/${id}/insurance`, { method: 'PUT', body: JSON.stringify(data) });
     setEditingInsurance(false);  // just close the form; stale state remains
   }
   ```

3. **Map each state-transition action to its full set of affected data slices.** Document this in a comment near the handler:
   ```typescript
   // State transition: 契約前 → 契約済み
   // Server side effects:
   //   - elderly_persons.status updated
   //   - pre_contract_memos migrated to interview_records
   // Client must re-fetch: elderly record, interview list
   ```

4. **Wrap secondary re-fetches in try-catch and treat failures as non-fatal.** The primary action completed; the re-fetch is a UI freshness concern. A re-fetch failure must not undo or mask the completed transition.

5. **Regression tests must assert that related data is updated without a page reload:**
   ```typescript
   it('shows migrated interview immediately after contract, without reload', async () => {
     server.use(
       rest.post('/api/elderly/1/contract', (_, res, ctx) => res(ctx.json({ ok: true }))),
       rest.get('/api/elderly/1/interviews', (_, res, ctx) =>
         res(ctx.json([{ id: 99, content: 'migrated memo' }]))),
     );
     render(<ElderlyPage id={1} />);
     await userEvent.click(screen.getByTestId('contractButton'));
     await screen.findByText('migrated memo'); // must appear without reload
   });
   ```

---

# Part 74: Sibling Components With the Same Lifecycle MUST Maintain Action Button Parity (MANDATORY — Ticket #2112)

> 🔴 **Ticket #2112:** 第2表 (Plan 2) draft buttons were 一時保存 / プレビュー / 確定 / 削除 — missing the 取消 (キャンセル) button. 第1表 (Plan 1) correctly had cancelCarePlan1Button. The cancel button was added to Plan 1 in a prior ticket but the same change was never propagated to the sibling Plan 2 component. Spec explicitly stated both plans share the same button set.

When multiple components implement the **same lifecycle pattern** (e.g., Plan 1 and Plan 2, both have draft/confirmed states with the same action buttons), the button sets of ALL sibling components must be kept in lockstep.

**MANDATORY:**

1. **When you add, rename, or remove a button from one component in a sibling group, immediately audit and update ALL sibling components.** Grep the codebase for parallel components:
   ```bash
   grep -rn "saveDraftButton\|previewButton\|confirmPlanButton\|deleteDraftButton" src/
   # If you see Plan1Section and Plan2Section define the same buttons, any button change
   # must be applied to both.
   ```

2. **Define the canonical button set as a shared constant or document it prominently in the component.** If both Plan 1 and Plan 2 share the same draft action set, extract it into a shared `DraftActionBar` component so adding/removing a button in one place propagates to both:
   ```tsx
   // ✅ CORRECT: shared component — button parity enforced structurally
   function DraftActionBar({ onSave, onPreview, onConfirm, onDelete, onCancel }) {
     return (
       <div>
         <button data-testid="saveDraftButton" onClick={onSave}>一時保存</button>
         <button data-testid="previewButton" onClick={onPreview}>プレビュー</button>
         <button data-testid="confirmPlanButton" onClick={onConfirm}>確定</button>
         <button data-testid="deleteDraftButton" onClick={onDelete}>削除</button>
         <button data-testid="cancelDraftButton" onClick={onCancel}>取消</button>
       </div>
     );
   }
   // Plan1Section and Plan2Section both use <DraftActionBar /> — parity is automatic.

   // ❌ WRONG: each plan duplicates the button list inline — they drift over time
   ```

3. **Before submitting a ticket that adds/removes a lifecycle button, search for all components that share that lifecycle and list them in the work summary.** If the spec says "Plan 2 is synchronized with Plan 1's draft button set", confirm every button in Plan 1 draft is also in Plan 2 draft before marking DONE.

4. **Write parity tests that enumerate the full expected button set for each sibling:**
   ```typescript
   const DRAFT_BUTTONS = ['saveDraftButton', 'previewButton', 'confirmPlanButton', 'deleteDraftButton', 'cancelCarePlan2Button'];

   it('Plan 2 draft shows all required buttons', () => {
     render(<CarePlanTab planDetail={draftPlan} />);
     userEvent.click(screen.getByTestId('carePlanTab2'));
     DRAFT_BUTTONS.forEach(testId => {
       expect(screen.getByTestId(testId)).toBeInTheDocument();
     });
   });
   ```

5. **When the spec describes multiple sub-components sharing the same action model**, treat the first implementation as a template and the rest as implementations that must match. Treat any divergence as a bug, not a design variant.

---

# Part 75: UI Headings and Labels That Describe Current Selection State Must Be Dynamic (MANDATORY — Ticket #2114)

> 🔴 **Ticket #2114:** `BillingClient.tsx` had a hardcoded `<h1>月額サブスクリプション</h1>`. When the user toggled to the 年額 (annual) tab or was subscribed to an annual plan, the heading still said "月額" (monthly). The 年額 toggle correctly updated the plan cards below, but the page heading above contradicted them.

A heading, title, or label that describes "what the user is currently looking at" is **UI copy derived from state**. Hardcoding it to one variant is a bug the moment a second variant exists.

**MANDATORY:**

1. **Any heading, title, or label that describes the current selection, plan type, subscription interval, or mode MUST be derived from the relevant state variable**, not hardcoded:
   ```tsx
   // ✅ CORRECT: heading derived from current selection or subscription
   const intervalLabel = subscription
     ? (subscription.plan.interval === 'year' ? '年額' : '月額')
     : (selectedInterval === 'year' ? '年額' : '月額');

   return <h1>{intervalLabel}サブスクリプション</h1>;

   // ❌ WRONG: hardcoded to one variant — breaks when any other variant is shown
   return <h1>月額サブスクリプション</h1>;
   ```

2. **Identify all UI text that contains terms like 月額/年額, 無料/有料, 基本/プレミアム, or any other value that changes based on a toggle, mode, or subscription.** Every such string must read from the state that owns that selection.

3. **When a new toggle or mode is added to a page**, grep for strings that previously assumed only one mode existed and update them all in the same change:
   ```bash
   grep -rn "月額\|年額\|monthly\|annual" src/app/billing/
   ```

4. **Apply the same rule to `<title>` tags, `aria-label`s, `<meta description>`, breadcrumbs, and toast messages** — all of these describe what the user is viewing and must reflect the current state, not a hardcoded guess.

5. **Regression tests must assert the heading changes when the selection changes:**
   ```typescript
   it('heading changes to 年額 when annual tab is selected', async () => {
     render(<BillingClient />);
     expect(screen.getByTestId('pageTitle')).toHaveTextContent('月額サブスクリプション');
     await userEvent.click(screen.getByRole('button', { name: '年額' }));
     expect(screen.getByTestId('pageTitle')).toHaveTextContent('年額サブスクリプション');
   });

   it('heading reflects subscribed plan interval', () => {
     render(<BillingClient subscription={{ plan: { interval: 'year' } }} />);
     expect(screen.getByTestId('pageTitle')).toHaveTextContent('年額サブスクリプション');
   });
   ```

---

# Part 76: Save/Draft Button `disabled` Must ONLY Reflect Dirty State — Content-Completeness Belongs at Confirm Time (MANDATORY — Ticket #2149)

> 🔴 **Ticket #2149:** Plan 3's 一時保存 button had `disabled={plan3.busy || !plan3Dirty || plan3SlotCount === 0}`. The `plan3SlotCount === 0` clause meant that even when the user typed in text fields (making the form dirty), the button stayed disabled because no service slots had been added yet. The user's text changes were silently un-saveable. Plan 1 and Plan 2 had no such condition and worked correctly.

The dirty-state flag (`isDirty` / `plan3Dirty`) exists to answer exactly ONE question: "has the user changed anything since the last save?" The save/draft button's job is to let users persist in-progress work, including partial or incomplete work. Adding a second condition that checks content completeness conflates "can I save?" with "is this complete enough to confirm?" — and prevents users from saving any progress at all.

**MANDATORY:**

1. **A save/draft button's `disabled` condition MUST be exactly:** `disabled={isBusy || !isDirty}`. Nothing more. Do not add content-count guards (`|| slotCount === 0`), field-presence guards (`|| !requiredField`), or any other completeness check.

2. **Content-completeness validation belongs at confirm/submit time**, not on the save/draft button:
   ```typescript
   // ✅ CORRECT: save button only checks dirty state
   <button
     data-testid="saveDraftButton"
     disabled={plan.busy || !isDirty}
     onClick={handleSaveDraft}
   >一時保存</button>

   // Confirm button enforces completeness
   <button
     data-testid="confirmButton"
     disabled={plan.busy || slotCount === 0}
     onClick={handleConfirm}
   >確定</button>

   // ❌ WRONG: save button refuses to save valid dirty state
   <button
     data-testid="saveDraftButton"
     disabled={plan.busy || !isDirty || slotCount === 0}
     onClick={handleSaveDraft}
   >一時保存</button>
   ```

3. **Server-side, the save/draft endpoint validates structure but not completeness.** An API endpoint that accepts a save/draft call should reject invalid structure (malformed data) but NOT reject saves because the user hasn't filled in all required fields yet — that's what the confirm step is for.

4. **When multiple sibling form sections (Plan 1, Plan 2, Plan 3) share the same button pattern, verify each one has the same `disabled` shape.** A mismatch between siblings is always a bug — if Plan 1 and Plan 2 work, Plan 3 must match their `disabled` logic.

5. **Regression test:** render the form, call `onDirtyChange(true)` (or simulate a field change), and assert the save button is enabled — even when slot/item count is 0:
   ```typescript
   it('save button enables on dirty state even when no slots exist', () => {
     render(<CarePlanTab plan3SlotCount={0} />);
     // simulate text field edit → dirty
     act(() => onDirtyChange(true));
     expect(screen.getByTestId('saveDraftButton3')).not.toBeDisabled();
   });
   ```

---

# Part 77: Dirty State Baseline MUST Be Set/Reset After Every Server Data Load (MANDATORY — Ticket #2147)

> 🔴 **Ticket #2147:** Plan 1's 一時保存 (save draft) button was always enabled immediately on page load — before the user had changed anything. Root cause: after `refreshDetail()` loaded data from the server, the code called `setFormValues(loaded)` but never called `setBaseline(loaded)`. The dirty check `deepEqual(formValues, baseline)` compared the freshly loaded `formValues` against an empty/stale `baseline`, always returning `dirty=true`. Plan 2 and Plan 3 both correctly reset their baselines on load; Plan 1 did not.

**MANDATORY whenever you implement a dirty-state pattern (comparing current form values against a baseline to detect unsaved changes):**

1. **Call `setBaseline(loaded)` (or equivalent) in EVERY code path that loads data from the server** — including:
   - Initial load (`useEffect` on mount)
   - Reload after save (`refreshDetail` / `reload` callbacks)
   - Prefill after a new record is created (e.g., pre-filling fields for a brand-new draft)

   ```typescript
   // ✅ CORRECT: baseline resets on every server load → dirty=false on clean state
   async function refreshDetail(preferredId?: number) {
     const loaded = await fetch(`/api/care-plan1/${id}`).then(r => r.json());
     setFormValues(loaded);
     setBaseline(loaded);   // ← MANDATORY: makes dirty = deepEqual(formValues, loaded) = false
   }

   // ❌ WRONG: baseline never updated → dirty=true immediately on load
   async function refreshDetail(preferredId?: number) {
     const loaded = await fetch(`/api/care-plan1/${id}`).then(r => r.json());
     setFormValues(loaded);
     // setBaseline missing → form appears dirty before user touches anything
   }
   ```

2. **When a record is pre-filled for a new draft, set the baseline to the pre-filled values** — not to an empty object. Otherwise the user sees the save button enabled before they've changed anything:
   ```typescript
   // After prefilling a new draft from a template or default values:
   const prefilled = buildDefaultValues(existingPlan);
   setFormValues(prefilled);
   setBaseline(prefilled);  // dirty=false — user hasn't changed anything yet
   ```

3. **Dirty check formula:** `const isDirty = !deepEqual(formValues, baseline)`. Both halves of the comparison must be kept synchronized with the last known server state after every successful load or save.

4. **When auditing sibling components (Plan 1, 2, 3) that share the same dirty pattern, verify each one resets its baseline** in every `reload` / `refresh` path. If one sibling works and another doesn't, the missing `setBaseline` call is the bug.

5. **Regression test:** render the component, simulate a server load (resolve the fetch mock), and assert the save button is disabled BEFORE the user interacts:
   ```typescript
   it('save button is disabled on initial load (non-dirty state)', async () => {
     mockFetch.mockResolvedValue({ ok: true, json: () => Promise.resolve(planData) });
     render(<CarePlanTab />);
     await waitFor(() => screen.getByTestId('saveCarePlan1Button'));
     expect(screen.getByTestId('saveCarePlan1Button')).toBeDisabled();
   });
   ```

---

# Part 78: When Adding `:disabled` CSS to One Button Class, Audit ALL Sibling Button Classes in the Same CSS Module (MANDATORY — Ticket #2148)

> 🔴 **Ticket #2148:** Ticket #2147's fix added background+color to `.submitButton:disabled` in `Tabs.module.css`. The same file also defined `.cancelButton` for 削除 buttons — but `.cancelButton:disabled` had no rule. The 削除 buttons across all three care plan tabs (`deleteCarePlan1FormButton`, `deleteDraftButton`, `deleteDraftButton3`) had `disabled=true` in the DOM but displayed with `opacity:1` and `cursor:pointer` (the default for `.cancelButton`). They looked fully clickable but did nothing. The bug was introduced by a partial update: fixing one button class but not the others.

This extends Part 18.5 ("Every CSS Module that styles a button/input MUST include the matching `:disabled` rule"). The additional rule is: **when you add or update a `:disabled` rule for any button class, you must also audit every other button class in the same file.**

**MANDATORY:**

1. **When you touch `.foo:disabled` in a CSS module, grep the same file for all other button-like classes and verify each has a `:disabled` rule:**
   ```bash
   # List all class names in the CSS module that style buttons
   grep -n '^\.' src/components/elderly/Tabs.module.css | grep -i 'button\|btn\|action\|cancel\|submit'
   # Then confirm each one has a matching :disabled rule
   grep -n ':disabled' src/components/elderly/Tabs.module.css
   ```

2. **Every button class in a CSS module must have a `:disabled` counterpart if the button can ever be disabled.** The full required set for a CSS module that defines `.submitButton` and `.cancelButton`:
   ```css
   /* ✅ CORRECT: both classes have :disabled rules */
   .submitButton {
     background: var(--clr-primary);
     color: white;
     cursor: pointer;
   }
   .submitButton:disabled {
     background: var(--clr-surface-secondary);
     color: var(--clr-text-secondary);
     cursor: not-allowed;
     opacity: 0.6;
   }

   .cancelButton {
     background: var(--clr-surface-secondary);
     color: var(--clr-text-primary);
     cursor: pointer;
   }
   .cancelButton:disabled {
     background: var(--clr-surface-secondary);
     color: var(--clr-text-secondary);
     cursor: not-allowed;
     opacity: 0.6;
   }

   /* ❌ WRONG: .cancelButton:disabled missing — disabled buttons look clickable */
   ```

3. **The `:disabled` styles for all button classes in a file should visually harmonize.** Use the same design tokens (`--clr-surface-secondary`, `--clr-text-secondary`, `cursor: not-allowed`, `opacity: 0.6`) across all of them so disabled state looks consistent regardless of which button class is used.

4. **Regression test (CSS-file assertion):** after any change to a CSS module's button `:disabled` rules, read the file and assert that EVERY button class has a `:disabled` companion:
   ```typescript
   it('every button class in Tabs.module.css has a :disabled rule', () => {
     const css = fs.readFileSync('src/components/elderly/Tabs.module.css', 'utf8');
     // Collect all .fooButton class names
     const classNames = [...css.matchAll(/^\.([\w]+Button)/gm)].map(m => m[1]);
     const unique = [...new Set(classNames)];
     for (const cls of unique) {
       expect(css).toMatch(new RegExp(`\\.${cls}:disabled`));
     }
   });
   ```

---

# Part 79: CSS-Hidden Tab Panels Do NOT Remount — Pass a `refreshKey` to Invalidate Stale Fetch State (MANDATORY — Ticket #2135)

> 🔴 **Ticket #2135:** After confirming a Plan 3 draft, the 書類箱 (document archive) tab still showed "確定済みの書類はありません。" — even though the API returned the new document correctly. The 書類箱 tab panel lived inside `<div hidden={active !== 6}>`: CSS-hidden, not unmounted. Its `useEffect` fetch ran ONCE on initial mount and was never triggered again. Confirming Plan 3 (in a sibling tab panel) created a new `document_snapshots` row — but the archive component's fetch state never knew, because nothing changed in its props and it never remounted. A full page reload was required to see the confirmed document.

**The HTML `hidden` attribute (and the React `hidden={active !== N}` pattern) CSS-hides the element — it does NOT unmount the component.** A component that lives inside a `hidden` container keeps its JavaScript state, including stale fetch results, indefinitely. When user actions in a SIBLING tab mutate data that the hidden tab displays, the hidden tab will show stale data until a page reload — unless it receives an explicit invalidation signal.

**MANDATORY whenever a component fetches its own data AND lives inside a CSS-toggled container (hidden, display-none, visibility):**

1. **Add a `refreshKey: number` prop to the component.** Include it in the `useEffect` dependency array:
   ```typescript
   // ✅ CORRECT: component re-fetches whenever refreshKey changes
   function DocumentArchiveSection({ elderlyId, refreshKey }: { elderlyId: number; refreshKey: number }) {
     const [docs, setDocs] = useState<Doc[]>([]);

     useEffect(() => {
       fetch(`/api/document-archive/${elderlyId}`)
         .then(r => r.json())
         .then(setDocs)
         .catch(e => logger.warn('archive fetch failed', e));
     }, [elderlyId, refreshKey]);  // ← refreshKey triggers re-fetch

     return <div>{/* render docs */}</div>;
   }
   ```

2. **In the parent component, hold the refresh counter as state.** Increment it after any sibling mutation that affects the hidden component's data:
   ```typescript
   // ✅ CORRECT: parent increments refreshKey after plan confirmation
   function ElderlyTabs({ elderlyId }: { elderlyId: number }) {
     const [activeTab, setActiveTab] = useState(0);
     const [archiveRefreshKey, setArchiveRefreshKey] = useState(0);

     const onPlanConfirmed = useCallback(() => {
       setArchiveRefreshKey(k => k + 1);  // triggers archive re-fetch
     }, []);

     return (
       <>
         <CarePlanTab elderlyId={elderlyId} onPlanConfirmed={onPlanConfirmed} />
         <div hidden={activeTab !== 6}>
           <DocumentArchiveSection elderlyId={elderlyId} refreshKey={archiveRefreshKey} />
         </div>
       </>
     );
   }
   ```

3. **Wire the `onPlanConfirmed` (or equivalent) callback through every component that can trigger a mutation.** In a multi-level component tree (Parent → CarePlanTab → Plan3Section → useCarePlan3 hook), the callback must be plumbed all the way down:
   ```typescript
   // useCarePlan3.ts — hook calls onConfirmed after successful confirm API call
   async function confirmFromView(options?: { onConfirmed?: () => void }) {
     await fetch(`/api/care-plan3/${id}/confirm`, { method: 'POST' });
     options?.onConfirmed?.();  // ← propagates up to parent
   }
   ```

4. **Never rely on the CSS-hidden component re-mounting when the tab becomes visible** — that only happens when the component is unmounted (e.g., using conditional rendering `{active === 6 && <DocumentArchiveSection />}`). If you want remount-on-show behavior, use conditional rendering instead of `hidden`. The two approaches are NOT equivalent:
   - `hidden={active !== 6}` → persists state, no remount, requires refreshKey
   - `{active === 6 && <DocumentArchiveSection />}` → remounts on every show, state reset each time

5. **Regression test:**
   ```typescript
   it('archive re-fetches after plan confirmation without page reload', async () => {
     let archiveFetchCount = 0;
     mockFetch.mockImplementation((url: string) => {
       if (url.includes('/document-archive/')) {
         archiveFetchCount++;
         return Promise.resolve({ ok: true, json: () => Promise.resolve([{ id: 1 }]) });
       }
       return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
     });

     render(<ElderlyTabs elderlyId={1} />);
     const initialFetchCount = archiveFetchCount;

     // trigger plan confirmation in sibling component
     act(() => onPlanConfirmed());

     await waitFor(() => expect(archiveFetchCount).toBeGreaterThan(initialFetchCount));
   });
   ```

---

# Part 80: Date Values From APIs MUST Be Formatted Before Display — Never Render Raw ISO Strings (MANDATORY — Tickets #2162, #2176)

> 🔴 **Ticket #2162:** `payment.scheduled_date` was rendered directly as `{payment.scheduled_date}` in `src/app/budget-items/[id]/page.tsx`. The API returns ISO 8601 UTC strings (`2026-06-07T15:00:00.000Z`). These appeared verbatim in the UI next to amounts. The sister page `src/app/payments/page.tsx` formatted the same field correctly with `formatDateKorean()`, but the new page skipped the formatter.

> 🔴 **Ticket #2176:** 12 date fields across 4 components (`ElderlyTabs.tsx`, `CertificationSection.tsx`, `AssessmentSection.tsx`, `ResidentialServiceDocumentList.tsx`) rendered raw date strings instead of using the project's established `formatJapaneseDate` / `formatJapaneseDateTime` from `@/lib/labels`. Each ticket required manually identifying every missed location.

> 🔴 **Ticket #2182 (single-field recurrence):** A newly added `契約日` field in `ElderlyBasicInfoCard.tsx` rendered `{detail.contract_date ?? '-'}` directly. Every other date field in the same component (`生年月日`, certification dates, etc.) already called `formatJapaneseDate()`. One field added without applying the established formatter — same root cause as #2176. The pattern: **when you add a new field to an existing component, grep that component's JSX for `formatJapaneseDate` and mirror the pattern on every new date field in the same commit**.

**Root cause in all cases:** A new component, page, or field was written (or an existing one extended) without checking what date formatter the rest of the project uses, and without applying it to every date field.

**MANDATORY when writing any component that displays date or datetime values from an API:**

1. **Never render a raw date string from the API.** An ISO 8601 string (`2026-06-07T15:00:00.000Z`, `2026-06-08`, `2025-11-01`) displayed in JSX is always a bug. It must pass through a formatter before render.

2. **Discover the project's established formatter first.** Before writing a date renderer, grep for how dates are displayed elsewhere:
   ```bash
   grep -rn "formatDate\|toLocaleDateString\|format.*Date\|labels" src/app src/components --include="*.tsx" | head -20
   ```
   If the project has a shared utility (e.g., `formatDateKorean` in `src/lib/utils.ts`, `formatJapaneseDate` in `src/lib/labels.ts`), **import and reuse it** — do NOT write a new formatter inline.

3. **When adding a date field to an existing component**, grep that component file for all existing `formatJapaneseDate` / `formatJapaneseDateTime` call sites, confirm the same formatter applies to the new field, and verify every date field in the final JSX is formatted — not just the fields you touched. A single unformatted field in an otherwise-correct component is the exact pattern of Ticket #2182.

4. **DATE vs DATETIME distinction matters for locale-specific formatters** (e.g., Japanese 和暦):
   - DATE columns (`birth_date`, `cert_date`) → use the date-only formatter (e.g., `formatJapaneseDate`)
   - DATETIME columns (`created_at`, `updated_at`) → use the datetime formatter (e.g., `formatJapaneseDateTime`)
   - Do NOT swap them — a datetime formatter applied to a DATE value may produce wrong output, and vice versa.

5. **Input/API fields must NOT be reformatted.** Only apply formatters to display-bound values. `<input type="date">` values, API query parameters, `INSERT`/`UPDATE` parameters, and filename strings must stay in their raw machine-readable form.

6. **When implementing a feature that adds new date columns to the UI**, add a test that asserts the raw ISO string is NOT present in the rendered output and that the formatted version IS:
   ```tsx
   // ✅ Regression test pattern
   render(<PaymentList payments={[{ scheduled_date: '2026-06-07T15:00:00.000Z', amount: 5000 }]} />);
   expect(screen.queryByText('2026-06-07T15:00:00.000Z')).not.toBeInTheDocument();
   expect(screen.getByText('2026年6月8日')).toBeInTheDocument(); // or locale equivalent
   ```

---

# Part 81: Inline Form Validation Errors MUST Use an Isolated State — Never Share the Parent Page's Error State (MANDATORY — Ticket #2163)

> 🔴 **Ticket #2163:** A "支出追加" inline payment form inside `src/app/budget-items/[id]/page.tsx` used the same `error` state as the rest of the page. When the form's date field was left empty, `setError('予定日を選択してください。')` was called — this rendered the message in the **top-level page error banner**, far above the form and above the budget-item info card. The user entered data, clicked 追加, and had to scroll up to find why nothing happened. The form stayed open with the entered data but no visible error near the relevant field.

**Root cause:** A single `error` state was shared between the parent page's server-error path and the inline form's client-validation path. Setting it from within the form's submit handler caused the error to render wherever the page-level error was placed — not inside the form.

**MANDATORY when embedding a form inside a larger page that already has its own error state:**

1. **Give the inline form its own dedicated error state**, separate from the page's `error` state:
   ```tsx
   // ✅ CORRECT: dedicated per-form state
   const [error, setError] = useState<string | null>(null);           // page-level: server errors, auth errors
   const [paymentFormError, setPaymentFormError] = useState<string>(''); // form-level: validation errors

   function handlePaymentSubmit() {
     if (!scheduledDate) {
       setPaymentFormError('予定日を選択してください。');
       return;
     }
     setPaymentFormError('');
     // ... fetch
   }
   ```

2. **Render the form's error INSIDE the form**, adjacent to (or just above) the submit button — not at the page level:
   ```tsx
   // ✅ CORRECT: error rendered inside the form section
   <div className={styles.paymentForm}>
     <input type="date" ... />
     {paymentFormError && (
       <p className={styles.paymentFormError} role="alert" data-testid="payment-form-error">
         {paymentFormError}
       </p>
     )}
     <button type="submit">追加</button>
   </div>
   ```

3. **Clear the form's error when the form is opened or reset:**
   ```tsx
   function openPaymentForm() {
     setOpenPaymentForm(true);
     setPaymentFormError('');  // ← always reset on open
   }
   ```

4. **Regression test — assert error appears inside the form, not the page banner:**
   ```tsx
   it('shows date validation error inside the form, not the page banner', async () => {
     render(<BudgetItemDetailPage ... />);
     fireEvent.click(screen.getByText('支出追加'));
     fireEvent.click(screen.getByText('追加'));  // submit without date

     expect(screen.getByTestId('payment-form-error')).toBeInTheDocument();
     expect(screen.queryByTestId('error-message')).not.toBeInTheDocument(); // page-level banner must be empty
   });
   ```

5. **This pattern applies to any inline form embedded in a page** — not just payment forms. Any `<form>` or form-like section that has its own submit handler must not share error state with sibling sections or the page wrapper.

---

# Part 82: Placeholder Items in List State MUST Use Content-Completeness to Filter — Never Filter by ID (MANDATORY — Tickets #2211, #2212, #2217)

> 🔴 **Ticket #2217:** `Plan2Section.tsx` `save()` filtered needs with `n.id !== PLACEHOLDER_NEED_ID` before `isNeedCompletelyEmpty`. After a user typed into the placeholder (materializing content into the `id=0` item), the id-based filter discarded the typed text — PUT always sent `needs: []`. The `保存しました` toast appeared and the DB stayed empty.
> 🔴 **Ticket #2211:** `addNeed()` used `needs.length` from a stale closure. When the needs array was `[]` (showing a placeholder), clicking `＋ ニーズを追加` replaced the placeholder with 1 item (length 0 → 1) but `editingNeeds = showPlaceholder ? [placeholder] : needs` still showed 1 item — indistinguishable to the user. The second click added item 2 while phantom item 1 was invisible and in state.
> 🔴 **Ticket #2212:** Phantom invisible items (from the stale-closure bug above) were included in the save payload. The server's `validateStructureInput` rejected `needs` containing items with empty required fields → 400. Button became permanently disabled after the failed save.

**Root cause pattern — three linked bugs, one refactor:**
A refactored `Plan2Section.tsx` introduced three interacting state bugs: (1) stale closure on add, (2) ID-based instead of content-based filtering on save, (3) server-side validation rejecting an empty `needs` array that the filter correctly produced.

**MANDATORY when a list component has placeholder/empty-state items:**

1. **The `＋ Add` handler MUST use the functional updater form** (`setNeeds(prev => ...)`) — reading `needs` from closure causes stale-length reads when the first click replaces a placeholder and the visible count stays the same:
   ```tsx
   // ✅ CORRECT: functional updater — always reads current state
   const addNeed = () => {
     setNeeds(prev => {
       const minId = prev.filter(n => n.id !== PLACEHOLDER_NEED_ID)
                         .reduce((m, n) => Math.min(m, n.id), 0);
       const newItem = { id: Math.min(minId - 1, -1), need_text: '', isNew: true };
       // If only the placeholder was showing, also materialize it as the first real item
       if (prev.length === 0 || prev.every(n => n.id === PLACEHOLDER_NEED_ID)) {
         return [
           { ...prev[0], id: Math.min(minId - 1, -1), isNew: true },  // first real item
           { id: Math.min(minId - 2, -2), need_text: '', isNew: true }, // second item user clicked for
         ];
       }
       return [...prev, newItem];
     });
   };

   // ❌ WRONG: stale closure — needs.length is 0 even after placeholder-replace
   const addNeed = () => {
     const minId = needs.reduce((m, n) => Math.min(m, n.id), 0); // stale: reads old `needs`
     setNeeds([...needs, { id: Math.min(minId - 1, -1), need_text: '', isNew: true }]);
   };
   ```

2. **Serialize for PUT/POST using content-completeness only — NEVER filter by placeholder ID:**
   ```tsx
   // ✅ CORRECT: content-completeness guard only
   const nonEmpty = needs.filter(n => !isNeedCompletelyEmpty(n));
   // A materialized placeholder (user typed into it) has id=0 but non-empty content → included

   // ❌ WRONG: id-based filter discards materialized content with id=0
   const nonEmpty = needs.filter(n => n.id !== PLACEHOLDER_NEED_ID && !isNeedCompletelyEmpty(n));
   ```

3. **Server-side validation MUST accept an empty `needs` array.** When a user hasn't added any needs, a `PUT` with `needs: []` is a valid "no needs yet" state — not an error. Rejecting it with 400 causes save failures after every correct client-side filter of empty items:
   ```typescript
   // ✅ CORRECT: empty array is valid
   if (!Array.isArray(body.needs)) throw new ValidationError('needs must be an array');
   // 0 items is allowed — the plan shell exists without needs

   // ❌ WRONG: forces minimum 1 need, conflicts with client-side filtering
   if (!body.needs || body.needs.length === 0) throw new ValidationError('ニーズを1件以上入力してください');
   ```

4. **After a failed save, preserve local state and re-enable the button.** Do NOT call `reload(targetId)` on failure — it resets state from server (which has 0 needs), permanently disabling the save button. Show an error banner and allow retry from current state:
   ```tsx
   // ✅ CORRECT: preserve state on failure, enable retry
   } catch (e) {
     setSaveError((e as Error).message);
     // state is unchanged — user can fix and retry
   }

   // ❌ WRONG: reload replaces local state with server state (empty), disables button
   } catch (e) {
     setSaveError((e as Error).message);
     await reload(targetId); // ← wipes unsaved changes, disables save permanently
   }
   ```

**Regression test pattern** for all four rules:
1. Render component → click `＋ ニーズを追加` → assert **two** need blocks in DOM immediately (placeholder materialized + new one), no fetch fired.
2. Type text into the placeholder need → call `save()` → assert the PUT body's `needs` array contains the typed text (id=0 item not filtered out).
3. Render with no needs → call `save()` → assert PUT body is `{ needs: [], ... }` (no 400, no client-side block).
4. Mock PUT to return 400 → call `save()` → assert error banner shown AND the needs state is unchanged (user can retry).

---

# Part 83: Validation Feedback UI MUST NOT Display Until User Interacts — Gate on `touched` State (MANDATORY — Ticket #2201)

> 🔴 **Ticket #2201:** The signup page's password strength indicator (`強度: 弱`) was visible immediately on page load with an empty password field. The empty string was evaluated as "weak" and displayed before the user had typed anything — misleading users into thinking something was wrong before they started.

**Root cause:** The strength meter rendered based on the password string value (`password.length > 0` or similar) but NOT on whether the user had actually interacted with the field. An empty string evaluates to "weak" immediately.

**MANDATORY for any live-feedback UI element (strength indicators, format hints, character counters with warnings, real-time validation messages):**

1. **Track a `touched` state (or `dirty` state) per input field.** Initialize to `false`. Set to `true` on the first `onChange` event. Gate the feedback display on `touched && <feedback condition>`:
   ```tsx
   // ✅ CORRECT: feedback hidden until user types
   const [password, setPassword] = useState('');
   const [touched, setTouched] = useState(false);

   function handleChange(e: React.ChangeEvent<HTMLInputElement>) {
     setPassword(e.target.value);
     if (!touched) setTouched(true);
   }

   return (
     <>
       <input type="password" value={password} onChange={handleChange} />
       {/* Gate on touched — never shows on initial render */}
       {touched && <PasswordStrengthMeter password={password} />}
     </>
   );

   // ❌ WRONG: shows "弱" immediately on empty-string render
   return (
     <>
       <input type="password" value={password} onChange={e => setPassword(e.target.value)} />
       <PasswordStrengthMeter password={password} />  {/* renders 弱 before user types */}
     </>
   );
   ```

2. **Reset `touched` to `false` when the form is reset or the component unmounts** to avoid leaking "touched" state across form submissions.

3. **This pattern also applies to:** character-remaining counters that show "0 / 200" warnings, email format error messages, and any other UI that evaluates the current (empty) value as invalid. All should be hidden until `touched`.

4. **Part 58 (`valid`/`invalid` pseudo-classes)** covers the CSS version of this rule. This part covers the React/JS state version — both must be applied together when a field uses both CSS and conditional JSX feedback.

**Regression tests (two required):**
```tsx
it('does not show strength meter on initial render', () => {
  render(<PasswordField showStrength />);
  expect(screen.queryByTestId('password-strength')).not.toBeInTheDocument();
});

it('shows strength meter after user types', () => {
  render(<PasswordField showStrength />);
  fireEvent.change(screen.getByRole('textbox', { name: /password/i }), { target: { value: 'abc' } });
  expect(screen.getByTestId('password-strength')).toBeInTheDocument();
});
```

---

# Part 84: Vanilla JS Functions Accessing Shared State MUST Null-Guard Before Property Access, and Wrap Generation Logic in try-catch (MANDATORY — Ticket #2200)

> 🔴 **Ticket #2200:** `bcp_generator.html`'s `generateBCP()` accessed `selectedOffice.name` without checking if `selectedOffice` was null. The "detailed path" (直接入力 flow) did not set `selectedOffice` the same way the "quick sample" path did — reaching `generateBCP()` via the detailed path always threw `TypeError: Cannot read properties of null (reading 'name')`. The error was silent (no user-visible message), generation failed, and the user had no recovery path.

**Root cause:** `selectedOffice` was populated in one entry path but not another. The function assumed it was always non-null. No try-catch surrounded the generation body.

**MANDATORY for public HTML files with vanilla JS state shared across multiple UI paths:**

1. **Guard every shared-state variable before its first property access in any function:**
   ```javascript
   // ✅ CORRECT: null guard with user-friendly early return
   function generateBCP() {
     if (!selectedOffice) {
       toast('事業所情報が設定されていません。最初からやり直してください。');
       return;
     }
     const name = selectedOffice.name;
     // ...
   }

   // ❌ WRONG: crashes with TypeError when selectedOffice is null
   function generateBCP() {
     const name = selectedOffice.name;  // TypeError if selectedOffice is null
   }
   ```

2. **Wrap the full generation body in try-catch** to prevent silent failures for any unexpected error:
   ```javascript
   // ✅ CORRECT: try-catch with user-friendly message
   function generateBCP() {
     if (!selectedOffice) { toast('...'); return; }
     try {
       // ... full generation logic
     } catch (e) {
       console.error('BCP generation error:', e);
       toast('生成中にエラーが発生しました。ページを再読み込みしてお試しください。');
     }
   }
   ```

3. **Apply the same `typeof guard` to optional globals** (analytics, tracking). All `gtag()` calls MUST check `typeof gtag === 'function'` before invoking — `gtag` is loaded via an external script and may not be present in every environment:
   ```javascript
   // ✅ CORRECT
   if (typeof gtag === 'function') { gtag('event', 'bcp_generate_click', {}); }

   // ❌ WRONG: ReferenceError if gtag script fails to load
   gtag('event', 'bcp_generate_click', {});
   ```

4. **Every user entry path that leads to a shared-state function must set all required state.** When adding a new entry path (e.g., 直接入力 vs 検索), audit EVERY shared function it calls and verify all required state variables are populated before the function is reached.

---

# Part 85: Pre-Filled Form Values MUST Always Be Included in the Save Payload — Never Gate on "Changed" State (MANDATORY — Tickets #2234, #2230)

> 🔴 **Ticket #2234:** The '居宅サービス計画作成者氏名' field is pre-filled with the logged-in care manager's name when creating a new Plan 1. If the user fills in a different field and saves without explicitly editing the care manager field, the save payload omits `author_name` entirely — it is silently dropped because dirty/changed tracking never marks the pre-filled value as "user-modified". The detail view then shows '-' for the care manager name even though the field appeared filled.
>
> 🔴 **Ticket #2230:** The `介護度` dropdown is pre-selected from the user's existing certification record. The PUT request body for the certification update does NOT include `care_state_code` at all — the dropdown value is silently dropped for the same reason: the save logic only serialized fields that the user explicitly changed, and `介護度` was pre-selected, not "typed".

**Root cause:** Save payload construction that serializes only "dirty" or "touched" fields will silently drop pre-filled fields the user never explicitly interacted with. Pre-filled values are valid user intent — if they're visible in the form, they must be saved.

**MANDATORY:**

1. **Build the full form payload unconditionally from the current form state**, not from a diff against the original values:
   ```typescript
   // ✅ CORRECT: serialize all fields regardless of whether user touched them
   function plan1Body(): CarePlanInput {
     return {
       author_name: form1.author_name,   // always included — pre-filled or edited
       assessment_result: form1.assessment_result,
       planned_date: form1.planned_date,
       // ...all fields
     };
   }

   // ❌ WRONG: only serialize fields marked as "changed" — silently drops pre-filled values
   function plan1Body(): Partial<CarePlanInput> {
     const body: Partial<CarePlanInput> = {};
     if (changedFields.has('author_name')) body.author_name = form1.author_name;
     if (changedFields.has('assessment_result')) body.assessment_result = form1.assessment_result;
     return body;
   }
   ```

2. **Pre-filled / computed values (dropdowns seeded from user profile, initial dates, derived codes) must be initialized into form state and included in the payload builder**:
   ```typescript
   // ✅ CORRECT: initialize form state from pre-fill, include in save payload
   const [form, setForm] = useState({
     care_level: currentCert?.care_level ?? '',          // pre-filled from existing cert
     care_state_code: deriveCareStateCode(currentCert),  // computed from care_level
   });

   async function handleSave() {
     await fetch(`/api/elderly/${id}/certifications/${certId}`, {
       method: 'PUT',
       body: JSON.stringify({
         care_level: form.care_level,
         care_state_code: form.care_state_code,  // always sent — not gated on "changed"
       }),
     });
   }
   ```

3. **When the pre-filled value is computed (e.g., a code derived from a label), derive it at save time from the current form state** rather than assuming the server already knows it:
   ```typescript
   // care_level is what the user selects; care_state_code is the DB value
   const CARE_LEVEL_TO_STATE_CODE: Record<string, string> = {
     '要支援1': '11', '要支援2': '12', '要介護1': '21', /* ... */
   };

   const care_state_code = CARE_LEVEL_TO_STATE_CODE[form.care_level] ?? null;
   // Include care_state_code in the PUT body — not just care_level
   ```

4. **Regression tests must submit without touching pre-filled fields and assert the field appears in the request body:**
   ```typescript
   it('includes pre-filled author_name in save payload even when user never edits it', async () => {
     const putSpy = jest.spyOn(global, 'fetch');
     render(<CarePlanTab userId={1} careManagerName="テスト ユーザー" />);
     // fill in some OTHER field but leave author_name untouched
     fireEvent.change(screen.getByTestId('assessmentResultInput'), { target: { value: '要介護' } });
     fireEvent.click(screen.getByTestId('saveCarePlan1Button'));
     await waitFor(() => expect(putSpy).toHaveBeenCalled());
     const body = JSON.parse(putSpy.mock.calls[0][1]?.body as string);
     expect(body.author_name).toBe('テスト ユーザー');  // must be present
   });
   ```

---

# Part 86: DB Modules (mysql2 / lib/db.ts) MUST NEVER Be Imported in `'use client'` Components — Extract Client-Safe Modules (MANDATORY — Ticket #2231)

> 🔴 **Ticket #2231:** Ticket #2230 added a `CARE_STATE_TO_LEVEL` constant to `userCertificationRepo.ts`. That repo file imports `@/lib/db` which requires `mysql2`, which in turn requires Node.js built-ins `net` and `tls`. The constant was then imported into `src/app/elderly/[id]/page.tsx` — a `'use client'` component. Turbopack bundled `mysql2` into the browser bundle, failing with `Module not found: Can't resolve 'net'` and `Module not found: Can't resolve 'tls'` for **three separate import traces** (App Route, Server Component, Client Component Browser). The build broke completely.

The `'use client'` directive marks a component for inclusion in the **browser bundle**. Any module it imports — transitively — is also bundled for the browser. `mysql2` uses Node.js-only modules (`net`, `tls`, `stream`) that do not exist in the browser runtime. Importing a repo file that includes `@/lib/db` from a client component poisons the entire bundle.

**MANDATORY:**

1. **Never import a file that contains (or transitively imports) `mysql2` / `@/lib/db` from a `'use client'` component.** This includes repository files, DB utility files, and any module that touches `getPool()` or `initDb()`.

2. **When a `'use client'` component needs a constant, type, or helper that currently lives in a repo file, extract it to a separate DB-free module:**
   ```typescript
   // ✅ CORRECT: src/lib/careState.ts — no DB import, safe for client components
   export const CARE_STATE_TO_LEVEL: Record<string, number> = {
     '11': 1, '12': 2, '21': 1, /* ... */
   };
   export function convertCareStateCode(code: string | null): number | null { /* ... */ }

   // In the repo file, re-export from the new module for backwards compatibility:
   // src/lib/repositories/userCertificationRepo.ts
   export { CARE_STATE_TO_LEVEL, convertCareStateCode } from '@/lib/careState';  // re-export only
   import { getPool } from '@/lib/db';  // DB import stays here — server-only

   // In the client component, import from the DB-free module:
   // src/app/elderly/[id]/page.tsx  ('use client')
   import { CARE_STATE_TO_LEVEL } from '@/lib/careState';  // ✅ no mysql2 in transitive deps
   ```

3. **Never import from a repo file in a `'use client'` component even if you only need a TypeScript type.** Use `import type` from a dedicated types file instead, or from the DB-free module:
   ```typescript
   // ❌ WRONG: even a type import pulls in the entire module and its transitive deps at build time
   import type { CareLevel } from '@/lib/repositories/userCertificationRepo'; // pulls mysql2

   // ✅ CORRECT: import the type from a dedicated types file or the DB-free module
   import type { CareLevel } from '@/types/care';
   ```

4. **Naming convention:** DB-free client-safe modules live in `src/lib/` with a descriptive name (e.g., `careState.ts`, `contractTypes.ts`). Repo files stay in `src/lib/repositories/`.

5. **Detection pattern — run before committing:**
   ```bash
   # Find 'use client' files that import from repositories/ or lib/db
   grep -rn "'use client'" src/app/ src/components/ | cut -d: -f1 | sort -u | \
     xargs grep -l "from '@/lib/repositories\|from '@/lib/db"
   # Any hit is a Client/Server boundary violation
   ```

6. **Regression test:** assert that the DB-free module does NOT import from `@/lib/db` or `mysql2`, and that the re-export in the repo file binds to the same object identity:
   ```typescript
   it('careState module has no mysql2 dependency', () => {
     // read the source file and assert no 'mysql2' or 'lib/db' string
     const src = fs.readFileSync('./src/lib/careState.ts', 'utf8');
     expect(src).not.toMatch(/mysql2|lib\/db/);
   });
   it('repo re-export is the same binding as the standalone module', async () => {
     const { CARE_STATE_TO_LEVEL: a } = await import('@/lib/careState');
     const { CARE_STATE_TO_LEVEL: b } = await import('@/lib/repositories/userCertificationRepo');
     expect(a).toBe(b);
   });
   ```

---

# Part 87: Client-Side Validation MUST Block Saves Before POST — Do Not Rely on Post-Creation Rollback to Clean Up Ghost Records (MANDATORY — Tickets #2245, #2246)

> 🔴 **Ticket #2245:** Saving a Plan 2 with an empty `課題（ニーズ）` field proceeded to POST `/api/care-plan2/` — creating a DB record — and then POST `/api/care-plan2/{id}/structure` with the empty needs, which returned 400. The failure toast appeared, but the empty record already existed in the DB. When the user re-saved with data, both the ghost record (第1版, empty) and the valid record (第2版, with needs) appeared in the list.
>
> 🔴 **Ticket #2246:** After fixing #2245 (the structure endpoint now accepted empty saves), the client sent a POST for an empty `ニーズ` with goals attached — silently creating an empty ghost record with no error at all. The client had no guard to prevent saving with a missing required field.

**Root cause:** The save flow relied on a server-side step that ran AFTER the primary record was already committed. When that subsequent step fails or is removed, the orphaned record persists. Client-side validation that runs BEFORE the initial POST is the only reliable guard.

**MANDATORY:**

1. **Validate all required fields client-side BEFORE sending any POST/PUT request.** Use `setError(message); return false` (blocking) — not `setWarning(message)` (non-blocking):
   ```typescript
   // ✅ CORRECT: block save before POST if required field is empty
   async function handleSave(): Promise<boolean> {
     // Validate before any network call
     const emptyNeeds = needs.filter(n => n.need_text.trim() === '' && n.goals.length > 0);
     if (emptyNeeds.length > 0) {
       setError('課題（ニーズ）は必須です。入力してください。');
       return false;  // ← never reaches POST
     }

     const res = await fetch('/api/care-plan2/', { method: 'POST', body: JSON.stringify(payload) });
     if (!res.ok) { setError('保存に失敗しました'); return false; }
     return true;
   }

   // ❌ WRONG: setWarning is non-blocking — save proceeds and creates a ghost record
   async function handleSave(): Promise<boolean> {
     const emptyNeeds = needs.filter(n => n.need_text.trim() === '');
     if (emptyNeeds.length > 0) {
       setWarning('課題（ニーズ）が未入力の項目があります。');
       // save continues! POST fires, ghost record created
     }
     const res = await fetch('/api/care-plan2/', { method: 'POST', ... });
     return res.ok;
   }
   ```

2. **Never design a save flow that requires a subsequent step to "clean up" an invalid record.** If a record must be valid to be useful, validate before creation. A rollback-on-failure pattern is fragile: if the cleanup step is ever removed or changed, ghost records accumulate silently.

3. **"Completely empty" exclusion logic must be conservative.** A need that has goals but an empty `need_text` is NOT completely empty — it is an **invalid partial record**. Only exclude items where every field (text AND all goals) is empty:
   ```typescript
   // ✅ CORRECT: completely empty = no text AND no goals
   function isCompletelyEmpty(need: Need): boolean {
     return need.need_text.trim() === '' && need.goals.length === 0;
   }

   // ❌ WRONG: "completely empty" ignores attached goals — invalid items silently pass
   function isCompletelyEmpty(need: Need): boolean {
     return need.need_text.trim() === '';  // goals are ignored; partially-filled items slip through
   }
   ```

4. **Test all validation paths — including the specific case of "goals added but need_text empty":**
   ```typescript
   it('blocks save when need_text is empty but goals exist', async () => {
     const needs = [{ need_text: '', goals: [{ goal_text: 'some goal' }] }];
     const result = await runSave(needs);
     expect(result).toBe(false);
     expect(mockFetch).not.toHaveBeenCalledWith(expect.stringContaining('/api/care-plan2/'), expect.anything());
     expect(screen.getByRole('alert')).toHaveTextContent('課題（ニーズ）は必須');
   });

   it('allows save when need_text is empty AND goals=0 (completely empty → excluded)', async () => {
     const needs = [{ need_text: '', goals: [] }];
     const result = await runSave(needs);
     expect(result).toBe(true);  // completely empty need is silently excluded, not an error
   });
   ```

---

# Part 88: Edit-Mode-Only Inputs MUST Be Replaced With `<p>` (or `<span>`) Elements in View Mode (MANDATORY — Ticket #2236)

> 🔴 **Ticket #2236:** Plan 3's weekly schedule grid cells (hourly activity inputs for each day of the week) were rendered as `<input>` elements in BOTH view mode and edit mode. The only difference between the two modes was whether 編集/削除 or 保存/キャンセル appeared in the header. Users could accidentally type into the grid in view mode; those changes were silently discarded on navigation because no Save button was available. The `週単位以外のサービス` field on the same page correctly showed as a read-only `<p>` in view mode — the inconsistency came from the grid cells not following the same pattern.

**Root cause:** The `isEditing` flag controlled button visibility but not element type. Both modes rendered `<input readOnly={!isEditing}>` — a `readOnly` attribute does not change the visual appearance or prevent confusing interactions.

**MANDATORY:**

1. **In view mode (`isEditing === false`), render display elements (`<p>`, `<span>`, `<div>`) instead of `<input>` / `<textarea>`.** Apply the same pattern consistently across all fields in the same component:
   ```tsx
   // ✅ CORRECT: conditionally render display vs input based on isEditing
   {isEditing ? (
     <input
       data-testid={`dailyActivityInput-${time}`}
       value={cell.value}
       onChange={e => updateCell(time, e.target.value)}
     />
   ) : (
     <p
       data-testid={`dailyActivityView-${time}`}
       className={styles.dailyView}
     >
       {cell.value}
     </p>
   )}

   // ❌ WRONG: readOnly input looks interactive and confuses users in view mode
   <input
     data-testid={`dailyActivityInput-${time}`}
     value={cell.value}
     readOnly={!isEditing}
     onChange={isEditing ? e => updateCell(time, e.target.value) : undefined}
   />
   ```

2. **When fixing one field, audit every other field in the same component** and apply the same pattern. A component with one read-only `<p>` and remaining `<input readOnly>` has an inconsistency that will confuse users and reviewers:
   ```bash
   # Find all input/textarea in the component — check each one has a view-mode equivalent
   grep -n "<input\|<textarea" src/components/care-plan/Plan3Section.tsx
   ```

3. **Update test assertions when switching from `readOnly` input to `<p>`** — the testid changes from `*Input` to `*View`, and the assertion changes from `toHaveAttribute('readonly')` to `toBeInTheDocument()` + content check:
   ```typescript
   // ✅ CORRECT after fix
   it('shows read-only paragraph in view mode', () => {
     render(<Plan3Section isEditing={false} data={mockData} />);
     expect(screen.getByTestId('dailyActivityView-04:00')).toBeInTheDocument();
     expect(screen.queryByTestId('dailyActivityInput-04:00')).not.toBeInTheDocument();
   });

   // ❌ OLD test (before fix) — readOnly check is insufficient
   it('input is readonly in view mode', () => {
     render(<Plan3Section isEditing={false} data={mockData} />);
     expect(screen.getByTestId('dailyActivityInput-04:00')).toHaveAttribute('readonly');
   });
   ```

4. **Add a CSS class for the display element** that matches the cell dimensions so the layout doesn't shift between view and edit mode:
   ```css
   /* Plan3Section.module.css */
   .dailyView {
     display: flex;
     align-items: flex-start;
     min-height: var(--row-height, 40px);
     overflow: hidden;
     text-overflow: ellipsis;
     white-space: pre-wrap;
     padding: 2px 4px;
   }
   ```

---

# Part 90: In-Page Tab Switching MUST Use Callback Props — Never `<Link href>` (MANDATORY — Ticket #2266)

> 🔴 **Ticket #2266:** `AssessmentSection.tsx` had a "面談記録から作成" button with `href="/interviews/new?elderly_person_id=325"`. The `/interviews/new` page was deleted in a prior ticket. Next.js **prefetches all `<Link>` elements** on mount — so this broken link generated two 404 console errors every time ANY tab on the elderly detail page loaded (including tabs where the アセスメント section wasn't even visible). The user-reported symptom was 404 errors in DevTools, but the root cause was a dead `href` left behind after a page deletion.

**MANDATORY:**

1. **When deleting a page or route, grep ALL `<Link href>` and `<a href>` references to that path and update them before committing:**
   ```bash
   grep -rn 'href.*\/interviews\/new\|href.*\/the-deleted-path' src/
   ```
   A `<Link>` that points to a non-existent route is silent at compile time but **prefetched by Next.js at runtime, generating 404 errors in the browser console** even when the user never clicks the link.

2. **In-page tab switching MUST use a callback prop — NOT `<Link href>` or `router.push()`.**
   - If a child component needs to switch to a different tab within the same parent page, the parent passes an `onGoToXxxTab?: () => void` callback.
   - The child calls the callback in an `onClick` handler on a `<button>` element — no `href`, no `<Link>`.
   - The parent's tab-switching logic stays centralized (e.g., `switchTab(1)`), and the child has no dependency on routing.

   ```tsx
   // ✅ CORRECT — child component
   interface Props {
     onGoToInterviewTab?: () => void;
   }
   export function AssessmentSection({ onGoToInterviewTab }: Props) {
     return (
       <button
         data-testid="assessmentEmptyFromInterviewButton"
         onClick={onGoToInterviewTab}
       >
         面談記録から作成
       </button>
     );
   }

   // ✅ CORRECT — parent component
   <AssessmentSection onGoToInterviewTab={() => switchTab(1)} />

   // ❌ WRONG — creates a cross-page navigation link for what is actually in-page state change
   <Link href={`/interviews/new?elderly_person_id=${id}`}>面談記録から作成</Link>
   ```

3. **The distinction:**
   - `<Link href="/other-page">` = cross-page navigation. Only use when the target URL is a real, existing Next.js page.
   - Tab switching = in-page state change. Use `onClick` + callback prop. No URL change (unless you intentionally want `?tab=` in the URL — see Part 89).

4. **Regression test pattern:**
   ```typescript
   it('面談記録から作成 button calls onGoToInterviewTab instead of navigating', () => {
     const onGoToInterviewTab = jest.fn();
     render(<AssessmentSection onGoToInterviewTab={onGoToInterviewTab} isEmpty />);
     const btn = screen.getByTestId('assessmentEmptyFromInterviewButton');
     expect(btn.tagName).toBe('BUTTON');           // must be <button>, not <a>
     expect(btn).not.toHaveAttribute('href');       // no href — prevents Next.js prefetch
     fireEvent.click(btn);
     expect(onGoToInterviewTab).toHaveBeenCalledTimes(1);
   });
   ```

---

# Part 89: Internal Navigation Links That Target a Specific Tab MUST Include the `?tab=` Parameter, and Tab State MUST Sync From URL via `useEffect` (MANDATORY — Ticket #2232)

> 🔴 **Ticket #2232:** The ケアプラン gate screen shows a green '基本情報・認定情報を入力する' button. Its `href` was set to `/elderly/${userId}` — the same URL the user was already on. Clicking it triggered a same-URL Next.js client navigation, which does NOT reset active tab state (no remount, no `useEffect` re-run), so the active tab stayed on ケアプラン. The user had no way to reach the 保険情報 tab from this CTA and had to click the tab manually.
>
> Additionally, the page's `activeTab` was initialized from `searchParams.get('tab')` on mount only. When a same-page navigation changed `?tab=insurance-info` in the URL, the `useEffect` dependency on `tabParam` was missing, so the state never updated.

**MANDATORY:**

1. **All internal links that navigate to a specific tab MUST include the `?tab=` parameter:**
   ```tsx
   // ✅ CORRECT: includes the target tab parameter
   <a href={`/elderly/${userId}?tab=insurance-info`} className={styles.carePlanAccessGateLink}>
     基本情報・認定情報を入力する
   </a>

   // ❌ WRONG: same-URL navigation — tab does not change
   <a href={`/elderly/${userId}`} className={styles.carePlanAccessGateLink}>
     基本情報・認定情報を入力する
   </a>
   ```

2. **The page component MUST sync `activeTab` state from the URL `?tab=` parameter via `useEffect`**, so that same-page navigations (where the component does NOT remount) update the visible tab:
   ```tsx
   // ✅ CORRECT: useEffect syncs tab state whenever the URL param changes
   const searchParams = useSearchParams();
   const tabParam = searchParams.get('tab');
   const [activeTab, setActiveTab] = useState(() => resolveTabParam(tabParam));

   useEffect(() => {
     const idx = resolveTabParam(tabParam);
     setActiveTab(idx);
   }, [tabParam]);  // ← re-runs whenever ?tab= changes in the URL

   function resolveTabParam(tab: string | null): number {
     switch (tab) {
       case 'insurance-info': return 0;
       case 'care-plan':      return 1;
       default:               return 0;
     }
   }

   // ❌ WRONG: activeTab never updates on same-page navigation
   const [activeTab, setActiveTab] = useState(() => resolveTabParam(searchParams.get('tab')));
   // no useEffect([tabParam]) → tab stays the same when ?tab= changes without remount
   ```

3. **Use `router.push` (not `<a href>`) for tab navigation within the same page** when you need browser history entries; use `router.replace` when you do not want back-button to return to the previous tab:
   ```tsx
   // Programmatic tab switch — adds a history entry
   function switchTab(idx: number) {
     const label = ['insurance-info', 'care-plan'][idx];
     router.push(`/elderly/${userId}?tab=${label}`);
   }
   ```

4. **Extract `resolveTabParam` as a named, exported function** so it can be unit-tested independently:
   ```typescript
   export function resolveTabParam(tab: string | null): number {
     const MAP: Record<string, number> = { 'insurance-info': 0, 'care-plan': 1 };
     return MAP[tab ?? ''] ?? 0;
   }
   ```

5. **Regression tests:**
   ```typescript
   it('gate button href includes ?tab=insurance-info', () => {
     render(<CarePlanTab userId={42} missingFields={['生年月日']} />);
     const link = screen.getByTestId('carePlanAccessGateLink');
     expect(link).toHaveAttribute('href', expect.stringContaining('?tab=insurance-info'));
   });

   it('activeTab updates when searchParams.tab changes without remount', async () => {
     const { rerender } = render(<ElderlyDetailPage params={{ id: '1' }} searchParams={{ tab: 'care-plan' }} />);
     expect(screen.getByTestId('tab-1')).toHaveAttribute('aria-selected', 'true');
     rerender(<ElderlyDetailPage params={{ id: '1' }} searchParams={{ tab: 'insurance-info' }} />);
     await waitFor(() => {
       expect(screen.getByTestId('tab-0')).toHaveAttribute('aria-selected', 'true');
     });
   });
   ```

---

# Part 91: Reuse Shared CSS Module Classes Across Components in the Same Feature (MANDATORY — Tickets #2263, #2273)

> 🔴 **Ticket #2263:** `InterviewSection.tsx` wrapped its content in a `<section>` with class `detailStyles.interviewsSection` — a component-specific class that applied different background/border/radius/padding than the `infoCard` class used by every other tab (保険情報, ケアプラン, etc.). The fix was a one-line change: replace `detailStyles.interviewsSection` with `detailStyles.infoCard`. No new CSS was needed.
>
> 🔴 **Ticket #2273:** The same `InterviewSection.tsx` used `styles.iconButton` (from `Tabs.module.css`) for its Edit button and `${styles.iconButton} ${styles.deleteButton}` for its Delete button — making them smaller and red-bordered, unlike the same buttons in every other section. The fix: replace with `detailStyles.editButton` and `detailStyles.cancelButton` (from `detail.module.css`), the canonical classes already used project-wide.

**MANDATORY:**

1. **Before adding a new CSS class for a card container, button, or other shared UI pattern, search for an existing class in shared modules** (e.g., `detail.module.css`, `globals.css`, `layout.module.css`):
   ```bash
   grep -rn 'infoCard\|editButton\|cancelButton\|sectionCard' src/app/ src/components/
   ```
   If a class already achieves the same visual result (same background, border, padding, radius), import and use that class — do NOT define a new class with the same values.

2. **For card containers:** The canonical outer-card class for feature sections (used across all tabs of a multi-tab detail page) is typically `infoCard` in the shared `detail.module.css`. New components added to the same page MUST import `detail.module.css` and use `detailStyles.infoCard` as their outer wrapper class.

3. **For interactive buttons (Edit / Delete / Cancel) within detail/list views:** Use the project's established button-class reference (typically `editButton`, `cancelButton` from `detail.module.css`). Do NOT reach for a visually different class from an unrelated module (e.g., `iconButton` from `Tabs.module.css`) — this creates cross-component visual inconsistency.

4. **Check the existing pattern before creating a new component:**
   ```bash
   # Find which CSS module classes are applied to the same-type element in sibling components
   grep -n 'className.*infoCard\|className.*editButton\|className.*cancelButton' \
     src/components/elderly/*.tsx
   ```
   Apply the same class. Visual consistency in a multi-component feature area is not a design decision — it is a correctness requirement.

5. **Regression safeguard:** After adding a new section component to a multi-tab page, visually confirm that its outer card matches all sibling section cards. If a shared `data-testid` convention exists, add a test:
   ```typescript
   it('interviewSection outer card uses infoCard class', () => {
     render(<InterviewSection ... />);
     const section = screen.getByTestId('interviewSection');
     expect(section.className).toMatch(/infoCard/);
   });
   ```

---

# Part 92: Flexbox Vertical Alignment — Use `align-items: center`, Not `align-items: start` + `padding-top` Compensation (MANDATORY — Ticket #2255)

> 🔴 **Ticket #2255:** `detail.module.css` had `.plan1Field { align-items: start }` with companion rules `.plan1FieldLabel { padding-top: 6px }` and `.plan1ReadOnlyValue { padding-top: 6px }`. This was an attempt to "visually center" single-line label–value pairs by nudging the content down with padding. The fix was `align-items: center` + removing the `padding-top: 6px` overrides. The fragile compensation pattern was also replicated in `AssessmentSection.module.css` (`.fieldRow`).

**MANDATORY:**

1. **Never use `align-items: start` (or `flex-start`) + `padding-top` to fake vertical centering.** This is a fragile pattern: the padding must be manually re-tuned whenever font size, line height, or element height changes, and breaks as soon as content wraps to multiple lines.

   ```css
   /* ❌ WRONG — faking vertical center with padding offset */
   .fieldRow {
     display: flex;
     align-items: start;
   }
   .fieldRow > label {
     padding-top: 6px;   /* fragile offset */
   }
   .fieldRow > .value {
     padding-top: 6px;   /* duplicated fragile offset */
   }

   /* ✅ CORRECT — single declaration on the row container */
   .fieldRow {
     display: flex;
     align-items: center;
   }
   /* No padding-top needed on children */
   ```

2. **For date/number cells where the text must not wrap:** Add `white-space: nowrap` to the cell or value element — not just on the container. Date strings like "2024年 4月 1日" can break across lines in narrow cells when `white-space` is not set.
   ```css
   .dateCell {
     white-space: nowrap;
   }
   ```

3. **When fixing one component's `align-items` bug, grep for the same pattern across all CSS modules in the same feature area** — the pattern tends to be copied:
   ```bash
   grep -rn 'align-items.*start\|align-items.*flex-start' src/components/elderly/ src/app/elderly/
   ```
   Fix all occurrences together in the same ticket.

4. **`align-items: start` is correct for multi-line content** (e.g., a label next to a multi-paragraph text area) where top-aligning the label is intentional. The anti-pattern is using it for single-line label–value pairs and then compensating with padding.

---

# Part 93: Post-CREATE Navigation MUST Go to the Newly Created Record's Detail View — Never to the List (MANDATORY — Tickets #2285, #2287)

> 🔴 **Ticket #2287:** After a successful POST to create an interview record, the UI navigated back to the list. The user had to find and click the new record manually to open its detail view.
>
> 🔴 **Ticket #2285:** Same bug in `CareConferenceSection` — POST success called `setMode('list')`, sending the user to the list instead of the newly created record's detail view.

**Root cause:** The POST success handler discarded the API response `id` and called `setMode('list')`, treating create the same as cancel. The response body always contains the created row's `id`, but it was never read.

**MANDATORY:**

1. **After a successful POST (create), always extract the new `id` from the response body and navigate to that record's detail view.** Never call `setMode('list')` on create success:
   ```typescript
   // ✅ CORRECT: read id from response, open detail view
   async function handleCreate(payload: CreatePayload) {
     const res = await fetch('/api/interviews', { method: 'POST', body: JSON.stringify(payload) });
     if (!res.ok) { setError('作成に失敗しました'); return; }
     const json = await res.json();
     const newId = json.item?.id ?? json.id;  // support both { item: { id } } and { id }
     if (newId) {
       setSelectedId(newId);
       await loadDetail(newId);
       setMode('detail');  // ← open the newly created record
     } else {
       setMode('list');    // ← fallback only when id is unavailable
     }
   }

   // ❌ WRONG: discards the new id; always goes to list
   async function handleCreate(payload: CreatePayload) {
     await fetch('/api/interviews', { method: 'POST', body: JSON.stringify(payload) });
     setMode('list');  // ← user must find the new record themselves
   }
   ```

2. **After a successful PUT (edit/update), navigate to that record's detail view using the pre-edit id.** The editing id is available before the PUT fires — capture it in a local variable so it is not lost when state is cleared:
   ```typescript
   // ✅ CORRECT: preserve id before state clear; open detail after save
   async function handleUpdate(payload: UpdatePayload) {
     const targetId = editingId;  // ← capture before any state mutation
     const res = await fetch(`/api/interviews/${targetId}`, { method: 'PUT', body: JSON.stringify(payload) });
     if (!res.ok) { setError('更新に失敗しました'); return; }
     setEditingId(null);           // clear editing state after capture
     await loadDetail(targetId);
     setMode('detail');            // ← back to the same record's detail view
   }

   // ❌ WRONG: clears editingId before opening detail — id is lost
   async function handleUpdate(payload: UpdatePayload) {
     await fetch(`/api/interviews/${editingId}`, { method: 'PUT', body: JSON.stringify(payload) });
     setEditingId(null);
     setMode('list');  // ← goes to list; user has to find the record again
   }
   ```

3. **The API route MUST return the created row's `id`** in the response (see also Part 0 — "Re-SELECT the row after INSERT"). A route that returns `{ ok: true }` forces the client to do a follow-up GET just to find the id.

4. **Tests must assert that create/edit navigates to detail, not list:**
   ```typescript
   it('opens detail view after create, not list', async () => {
     server.use(
       rest.post('/api/interviews', (_, res, ctx) => res(ctx.json({ id: 99, content: '...' }))),
       rest.get('/api/interviews/99', (_, res, ctx) => res(ctx.json({ id: 99, content: 'saved content' }))),
     );
     render(<InterviewSection elderlyId={1} />);
     await userEvent.click(screen.getByTestId('newInterviewButton'));
     // fill form...
     await userEvent.click(screen.getByTestId('createButton'));
     // detail view for the new record should be visible; list should be gone
     await screen.findByTestId('interviewDetailView');
     expect(screen.queryByTestId('elderlyInterviewsList')).not.toBeInTheDocument();
   });
   ```

---

# Part 94: Gate Conditions MUST Be Validated BEFORE Calling Expensive APIs — Do Not Start an Irreversible Operation If Its Result Cannot Be Used (MANDATORY — Ticket #2289)

> 🔴 **Ticket #2289:** The AI reflection flow (`POST /api/care-plans/reflect-from-interview`) was called regardless of whether the care plan editor could open afterward. The editor requires 基本情報・認定情報 (address + certification info) to be present. When those were missing, the API call returned 200 OK, the tab switched to ケアプラン, and the gate message appeared — but the AI-generated values were silently discarded because the editor never opened. The user had to fill in the missing info and repeat the entire AI generation from scratch.

**Root cause:** The gate check ran at render time (when the editor tried to open), not before the POST. The AI call was issued unconditionally, wasting the round-trip and destroying the output.

**MANDATORY:**

1. **Check every prerequisite / gate condition BEFORE starting an expensive or irreversible API call.** If the result cannot be consumed because a required condition is unmet, block the action immediately with a clear user message — do not start the API call:
   ```typescript
   // ✅ CORRECT: pre-flight gate check before AI API call
   async function handleAiReflect() {
     // Validate gate conditions first — before any network call
     const missingFields = getMissingRequiredFields(elderlyPerson);
     if (missingFields.length > 0) {
       setError(
         `ケアプランを作成するには基本情報・認定情報を先に入力してください（未入力: ${missingFields.join('・')}）。`
       );
       return;  // ← never starts the AI call
     }

     setReflecting(true);
     try {
       const res = await fetch('/api/care-plans/reflect-from-interview', { method: 'POST', body: JSON.stringify(payload) });
       if (!res.ok) throw new Error('反映に失敗しました');
       const data = await res.json();
       openCarePlanEditor(data);  // gate is satisfied — editor will open
     } finally {
       setReflecting(false);
     }
   }

   // ❌ WRONG: calls AI first; gate check runs later at render time; output is discarded
   async function handleAiReflect() {
     setReflecting(true);
     const res = await fetch('/api/care-plans/reflect-from-interview', { method: 'POST', ... });
     setReflecting(false);
     setActiveTab('carePlan');  // switches tab; editor gate now fires; AI output lost
   }
   ```

2. **"Expensive" means any call whose result is lost if a subsequent step fails.** This includes: AI generation (token cost + latency), file upload, payment processing, third-party API with rate limits, or any multi-step wizard where step N has no retry if step N+1 fails.

3. **If a gate condition becomes unsatisfied AFTER the API call returns (race condition), preserve the generated output** — show it in a staging area or recoverable state so the user is not forced to repeat the call. Silent discard is never acceptable.

4. **Tests must assert that the API is NOT called when gate conditions fail:**
   ```typescript
   it('does not call AI API when required fields are missing', async () => {
     const mockFetch = jest.fn().mockResolvedValue({ ok: true, json: async () => ({}) });
     global.fetch = mockFetch;
     render(<InterviewSection elderlyPerson={{ address: null, certDate: null }} />);
     await userEvent.click(screen.getByTestId('reflectButton'));
     await userEvent.click(screen.getByTestId('aiReflectButton'));
     expect(mockFetch).not.toHaveBeenCalledWith(
       expect.stringContaining('/api/care-plans/reflect-from-interview'),
       expect.anything()
     );
     expect(screen.getByRole('alert')).toHaveTextContent('基本情報・認定情報を先に入力');
   });
   ```

---

# Part 95: Every Field That Appears in Create Mode MUST Also Appear in Edit Mode and Detail View — No Mode Silences a Field (MANDATORY — Tickets #2278, #2279)

> 🔴 **Ticket #2278:** The `InterviewSection` create flow added a `summary` (要約) textarea and a `要約生成` generation button. The detail (read) view never rendered the `summary` field — the data was saved to the DB but invisible after saving.
>
> 🔴 **Ticket #2279:** The edit mode (`editMode` branch of `InterviewForm`) also lacked the summary section. Users could not view, edit, or regenerate an existing summary.

**Root cause:** The summary section was implemented in the create path and the API/DB layer, but the create path and edit/detail paths share different render branches that were independently maintained. Adding a field to one branch without auditing all branches is a routine source of "data saved but never shown" bugs.

**MANDATORY:**

1. **When you add a new field to the create flow, immediately audit and update both the edit mode and the detail/read view in the same ticket:**
   - Create mode (`mode === 'create'` / `editMode === false`): input + any generation button
   - Edit mode (`mode === 'edit'` / `editMode === true`): input pre-filled with existing value + generation button
   - Detail/read mode (`mode === 'detail'`): rendered value (no input, no generation)

2. **Checklist — for every new field `foo`:**
   - [ ] `POST` body includes `foo`
   - [ ] `PUT` body includes `foo` (edit save)
   - [ ] `GET` response returns `foo`
   - [ ] Create form renders the `foo` input
   - [ ] Edit form renders the `foo` input pre-filled with `detail.foo ?? ''`
   - [ ] Detail view renders `detail.foo`
   - [ ] Test covers each of the three render modes

3. **Prop-gated sub-sections (e.g., `enableSummary`) MUST be passed in ALL modes that should show the feature.** If the create form passes `enableSummary={true}` but the edit form omits `enableSummary`, the section is silently absent in edit mode even though the component supports it:
   ```typescript
   // ✅ CORRECT: enableSummary passed in both create and edit modes
   {mode === 'edit' ? (
     <InterviewForm
       editMode
       enableSummary   // ← MUST be present; without it, summary section is hidden
       initial={{ ..., summary: detail.summary ?? '' }}
       onUpdate={handleUpdate}
     />
   ) : (
     <InterviewForm
       enableSummary
       initial={{ ..., summary: '' }}
       onCreate={handleCreate}
     />
   )}

   // ❌ WRONG: enableSummary omitted in edit mode — summary section never shows
   {mode === 'edit' ? (
     <InterviewForm editMode initial={{ content: detail.content }} onUpdate={handleUpdate} />
   ) : ...}
   ```

4. **Tests must cover all three modes for every significant field:**
   ```typescript
   describe('summary field across modes', () => {
     it('shows summary textarea in create mode', () => { /* ... */ });
     it('pre-fills summary in edit mode', () => {
       render(<InterviewSection mode="edit" detail={{ summary: '既存要約' }} />);
       expect(screen.getByTestId('summaryTextarea')).toHaveValue('既存要約');
     });
     it('renders summary in detail/read mode', () => {
       render(<InterviewSection mode="detail" detail={{ summary: '保存済み要約' }} />);
       expect(screen.getByTestId('summaryView')).toHaveTextContent('保存済み要約');
     });
   });
   ```

---

# Part 96: Table Row Click Handlers MUST Use mouseDown/mouseUp Distance Threshold — Not onClick — To Prevent False Triggers During Viewport Resize (MANDATORY — Ticket #2282)

> 🔴 **Ticket #2282:** `PlanListView`'s `<tr onClick>` fired unintentionally when the DevTools responsive-mode handle was dragged near the 768px breakpoint. At that breakpoint, `detail.module.css` and `PlanListView.module.css` both applied `display: block; width: 100%` to the `<tr>`, expanding its hit area to fill the viewport. The DevTools mousedown + mouseup from the resize drag landed on this enlarged `<tr>`, so the browser interpreted it as a click and navigated to the detail page.

**Root cause:** `onClick` fires whenever mousedown and mouseup occur on the same element regardless of how far the pointer moved between them. A viewport-resize gesture — which is not a user intent to click — can still satisfy this condition when the target element expands to cover the resize handle.

**MANDATORY:**

1. **For `<tr>` (and any other large interactive element) that navigates on click, replace `onClick` with `onMouseDown` / `onMouseUp` and reject the event if the pointer moved more than 5px:**
   ```typescript
   // ✅ CORRECT: drag-resistant row click
   function PlanListView({ plans, onRowClick }: Props) {
     const pointerDownPos = useRef<{ x: number; y: number } | null>(null);

     return (
       <table>
         <tbody>
           {plans.map(r => (
             <tr
               key={r.id}
               onMouseDown={e => { pointerDownPos.current = { x: e.clientX, y: e.clientY }; }}
               onMouseUp={e => {
                 const down = pointerDownPos.current;
                 if (down) {
                   const dist = Math.hypot(e.clientX - down.x, e.clientY - down.y);
                   if (dist <= 5) onRowClick(r);
                 }
                 pointerDownPos.current = null;
               }}
             >
               {/* cells */}
             </tr>
           ))}
         </tbody>
       </table>
     );
   }

   // ❌ WRONG: onClick fires on viewport-resize drags that happen to land on the row
   <tr onClick={() => onRowClick(r)}>
   ```

2. **Threshold rationale:** ≤ 5px = genuine click or mobile tap. DevTools resize drags move tens to hundreds of pixels — always above threshold. CSS breakpoint transitions (which expand the `<tr>` hit area) happen at the same moment as the resize drag, so the enlarged target catches the very drag that caused the expansion.

3. **Tests: verify both click (≤5px) and drag (>5px) paths:**
   ```typescript
   it('calls onRowClick for a same-position mouseDown/mouseUp', async () => {
     const onRowClick = jest.fn();
     render(<PlanListView plans={[{ id: 1, title: 'Plan A' }]} onRowClick={onRowClick} />);
     const row = screen.getAllByRole('row')[1]; // first data row
     fireEvent.mouseDown(row, { clientX: 100, clientY: 100 });
     fireEvent.mouseUp(row, { clientX: 101, clientY: 100 });  // 1px — within threshold
     expect(onRowClick).toHaveBeenCalledWith({ id: 1, title: 'Plan A' });
   });

   it('does NOT call onRowClick for a drag (>5px)', async () => {
     const onRowClick = jest.fn();
     render(<PlanListView plans={[{ id: 1 }]} onRowClick={onRowClick} />);
     const row = screen.getAllByRole('row')[1];
     fireEvent.mouseDown(row, { clientX: 100, clientY: 100 });
     fireEvent.mouseUp(row, { clientX: 160, clientY: 100 });  // 60px — drag
     expect(onRowClick).not.toHaveBeenCalled();
   });

   it('does NOT call onRowClick when mouseUp fires without a preceding mouseDown', () => {
     const onRowClick = jest.fn();
     render(<PlanListView plans={[{ id: 1 }]} onRowClick={onRowClick} />);
     fireEvent.mouseUp(screen.getAllByRole('row')[1], { clientX: 100, clientY: 100 });
     expect(onRowClick).not.toHaveBeenCalled();
   });
   ```


---

# Part 97: Optimistic Updates MUST Be Applied to ALL State Slices That Display the Changed Data — Never Just the Primary One (MANDATORY — Ticket #2300)

> 🔴 **Ticket #2300:** A dashboard had two widgets reading from the same payment: a **todo checklist** (`monthPayments` state) and an **upcoming payments** widget (`upcomingPayments` state). Clicking "완료 처리" called `PATCH /api/payments/:id` and immediately removed the item from `monthPayments` (correct optimistic update). But `upcomingPayments` was never updated — it still showed the same payment with its D-day tag. The two widgets fell out of sync; users had to do a full page reload to reconcile them.

**Root cause:** When the same logical entity is displayed in two or more independent state slices on the same page, an optimistic update that only touches the primary slice leaves sibling slices stale.

**MANDATORY:**

1. **Before implementing an action handler, list every state slice on the page that holds or derives data from the entity being mutated.** Update ALL of them together in the same handler, not just the one whose component owns the button:
   ```typescript
   // ✅ CORRECT: paid toggle updates BOTH affected state slices atomically
   async function handleToggleIsPaid(paymentId: number, newPaid: boolean) {
     // Save previous values for rollback
     const prevMonth = monthPayments;
     const prevUpcoming = upcomingPayments;

     // Optimistic update — both slices together
     if (newPaid) {
       setMonthPayments(prev => prev.map(p => p.id === paymentId ? { ...p, is_paid: true } : p));
       setUpcomingPayments(prev => prev.filter(p => p.id !== paymentId));  // ← also update sibling
     } else {
       setMonthPayments(prev => prev.map(p => p.id === paymentId ? { ...p, is_paid: false } : p));
       // When unmarking paid, re-fetch upcoming from server to respect top-5 sort order
     }

     try {
       await fetch(`/api/payments/${paymentId}`, {
         method: 'PATCH', body: JSON.stringify({ is_paid: newPaid }),
       });
       if (!newPaid) {
         // Server-side sort may change the upcoming list — refresh it
         const data = await fetch('/api/payments/upcoming').then(r => r.json());
         setUpcomingPayments(data);
       }
     } catch {
       // Rollback BOTH slices on failure
       setMonthPayments(prevMonth);
       setUpcomingPayments(prevUpcoming);
     }
   }

   // ❌ WRONG: only the primary slice is updated; sibling stays stale
   async function handleToggleIsPaid(paymentId: number, newPaid: boolean) {
     setMonthPayments(prev => prev.map(p => p.id === paymentId ? { ...p, is_paid: newPaid } : p));
     await fetch(`/api/payments/${paymentId}`, { method: 'PATCH', body: JSON.stringify({ is_paid: newPaid }) });
     // upcomingPayments never touched → widget shows stale data
   }
   ```

2. **Rollback MUST undo ALL optimistic updates when the API call fails** — not just the primary slice. Capture the previous values of every affected slice before mutating any of them.

3. **Regression tests MUST assert cross-widget consistency without a page reload:**
   ```typescript
   it('marks paid: removes from both todo list and upcoming payments widget', async () => {
     render(<Dashboard />);
     // Assert payment appears in both widgets initially
     expect(screen.getByTestId('todo-payment-99')).toBeInTheDocument();
     expect(screen.getByTestId('upcoming-payment-99')).toBeInTheDocument();

     await userEvent.click(screen.getByTestId('toggle-paid-99'));

     // Both widgets must update without page reload
     expect(screen.queryByTestId('todo-payment-99')).not.toBeInTheDocument();
     expect(screen.queryByTestId('upcoming-payment-99')).not.toBeInTheDocument();
   });

   it('rolls back BOTH widgets when PATCH fails', async () => {
     server.use(rest.patch('/api/payments/99', (_, res, ctx) => res(ctx.status(500))));
     render(<Dashboard />);
     await userEvent.click(screen.getByTestId('toggle-paid-99'));
     // Both slices restored after failure
     expect(screen.getByTestId('todo-payment-99')).toBeInTheDocument();
     expect(screen.getByTestId('upcoming-payment-99')).toBeInTheDocument();
   });
   ```

---

# Part 98: Popovers and Dropdowns Near the Viewport Bottom MUST Open Upward When Space Below Is Insufficient (MANDATORY — Ticket #2299)

> 🔴 **Ticket #2299:** A mini calendar popover always opened downward from the clicked date cell. When dates fell in the last rows of the calendar, the popover extended beyond the viewport bottom and was hidden behind a fixed bottom navigation bar (height ~60px). Payment details at y=720–739 were completely obscured — users could not see or interact with them.

**MANDATORY:**

1. **Before rendering a popover or dropdown, calculate the available space below the trigger** and compare it to a minimum threshold. Open upward if space is insufficient:
   ```typescript
   // ✅ CORRECT: direction-aware popover
   function handleDateClick(e: React.MouseEvent<HTMLElement>, date: string) {
     const rect = (e.currentTarget as HTMLElement).getBoundingClientRect();
     const BOTTOM_NAV_HEIGHT = 60;  // height of any fixed bottom bar
     const MIN_POPOVER_HEIGHT = 80; // estimated minimum height needed
     const spaceBelow = window.innerHeight - BOTTOM_NAV_HEIGHT - rect.bottom;
     const direction: 'up' | 'down' = spaceBelow < MIN_POPOVER_HEIGHT ? 'up' : 'down';
     setPopoverDirection(direction);
     setSelectedDate(date);
   }
   ```
   ```tsx
   {/* ✅ CORRECT: CSS class or data attribute drives direction */}
   <div
     className={styles.calendarPopover}
     data-direction={popoverDirection}
     data-testid="datePaymentPopover"
   >
     {/* popover content */}
   </div>
   ```
   ```css
   /* ✅ CORRECT: direction-conditional positioning */
   .calendarPopover[data-direction="down"] {
     top: 100%;
     margin-top: 12px;
   }
   .calendarPopover[data-direction="up"] {
     bottom: 100%;
     margin-bottom: 12px;
   }
   ```

2. **Account for ALL fixed-position chrome at the viewport bottom** (bottom navigation bar, cookie banners, floating toolbars). Measure their actual height rather than hardcoding 0.

3. **Also check space above** — if the trigger is near the top of the viewport, an upward popover can overflow the top. Add a dual guard: if neither direction has enough space, prefer down (or constrain the popover height with `max-height` + `overflow-y: auto`).

4. **Regression tests must assert correct direction for both cases:**
   ```typescript
   it('opens downward when there is enough space below', () => {
     // Trigger element near top: plenty of space below
     jest.spyOn(Element.prototype, 'getBoundingClientRect')
       .mockReturnValue({ bottom: 220, top: 180 } as DOMRect);
     Object.defineProperty(window, 'innerHeight', { value: 780, configurable: true });

     render(<MiniCalendar />);
     fireEvent.click(screen.getByTestId('calendar-day-10'));
     expect(screen.getByTestId('datePaymentPopover')).toHaveAttribute('data-direction', 'down');
   });

   it('opens upward when near viewport bottom (behind fixed bottom nav)', () => {
     jest.spyOn(Element.prototype, 'getBoundingClientRect')
       .mockReturnValue({ bottom: 680, top: 640 } as DOMRect);
     Object.defineProperty(window, 'innerHeight', { value: 720, configurable: true });

     render(<MiniCalendar />);
     fireEvent.click(screen.getByTestId('calendar-day-27'));
     expect(screen.getByTestId('datePaymentPopover')).toHaveAttribute('data-direction', 'up');
   });
   ```

---

# Part 99: Fixed-Position Elements (FAB, Bottom Nav, Floating Toolbars) MUST Add Clearance Padding to Scrollable Content Areas They Overlap (MANDATORY — Ticket #2297)

> 🔴 **Ticket #2297:** A fixed-position FAB button (+) occupied x=880–936 on the right side of the viewport. The mini calendar widget extended to x=936 — the FAB exactly overlapped the Saturday column. Dates 27 and other Saturday cells in lower rows were partially or fully obscured, preventing users from clicking them.

**Root cause:** Fixed-position elements float above layout flow. When a scrollable content area extends to the same edge as a fixed element, the fixed element silently overlaps interactive content with no visual warning.

**MANDATORY:**

1. **When a fixed-position element covers an edge of the viewport, add equivalent padding or margin to ANY content container that extends to that edge:**
   ```css
   /* ✅ CORRECT: add padding-right equal to FAB width + its right offset
      FAB: width 56px + right 24px = 80px occupied space. Add 72px padding so
      calendar/content right edge stays clear. */
   .widgetFullWidth {
     padding-right: 72px;
   }

   /* Bottom nav bar (fixed, height 60px) — add margin-bottom so last content isn't hidden */
   .pageContent {
     padding-bottom: 72px;
   }
   ```

2. **Calculate the clearance from the fixed element's dimensions:**
   - Right-side FAB: clearance = `right` offset + element width (e.g. 24 + 56 = 80px → use 72–80px padding-right)
   - Bottom nav bar: clearance = nav height + breathing room (e.g. 60 + 12 = 72px padding-bottom)
   - Ensure clearance is applied at EVERY breakpoint where the fixed element is visible.

3. **Do NOT rely on the fixed element having a semi-transparent background or "fade out" to make overlap acceptable** — interactive elements (calendar date cells, buttons, links) that are covered by a fixed overlay become unclickable regardless of visual overlap degree.

4. **After adding any fixed-position element to a layout, visually inspect (or test with `getComputedStyle`) that content beneath it remains reachable:**
   - On mobile (375–390px viewport width): scroll to bottom of every scrollable container; confirm interactive elements are not behind the fixed overlay.
   - For calendar/grid components: check the last column AND last row cells at the smallest viewport.

---

# Part 100: Shared Navigation/Layout Components MUST Never Be Duplicated Inline in Page Files (MANDATORY — Ticket #2310)

> 🔴 **Ticket #2310:** The home page (`src/app/page.tsx`) contained a hardcoded inline bottom navigation bar (4 items: 홈, 항목등록, 커플, 로그아웃). A shared `<BottomNav />` component was updated to add a 📅 일정 tab. Because the home page used its own inline copy instead of importing `<BottomNav />`, the new tab never appeared on the home page — only on other pages that correctly imported the shared component.

**Root cause:** UI elements that appear on multiple pages (navigation bars, headers, footers, tab bars) were duplicated inline instead of extracted to a shared component. Any future change to the shared component silently diverges from the inline copy.

**MANDATORY:**

1. **Any navigation bar, tab bar, header, or footer that appears on more than one page MUST be implemented as a shared component and imported — never copy-pasted inline:**
   ```tsx
   // ✅ CORRECT: page imports shared BottomNav
   import BottomNav from '@/components/BottomNav';

   export default function HomePage() {
     return (
       <main>
         {/* page content */}
         <BottomNav />
       </main>
     );
   }

   // ❌ WRONG: page contains its own hardcoded navigation
   export default function HomePage() {
     return (
       <main>
         {/* page content */}
         <nav className={styles.bottomNavInner}>
           <Link href="/">홈</Link>
           <Link href="/add">항목등록</Link>
           {/* ← this duplicated copy will silently diverge from BottomNav.tsx */}
         </nav>
       </main>
     );
   }
   ```

2. **When updating a shared navigation/layout component (adding a tab, renaming a link, changing icons), immediately grep for any page that renders equivalent UI inline and replace it with the shared component:**
   ```bash
   # When editing BottomNav.tsx, search for pages that have inline navs:
   grep -rn "bottomNav\|navItem\|navIcon\|navLabel\|bottomNavInner" src/app --include="*.tsx"
   # Any hit inside a page.tsx (not inside components/) is a candidate for replacement.
   ```

3. **After replacing an inline nav with the shared component, delete the now-unused CSS classes** from the page's `.module.css` file. Unused classes (`bottomNav`, `bottomNavInner`, `navItem`, etc.) are a signal that the page once had its own duplicate.

4. **Regression test:** after replacing an inline nav, add a test asserting that the shared component renders its full set of tabs on the page (not just a subset):
   ```typescript
   it('home page renders all BottomNav tabs including schedule', async () => {
     render(<HomePage />);
     expect(screen.getByTestId('nav-home')).toBeInTheDocument();
     expect(screen.getByTestId('nav-schedule')).toBeInTheDocument();  // ← the tab that triggered this bug
   });
   ```

---

# Part 101: Action Buttons That Require a Non-Empty Selection MUST Be Disabled When the Selection List Is Empty (MANDATORY — Ticket #2306)

> 🔴 **Ticket #2306:** A dialog showed a dropdown to select a 居宅サービス計画書（第1表）. When no Plan 1 existed, the dialog displayed a message "反映できる第1表がありません" (no options). The 'AIで反映する' action button remained **enabled** — clicking it showed an inline validation error rather than being blocked at the UI level. The button's `disabled` condition was only `reflecting` (the loading flag) and did not check whether the selection list was empty.

**Root cause:** The button's `disabled` condition did not account for the prerequisite that there must be at least one item to select. When the prerequisite cannot be satisfied (empty list), the action can never succeed — the button must be disabled immediately.

**MANDATORY:**

1. **Any action button that submits/applies a value from a dropdown or list MUST be disabled when that list is empty:**
   ```tsx
   // ✅ CORRECT: disabled when list is empty, loading, or action is in progress
   <button
     data-testid="aiReflectButton"
     onClick={handleAiReflect}
     disabled={reflecting || reflectPlansLoading || reflectPlans.length === 0}
   >
     AIで反映する
   </button>

   // ❌ WRONG: only disables during the action — clickable even with nothing to select
   <button
     data-testid="aiReflectButton"
     onClick={handleAiReflect}
     disabled={reflecting}
   >
     AIで反映する
   </button>
   ```

2. **The three-part `disabled` formula for "apply/use selected item" actions:**
   ```
   disabled = isBusy || isLoadingOptions || options.length === 0
   ```
   - `isBusy`: action is in progress
   - `isLoadingOptions`: the list of options is still loading (prevents a flash where the list appears empty before data arrives)
   - `options.length === 0`: no items to select → action can never succeed

3. **Distinguish this pattern from Part 76 (save/draft buttons):** Part 76 prohibits adding content-count guards to save buttons (`disabled={!isDirty || slotCount === 0}`). This part applies specifically to buttons whose *only purpose* is to act on a selected item from a list. When the list is empty, the precondition is unmet and disabling is correct.

4. **Regression tests:**
   ```typescript
   describe('AIで反映する button state (Ticket #2306)', () => {
     it('is disabled when no plans exist', async () => {
       mockFetch.mockResolvedValueOnce({ ok: true, json: async () => [] }); // empty list
       render(<ConferenceDialog />);
       await screen.findByText('反映できる第1表がありません');
       expect(screen.getByTestId('aiReflectButton')).toBeDisabled();
     });

     it('is enabled when at least one plan exists', async () => {
       mockFetch.mockResolvedValueOnce({ ok: true, json: async () => [{ id: 1, label: '第1表 #1' }] });
       render(<ConferenceDialog />);
       await screen.findByRole('option', { name: /第1表 #1/ });
       expect(screen.getByTestId('aiReflectButton')).not.toBeDisabled();
     });
   });
   ```

---

# Part 102: Document/Window-Level Event Listeners in CSS-Hidden Tab Components MUST Be Gated on `isActive` Prop (MANDATORY — Ticket #2305)

> 🔴 **Ticket #2305:** `CarePlanTab` registered a `document`-level click capture listener to guard against unsaved navigation ("保存していない変更があります"). The tab was CSS-hidden (`hidden={active !== 4}`) — not unmounted — when the user switched to a sibling tab. The listener remained active. When the user clicked `← 一覧に戻る` (a page-level `<Link>`) from the sibling tab, the still-active guard triggered a confirm dialog even though the user had never edited the care plan.

**Root cause:** CSS-hidden components (`hidden` attribute, `display: none`, conditional `className`) stay mounted — their JavaScript continues running. A `document`/`window`-level event listener registered inside a CSS-hidden component fires on events from ANY part of the page, including other tabs.

**MANDATORY when a component registers a document/window-level event listener AND that component can be CSS-hidden:**

1. **Add an `isActive` boolean prop and gate all `document`/`window`-level listeners on it:**
   ```tsx
   // ✅ CORRECT: listener only registers when the tab is visible
   interface CarePlanTabProps {
     isActive?: boolean;   // ← NEW: passed by the parent tab switcher
     // other props...
   }

   export function CarePlanTab({ isActive = true, anyDirty, ...rest }: CarePlanTabProps) {
     useEffect(() => {
       if (!isActive) return;  // ← guard: skip listener registration when hidden

       const handleClick = (e: MouseEvent) => {
         if (anyDirty && isAnchorTag(e.target)) {
           e.preventDefault();
           if (!window.confirm('保存していない変更があります...')) return;
         }
       };
       document.addEventListener('click', handleClick, true);
       return () => document.removeEventListener('click', handleClick, true);
     }, [isActive, anyDirty]);  // ← isActive in dependency array
     // ...
   }

   // ❌ WRONG: listener runs regardless of tab visibility — fires from sibling tabs
   export function CarePlanTab({ anyDirty, ...rest }: CarePlanTabProps) {
     useEffect(() => {
       const handleClick = (e: MouseEvent) => { /* guard logic */ };
       document.addEventListener('click', handleClick, true);
       return () => document.removeEventListener('click', handleClick, true);
     }, [anyDirty]);
   }
   ```

2. **The parent that controls tab visibility MUST pass `isActive` correctly:**
   ```tsx
   // ✅ CORRECT: parent ties isActive to the active tab index
   <CarePlanTab
     isActive={activeTab === TAB_CARE_PLAN}  // only true when this tab is shown
     anyDirty={carePlanDirty}
   />
   ```

3. **This rule applies to ALL `document`/`window`-level subscriptions that implement "leave guard" behavior** — `beforeunload`, capture-phase `click`, `popstate`, router `beforeRouteLeave`, etc. They must all respect `isActive`.

4. **Prefer unmounting over CSS-hiding when a component has complex side effects** (multiple listeners, timers, subscriptions). Unmounting guarantees cleanup — CSS hiding does not. If you cannot unmount (e.g. to preserve form state), the `isActive` guard pattern is required.

5. **Regression tests:**
   ```typescript
   describe('CarePlanTab leave guard (Ticket #2305)', () => {
     it('does NOT show confirm when isActive=false, even in dirty state', () => {
       const confirmSpy = jest.spyOn(window, 'confirm');
       render(<CarePlanTab isActive={false} anyDirty={true} />);
       document.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
       expect(confirmSpy).not.toHaveBeenCalled();
     });

     it('shows confirm when isActive=true and dirty state', () => {
       const confirmSpy = jest.spyOn(window, 'confirm').mockReturnValue(false);
       render(<CarePlanTab isActive={true} anyDirty={true} />);
       document.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
       expect(confirmSpy).toHaveBeenCalledTimes(1);
     });
   });
   ```

---

# Part 103: Multi-Point Gate Validation MUST Use a Shared Function — Null Entity Data MUST Fail-Close (MANDATORY — Ticket #2326)

> 🔴 **Ticket #2326:** The "AI로 반영" (AI Reflect) feature for interview records had two gate check sites — the trigger (interview section) and the consumer (care plan tab). The trigger's gate had a `if (elderlyItem)` wrapper: when `elderlyItem` was `null` (entity fetch failed), the inner checks for birth date / address / `contract_status` were **skipped entirely**, and the gate silently passed (fail-open). The consumer's gate checked `contract_status === 'pre_contract'`; the trigger's gate did not. Result: a user whose `elderlyItem` was unavailable could start a 10–60 s AI generation that was then immediately rejected at the consumer side — "waited and got bounced."

**Root causes:**
1. **Fail-open on null data** — `if (entityData) { doChecks() }` silently passes when the entity is null instead of rejecting.
2. **Duplicated gate logic** — two different code paths implemented the same pre-conditions with different condition sets, causing drift.

**MANDATORY:**

1. **Null/unavailable required entity data MUST be treated as a gate rejection (fail-close).** If the entity object required for the check is null or unavailable, immediately block the operation — do not wrap the checks in a guard that skips them when null:
   ```typescript
   // ✅ CORRECT: null entity → fail-close at the top of the shared gate
   export function evaluateCarePlanGate(params: {
     elderlyItem: ElderlyPerson | null;
     certExists: boolean;
   }): { canCreate: boolean; missingItems: string[] } {
     const missingItems: string[] = [];

     if (!params.elderlyItem) {
       // Entity unavailable → hard reject; all downstream checks are also impossible
       missingItems.push('利用者情報');
       return { canCreate: false, missingItems };
     }

     const { elderlyItem } = params;
     if (!elderlyItem.birth_date)   missingItems.push('生年月日');
     if (!elderlyItem.address)      missingItems.push('住所');
     if (!params.certExists)        missingItems.push('認定情報');
     if (elderlyItem.contract_status === 'pre_contract') missingItems.push('契約');

     return { canCreate: missingItems.length === 0, missingItems };
   }

   // ❌ WRONG: null entity silently passes; inner checks are skipped
   if (elderlyItem) {
     if (!elderlyItem.birth_date) setError('生年月日が必要です');
     if (!elderlyItem.address)    setError('住所が必要です');
     // contract_status check is missing here — only in the consumer
   }
   // If elderlyItem is null, none of the above runs → gate passes → AI call fires
   ```

2. **When the same gate condition is checked in multiple code paths, extract it into ONE shared function** (`src/lib/<feature>Gate.ts`). Every trigger site and every consuming component must call the same function — never re-implement the condition list inline. Shared function = no drift between sites:
   ```typescript
   // src/lib/carePlanGate.ts — single source of truth
   export function evaluateCarePlanGate(params: { ... }): GateResult { /* ... */ }

   // InterviewSection.tsx (trigger)
   import { evaluateCarePlanGate } from '@/lib/carePlanGate';
   async function handleAiReflect() {
     const { canCreate, missingItems } = evaluateCarePlanGate({ elderlyItem, certExists });
     if (!canCreate) { showError(missingItems); return; }  // block AI call
     await callAiReflectApi();
   }

   // CarePlanTab.tsx (consumer — keeps its gate as safety net, same function)
   import { evaluateCarePlanGate } from '@/lib/carePlanGate';
   const { canCreate, missingItems } = evaluateCarePlanGate({ elderlyItem, certExists });
   if (!canCreate) { return <GateError missingItems={missingItems} />; }
   ```

3. **The trigger-side gate check (before the API call) is required in addition to the consumer-side safety net** — never rely solely on the consumer rejecting after the API returns. See also Part 94 (validate before expensive APIs). This Part adds the fail-close and shared-function requirements that Part 94 does not specify.

4. **Tests MUST verify the null-entity fail-close path:**
   ```typescript
   // src/test/lib/carePlanGate.test.ts
   describe('evaluateCarePlanGate', () => {
     it('rejects when elderlyItem is null (fail-close)', () => {
       const result = evaluateCarePlanGate({ elderlyItem: null, certExists: true });
       expect(result.canCreate).toBe(false);
       expect(result.missingItems).toContain('利用者情報');
     });

     it('rejects pre_contract status', () => {
       const result = evaluateCarePlanGate({
         elderlyItem: { birth_date: '1940-01-01', address: '東京', contract_status: 'pre_contract' },
         certExists: true,
       });
       expect(result.canCreate).toBe(false);
     });

     it('passes when all conditions are met', () => {
       const result = evaluateCarePlanGate({
         elderlyItem: { birth_date: '1940-01-01', address: '東京', contract_status: 'active' },
         certExists: true,
       });
       expect(result.canCreate).toBe(true);
       expect(result.missingItems).toHaveLength(0);
     });
   });

   // src/test/components/InterviewSection.test.tsx
   it('does NOT call AI API when elderlyItem is null', async () => {
     const mockFetch = jest.fn();
     global.fetch = mockFetch;
     render(<InterviewSection elderlyItem={null} />);
     await userEvent.click(screen.getByTestId('aiReflectButton'));
     expect(mockFetch).not.toHaveBeenCalled();
     expect(screen.getByRole('alert')).toBeInTheDocument();
   });
   ```

5. **Both gate sites (trigger AND consumer) must produce identical verdicts for the same inputs.** Add an integration test that calls the shared gate function directly with boundary inputs and asserts the same verdict appears in both the trigger and consumer UI.

---

# Part 104: AI-Generated Output MUST Be Post-Processed to Remove Domain-Invalid Field Values Before UI Injection (MANDATORY — Ticket #2325)

> 🔴 **Ticket #2325:** The second care plan table AI reflection flow (interview→plan2, care conference→plan2) asked the AI to populate service entries including `frequency_text`. For three service types (福祉用具貸与, 特定福祉用具販売, 住宅改修) the frequency concept does not exist — but the AI consistently output `'週1回'` etc. for them anyway. Prompt adjustments failed to reliably suppress it. The values appeared in the edit form, causing user confusion.

**Root cause:** AI output was injected into the form verbatim without a domain-validity pass. AI models cannot reliably suppress output for specific field×category combinations — a post-processing guard is the correct architectural layer.

**MANDATORY when injecting AI-generated structured output into a form or application state:**

1. **Apply a domain-validity normalization guard between the AI response and the form injection.** Never trust AI output to conform to business rules for specific category×field combinations. The guard runs purely in TypeScript — no AI tokens consumed:
   ```typescript
   // src/lib/carePlanFrequencyGuard.ts
   const NO_FREQUENCY_SERVICE_TYPES = new Set([
     '福祉用具貸与',
     '特定福祉用具販売',
     '住宅改修',
   ]);

   export function isNoFrequencyServiceType(serviceTypeText: string): boolean {
     return NO_FREQUENCY_SERVICE_TYPES.has(serviceTypeText.trim()); // exact match after trim
   }

   export function applyFrequencyGuard<T extends { service_type_text: string; frequency_text: string }>(
     services: T[]
   ): T[] {
     return services.map(s =>
       isNoFrequencyServiceType(s.service_type_text)
         ? { ...s, frequency_text: '' }   // zero only the invalid field; preserve all others
         : s
     );
   }

   // In the API route / form injection point:
   import { applyFrequencyGuard } from '@/lib/carePlanFrequencyGuard';
   const normalized = applyFrequencyGuard(aiOutput.services);
   injectIntoForm(normalized);
   ```

2. **Use exact-match (trim + `===`) for category/type identifiers — never partial-match or regex.** Partial match (`includes`) risks clearing `frequency_text` on unrelated service types that happen to contain the string:
   ```typescript
   // ✅ CORRECT: trim + exact match
   NO_FREQUENCY_SERVICE_TYPES.has(serviceTypeText.trim())

   // ❌ WRONG: partial match — catches unrelated types like '特定福祉用具販売(レンタル)'
   serviceTypeText.includes('福祉用具')
   ```

3. **Apply the guard once at a single injection point, not spread across multiple call sites.** When multiple code paths (e.g., different API routes) produce the same AI output format, a shared upstream function (like `buildPlan2TreeFromAI`) is the correct place for the guard — calling it once covers all callers:
   ```typescript
   // ✅ CORRECT: guard inside the shared builder function — all callers get it automatically
   export function buildPlan2TreeFromAI(aiOutput: AiPlan2Output): Plan2Tree {
     const normalizedServices = applyFrequencyGuard(aiOutput.services);
     return buildTree(normalizedServices, aiOutput.needs);
   }

   // ❌ WRONG: guard duplicated at every call site — one caller will be missed
   // route A: const tree = buildPlan2TreeFromAI(applyFrequencyGuard(out.services));
   // route B: const tree = buildPlan2TreeFromAI(out.services);  ← forgot the guard
   ```

4. **The guard must ONLY zero out the specific invalid field — leave all other fields on the item untouched.** Use object spread to preserve the rest:
   ```typescript
   // ✅ CORRECT: spread preserves period_text, insurance_target, etc.
   { ...s, frequency_text: '' }

   // ❌ WRONG: reconstructing the object risks dropping fields
   { service_type_text: s.service_type_text, frequency_text: '' }  // period_text lost
   ```

5. **Regression tests MUST verify:**
   - Each exact service type in the exclusion set gets `frequency_text` cleared.
   - Whitespace variants (`' 福祉用具貸与 '`) are handled by the trim.
   - Partial matches (`'福祉用具'`) are NOT cleared (false-positive guard).
   - Service types outside the set keep their original `frequency_text` unchanged.
   - All other fields (`period_text`, `insurance_target`, etc.) on a cleared row are preserved.
   ```typescript
   // src/test/lib/carePlanFrequencyGuard.test.ts
   describe('applyFrequencyGuard', () => {
     it('clears frequency_text for 福祉用具貸与', () => {
       const result = applyFrequencyGuard([
         { service_type_text: '福祉用具貸与', frequency_text: '週1回', period_text: '6ヶ月' },
       ]);
       expect(result[0].frequency_text).toBe('');
       expect(result[0].period_text).toBe('6ヶ月');  // other fields unchanged
     });

     it('does NOT clear frequency_text for 訪問介護', () => {
       const result = applyFrequencyGuard([
         { service_type_text: '訪問介護', frequency_text: '週3回', period_text: '6ヶ月' },
       ]);
       expect(result[0].frequency_text).toBe('週3回');
     });

     it('handles whitespace-padded service type', () => {
       const result = applyFrequencyGuard([
         { service_type_text: ' 住宅改修 ', frequency_text: '月1回', period_text: '' },
       ]);
       expect(result[0].frequency_text).toBe('');
     });

     it('does not false-positive on partial match 福祉用具', () => {
       const result = applyFrequencyGuard([
         { service_type_text: '福祉用具', frequency_text: '週2回', period_text: '' },
       ]);
       expect(result[0].frequency_text).toBe('週2回');
     });
   });
   ```

---

# Part 105: Extending the UnsavedChangesModal Guard When Adding a New Form Section (MANDATORY — Tickets #2350, #2351)

> 🔴 **Tickets #2350, #2351:** A multi-tab page (`elderly/[id]/page.tsx`) had an `UnsavedChangesModal` wired to guard navigation when the user had unsaved insurance-info or care-plan edits. Two later tickets added a new interview-creation section and a new conference-creation section — but neither updated the guard. Result: clicking `← 一覧に戻る` while in the creation form navigated away silently, destroying unsaved data. Same bug, two tickets apart.

**Root cause:** The parent page's `hasUnsaved` condition was never updated to include the new child form modes. Each child section kept its "am I in form mode?" state locally and had no way to signal it to the parent.

**MANDATORY whenever you add a new form/creation section to a page that already has an UnsavedChangesModal or leave-guard:**

1. **Convert the child section to `forwardRef` and expose a `discard*()` imperative handle**, and add an `onFormModeChange` callback prop:
   ```tsx
   // ✅ CORRECT: CareConferenceSection.tsx
   import { forwardRef, useImperativeHandle, useRef, useEffect } from 'react';

   export interface CareConferenceSectionHandle {
     discardForm(): void;
   }

   interface Props {
     onFormModeChange?: (isInForm: boolean) => void;
     // ... other props
   }

   const CareConferenceSection = forwardRef<CareConferenceSectionHandle, Props>(
     ({ onFormModeChange, ...rest }, ref) => {
       const [mode, setMode] = useState<'list' | 'form'>('list');
       // Ref-stable wrapper to access latest cancelForm closure
       const cancelFormRef = useRef<() => void>(() => {});

       useImperativeHandle(ref, () => ({
         discardForm: () => cancelFormRef.current?.(),
       }));

       useEffect(() => {
         onFormModeChange?.(mode === 'form');
       }, [mode, onFormModeChange]);

       // ...
     }
   );
   export default CareConferenceSection;
   ```

2. **In the parent (tabs or page component), add state for the new form mode, wire it into `hasUnsaved`, `handleLeaveDiscard`, and the `beforeunload` effect:**
   ```tsx
   // ✅ CORRECT: ElderlyTabs.tsx
   const conferenceRef = useRef<CareConferenceSectionHandle>(null);
   const [editingConference, setEditingConference] = useState(false);

   // Extend hasUnsaved to include the new mode
   const hasUnsaved = carePlanDirty || editingInsurance || editingIntake || editingConference;

   // Extend handleLeaveDiscard to discard the new section's form
   function handleLeaveDiscard() {
     onCancelInsurance?.();
     conferenceRef.current?.discardForm();  // ← new
     proceed?.();
   }

   // Extend the beforeunload effect dependency array
   useEffect(() => {
     const onBeforeUnload = (e: BeforeUnloadEvent) => {
       if (!hasUnsaved) return;
       e.preventDefault();
     };
     window.addEventListener('beforeunload', onBeforeUnload);
     return () => window.removeEventListener('beforeunload', onBeforeUnload);
   }, [hasUnsaved, editingConference]);  // ← add new state

   // Wire ref and callback to the child
   <CareConferenceSection
     ref={conferenceRef}
     onFormModeChange={setEditingConference}
     // ...
   />
   ```

3. **Checklist for every new form section added to a guarded page:**
   - [ ] Child exports a `Handle` interface with a `discard*()` method
   - [ ] Child calls `onFormModeChange?.(true/false)` in a `useEffect` watching the mode
   - [ ] Parent adds a `useRef<Handle>` + a boolean state
   - [ ] Parent's `hasUnsaved` includes the new boolean
   - [ ] Parent's `handleLeaveDiscard` calls `ref.current?.discard*()`
   - [ ] Parent's `handleLeaveSave` also calls `ref.current?.discard*()` after saving (if applicable)
   - [ ] The `beforeunload` `useEffect` dependency array includes the new state

4. **Regression tests for the new section:**
   ```typescript
   // Child section: onFormModeChange fires correctly
   it('calls onFormModeChange(true) when entering form mode', () => {
     const onFormModeChange = jest.fn();
     render(<CareConferenceSection onFormModeChange={onFormModeChange} />);
     fireEvent.click(screen.getByText('+ 新規作成'));
     expect(onFormModeChange).toHaveBeenCalledWith(true);
   });

   // Parent tabs: hasUnsaved is true while conference form is open
   it('beforeunload fires when conferenceCreating is true', () => {
     const { rerender } = render(<ElderlyTabs />);
     act(() => { fireEvent.click(screen.getByText('+ 新規作成')); });
     const event = new Event('beforeunload');
     Object.defineProperty(event, 'preventDefault', { value: jest.fn() });
     window.dispatchEvent(event);
     expect(event.preventDefault).toHaveBeenCalled();
   });
   ```

---

# Part 106: Prevent Native `beforeunload` Double-Prompt After Custom Modal Confirms Discard (MANDATORY — Ticket #2347)

> 🔴 **Ticket #2347:** After a user clicked '変更を破棄して移動' in a custom `UnsavedChangesModal`, the native browser `beforeunload` dialog immediately fired a second time. Root cause: `handleLeaveDiscard` called `onCancelInsurance?.()` (async state reset) and then `proceed?.()` (synchronous `window.location.href` assignment). React hadn't re-rendered yet to update the `beforeunload` handler's `hasUnsaved` dependency — so the handler saw stale state and blocked the navigation.

**Root cause:** Async React state updates cannot be guaranteed to complete before a synchronous navigation triggered in the same event handler. A synchronous ref flag bypasses this timing issue.

**MANDATORY when implementing a custom UnsavedChangesModal that triggers programmatic navigation on user confirm:**

1. **Add a `skipBeforeUnloadRef` synchronous ref flag and check it at the top of the `beforeunload` handler:**
   ```tsx
   // ✅ CORRECT: ElderlyTabs.tsx
   const skipBeforeUnloadRef = useRef(false);

   useEffect(() => {
     const onBeforeUnload = (e: BeforeUnloadEvent) => {
       if (skipBeforeUnloadRef.current) return;  // ← skip after confirmed discard
       if (!hasUnsaved) return;
       e.preventDefault();
     };
     window.addEventListener('beforeunload', onBeforeUnload);
     return () => window.removeEventListener('beforeunload', onBeforeUnload);
   }, [hasUnsaved]);

   function handleLeaveDiscard() {
     onCancelInsurance?.();                         // async state reset
     skipBeforeUnloadRef.current = true;            // ← set BEFORE proceed
     proceed?.();                                   // synchronous navigation
   }

   function handleLeaveSave() {
     // ... save logic ...
     skipBeforeUnloadRef.current = true;            // ← same for save-then-navigate
     proceed?.();
   }
   ```

2. **The flag must be set synchronously, immediately before `proceed?.()`.** Setting it inside a `then()` or `await` will be too late — the navigation starts synchronously.

3. **Do NOT reset the flag.** Once the user has confirmed discard, navigation is happening — there's no meaningful state to restore.

4. **Regression tests:**
   ```typescript
   describe('Ticket #2347 — no double beforeunload after discard', () => {
     it('beforeunload calls preventDefault while editingInsurance=true', () => {
       render(<ElderlyTabs editingInsurance={true} />);
       const event = new Event('beforeunload', { cancelable: true });
       event.preventDefault = jest.fn();
       window.dispatchEvent(event);
       expect(event.preventDefault).toHaveBeenCalled();
     });

     it('beforeunload does NOT call preventDefault after user discards', () => {
       render(<ElderlyTabs editingInsurance={true} />);
       // user clicks '変更を破棄して移動'
       fireEvent.click(screen.getByText('変更を破棄して移動'));
       const event = new Event('beforeunload', { cancelable: true });
       event.preventDefault = jest.fn();
       window.dispatchEvent(event);
       expect(event.preventDefault).not.toHaveBeenCalled();
     });
   });
   ```

---

# Part 107: Context-Aware Labels for UnsavedChangesModal (MANDATORY — Ticket #2345)

> 🔴 **Ticket #2345:** `UnsavedChangesModal` was originally written for navigation ("変更を破棄して**移動**"). When the same modal was reused for contract-action confirmations (e.g. 契約終了), the navigation-specific word '移動' appeared in a context where the user was not navigating away — they were performing an action. Users were confused by "move" when the operation was "proceed with contract termination".

**Root cause:** Modal copy was hardcoded for one context and applied verbatim to all contexts.

**MANDATORY when reusing `UnsavedChangesModal` in a non-navigation context:**

1. **Add optional label props with backward-compatible defaults:**
   ```tsx
   // ✅ CORRECT: UnsavedChangesModal.tsx
   interface UnsavedChangesModalProps {
     discardLabel?: string;  // default: '変更を破棄して移動'
     saveLabel?: string;     // default: '保存して移動'
     titleSuffix?: string;   // default: 'このまま移動すると...'
     // ...existing props
   }

   export function UnsavedChangesModal({
     discardLabel = '変更を破棄して移動',
     saveLabel = '保存して移動',
     // ...
   }: UnsavedChangesModalProps) { /* ... */ }
   ```

2. **Track the trigger context in the parent, and pass the right labels:**
   ```tsx
   // ✅ CORRECT: ElderlyTabs.tsx
   const [leaveContext, setLeaveContext] = useState<'navigation' | 'action'>('navigation');

   // Navigation triggers (tab switch, back link):
   function switchTab(idx: number) {
     setLeaveContext('navigation');
     // ...
   }

   // Non-navigation action triggers (contract action etc.):
   function requestLeave(proceed: () => void) {
     setLeaveContext('action');
     // ...
   }

   <UnsavedChangesModal
     discardLabel={leaveContext === 'action' ? '変更を破棄して続ける' : '変更を破棄して移動'}
     saveLabel={leaveContext === 'action' ? '保存して続ける' : '保存して移動'}
     // ...
   />
   ```

3. **Default labels remain unchanged** — existing callers that only use navigation contexts require no code change.

4. **Regression test:** Assert that the modal renders action-context labels when triggered from a contract action, and navigation-context labels when triggered from a back-link click.

---

# Part 108: Modal Close (×) and Cancel Buttons MUST Return to the Previous State — Never Advance to a New Form (MANDATORY — Ticket #2366)

> 🔴 **Ticket #2366:** `SttUploadModal`'s `×` and 'キャンセル' buttons called `setMode('directForm')`, silently advancing the user into a blank interview creation form instead of dismissing the modal. The user then saw a `beforeunload` warning when trying to navigate away from the unexpectedly-opened empty form. Root cause: `handleSttClose` in `InterviewSection.tsx` called `setMode('directForm')` — the same state that the "direct input" flow enters — instead of reverting to `methodModal` (the state that was active when the STT modal was opened).

**MANDATORY for every modal close (×) or cancel button:**

1. **Close/cancel MUST restore the state that existed before the modal opened** — never advance to a new form, new mode, or new page. The invariant: a user who opens then immediately closes a modal must see the same UI they saw before opening it.
   ```tsx
   // ✅ CORRECT: close returns to the method-selection modal that was visible before
   function handleSttClose() {
     setMode('methodModal');   // ← restore prior state
   }

   // ❌ WRONG: close silently opens a new creation form
   function handleSttClose() {
     setMode('directForm');    // ← user ends up in a blank form they didn't choose
   }
   ```

2. **Trace the full modal lifecycle before writing the close handler.** Ask: "What state was the UI in when this modal opened?" The close handler must restore exactly that state — not the state that follows a successful completion of the modal flow.

3. **Both `×` and 'キャンセル' MUST be wired to the same handler.** If they diverge, one path will silently enter the wrong state.

4. **Regression tests:**
   ```typescript
   it('clicking × dismisses the STT modal and shows the method selection modal', () => {
     // render with mode='sttModal'
     fireEvent.click(screen.getByTestId('sttModal-close'));
     expect(screen.queryByTestId('sttModal')).toBeNull();
     expect(screen.queryByTestId('interviewCreateView')).toBeNull(); // must NOT open
     expect(screen.getByTestId('inputMethodModal')).toBeInTheDocument();
   });

   it('clicking キャンセル has the same effect as clicking ×', () => {
     // render with mode='sttModal'
     fireEvent.click(screen.getByText('キャンセル'));
     expect(screen.queryByTestId('sttModal')).toBeNull();
     expect(screen.queryByTestId('interviewCreateView')).toBeNull();
   });
   ```

---

# Part 109: Internal Sub-Tab Switching MUST Clean Up Edit State of the Leaving Tab (MANDATORY — Ticket #2356)

> 🔴 **Ticket #2356:** `CarePlanTab.tsx`'s `switchSubTab` function switched between 第1表/第2表/第3表 by updating `activeSubTab` directly, without checking whether the leaving tab was in edit mode or had unsaved changes. Result: switching away and back left the editor open on the original tab — dirty state persisted silently across the switch.

**Root cause:** Sub-tab switching inside a component is navigation — the same state-cleanup contract that applies to page-level navigation also applies to internal tab switches. Unconditionally calling `setActiveSubTab` skips the guard.

**MANDATORY when a component has internal sub-tabs that each expose their own edit mode:**

1. **Before switching, check whether the leaving tab is in edit mode:**
   - **Edit mode, no dirty changes** → call `discardActiveEdits()` silently and switch.
   - **Edit mode with dirty changes** → show the `UnsavedChangesModal` via `requestLeave()`; switch only after the user chooses 'discard'; abort if the user cancels.
   - **Not in edit mode** → switch directly.
   ```tsx
   // ✅ CORRECT: switchSubTab guards edit state
   function switchSubTab(next: SubTab) {
     const isEditing = (activeSubTab === 'plan1' && mode1 === 'edit')
                    || (activeSubTab === 'plan2' && mode2 === 'edit')
                    || (activeSubTab === 'plan3' && mode3 === 'edit');
     const isDirty   = (activeSubTab === 'plan1' && plan1Dirty)
                    || (activeSubTab === 'plan2' && plan2Dirty)
                    || (activeSubTab === 'plan3' && plan3Dirty);

     if (!isEditing) {
       setActiveSubTab(next); setSaveMessage(null); return;
     }
     if (!isDirty) {
       discardActiveEdits(); setActiveSubTab(next); setSaveMessage(null); return;
     }
     // Dirty — ask the user
     requestLeave(isDirty, () => {
       discardActiveEdits(); setActiveSubTab(next); setSaveMessage(null);
     });
   }
   ```

2. **AI-injection paths that switch sub-tabs (e.g. `applyPlan1Injection`) MUST also call `discardActiveEdits()` before switching** — they bypass the UI click path and would otherwise leave the leaving tab in edit mode.

3. **Regression tests — five cases:**
   - Non-edit mode → tab switches immediately, no modal.
   - Edit mode, not dirty → silent `discardActiveEdits`, tab switches, no modal.
   - Edit mode, dirty → `UnsavedChangesModal` shown.
   - Modal 'discard' → `discardActiveEdits` called, tab switches, leaving tab is no longer in edit mode.
   - Modal 'cancel' → tab does NOT switch, leaving tab stays in edit mode.

---

# Part 110: `onCreatingChange` Callback MUST Signal ALL Edit Modes — Not Just Form-Creation Mode (MANDATORY — Ticket #2354)

> 🔴 **Ticket #2354:** `InterviewSection.tsx` called `onCreatingChange?.(mode === 'directForm')` to signal the parent's unsaved-changes guard. Because this only passed `true` when `mode === 'directForm'` (new-creation form), the existing-record edit mode (`mode === 'edit'`) was invisible to the guard. A user editing an existing interview and then switching tabs or navigating away saw no unsaved-changes warning.

**Root cause:** The `onCreatingChange` callback (or any equivalent "I am in an unsaved state" signal) was scoped to new-creation mode only. All edit modes — new creation AND existing-record editing — must signal `true` to the parent guard.

**MANDATORY:**

1. **The "am I in an unsaved state?" signal MUST include every mode that has unsaved changes** — not just `directForm` / `create`. Include `'edit'` (editing an existing record) and any other mode where the user has made changes that haven't been committed:
   ```tsx
   // ✅ CORRECT: signals true for both new-creation and edit-existing modes
   useEffect(() => {
     onCreatingChange?.(mode === 'directForm' || mode === 'edit');
   }, [mode, onCreatingChange]);

   // ❌ WRONG: edit-existing mode is invisible to the parent guard
   useEffect(() => {
     onCreatingChange?.(mode === 'directForm');
   }, [mode, onCreatingChange]);
   ```

2. **When fixing this, also verify** that the cancel/discard handler for `mode='edit'` calls `onCreatingChange?.(false)` to clear the signal when the user exits edit mode (save, cancel, back):
   ```tsx
   function cancelEdit() {
     setMode('list');
     onCreatingChange?.(false); // ← clear the guard signal
   }
   ```

3. **Regression tests:**
   ```typescript
   it('calls onCreatingChange(true) when entering edit mode', () => {
     const onCreatingChange = jest.fn();
     render(<InterviewSection onCreatingChange={onCreatingChange} />);
     // trigger entering edit mode for an existing interview
     fireEvent.click(screen.getByTestId('editInterviewButton'));
     expect(onCreatingChange).toHaveBeenCalledWith(true);
   });

   it('calls onCreatingChange(false) when cancelling edit mode', () => {
     const onCreatingChange = jest.fn();
     render(<InterviewSection onCreatingChange={onCreatingChange} initialMode="edit" />);
     fireEvent.click(screen.getByTestId('cancelEditButton'));
     expect(onCreatingChange).toHaveBeenCalledWith(false);
   });
   ```

---

# Part 111: `'use client'` Components MUST NOT Transitively Import Server-Only Modules (`db.ts`, `mysql2`, `node:*`) — Split Shared Constants/Types Into a Separate File (MANDATORY — Ticket #2376)

> 🔴 **Ticket #2376:** `AuditClient.tsx` (`'use client'`) imported `{ AUDIT_ACTIONS }` from `@/lib/audit`. `audit.ts` imported `getPool` from `@/lib/db`, which imports `mysql2/promise`. webpack pulled `mysql2`'s Node.js-only built-ins (`node:buffer`, `node:diagnostics_channel`, `net`, `tls`) into the client bundle → build failed with `UnhandledSchemeError`.

**Root cause:** A `'use client'` component imported from a server-only file, triggering webpack to bundle Node.js-only built-ins that cannot run in the browser. The chain can be indirect: `ClientComponent → serverUtil → db.ts → mysql2 → node:*`.

**MANDATORY rules:**

1. **`'use client'` components MUST NEVER import from any file that (directly or transitively) imports `@/lib/db`, `mysql2`, or Node.js built-ins (`node:*`, `net`, `tls`, `crypto`, `fs`, etc.)**. The violation is always visible in the webpack build trace as an `UnhandledSchemeError` on `node:*` or a "Module not found: Can't resolve 'net'/'tls'" error.

2. **When constants or types must be shared between a server file and a client component**, split them out into a dedicated "shared" module with NO server-side imports:
   ```typescript
   // ✅ src/lib/auditActions.ts — shared constants/types, zero Node.js deps
   export const AUDIT_ACTIONS = { LOGIN: 'login', LOGOUT: 'logout', /* ... */ } as const;
   export type AuditAction = keyof typeof AUDIT_ACTIONS;
   ```
   ```typescript
   // ✅ src/lib/audit.ts — server-only (imports db.ts)
   export { AUDIT_ACTIONS, AuditAction } from './auditActions'; // re-export for server callers
   import { getPool } from '@/lib/db';
   export async function withAudit(...) { /* uses DB */ }
   ```
   ```tsx
   // ✅ src/app/audit/AuditClient.tsx ('use client')
   import { AUDIT_ACTIONS } from '@/lib/auditActions'; // ← shared, no db.ts
   // ❌ WRONG: import { AUDIT_ACTIONS } from '@/lib/audit'; // ← pulls in mysql2 → build fails
   ```

3. **Decision rule when you need shared constants/types:**
   - If the constant/type has NO dependency on DB, Node.js, or server-only APIs → put it in a standalone `*Actions.ts` / `*Types.ts` / `*Constants.ts` file that client AND server files can import.
   - If the constant/type uses DB or Node.js APIs → it is server-only; client components must NOT use it directly.

4. **Write a regression test** verifying the shared file does NOT import server-only modules:
   ```typescript
   // src/test/lib/auditActions.test.ts
   it('auditActions has no server-only imports', async () => {
     // If this import fails, the module pulled in Node.js-only deps
     const { AUDIT_ACTIONS } = await import('@/lib/auditActions');
     expect(AUDIT_ACTIONS).toBeDefined();
   });
   ```

---

# Part 112: Every New Authenticated Page MUST Wrap Its Content in the AppShell Component (MANDATORY — Ticket #2407)

> 🔴 **Ticket #2407:** `/inquiries/page.tsx` rendered the inquiry list content but the `AppShell` wrapper component was missing. The navigation bar ("みんなのケア 業務管理" logo, ホーム/施設 links, マイページ/ログアウト buttons) was completely absent — the accessibility snapshot showed no `banner` element while every other authenticated route had one. The fix was a one-line import + wrapping the return value in `<AppShell>`, but the regression slipped through because there was no pre-commit check or test asserting the wrapper's presence.

**Root cause:** When adding a new page to an authenticated route prefix (e.g. `/inquiries`, `/billing`, `/care-plan`), the developer copy-pasted the page content structure from a non-authenticated template and forgot to wrap the result in `<AppShell>` (or the project's equivalent top-level layout shell).

**MANDATORY when creating any new page under an authenticated route:**

1. **Import and wrap with `<AppShell>` (or the project's equivalent shell component) on every authenticated page:**
   ```tsx
   // ✅ CORRECT: src/app/inquiries/page.tsx
   import AppShell from '@/components/AppShell';

   export default function InquiriesPage() {
     return (
       <AppShell>
         {/* page content here */}
       </AppShell>
     );
   }

   // ❌ WRONG: missing AppShell — page renders content but nav/header is absent
   export default function InquiriesPage() {
     return (
       <main>
         {/* page content — no navbar, no header */}
       </main>
     );
   }
   ```

2. **Before committing a new page, grep sibling authenticated pages to confirm you use the same outermost wrapper:**
   ```bash
   # Find which component wraps authenticated pages in this project
   grep -rn "^import\|^export default" src/app/mypage/page.tsx src/app/facilities/page.tsx | head -10
   # The wrapper on those pages is what your new page MUST also use.
   ```

3. **Write a regression test** asserting the `banner` landmark (or the shell's `data-testid`) is present:
   ```tsx
   // src/test/app/inquiries/page.test.tsx
   it('inquiries page renders AppShell navigation bar', () => {
     render(<InquiriesPage />);
     // AppShell renders a <header role="banner"> or equivalent
     expect(screen.getByRole('banner')).toBeInTheDocument();
   });
   ```

4. **This is complementary to Part 100** (don't duplicate nav inline). Part 100 says "don't copy nav JSX into the page". Part 112 says "DO import and use the shared AppShell wrapper." Both rules are needed — missing AppShell = no nav; duplicated inline nav = stale nav.

**This rule also applies to standalone/public pages that are reachable WITHOUT going through the app's normal in-app navigation (MANDATORY — Ticket #2524):**

> 🔴 **Ticket #2524:** `/legal-commerce` (特定商取引法に基づく表記 — a legally-required notice page) was built as a standalone page with only a `← ホームに戻る` link and no AppShell. This page is reachable from the sitemap, an external link, or a QR code — not just via in-app navigation — so a user who lands there directly has no way to reach any other part of the app except the browser back button.
- Do not assume "public" or "no-auth-required" means "no AppShell." The deciding question is **"can a user land on this page from outside the app's own nav (sitemap, external link, bookmark, search engine)?"** — if yes, wrap it in `<AppShell>` (or the project's shell) the same as an authenticated page, even if the page itself requires no login. Legal/compliance notice pages (`legal-commerce`, `terms`, `privacy`, `tokushoho`), landing/marketing pages, and error pages are the common cases.
- A single hand-written "back to home" link is not a substitute for the shared shell — it gives access to exactly one other route, while AppShell gives access to the whole nav.
- If wrapping a genuinely chrome-less page (e.g. a print-only or embed-only view) in AppShell is explicitly wrong for that page's purpose, say so in the ticket's solution/report rather than silently omitting the shell — don't let "this looked like a special page" become an unstated assumption.

---

# Part 113: Admin-Only Pages and Privileged Write Routes Require BOTH Middleware AND Server-Side Role Gate (MANDATORY — Ticket #2406)

> 🔴 **Ticket #2406:** The `/admin` page family had two authorization gaps: (1) `/admin` was absent from `middleware.ts`'s `PROTECTED_PREFIXES` array and `matcher` config, so the edge-level cookie-presence check never ran for admin URLs. (2) No `src/app/admin/layout.tsx` existed with a `role === 'admin'` server-side guard. Additionally, global master-data write routes (`POST /api/insurers`, `PUT /api/insurers/[id]`, `POST /api/facilities`, etc.) had authentication but no authorization (any logged-in user could write global master data).

**MANDATORY when adding `/admin` pages or admin-only API routes:**

### 1. Add `/admin` to middleware

```typescript
// ✅ src/middleware.ts — add admin to BOTH PROTECTED_PREFIXES and matcher
const PROTECTED_PREFIXES = [
  '/dashboard', '/mypage', '/inquiries', '/facilities',
  '/admin',                              // ← ADD THIS
];

export const config = {
  matcher: [
    '/dashboard', '/dashboard/:path*',
    '/mypage',    '/mypage/:path*',
    '/admin',     '/admin/:path*',       // ← ADD BOTH (bare + subtree, see §7.4)
  ],
};
```

### 2. Create `src/app/admin/layout.tsx` with role gate

The middleware only checks cookie **presence** (§7.4 rule 4). The layout performs the real role check in the Node runtime:

```tsx
// ✅ src/app/admin/layout.tsx
import { redirect } from 'next/navigation';
import { getServerSession } from 'next-auth';
import { authOptions } from '@/app/api/auth/[...nextauth]/route';

export default async function AdminLayout({ children }: { children: React.ReactNode }) {
  const session = await getServerSession(authOptions);
  if (!session) {
    redirect('/login?redirect=/admin');
  }
  // Role check: non-admin logged-in users go to homepage, not login
  if ((session.user as { role?: string }).role !== 'admin') {
    redirect('/');
  }
  return <>{children}</>;
}
```

- Reuse the existing pattern from other protected layouts (`getServerSession` + redirect).
- A sibling `src/app/admin/page.tsx` MUST exist (§7.3, Ticket #1997); use a redirect stub if `/admin` itself has no content.
- Unauthenticated → `/login?redirect=/admin`; authenticated but non-admin → `/` (not 403 — the product hides admin from non-admins).

### 3. Add admin role gate to global master-data write routes

Read-only (`GET`) endpoints stay open to all authenticated users. Only state-changing methods (`POST`, `PUT`, `DELETE`) on **global master data** (data that all users see, not user-scoped records) require admin role.

```typescript
// ✅ Reuse the existing pattern from requireSession + role check
import { getServerSession } from 'next-auth';
import { authOptions } from '@/app/api/auth/[...nextauth]/route';

export async function POST(request: Request) {
  const session = await getServerSession(authOptions);
  if (!session) return NextResponse.json({ error: 'Unauthorized' }, { status: 401 });
  if ((session.user as { role?: string }).role !== 'admin') {
    return NextResponse.json({ error: 'Forbidden' }, { status: 403 });
  }
  // proceed with write operation
}

// GET — authenticated users only, no role gate needed
export async function GET(request: Request) {
  const session = await getServerSession(authOptions);
  if (!session) return NextResponse.json({ error: 'Unauthorized' }, { status: 401 });
  // read operation — all authenticated users
}
```

**Rules:**
- `requireSession + role === 'admin'` pattern MUST be copied from an existing admin-gated route (e.g. `src/app/api/admin/clear-dummy-data/route.ts`) — do not invent new patterns.
- Apply ONLY to global-scope write operations (master data affecting all users). User-scoped writes use IDOR ownership checks (§ Object-Level Ownership Checks), not role gates.
- Confirm the route's callers BEFORE adding the gate: a route called by a public or non-admin UI must not suddenly return 403 (Ticket #2070 anti-pattern).
- Write tests: non-admin session → 403; admin session → 200; unauthenticated → 401; GET (read) → 200 for non-admin.

**Checklist for a new `/admin` section:**
- [ ] `/admin` and `/admin/:path*` added to middleware `PROTECTED_PREFIXES` AND `matcher`
- [ ] `src/app/admin/layout.tsx` with `getServerSession` + `role === 'admin'` gate
- [ ] Sibling `src/app/admin/page.tsx` exists (Ticket #1997)
- [ ] All admin-page tests use an `admin`-role session mock; non-admin redirect to `/` verified

---

# Part 114: A New CRUD Resource MUST Mirror Every Entry Point of Its Analogous Existing Resource — Nav Link, Quick Links, List Page, and Clickable References Elsewhere (MANDATORY — Tickets #2416, #2420)

> 🔴 **Ticket #2416:** A `patients` resource was added (`/patients/new`, `/patients/[id]`) mirroring the existing `caregivers` resource. But the dashboard's "최근 활동" (Recent Activity) feed rendered patient/matching activity items as plain `<div>`s with no link, even though the API already returned `type` and `id` fields meant for building an href. The "바로 가기" (Quick Links) section had a caregiver-list shortcut but no patient-list shortcut. Worse, `/patients` (the list page itself) didn't exist yet, so a patient created via the form became permanently unreachable through the UI — only `/patients/new` and `/patients/:id` existed, with no listing page linking to them.
>
> 🔴 **Ticket #2420:** Same feature build — `src/app/patients/page.tsx` (the list page) was added, but `src/components/Nav.tsx`'s top-level `LINKS` array was never updated to include it, even though the sibling `caregivers` resource has a '간병인' nav entry. The only ways to reach `/patients` were the dashboard quick-links or typing the URL directly.

**Root cause:** When a new resource is built by cloning an existing analogous resource's page structure (detail page, new/create page), the clone covers the *page files* but misses every *other place in the app that links into that resource* — because those call sites live in different files (`Nav.tsx`, dashboard `page.tsx`, quick-links section) that aren't part of the "copy this folder" mental model.

**MANDATORY when adding a new resource that mirrors an existing one (e.g. `patients` mirroring `caregivers`):**

1. **The list page itself is not optional.** If detail (`/resource/[id]`) and create (`/resource/new`) pages exist, a `/resource/page.tsx` list page MUST also exist — otherwise created records are unreachable through the UI once the creation form closes.

2. **Grep for every place the analogous existing resource is linked from, and add the same entry for the new resource:**
   ```bash
   # Find every file that references the existing (sibling) resource's route
   grep -rln "'/caregivers'\|\"/caregivers\"\|/caregivers\`" src/
   # Every hit is a candidate site that ALSO needs a '/patients' (or equivalent) entry:
   #   - src/components/Nav.tsx           → top nav LINKS array
   #   - src/app/page.tsx                 → quick-links / 바로 가기 section
   #   - anywhere else rendering cross-resource links (dashboards, sidebars)
   ```

3. **If a dashboard/activity feed renders items with a `type` + `id` shape from the API, every `type` value MUST be mapped to a real href** — never rendered as a plain, non-interactive element:
   ```tsx
   // ✅ CORRECT: map every known activity type to its detail route
   function activityHref(item: { type: string; id: number; patientId?: number }) {
     if (item.type === 'patient') return `/patients/${item.id}`;
     if (item.type === 'matching') return item.patientId ? `/patients/${item.patientId}` : undefined;
     return undefined;
   }

   {activityItems.map((item) => {
     const href = activityHref(item);
     return href
       ? <Link key={item.id} href={href} data-testid="activityItem">{item.label}</Link>
       : <div key={item.id} data-testid="activityItem">{item.label}</div>; // no link only when target truly can't be resolved
   })}

   // ❌ WRONG: type/id fields are returned by the API but never consumed
   {activityItems.map((item) => (
     <div key={item.id}>{item.label}</div>
   ))}
   ```

4. **Checklist before closing a ticket that adds a new resource mirroring an existing one:**
   - [ ] List page (`/resource/page.tsx`) exists
   - [ ] Top nav (`Nav.tsx` or equivalent) has an entry for the new resource, in the same position/order as the sibling resource
   - [ ] Quick-links / dashboard shortcuts section has an entry for the new resource
   - [ ] Any activity feed / cross-resource reference that carries an id for this resource type renders it as a real link
   - [ ] A regression test asserts the nav link renders with the correct `href` and `data-testid`

---

# Part 115: Literal Route Strings Copied From a Sibling Resource's Page MUST Be Updated for Every Occurrence — Back-Links, Cancel Buttons, and Post-Action Redirects Alike (MANDATORY — Ticket #2419)

> 🔴 **Ticket #2419:** `src/app/patients/[id]/page.tsx` was cloned from the working `caregivers/[id]/page.tsx` pattern. The '← 환자 현황으로' (Back to patient status) back-link's `href` was left as `/` (dashboard) instead of being updated to `/patients`, even though the caregiver page correctly links '← 간병인 목록으로' back to `/caregivers`. The same stale-route bug was also found in `src/app/patients/new/page.tsx` (back-link, cancel button, and post-create redirect all still pointed at `/` or the wrong resource root) once the pattern was checked there too.

**Root cause:** Cloning a working page as a starting point for a new resource copies literal route strings (`/`, `/caregivers`) along with the JSX structure. Only *some* of those strings get updated to the new resource's route during the clone — typically whichever one the developer happened to look at — while sibling occurrences of the same stale string in the same file (and in adjacent files like the `new/page.tsx` counterpart) are missed.

**MANDATORY when a new resource page is created by cloning an existing resource's page:**

1. **After cloning, grep the new file(s) for every literal route string that still refers to the old resource or a generic fallback, and check each one individually — do not assume fixing one occurrence fixed all of them:**
   ```bash
   # In the newly created patients/*.tsx files, find every route literal
   grep -n "href=\|router\.push(\|redirect(" src/app/patients/[id]/page.tsx src/app/patients/new/page.tsx
   # Cross-check each against the sibling resource's equivalent file:
   grep -n "href=\|router\.push(\|redirect(" src/app/caregivers/[id]/page.tsx src/app/caregivers/new/page.tsx
   # Every route in the new files must point at the NEW resource, matching the sibling's pattern 1:1
   ```

2. **Every place a route literal appears for a given resource must agree** — back-link text ("← 환자 현황으로") and its `href` must point to the same place; the same applies to the label/`href` pair on the `new/` page's back-link and cancel button, and to the redirect fired after a successful create or delete:
   ```tsx
   // ✅ CORRECT: label and destination both reference the new resource's own list
   <Link href="/patients">← 환자 현황으로</Link>
   // ... after successful delete:
   router.push('/patients');

   // ❌ WRONG: label says "환자 현황으로" but href still points at the dashboard
   <Link href="/">← 환자 현황으로</Link>
   ```

3. **A resource's detail page, new/create page, and any edit page form a set — verify all of them together, not just the one file mentioned in the bug report.** A bug found in `[id]/page.tsx` is a strong signal to immediately check `new/page.tsx` (and `edit/page.tsx` if it exists) for the identical mistake, since they were cloned from the same source at the same time.

4. **Write a regression test asserting the back-link `href` (not just its visible text) for every page in the new resource:**
   ```tsx
   it('back link and cancel button navigate to /patients, not /', () => {
     render(<PatientNewPage />);
     expect(screen.getByText('← 환자 현황으로')).toHaveAttribute('href', '/patients');
     expect(screen.getByTestId('cancelButton')).toHaveAttribute('href', '/patients');
   });
   ```

---

# Part 116: Timestamps Fetched From the Database MUST Be Formatted Through a Localized Display Helper — Never Rendered as a Raw ISO 8601 String (MANDATORY — Ticket #2418)

> 🔴 **Ticket #2418:** The '매칭 일시' (Matching Date/Time) field on both the patient detail page (`src/app/patients/[id]/page.tsx`) and the caregiver detail page (`src/app/caregivers/[id]/page.tsx`) rendered `matched_at` directly from the API response — showing the raw UTC string `2026-07-01T11:16:14.000Z` to end users instead of a human-readable, localized date.

**Root cause:** MySQL `DATETIME`/`TIMESTAMP` columns serialize to ISO 8601 UTC strings over JSON. Rendering `{record.matched_at}` directly in JSX is syntactically valid and passes type-checking, so the bug is invisible to `tsc` and easy to miss without visually inspecting the deployed page.

**MANDATORY:**

1. **Never interpolate a raw timestamp field into JSX.** Any field that looks like a date/time coming from the DB (`created_at`, `updated_at`, `matched_at`, `*_at`, `*_date`) MUST go through a shared formatting helper before display:
   ```typescript
   // ✅ src/lib/types.ts (or src/lib/date.ts) — shared helper, not duplicated per page
   export function formatDateTime(value: string | null | undefined): string {
     if (!value) return '-';
     const date = new Date(value);
     if (Number.isNaN(date.getTime())) return '-';
     return new Intl.DateTimeFormat('ko-KR', {
       timeZone: 'Asia/Seoul',
       year: 'numeric', month: 'long', day: 'numeric',
       hour: '2-digit', minute: '2-digit', hour12: false,
     }).format(date);
   }
   ```
   ```tsx
   // ✅ CORRECT
   <span data-testid="matchedAt">{formatDateTime(patient.matched_at)}</span>

   // ❌ WRONG: raw ISO 8601 UTC string shown to the user
   <span data-testid="matchedAt">{patient.matched_at}</span>
   ```

2. **Write the helper once and import it everywhere a timestamp is displayed** — the same bug tends to exist on every page that shows the same field (patient detail AND caregiver detail both showed `matched_at` raw; fixing only one leaves the other broken).

3. **Handle `null`/`undefined`/invalid-date inputs explicitly** (return `'-'` or similar), since matching/assignment timestamps are frequently optional before a match exists.

4. **Test the helper directly**, covering: normal ISO string → localized output, `null`/`undefined` → fallback, invalid string → fallback, and asserting the raw ISO string never appears in the formatted output:
   ```typescript
   it('formats ISO 8601 UTC into a localized KST string', () => {
     const out = formatDateTime('2026-07-01T11:16:14.000Z');
     expect(out).not.toContain('T'); // raw ISO marker must not leak through
     expect(out).not.toContain('Z');
   });
   it('returns fallback for null/undefined/invalid input', () => {
     expect(formatDateTime(null)).toBe('-');
     expect(formatDateTime(undefined)).toBe('-');
     expect(formatDateTime('not-a-date')).toBe('-');
   });
   ```

5. **This rule covers DATE-only fields too, not just DATETIME/TIMESTAMP fields — add a second helper for them (MANDATORY — Ticket #2435).** A `DATE` column (e.g. `available_from`, `start_date`, `birth_date`) has no time component, but the raw stored/serialized form (`2026-07-01`) is just as much a "raw ISO string leaking to the UI" as a full timestamp — it must also go through a localized helper, not just be `.slice(0, 10)`'d or displayed as-is:
   ```typescript
   // ✅ src/lib/types.ts — sibling helper for DATE-only columns (no hour/minute)
   export function formatDateLong(value: string | null | undefined): string {
     if (!value) return '-';
     const date = new Date(value);
     if (Number.isNaN(date.getTime())) return '-';
     return new Intl.DateTimeFormat('ko-KR', {
       timeZone: 'Asia/Seoul',
       year: 'numeric', month: 'long', day: 'numeric',
     }).format(date);
   }
   ```
   > 🔴 **Ticket #2435:** The caregiver detail page correctly localized `matched_at` (a DATETIME, per Part 116 above) but left `available_from` (a DATE) as a raw `2026-07-01` string right next to it on the same page — because the fix was scoped to "timestamp fields" and a DATE-only field wasn't recognized as the same class of bug. **When fixing one raw-date-display bug on a page, audit every other date/time field on that same page**, not just the field named in the report — a page with a mix of DATE and DATETIME columns needs both helpers applied consistently, or the inconsistency itself reads as a bug (as it did here, next to the correctly-formatted field).

---

# Part 117: CSS Custom Properties Used for Text Color MUST Have a Hardcoded Fallback Value, and Every Page MUST Declare `color-scheme: light` (MANDATORY — Ticket #2417)

> 🔴 **Ticket #2417:** A Browser Test flagged nearly all text on every page (headings, nav links, form labels, the brand name) as rendering invisible — white-on-white. On investigation, no CSS rule was found that explicitly set color to white; every element correctly used `var(--color-text)` / `var(--color-text-muted)`. The suspected trigger is the CSS custom-property cascade breaking under conditions such as a delayed/partial CSS chunk load during deployment, or the browser's forced-dark-mode auto-invert kicking in because the page never declares its own color scheme — in both cases, a variable-only color declaration with no fallback resolves to nothing (effectively transparent/inherited), while an auto-inverted page with light variables can also wash out to white-on-white.

**Root cause:** Every text color in the project was expressed purely as `var(--color-text)` with no fallback, and no page declared `color-scheme: light` to opt out of the browser's automatic dark-mode color inversion for pages that don't provide their own dark theme. When the variable cascade is unavailable for any reason (CSS load timing, forced-colors/dark-mode inversion, a future theming refactor that drops a variable), text has no color to fall back to and disappears.

**MANDATORY:**

1. **Declare `color-scheme: light` in `globals.css`** (or `color-scheme: light dark` only if the project actually implements a dark theme) so browsers do not attempt to auto-invert colors on a page that has no dark-mode styles of its own:
   ```css
   /* ✅ src/app/globals.css */
   :root {
     color-scheme: light;
   }
   ```

2. **Every CSS custom property used for text color MUST include a hardcoded fallback value**, so a missing/unresolved variable still renders legible text instead of disappearing:
   ```css
   /* ✅ CORRECT: fallback keeps text visible even if --color-text is ever unavailable */
   .pageTitle {
     color: var(--color-text, #1a1a1a);
   }
   .label {
     color: var(--color-text-muted, #6b7280);
   }

   /* ❌ WRONG: no fallback — an unresolved variable leaves color unset (inherits/transparent) */
   .pageTitle {
     color: var(--color-text);
   }
   ```

3. **Give heading elements (`h1`/`h2`/`h3`) an explicit color** instead of relying purely on inheritance from `body`, since a heading nested inside a component with its own (possibly broken) color context can silently lose the inherited value:
   ```css
   h1, h2, h3 {
     color: var(--color-text, #1a1a1a);
   }
   ```

4. **Write a regression test that checks for the anti-pattern, not just a screenshot**: scan the project's CSS module files for any `color: var(--` declaration missing a fallback, and assert `color-scheme` is declared in `globals.css`:
   ```typescript
   it('all text-color CSS variables have a hardcoded fallback', () => {
     const css = fs.readFileSync('src/app/globals.css', 'utf-8');
     expect(css).toMatch(/color-scheme:\s*light/);
   });
   ```

5. **This is a defensive-hardening rule, not a "find the bug that made text white" rule** — apply it even when (as here) no literal `color: white` is found, because the goal is to make the text-color system resilient to cascade failures, not to chase a single root cause that may not exist in the code itself.

---

# Part 118: A Denormalized Status/Availability Column MUST Be Derived Live From Its Governing Relation in Every Route That Reads It — Never Trusted as Independently Stored Truth (MANDATORY — Tickets #2427, #2426, #2425)

> 🔴 **Tickets #2427, #2426, #2425 (same root cause, three tickets):** A caregiver/patient matching feature stored `is_available` on `caregivers` and `status` on `patients` — both **duplicating** what a row's presence in the `matching` table already proves. New dummy data was inserted directly into `matching` without also updating the duplicated columns, so the columns went stale: assigned caregivers showed `가능`(available) and unassigned ones showed `불가능`; matched patients all showed `대기중`(waiting) instead of `매칭완료`. The list API (`/api/caregivers`, `/api/patients`) and the caregiver-detail API were fixed first to derive the value from `matching` via `LEFT JOIN` — but the **patient-detail** route (`/api/patients/[id]`) and the **dashboard aggregate** (`/api/dashboard/stats`) still read the raw stale column, so the same underlying bug kept resurfacing ticket after ticket even though each individual fix was correct.

**Root cause:** whenever a boolean/enum column's value is fully determined by the existence (or attributes) of a related row — "is this caregiver assigned" ⇔ "does a `matching` row reference them" — storing that value a second time creates two sources of truth that WILL drift: seed/dummy-data scripts, manual DB edits, admin tools, and partial migrations routinely write one without the other.

**MANDATORY:**

1. **Identify denormalized status columns before writing a query against them.** If a column's value could be computed with `EXISTS (SELECT 1 FROM <relation> WHERE ...)` or a `JOIN`, treat it as a cache, not truth. Ask: "is there a table whose row presence/content already implies this value?" If yes, the column is denormalized.
2. **Derive the value with a JOIN/subquery in every route that returns it** — list, detail, filter, sort, and any aggregate/dashboard count — not just the endpoint named in the bug report:
   ```sql
   -- ✅ CORRECT: derive from the relation that defines availability
   SELECT c.*, CASE WHEN m.matching_id IS NOT NULL THEN 0 ELSE 1 END AS is_available
   FROM caregivers c
   LEFT JOIN matching m ON m.caregiver_id = c.id AND m.status = 'ACTIVE'
   ```
   ```sql
   -- ❌ WRONG: trusts a column that can independently drift from the relation
   SELECT c.*, c.is_available FROM caregivers c
   ```
3. **When you find and fix one occurrence of this pattern, `git grep` the raw column name across the whole repo and fix every occurrence in the same ticket** — list route, detail route, PUT/edit self-heal, and any dashboard/stats aggregate that `SUM()`s or `COUNT()`s the raw column. A partial fix (list route derives correctly, detail route doesn't) produces exactly the "some pages show the truth, some don't" symptom seen across Tickets #2427/#2426/#2425 — this is the same class of bug as Part 114/115's "sweep every entry point," applied to derived-data consistency instead of navigation.
4. **On write (PUT/PATCH), prefer correcting the stored column to match the derived truth (self-heal) over trusting the client-submitted value for it**, so edits made through the app gradually repair stale rows instead of re-entrenching them.
5. **Regression test:** seed a relation row (e.g. an active `matching`) whose FK'd entity's raw stored status column is deliberately WRONG (e.g. `is_available = 1` while a matching row exists), and assert every route under test — list, detail, filter/sort, dashboard aggregate — returns the value derived from the relation, not the stale column.

---

# Part 119: Splitting a Column Into a Child Table Requires an Idempotent Data Backfill BEFORE the DROP COLUMN — Never Drop-and-Lose (MANDATORY — Ticket #2422)

> 🔴 **Ticket #2422 (CODE REVIEW, severity critical):** A prior ticket normalized `elderly_assessments.family_composition` and `emergency_contact` into new child tables (`assessment_family_members`, `assessment_emergency_contacts`) and had `ensureSchema()` unconditionally `dropColumn()` the two legacy columns — with **no migration moving the existing column values into the new child tables first**. Because `ensureSchema()` runs on every dev/RC/prod boot, and **RC and prod share the same PROD RDS database** (see RC deployment architecture), the DROP would have executed against real production data on the very next deploy, permanently destroying every elderly person's family-composition and emergency-contact records with no recovery path.

**This is a stricter, additional requirement on top of Part "Dropping or Renaming a DB Column Means Sweeping Every Code Reference" above** — that section covers code references breaking; this one covers **data loss**, which applies specifically when a DROP is part of moving a column's *values* (not just its schema presence) into a new location (a child table, a renamed table, a JSON blob, etc.).

**MANDATORY whenever `ensureSchema()` (or any migration) DROPs a column whose values are meant to live on in a new location:**

1. **Never add the `dropColumn()` call in the same change as the schema that introduces its replacement, unless a backfill runs first and is verified to complete before the drop executes.** The backfill and the drop are two migration steps, not one — write the backfill as its own idempotent function called immediately before the drop:
   ```typescript
   // ✅ CORRECT: backfill non-empty legacy values into the child table, THEN drop
   async function backfillLegacyColumnToChildTable(
     pool: Pool, legacyColumn: string, childTable: string, childColumn: string
   ): Promise<void> {
     await pool.execute(
       `INSERT INTO ${childTable} (assessment_id, ${childColumn}, sort_order)
        SELECT id, SUBSTRING(${legacyColumn}, 1, 255), 0
        FROM elderly_assessments ea
        WHERE ea.${legacyColumn} IS NOT NULL AND TRIM(ea.${legacyColumn}) <> ''
          AND NOT EXISTS (
            SELECT 1 FROM ${childTable} ct WHERE ct.assessment_id = ea.id
          )`
     );
   }

   // in ensureSchema(), in this order:
   await backfillLegacyColumnToChildTable(pool, 'family_composition', 'assessment_family_members', 'family_composition');
   await backfillLegacyColumnToChildTable(pool, 'emergency_contact', 'assessment_emergency_contacts', 'emergency_contact');
   await dropColumnIfExists('elderly_assessments', 'family_composition');
   await dropColumnIfExists('elderly_assessments', 'emergency_contact');
   ```
2. **Guard the backfill with a `NOT EXISTS` (or equivalent) check so re-running it on a boot where the migration already succeeded is a safe no-op** — `ensureSchema()` runs on every boot, and the legacy column may already be dropped by the time this runs a second time.
3. **If the legacy column no longer exists (already dropped on a prior boot), the backfill query will throw `ER_BAD_FIELD_ERROR` — catch and ignore specifically that error code, not all errors**, so the backfill degrades to a no-op once migrated instead of blocking `ensureSchema()` forever:
   ```typescript
   try {
     await backfillLegacyColumnToChildTable(pool, 'family_composition', 'assessment_family_members', 'family_composition');
   } catch (err: unknown) {
     const mysqlErr = err as { code?: string };
     if (mysqlErr.code !== 'ER_BAD_FIELD_ERROR') throw err; // any other failure must abort — see rule 4
   }
   ```
4. **Let a genuine backfill failure propagate and abort `ensureSchema()` — do NOT let the `dropColumn()` call be reached if the backfill didn't complete.** A caught-and-swallowed backfill error followed by an unconditional drop is the same bug as no backfill at all.
5. **Prefer a two-release migration for anything touching data on a shared/prod database (RC and prod share PROD RDS — see RC deployment architecture): ship the backfill + keep the legacy column (read-only) in one release, verify row counts match, and only DROP in a later release once verified.** An immediate same-release DROP is acceptable only for columns verified to be empty/hallucinated (see the DROP COLUMN section above), never for columns known to hold real user data.
6. **Regression test:** seed a row with a non-empty legacy column value and no corresponding child-table row; run the migration; assert (a) a child-table row now exists with the migrated value, (b) running the migration a second time does not insert a duplicate row, and (c) if the legacy column is already absent, the migration completes without throwing.

---

# Part 120: In an Admin Project (`SOURCE_DB_*` Configured), Any Table Consumed by the Source App's Own Frontend MUST Use `getSourcePool()`, Never `getPool()` (MANDATORY — Ticket #2523)

> 🔴 **Ticket #2523:** An admin project's content-management feature for 特定商取引法 (legal commerce notice) content stored its `legal_commerce_documents` table in the admin's OWN database (`getPool()` → `p{admin}_db`) instead of the source project's database (`getSourcePool()` → `p{source}_db`). The admin's management UI could read/write the table fine, but the SOURCE app's own homepage — which is a completely separate repository — has no access to the admin's DB, so it could never display the content the admin team was editing. The fix required migrating every CRUD function to `getSourcePool()` AND adding a one-time idempotent `DROP TABLE IF EXISTS` migration to remove the orphaned copy from the admin's own DB.

**Applies only to admin projects** — i.e. projects where `SOURCE_DB_*` env vars are injected (the project has `db_source_project_id` set; see CLAUDE.md "Admin Projects"). If a project has no `SOURCE_DB_*` block, this Part does not apply — use `getPool()`/`getSourcePool()` per the normal single-DB pattern.

**Before writing any new table/CRUD in an admin project, ask: "who reads this data?"**
1. **If ONLY the admin's own management screens read/write this table** (e.g. admin user accounts, admin audit log, admin-only config) → it belongs in the admin's own DB. Use `getPool()`.
2. **If the SOURCE app's end-user-facing frontend needs to read (or write) this table** (e.g. legal notices, FAQ, terms, any content rendered on the source app's public pages) → it belongs in the SOURCE database, because the source app's own code — a separate repository — only ever connects to its own DB, never to the admin's. Use `getSourcePool()` for ALL CRUD on this table, and do NOT create the table in the admin's own DB at all.
3. **Grep the same file for an already-established pattern before choosing:** most admin content-repo files already have working examples (e.g. `notices`, `faq`, `terms` functions using `getSourcePool()`). Follow the EXACT pool used by the sibling functions in the same repo file for the same category of source-consumed content — do not introduce a new pool choice for a superficially different table.
   ```typescript
   // ✅ CORRECT — content the source app's homepage renders: use getSourcePool()
   export async function listCommerceDocs(): Promise<CommerceDoc[]> {
     const pool = getSourcePool();
     const [rows] = await pool.execute('SELECT * FROM legal_commerce_documents ...');
     return rows as CommerceDoc[];
   }

   // ❌ WRONG — table never reachable by the source app's own frontend
   export async function listCommerceDocs(): Promise<CommerceDoc[]> {
     const pool = getPool(); // admin's own DB — source app can't see this
     ...
   }
   ```
4. **Never run DDL (`CREATE TABLE`, `ALTER`, `DROP`) against `getSourcePool()`.** Schema for source-owned tables must be created by a ticket in the SOURCE project itself (its own `ensureSchema()`), never from the admin project — the admin only performs DML (SELECT/INSERT/UPDATE/DELETE) against `SOURCE_DB_*`. If the required table doesn't exist yet on the source side, say so in the ticket's solution and emit a ` ```needs-source-table``` ` block (see CLAUDE.md "Data-ownership UX") rather than creating it in the admin's own DB as a workaround.
5. **If a bug/audit reveals a table was wrongly created in the admin's own DB when it should live on the source**, the fix has two parts, not one: (a) migrate the CRUD functions to `getSourcePool()`, AND (b) add an idempotent `DROP TABLE IF EXISTS` migration scoped to `getPool()` ONLY (never `getSourcePool()`) to clean up the orphaned copy — leaving the orphaned table behind is itself a lingering source of confusion about where the real data lives.
6. **Regression test:** assert the CRUD functions for source-consumed content call `getSourcePool()` (not `getPool()`), and that `createTables()`/`ensureSchema()` for the admin's own DB does NOT create the source-owned table.

---

# Part 121: A Newly-Added Field in an Existing Multi-Field Form Section MUST Reuse That Section's Established Layout Component — Never a Different Layout Component Borrowed From Elsewhere in the File (MANDATORY — Ticket #2516)

> 🔴 **Ticket #2516 (`[Browser Test]`):** A housing-environment form section laid out every field as a 2-column `fieldRow` (label left, controls right) — EXCEPT one field (衛生状態 / hygiene condition), which used a different, pre-existing `scoreItem` component (a vertical flex-column layout used elsewhere in the same file for a different kind of section). The result: every sibling field in the section showed its controls in the right column, while this one field showed its label, then its buttons, then its checkbox, all stacked in the left column — visually inconsistent with every neighboring row for no functional reason.

**MANDATORY when adding a field to an existing form section (edit or detail view) that already has an established row layout:**
1. **Identify the layout component/class used by the OTHER fields already in that section** (e.g. `FieldRow`, `fieldRow` CSS class) before writing the new field's markup — do not reach for a different layout component that happens to exist elsewhere in the same file just because it renders similar-looking controls (radio chips, checkboxes).
2. **A component that "looks right" in isolation is still wrong if it doesn't match the section's established row shape.** `ScoreItem` and `FieldRow` may both render "label + buttons + checkbox," but if `FieldRow` is what every sibling in this section uses, the new field must use `FieldRow` too — reusing "a" layout pattern from the file is not the same as reusing "the" layout pattern of the section being edited.
3. **When the existing sibling code repeats a small pattern for each control type** (e.g. a `StringRadioGroup` / `BoolRadioGroup` per field), extract or reuse the same generic primitive for the new field's controls rather than inventing a bespoke rendering — matching both the outer row layout AND the inner control primitive is what makes the new field indistinguishable from its siblings.
4. **Apply the fix in BOTH the edit view and the detail/read-only view** if the section has both — a layout inconsistency introduced in one is often mirrored or needs correcting in the other.
5. **Regression test:** assert the new field's row renders via the SAME layout as an existing sibling field (e.g. both produce a `fieldRow`-classed container, or both are queried the same way in tests) rather than asserting only that the field's data displays correctly — a test that only checks the value would have passed even with the wrong layout.

---

# Part 122: Rendering Admin/Cross-Project-Authored HTML on a Public Page Requires Server-Side Sanitization, and a Route-Scoped CSP MUST Use a Nonce — Never a Bare `script-src 'self'` (MANDATORY — Tickets #2533, #2534)

> 🔴 **Ticket #2533 (`[CODE REVIEW]`):** The public, unauthenticated `/legal-commerce` page (`force-dynamic`, linked from the footer/sitemap) rendered `legal_commerce_documents.content` — a column written by a **separate admin project** over `SOURCE_DB_*` (see Part 120) — via `dangerouslySetInnerHTML` with no sanitization. Because that content is authored by different, cross-project code (input validation there is out of this repo's control, and an admin-account compromise is a realistic threat), any `<script>` an attacker gets into that column executes in every visitor's browser: stored XSS on a public page.
>
> 🔴 **Ticket #2534 (`[Browser Test]`, same page, filed the next cycle):** The fix for #2533 added a static `Content-Security-Policy: script-src 'self'; object-src 'none'` header scoped to `/legal-commerce` via `next.config.ts`. A bare `script-src 'self'` blocks Next.js's OWN required inline bootstrap scripts (`__NEXT_DATA__`, the hydration runtime) just as effectively as it blocks an attacker's — `window.__NEXT_DATA__` stayed `undefined`, React never attached to the DOM, and every interactive element on the page (including the ログアウト button) went dead. The page LGTM'd visually (SSR HTML still renders) which is why this class of bug reaches Browser Test instead of being caught by casual review — you must actually click something and check the console, not just look at the page.

**Rule 1 — sanitize, don't trust, ANY HTML column written by code outside this repository before rendering it with `dangerouslySetInnerHTML`.** This includes admin-project content over `getSourcePool()`/`SOURCE_DB_*` (Part 120), any other cross-project write path, and any user-submitted rich text.
1. Add a small server-side sanitizer using the `sanitize-html` package (Node-safe, works in a Next.js Server Component — do NOT use browser-only DOMPurify without the `jsdom` bridge in a server context):
   ```typescript
   // src/lib/sanitizeCommerceHtml.ts (or a name matching what's actually stored)
   import sanitizeHtml from 'sanitize-html';

   export function sanitizeCommerceHtml(raw: string): string {
     return sanitizeHtml(raw, {
       allowedTags: ['h1', 'h2', 'p', 'dl', 'div', 'dt', 'dd', 'a', 'ul', 'li', 'strong', 'br'], // match the ACTUAL tags the source content uses — grep existing seed/admin rows first, don't guess a generic list
       allowedAttributes: { a: ['href', 'class'], '*': ['class'] },
       allowedSchemes: ['http', 'https', 'mailto'], // rejects javascript:, data: by omission
     });
   }
   ```
2. Call the sanitizer **immediately before** the `dangerouslySetInnerHTML` call, in the same Server Component that renders the content — do not rely on sanitization having already happened at write time in the OTHER project's admin repo (defense in depth: that repo can drift, or you may not control it at all):
   ```tsx
   // ✅ CORRECT
   <div dangerouslySetInnerHTML={{ __html: sanitizeCommerceHtml(doc.content) }} />
   // ❌ WRONG — raw cross-project HTML rendered unsanitized
   <div dangerouslySetInnerHTML={{ __html: doc.content }} />
   ```
3. **Regression test:** render the page/component with a payload containing `<script>`, an `onerror=` attribute, a `javascript:` href, and a `<style>` tag; assert none of them survive in the rendered output while the legitimate allowed tags (from real seed content) do.
4. If the admin side of the same cross-project pipeline is in scope of the current ticket, apply the identical sanitizer there too on write — but a missing admin-side sanitizer is never a reason to skip sanitizing on the read/render side; the render side is the one actually exposed to visitors.

**Rule 2 — if a ticket asks for a CSP header on a Next.js page/route, it MUST be nonce-based, never a bare `script-src 'self'` (or any static allowlist).** Next.js injects inline `<script>` tags at runtime (hydration payload, `next/script` `strategy="afterInteractive"`) that a static `'self'` source cannot cover, and the actual script hash changes on every build.
1. Generate a per-request nonce in `middleware.ts` and add the route to `config.matcher` so the middleware actually runs on it (a CSP added only in `next.config.ts` with no matching middleware entry is a page that still gets the header but never gets a nonce — the exact #2534 failure):
   ```typescript
   // middleware.ts
   import { NextResponse, type NextRequest } from 'next/server';

   function cspResponseFor(req: NextRequest): NextResponse {
     const nonce = Buffer.from(crypto.randomUUID()).toString('base64');
     const csp = `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'; object-src 'none'`;
     const requestHeaders = new Headers(req.headers);
     requestHeaders.set('x-nonce', nonce); // Next.js reads this to auto-tag its own inline scripts
     const res = NextResponse.next({ request: { headers: requestHeaders } });
     res.headers.set('Content-Security-Policy', csp);
     return res;
   }

   export function middleware(req: NextRequest) {
     if (req.nextUrl.pathname.startsWith('/legal-commerce')) return cspResponseFor(req);
     return NextResponse.next();
   }

   export const config = { matcher: ['/legal-commerce'] }; // MUST include the CSP'd route(s)
   ```
2. Do NOT add the CSP as a static header in `next.config.ts` `headers()` — a static config can't vary the nonce per request, which is the entire point.
3. Any Server Component under a CSP'd route that needs to pass a nonce to a `<Script>` (e.g. a service-worker registration) must become `async`, read `(await headers()).get('x-nonce')`, and pass it as the `nonce` prop:
   ```tsx
   // app/layout.tsx (or the CSP'd route's own layout)
   import { headers } from 'next/headers';

   export default async function RootLayout({ children }: { children: React.ReactNode }) {
     const nonce = (await headers()).get('x-nonce') ?? undefined; // undefined on routes without the CSP — no effect there
     return (
       <html lang="ja">
         <body>
           <Script id="sw-register" nonce={nonce} strategy="afterInteractive">{`/* ... */`}</Script>
           {children}
         </body>
       </html>
     );
   }
   ```
4. Third-party cross-origin scripts (e.g. Google Analytics — see the GA/GTM section above) are a SEPARATE concern from inline-script nonces — a strict `script-src` will also block them unless their origin is explicitly allowlisted. Do not silently widen the CSP to fix this; either scope the CSP to routes that don't load third-party scripts, or explicitly add the required origins to `script-src`.
5. **Regression test — both directions, not just one:**
   - CSP presence/content: assert the response header exists on the target route with a `nonce-` token and `strict-dynamic`.
   - **Hydration is not broken**: an integration/E2E-style test (or at minimum a jsdom test asserting `layout.tsx` passes `nonce` through, per the existing `layout-csp-nonce.test.ts` pattern) — a CSP test suite that only checks the header string, and never verifies the page still hydrates, is exactly how #2534 shipped on top of the #2533 fix undetected.
6. **Before adding any new route-scoped CSP, check `middleware.ts` `config.matcher` and `next.config.ts` `headers()` for an existing pattern from a prior ticket (e.g. `/legal-commerce`) and reuse the same nonce-generation helper** rather than writing a second, possibly-inconsistent implementation per route.

---

# Part 123: IME Composition Must Never Be Interrupted by `onChange` Value Transformation — Normalize on `blur`/Submit Only, Never Mid-Composition (MANDATORY — Tickets #2600, #2601)

> 🔴 **Ticket #2600 (systemic sweep, 18 fields):** a codebase grep found ZERO `compositionstart`/`isComposing` references and ZERO full-width→half-width conversion utility, while several numeric/postal-code/verification-code inputs stripped or transformed characters directly inside `onChange` (`.replace(...)`) or used `type="number"` (which blanks the field the instant a full-width digit is entered, before IME conversion is confirmed). Because a controlled input's `value` is rewritten on every `onChange`, doing this WHILE an IME composition is in progress forcibly interrupts the composition — keystrokes are silently dropped and the user cannot finish typing. This blocked new users at the sign-up verification-code screen (a total blocker, not a cosmetic bug).
>
> 🔴 **Ticket #2601 (regression / incomplete rollout of #2600):** the frequency-count field was in #2600's file list, but its `onChange` still called the raw full-width→half-width conversion directly — only most fields were migrated to the onBlur-only pattern, and this one was missed. Browser Test caught it as a still-broken IME field the very next cycle. **A bulk fix across N fields is only as strong as its weakest field** — after a sweep like this, verify every listed field individually; don't assume "the pattern was applied" because the majority were.

**MANDATORY rule: while the user is actively composing text via IME (Japanese/Korean/Chinese input), the controlled input's displayed value MUST NOT be rewritten by application code.** Normalization (full-width→half-width, digit-only filtering, hyphen stripping, etc.) belongs in `onBlur` (or immediately before a search/judgement/submit), never in `onChange`.

1. **Never call `.replace()` / character-filtering logic inside `onChange` for any field a Japanese/Korean/Chinese user might type into with IME active** — postal codes, verification codes, insured-numbers, phone numbers, frequency counts, height/weight, floor counts all qualify. `onChange` should only do `setState(e.target.value)` — reflect the raw value, nothing else.
2. **Never use `type="number"` for a field a user might enter via IME full-width digits.** The browser blanks a `type="number"` input the instant it can't parse the current (still-composing) value — indistinguishable from data loss to the user. Use `type="text"` + `inputMode="numeric"` (or `inputMode="decimal"` for a fractional value like height/weight) to keep the numeric keyboard on mobile without native parsing.
3. **Centralize the normalization function in ONE file** (e.g. `src/utils/numericInput.ts`), parameterized by an allowed-character mode (`digits` / `digits-hyphen` / `decimal` / `zenkaku-only`), and have every consuming field import it — do not hand-roll the same full-width→half-width regex per field. (This is exactly how #2601 happened: a field with a bespoke inline transform instead of a call to the shared function was invisible to a "did every field migrate?" check.)
4. **Apply normalization at exactly these points, and no others:**
   - `onBlur` — rewrite the displayed value to its normalized form.
   - Immediately before using the value for **judgement** (e.g. "is this postal code 7 digits, trigger auto-search?") — judge the NORMALIZED value even if the field hasn't been blurred yet; do not force-normalize the display just to make the judgement.
   - Immediately before **save/submit** (`parseInt`/`parseFloat`/trim) as a backstop for a field that never receives a blur event (e.g. programmatic submit).
5. **`isComposing` guard for any field whose underlying state type is strictly `number` (not `string`):** if the state can't hold an in-progress string like `"１２"`, guard the state-write with `e.nativeEvent.isComposing` (or a `compositionstart`/`compositionend` pair) so a mid-composition keystroke doesn't force an early parse.
6. **After any multi-field sweep like this, verify each field independently** — grep for the OLD pattern (`.replace(` inside the changed component's `onChange`, or `type="number"`) across the whole file list from the ticket, one by one, and confirm zero remaining hits.
7. **Regression test (MANDATORY per field):** simulate `onChange` firing with an intermediate/uncommitted composition value and assert the displayed value is NOT transformed; then simulate `onBlur` and assert the value IS normalized. A test that only checks the final normalized value (post-blur) would still pass with the bug present — #2601's broken field also normalized correctly on blur; the bug was specifically the onChange-time interruption.

```tsx
// ✅ CORRECT — src/utils/numericInput.ts (single shared definition, all fields import this)
export type NumericInputMode = 'digits' | 'digits-hyphen' | 'decimal' | 'zenkaku-only';

export function normalizeNumericInput(value: string, mode: NumericInputMode): string {
  let out = value
    .replace(/[０-９]/g, d => String.fromCharCode(d.charCodeAt(0) - 0xFEE0)) // full→half digits
    .replace(/[．]/g, '.')
    .replace(/[－ー−‐―]/g, '-');
  switch (mode) {
    case 'digits': return out.replace(/[^0-9]/g, '');
    case 'digits-hyphen': return out.replace(/[^0-9-]/g, '');
    case 'decimal': return out.replace(/[^0-9.]/g, '');
    case 'zenkaku-only': return out; // e.g. phone number — convert width only, keep separators as typed
  }
}

// Field component
const [raw, setRaw] = useState('');
<input
  type="text"
  inputMode="numeric"
  value={raw}
  onChange={e => setRaw(e.target.value)}                          // ✅ no transformation mid-composition
  onBlur={() => setRaw(normalizeNumericInput(raw, 'digits'))}      // ✅ normalize only on blur
/>

// ❌ WRONG — interrupts IME composition, drops keystrokes
<input
  type="number"                                                    // ❌ blanks on unparseable full-width digit
  value={raw}
  onChange={e => setRaw(normalizeNumericInput(e.target.value, 'digits'))}  // ❌ rewrites value while composing
/>
```

---

# Part 124: A Required-Field Asterisk (`*`) Must Match the Field's ACTUAL Validation Requiredness — Update Both Together (MANDATORY — Ticket #2597)

> 🔴 **Ticket #2597 (`[Browser Test]`):** a postal-code field displayed a required asterisk (`〒 郵便番号 *`) inherited from a shared address-input component's default styling, but the form's actual completion gate never required it — the form could be submitted with the field empty. The visual marker told users the field was mandatory while the code disagreed. This is the mirror image of an under-validation bug: instead of accepting bad data, it confuses/blocks users into over-providing data the spec says is optional.

1. **When a shared field component (e.g. `JapaneseAddressInput`) is reused in a context where one of its fields is optional while the component's default styling marks it required, add an explicit prop** (e.g. `postalCodeRequired?: boolean`, default `true` to preserve existing callers) rather than hand-editing the shared component's markup per caller or leaving the mismatch in place.
2. **The asterisk and the actual required-ness must be driven by the SAME source.** Do not hardcode `*` in JSX while validation logic reads a separate `required` flag/schema — if the component takes a `required`/`postalCodeRequired` prop, the label markup must branch on that exact prop.
3. **When a ticket changes whether a field is required, grep for BOTH the label markup (`*`, `(必須)`, `（任意）`) AND the validation/gating logic (`canGoNext`, Zod/Yup schema, server-side `required` check)** — changing one without the other reintroduces this exact bug in the opposite direction.
4. **Regression test:** assert the rendered label matches the field's actual requiredness for each caller/prop combination (e.g. default caller shows `*`, `required={false}` caller shows `（任意）` and omits `*`), AND assert the form's submit/next gate does not require a value when the label says optional.

---

# Part 125: Multiple Input Modes/Tabs/Branches Sharing One State Object Must Own Independent Local State and Reset On Entry (MANDATORY — Tickets #2610, #2611)

> 🔴 **Ticket #2610 (`[Browser Test]`):** A region-picker component offered two tabs for the same target value — 「都道府県・市区町村から選択」 and 「郵便番号から入力」 — both writing into one shared `value`/state object owned by the parent. Switching tabs unconditionally reset that shared value (and the picker's internal state), so a prefecture+city already selected on tab① vanished the instant the user merely glanced at tab②, and vice versa for a postal-code lookup on tab②. The user lost real input just by switching tabs, with no warning.
>
> 🔴 **Ticket #2611 (`[Browser Test]`, same component, different bug):** the SAME shared state object was also reused across two entirely different **flow branches** — the 「いいえ」 path's region-picker (tab②, postal code) and the 「はい」 path's facility direct-input form (its own 郵便番号 field). Because both bound to one `address` state that was never cleared on branch entry, a postal code entered in the 「いいえ」 path leaked into the unrelated 「はい」 path's form after the user backed out and switched branches — pre-filling a field with stale data from a completely different flow.

Both bugs are the same root cause from opposite angles: **one shared state object is being made to serve multiple UI contexts (tabs, or alternate flow branches) that are not actually the same input.** Tab-switch code over-cleared it (mode 1 → losing legitimate cross-tab work); branch-switch code under-cleared it (mode 2 → leaking stale cross-branch data).

**MANDATORY when a component offers multiple tabs/modes that can each independently produce the same target value, or when a component/state is reused across more than one distinct flow branch:**
1. **Each tab/mode keeps its OWN local state** (e.g. tab①'s `selectPrefecture`/`selectCity`, tab②'s `postal`/`postalPrefecture`/`postalCity`), not one shared field both tabs read and write. Switching tabs must only change which tab is *displayed* — it must never clear or overwrite the other tab's already-entered state. Propagate the *active* tab's state up to the parent/shared value on change, not on every tab switch.
2. **Never reset shared/picker state as a side effect of switching tabs.** If the parent needs a single canonical value (e.g. for a "완료" gate), derive it from whichever tab is currently active/complete — do not force both tabs through one mutable slot that a switch clears.
3. **When the SAME state object or component instance is reused across different flow branches** (e.g. a shared `address` state behind two different buttons/paths that lead to unrelated forms), **explicitly reset it to empty at the point each branch is entered** (the branch-selection click handler), exactly the way any other per-branch state (e.g. `selectedFacility`) is already reset there. Do not assume a value only makes sense in the branch it was entered in — without an explicit reset it persists and leaks into the next branch that happens to bind the same state shape.
4. **Regression tests (both directions):**
   - Tab-switch preservation: select/enter a value on tab①, switch to tab②, switch back to tab①, assert the original value/selection is still intact (and vice versa for tab②'s own value).
   - Cross-branch isolation: enter a value on one flow branch, back out, enter the OTHER flow branch, and assert the field bound to the shared state is empty (not carrying over the first branch's value).

---

# Part 126: Kana Filter/Search Matching Must Normalize BOTH the Query and the Stored Value to the Same Width, Not Just the Same Script (MANDATORY — Ticket #2609)

> 🔴 **Ticket #2609 (`[Browser Test]`):** A city filter's placeholder advertised hiragana input (`絞り込み（例: よこはま）`), and a prior fix (#2608) already converted hiragana query input to katakana before matching. But the DB's `city_kana` column stores **half-width** katakana (e.g. `ｱｲｶﾜﾏﾁ`), while the hiragana→katakana conversion produced **full-width** katakana (e.g. `アイカワマチ`). Full-width ≠ half-width byte-for-byte, so the filter matched zero rows for hiragana input — the dropdown went completely blank — even though the placeholder explicitly told users to type hiragana. Kanji input (`横浜`) worked only because it matched `city_kanji`, a different column, masking the bug.

Converting between **scripts** (hiragana↔katakana) is not the same normalization as converting between **widths** (full-width↔half-width). A filter/search comparison must normalize away both axes of variation on **both sides of the comparison** — the user's query AND the stored value it's matched against — or matches silently fail for whatever variant the stored data actually uses.

1. **Before matching a Japanese text filter against a stored column, check what width/script the column ACTUALLY stores** (query the real data, don't assume) — half-width katakana, full-width katakana, or hiragana all appear in real datasets depending on the upstream source (e.g. an external prefecture/city master import).
2. **Normalize width with `String.prototype.normalize('NFKC')`** (or an equivalent explicit half↔full-width map) **in addition to** any script conversion (hiragana→katakana), and apply the SAME normalization pipeline to both the query string and the stored value before comparing — never normalize only one side.
   ```typescript
   // ✅ normalizes width AND script on both sides before compare
   function normalizeKanaWidth(s: string): string {
     return s.normalize('NFKC'); // full-width katakana/digits → half-width; hiragana untouched
   }
   const query = normalizeKanaWidth(hiraganaToKatakana(rawQuery));
   const matches = cities.filter(c => normalizeKanaWidth(c.city_kana).includes(query));
   ```
3. **Do not assume a previous partial fix (e.g. a script conversion alone) fully solved a "user typed X, filter returned nothing" bug.** Reproduce with the EXACT stored data form (pull a real row, don't hand-type a plausible-looking test fixture) — a test fixture typed in full-width katakana would have passed while the production half-width data still failed.
4. **Regression test:** seed test data using the **real stored width** for the column under test (e.g. half-width `city_kana` if that's what production has), then filter with hiragana input and assert matching rows are returned — a test using full-width fixture data would not have caught this bug.
# Part 127: Replacing Emoji With Icon-Font `<span>` Markup Requires Auditing Every Consumer of That String (MANDATORY — Ticket #3184)

> 🔴 **Cascading Bug (Tickets #3184, #3187, #3192):** Ticket #3184 replaced broken SMP-range emoji (rendering as ⊠) with `<span class="material-symbols-outlined" aria-hidden="true">icon_name</span>` markup across 6 static HTML pages in `public/` — correctly following the existing icon-font migration precedent (see the Unicode-emoji-version guidance elsewhere in this guide). This single, correct change broke TWO other places that consumed the same string:
> - **#3187**: A regex literal matching the icon+label text contained an **unescaped `/` inside the literal `</span>` substring**, which prematurely terminated the regex literal — the characters after it were parsed as regex flags, throwing `SyntaxError: Invalid regular expression flags` and crashing the entire `<script>` block, including the `DOMContentLoaded` handler that dismisses a loading overlay (page stuck loading forever).
> - **#3192**: Code injected the icon-containing string via `.textContent =` instead of `.innerHTML =`, so the `<span>...</span>` markup rendered as literal escaped text (`<span class="material-symbols-outlined">...`) instead of as an icon.

**Whenever you replace a raw emoji character with `<span class="material-symbols-outlined">icon_name</span>` (or any HTML-tag-bearing string), you MUST search the codebase for every place that reads, writes, or matches the old string, and update each one:**

1. **Regex literals matching the string** — if the pattern is built as a JS regex **literal** (`/.../ `) rather than `new RegExp(...)`, any `/` inside the pattern (including inside an embedded `</span>`, `</div>`, etc.) MUST be escaped as `\/`, or the literal terminates early and everything after it is misparsed as flags:
   ```javascript
   // ❌ WRONG: unescaped / inside </span> terminates the regex literal early
   const re = /<span class="material-symbols-outlined">assignment<\/span>/; // still fix this
   const reBroken = /<span class="material-symbols-outlined">assignment</span>/; // SyntaxError: Invalid regular expression flags

   // ✅ CORRECT: escape every / inside the pattern, or use new RegExp() with a plain string
   const re = /<span class="material-symbols-outlined">assignment<\/span>/;
   const re2 = new RegExp('<span class="material-symbols-outlined">assignment</span>');
   ```
   Also reconsider whether matching against `innerText`/rendered text (which never contains HTML tags) is even the right target — match against the actual source string or `innerHTML` instead.
2. **`.textContent` vs `.innerHTML` assignments** — a string that now contains HTML tags (`<span>...</span>`) MUST be assigned via `.innerHTML`, never `.textContent` (which escapes tags as literal text and shows them as visible text instead of rendering the icon):
   ```javascript
   // ❌ WRONG: renders literal "<span class=...>...</span>" as visible text
   el.textContent = `<span class="material-symbols-outlined">assignment</span> コピー`;

   // ✅ CORRECT: renders the icon
   el.innerHTML = `<span class="material-symbols-outlined">assignment</span> コピー`;
   ```
3. **Grep before and after the change**: `grep -rn "old_emoji_char_or_string" .` to find every consumer BEFORE replacing, and re-test every one of them (not just the visual rendering location) after the replacement.

---

# Part 128: Nullable Fields Propagating Into Shared Helpers — Centralize Null-Handling Policy in the Helper, Not at Call Sites (MANDATORY — Tickets #3189, #3191)

> 🔴 **Follow-on Bug (Ticket #3191, caused by Ticket #3189):** A field (`nurse.ward_id`) was widened from `number` to `number | null` in #3189, which broke a shared helper `assertAdminManagesWard(user, wardId: number)` — its parameter type no longer matched the now-nullable call-site value, and TypeScript compilation (or a runtime null-comparison bug) failed. The fix was NOT to scatter `if (wardId == null) { ... }` guards at every call site, but to widen the helper's own signature to `number | null` and encode the null-handling policy **once, inside the helper**: when `wardId` is null, skip the ward-scope comparison but still enforce the role check.

**When a field used by a shared helper/utility function becomes nullable (e.g. an FK-like ID field changes from `number` to `number | null`):**

1. **Do not patch each call site individually** with ad hoc `if (x == null)` guards — this duplicates the null-handling policy and each call site can silently diverge on what "null" should mean.
2. **Widen the helper's own parameter type** to accept the null case, and decide the null-handling policy **once, inside the helper body**:
   ```typescript
   // ❌ WRONG: null-handling policy duplicated at every call site
   function assertAdminManagesWard(user: User, wardId: number) { /* ... */ }
   // call site 1:
   if (nurse.ward_id !== null) assertAdminManagesWard(user, nurse.ward_id);
   // call site 2 (forgot the guard — TypeError or wrong scope check):
   assertAdminManagesWard(user, nurse.ward_id);

   // ✅ CORRECT: the helper owns the null policy
   function assertAdminManagesWard(user: User, wardId: number | null) {
     if (!user.isAdmin) throw new ForbiddenError();
     if (wardId === null) return; // no ward scope to check — role check above still applies
     if (user.ward_id !== wardId) throw new ForbiddenError();
   }
   ```
3. **Search for every call site of the helper** (`grep -rn "assertAdminManagesWard" src/`) and verify each one still type-checks and behaves correctly under the new nullable contract — a field's type widening is a breaking-change ripple, not a local edit.
4. This applies to any shared auth/scope/validation helper whose input type changes: centralize the null/undefined policy in one place so future callers automatically get the correct behavior instead of having to remember to add a guard.

---

# Part 129: Repeated `position: absolute` Overlap Bugs on the Same Component — Prefer CSS Grid/Flexbox Structural Layout (MANDATORY — Tickets #3175, #3181)

> 🔴 **Recurring Bug on the Same Component (Tickets #3175 → #3181):** Ticket #3175 fixed a layout issue by adding `position: absolute; top: ...; right: ...;` to a button. That fix itself caused the button to visually overlap a `.note` block's background in Ticket #3181 — because absolute positioning removes the element from normal document flow, so it has no structural relationship to its siblings and silently overlaps whatever content ends up underneath it as the surrounding layout changes. #3181's real fix was to **replace the absolute positioning with CSS Grid** (`grid-template-columns: minmax(0,1fr) auto`), giving the button its own dedicated grid column so it can never overlap adjacent content regardless of how the rest of the layout shifts.

**MANDATORY: `position: absolute`/`position: fixed` for placing one element relative to sibling content is a red flag, not a default tool:**

1. **Before reaching for `position: absolute` to place an element (e.g. a corner button, badge, or icon) near other content, first ask whether Flexbox or CSS Grid can express the same layout structurally**:
   ```css
   /* ❌ FRAGILE: button has no structural relationship to siblings — overlaps
      whatever ends up underneath it as the layout evolves */
   .card { position: relative; }
   .card .action-btn { position: absolute; top: 8px; right: 8px; }
   .card .note { /* can end up rendering under the absolutely-positioned button */ }

   /* ✅ ROBUST: Grid gives the button its own column — structurally cannot overlap */
   .card {
     display: grid;
     grid-template-columns: minmax(0, 1fr) auto;
     align-items: start;
   }
   .card .content { grid-column: 1; }
   .card .action-btn { grid-column: 2; }
   ```
2. **`position: absolute` is acceptable** for genuinely floating overlays that must break out of flow (tooltips, dropdown menus, modals) — NOT for placing two pieces of content that both belong in the normal reading/layout flow next to each other.
3. **If a bug ticket's fix for a layout issue is "add `position: absolute`," treat that as provisional** — if a follow-up ticket later reports an overlap on the same component, do not add yet another absolute-positioning tweak (z-index, more offsets); restructure the layout with Grid/Flexbox instead, since each absolute-positioning patch only fixes the overlap for the current content and breaks again the next time sibling content changes.

---

# Part 130: `word-break: keep-all` on Space-less Pure-CJK Text in a Width-Constrained Element Disables ALL Line-Wrapping (MANDATORY — Ticket #3185)

> 🔴 **Ticket #3185:** `.faq-btn { word-break: keep-all; }` was applied to a button containing pure Japanese text with no spaces and no embedded ASCII/digits. `word-break: keep-all` prevents breaks **within** whole "words" — but for space-less CJK text, the entire string is treated as a single unbreakable "word" (there are no space-delimited word boundaries to preserve), so `keep-all` eliminated every break opportunity in the string. The text overflowed its `flex-basis`-constrained width (`scrollWidth 749px` vs `clientWidth 718px`) and was silently clipped by the parent's `overflow: hidden`. This is a **narrower, additional case** on top of the existing CJK+ASCII `word-break: keep-all` guidance elsewhere in this guide — that guidance is correct for CJK text that is MIXED with ASCII digits/units (e.g. `約3620万円`, where `keep-all` prevents an ugly mid-number break); it is actively harmful when applied to **pure-CJK, space-less text inside a narrow, width-constrained element** such as a button/label/badge.

**Before applying `word-break: keep-all` to any text element, check whether the content is (a) CJK mixed with ASCII digits/units, or (b) pure CJK/Japanese with no spaces, in a narrow fixed/flex-constrained-width container:**

```css
/* ✅ CORRECT for CJK+ASCII-mixed text (e.g. "約3620万円", "2026年8月6日") — keeps units/numbers unbroken */
.price-label { word-break: keep-all; overflow-wrap: break-word; }

/* ❌ WRONG for pure-CJK, space-less text in a narrow flex/grid item (e.g. a button label) —
   keep-all removes ALL break opportunities and the text silently overflows/clips */
.faq-btn { word-break: keep-all; }

/* ✅ CORRECT for pure-CJK, space-less text in a narrow container — let the browser break
   between characters normally, and allow overflow-wrap as a backstop */
.faq-btn { word-break: normal; overflow-wrap: break-word; }
```

**Rule of thumb**: `word-break: keep-all` is for protecting embedded ASCII runs (numbers/units/dates) inside CJK prose from ugly mid-token breaks. It is NOT a general "make CJK text wrap nicely" setting — for space-less pure-CJK text in any width-constrained element (buttons, badges, chips, nav labels), use `word-break: normal` (the default CJK line-breaking behavior) instead, and verify with actual long Japanese/Korean/Chinese strings (not just short placeholder text) that the element does not overflow.

---

# Part 131: Nested-Surface Background Must Reset to Transparent on `:hover` to Avoid Double-Tinted Overlap (MANDATORY — Ticket #3183)

> 🔴 **Ticket #3183:** A `.card` element had its own background color, and a nested `.note` block inside it had its own separate (non-transparent) background. On `.card:hover`, the card's background changed color, but the nested `.note` block's background did not — producing a visibly mismatched, double-tinted "surface on top of a different surface" seam exactly where `.note` sat inside the hovered card. This violates the "면 중첩 금지" (no surface-on-surface stacking) principle already established for this project's STYLEBOOK. Fixed via `.card:hover .note { background: transparent; }`.

**Whenever a component has a nested block with its own background color sitting inside a parent that changes background on `:hover`/`:focus`/`:active`, verify the nested block does not create a visible seam:**

```css
/* ❌ WRONG: .note keeps its own background even when .card's background changes on hover,
   producing a visible two-tone seam */
.card { background: var(--surface-1); }
.card .note { background: var(--surface-2); }
.card:hover { background: var(--surface-1-hover); }

/* ✅ CORRECT: nested surface resets to transparent so it always matches the parent's
   current background, whatever state the parent is in */
.card:hover .note { background: transparent; }
```

- Applies to any interactive-state (`:hover`/`:focus`/`:active`/`.selected`) background change on a parent that contains a nested element with its own background — audit every nested-background child whenever adding or changing a parent's interactive background state.
- If the nested block genuinely needs a visually distinct surface even on hover (not just an inherited tint), give it an explicit color for BOTH the default and hover states of the parent, rather than leaving it unset for one state only.

---

# Part 132: Jest Mocking of `window.location.href` Requires an Accessor (`get`/`set`) Property Descriptor, Not a Plain Value (MANDATORY — Ticket #3190)

> 🔴 **Follow-on Bug (Ticket #3190, caused by Ticket #3189's new test):** A test tried to assert a redirect via `jest.spyOn(window.location, 'href', 'set')`, but jsdom's `window.location.href` is a plain **data property**, and `jest.spyOn(obj, 'prop', 'set')` requires the target property to already be defined with an **accessor** (`get`/`set`) descriptor — spying on a data property throws or silently fails to intercept the assignment.

**To test code that reads or sets `window.location.href`, replace the property with an accessor descriptor backed by a manual mock BEFORE calling `jest.spyOn`, and restore the original descriptor afterward:**

```javascript
describe('redirect behavior', () => {
  let originalHref;
  let hrefSetter;

  beforeEach(() => {
    originalHref = Object.getOwnPropertyDescriptor(window.location, 'href');
    hrefSetter = jest.fn();
    Object.defineProperty(window.location, 'href', {
      configurable: true,
      get: () => 'http://localhost/',
      set: hrefSetter,
    });
  });

  afterEach(() => {
    // MUST restore with configurable: true, or the next test's defineProperty throws
    Object.defineProperty(window.location, 'href', { ...originalHref, configurable: true });
  });

  it('redirects to /login on 401', () => {
    handleUnauthorized();
    expect(hrefSetter).toHaveBeenCalledWith('/login');
  });
});
```

**Rules:**
- `jest.spyOn(window.location, 'href', 'set')` does NOT work on jsdom's default `href` — it is a plain value property, not an accessor.
- Always define the mock property with `configurable: true` (both when installing it and when restoring it), or subsequent tests that redefine the same property will throw `TypeError: Cannot redefine property`.
- Always capture and restore the original descriptor in `afterEach`/`afterAll` — leaving the mock installed leaks into unrelated tests that also touch `window.location.href`.

---

# Part 133: CSS-Source Regex Assertions in Tests Must Anchor to Line Start (`^` + `m` flag) to Avoid Matching the Wrong Selector Block (MANDATORY — Ticket #3186)

> 🔴 **Follow-on Bug (Ticket #3186, caused by Ticket #3183's fix):** A test asserted a CSS rule's contents by regex-matching the raw CSS source text for a selector like `.note { ... }`. Because the pattern was not anchored to the start of a line, it matched the FIRST occurrence of `.note` in the source — which happened to be a `.card:hover .note { ... }` block (a different, nested-selector rule) rather than the top-level `.note { ... }` rule the test intended to check. The test passed against the wrong rule block and would not have caught a real regression in the intended rule.

**When writing a test that regex-matches raw CSS/SCSS source text to extract a specific rule's declaration block, anchor the selector match to the start of a line and use a helper rather than an ad hoc inline regex:**

```javascript
// ❌ WRONG: unanchored — matches the FIRST occurrence of ".note", which may be
// nested under a different parent selector (e.g. ".card:hover .note")
const match = cssSource.match(/\.note\s*\{([^}]*)\}/);

// ✅ CORRECT: anchor to line start with `^` + the `m` (multiline) flag so only a
// top-level ".note { ... }" rule (not ".card:hover .note { ... }") matches
function readRuleBlock(source, selector) {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const re = new RegExp(`^${escaped}\\s*\\{([^}]*)\\}`, 'm');
  const match = source.match(re);
  if (!match) throw new Error(`Rule not found: ${selector}`);
  return match[1];
}

const noteBlock = readRuleBlock(cssSource, '.note');
```

**Rules:**
- Never regex-match a CSS selector without anchoring — an unanchored pattern silently matches whatever occurrence comes first in file order, which may belong to a compound/nested selector (`.parent:hover .note`, `.other .note`) instead of the intended standalone rule.
- Prefer a small shared `readRuleBlock(source, selector)` test helper over inlining the regex at each call site, so the anchoring fix applies everywhere at once.
- If the test needs to distinguish `.note` from `.card:hover .note` specifically, match on the exact selector string including any combinators, not just the trailing class name.

---

