# Unit Test Writing Guide

## MANDATORY Requirements

You **must write unit tests** for all modified or new code. Unit tests are NOT optional.

### 🔴 DO NOT Execute Tests (CRITICAL)
- **NEVER run test commands** (`flutter test`, `npm test`, `pytest`, etc.)
- **Only write test files** — the system handles execution separately

### 🔴 Test File Naming Rules (CRITICAL)
- **NEVER create test files named after ticket numbers** (e.g., `ticket_123_test.dart`)
- Name test files after the **feature or module** (e.g., `auth_provider_test.dart`)
- For bug fixes, add cases to the **existing relevant test file**

## Test Tools & File Locations

| Framework | Test Tool | Test File Location | Run Command |
|-----------|-----------|-------------------|-------------|
| **Flutter** | flutter_test | `test/` | `flutter test` |
| **Next.js (Web)** | Jest | `src/test/` | `npm test` |
| **React Native** | Jest | `__tests__/` | `npm test` |
| **Python** | pytest | `tests/` | `pytest` |
| **TypeScript SPA + API / API only** (`api/` + `web/`) | **Vitest** (already set up — do not add Jest) | `api/test/`, `web/src/test/` | `npm test` |

## Next.js Web (Jest) Setup

### CRITICAL - Use `next/jest` (NOT `@next/jest`)
> 🔴 **Bug #758:** `@next/jest` does NOT exist on npm. Use `next/jest` (built into `next` package).

### jest.config.js

> 🔴 **Bug #1229:** Set env vars BEFORE config to prevent module-level crashes.
> 🔴 **Bug #773:** Use `setupFilesAfterEnv` (NOT `setupFilesAfterSetup`).

```javascript
process.env.JWT_SECRET = 'test-jwt-secret-for-testing';
process.env.OPENAI_API_KEY = 'test-openai-key-for-testing';

const nextJest = require('next/jest');
const createJestConfig = nextJest({ dir: './' });

const customJestConfig = {
  setupFilesAfterEnv: ['<rootDir>/src/test/setup.ts'],
  testEnvironment: 'jsdom',
  moduleNameMapper: {
    '^@/(.*)$': '<rootDir>/src/$1',
  },
  testMatch: ['<rootDir>/src/test/**/*.test.ts', '<rootDir>/src/test/**/*.test.tsx'],
  collectCoverageFrom: ['src/**/*.{ts,tsx}', '!src/**/*.d.ts', '!src/test/**'],
  testPathIgnorePatterns: ['/node_modules/', '/.next/'],
};

module.exports = createJestConfig(customJestConfig);
```

> 🔴 **Bug #989:** If `app/` is NOT inside `src/`, `moduleNameMapper` needs a separate entry for it alongside the one above: `'^@/app/(.*)$': '<rootDir>/app/$1'`.

### src/test/setup.ts

```typescript
import '@testing-library/jest-dom';

jest.mock('next/navigation', () => ({
  useRouter: () => ({ push: jest.fn(), replace: jest.fn(), back: jest.fn(), prefetch: jest.fn(), pathname: '/', query: {} }),
  usePathname: () => '/',
  useSearchParams: () => new URLSearchParams(),
  useParams: () => ({}),
}));

// 🔴 Use React.createElement, NOT JSX — avoids "React is not defined" error
jest.mock('next/image', () => ({
  __esModule: true,
  default: (props: React.ImgHTMLAttributes<HTMLImageElement>) => React.createElement('img', props),
}));

// Mock fetch for jsdom (Bug #634)
if (typeof globalThis.fetch === 'undefined') {
  globalThis.fetch = jest.fn(() =>
    Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}), text: () => Promise.resolve('') } as Response)
  );
}

// jsdom does not implement scrollIntoView (Bug #3106 — thrown by any auto-focus/scroll-into-view call)
if (typeof window !== 'undefined' && !window.HTMLElement.prototype.scrollIntoView) {
  window.HTMLElement.prototype.scrollIntoView = jest.fn();
}

// Isolate storage between tests (with typeof guard for node env)
beforeEach(() => {
  if (typeof localStorage !== 'undefined') localStorage.clear();
  if (typeof sessionStorage !== 'undefined') sessionStorage.clear();
});
```

