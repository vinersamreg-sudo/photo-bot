# Payments

## Products

- **49 ₽** one-time package: two edits and one original. Its public/fiscal
  name remains **Пакет доступа Ravuna** and its identifiers are unchanged.
- **1990 ₽** one-time package: 100 edits and 50 originals. Its fiscal item is
  **Пакет Ravuna: 100 обработок и 50 оригиналов**.
- **490 ₽** one-time package: 22 edits and 11 originals, code
  `continuation_pack_22_plus_11`, exact amount **49000 kopecks**. Fiscal item:
  **Пакет Ravuna: 22 обработки и 11 оригиналов**. Prepared; no production GO implied.
- No package is a subscription or creates recurring charges.
- Every PaymentOrder persists the exact package code, amount and grant
  quantities; reuse and expired-checkout recovery preserve all four values.

## Provider configuration

Ravuna Video is for real photos, including family photos and photos of children.
The buyer must have the necessary rights and legal grounds for the uploaded
material, including any required authority or consent for other people. The
customer's own consent is not evidence that they represent anyone else.
Synthetic inputs are used for tests only. Standard orders do not need a
pre-registered file digest or a subject questionnaire.

Video is sold for 199 ₽ as a separate order, with up to 24 hours for execution
and a full refund when it cannot be fulfilled. It never writes to the photo
credit or original ledgers. The profile fixes duration, receipt, export and
spend reserve. Default/Wildberries uses 6s at 720×1280 (9:16); Ozon uses 8s at
900×1200 (3:4), at most 20 MB. Existing square orders retain their profile.
The combined brief includes optional audio. Export uses FFmpeg/ffprobe and
validates MP4 before delivery; it does not strip SynthID or add Ravuna marks.

The sole sales audience control is `RAVUNA_VIDEO_ALLOWED_USER_IDS` or
`RAVUNA_VIDEO_PUBLIC_ACCESS`. The two default closed. Sales, provider egress
and audience are separate: stopping sales or removing a buyer does not
discard late signed ResultURL, paid jobs, or results for that buyer.
`RAVUNA_VIDEO_PROVIDER_ENABLED` is the hard stop for new provider submissions.
Production only sends through the approved private mTLS Gemini gateway.
The infrastructure photo and payment routes are unchanged.

Use one private `data/pd-consent-policy.json` with `revision`,
`document_sha256` for the final immutable consent HTML, and `scopes`.
Each scope has a verified `name` and `geography`: either `"countries"` with
a nonempty `countries` list of two-letter codes, or `"global"` without a
`countries` field. Legacy country lists without `geography` remain readable.
Use `"global"` for both `openai_photo` and `gemini_video` in the current
Ravuna manifest; do not encode examples as a fixed list or use placeholder codes.
Validate the manifest offline with `parse_consent_manifest`. Set the existing
`RAVUNA_PDN_POLICY_SHA256` only after publishing the approved offer 1.5, privacy
policy and versioned consent (`/legal/personal-data-<revision>.html`) and fulfilling
the applicable transfer requirements. A valid schema, a global declaration,
and provider letters do not establish compliance by themselves. There is no
second runtime pin. Keep `RAVUNA_PDN_PHOTO_ROLLOUT=false` for limited video access.
The server stores the customer's existing consent event and offer version,
rechecks before payment and egress, and blocks further processing after
withdrawal. Later reacceptance does not revive a previously bound order.
Use exact input SHA-256 only to detect changes after checkout.

