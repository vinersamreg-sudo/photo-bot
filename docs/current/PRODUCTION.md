# Production

This is the single source of truth for the approved production operating state.
Do not copy these flags into other current documents.

## Topology

- VDSina is the production data host and sole MAX consumer. The private admin
  journal also runs there, on loopback via SSH only. The former Hetzner
  journal is disabled and lacks the required role marker; its historical
  SQLite is not a fallback. The old Hetzner bot service is fenced. Hetzner runs
  the private AI gateway and forwards the established public Robokassa ResultURL
  to the active VDSina payment intake. The public ResultURL is unchanged.
- REG.Облако is the production recovery store. See [Operations](OPERATIONS.md#backup-and-recovery-proof)
  for verification, rotation and the separate watchdog.
- Application: `/opt/photo-bot`.
- Runtime/deploy user: `photoapp`.
- Python: `/opt/photo-bot/venv/bin/python`.
- Service: `photo-bot.service`, exactly one runtime.
- Configuration: `/opt/photo-bot/.env`, mode `600`.
- Mutable state: `data/`, `logs/`, `temp/`.
- Static site: `/opt/ravuna-site/current` behind nginx/HTTPS.
- Public domain: `https://ravuna.ru` and canonical apex redirect.

## Approved normal baseline

Public production is intentionally open. The product gates are distinct from
the selected provider and from the defaults for new installations:

```text
MAX_PUBLIC_ACCESS_ENABLED=true
MAX_POLL_OBSERVE_ONLY=false
MAX_TRANSPORT_MODE=polling
PAYMENTS_ENABLED=true
PAYMENT_PROVIDER=robokassa
PAYMENT_WEBHOOK_ENABLED=true
PAYMENT_REFUNDS_ENABLED=false
ROBOKASSA_MODE=production
ROBOKASSA_PRODUCTION_APPROVED=true
OPENAI_IMAGE_REQUESTS_ENABLED=true
IMAGE_DIRECT_PROMPT_ENABLED=true
PILOT_USER_LIMIT=0
```

OpenAI and Gemini/Nano Banana direct mode sends the exact original Unicode text.
Preservation guard settings have been removed from code and deploy defaults;
old environment keys, if retained for rollback, are not read by this release.

Provider selection is explicit. The generic application default, when not
overridden, is Gemini Nano Banana Pro (`gemini-3-pro-image`); this does not
describe the observed production route. There is no automatic provider fallback.

This is a documented baseline, not permission to rewrite `.env`. Always read and
snapshot the actual current values before testing or deployment.

## Observed runtime and package availability

Read-only verification on **2026-12-06 (Europe/Samara)**:

- The VDSina bot is active in public polling mode; its product and payment gates
  matched the baseline above. Its admin journal was active and loopback-only;
  the old Hetzner bot and admin journal were not running. The Hetzner AI gateway
  and the VDSina payment intake were active.
- The effective provider was `IMAGE_PROVIDER=openai` with
  `OPENAI_IMAGE_MODEL=gpt-image-2.5-sunburst-2026-09-08` and the private
  mTLS gateway on Hetzner. Recent successful attempt metadata corroborated the
  provider and model. This documents the selected route, not a change to the
  repository default or authorization to switch providers.
- The served site lists all three one-time packages: 49 ₽ (2 edits / 1 original),
  490 ₽ (22 edits / 11 originals) and 1990 ₽ (100 edits / 50 originals). Existing
  production records contained validated Robokassa callbacks and corresponding
  grants for each package. No checkout or payment was initiated, and individual
  MAX screens were not exercised in this documentation check.
- Recovery, freshness watchdog and capacity timers were enabled and active.
  Timer state alone does not establish recent recovery or watchdog success.

Evidence: effective process settings, systemd role and listener state, served
site release files and read-only SQLite checks. These are point-in-time
observations, not a full release audit or a claim that every deployed file
matches the current main branch.

## Fresh-install baseline

`.env.example` and missing-key deploy defaults intentionally remain fail-closed:

```text
MAX_PUBLIC_ACCESS_ENABLED=false
MAX_POLL_OBSERVE_ONLY=true
PAYMENTS_ENABLED=false
PAYMENT_PROVIDER=disabled
PAYMENT_WEBHOOK_ENABLED=false
PAYMENT_REFUNDS_ENABLED=false
ROBOKASSA_MODE=sandbox
ROBOKASSA_PRODUCTION_APPROVED=false
PILOT_USER_LIMIT=0
```

`OPENAI_IMAGE_REQUESTS_ENABLED=true` is not sufficient to make a fresh service
public; transport/access/payment gates still deny public commercial operation.

## Ordinary deploy rule

An ordinary deploy preserves the existing `.env` byte for byte, without adding
missing keys. Fresh provisioning is a separate, fail-closed operation. A deploy
must neither close a working public service nor open a fresh server.

## Required health evidence

- deployed SHA matches the intended GitHub SHA;
- systemd active, one MainPID/runtime, bounded restart count;
- `python -m app.main health` passes;
- SQLite `quick_check=ok`;
- processing count is zero outside active jobs;
- orphan count is zero or a reviewed dry-run finding;
- public/observe/payment/provider/webhook/mode flags match the pre-deploy snapshot;
- ResultURL GET is 405; disabled POST is 503, enabled POST is not probed with a
  fake signed payment;
- disk, backup and logs are healthy.

## Emergency controls

Emergency closure is a deliberate incident action, not a normal deploy default.
Record the pre-incident state, reason, operator and restoration plan. Typical
guards are observe-only/public access, payment/webhook and image-request flags.
Never disable ResultURL while genuine callbacks may still be in flight without an
explicit payment incident decision.

## State restoration

Temporary E2E workflows must snapshot and restore the exact environment. Protected
state includes public access, observe-only, payments/provider/webhook/refunds,
Robokassa mode/approval, pilot controls, selected image provider/model, direct
prompt flags and the image request guard. A mismatch is a failed test and requires
operator attention.

See [Deploy](DEPLOY.md) and [Operations](OPERATIONS.md).