> 🔴 **Bug #3106 (Ticket #90, superseding a wrongly-closed prior ticket #3062):** a test that clicked an element triggering `element.scrollIntoView()` failed with `TypeError: element.scrollIntoView is not a function` (the polyfill above fixes it). Ticket #3062 had investigated the same underlying failure earlier and concluded "no fix needed" from reading the component source alone, **without ever running the failing test** — the isolated ticket-execution workspace has no `node_modules`, so `npx tsc --noEmit` is the only check that workspace can actually run, and a missing-jsdom-API failure is invisible to static type-checking (the method exists on the real DOM's type signature; it simply isn't implemented by jsdom at runtime). **When a bug report or failing test references a runtime `TypeError` on a DOM method, do not conclude "no fix needed" from source inspection alone in a workspace where the test itself cannot be executed** — treat "this looks correct in the diff" and "this passes when actually run" as different claims, and default to adding the jsdom polyfill (as above) rather than asserting the test must be wrong.

### package.json Dependencies

```json
{
  "scripts": { "test": "jest", "test:watch": "jest --watch", "test:coverage": "jest --coverage" },
  "devDependencies": {
    "jest": "^29.0.0",
    "jest-environment-jsdom": "^29.0.0",
    "@testing-library/react": "^14.0.0 || ^15.0.0",
    "@testing-library/dom": "^10.0.0",
    "@testing-library/jest-dom": "^6.0.0",
    "@testing-library/user-event": "^14.0.0",
    "@types/jest": "^29.0.0"
  }
}
```

> 🔴 **Bug #958:** `@testing-library/react` v16+ requires `@testing-library/dom` as peer dependency.

### CRITICAL - Any Test Touching Request/Response/Headers/fetch Globals: `@jest-environment node`

> 🔴 **Bug #748:** API Route tests need `@jest-environment node` for `Request`/`Response` globals.
> 🔴 **Bug #793:** Directive MUST be in the **FIRST docblock** — Jest ignores it in subsequent ones.
> 🔴 **Bug #3138:** This is NOT limited to literal `route.ts` handler tests. A plain lib/helper test that constructs `new Request(...)` to pass into a non-route function — e.g. a rate-limiter unit test (`src/test/lib/invite-rate-limit.test.ts`) checking the limiter's behavior against a `Request` object — hit the same jsdom-environment failure (`Request is not defined`) because jsdom doesn't provide the Web Fetch API globals. **Rule of thumb: does this test file import or construct anything from `Request`, `Response`, `Headers`, or `fetch`? If yes, it needs `@jest-environment node`, regardless of whether the code under test is a `route.ts` export.**

```typescript
/** @jest-environment node */
import { POST } from '@/app/api/auth/signup/route';

describe('POST /api/auth/signup', () => {
  it('creates a new user', async () => {
    const request = new Request('http://localhost/api/auth/signup', {
      method: 'POST',
      body: JSON.stringify({ email: 'test@example.com', password: 'password123' }),
    });
    const response = await POST(request);
    expect(response.status).toBe(201);
  });
});

// Same rule applies to a lib/helper test that is NOT a route handler test —
// any test that builds a Request object needs the same directive:
/** @jest-environment node */
import { checkInviteRateLimit } from '@/lib/invite-rate-limit';

describe('checkInviteRateLimit', () => {
  it('rejects after the limit is exceeded', () => {
    const request = new Request('http://localhost/invite/accept', { headers: { 'x-forwarded-for': '1.2.3.4' } });
    // ... without @jest-environment node above, `new Request(...)` throws in jsdom
  });
});
```

---

## Test Writing Standards

- Cover core business logic, edge cases, and error cases
- Use Mock/Stub to isolate external dependencies
- Test names should clearly describe what is being tested

### Boundary Value Testing (MANDATORY)

Always test: **0/min**, **negative values**, **boundary transition points**, **max/overflow**, **rounding accuracy**, **floating-point tolerance** (`toBeCloseTo`).

> Bugs #142, #143, #150: NaN on 0 input, wrong rate at boundaries, rounding errors — all from missing boundary tests.

```javascript
describe('income tax calculation', () => {
  test('0 input returns 0 (NaN prevention)', () => {
    expect(calculateIncomeTax(0)).toBe(0);
  });
  test('boundary value at rate transition', () => {
    expect(calculateIncomeTax(14000000)).toBe(840000); // 14M × 6%
  });
  test('rounding uses Math.round not Math.floor', () => {
    expect(calculateMonthlyIncomeTax(14000000)).toBe(70000);
  });
});
```

### CRITICAL - Do Not Hardcode Values That Can Change in Source (Sync Test Assertions)

