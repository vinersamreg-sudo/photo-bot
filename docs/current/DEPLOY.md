# Deploy

## Workflow

`.github/workflows/ci.yml` is the canonical main-application CI. Pull requests to
`main` and pushes to `main` run tests only. It has no production environment,
production secrets, SSH or deployment steps.

`.github/workflows/deploy.yml` is manual-only. Its required `target_sha` must be a
full commit SHA in canonical `origin/main` ancestry and must already have a
successful `Canonical release gate` check for that exact SHA. The validation job
has no production environment or secrets. Only the gated deployment job may use
the `production` environment and SSH.

Site testing remains in `.github/workflows/site.yml`; it is also CI-only on pull
requests and pushes. Site production deployment is separately manual in
`.github/workflows/site-deploy.yml` with the same exact-SHA ancestry and CI gate.
Changing or fast-forwarding `main` therefore cannot deploy the application or
site by itself.

### Prepared 490 RUB package release (not deployed)

PR #49 adds 490 RUB / 22 edits / 11 originals; the existing 49 RUB / 2+1 and
1990 RUB / 100+50 products remain unchanged. No schema/dependency migration or
configuration activation is required. PR #48 retention/storage is excluded.

After a separate owner GO, use one coordinated release:

1. Recheck the approved PR head, merge only that head, and wait for Backend and
   Site CI on the exact merge SHA. Pin both deploy workflows to that SHA; never
   substitute a later main automatically.
2. Capture current backend/site SHAs, runtime/PID/restarts, schema/integrity,
   commerce/order/gallery fingerprints, payment reconciliation and exact `.env`
   fingerprint/flags. Require no active processing/reservations and verified
   backup/restore readiness. Do not change provider, PaymentMethods, refund,
   referral, retention or Content Studio state.
3. Run manual `deploy.yml target_sha=<merge SHA>` with all canonical gates and
   one normal main-bot restart. Verify health before proceeding to the site.
4. Apply the reviewed Ravuna nginx CSP candidate using the existing narrow
   `ops/deploy_nginx_ravuna_payment.sh` procedure: the changed JSON-LD requires
   its matching SHA256 allowlist. Require `nginx -t`; preserve payment routes
   and other vhosts. Site-deploy alone does not install nginx configuration.
5. Run manual `site-deploy.yml target_sha=<same merge SHA>`. The owner-approved
   publication date of revision 1.4 is 2026-10-23 Europe/Samara, shown in both
   offer and payment/refund pages. This is preparation, not proof of publication:
   the wording makes effectiveness conditional on actual publication. Confirm
   the served documents after the immutable release switch. If release slips
   to another date, correct the publication date and pass CI before publishing;
   never present the preparation date as an earlier actual publication.
6. Verify backend/site markers, one runtime/NRestarts=0, MAX `/me` and fresh
   polling, ResultURL transport, unchanged schema/configuration/commerce
   fingerprints and reconciliation, processing/reserved=0/0. Smoke MAX main,
   zero-balance, pending-edit, result/work and repeat-purchase choices using only
   an agreed test identity. Do not reset customer balances or fabricate grants.
7. Verify all three exact contracts in an isolated synthetic checkout test:
   4900/49000/199000 kopecks, receipt sums 49.00/490.00/1990.00, grants 2/1,
   22/11, 100/50, ResultURL replay/wrong amounts and refunds. Do not send a
   synthetic callback to production or perform a real payment. Check live
   existing order/receipt integrity read-only; report live paid-flow testing as
   not performed. Require served legal dates/terms, version, HTTP and CSP smoke.

Any failed gate stops progression. Preserve evidence and the previous site
release; do not blindly restore SQLite or erase valid orders/credits received
after the snapshot. A backend rollback requires explicit authorization and
schema compatibility. If publication fails, do not claim the terms are live.

Content Studio is a separate runtime and release procedure using
`ops/deploy_ravuna_content_studio.sh`, `/opt/ravuna-content/current/REVISION` and
`ravuna-content-publisher.timer`. Main-bot deployment must not deploy, restart or
rewrite Content Studio.