Checkout records a spend reserve of $0.60/$0.80 for 6s/8s before exposing its
30-minute link. `RAVUNA_VIDEO_DAILY_BUDGET_CENTS=unlimited` disables the local
daily check at checkout and submission, not per-order reserves or metering.
Positive values cap spend in USD cents; unset or zero still blocks capacity.
The provider switch and the Google billing account and quota limits remain
independent. Verify available funds and spend notifications in Google Billing;
model metadata does not verify the balance. Explicit upstream 402 (billing)
and 429 (rate limit/quota) remain distinct failure codes for operator alerts
and full-refund review of unfulfilled paid orders, with no paid retry.
Expired links may be renewed without losing the callback mapping. Cancellation
closes an unpaid order; a signed late payment against it is recorded for
refund review without generating. A renewed and original invoice can both
return signed notices; record both payments for reconciliation, but queue
only the first. Duplicate callbacks are idempotent. Do not retry an uncertain
Gemini or MAX submission; recover an existing local MP4 or reconcile the
order individually. Unknown spend counts at least the reserved value on
the UTC submission day and does not freeze unrelated orders indefinitely.
Only a confirmed upstream HTTP 400 `content_blocked` releases the Gemini
spend hold as unbilled. Keep the paid order for review and full refund if
unfulfilled. Do not retry or change the buyer's payment from a rejection.
Unstarted paid orders over 24 hours go to review, never a new charge.

`python -m app.video_operator` checks a video order, re-exports a confirmed
local MP4 without calling Gemini, or records a provider-confirmed manual
refund without submitting money movement. The private admin `/video` reports
live orders, costs, refunds, and delivery or refund alerts. Results go to
the original MAX buyer, not the operator. Sandbox never participates in
live checkout, delivery or recovery media. Unpaid originals are removed
after expiry plus 24 hours; paid results retain the configured 180-day
period after delivery and unresolved obligations stay in the review queue.

- Provider: Robokassa.
- Production mode uses SHA-256.
- Receipt item is package-specific, quantity 1, tax `none`, with exact sum
  49.00, 490.00 or 1990.00, respectively (4900 / 49000 / 199000 kopecks).
- Existing fiscal fields and self-employed receipt configuration must not be
  changed without a separate fiscal review.
- Static SuccessURL and FailURL remain configured in the Robokassa cabinet.
- Each payment also sends signed dynamic `SuccessUrl2`/`FailUrl2` GET URLs that
  point to Ravuna's opaque-token browser return endpoints.

## Authoritative flow

1. Ravuna shows one payment offer for an explicit completed version, durable
   pending edit request or account top-up. Rendering the offer creates/reuses
   target-scoped PaymentIntent and PaymentOrder records.
2. The package-specific pay button contains only Ravuna's short opaque URL
   `https://ravuna.ru/p/<opaque-token>`; no long provider URL or intermediate
   “link ready” screen is shown.
   The single-screen tariff menu prepares one reusable unpaid order per
   available tariff for the same target. All successful preparations render
   as links on the first menu. A prepared order alone is not a checkout open
   or a payment attempt; use `payment_link_opened` to count opened checkouts.
3. The short endpoint resolves only an active owned order and returns an
   auto-submitted POST form to Robokassa. Provider parameters are hidden form
   fields, so the browser address bar does not contain the long signed query.
   An order is active/reusable only while its status is `pending` and
   `expires_at` is strictly in the future. The current checkout TTL remains 30
   minutes.
4. Robokassa POSTs ResultURL.
5. Ravuna verifies Password #2 signature, invoice, order state, package code,
   exact package amount and persisted grant quantities.
6. One transaction marks the order paid and grants exactly +2/+1, +22/+11 or +100/+50.
7. Exactly one sale receipt/audit record is associated with the payment.
8. The first accepted ResultURL drives MAX independently of browser return.
   In single-screen mode only the same checkout (token digest in UI context)
   may be replaced. A busy, different or pre-upgrade screen is preserved;
   an independent balance notice offers explicit target recovery when needed.

An already-created pending MAX checkout exposes “Проверить оплату”; the ordinary
purchase/zero-balance screen does not. It is a read-only lookup of the owned
PaymentOrder and current ledgers: paid shows current balances, pending
explains that provider confirmation has not arrived, and an expired checkout
offers the existing owner-verified refresh action. This check never calls grant
or delivery logic; a separate explicit resume action can reopen the owned
target if MAX delivery was missed. ResultURL remains the only confirmation.