> 🔴 **Ticket #2363:** The AI summarization model was changed from `gpt-5` to `gpt-5-mini` in `interviewSummary.ts`. The test file still asserted `expect(sent.model).toBe('gpt-5')` and comments still read `gpt-5 via OpenAI REST`. The production code was correct but tests had stale expectations — a stale red state that masked real failures.
> 🔴 **Bugs #508, #498:** Rates (tax/insurance) changed in source code but test expected values were still hardcoded to the old rates.

**When you change a string constant (model names, status strings, API identifiers, config values) or a law/regulation-based numeric value (rates, thresholds) in source code, you MUST update ALL references in the same commit — and prefer referencing the source constant so tests can never go stale:**

1. **Search all test files** for the old value: `grep -rn "'gpt-5'" src/test/`
2. **Update every assertion** that references the old value: `toBe('gpt-5')` → `toBe('gpt-5-mini')`
3. **Update every test description/name** that mentions the old value: `'calls gpt-5'` → `'calls gpt-5-mini'`
4. **Update every comment** in test files that references the old value

```typescript
// ✅ PREFERRED: import the constant so tests stay in sync automatically
import { SUMMARY_MODEL } from '@/lib/interviewSummary';
expect(sent.model).toBe(SUMMARY_MODEL);  // no stale assertion possible

// ✅ ACCEPTABLE if constant not exportable: grep and update in same commit (see steps above)
expect(sent.model).toBe('gpt-5-mini');
```

```javascript
// ✅ Import constants from source for dynamic calculation (rates, thresholds, etc.)
import { HEALTH_INSURANCE_RATE } from '@/constants/taxRates';
test('premium uses current rate', () => {
  const salary = 3000000;
  expect(calculateHealthInsurance(salary)).toBe(Math.round(salary * HEALTH_INSURANCE_RATE));
});

// ✅ Or verify properties when constants unavailable (still avoids hardcoding the literal)
test('premium is proportional', () => {
  expect(calculateHealthInsurance(6000000)).toBe(calculateHealthInsurance(3000000) * 2);
});
```

### CRITICAL - Removing a UI Element Means Replacing Its Existence Test With an Absence Test, in the SAME Ticket

> 🔴 **Bug #3123 (Ticket #3118, recurring in #3122):** Ticket #3118 removed a button/element from a screen as its actual task. The existing test asserting that element's presence (`expect(screen.getByTestId('xyz')).toBeInTheDocument()`) was left untouched, so the test suite went red for a reason that had nothing to do with a regression — the removal was intentional and correct, but the stale test made the pipeline report a failure. The identical pattern recurred in Ticket #3122 on a different element, showing this isn't a one-off oversight but a recurring gap in how removal tickets are closed out.

**MANDATORY whenever a ticket's change includes removing a rendered element (button, field, section, link) that an existing test asserts the presence of:**
1. **Grep the test files for the removed element's `data-testid`/label/role BEFORE calling the ticket done** (`grep -rn "removedTestId" src/test/`) — a removal ticket's diff review must include the test suite, not just the component file.
2. **Do not just delete the now-failing assertion and move on.** Replace it with an explicit absence assertion (`expect(screen.queryByTestId('xyz')).not.toBeInTheDocument()`) so the removal itself becomes a permanent regression test — if a later ticket accidentally reintroduces the element, this catches it immediately instead of silently passing.
3. **This is the same category of "sync test assertions with source changes" as the section above** (stale hardcoded values) — a stale *existence* assertion after an element is removed is exactly as much a "test that no longer describes production behavior" as a stale rate/string constant, just with a different failure mode (red suite instead of silent wrong-value pass).

### CRITICAL - Test MySQL DECIMAL Type Conversion

> 🔴 **Bugs #1399, #1401, #1405:** API routes returning MySQL DECIMAL fields as strings caused `.toFixed()` TypeError on frontend. Tests must verify numeric conversion.

```typescript
// ✅ Test that API converts DECIMAL strings to numbers
it('converts DECIMAL fields to numbers', async () => {
  mockPool.execute.mockResolvedValue([[{ id: 1, avg_rating: '4.50', price: '1200.00' }]]);
  const response = await GET();
  const data = await response.json();
  expect(typeof data[0].avg_rating).toBe('number');
  expect(typeof data[0].price).toBe('number');
});

// ✅ Test null DECIMAL fields default to 0
it('handles null DECIMAL fields', async () => {
  mockPool.execute.mockResolvedValue([[{ id: 1, avg_rating: null, price: null }]]);
  const response = await GET();
  const data = await response.json();
  expect(data[0].avg_rating).toBe(0);
});
```

### CRITICAL - Test Log Levels Correctly