The Avito first responder is deployed separately by the manual-only
`.github/workflows/deploy-avito.yml`. It requires canonical-main ancestry and a
green exact-SHA release gate, uses the `production` GitHub Environment, and may
restart only `ravuna-avito-responder.service`. Its release layout is
`/opt/ravuna-avito/releases/<SHA>` plus an atomic `current` symlink; its private
environment and SQLite live outside releases. Fresh provisioning forces
`AVITO_RESPONDER_MODE=off` and one allowed listing. Existing `off`, `observe` or
`live` mode is preserved byte-for-byte by ordinary deploy. The workflow installs
the narrow nginx callback only after staging/import checks and never subscribes
the Avito webhook or activates replies.

Before the first Avito deploy, a root operator must install
`ops/ravuna-avito-deploy.sudoers` as mode 0440 after `visudo -cf`; the workflow
does not grant itself privileges. Rollback first unsubscribes an already
registered Avito webhook, then uses `ops/rollback_ravuna_avito.sh` to restore the
previous nginx files/current release or stop/disable a failed first release.
The `current` link is accepted only when it resolves to a real release directory;
broken, cyclic, non-symlink and out-of-tree states fail closed. First-release
rollback removes only that link while preserving `.env` and `data`. Deploy-time
CLI probes always run from the exact release root and never depend on the SSH
session working directory.
The Avito `.env` and SQLite are always preserved. Main-bot, Content Studio,
Admin Journal, site contents and retention are outside this deployment boundary.

## Canonical history contract

- `main` is the canonical release history for both deployed runtime lineages.
- A deployed SHA may be behind `main`; equality with the current head is not
  required.
- Absence of a deployed SHA from canonical `main` ancestry is an operational
  error.
- Production deployment uses the explicit validated `target_sha`, never the
  workflow source SHA implicitly.
- Force-push and destructive history repair are prohibited.

## Preservation contract

Deployment excludes and preserves:

- `.env`;
- `venv/`;
- `data/`;
- `logs/`;
- `temp/`;
- the separately deployed live site.

An ordinary deploy requires an already provisioned, healthy polling installation.
It never creates, parses/reformats or writes `.env`, even to add missing keys.
`scripts/deploy_env_guard.py` captures SHA256, mode, UID and GID into a private
staging snapshot, then verifies them before sync, after sync, before the completion
marker and on exit (including failed deployments). No credential values enter
that snapshot. Missing/empty/symlink environments fail closed without repair.

Credential rotation, provider activation, owner/pilot configuration, dialog resets
and test grants are separate operator actions, not deploy inputs. Fresh provisioning
is also separate: defaults may initialize only a genuinely fresh environment;
an existing environment must never be completed or normalized by deployment.

Rsync also protects the separately deployed Content Studio and Admin Journal
code/entry points, site tree and retention unit files. Main-bot deploy does not
install, enable, stop or restart their services/timers. Existing shared `venv/`
packages are not installed/upgraded by this workflow. Requirements must match;
dependency-changing releases require separately approved provisioning before deploy.
Generated Python cache (`__pycache__/`, `*.pyc`) is neither authoritative release
content nor an rsync deletion target. The current `.deploy-sha` marker is also
protected from sync deletion and changes only in the final success step. Sync uses
delayed updates/deletes so an interrupted transfer does not replace the previously
deployed tree piecemeal.

## Fail-closed contract

A new VPS or empty `.env` must start with public access and payment/webhook
disabled, observe-only enabled, provider disabled and Robokassa sandbox/unapproved.
Production secrets alone must not silently make a fresh server public.

## Release sequence

1. Confirm scope and clean staging list.
2. Run the required targeted profile during development.
3. Run `python scripts/test_release.py` once.
4. Commit one coherent change and push once.
5. Wait for `Ravuna CI / Canonical release gate` on the exact release SHA; do not
   start a duplicate run.
6. Start the manual deploy workflow with only the full `target_sha`.
7. Workflow revalidates canonical ancestry and exact-SHA CI before entering the
   production environment. `scripts/build_deploy_artifact.py` uses `git archive`
   with `core.autocrlf=false`/`core.eol=lf`, verifies every member against its Git
   blob and emits a checksum manifest. Untracked/dirty Windows bytes and `.git`
   never enter the artifact. Unsupported links, private tracked data, export
   substitutions and any byte mismatch fail closed. The VPS verifies the extracted
   artifact under a unique private `/var/tmp/ravuna-deploy-*` directory.
