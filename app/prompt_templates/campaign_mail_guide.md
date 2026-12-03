# Campaign / bulk mail (Resend Broadcasts)

Transactional mail (verification codes, password reset — **one message to one person**) goes over
**SMTP**; see `social_login_guide.md` §11.4. Bulk **campaign** mail (contacts, segments, broadcasts —
**one message to a list**) **cannot** go over SMTP. It requires REST calls to `api.resend.com`.

The two paths have **separate quotas** on the same Resend account (transactional 3,000/month ·
100/day; marketing 1,000 contacts · unlimited sends), so a project may use one, the other, or both.

## Platform-injected env — these exact names

| Env var | Example | Notes |
|---------|---------|-------|
| `RESEND_API_KEY` | `re_xxx` | **Full-access** key. A sending-only key returns `401 restricted_api_key` on contact/segment/broadcast endpoints |
| `CRM_MAIL_FROM` | `no-reply@<verified-domain>` | campaign sender. **Separate from `SMTP_FROM`** — set independently per project/environment |

🔴 **NEVER invent env names for these.** These two names are the platform contract. A project that
makes up its own (`MAIL_FROM`, `RESEND_FROM`, `CAMPAIGN_SENDER`, …) ships an app whose value is never
injected, so the feature reports "not configured" forever **while the key sits right there** — and the
mismatch is invisible until someone opens the screen and finds the button disabled.

## Rules

- **Gate the feature on BOTH being present**, and report **which one** is missing. "Not configured"
  without naming the missing half sends the operator hunting.
- **NEVER fabricate a default sender.** Resend requires `from`, and a made-up address on an
  unverified domain is rejected **at send time** — the latest, most confusing place to fail.
  No value ⇒ refuse to send and say so.
- **Read both at call time**, not into a module top-level constant, so a redeploy picks up a change.
- Env is baked at **deploy** time. Saving a new key/sender does not reach a running container until
  that environment is redeployed.
- A campaign goes to a **whole segment**. Build one segment per (date × template); mixing templates
  into one segment sends the same person several messages in one day.

## Usage/quota dashboards MUST count campaign and transactional separately (Tickets #3818, #3848)

A "usage" screen showing progress against the transactional quota (100/day · 3,000/month) is
worthless — actively misleading — if its numerator includes campaign sends, because campaign
sends are **unlimited** and have no corresponding quota to measure against.

- **`GET /emails` returns the account's entire send history (both paths mixed). It is NOT the
  transactional count.** To get transactional-only, separately call `GET /broadcasts` (paginate
  if needed) for the same window and **subtract**: `transactional = total_emails − broadcasts_in_window`.
  Do not assume the two paths can't be told apart — they can.
- **Never render one gauge/progress-bar with a campaign numerator over a transactional
  denominator** (or vice versa). If a metric has no real quota (campaign sends), show it as a
  plain count with no limit/percent — don't invent a denominator for it.
- **If the subtraction goes negative, show an explicit "집계 불일치" (mismatch) state — never
  silently clamp to 0.** A silent 0 reads as "nothing used," hiding the exact discrepancy an
  operator needs to see.
- **Never show 0 on a lookup failure.** Keep a distinct "조회 실패" state — 0 reads as "safe," which
  is the opposite of what a failed check should communicate.
- **The Resend account is typically shared across multiple projects/environments on this
  platform.** A transactional count computed this way includes sends from OTHER projects sharing
  the same account — that's correct, not a bug: the quota is account-wide, so the dashboard must
  show what the ACCOUNT has used against the shared limit, not just this admin's own sends. Say so
  in the help text.
- Send requests with a normal browser-like `User-Agent` — Resend/Cloudflare has been observed
  403-blocking default library user agents (e.g. bare `Python-urllib`).

## Test-send MUST go through the campaign (Broadcast) path, never the transactional path (Ticket #3819)

A "test send" feature for a CRM/campaign template must never call the transactional endpoint
(`POST /emails` or SMTP) — that path shares the hard-capped transactional quota with the parent
app's real signup/auth mail, so a handful of template tests can measurably eat into (or exhaust)
the quota that OTP/password-reset mail depends on. It also can never show the real per-subscriber
unsubscribe link (Resend only generates that at broadcast-send time), so testing over the
transactional path can never validate the unsubscribe footer either.

- Route test sends through `POST /broadcasts` (the same broadcast machinery real campaigns use),
  targeting a **dedicated, reusable, environment-scoped test segment** (e.g. `crm-{env}-test`,
  distinct from real per-send segments like `crm-{date}-{template_code}`).
- **NEVER reuse a real campaign segment for a test send.** dev/rc share one Resend account, so a
  same-named segment collision overwrites the other environment's real recipient list — a broadcast
  built against it goes to real members.
- **Before every test send, re-verify the test segment's contact list is exactly the requesting
  admin — nothing else** — do this as a defense-in-depth check even if a request-level "recipient
  must be self" validation already exists upstream; a stale or corrupted segment membership is a
  second, independent way to leak a broadcast to unintended recipients.
- Broadcasts are asynchronous — a test-send response should report "requested" plus the broadcast
  id, not "sent," and the UI copy must say so.

## Unsubscribe-link clicks arrive as a contact-level event, not a per-email event (Ticket #3827)

Resend has no "unsubscribe click" event scoped to an individual sent email. A footer unsubscribe
link click surfaces as `contact.updated` with `unsubscribed: true`, keyed by **contact `email`**,
with **no `email_id`** — a different identifier axis than the other 7 email-lifecycle webhook
events (`sent`/`delivered`/`opened`/`clicked`/`bounced`/`complained`/`failed`), which all key by
`email_id`. Do not assume a generic webhook payload parser that requires `email_id` will pass this
event through — verify it explicitly handles a payload with only `email.data.email` present.

- **Handle `contact.updated` explicitly** and, when `unsubscribed === true`, record it directly
  (e.g. `addCrmUnsubscribe({ email, reason: ..., source: 'resend_webhook' })`) — do NOT try to
  match it to a `crm_send_log` row via `updateCrmSendByResendEmailId()`; there is no email id to
  match against.
- **Only act on `unsubscribed === true`.** The same event also fires for re-subscribes and profile
  edits (name changes) — treating `unsubscribed === false` as "clear an existing unsubscribe" is
  out of scope and a different feature.
- **This closes a real gap, not a cosmetic one**: segment-resync code that re-adds a contact with
  `unsubscribed: false` explicitly (to prevent membership-count drift — keep that code, it's
  correct for the bounce/complaint case) will silently RESURRECT and re-send to anyone who
  unsubscribed by link click, if your own DB never learned about the click. If a project handles
  bounce/complaint unsubscribes today, verify link-click unsubscribes are wired too — don't assume
  one webhook handler covers all three.
- Verify the event is actually subscribed to in the Resend dashboard — code handling an event type
  that was never subscribed receives nothing and looks fixed while doing nothing.

## Campaign body variable resolution must be identical between preview and real send (Ticket #3838)

Any per-recipient template variable (greeting name, etc.) MUST be computed by exactly one shared
function, called from both the send path and the preview path. If they diverge even slightly
(e.g. one reads `first_name`, the other computes a fallback chain), the preview an operator
approves stops matching what subscribers actually receive. When choosing a name-part for a
greeting: prefer the surname/family-name field, fall back to the full display name (handles
single-token names with no space and names with no separate surname field), and only fall back to
a template-supplied placeholder as the last resort — never fall back straight to a placeholder
when a usable name value exists in some form.