> 🔴 **Bugs #849, #852, #853:** Tests expected `logger.error` but source used `logger.warn` for config errors.

Rules: Config/env errors → test `logger.warn`. Unexpected runtime errors → test `logger.error`. When fixing log levels, update tests in same commit.

### Server Component Testing
- **Client Components** (`'use client'`): Test normally with Jest + @testing-library/react
- **Server Components** (async): Extract business logic into functions and test those

---

## Jest Mock Patterns

### CRITICAL - jest.mock() Hoisting & TDZ

> 🔴 **Bug #794:** `jest.mock()` factories execute before `const`/`let` declarations. Direct variable references cause `ReferenceError`.
> `jest.hoisted()` is **Vitest-only** — does NOT exist in Jest.

```typescript
const mockResetDb = jest.fn();
jest.mock('@/lib/db', () => ({
  getPool: jest.fn(),
  resetDb: (...args: unknown[]) => mockResetDb(...args), // ✅ Arrow wrapper defers access
}));
```

### CRITICAL - Logger Mock Pattern

> 🔴 **Bugs #998, #994, #951:** Import logger ONCE before `jest.mock()`, clear mocks in `beforeEach`.

```typescript
import { logger } from '@/utils/logger';
jest.mock('@/utils/logger', () => ({
  logger: { debug: jest.fn(), info: jest.fn(), warn: jest.fn(), error: jest.fn() },
}));
beforeEach(() => {
  (logger.debug as jest.Mock).mockClear();
  (logger.info as jest.Mock).mockClear();
  (logger.warn as jest.Mock).mockClear();
  (logger.error as jest.Mock).mockClear();
});
```

### CRITICAL - mock.results vs mock.instances

> 🔴 **Bug #886:** `mockImplementation(() => ({...}))` stores in `mock.results`, NOT `mock.instances`.

```typescript
const instance = myMock.mock.results[0].value; // ✅ For mockImplementation
// myMock.mock.instances[0] — only for Jest auto-wrapped class constructors
```

### CRITICAL - Timer Mocking: Fake Timers for Delays & setInterval Spy Filtering

> 🔴 **Ticket #2322:** Tests for code paths with `setTimeout` retry delays (e.g., 2000ms between retries) ran against real timers, causing tests to take seconds each and eventually time out in CI. Separately, a test spied on `setInterval` to verify a polling loop was started at 1500ms — the spy captured ALL `setInterval` calls including those from `@testing-library/react`'s `waitFor` (which uses a 50ms interval internally), so asserting `setInterval` was called once failed because it was actually called many times.
> 🔴 **Bug #785:** Don't combine `advanceTimersByTimeAsync` with `runAllTimersAsync` — it drains ALL timers.