8. Capture live health/configuration, stage the target database code, create a consistent SQLite
   copy, migrate only that copy to the code-declared schema version, and require
   `quick_check=ok`, foreign-key integrity and unchanged commerce fingerprints.
9. Run the explicit main-bot production preflight **in isolated staging before
   stopping the service**, using the existing venv, `APP_ENV=test`, a staging
   `BASE_DIR` and `MAX_TRANSPORT_MODE=disabled`. Changed requirements or missing
   target dependencies fail before live changes; provision dependency upgrades separately.
   This preflight does not discover Content
    Studio or repository-policy tests and does not require `.git`; canonical CI
   still runs the complete release suite. Health unit tests model systemd explicitly;
   actual systemd/PID/lock/polling checks remain in live pre/post health gates.
10. Require zero processing/dialog work and reserved credits, create and verify a
    fresh SQLite backup, stop only main-bot, and sync the verified artifact while
    protecting mutable/separate-runtime paths. Check dependencies and migrate the
    live database; require unchanged commerce fingerprints, schema and integrity.
11. Install the main-bot unit and execute **exactly one** restart on a successful
    deploy. Require readiness, a new PID, one runtime, zero automatic restarts and
    MAX connectivity and a successful polling response newer than the restart.
    No duplicate poller or second restart is launched as a test.

The root-owned deploy allowlist remains `ops/photo-bot-deploy.sudoers`; any
allowlist change requires a separate root operation and `visudo -cf` validation.
This workflow neither changes the allowlist nor installs retention/admin units.
12. Before the application workflow, a root operator installs the exact Ravuna
    payment/return nginx routes with `ops/deploy_nginx_ravuna_payment.sh`; the
    workflow verifies the nginx-owned route marker before stopping the service.
    This marker is deliberately independent of the backend SHA, so routes can be
    published safely while the previous backend still serves the established flow.
13. Run health, migration, ledger, storage and runtime audits.
14. Record the exact validated `target_sha` only after successful health checks.
15. Verify ResultURL transport without creating payment state.

If a deploy fails after recording its stop intent and the service is inactive,
the workflow performs at most one bounded recovery restart and verifies health,
MAX connectivity and a single runtime. The original deploy remains failed and
the previous completion markers remain unchanged. No code/database rollback is
attempted automatically. Preserve the private staging evidence and report whether
code or migration was already applied; any rollback remains an explicitly
authorized, schema-compatible procedure.
Staging evidence is not uploaded to GitHub and is not automatically deleted (its
SQLite copy contains private data); remove it later under the operator retention policy.

## Production snapshot

Before any deploy that can affect runtime behavior, capture:

- current deployed SHA;
- public access and observe-only;
- payment/provider/webhook/refund flags;
- Robokassa mode/approval;
- OpenAI image request guard;
- pilot controls;
- systemd/MainPID/restarts;
- SQLite/processing/orphan status.

After deploy, compare exact values. Do not compare against a generic “safe” closed
profile; compare against the real pre-deploy snapshot.

## Database and storage changes

For migrations, storage layout, retention or original delivery changes:

- require T3;
- verify a fresh encrypted backup;
- verify both the SQLite artifact and encrypted DB + private-storage recovery bundle;
- prove restore in a separate synthetic/temporary root when the risk warrants it;
- test migrations from the supported prior schema;
- derive the expected schema from `app.database.CURRENT_SCHEMA_VERSION`; backup
  and deploy checks fail closed for a newer or otherwise unsupported schema;
- verify no negative credits, duplicate entitlements or stale processing;
- verify orphan candidates before and after.

## Rollback

For an infrastructure cutover (not an ordinary release), follow the
[RU migration runbook](RU_MIGRATION.md). The existing production deployment
workflow remains polling-only; it must not activate a new RU webhook or
rewrite the production environment.

