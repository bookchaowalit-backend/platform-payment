# ADR-0009 — platform-payment owns the payment domain; hooks-worker stays the Stripe webhook ingress

- **Status:** Proposed (needs the owner's approval before any code, variable or Stripe change)
- **Date:** 2026-12-18
- **Replaces when accepted:** owner decision D8 as recorded in [ADR-0003](ADR-0003-stripe-test-mode-only-live-refused.md) ("no flag or env may enable live mode, and none may be added")
- **Related:** ADR-0004 (durable idempotency, webhook-only settlement), ADR-0005 (double-entry ledger), hooks-worker ADR-0001/0002/0003 (R2 first, in-house signature check, Cloudflare Queues)

## Context

Owner direction 2026-12-18: *Applications → Payment API → Stripe; Stripe → Hooks Worker (webhook ingress) → verified event → Payment Ledger → Billing and Entitlements.* Clear ownership, without rebuilding systems that already work.

What runs today (read from `origin/main` of each repository and from Stripe, read only, 2026-12-18):

| System | Stripe role today | Mode |
|---|---|---|
| `platform-payment` (this repo) | Checkout, PaymentIntents, subscriptions, refunds, webhook inbox, double-entry ledger, outbox to `commerce.events.v1`. `StripeProvider` accepts only `sk_test_`/`rk_test_`, `livemode` is hard-coded `False`, `verify_event` rejects events whose `livemode` is not `false`, `refuse_live_mode` refuses any `sk_live_`/`rk_live_` value in the environment. `/readyz` is 503 (no sandbox key yet). | sandbox only |
| `platform-webhooks-worker` (hooks-worker, `https://hooks.bookchaowalit.com/stripe`) | Live endpoint `we_1UU0wgKKW2mNhAm655H3D0Za` (`checkout.session.completed`, `payment_intent.succeeded`, `charge.refunded`, `refund.created`, `refund.updated`). Verifies the signature (HMAC-SHA256, 300 s), writes raw bytes to R2 `bronze/stripe/...`, enqueues an ADR-0008 envelope (`id` = Stripe event id) on `hooks-inbound`. `FORWARD_URL` is unset, so the consumer only acks. `stripe-relay` (hourly) turns R2 events into `payment.intent.succeeded` / `payment.refund.succeeded` on Kafka (`workspace_id = stripe-direct`). | live |
| `thai-business-api` | Own live endpoint `we_1UneaQ...` (`checkout.session.completed`, `customer.subscription.*`), own Checkout for monthly plans, plan (entitlement) synced from the subscription fetched from Stripe. | live |
| crm-income (`sales-crm` crm-api) | Own live endpoint `we_1UUJ0g...` (checkout, `invoice.paid`, refunds, disputes, `invoice.payment_failed`, `customer.subscription.deleted`) → owner income ledger rows and billing exceptions. | live |
| `platform-empire` `stripe_reconcile.py` | Reads balance transactions and payouts, writes fees, transfers and reconciliations to crm-income and the finance cells. | live, read |
| `platform-credits` | Top-ups through platform-payment checkout; settles from payment's intent state. | waits for live payment |

Stripe account: TH, THB, charges and payouts enabled, PromptPay active, 3 live webhook endpoints (above).

The problem: money facts are recorded in three places (crm-income ledger, Kafka via stripe-relay, and, once live, platform-payment), each with its own signature check and secret. platform-payment has the strongest model (durable idempotency, balanced ledger, outbox) but is forbidden from live mode, so the payment domain has no owner.

## Decision

1. **platform-payment owns the payment domain long term**: payment intents, checkout, subscriptions and invoices as payment records, refunds, the payment ledger, and the `payment.*` / `billing.*` events on `commerce.events.v1`. Applications call the Payment API; they do not call Stripe to take money.
2. **hooks-worker stays the only public Stripe webhook ingress.** It keeps verifying signatures, archiving raw bytes to R2 and queueing. It does not interpret money. It forwards each verified event to platform-payment.
3. **Billing and entitlements stay with their applications**, fed by platform-payment events or the Payment API (credits balance in platform-credits, API plans in thai-business-api). Owner income reporting (crm-income) and fee/payout reconciliation (`stripe_reconcile`) become consumers of payment events, not owners of Stripe webhooks.
4. **Live mode is unlocked only by an explicit, owner-approved flag** (design below). Until the owner approves this ADR and does the owner steps, live stays OFF and ADR-0003 stays in force.
5. Nothing is rebuilt: hooks-worker's verify/R2/queue, payment's inbox/ledger/outbox, and the existing consumers (event notifier, lake sink, marts) are reused as they are.

## Target flow

```mermaid
flowchart LR
  subgraph Apps[Applications]
    CR[platform-credits]
    TBA[thai-business-api]
    AG[agency / Payment Links]
  end
  CR -->|POST /v1/checkout, /v1/payment-intents| PAY[platform-payment API]
  TBA -->|phase M7: POST /v1/billing/...| PAY
  PAY -->|rk_live_ restricted key| STRIPE[(Stripe)]
  AG -.->|Payment Link, no API call| STRIPE
  STRIPE -->|signed webhook| HW[hooks-worker<br/>verify + R2 + queue]
  HW -->|signed internal POST<br/>Idempotency-Key = evt id| ING[platform-payment<br/>/v1/webhooks/ingress]
  ING -->|GET /v1/events/id<br/>authoritative copy| STRIPE
  ING --> LED[(Payment ledger<br/>inbox + journal + outbox)]
  LED -->|commerce.events.v1<br/>payment.* / billing.*| BUS[(Kafka)]
  BUS --> CR
  BUS --> TBA
  BUS --> CRM[crm-income ledger]
  BUS --> NOTE[event notifier, lake, marts]
  REC[stripe_reconcile] -->|fees, payouts| CRM
```

## How hooks-worker forwards

- **Transport: the existing queue consumer.** Set `FORWARD_URL` = `https://<payment host>/v1/webhooks/ingress` and `FORWARD_TOKEN`. The consumer already retries non-2xx (30 s × attempt, 5 retries) and then moves the message to `hooks-inbound-dlq`, which makes `/healthz` 503.
- **Signed internal call.** The bearer token alone is not enough for a money path. hooks-worker adds `X-Hooks-Timestamp` and `X-Hooks-Signature: v1=HMAC-SHA256(FORWARD_SIGNING_SECRET, timestamp + "." + body)`; platform-payment checks it with a 300 s tolerance and constant-time compare. The body is the existing envelope (event id, type, `livemode`, `created`, R2 key); no customer data.
- **Payment does not trust the envelope for money.** After the internal signature passes, platform-payment fetches the event from Stripe (`GET /v1/events/{id}` with its own key) and normalizes that copy with the existing `stripe_events.normalize` / `verify_event` mapping. A forged or altered forward can at most make payment look up a real event. The fetched event's `livemode` must equal the provider's mode.
- **Idempotency by Stripe event id.** `Idempotency-Key` = envelope `id` = Stripe `evt_...`. payment_pending_webhooks and the webhook inbox already dedupe on `(provider, event_id)`; the fingerprint for this path is SHA-256 of the canonical (sorted-key) JSON of the fetched event, so a redelivery of the same event matches and a different payload under the same id is a 409 conflict.
- **Answers.** 2xx when applied, ignored or a duplicate; 409 for an event that is not bound yet (spooled, queue retries, then `replay` applies it); 4xx for a bad internal signature (no retry value, goes to DLQ and alerts); 503 when Stripe or the database is down (retry).
- **Replay from R2.** A new hooks-worker command (or a small job) re-enqueues `bronze/stripe/YYYY/MM/DD/<evt>.json` for a date range or event list; payment dedupes, so replay is always safe. Stripe keeps events for 30 days; for older events payment fetches the object itself (PaymentIntent, Refund, Checkout Session) instead of the event. The DLQ is drained by the same re-enqueue.
- **Sandbox through the same path.** hooks-worker accepts a second secret `STRIPE_WEBHOOK_SECRET_TEST` for a sandbox endpoint, so the whole chain is proven in test mode before live. platform-payment's direct `/v1/webhooks/provider` stays for local tests only and is not registered in Stripe live.
- **Stripe events to add to the hooks-worker endpoint** (owner action): `checkout.session.async_payment_succeeded`, `checkout.session.async_payment_failed`, `checkout.session.expired`, `payment_intent.payment_failed`, `payment_intent.canceled`, `payment_intent.processing` (PromptPay settles asynchronously). Subscription and invoice events are added in M7.

## What moves from thai-business-api and crm-income, and when

| Path | Decision | When | Why |
|---|---|---|---|
| thai-business-api webhook + Checkout | **Stays for now; moves in M7.** Checkout through the Payment API subscription routes; plan entitlement from `billing.subscription.*` events (still confirmed by fetching the subscription, as today). Its endpoint is then disabled. | After M4–M5 have run clean for 30 days | It has paying customers and correct entitlement logic; payment's subscription path is not yet proven live. Moving it first would risk access for paying users. |
| crm-income webhook | **Stays for now; moves in M6.** crm-income consumes `payment.intent.succeeded`, `payment.refund.succeeded` and new `payment.dispute.*` / `billing.invoice.*` events instead. Endpoint then disabled. | After platform-payment handles disputes and `invoice.paid`/`invoice.payment_failed` (new work) and 30 days of parity | It records disputes and dunning that platform-payment does not model yet; it is the owner's income record, so parity comes first. |
| stripe-relay (R2 → Kafka) | **Retired in M5** for the types payment emits. | When payment's outbox emits live events | Two producers of `payment.intent.succeeded` would double count. |
| `stripe_reconcile` (fees, payouts) | **Stays in platform-empire.** Later it may read payment's ledger instead of crm-income rows. | No date | Fees and payouts are treasury/accounting, not payment taking; it already works and is idempotent. |
| platform-credits | **First live consumer** (no code move; it already uses the Payment API). | M4 | Smallest blast radius: top-ups are capped and frozen on refund (SPEC-005). |

Payment Link sales (agency, LINE bot) have no platform workspace. platform-payment records them in a fixed system workspace `stripe-direct` (as stripe-relay does today), bound by the Checkout Session, so they reach the ledger without an API caller.

## Live-mode unlock design

All of these must hold, checked at `create_app`, in `configured_provider`, in every CLI command and on each `/readyz`:

1. **Explicit flag tied to the owner's approval:** `PAYMENT_LIVE_MODE=enabled` **and** `PAYMENT_LIVE_APPROVAL=<owner decision id>` (for example `D-2026-12-xx`, recorded in the decisions log). Either missing → live refused, exactly as today. Absent flag is the default.
2. **Restricted key only:** live accepts `rk_live_` and only in `PAYMENT_STRIPE_API_KEY`. `sk_live_` is always refused. A live key in any other variable is still refused (the current scan stays). A test key with the flag on is refused (mismatch), so a flag left on cannot silently run sandbox.
3. **`livemode` comes from the key**, not from configuration: `rk_live_` → `True`, `rk_test_`/`sk_test_` → `False`. The hard-coded `self.livemode = False` goes away.
4. **`verify_event` accepts an event only when `event.livemode == provider.livemode`.** Live events are accepted only when the flag is on; sandbox events are never accepted by a live provider.
5. **Restricted key scopes (start minimal):** Checkout Sessions write, PaymentIntents write, Refunds write, Events read, Charges read. Added at M7 only: Customers, Subscriptions write; Prices/Products, Invoices read. No access to Payouts, Balance, Webhook Endpoints, Accounts, Connect or Files.
6. Readiness reports `mode: live|sandbox` (never the key) and the approval id, so a health check proves which mode runs.

Turning live off is unsetting `PAYMENT_LIVE_MODE` and redeploying: the service returns to sandbox-only refusal, credits answers `503 payments_unavailable`, and events keep landing in R2 for replay.

## Migration steps

| Step | Work | Gate to pass | Rollback |
|---|---|---|---|
| M0 | Owner reviews and accepts this ADR (status → Accepted; ADR-0003 marked superseded) | Owner's written yes | Leave as Proposed |
| M1 | Code, sandbox only: ingress route with internal signature + fetch-by-id; live unlock code (flag default off); hooks-worker signed forward, test secret, R2 re-enqueue command. PRs in both repos. | CI green, Codex review clean, tests below pass; live still refused with no flag | Revert the PRs |
| M2 | Sandbox end to end: owner creates a sandbox endpoint to hooks-worker and a sandbox `rk_test_` key; set forward settings | Test card and test PromptPay payment + refund flow Stripe → hooks-worker → payment → ledger balanced → outbox; duplicate and replay give one journal | Unset `FORWARD_URL`/`FORWARD_TOKEN` (worker back to archive-only; events stay in R2) |
| M3 | Live shadow: owner creates `rk_live_`, sets flag with `PAYMENT_LIVE_SHADOW=1` (record and post to ledger, no outbox publish, no API checkout) | 7 days: every live payment and refund in R2 matches payment's ledger, stripe-relay and crm-income (amount, currency, count) | Unset the flag; drop shadow rows (marked `shadow`) |
| M4 | Live on for platform-credits only: small live card payment and PromptPay payment (owner pays, e.g. 20 THB each) and full refund of each | Both settle, refunds post, ledger balances to zero per refund, credits grants then freezes on refund, Stripe dashboard matches | Flag off; refund by hand in the Stripe dashboard if needed |
| M5 | Payment outbox becomes the producer of `payment.intent.succeeded`/`payment.refund.succeeded`; stripe-relay stops for those types in the same change (envelope ids kept as `payment.intent.succeeded:<pi_...>` for `stripe-direct` so marts dedupe) | 14 days: Telegram and marts show no double or missing sale against Stripe | Re-enable stripe-relay; pause payment's relay job |
| M6 | crm-income consumes payment events; disputes and invoice events added to payment; owner disables endpoint `we_1UUJ0g...` | 30 days parity of crm-income rows vs. its own webhook (run both, compare) | Owner re-enables the endpoint; consumer off |
| M7 | thai-business-api checkout through Payment API; entitlements from billing events; owner disables endpoint `we_1UneaQ...` | 30 days: every subscription's plan matches Stripe; no paying key downgraded | Owner re-enables the endpoint; TBA env back to its own Checkout |

## Tests required

- **Internal signature:** valid, wrong secret, expired timestamp (>300 s), replayed timestamp, missing header, body changed after signing → only the first passes. Same set for hooks-worker's Stripe signature (exists).
- **Live gate:** no flag + `rk_live_` → refused; flag without approval id → refused; flag + `sk_live_` → refused; flag + test key → refused; live key in another variable → refused; live provider + sandbox event → 400; sandbox provider + live event → 400.
- **Idempotency:** same event forwarded twice, same event via direct webhook and forward, replay from R2 after apply, different payload under the same id → one inbox row, one journal, one outbox event, and a 409 for the conflict.
- **Fetch-by-id:** forwarded envelope with altered amount → payment uses Stripe's copy; unknown event id → 4xx, no ledger row; Stripe timeout → 503 and retry.
- **Ledger balance:** after every test, debits equal credits per journal and per currency; refund journal reverses only its amount; partial refund then full refund.
- **Refunds:** card refund succeeds; PromptPay refund pending then succeeded, and pending then failed (no journal on failure).
- **Order:** refund event before payment event, `async_payment_succeeded` before `completed`, unbound event spooled then replayed.
- **Live smoke (M4, owner-approved spend):** one small live card payment, one live PromptPay payment, a refund of each; evidence = Stripe ids, ledger journals, outbox ids, no keys.

## Risks

| Risk | Mitigation |
|---|---|
| Double counting during the overlap (stripe-relay, crm-income and payment all record a sale) | Shadow mode first; one cut point per event type (M5); stable envelope ids; marts dedupe by id |
| A live key leaks or is over-scoped | Restricted key, minimal scopes, Infisical only, never printed; `sk_live_` always refused; rotate on any doubt |
| Forward path down → payments not settled | Events stay in R2 and the queue; DLQ alerts via `/healthz`; replay is idempotent; credits settles ≤ 15 min after payment arrives |
| Stripe event retention (30 days) limits fetch-by-id replay | Fall back to fetching the object; R2 keeps raw bytes |
| hooks-worker compromise forges forwards | Payment fetches the authoritative event from Stripe; forged ids cannot create money |
| Live PromptPay behaves differently from sandbox (async, refunds pending) | Explicit async and pending-refund tests; live smoke covers PromptPay |
| Moving TBA or crm-income breaks paying customers or the income record | They move last, after 30 days of parity, each with its endpoint kept until the gate passes |
| Flag left on with a wrong key | Key/flag mismatch refuses startup; readiness shows the mode |

## What the owner must approve and do

Approve:
1. This ADR (replaces D8 for platform-payment; status → Accepted).
2. The live smoke spend in M4 (two small live payments, refunded).
3. Each endpoint switch-off in M6 and M7.

Do (Claude prepares each step; the owner performs it, because they are keys or Stripe settings):
1. Create a sandbox restricted key (`rk_test_`) and a sandbox webhook endpoint to `https://hooks.bookchaowalit.com/stripe` (M2).
2. Create the live restricted key `rk_live_` with the scopes above (M3).
3. Add the listed events to live endpoint `we_1UU0wgKKW2mNhAm655H3D0Za` (M2/M3).
4. Store in Infisical: `/platform-payment` `PAYMENT_STRIPE_API_KEY` (test, later live), `PAYMENT_LIVE_APPROVAL`; `/stripe` `STRIPE_WEBHOOK_SECRET_TEST`; a new shared `FORWARD_TOKEN` and `FORWARD_SIGNING_SECRET` for hooks-worker and platform-payment (these two can be generated with `secret ensure`).
5. Give the go-ahead for each deploy that sets `FORWARD_URL` and `PAYMENT_LIVE_MODE`.

## Consequences

- One owner for money facts; applications and reports read one event stream.
- hooks-worker remains the single public surface for Stripe; app webhooks are retired one by one.
- Live mode becomes possible but stays a deliberate, recorded, reversible switch.
- New work in payment: ingress route, live gate, disputes and invoice events (M6), system workspace for Payment Links.
