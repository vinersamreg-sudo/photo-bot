# Ravuna repository context

Read [AGENTS.md](AGENTS.md) first. This file is a compact technical map, not a
history journal. Current operational details live in `docs/current/`; superseded
reports live in `docs/archive/`.

## System

Ravuna is a MAX-based AI photo editor. A user sends a photo and instruction,
receives a watermarked preview and can correct or repeat the work. The one-time
packages provide edits and unwatermarked originals: 49 ₽ (2 and 1), 490 ₽
(22 and 11) and 1990 ₽ (100 and 50). See [Production](docs/current/PRODUCTION.md)
for the latest verified package availability.

```text
MAX user
  -> MAX Bot API polling
  -> app/max_application.py
  -> SQLite + private filesystem storage
  -> configured image-provider router (see Production for the active route)
  -> original + server-side watermarked preview
  -> MAX delivery

Robokassa
  -> POST ResultURL
  -> signature verification + idempotent order transition
  -> package-specific credit/entitlement ledgers (+2/+1, +22/+11 or +100/+50)
  -> one sale receipt
```

## Main modules

- Runtime/CLI: `app/main.py`.
- Settings: `app/config.py`.
- MAX: `app/max_application.py`, `app/max_transport.py`.
- Editing: `app/direct_prompt.py` sends the exact original Unicode user text to
  OpenAI and Gemini without a guard, translation or expansion; `app/provider_router.py`,
  `app/gemini_image_provider.py`, `app/image_provider.py` execute the request.
  The preserved legacy
  layer is `app/edit_intent.py` plus `app/prompt_builder.py`.
- State: `app/database.py`, `app/storage.py`, `app/gallery.py`.
- Commercial: `app/commerce.py`, `app/payments.py`, `app/robokassa.py`,
  `app/payment_webhook.py`.
- Operations: `app/operations.py`, `scripts/`, `.github/workflows/`.
- Website: `site/public/`, deployed separately from the bot.

## Core entities

- User/dialog/session: MAX identity mapping and current interaction state.
- GalleryItem: one logical photo work.
- GalleryVersion: immutable lineage node with source/parent/result metadata.
- GenerationAttempt: provider and delivery lifecycle.
- CreditAccount/CreditLedger: edit balance and auditable adjustments.
- OriginalEntitlement/EntitlementLedger: right to one unwatermarked original.
- PaymentIntent/PaymentOrder: purchase lifecycle and idempotency boundary.
- Receipt/PaymentEvent: fiscal and callback audit.

## Production topology

- VDSina runs the one production MAX polling service and stores SQLite and
  private media. The owner admin journal is VDSina-only, on loopback via SSH.
- Hetzner handles AI gateway and legacy payment forwarding, not customer-state
  writes or admin reads. The existing public ResultURL remains unchanged.
- The production recovery store is REG.Облако. See [Production](docs/current/PRODUCTION.md)
  and [Operations](docs/current/OPERATIONS.md) for role and recovery boundaries.

## Non-negotiable invariants

- Active public brand is Ravuna; internal legacy identifiers may remain.
- Ordinary deploy preserves the current working production flags.
- A fresh server is fail-closed.
- Current approved production is public, handlers active, image requests enabled,
  and Robokassa production payments/webhook enabled; refunds remain disabled.
- Never grant from browser SuccessURL or FailURL; ResultURL is authoritative.
- Payment callbacks, credits, entitlements and receipts remain idempotent.
- No original before entitlement consumption; preview is watermarked.
- Failed provider/delivery work does not consume edit allowance.
- OpenAI and Gemini/Nano Banana receive the exact user prompt in direct mode; no hidden
  instructions are injected into that provider path.
- Tests restore the exact pre-test runtime state, including public access.
- Never expose secrets, platform IDs, prompts, images or private paths in output.
- Never shut down the laptop without a direct command in the current task.

## Current documentation

- [Architecture](docs/current/ARCHITECTURE.md)
- [UX](docs/current/UX.md)
- [Payments](docs/current/PAYMENTS.md)
- [Production](docs/current/PRODUCTION.md)
- [Deploy](docs/current/DEPLOY.md)
- [Operations](docs/current/OPERATIONS.md)
- [Backlog](docs/current/BACKLOG.md)
- [Sprint template](docs/current/SPRINT_TEMPLATE.md)
- [Economics](docs/current/ECONOMICS.md)
- [Security](docs/current/SECURITY.md)
- [Prompt experiment](docs/current/PROMPT_EXPERIMENT.md)

Use `python scripts/test_fast.py <profile>` during scoped work and
`python scripts/test_release.py` once for release readiness.