**Fake timers for `setTimeout` retry delays:**
1. Call `jest.useFakeTimers()` in the test (or `beforeEach`) and `jest.useRealTimers()` in `afterEach`.
2. Use `jest.advanceTimersByTimeAsync(N)` to skip the delay without real waiting — this alone is sufficient (see Bug #785 above).

```typescript
describe('with retry delays', () => {
  beforeEach(() => jest.useFakeTimers());
  afterEach(() => jest.useRealTimers());

  it('retries after delay', async () => {
    const promise = functionWithRetry();
    await jest.advanceTimersByTimeAsync(2000); // ✅ Sufficient alone (Bug #785)
    await promise;
    expect(mockFn).toHaveBeenCalledTimes(2);
  });
});
```

**`setInterval` spies: filter by interval value.** Other code (including testing-library internals) may also call `setInterval`, so a raw call-count assertion picks up noise — filter captured calls by the specific interval value your code uses:

```typescript
const setIntervalSpy = jest.spyOn(globalThis, 'setInterval');

// ✅ Filter to only your code's interval
const myIntervalCalls = setIntervalSpy.mock.calls.filter(([, ms]) => ms === 1500);
expect(myIntervalCalls).toHaveLength(1);

// ❌ WRONG: asserting call count directly picks up library internals
expect(setIntervalSpy).toHaveBeenCalledTimes(1);
```

### CRITICAL - Don't Assert Exact Call Counts on a Mock That Throws/Redirects During Render

> 🔴 **Bug #3114 (Ticket #3110):** a test mocked `router.push` to verify a redirect-loop guard, but the component under test threw during one render pass because the mocked destination itself triggered another render. React's error/retry behavior invoked the mock **more than once** for what was logically a single navigation action, so `expect(mockPush).toHaveBeenCalledTimes(1)` failed intermittently even though the code was correct — the test was asserting an implementation detail of React's render retries, not the behavior that mattered.

When a mock (router push/replace, a callback prop, an effect side-effect) throws, causes an error boundary trip, or triggers a re-render of the component that called it, **React may invoke that mock more times than the "logical" action count** — this is normal React behavior, not a bug in the code under test.
1. **Assert WHAT was called (the destination/argument), not HOW MANY times**, when the mock sits in a path that can legitimately re-render: `expect(mockPush).toHaveBeenCalledWith('/expected-path')` survives extra invocations; `toHaveBeenCalledTimes(1)` does not.
2. **If the call count itself is the behavior under test** (e.g. proving a guard prevents a SECOND redirect), assert on the distinct set of arguments instead of the raw call count: `const uniqueTargets = new Set(mockPush.mock.calls.map(([to]) => to)); expect(uniqueTargets.size).toBe(1);` — this tolerates React re-invoking the mock with the *same* argument while still catching a genuine second, *different* redirect.
3. **Reserve exact `toHaveBeenCalledTimes()` assertions for mocks in code paths that provably render/execute exactly once** (e.g. a one-shot effect with an empty dependency array and no error path) — for anything reachable from a conditional render or error boundary, prefer the argument-based assertions above.

---

## CRITICAL Rules (Quick Reference)

### Never Use `delete global.window` in Tests
> 🔴 **Bugs #735, #738, #740:** Permanently corrupts jsdom. Use dependency injection instead:
```typescript
export function loadFromStorage(key: string, isWindowDefined = typeof window !== 'undefined'): string {
  if (!isWindowDefined) return '';
  return localStorage.getItem(key) ?? '';
}
```

### CRITICAL - Assertion Substring/Partial-Match False Positives

> 🔴 **Ticket #2322:** Two separate assertion styles both passed for the wrong reason because they matched on substrings instead of exact/anchored values. (1) A test verified an UPDATE query by matching `TABLE` in the SQL string — the pattern `TABLE` also matched inside a subquery (`FROM orders o WHERE o.user_id IN (SELECT user_id FROM TABLE2)`) on a different branch, so the assertion passed on the wrong query path. (2) A test asserted `.not.toHaveTextContent(rawDate)` where `rawDate` was `'2025-06-20'`; the rendered text showed a Japanese era date like `令和7年6月20日` which does NOT contain `2025-06-20` as-is — but the assertion still failed because `toHaveTextContent` checks for substring presence, and a locale format like `2025/6/20` (slash variant) was also present in adjacent text.

**SQL query assertions**: use `\b` word-boundary anchors around table/column names to prevent false matches on subqueries:

```typescript
// ✅ Word-boundary anchors prevent false matches on subqueries
expect(mockExecute).toHaveBeenCalledWith(
  expect.stringMatching(/\bUSERS\b/i),
  expect.anything()
);

// ❌ WRONG: plain string match hits any occurrence
expect(mockExecute).toHaveBeenCalledWith(
  expect.stringContaining('USERS'),
  expect.anything()
);
```

**`toHaveTextContent` assertions** (e.g. asserting a date is shown in a specific format, not the raw form):
1. Assert the POSITIVE condition (what IS shown) rather than the negative (what isn't).
2. If you must assert the negative, use an exact-format regex that won't match substrings.

```typescript
// ✅ Assert the format that SHOULD appear
expect(element).toHaveTextContent(/令和\d+年\d+月\d+日/);

// ✅ Negative assertion with anchored pattern
expect(element).not.toHaveTextContent(/\b\d{4}-\d{2}-\d{2}\b/);

// ❌ RISKY: substring check may hit partial matches in adjacent text
expect(element).not.toHaveTextContent('2025-06-20');
```

### Any Shared Component's Output Contract Change Requires a Repo-Wide Test-Consumer Sweep (MANDATORY)
> 🔴 **Bugs #914, #919:** Renamed a `data-testid` and only updated the file's own test — every other test file still asserting the old testId broke.
> 🔴 **Tickets #3086, #3088:** A shared component/util's output contract was changed (not a testid rename this time — a URL format string it returned, and a prop shape it emitted). Every test file that consumed the OLD contract kept asserting the old shape and started failing, because the fix only updated the component and its own test, not the other tests around the codebase that depended on its output. This is the same class of bug as the testid-rename case above, generalized: **any** change to what a shared component/hook/util returns or emits — not just a `data-testid` string — can silently break every other test that consumes it.

**MANDATORY whenever you change a shared component/hook/util's output contract** (a URL/path format it builds, a prop/callback payload shape it emits, an event name it fires, a return value's structure, or a rendered testid):
1. **Grep the whole repo (not just the file's own test) for every consumer of the changed output** — every test file that imports the component/hook/util, mocks it, or asserts against a string/shape/testid it produces.
2. **Update every matching test in the same commit** as the contract change — do not rely on a later CI run or Browser Test to discover the break.
3. **This applies transitively**: if component A's changed output is consumed by component B, and B has its own tests asserting against what A gives it, B's tests need the same sweep — not just A's direct test file.

### Adding a New Call to an Already-Mocked Module Requires Updating EVERY Existing `jest.mock()` Factory For It (MANDATORY)
> 🔴 **Ticket #3883 (regression filed as Auto-Bug #3885):** `buildCrmAutoView()` was changed to call a new function, `loadCrmSendCandidates`, from `@/lib/crmSend`. That module was already `jest.mock('@/lib/crmSend', …)`-ed in `src/test/lib/crmAuto.test.ts` — a test file the ticket never touched, because nothing in that file's own assertions changed. `jest.mock()` replaces the WHOLE module with the factory's return value, so the missing key resolved to `undefined`, and the pre-existing test crashed calling `undefined()`. This is a different shape of bug from the output-contract sweep above: there, an OLD test asserts a stale *value/shape* your diff changed, so grepping for that old value finds it. Here, the OLD test's mock factory is simply missing a *key* your diff added — grepping for what changed finds nothing, because the mock predates your change and was never wrong about anything it knew of.

**MANDATORY whenever your change makes function A call a new function B (or start using a new export) from a module M that is not new to the repo:**
1. `grep -rl "jest.mock(['\"]<M's import path>['\"]" src/test` (or wherever this repo keeps mocks) — find every existing `jest.mock()` factory for M, not just the test file covering A.
2. Add B to every factory found, even as a bare `jest.fn()` stub with a harmless default return — a factory that predates your change cannot know about a function you just started calling from it.
3. Grep by **M's module path**, not by B's symbol name or by what the output looks like — the failure here is an `undefined` call, not a mismatched assertion, so there is no stale value to search for.

### Verify TypeScript Property Names
> 🔴 **Bug #896:** Check interface definitions for exact names (singular vs plural). Run `tsc --noEmit`.

### Verify Package Dependencies Before Import
> 🔴 **Bug #879:** Check `package.json` before importing. Add both package AND `@types/*` if missing.

### No Meta-Tests (ZERO TOLERANCE)
> 🔴 **Bugs #1063-1076:** NEVER write tests that scan/count/verify other test files. Limit scans to `lib/` or `src/`.

### Never Hardcode Growing Counts
> 🔴 **Bug #1074:** Don't assert file counts, enum counts, etc. Test behavior/properties instead.

### Prevent TypeScript Build Errors
> 🔴 **Bug #516:** Remove unused imports. Use explicit types with `as const` and `renderHook`:
```typescript
// ✅ Explicit type prevents literal narrowing
const [period, setPeriod] = useState<string>(PERIODS[0]);
```

---

## Python-Specific Rules

### CRITICAL - importlib.reload Breaks Mocks
> 🔴 **Bugs #1026, #1033:** Use `caplog` instead of `patch("module.logger")` when `importlib.reload` is involved. Use module-level imports (not local).

```python
# ✅ caplog captures actual log records regardless of object identity
def test_logs_warning(self, caplog):
    with caplog.at_level(logging.WARNING, logger="app.routers.module"):
        importlib.reload(module)
    assert any("KEY" in r.message for r in caplog.records)
```

### CRITICAL - Patch Lazy Imports at Source Module
> 🔴 **Bugs #1318, #1319:** For `from X import Y` inside function body (lazy), patch `X.Y` not `consumer.Y`.

```python
# Lazy import in function → patch source module
@patch("app.services.file_storage_service.FileStorageService")  # ✅ Source
# NOT @patch("app.services.post_commit_pipeline.FileStorageService")  # ❌ Consumer
```

### CRITICAL - Never Instantiate asyncio Primitives in `__init__` (Ticket #2334)

> 🔴 **Ticket #2334:** `LocalDeployService.__init__` created `asyncio.Lock()` directly. In Python ≥ 3.10, `asyncio.Lock()` no longer implicitly creates an event loop — when called outside of an async context (e.g. module-level service instantiation in pytest), it raises `RuntimeError: There is no current event loop in thread 'MainThread'`. This killed 17 test cases at collection time.

**Never create asyncio primitives (`Lock`, `Event`, `Semaphore`, `Queue`) in `__init__`:**

```python
# ❌ WRONG: fails at import/collection time in pytest (Python ≥ 3.10)
class LocalDeployService:
    def __init__(self):
        self._lock = asyncio.Lock()  # RuntimeError: no current event loop

# ✅ CORRECT: lazy @property — only created when first awaited inside an async context
class LocalDeployService:
    _lock: asyncio.Lock | None = None

    @property
    def lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def _some_method(self):
        async with self.lock:  # created here, inside an event loop
            ...
```

This applies to ALL asyncio primitives. If the class is always used in an async context, the lazy property pattern is always safe.

### CRITICAL - Use AsyncMock for async def Methods (Ticket #2334)

> 🔴 **Ticket #2334:** Tests used `MagicMock()` to patch `async def` service methods, then code called `await mock_method()`. This caused `TypeError: object str can't be used in 'await' expression` — `MagicMock` returns a regular object, not a coroutine.

**Always use `AsyncMock` when patching or mocking a coroutine (`async def`) function:**

```python
from unittest.mock import AsyncMock, MagicMock, patch

# ❌ WRONG: MagicMock for an async def — await fails with TypeError
mock_service = MagicMock()
mock_service.fetch_data = MagicMock(return_value="result")
result = await mock_service.fetch_data()  # TypeError: object str can't be used in 'await' expression

# ✅ CORRECT: AsyncMock for async def — await returns the value
mock_service = MagicMock()
mock_service.fetch_data = AsyncMock(return_value="result")
result = await mock_service.fetch_data()  # result == "result"

# ✅ CORRECT: patch with new_callable=AsyncMock
with patch("app.services.my_service.fetch_data", new_callable=AsyncMock) as mock_fetch:
    mock_fetch.return_value = {"status": "ok"}
    result = await my_service.fetch_data()
```

**Quick rule:** If the production code does `await foo()`, the mock for `foo` must be an `AsyncMock`. If the production code does `foo()` (no await), use `MagicMock`.

---

## Test Writing Examples

### Flutter
```dart
import 'package:flutter_test/flutter_test.dart';
import 'package:your_app/services/auth_service.dart';

void main() {
  group('AuthService', () {
    test('returns token on successful login', () async {
      final authService = AuthService();
      final token = await authService.login('user@example.com', 'password');
      expect(token, isNotNull);
      expect(token.length, greaterThan(0));
    });

    test('throws on incorrect password', () async {
      final authService = AuthService();
      expect(() => authService.login('user@example.com', 'wrong'), throwsException);
    });
  });
}
```

### Next.js Web
```typescript
import { authService } from '@/services/authService';

describe('AuthService', () => {
  it('returns token on successful login', async () => {
    const token = await authService.login('user@example.com', 'password');
    expect(token).toBeDefined();
    expect(token.length).toBeGreaterThan(0);
  });

  it('throws on incorrect password', async () => {
    await expect(authService.login('user@example.com', 'wrong')).rejects.toThrow('Invalid credentials');
  });
});
```

### Python
```python
import pytest
from src.services.auth_service import AuthService

class TestAuthService:
    def test_login_success(self):
        token = AuthService().login('user@example.com', 'password')
        assert token is not None and len(token) > 0

    def test_login_wrong_password(self):
        with pytest.raises(ValueError, match='Invalid credentials'):
            AuthService().login('user@example.com', 'wrong')
```

---

## When to Write Tests

**Mandatory:** New functions/classes, business logic changes, data processing changes, bug fixes, new external dependencies.

**Can skip:** UI text-only changes, style/layout-only changes, refactoring with no behavior change, existing tests already cover changes.

### A Field Wired Into Both an Edit Form AND a Detail/Read-Only View Needs a Render Test for the Detail View Specifically (MANDATORY)

> 🔴 **Ticket #2514:** A `[Browser Test]` bug reported that an uploaded image field (住宅見取図/house_layout) was invisible in a detail view. Investigation traced the full data path (DB → repo → API GET → detail-view component → JSX render) and found the wiring was actually correct — a prior ticket had already implemented it properly. The real gap: the test suite had a test for the "no image registered" case and separate tests for other text fields on the same tab, but **no test that rendered the detail view with a populated image and asserted the image element appeared**. The bug ticket existed only because no test could have caught a regression (or confirmed correctness) for that exact render path.

**MANDATORY**: whenever a field/section is wired to display in a detail/read-only view (not just collected in an edit form), add a test that renders the detail view **with that field populated** (not empty/default) and asserts the corresponding element/label/image is present. An "empty state" test alone (e.g. "shows nothing when unregistered") does not cover the "shows correctly when populated" path — both are required when the field has a visible populated-state rendering. This applies especially to image/attachment fields, conditional sections, and any field added or moved between edit and detail views in the same ticket.

### CRITICAL - Timing/Performance Assertions Must Use a Relative Ratio, Not an Absolute Millisecond Threshold (Ticket #3881)

> 🔴 **Ticket #3881:** A test asserted that some async work yielded to the event loop "quickly" by checking `elapsedMs < 50`. This passed reliably in local dev but flaked intermittently in CI, where the underlying machine is sometimes slower or under contention — the same code, correctly yielding the event loop exactly as intended, could still take longer than 50ms in wall-clock terms purely due to machine speed, producing an unrelated false failure.

**Rules:**
1. When a test's actual intent is "operation A happens before/after operation B by yielding the event loop" (not "operation A completes within an absolute SLA"), assert that relationship with a **relative ratio or ordering check** (e.g. `gapMs / totalElapsedMs < threshold`, or asserting event order via a shared array/mock call sequence) instead of a fixed millisecond cutoff.
2. Reserve absolute millisecond assertions for cases where the requirement genuinely IS an absolute wall-clock SLA (e.g. "a cached call must return in under 10ms") — and even then, prefer a generous margin, since CI hardware varies run to run.
3. If unsure whether a flaky timing test is measuring "did it yield" vs. "was it fast enough," look at what the ticket/feature actually requires — "did it yield to the event loop" almost never needs an absolute number.

---

### CRITICAL - Mocking `fetch` for Code That Calls It More Than Once Needs a Fresh Response Per Call (Ticket #3873)

> 🔴 **Ticket #3873:** A test mocked `global.fetch` with `mockResolvedValue(someResponse)`, sharing ONE `Response` instance across every call the code under test made. The code under test called `fetch` more than once (e.g. a retry, or two sequential requests) and read the body (`.json()`/`.text()`) on each. Because a native `Response` body is a **single-read stream**, the second call's body read failed/returned empty — not because the code was wrong, but because the mock silently violated the real `fetch` contract of returning an independent response object per call.

**Rules:**
1. When a code path under test calls `fetch` (or any API returning a single-read-body object) more than once, give each call a FRESH response instance — use `mockImplementation(() => new Response(...))`, or chain `mockResolvedValueOnce(...)` per expected call — never a single `mockResolvedValue(<sharedInstance>)` reused across multiple calls.
2. If the number of calls isn't fixed/known, use `mockImplementation` to construct a new `Response`/mock object on every invocation rather than trying to enumerate `mockResolvedValueOnce` calls.
3. This applies to any mocked object whose real-world contract is "single-read" (streams, `Response`/`Request` bodies, iterators) — reusing one instance across multiple consumers in a mock is a correctness bug in the TEST, not just a style issue, because it silently diverges from how the real API behaves.

---

### CRITICAL - A Route Test Asserting an "Early/Gating" Branch Must Still Mock Any Downstream External `fetch` — Don't Assume the Guarded Branch Is the One That Actually Runs (Ticket #3927)

> 🔴 **Ticket #3927:** A test suite asserted that unauthenticated requests to a "free tool" route respond correctly without hitting payment-gating logic. It did not mock `globalThis.fetch`. The route's early-return gating condition depended on an API key env var that `jest.config.js` always sets for the whole suite, so in THIS test file the gating branch was never actually taken — execution fell through to the real code path, which made a genuine outbound `fetch()` to the third-party API and hung until the test's 5-second timeout.

**Rules:**
1. Before writing a test that expects a route to short-circuit BEFORE reaching an external `fetch()` call, verify the actual runtime condition that triggers the short-circuit is true in the test environment — check `jest.config.js`/`setup.ts` for env vars set globally for the whole suite, not just what the individual test file appears to configure. A condition the ticket assumes is "unset" may be pre-set process-wide.
2. As a default, mock `fetch`/any outbound network call in ANY test that exercises a route capable of reaching one — even when the test's purpose is to assert an early-return/gating path — so a wrong assumption about which branch runs fails FAST with a clear "unexpected real fetch" signal instead of a slow, confusing 5-second timeout that looks unrelated to the actual bug.
3. When adding a new test file for a route/module that already has sibling test files, check whether those siblings already mock `fetch` for the same route family — an inconsistency (some suites mock it, one doesn't) is a strong sign the un-mocked one is the odd one out, not that mocking was correctly judged unnecessary there.
