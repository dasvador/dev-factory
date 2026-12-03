# Payment Integration Guide (Stripe — Subscription)

> 🔵 **CANONICAL STANDARD.** Single source of truth for payments in web projects. All projects
> use **Stripe Checkout (hosted)** for subscriptions. Stripe is the source of truth for
> products/prices; we only reference a `price_id` and store subscription state locally.
> Requires social login (NextAuth) — subscriptions are tied to the internal `user_id`.

## Overview

- **Stripe Checkout (subscription mode)** — no card data touches our servers.
- Products/Prices live in Stripe; the project references a **plan catalog** (`STRIPE_PLANS`) — one
  entry per subscription tier. A single-plan project is just a 1-entry catalog. Access control is
  **tier-aware** (level), not a yes/no flag, so adding Basic/Pro later needs no schema change.
- Subscription state is mirrored into a MySQL `subscriptions` table as a snapshot for fast
  access-control checks (Stripe remains authoritative, per above). State is written through **two idempotent
  paths**: the success-redirect (synchronous activation, §7.2) and the **webhook** (async lifecycle,
  §6). Both call the same `upsertSub`, so the happy path never depends on webhook delivery — which
  matters because the deployed dev app sits behind a VPN with no public inbound and Stripe cannot
  reach it directly (see §8 for delivery/testing options). Using both signals together (redirect +
  webhook) is also what Stripe recommends in production — never depend on a single one.

---

## 1. Credentials come from the environment (NEVER hardcode)

| Env var | Source | Notes |
|---------|--------|-------|
| `STRIPE_SECRET_KEY` | project settings (Stripe) | `sk_test_…` / `sk_live_…` — server only |
| `NEXT_PUBLIC_STRIPE_PUBLISHABLE_KEY` | project settings (Stripe) | `pk_…` — client safe |
| `STRIPE_PLANS` | project settings (connected products) | **JSON array** — the plan catalog (see below) |
| `STRIPE_WEBHOOK_SECRET` | project settings (Stripe) | `whsec_…` — verifies webhook authenticity |
| `APP_ENV` | factory (deploy env) | `dev` / `rc` / `prod` — stamped onto Stripe metadata so a shared live account's webhooks route to the right environment (see §5). Default `'dev'` if unset. |

`STRIPE_PLANS` is a JSON array, one entry per tier (sorted by `level` ascending). Each plan that is
sold maps to a Stripe `priceId`. "Free" is **not** a plan here — it is the absence of an active
subscription (level 0).

```json
[
  {"key":"basic","priceId":"price_xxx","name":"베이직","amount":1500,"currency":"jpy","interval":"month","level":1},
  {"key":"pro","priceId":"price_yyy","name":"프로","amount":3000,"currency":"jpy","interval":"month","level":2}
]
```

**Rules:** read via `process.env`; never hardcode; never create `.env*` with real keys. If
`STRIPE_SECRET_KEY` or `STRIPE_PLANS` is missing/empty, the checkout endpoint must return
**503 "payment not configured"** (graceful) rather than throwing at module load.

---

## 2. Dependencies

Add to `package.json` (do NOT run `npm install`):

```json
{ "dependencies": { "stripe": "^17.0.0" } }
```

---

## 3. MySQL `subscriptions` table (add to `lib/db.ts` `_doInit()`)

No `FOREIGN KEY` (user lacks REFERENCES privilege). Join to `users.user_id` at app level.

```sql
CREATE TABLE IF NOT EXISTS subscriptions (
  id                     INT AUTO_INCREMENT PRIMARY KEY,
  user_id                INT NOT NULL,
  stripe_customer_id     VARCHAR(255),
  stripe_subscription_id VARCHAR(255),
  price_id               VARCHAR(255),         -- which plan they're on (maps to STRIPE_PLANS → tier/level)
  status                 VARCHAR(32) NOT NULL DEFAULT 'inactive',
  current_period_end     DATETIME,
  created_at             DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at             DATETIME DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uniq_user (user_id)
)
```

`price_id` records the active plan; the tier/level is derived by looking it up in `STRIPE_PLANS`
(single source — no duplicated level column). `status` mirrors Stripe (`active`, `trialing`,
`past_due`, `canceled`, `inactive`). **Access is not decided by `status` alone** —
`current_period_end` is the source of truth for "paid time left", with a grace window for
`past_due`, and the plan's `level` decides *what* they can access. See `getPlan`/`isSubscribed` in §7.

Also create a **webhook idempotency / audit** table. Stripe **redelivers** events (at-least-once),
so the handler dedupes on the unique Stripe `event.id` before doing any work:

```sql
CREATE TABLE IF NOT EXISTS stripe_events (
  event_id   VARCHAR(255) PRIMARY KEY,
  type       VARCHAR(64),
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
)
```