Rollback code only after preserving evidence and confirming database compatibility.
Never `git reset --hard` production state. Restore source from a known artifact/SHA,
retain `.env` and mutable data, restart the single service and run the same health
gates. Schema rollback requires a separate migration/restore plan.

## Closed Ravuna Video pilot — prepared; not a release authorization

1. Require approved legal and provider conditions from the private release
   checklist, then a separate owner GO. Validate the existing VPS, merchant
   and ResultURL unchanged. Use the exact merged SHA with green CI. Rehearse
   the additive video schema on a private SQLite copy and verify a restorable
   DB/media backup, unchanged photo ledgers and FFmpeg/ffprobe on the service PATH.
   Preserve the VDSina `AI_GATEWAY_PRODUCTION_APPROVED` route to the existing
   private mTLS OpenAI gateway with video off. Do not copy a generic environment
   or assume the historic GitHub deploy alias is the active data host.
2. Deploy with video switches off. Compare actual runtime flags, SQLite,
   ordinary photo flows and ResultURL health. The bot deploy preserves the
   private Admin Journal module; under the same GO stage its exact matching
   `app/admin_journal.py` separately, preserve the prior module, restart only
   `ravuna-admin-journal.service` and verify `/video` over the existing SSH
   tunnel (404 before data exists is expected). Do not expose it in nginx.
3. Configure the pinned policy and explicitly authorized MAX owner, video
   credential and spend reserve as a separate guarded environment change.
   Do not change the live MAX token, photo provider or Robokassa mode/settings.
   Enable only the closed pilot. The owner performs one 199 ₽ purchase with the
   agreed photo, no automatic retry: reconcile its receipt and signed ResultURL,
   MP4 in the same dialog, private admin totals and unchanged photo balances.
   Replay callbacks only on a test fixture.
4. To stop new orders, turn off `RAVUNA_VIDEO_ENABLED`; to stop new Gemini
   attempts, turn off `RAVUNA_VIDEO_PROVIDER_ENABLED` or the pilot flag. Keep
   the video-capable receiver mounted for late ResultURL, keep the bound owner
   for delivery of a result already made, and reconcile failures manually.
   Never clear the one-order slot or roll back the database/ledger. An older
   version without the video callback can only be used after reconciliation or
   with a compatible receiver for outstanding video invoices.

For host provisioning, preview with `apt-get -s --no-install-recommends install ffmpeg`.
After the provisioning GO, install the distribution package `ffmpeg` (also
provides `ffprobe`) without unrelated upgrades and validate both commands as
`photoapp`, with the unit's PATH. Verify a local synthetic MP4 encodes/decodes
with H.264 and AAC; no provider call or production order is needed. First
deploy the updated backup writer and all recovery readers together or update
readers first. Do not activate video while any required reader only knows v1.

Gemini Video uses the existing private mTLS/WireGuard listener. The Gemini
credential stays on Hetzner: `--video-gemini-env` names a protected readable
file with the existing approved project's `GEMINI_API_KEY` (never the key
value on the command line). Installing that option alone opens only
`GET /v1/video/models/gemini-omni-1.2-flash` for the existing verified core
certificate; `POST /v1/video/interactions` is refused before reading its body.
Run the GET from VDSina and verify the exact model and unchanged photo path
`/v1/edit` before an activation GO. No public nginx location is needed.

Only with a separate activation GO may the gateway get `--video-state` pointing
to a new private replay journal distinct from the OpenAI journal. Store no
media in that journal; preserve it across restarts. On VDSina release
`RAVUNA_VIDEO_GATEWAY_APPROVED` using the existing mTLS client settings only
after the route is verified. The old direct video key is ignored in production;
direct fallback, redirects and automatic paid retries are not supported. Until
activation, leave all three video flags off and the spend reserve at zero.
The approved policy with a verified SHA-256, one existing owner, runtime flags
and the one-invoice slot remain mandatory. To stop paid gateway operations,
remove `--video-state` without removing the replay journal or the photo route.

## When deploy is unnecessary

Do not deploy for archive-only documentation, local diagnostics or test-runner
ergonomics unless runtime/deploy behavior changed or the user explicitly requests
deployment. CI evidence is still required when the task asks for commit/push.

Current operating flags are documented only in [Production](PRODUCTION.md).
