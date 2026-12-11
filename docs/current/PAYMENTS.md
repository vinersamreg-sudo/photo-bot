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
The buyer must be an adult. Where a child is depicted, the system requires the
legal representative's consent and a separately verified basis for their authority.
Synthetic inputs are used for automated tests, not as a product restriction.
The closed production pilot is disabled by default and has no deployment GO.
Its 199 ₽ invoice uses the shared invoice allocator, a separate video_jobs
table and signed ResultURL; it never grants or consumes photo credits.
The provider switch and budget default to off/zero. No production deployment
or Google approval is implied. Interrupted generation/delivery is held for
review; `python -m app.video_operator` can re-export an already received local
MP4 without calling Gemini again, or
record a refund already confirmed by the payment provider locally, without
sending any refund request.
The result has no Ravuna overlay; the exporter does not attempt to remove SynthID.
Video can reuse only unlocked gallery originals, without consuming another right.
The versioned profile selects duration, the receipt item, the expense reserve
and export limits; all new orders cost 199 ₽, including both Ozon formats and
Wildberries. Checkout, receipt and signed callback use the stored invoice
amount. Legacy 149 ₽ sandbox invoices are not reopened or renewed; valid late
callbacks are reconciled at their original amount without changing paid records.
Default and Wildberries orders
are 6 seconds at 720×1280 (9:16); Wildberries exports at 25 fps and at most
50 MB. Ozon video covers use 8 seconds, no padding, and at most 20 MB.
New MAX Ozon orders automatically use 900×1200 (3:4). Existing square
(1080×1080) orders keep their stored profile.
Gemini receives 720p vertical input parameters for all profiles; Ozon output
is cropped and scaled locally. The source shot should keep the product centered
and be intelligible without audio. New orders send one brief including
optional audio preferences; Gemini chooses the sound when not specified.
Existing orders keep their stored audio mode.
`ffmpeg` and `ffprobe` on PATH are required for new checkouts; sounding results
need audible AAC, and silent results have no audio track. At Standard Omni 1.2
pricing, video output costs about $0.417 for 6s or $0.556 for 8s, before
input/thinking. There is no separate published price for its embedded audio.
The worker reserves $0.60 / $0.80 respectively, so an Ozon checkout
needs a daily budget of at least $0.80.
Video checkout reserves capacity atomically before issuing a 30-minute link.
Paid queue holds and unexpired checkout holds carry across UTC midnight;
the daily spending limit also applies at generation time. Sandbox permits a
renewal; the live pilot never renews or issues a second invoice. A late signed
ResultURL remains authoritative even after stopping the pilot. Sandbox double
payments on renewed invoices are recorded without a second video entitlement.
Unpaid source media and instructions are removed after the link expires plus
24 hours, while the callback mapping remains. If the source is no longer
available when a confirmed payment arrives, the order is held for support.
The read-only private admin route `/video` lists order states, confirmed gross
and refunds, metered expenses, operations without measured costs, and alerts.
Problem notifications are sent only to the configured MAX owner;
uncertain notification delivery remains visible in admin rather than being
blindly re-sent. The video flow and delivery are restricted to the bot dialog.
The bot reads the separately staged, rights-cleared demo MP4s from
`data/video-demo`; Wildberries and the two Ozon formats use separate files.
No demo assets are deployed by this draft. The future owner-only live check is
one 199 ₽ purchase after a separate release GO; no live payment is authorized here.

Real-photo processing is off without an operator-reviewed private
`data/video-transfer-policy.json` and matching `RAVUNA_VIDEO_REAL_PHOTO_POLICY_SHA256`.
The policy supplies `revision`, `offer_revision`, `offer_notice`, `recipient`,
`countries`, `withdrawal_contact` and
`subjects` (`self_adult`, `other_adults`, `guardian`). Production additionally
requires `live_pilot_approved: true` and a private `approval_reference` to the
verified release record. Never use fixture policy text in production.
For new real-photo orders, `reviewed_sources` maps the SHA-256 of the
normalized private JPEG to its approved subject category, including
`self_adult` when applicable. Obtain and preserve the underlying evidence
separately. Do not infer the subject category or the buyer's age from upload.
Derive the digest from the exact reviewed upload (or exact unlocked original)
with `python -m app.video_operator source-digest <private-file>` on the same
runtime. This reads locally and creates no copy or API request.
Keep the reviewed policy text privately by version and hash, outside Git.

Production uses one consent for photo and video, accepted apart from the
offer and reused for any scope in the accepted revision. Stage the reviewed
private `data/pd-consent-policy.json` with `revision`, `document_sha256` (the
SHA-256 of the approved immutable consent HTML) and `scopes`. Each scope maps
to `{"name":"<verified recipient>","countries":["<ISO country>"]}`. Include the
configured photo scope and `gemini_video` for the live pilot; `nanobanana`
uses the `gemini_photo` scope. Serve and verify the versioned document at
`/legal/personal-data-<revision>.html` before setting
`RAVUNA_PDN_POLICY_SHA256` to the file hash. Keep the consent manifest unchanged
unless the operative consent changes; archive the approved HTML and manifest
by their hashes. No legacy acceptance is promoted to the new revision. Without
the pin, the live video pilot is off; existing consent/withdrawal history is
never treated as approval for a different version. Keep
`RAVUNA_PDN_PHOTO_ROLLOUT=false` for the owner-only pilot so clients remain on
their existing photo flow. Switch it on for the unified public photo rollout
only once the approved public package is served.

Preflight: verify that the published hashes match the manifest, that only the
named owner sees video, and that photo orders still use the existing merchant
and AI path. Keep the existing Gemini gateway approval, test-free live
checkout, one-slot, and worker controls. Confirm the provider's age conditions
for the audience (18+ requester, distinct from the age of a person in a photo).
The regulator filings and provider paperwork are tracked separately; they are
not runtime flags and do not replace the operator's release decision for
actual transfer. Stop new video sales and submissions using the existing
video flags; keep signed late-payment reconciliation. Do not remove the
consent ledger or revert prior acceptances as part of rollback.

The pilot still verifies age, rights and reviewed sources, the separately
approved egress policy and existing provider controls. The offer revision
must match the published revision and is acknowledged separately from the
privacy consent on the same MAX screen. Confirmed payment places a particular
order. Real orders bind their rights and acceptance record to the source.
Consent is checked before payment, job claim and Gemini egress. Revocation in
«О сервисе» blocks new processing for photo and video on that basis; later
reacceptance does not restart an old blocked video order. A signed late
payment is still recorded and held for reconciliation. No real images are
used by tests. A policy pin is a release
control, not evidence that the underlying provider or legal conditions are met.

Production uses the existing Robokassa merchant and public MAX bot without
changing either mode or the photo owner/allowlist. The only pilot actor is
`RAVUNA_VIDEO_PRODUCTION_OWNER_USER_ID`, which must be an existing MAX owner.
The approved project key stays on the private mTLS Gemini Video gateway;
production cannot fall back to a direct Google call. A unique durable slot limits the
pilot to one invoice and at most one generation attempt across restarts. It is
not reset after expiry, withdrawal, refund or an ambiguous provider response.
The payment URL is a private bearer link; do not share it. A payment alone
cannot change the job owner, source or delivery chat.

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

SuccessURL/FailURL browser handlers only read order state, append bounded journey
diagnostics and show server state. Close the in-app window to resume the
existing chat. The optional HTTPS link is a plain bot link, not a forced
redirect. Only explicit recovery carries a start payload (MAX may ask to start).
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
