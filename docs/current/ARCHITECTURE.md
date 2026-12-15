# Architecture

## Scope

Ravuna is a single Python 3.12 application with a MAX polling transport, SQLite,
private filesystem storage, replaceable image-provider adapters and Robokassa
payments. The static website is deployed independently behind nginx.

## Request flow

```text
MAX update
  -> transport normalization
  -> access/observe guard
  -> dialog state machine
  -> source validation and private storage
  -> exact Unicode prompt for OpenAI and Gemini in direct mode
  -> configured provider router
  -> OpenAI or Google Gemini image edit
  -> original persistence
  -> watermarked preview
  -> GalleryItem/GalleryVersion lineage
  -> MAX delivery and debit commit
```

The application acknowledges no successful edit until provider output, storage,
gallery persistence and delivery reach their required states. Technical or
delivery failures must not consume the user’s edit allowance.

## Avito first-response bridge

The optional Avito MVP is a separate `ravuna-avito-responder.service`, release
root, environment and SQLite database. Its loopback webhook persists a bounded
event and returns immediately. A worker waits exactly eight seconds after the
latest inbound message in the chat, verifies the message and listing through
authenticated Avito API reads, then may send one first text response. New
inbound messages reset the durable deadline. The bridge never downloads Avito
images, calls Ravuna image processing, or reads/writes the main customer,
commerce, payment or gallery data.

The feature is fail-closed behind a single `AVITO_RESPONDER_MODE` setting and an
explicit `AVITO_ALLOWED_ITEM_IDS` allowlist. `off` records callbacks as ignored,
`observe` runs verification, debounce, context loading and draft generation but
cannot send, and only explicit `live` permits delivery. Per-chat claims, unique webhook and
message identifiers, seller-direction filtering and a durable closed/sent state
prevent concurrent replies, replay and webhook loops.

The durable job states are `pending -> processing -> observed` without delivery,
or `pending -> processing -> sending -> sent` in live mode, with terminal
skipped/failed/uncertain states. Processing and sending carry a bounded
lease. A newer inbound event increments the chat revision and debounce deadline
without clearing an active lease. Expired processing is reclaimed atomically;
expired sending is reconciled against authenticated Avito history before the
single controlled retry is permitted. Ambiguous outcomes close as `uncertain`
and are never resent blindly.

## Module boundaries

- `android_api.py` (local implementation, not a deployment record) serves
  `/api/android/v1/` on loopback behind the TLS proxy. Android has a separate
  account namespace, not MAX IDs. The existing private gallery, consent version,
  photo grant ledger, signed ResultURL and video budget are shared. Each worker
  claims and recovers only its own channel. Android acknowledges MP4 after saving.
  The only service entrypoint is `android_closed.py` with one hashed invitation,
  isolated test data in `data/android-closed`, local AI fixtures and a signed
  sandbox callback simulator. No real merchant or gateway credentials are loaded.
  The two Android nginx snippets belong in the http and ravuna.ru TLS contexts.
  The operator can verify the optional one-use pairing proof with
  `scripts/confirm_android_link.py`. It reads MAX feedback read-only and records
  only the association in the test store; no grants, history or media are copied.

- `config.py`: immutable environment-derived settings.
- `database.py`: schema, migrations and transaction helpers.
- `storage.py`: scoped private paths, validation and safe deletion.
- `max_transport.py`: Bot API HTTP and polling only.
- `max_application.py`: product states, messages and callbacks.
- `direct_prompt.py`: preserves the exact Unicode text received from the product
  flow, including whitespace, for OpenAI and Gemini. It performs no
  translation, artistic expansion or LLM analysis.
  There are no preservation guards or compatibility guard settings
  (`direct-unicode-v5`).
- `edit_intent.py` and `prompt_builder.py`: preserved legacy prompt layer, selected
  only when direct prompting is disabled.
- `provider_router.py`: fail-fast selection of `openai`, `gemini` or
  `nanobanana`; `nanobanana` is a Gemini API routing alias, not a separate API.