For photo orders the SuccessURL/FailURL browser handlers read order state,
append bounded journey diagnostics and show server state. Close the in-app
window to resume the existing chat. The optional HTTPS link is a plain bot link, not a forced
redirect. Only explicit recovery carries a start payload (MAX may ask to start).
For video, the existing browser return endpoint sends a 303 directly to the
official HTTPS MAX link with only a `videoorder_` start payload. It renders
no status page when the MAX link is configured and never forwards Robokassa
query parameters or a Referer. MAX returns the status privately to the buyer
without another payment link, even before ResultURL. If iOS does not open MAX,
close the in-app payment window or switch back to MAX. ResultURL drives the
existing chat independently of the browser.
Static cabinet fallback pages cannot infer payment status. Browser hits are
not evidence of chat delivery; absence of a hit is not evidence of failure.
They never confirm a payment, change order state, grant credits or consume an
entitlement. Confirmed `original_download` resumes the exact version and
delivers its original; confirmed `processing_request` restores the exact saved
prompt and one or two sources. Missing context fails closed without substituting
the latest work. A cancelled payment retains the pending context.

An expired `/p/<opaque-token>` request never creates a PaymentOrder from the
anonymous browser. It marks a still-pending order expired idempotently and shows
a bounded return link to MAX. MAX verifies the current platform user against the
original order owner before creating or reusing one fresh order with the same
package, purpose and exact version/pending-request/account context. A wrong user fails
closed. The old order remains expired, and only ResultURL can grant the package.

## Signature contracts

Outgoing payment signature uses the established canonical fields:

```text
MerchantLogin:OutSum:InvId:Receipt:SuccessUrl2:SuccessUrl2Method:FailUrl2:FailUrl2Method:Password1:Shp_order=...
```

`Receipt` is signed as the provider's once-encoded JSON value. ReturnURL
modifiers are signed as the exact raw URL values placed in the POST fields;
HTML form encoding is applied only by the transport afterwards. The signed
values and the POST fields must be built by the same request builder.

ResultURL verification uses the Robokassa callback contract and Password #2.
Refund operations, when separately enabled, use their dedicated credential and
contract. Never print canonical strings containing real passwords.

## Idempotency

- Duplicate button taps should reuse an applicable pending purchase.
- Every reuse path applies the same reusable-order predicate: `pending` status
  and `expires_at > now`. Status alone is insufficient.
- Pending purchases are target-scoped; an absent target must fail closed and
  must never fall back to the latest completed work.
- Duplicate/concurrent ResultURL callbacks return the expected acknowledgement
  without a second grant, entitlement, receipt or ledger mutation.
- PaymentIntent, provider order, grant and receipt have independent idempotency
  keys/constraints.
- Browser redirects cannot race the server callback into a grant.
- Restart does not lose paid state or entitlement.
- A valid signed ResultURL may arrive after the local checkout TTL; it remains
  authoritative and idempotent so received money cannot be left without the
  purchased package.

## Failure behavior

- Invalid signature/amount/invoice: reject and log a privacy-safe event.
- Webhook disabled: POST returns 503; GET remains 405.
- Payment pending: explain that confirmation may be delayed.
- Expired checkout: explain that the link is stale and return the owner to MAX
  to refresh it; never create a new order from an anonymous GET.
- Paid but original delivery failed: preserve entitlement and allow retry.
- Refund execution stays disabled unless explicitly approved.

### Payment journey diagnostics and recovery

Journey events use the existing private `payment_audit` table, with
`actor_type=journey`, UTC `created_at`, the existing order foreign key and a
bounded JSON `reason` (`telemetry_version=1`). No schema migration is required.
Events are `checkout_created`, `payment_link_opened`, `payment_link_reopened`,
`success_url_return`, `fail_url_return`, `max_payfail_return`,
`payment_status_checked`, and `checkout_created_after_failure`. The latter links
only an unpaid previous order for the same owner, product and exact target.
Existing accepted `payment_events/result_url`, webhook validation and package
grant records remain the authoritative payment evidence.

MAX event keys are hashed; replay does not duplicate the observation. Browser
returns are first-only per route/invoice because SuccessURL auto-refreshes while
waiting for confirmation. Link hits are counted separately from distinct
invoices: they may include browser previews and do not prove a provider attempt
or a visit to the bank. Journey writes are best effort and never confirm,
cancel, expire, grant or consume a purchase themselves. A diagnostic-write
failure must not block the existing checkout/return flow.