Finally an **append-only history** table — the `subscriptions` row is only the *current* snapshot,
which is useless for support. CS needs the timeline ("when did they subscribe / why was access lost
/ when did billing fail") to handle refunds and disputes. Every state change appends one row here:

```sql
CREATE TABLE IF NOT EXISTS subscription_history (
  id                     INT AUTO_INCREMENT PRIMARY KEY,
  user_id                INT NOT NULL,
  stripe_subscription_id VARCHAR(255),
  price_id               VARCHAR(255),           -- which plan at this point (tier upgrade/downgrade audit)
  status                 VARCHAR(32) NOT NULL,
  current_period_end     DATETIME,
  reason                 VARCHAR(32) NOT NULL,   -- started | renewed | updated | canceled | payment_failed
  stripe_event_id        VARCHAR(255),           -- ties back to stripe_events for the raw payload
  created_at             DATETIME DEFAULT CURRENT_TIMESTAMP,
  KEY idx_user_time (user_id, created_at)
)
```

---

## 4. Shared Stripe client + plan catalog: `src/lib/stripe.ts`

```typescript
import Stripe from 'stripe';

export type Plan = {
  key: string; priceId: string; name: string;
  amount: number | null; currency: string; interval: string; level: number;
};

let client: Stripe | null = null;
export function getStripe(): Stripe {
  const key = process.env.STRIPE_SECRET_KEY;
  if (!key) throw new Error('STRIPE_NOT_CONFIGURED');
  if (!client) client = new Stripe(key);
  return client;
}

// The injected plan catalog (STRIPE_PLANS). Parsed once; [] if missing/invalid.
let plans: Plan[] | null = null;
export function getPlans(): Plan[] {
  if (plans) return plans;
  try {
    const parsed = JSON.parse(process.env.STRIPE_PLANS || '[]');
    plans = Array.isArray(parsed) ? parsed : [];
  } catch { plans = []; }
  return plans;
}
export function planByPriceId(priceId: string | null | undefined): Plan | undefined {
  return priceId ? getPlans().find((p) => p.priceId === priceId) : undefined;
}

export function isStripeConfigured(): boolean {
  return Boolean(process.env.STRIPE_SECRET_KEY && getPlans().length > 0);
}
```

---

## 5. Checkout: `src/app/api/billing/checkout/route.ts`

```typescript
export const dynamic = 'force-dynamic';

import { NextResponse } from 'next/server';
import { getServerSession } from 'next-auth';
import { authOptions } from '@/app/api/auth/[...nextauth]/route';
import { getStripe, isStripeConfigured, getPlans } from '@/lib/stripe';
import { initDb, getPool } from '@/lib/db';
import { logger } from '@/utils/logger';
import type { RowDataPacket } from 'mysql2/promise';

export async function POST(request: Request) {
  if (!isStripeConfigured()) {
    return NextResponse.json({ error: 'payment not configured' }, { status: 503 });
  }
  const session = await getServerSession(authOptions);
  const userId = (session?.user as { id?: number } | undefined)?.id;
  if (!userId) return NextResponse.json({ error: 'unauthorized' }, { status: 401 });

  // The client sends which plan to buy. Validate it against the catalog — never trust a raw
  // priceId from the request. A single-plan project can default to the only plan.
  const plans = getPlans();
  const { priceId } = await request.json().catch(() => ({ priceId: undefined }));
  const plan = priceId ? plans.find((p) => p.priceId === priceId) : (plans.length === 1 ? plans[0] : undefined);
  if (!plan) return NextResponse.json({ error: 'invalid plan' }, { status: 400 });

  try {
    await initDb();
    const pool = getPool();
    // Reuse an existing Stripe customer if we already created one for this user.
    const [rows] = await pool.execute<RowDataPacket[]>(
      'SELECT stripe_customer_id FROM subscriptions WHERE user_id = ?', [userId]
    );
    const existingCustomer = rows[0]?.stripe_customer_id as string | undefined;

    const origin = new URL(request.url).origin;
    const stripe = getStripe();
    // Stamp the environment so a SHARED live Stripe account (rc + prod) can route webhooks to the
    // right app. The webhook consumer/relay forwards/handles an event only when env matches.
    const appEnv = process.env.APP_ENV || 'dev';
    const checkout = await stripe.checkout.sessions.create({
      mode: 'subscription',
      line_items: [{ price: plan.priceId, quantity: 1 }],
      customer: existingCustomer || undefined,
      client_reference_id: String(userId),
      metadata: { user_id: String(userId), env: appEnv },
      subscription_data: { metadata: { user_id: String(userId), env: appEnv } },
      success_url: `${origin}/billing/success?session_id={CHECKOUT_SESSION_ID}`,
      cancel_url: `${origin}/billing/cancel`,
    });
    return NextResponse.json({ url: checkout.url });
  } catch (error) {
    logger.error('checkout failed', error instanceof Error ? error : String(error));
    return NextResponse.json({ error: 'checkout failed' }, { status: 500 });
  }
}
```

The pricing page renders `getPlans()` (one "구독하기" button per tier) and POSTs the chosen
`{ priceId }` here, then redirects to `data.url`. Note `subscription_data.metadata.user_id` above:
it stamps the user onto the subscription so §6's `customer.subscription.*` lifecycle events can
resolve them. Keep it in place.

> 🔴 **Embedded Checkout `ui_mode` value drift (Ticket #2053):** If you use **embedded** checkout
> (`<EmbeddedCheckout>` rather than the hosted redirect above), Stripe **deprecated `ui_mode: 'embedded'`
> in favor of `ui_mode: 'embedded_page'`**. Sending the old value makes `sessions.create` throw and the
> embedded checkout route returns 500. Use `ui_mode: 'embedded_page'` and verify `@stripe/stripe-js` /
> `@stripe/react-stripe-js` mount the returned `client_secret`. More generally: Stripe enum/param values
> drift across API versions — when a billing call 500s, check the raw Stripe error for a rejected/deprecated
> parameter value before assuming a logic bug, and mirror the param shape of a call that currently works.

---

## 5.2 Billing Portal: `src/app/api/billing/portal/route.ts`

Subscribers must be able to **cancel, update their card, and see invoices** without contacting
support. Don't build any of that — hand off to Stripe's hosted **Billing Portal**. Changes the user
makes there come back as the same `customer.subscription.*` webhooks (§6), so state stays in sync.

```typescript
export const dynamic = 'force-dynamic';

import { NextResponse } from 'next/server';
import { getServerSession } from 'next-auth';
import { authOptions } from '@/app/api/auth/[...nextauth]/route';
import { getStripe, isStripeConfigured } from '@/lib/stripe';
import { initDb, getPool } from '@/lib/db';
import { logger } from '@/utils/logger';
import type { RowDataPacket } from 'mysql2/promise';

export async function POST(request: Request) {
  if (!isStripeConfigured()) return NextResponse.json({ error: 'payment not configured' }, { status: 503 });
  const session = await getServerSession(authOptions);
  const userId = (session?.user as { id?: number } | undefined)?.id;
  if (!userId) return NextResponse.json({ error: 'unauthorized' }, { status: 401 });

  try {
    await initDb();
    const [rows] = await getPool().execute<RowDataPacket[]>(
      'SELECT stripe_customer_id FROM subscriptions WHERE user_id = ?', [userId]
    );
    const customer = rows[0]?.stripe_customer_id as string | undefined;
    if (!customer) return NextResponse.json({ error: 'no subscription' }, { status: 404 });

    const origin = new URL(request.url).origin;
    const portal = await getStripe().billingPortal.sessions.create({
      customer, return_url: `${origin}/billing`,
    });
    return NextResponse.json({ url: portal.url });
  } catch (error) {
    logger.error('portal failed', error instanceof Error ? error : String(error));
    return NextResponse.json({ error: 'portal failed' }, { status: 500 });
  }
}
```

Client "구독 관리" button POSTs here and redirects to `data.url`.

> 🔵 **Prefer the Billing Portal for card changes.** It handles 3DS, validation, and failure UX for
> you. Build a custom inline card-change form (§5.3) ONLY when product requires it.

---

## 5.3 Inline card change (SetupIntent + PaymentElement) — the 3DS redirect MUST be handled (MANDATORY)

If you build a custom in-page card-change form (PaymentElement + `stripe.confirmSetup()`) instead of
handing off to the Billing Portal (§5.2), you take on the full 3DS redirect round-trip. Two recurring
bugs come from doing half of it:

> 🔴 **Ticket #2083 — `confirmSetup` missing `return_url`:** `CardChangeForm.handleSubmit` called
> `stripe.confirmSetup({ elements, redirect: 'if_required' })` with **no `confirmParams.return_url`**.
> Stripe **requires** `return_url` on `confirmSetup`/`confirmPayment` even with `redirect: 'if_required'`
> — a 3DS-capable card needs an external redirect target, so the call is rejected without it and the
> card change fails in test mode.
>
> 🔴 **Ticket #2084 — redirect return never handled (silent data loss):** Once `return_url` was added,
> 3DS cards redirected back to `/billing?card_updated=true`, but **no code read that param**. The
> component only checked `?success`/`?canceled`. The confirmed SetupIntent's payment method was never
> saved (`POST /api/billing/payment-method/default` never ran), no message appeared, and the old card
> stayed default. The change was silently lost after authentication.

**MANDATORY for any custom SetupIntent card-change flow:**

1. **Always pass `return_url`** to `confirmSetup`/`confirmPayment`, even with `redirect: 'if_required'`.
   Non-3DS cards complete in-page (you get `setupIntent` back); 3DS cards redirect away and come back.
   ```typescript
   const { error, setupIntent } = await stripe.confirmSetup({
     elements,
     confirmParams: { return_url: `${window.location.origin}/billing?card_updated=true` },
     redirect: 'if_required',
   });
   // In-page path (no 3DS): setupIntent is defined here → save its payment_method now.
   // 3DS path: the browser navigates to return_url; this code does NOT resume — rule 2 handles it.
   ```
2. **Implement the return handler for `return_url`.** A SetupIntent confirmed via redirect resumes the
   page fresh — the in-page resolution code never runs. On mount, detect the return and finish the job:
   - Read `?card_updated=true` (or your chosen flag) **plus** `setup_intent_client_secret` (Stripe appends it).
   - **Re-verify server truth — never trust the URL flag alone.** Call
     `stripe.retrieveSetupIntent(client_secret)` and require `status === 'succeeded'` before saving.
   - On success, save the confirmed method (`POST /api/billing/payment-method/default`), show a
     success/error banner, refresh state, and **strip the query params** (`router.replace`) so a reload
     doesn't re-run it.
   - Guard with a one-shot ref so the effect fires exactly once (see `web_dev_guide.md` — one-shot URL
     signal cleanup).
   ```typescript
   const didHandle = useRef(false);
   useEffect(() => {
     if (didHandle.current) return;
     const sp = new URLSearchParams(window.location.search);
     if (sp.get('card_updated') !== 'true') return;
     const cs = sp.get('setup_intent_client_secret');
     if (!cs || !stripe) return;
     didHandle.current = true;
     (async () => {
       const { setupIntent } = await stripe.retrieveSetupIntent(cs);
       if (setupIntent?.status === 'succeeded' && setupIntent.payment_method) {
         await fetch('/api/billing/payment-method/default', {
           method: 'POST',
           body: JSON.stringify({ payment_method: setupIntent.payment_method }),
         });
         setCardUpdatedMessage('カードを変更しました');
       } else {
         setCardUpdatedMessage('カード変更に失敗しました');
       }
       await refreshBilling();
       router.replace('/billing');   // ← strip params so reload/back doesn't re-fire
     })();
   }, [stripe]);
   ```
3. **Add `setup_intent.succeeded` to the webhook (§6) as the async safety net** — same hybrid principle
   as §7.2. The redirect handler is the happy path; the webhook reconciles if the user closes the tab
   mid-return. Stamp `metadata.user_id` on the SetupIntent at create time (like §5's checkout metadata)
   so the webhook can resolve the user, then `setDefaultPaymentMethod(...)` under the
   `recordEventOnce` idempotency gate.
4. **Create the SetupIntent with `metadata.user_id`** so both the webhook and any audit can attribute it:
   `createSetupIntent(customerId, userId)` → `stripe.setupIntents.create({ customer, metadata: { user_id } })`.

**Test coverage (MANDATORY):**
- [ ] `confirmSetup` is called with `confirmParams.return_url` containing `/billing?card_updated=true`
- [ ] Return handler with `card_updated=true` + a `succeeded` SetupIntent → POSTs default payment method, shows success, fires `router.replace`
- [ ] Return handler with a **non-`succeeded`** SetupIntent → shows failure, does NOT save (URL flag not trusted)
- [ ] Return handler runs **once** (re-render / reload does not re-POST — one-shot ref)
- [ ] Webhook `setup_intent.succeeded` → resolves user via metadata, sets default method, idempotent on redelivery

---

## 6. Webhook: `src/app/api/billing/webhook/route.ts`

🔴 Stripe signature verification needs the **raw** request body. In App Router use
`await request.text()` (never `request.json()` first) and pass the raw string to
`constructEvent`.

```typescript
export const dynamic = 'force-dynamic';

import { NextResponse } from 'next/server';
import type Stripe from 'stripe';
import { getStripe } from '@/lib/stripe';
import { upsertSub, hasProcessedEvent, recordEventOnce } from '@/lib/subscriptions';
import { logger } from '@/utils/logger';

export async function POST(request: Request) {
  const secret = process.env.STRIPE_WEBHOOK_SECRET;
  if (!secret) return NextResponse.json({ error: 'webhook not configured' }, { status: 503 });

  const body = await request.text();
  const sig = request.headers.get('stripe-signature') ?? '';
  let event: Stripe.Event;
  try {
    event = getStripe().webhooks.constructEvent(body, sig, secret);
  } catch (error) {
    logger.warn('webhook signature verification failed', error instanceof Error ? error.message : String(error));
    return NextResponse.json({ error: 'invalid signature' }, { status: 400 });
  }

  // Shared-account guard: on a live account shared across environments (rc + prod), Stripe fans
  // EVERY event to EVERY consumer. Handle only events stamped for THIS environment (§5 metadata.env).
  // No tag (undefined) → process it (don't drop legitimate untagged events).
  const appEnv = process.env.APP_ENV || 'dev';
  const eventEnv = (event.data.object as { metadata?: Record<string, string> | null })?.metadata?.env;
  if (eventEnv && eventEnv !== appEnv) {
    return NextResponse.json({ received: true, ignored: 'env-mismatch' });
  }

  // Idempotency: Stripe redelivers events. Read-only check; if already processed, ack and skip.
  // Always return 200 on a duplicate so Stripe stops retrying.
  if (await hasProcessedEvent(event.id)) {
    return NextResponse.json({ received: true, duplicate: true });
  }

  try {
    if (event.type === 'checkout.session.completed') {
      const s = event.data.object as Stripe.Checkout.Session;
      const userId = Number(s.metadata?.user_id || s.client_reference_id);
      if (userId) {
        // The session carries no price without expansion; price_id is filled by the
        // subscription.* event / success-page retrieve below. Pass null (COALESCE keeps it).
        await upsertSub(userId, s.customer as string | null,
          s.subscription as string | null, null, 'active', null,
          { reason: 'started', eventId: event.id });
      }
    } else if (event.type === 'customer.subscription.updated' || event.type === 'customer.subscription.deleted') {
      const sub = event.data.object as Stripe.Subscription;
      const userId = Number(sub.metadata?.user_id);
      if (userId) {
        const deleted = event.type === 'customer.subscription.deleted';
        const status = deleted ? 'canceled' : sub.status;
        const reason = deleted ? 'canceled' : (sub.status === 'past_due' ? 'payment_failed' : 'updated');
        const priceId = sub.items?.data?.[0]?.price?.id ?? null; // current plan (handles upgrade/downgrade)
        await upsertSub(userId, sub.customer as string, sub.id, priceId, status,
          sub.current_period_end, { reason, eventId: event.id });
      }
    }
    // Record AFTER every side effect above has completed successfully — see the rule below.
    await recordEventOnce(event.id, event.type);
    return NextResponse.json({ received: true });
  } catch (error) {
    logger.error('webhook handling failed', error instanceof Error ? error : String(error));
    return NextResponse.json({ error: 'handler error' }, { status: 500 });
  }
}
```

### 🔴 Webhook idempotency MUST be recorded AFTER success, not before (MANDATORY)

> 🔴 **Ticket #2643:** the idempotency gate called `recordEventOnce` (the INSERT that marks an event "processed") **before** running the event's side effects. When a side effect threw partway through (e.g. `setDefaultPaymentMethod` failed after the DB write succeeded), the event was already recorded as processed — Stripe's automatic retry of that same event was then treated as a duplicate and silently skipped, permanently losing the side effect. No error surfaced anywhere; the customer's default payment method was simply never set.

**Rules:**
1. **The early duplicate-skip check must be read-only** (`hasProcessedEvent` — a `SELECT`, no write) — never the INSERT-based `recordEventOnce` used as a gate.
2. **`recordEventOnce` (the actual "mark as processed" write) runs exactly once, at the very end of the `try` block, only after every side effect for that event type has completed without throwing.** If any side effect throws, execution never reaches `recordEventOnce`, the event is NOT marked processed, and Stripe's retry will correctly re-attempt the side effects from scratch.
3. This applies to **every** webhook branch that has side effects requiring "exactly-once" semantics (subscription upserts, dispute handling, payment-method updates) — not just the example above. Do not call the recording write before the effect it is meant to make idempotent.
4. **Principle**: a "processed" marker records a fact about the past (*"this side effect already happened"*) — it must only be written once that fact is actually true.

### 🔴 Dispute handling MUST be reversible (`charge.dispute.created` / `charge.dispute.closed`) (MANDATORY)

> 🔴 **Ticket #2069 — permanent lockout of legitimate customers:** A `charge.dispute.created` branch **irreversibly DELETE**d the Stripe subscription, and there was **no `charge.dispute.closed` handler**. A customer who *won* the dispute (or whose bank opened it in error) was permanently banned with no recovery path.

**Rules:**
1. **`charge.dispute.created` must revoke access reversibly — never hard-DELETE the subscription.** Set local status to `canceled` (revoke access), append history (`reason: 'disputed'`), and stop renewal reversibly via `cancel_at_period_end = true` on the live sub. Do NOT call the Stripe DELETE/cancel-immediately API here.
2. **Add a `charge.dispute.closed` handler:**
   - `dispute.status === 'won'` → **restore access**: re-sync from the real Stripe state, clear `cancel_at_period_end`, append history (`reason: 'updated'`).
   - `dispute.status === 'lost'` (or `warning_closed`) → keep access revoked (a final Stripe DELETE is acceptable only here, where the loss is confirmed).
3. **Keep the idempotency gate on both branches** — Stripe redelivers dispute events. Check with `hasProcessedEvent` up front; call `recordEventOnce` only after the branch's DB update (access revoke/restore) has completed successfully (see the record-after-success rule above).
4. Resolve the user the same way for both events (`getCharge(dispute.charge).customer` → `getUserIdByCustomerId`).

**Principle:** webhook side-effects that revoke access on a *reversible* signal (dispute, past_due) must themselves be reversible. Reserve irreversible deletes for terminal, confirmed states.

### 🔴 Selecting the "current" subscription from a Stripe list (MANDATORY)

> 🔴 **Ticket #2063:** `getActiveSubscription` listed `?status=all` **unsorted** and returned `list[0]`. A stale `past_due` (or `incomplete`) row could sort first and get cached as "current", breaking cancel/resume/card-change.

When you must pick one subscription from a multi-status list:
1. **Sort by `created` descending** (newest first) within each status.
2. **Apply a status priority**: `active` → `trialing` → `past_due`. Pick the newest of the highest available priority.
3. **Return `null` if none of those statuses exist** — never fall back to `list[0]`. `incomplete`/`incomplete_expired`/`canceled` must NOT be selected as the current subscription.

### 🔴 Refund status is NOT in `invoice.status` (MANDATORY)

> 🔴 **Recurring Bug (Tickets #2055, #2056):** Fully/partially refunded invoices still showed `支払済み` (paid) because `invoice.status` stays `paid` after a refund. Refund state lives on the **charge** (`amount_refunded` vs `amount`), and on newer Stripe API versions `invoice.charge` is often `null` — the charge must be resolved via `payment_intent.latest_charge`, `invoice.payments`, or the `invoice_payments` API.

**Rules:**
1. **Derive refund status from the charge, not the invoice:** `amount_refunded >= amount` → `refunded` (返金済み); `0 < amount_refunded < amount` → `partially_refunded` (一部返金); else fall back to `invoice.status`.
2. **Do NOT assume a single charge-link path** — try `invoice.charge`, `invoice.payment_intent.latest_charge`, `invoice.payments.data[]`, and finally the `invoice_payments` API. API version determines which is populated.
3. **Avoid N+1** — prefer `expand[]`, or build one `payment_intent → {amount, amount_refunded}` map per customer (1 charges-list call) and reuse it across invoices; fall back to ≤1 `invoice_payments` call per invoice only when needed.

---

## 7. Shared subscription helpers: `src/lib/subscriptions.ts`

Both the webhook (§6) and the success page (§7.2) write subscription state, so the upsert lives in
**one place** — which also appends the audit history (§3) and exposes the idempotency + access
helpers. `ON DUPLICATE KEY UPDATE` on the unique `user_id` makes both callers idempotent — whichever
arrives first wins, the other is a harmless update, and the §3 out-of-order guard prevents a stale
event from regressing newer state.

```typescript
import { initDb, getPool } from '@/lib/db';
import { planByPriceId, type Plan } from '@/lib/stripe';
import type { RowDataPacket } from 'mysql2/promise';

const GRACE_DAYS = 3; // ④ see readActive() below for why

function toMysqlUtc(unixSeconds: number | null): string | null {
  return unixSeconds ? new Date(unixSeconds * 1000).toISOString().slice(0, 19).replace('T', ' ') : null;
}

/**
 * Upserts the snapshot AND appends one history row, in one place so they never drift.
 * `meta.reason`: started | renewed | updated | canceled | payment_failed.
 */
export async function upsertSub(
  userId: number, customerId: string | null, subId: string | null,
  priceId: string | null, status: string, periodEnd: number | null,
  meta: { reason: string; eventId?: string | null } = { reason: 'updated' },
) {
  await initDb();
  const pool = getPool();
  const periodEndStr = toMysqlUtc(periodEnd);

  // ③ Out-of-order guard: webhooks can arrive out of order. Never move current_period_end
  // backward, and only apply an event's status when its period is not older than the stored one.
  // NULL incoming values (price/period from an activation event) never clobber stored ones.
  await pool.execute(
    `INSERT INTO subscriptions (user_id, stripe_customer_id, stripe_subscription_id, price_id, status, current_period_end)
       VALUES (?, ?, ?, ?, ?, ?)
     ON DUPLICATE KEY UPDATE
       stripe_customer_id     = COALESCE(VALUES(stripe_customer_id), stripe_customer_id),
       stripe_subscription_id = COALESCE(VALUES(stripe_subscription_id), stripe_subscription_id),
       price_id               = COALESCE(VALUES(price_id), price_id),
       status = IF(VALUES(current_period_end) IS NULL OR current_period_end IS NULL
                     OR VALUES(current_period_end) >= current_period_end,
                   VALUES(status), status),
       current_period_end = IF(current_period_end IS NULL
                     OR (VALUES(current_period_end) IS NOT NULL AND VALUES(current_period_end) >= current_period_end),
                   VALUES(current_period_end), current_period_end),
       updated_at = CURRENT_TIMESTAMP`,
    [userId, customerId, subId, priceId, status, periodEndStr]
  );

  // Append-only timeline — what CS reads to reconstruct "what happened" (incl. plan/upgrade changes).
  await pool.execute(
    `INSERT INTO subscription_history (user_id, stripe_subscription_id, price_id, status, current_period_end, reason, stripe_event_id)
       VALUES (?, ?, ?, ?, ?, ?, ?)`,
    [userId, subId, priceId, status, periodEndStr, meta.reason, meta.eventId ?? null]
  );
}

/** ② Idempotency read-only probe: true if this event.id was already recorded as processed. */
export async function hasProcessedEvent(eventId: string): Promise<boolean> {
  await initDb();
  const [rows] = await getPool().execute<RowDataPacket[]>(
    'SELECT 1 FROM stripe_events WHERE event_id = ? LIMIT 1', [eventId]
  );
  return rows.length > 0;
}

/**
 * ② Idempotency write: records event.id as processed. Call this ONLY after every side effect
 * for the event has completed successfully — see §6's "record-after-success" rule for why.
 * Returns false (already recorded) on a duplicate call; true on first record.
 */
export async function recordEventOnce(eventId: string, type: string): Promise<boolean> {
  await initDb();
  try {
    await getPool().execute('INSERT INTO stripe_events (event_id, type) VALUES (?, ?)', [eventId, type]);
    return true;
  } catch (error) {
    if ((error as { code?: string }).code === 'ER_DUP_ENTRY') return false; // already processed
    throw error;
  }
}

/**
 * ①④ Shared access check. Returns the active row (with its price_id) or null when the user has no
 * live access. "Live" = non-terminal status AND paid time left (+ grace). The grace window honors
 * Stripe's past_due retry period AND absorbs webhook/renewal lag, so a paying user is never locked
 * out at the renewal boundary if the deployed app's webhook was briefly unreachable (VPN).
 */
async function readActive(userId: number): Promise<{ priceId: string | null } | null> {
  await initDb();
  const [rows] = await getPool().execute<RowDataPacket[]>(
    `SELECT status, current_period_end, price_id FROM subscriptions WHERE user_id = ?`, [userId]
  );
  const row = rows[0];
  if (!row) return null;
  const status = row.status as string;
  // 🔴 Ticket #2064: this terminal list MUST also include 'paused' and 'inactive'.
  // 'inactive' is the placeholder stamped at customer-create time (never paid); 'paused' is a
  // halted subscription. Omitting them granted free access. Keep this list exhaustive.
  if (['canceled', 'unpaid', 'incomplete', 'incomplete_expired', 'paused', 'inactive'].includes(status)) return null;
  const periodEnd = row.current_period_end ? new Date(row.current_period_end) : null;
  // 🔴 Ticket #2064: when period_end is NULL, ONLY active/trialing may be live (activation not yet
  // synced). Any other non-terminal status (e.g. past_due) with NULL period_end must be denied —
  // never grant unbounded access just because period_end hasn't been written.
  const live = periodEnd
    ? periodEnd.getTime() + GRACE_DAYS * 86_400_000 > Date.now()
    : (status === 'active' || status === 'trialing'); // activated, period not yet synced
  return live ? { priceId: (row.price_id as string | null) ?? null } : null;
}

/** Boolean access — has any live paid subscription (tier-agnostic). */
export async function isSubscribed(userId: number): Promise<boolean> {
  return (await readActive(userId)) !== null;
}

/** The user's current plan (catalog tier), or null if free / not subscribed. */
export async function getPlan(userId: number): Promise<Plan | null> {
  const active = await readActive(userId);
  return active ? (planByPriceId(active.priceId) ?? null) : null;
}

/**
 * Tier gate for feature access. `minLevel` 0 = everyone (free). A subscriber whose price is missing
 * from the catalog still counts as level 1 — don't lock out a paying user over a catalog mismatch.
 */
export async function hasPlanLevel(userId: number, minLevel: number): Promise<boolean> {
  const active = await readActive(userId);
  if (!active) return minLevel <= 0;
  const level = planByPriceId(active.priceId)?.level ?? 1;
  return level >= minLevel;
}
```

---

## 7.2 Success page — synchronous activation (HYBRID, mandatory)

🔵 **Do NOT rely on the webhook alone to activate** — see the Overview for why (VPN blocks direct
webhook delivery to the deployed dev app; §8 covers delivery/testing options). This page is the
synchronous half of that hybrid: activating on the redirect makes the happy path work without any
webhook delivery, while the webhook (§6) keeps state in sync afterward for renewals, cancellations,
and `past_due`.

`src/app/billing/success/page.tsx` is a **server component** that retrieves the Checkout Session
server-side, verifies it is paid and belongs to the logged-in user, then upserts via the shared
helper:

```typescript
export const dynamic = 'force-dynamic';

import { getServerSession } from 'next-auth';
import { authOptions } from '@/app/api/auth/[...nextauth]/route';
import { getStripe, isStripeConfigured } from '@/lib/stripe';
import { upsertSub } from '@/lib/subscriptions';
import { logger } from '@/utils/logger';
import type Stripe from 'stripe';

export default async function BillingSuccess(
  { searchParams }: { searchParams: Promise<{ session_id?: string }> }
) {
  const { session_id: sessionId } = await searchParams;   // Next 15+: searchParams is async
  const auth = await getServerSession(authOptions);
  const userId = (auth?.user as { id?: number } | undefined)?.id;

  let activated = false;
  if (isStripeConfigured() && sessionId && userId) {
    try {
      const cs = await getStripe().checkout.sessions.retrieve(sessionId, { expand: ['subscription'] });
      const sessionUser = Number(cs.metadata?.user_id || cs.client_reference_id);
      // Defense: only activate a PAID session that belongs to THIS user (session_id is URL-supplied).
      if (cs.payment_status === 'paid' && sessionUser === userId) {
        const sub = cs.subscription as Stripe.Subscription | null;
        const priceId = sub?.items?.data?.[0]?.price?.id ?? null; // which plan they bought
        await upsertSub(userId, cs.customer as string | null,
          sub?.id ?? null, priceId, sub?.status ?? 'active', sub?.current_period_end ?? null,
          { reason: 'started', eventId: cs.id });
        activated = true;
      }
    } catch (error) {
      // Non-fatal — the webhook will reconcile even if this retrieve fails.
      logger.warn('success-page activation failed', error instanceof Error ? error.message : String(error));
    }
  }

  return (
    <main>
      <h1>{activated ? '구독이 활성화되었습니다 🎉' : '결제를 확인하고 있습니다…'}</h1>
    </main>
  );
}
```

`src/app/billing/cancel/page.tsx`: a simple "결제가 취소되었습니다" confirmation page.

---

## 8. Webhook delivery & testing

The webhook (§6) still must run for the async lifecycle it's responsible for (see §7.2 for why
activation itself doesn't depend on it). There is no single switch — pick the row below that matches
where the app runs. `stripe listen` only opens an **outbound** connection to Stripe, so it never
requires public inbound or weakens a VPN.

### 8.1 Local (single developer, app on your machine)

```
stripe login
stripe listen --forward-to localhost:3000/api/billing/webhook
```

`stripe listen` prints a `whsec_…` — set it as `STRIPE_WEBHOOK_SECRET` in `.env.local` for the local
run (it differs from any deployed secret). Run a real test checkout and confirm the `subscriptions`
row reaches `active`.

### 8.2 Shared dev / QA (app deployed behind VPN)

QA testers must not each install anything. Instead run **one persistent `stripe listen` daemon** on
an infra host that can both (a) reach `api.stripe.com` outbound and (b) reach the deployed app's
`/api/billing/webhook`:

```
# headless (no interactive `stripe login`) — use a restricted/secret TEST key
stripe listen --api-key rk_test_xxx \
  --forward-to http://<deployed-app-host>:<port>/api/billing/webhook
```

🔴 **The secret must match.** The `whsec_…` this daemon uses has to equal the `STRIPE_WEBHOOK_SECRET`
injected into the deployed app, or §6 rejects every event with 400. Capture it once with
`stripe listen --print-secret` and save it as that environment's webhook secret in project settings
(it is then injected at deploy time alongside the other `STRIPE_*` vars).

> Because of the §7.2 hybrid activation, this daemon is **not** required for happy-path verification —
> a fresh checkout activates on the success redirect regardless. The daemon exists to exercise the
> async lifecycle; drive those events deterministically:
>
> ```
> stripe trigger customer.subscription.updated
> stripe trigger customer.subscription.deleted
> ```

---

## 9. Testing (unit)

Mock the Stripe module so no network calls happen:

```typescript
jest.mock('@/lib/stripe', () => ({
  getStripe: () => ({ checkout: { sessions: { create: jest.fn().mockResolvedValue({ url: 'https://stripe.test/checkout' }) } } }),
  isStripeConfigured: () => true,
  getPlans: () => [{ key: 'basic', priceId: 'price_basic', name: 'Basic', amount: 1500, currency: 'jpy', interval: 'month', level: 1 }],
  planByPriceId: (id: string) => (id === 'price_basic' ? { key: 'basic', priceId: 'price_basic', level: 1 } : undefined),
}));
```

Cover: 503 when unconfigured, 401 when not logged in, checkout returns a URL for a **valid catalog
priceId** but **400 for a priceId not in the catalog**, webhook rejects bad signatures (400),
webhook **skips a duplicate `event.id`** (idempotency), success-page activation upserts on a paid
session but **ignores a session whose user does not match** the logged-in user, `isSubscribed` is
true within the grace window but false once `current_period_end` + grace has passed, and
`hasPlanLevel` gates by tier (level-2 required → a level-1 subscriber is denied, free user denied).

---

## 10. Checklist

- [ ] `stripe` in `package.json` (no `npm install`)
- [ ] `src/lib/stripe.ts` — `getStripe`, `getPlans`/`planByPriceId` (parse `STRIPE_PLANS`), `isStripeConfigured`
- [ ] Three tables in `lib/db.ts` `_doInit()` (no FK): `subscriptions` (unique `user_id`, has `price_id`), `stripe_events` (PK `event_id`), `subscription_history` (append-only, has `price_id`)
- [ ] `POST /api/billing/checkout` — session-gated, takes `{priceId}` **validated against the catalog** (single-plan defaults), 503 if unconfigured, `subscription_data.metadata.user_id` set
- [ ] `POST /api/billing/portal` — session-gated, opens Stripe Billing Portal for the user's customer
- [ ] `src/lib/subscriptions.ts` — `upsertSub` (price_id + ③ guard + history), `recordEventOnce` (②), `isSubscribed`/`getPlan`/`hasPlanLevel` (①④ period_end + grace + tier)
- [ ] `POST /api/billing/webhook` — raw body, signature-verified, dedupes on `event.id`, captures `price_id` from subscription items, upserts via shared `upsertSub`
- [ ] Pricing page renders `getPlans()` (one button per tier); `success/page.tsx` server component activates only when paid + owner matches; `cancel/page.tsx` simple
- [ ] Feature gating uses `hasPlanLevel(userId, N)` (free = level 0); all `STRIPE_*` vars from `process.env` only, no hardcoding
- [ ] Unit tests written per the full coverage list in §9
