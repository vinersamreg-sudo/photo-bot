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

The bot and site deployment jobs target **VDSina only**. They require a pinned
`VDSINA_SSH_KNOWN_HOSTS` entry and the `VDSINA_HOST`, `VDSINA_USER`,
`VDSINA_SSH_PORT` and `VDSINA_SSH_PRIVATE_KEY` environment secrets. Before
writing, they require the active bot and the VDSina recovery timer. They do
not fall back to Hetzner, scan host keys at runtime, or enroll operator keys.
Until dedicated deployment access is provisioned, use the existing
authenticated operator route and the canonical CI/rollback gates. A GitHub
runner must not get a workstation or root operator key. Avito remains on
Hetzner and its separate workflow is unchanged.

The recommended GitHub handoff is `release-intake.yml`, restricted to
`main` and the separate `ravuna-release-intake` environment. The Hetzner
jump identity may forward only the VDSina SSH port; the separate VDSina
identity may only probe or stage a bounded opaque package in its inbox.
There is no shell, sudo, SFTP or direct access to runtime data. Existing
pending packages are never overwritten by the CI identity. Declaring a
package received does not deploy it: an operator independently verifies
the exact SHA, CI and package checksum and applies the normal rollout gates.
Do not grant the intake identity write access to the application tree or
read access to application state and credentials.

Site testing remains in `.github/workflows/site.yml`; it is also CI-only on pull
requests and pushes. Site production deployment is separately manual in
`.github/workflows/site-deploy.yml` with the same exact-SHA ancestry and CI gate.
Changing or fast-forwarding `main` therefore cannot deploy the application or
site by itself.

### 490 RUB package release record

PR #49 added 490 RUB / 22 edits / 11 originals; the original 49 RUB / 2+1 and
1990 RUB / 100+50 products remained unchanged. [Production](PRODUCTION.md#observed-runtime-and-package-availability)
records verified availability. PR #48 retention/storage is not part of this
package release.

The checklist below describes the original coordinated release, not a pending
deployment. Do not replay it; for an authorized future release verify the actual
target and topology first, rather than assuming a legacy workflow targets VDSina.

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

Content Studio is a separate VDSina runtime and release procedure using
`ops/deploy_ravuna_content_studio.sh`, `/opt/ravuna-content/current/REVISION` and
`ravuna-content-publisher.timer`. Main-bot deployment must not deploy, restart or
rewrite Content Studio.

## Standby HTTPS on Hetzner

Public DNS for `ravuna.ru` and `pixoraai.ru` stays on VDSina. Hetzner retains
its own TLS lineages for the standby virtual hosts and private payment relay.
For each port-80 VDSina vhost, accept only ACME token paths under
`/.well-known/acme-challenge/`, resolve the local webroot first with
`try_files $uri @ravuna_standby_acme;`, and include
`ops/ru/ravuna-acme-hetzner-fallback.conf` at server scope. The named location
forwards only a missing HTTP-01 challenge to the existing WireGuard peer.
Do not move cert private keys, change DNS, or forward any payment paths in
this location. Verify `nginx -t`, both site hosts and Certbot's per-lineage
`renew --dry-run` before renewal. Reload Hetzner nginx after successful
renewal and verify the presented expiry with SNI. Install
`ops/ru/ravuna-acme-standby-reload.sh` as a root-owned executable under Hetzner's
Certbot `renewal-hooks/deploy` directory if an equivalent hook is absent.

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

## Ravuna Video release and restricted audience

1. Deploy the green exact canonical SHA to active VDSina, video sales off.
   Rehearse the SQLite migration on a private copy and verify an existing
   recovery point. The migration maps the old slot to `environment` and
   drops the former unique limit in one transaction. Checkout IDs, media,
   ledgers and environments are preserved. Update v2 backup and recovery
   readers before new commercial video jobs; current readers accept old
   v1/v2 archives. The legacy media directory name remains compatible.
2. Keep the existing photo route, merchant, and ResultURL unchanged. Verify
   the private admin journal's matching module, HTTP health, MAX polling,
   SQLite and the signed payment fixture. No live test payment or paid
   generation is implied.
3. Before activation, publish the approved offer 1.5, privacy policy and
   unified consent. Stage the verified consent manifest as described in
   [Payments](PAYMENTS.md). Keep `RAVUNA_PDN_PHOTO_ROLLOUT=false` for the
   limited video rollout. Configure one existing owner MAX ID in
   `RAVUNA_VIDEO_ALLOWED_USER_IDS`, with `RAVUNA_VIDEO_PUBLIC_ACCESS=false`.
   Confirm applicable processor conditions and the audience age rules;
   do not reuse draft or fixture values. No photo digest allowlist is used.
4. Production only uses the current private mTLS/WireGuard gateway. The
   protected Gemini key and durable operation journal stay on Hetzner;
   no public nginx path, direct fallback, reroute or automatic paid replay.
   Until actual activation, leave the gateway generation state disabled
   and the local video sales/provider flags off. On activation use the
   approved route and a bounded spend budget. Verify the owner sees the
   normal sales flow and outsiders do not, without paying as the owner.
5. Turn off `RAVUNA_VIDEO_ENABLED` to stop new sales and renewals only.
   Existing signed callbacks, paid jobs and delivery to the original MAX
   buyer remain supported independently of the audience. To also stop
   upstream generation, disable `RAVUNA_VIDEO_PROVIDER_ENABLED`; do not
   remove the existing gateway operation journal. Reconcile unresolved
   paid orders locally or confirm a manual refund. Never roll back order
   data or an invoice mapping to undo a code release.

For rollback after the schema is migrated, use a video-aware code version or
keep video closed with the current callback handler. Do not start old
one-slot video code against a migrated live order ledger. Do not enable a
legacy writer. Restore tests use synthetic media and the current readers.

## When deploy is unnecessary

Do not deploy for archive-only documentation, local diagnostics or test-runner
ergonomics unless runtime/deploy behavior changed or the user explicitly requests
deployment. CI evidence is still required when the task asks for commit/push.

Current operating flags are documented only in [Production](PRODUCTION.md).