- `image_provider.py`, `gemini_image_provider.py` and `openai_client.py`:
  provider-specific external image execution.
  OpenAI Image Edit accepts one or two ordered, unmodified source files with the
  same quality/output settings and first-source size selection. Its context wrapper
  delegates multi-source edits to Image Edit, even when optional Responses memory
  is enabled; single-source corrections retain the existing context/fallback path.
- `demo_service.py`: attempt lifecycle, watermark and delivery handoff.
- `gallery.py`: work/version lineage and user operations.
- `feedback.py`: photo-optional private service messages with exact Unicode text,
  owned optional gallery context and hashed event-key idempotency.
- `commerce.py`: credit and entitlement ledgers.
- `payments.py`, `robokassa.py`, `payment_webhook.py`: payment boundary.
- `operations.py`: read-only operational aggregation.
- `admin_journal.py`: separate loopback-only read-only journal over the existing
  SQLite database and private media paths. It neither initializes the database
  nor copies customer media.

## Core data model

- One GalleryItem represents one logical source/work.
- GalleryVersion is immutable and points to its parent/source lineage.
- GenerationAttempt records provider and delivery lifecycle separately.
- Credit ledger records edits; entitlement ledger records original rights.
- PaymentIntent and PaymentOrder separate UX intent from provider confirmation.
- Receipt and callback events form an auditable, idempotent payment trail.
- `service_feedback` is independent of version ratings and the legacy
  `user_feedback`/`version_feedback` tables. Schema 15 adds it without rewriting
  those tables. Each message stores only its internal user, exact text (up to
  4000 characters), UTC time, technical source screen, optional owned work/version
  references and a SHA-256 event key. Empty or overlong messages are rejected,
  never trimmed or truncated. No photo, prompt, provider data or private path is
  copied into feedback. Gallery retention clears context references with
  `ON DELETE SET NULL` while preserving the message. Same-user/exact-text replay
  returns the existing message; conflicting key reuse is rejected.

## Concurrency and durability

- SQLite transactions enforce ledger and callback idempotency.
- User-level and global generation limits prevent duplicate concurrent work.
- Files are written privately before their database references become usable.
- One systemd service is the only polling runtime.
- Migrations are forward-only and validated during deployment.

## External boundaries

- MAX: transport, media download and user delivery.
- Google Gemini or OpenAI: photo plus direct edit prompt; no payment or account
  data. The repository default is Gemini Nano Banana Pro with model id
  `gemini-3-pro-image`; OpenAI remains selectable without automatic fallback.
- Robokassa: order/amount/receipt/signature; no photo or prompt.
- GitHub Actions: source deployment and encrypted backup artifacts.
- nginx: static site and ResultURL reverse proxy only.
- Admin journal: a separate localhost HTTP process reachable only through an SSH
  tunnel; it has no nginx route and no mutation API.

## Invariants

- Preview is watermarked; original is private.
- Corrections use the selected parent version.
- ResultURL is authoritative for payment state.
- Browser redirects never grant product rights.
- Duplicate callbacks cannot duplicate ledger entries or receipts.
- Failures do not debit edit allowance.
- Production state is preserved across ordinary deploys.
- Fresh installs are fail-closed.
- OpenAI and Gemini/Nano Banana receive the exact original Unicode direct prompt; Ravuna does not
  add identity, face, pose, composition or other hidden preservation text.

See [UX](UX.md), [Payments](PAYMENTS.md), [Production](PRODUCTION.md) and
[Security](SECURITY.md).

## Active RU topology

The Ravuna core (MAX polling, SQLite, private media, gallery and active payment
intake) runs on VDSina and uses an independent Russian recovery store. Hetzner
provides a private mTLS AI gateway and the legacy public payment forwarding edge;
it is not a fallback writer. The MAX webhook remains an alternative transport
that shares the polling instance lock; its presence in code does not mean it is
the active transport. See [Production](PRODUCTION.md) for the observed route
and [the historical cutover runbook](RU_MIGRATION.md) for migration context.