An active failed checkout in MAX offers “💳 Попробовать оплатить ещё раз” using
the same short URL/invoice, “✅ Проверить оплату”, then Back. Expired checkout
uses the existing owner-verified refresh flow, preserving product and target.
A late FailURL after a valid ResultURL resumes the confirmed exact context,
not a new purchase. Normal pending-status lookup still changes no payment or
ledger state; only its bounded click audit is added.

Do not store arbitrary `PaymentMethod`, PAN, bank details, email, request query,
signature or URLs. The current classic signature does not authenticate the
optional PaymentMethod field. Official verified method metadata requires a
separately supported source (for example verified ResultUrl2); this change does
not enable a new provider callback or alter merchant settings. Until then the
report labels PaymentMethod `NOT MEASURABLE`.

`scripts/ravuna payment-report --days 7 [--db SNAPSHOT] [--at ISO8601]
[--format human|json]` is invoice-cohort reporting: orders created in the rolling
Samara `[from,to)` window, outcomes known before cutoff. It deduplicates accepted
callbacks/grants, excludes proven configured MAX owners fail-closed, shows
recovery on the same or a new invoice, and counts no browser return as payment.
Stages are optional observations, not a mandatory linear conversion funnel.
Historical missing link/return observations cannot establish abandonment;
telemetry coverage is reported explicitly. It never calls Robokassa and opens
SQLite with `mode=ro`, `query_only=ON` in one consistent read transaction.

Aggregate reconciliation exposes `expired_checkout_events` and
`refreshed_checkout_events`; these metrics contain no user identifiers.

## Production flags

### Optional checkout method restriction

`ROBOKASSA_PAYMENT_METHODS=` (default) preserves the existing unrestricted form.
The proposed opt-in configuration is `SBP,SberPay,TinkoffPay,BankCard`; each configured
alias becomes a separate repeated `PaymentMethods` POST field, not a combined
comma-separated provider value. The same setting applies to 49 ₽, 490 ₽ and
1990 ₽ orders, including reopening a reusable invoice. Configured order is
preserved in transport; Robokassa may arrange the visible methods differently.
This follows the official [payment interface](https://docs.robokassa.ru/ru/pay-interface)
contract (`PaymentMethods` uses aliases from GetCurrencies).

Only the reviewed case-sensitive aliases `BankCard`, `SBP`, `SberPay`, `TinkoffPay` are accepted.
Check merchant GetCurrencies limits before activation. PaymentMethods wins
over IncCurrLabel; do not mix DirectPayment with this multi-method flow.
FX display, promotions and certificate notices remain provider-controlled.
Unknown aliases, duplicates and empty elements within a nonempty list fail
startup with a fixed safe error. This avoids silently ignoring an operator's
restriction or sending an invalid form. Whitespace around aliases is ignored.
An entirely blank setting deliberately means no restriction.

`PaymentMethods` is not included in the classic signature; the existing signed
fields, Receipt, return URLs and ResultURL-only grant contract are unchanged.
Merchant GetCurrencies availability is not proof of checkout rendering or bank
deep-link behavior. Restriction does not itself fix bank app redirects, and no
conversion improvement or visual ordering is guaranteed without controlled
post-review verification. No merchant settings are changed by this feature.

Restriction rollback is one configuration change: `ROBOKASSA_PAYMENT_METHODS=`
and the normal approved runtime configuration reload/restart procedure. It
does not revert orders or grants. Ordinary deploy still preserves `.env` and
does not activate this opt-in setting automatically.

The current commercial baseline is documented only in
[PRODUCTION.md](PRODUCTION.md). `.env.example` remains fail-closed.

## Verification

```powershell
python scripts/test_fast.py payments
python -m unittest -q tests.test_payments
python -m unittest -q tests.test_commerce
```

Real/sandbox payment E2E is T4: explicit authority, exactly bounded payment count,
pre-snapshot and exact restoration are mandatory.
