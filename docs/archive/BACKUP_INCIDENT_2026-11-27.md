# RU backup timer incident, 26–27 November 2026

Scope: VDSina/REG.Облако recovery, critical MAX failure notifications and
retirement of the old Hetzner/GitHub backup pair. No application restart,
runtime flags, payments, provider configuration or customer media changes.

## Failed invocations

Samara times below are UTC+4. Duration is measured between systemd's journal
`Starting` and `Main process exited` records; it is wall time, not CPU time.

| Day | Scheduled slot | Start | Process exit | Duration |
| --- | --- | --- | --- | ---: |
| 26 November | 03:00 | 03:00:00.730996 | 03:00:06.045401 | 5.314405 s |
| 26 November | 04:30 | 04:30:00.730186 | 04:30:06.132346 | 5.402160 s |
| 27 November | 03:00 | 03:00:00.736314 | 03:00:07.052503 | 6.316189 s |
| 27 November | 04:30 | 04:30:00.729830 | 04:30:26.374336 | 25.644506 s |

All four emitted `BackupError`, before archive creation. The original logging
discarded the exception message and did not retain the trigger environment.
The two successfully restored points and journal were unchanged since 25
November; neither a pending upload nor a held recovery lock was found.
The configured policy was `quota-20gb`, 20,000,000,000 bytes, with about
9.19 GB occupied in S3 and over 100 GB free on the encrypted scratch filesystem.

## Reproduced cause and correction

The installed systemd is 255 (Ubuntu 255.4-1ubuntu8.17). A bounded synthetic
timer experiment on this host showed that `TRIGGER_TIMER_REALTIME_USEC` remained
the first activation's timestamp across later activations, while the timer's
actual D-Bus `LastTriggerUSec` advanced:

| Invocation | Environment stamp age | Actual timer stamp age |
| --- | ---: | ---: |
| 1 | 0.093014 s | 0.093014 s |
| 2 | 4.126243 s | 0.117922 s |
| 3 | 8.105232 s | 0.087398 s |

The experiment was also repeated with successful service invocations: environment
ages were 0.052625, 4.063812 and 8.077880 seconds, while actual timer ages were
0.052625, 0.053903 and 0.057584 seconds. A failed prior invocation is not required
to reproduce the cached timestamp.

The original guard returned failure immediately for a parseable environment
stamp older than two minutes, without consulting the actual timer property.
This rejects later genuine runs. A day already successfully backed up skips
rotation and the guard, explaining why the 25 November catch-up could succeed
while subsequent new days failed immediately. The historical exception text
and the precise cached timestamp were not logged; the defect itself and the
failure/recovery paths are reproduced, rather than inferred from email timing.

The correction retains the expected triggering-unit check and the two-minute
bound, but checks the actual timer property when the environment timestamp is
old. A future timestamp, another trigger, an inaccessible timer or a genuinely
old timer still fail closed. No quota, early-delete permission, journal sequence
or locking invariant was relaxed.

## Failure notifications

Private per-command receipts record bounded stage/reason enums and last
catalog-confirmed point metadata. Critical MAX notifications now include:
stage, safe cause, last verified snapshot time, retained point count from the
journal and next automatic attempt in Samara. Unknown metadata stays unknown.
Raw exception text, S3 keys/credentials, customer IDs, prompts and media are
not sent. Existing critical routing and dispatch deduplication are preserved.

Regression coverage includes cached trigger/fresh timer, new-day rotation after
prior success, true stale/wrong/future trigger rejection, secret-text exclusion,
separate daily/watchdog receipts and critical dispatch deduplication. Completed
real recovery verification and GitHub retirement are recorded below.

## Diagnostic concurrency regression corrected during verification

The second operator snapshot (12:04:19.035998 Samara, 4,771,552,080 bytes)
passed the full local restore, but failed during multipart upload with a local
`PermissionError`. It was never accepted as a recovery point. Inventory showed
94 incomplete parts / 3,154,116,608 bytes; both published points survived.

The newly added progress recorder persisted its status from every upload worker.
A 200-part inert test on the production encrypted filesystem reproduced an
`EPERM` at local part creation with this telemetry; the control without telemetry
passed. Progress writes are now serialized and coalesced to one write per phase
transition. The fixed 200-part test passed with one main-thread status write,
zero worker status writes and zero real S3 calls. Encrypted staging and original
filesystem permissions were preserved. Safe errno/project-code locations were
added to operator logs without I/O paths, exception text, locals or arguments.

The actual critical MAX event at 12:18:08 Samara contained all five diagnostic
fields; its private dispatch receipt confirmed delivery. The next bounded real
retry uses the normal journal-owned abort of incomplete parts and all original
restore/publication/retirement gates. The operation limit was revised to three
archive creations to obtain two successfully verified current points.

## Foreign backup inventory (no deletions)

GitHub Actions retains two encrypted production backup artifacts: 7,817,391,780
bytes total, with 90-day expiration on 11 and 12 February 2027. The artifacts
include encrypted SQLite and full private-storage recovery bundles.

The exact legacy workflow backup directory on Hetzner also retains:

| Category | Files | Bytes |
| --- | ---: | ---: |
| Encrypted full recovery archives | 3 | 11,441,676,864 |
| Encrypted SQLite copies | 16 | 696,783,360 |
| SQLite files without encryption | 53 | 551,911,424 |
| Total | 72 | 12,690,371,648 |

This was a metadata-only inventory. No foreign archive was decrypted, deleted
or had its retention changed. An automatic expiry for the Hetzner files was not
confirmed; do not apply GitHub's 90-day expiry to those local files.

## Completed real verification

All snapshot and verification times in this table are Europe/Samara (UTC+4).

| Snapshot | Archive bytes | Independent full S3 restore verified |
| --- | ---: | --- |
| 27 November 11:31:33.888998 | 4,763,899,024 | 27 November 11:57:56.837237 |
| 27 November 12:34:12.548820 | 4,771,548,992 | 27 November 13:02:21.190042 |

Each point passed full local and independent Reader restoration, complete
ciphertext SHA-256, SQLite, foreign keys, manifest/media and gallery-reference
checks. Payments remained WARNING, with no CRITICAL ledger discrepancy; no
financial records were repaired. The first point was created by a genuine
one-time activation of the production timer. The later point was an explicit
operator retry and did not forge scheduled provenance. The automatic duplicate
check returned `already_verified=true` without creating another archive.

The accepted catalog has `scheduled_day=2026-11-27`, 51 immutable journal
entries, two points, no pending/retiring transaction and no multipart uploads.
S3 contains 53 objects and 9,535,470,707 bytes including the journal. The original
independent watchdog completed at 13:18:11 Samara with `PASS`, having downloaded
and SHA-256-checked both complete archives (569 and 568 ranged parts). The native
capacity check also passed: 20,000,000,000-byte ceiling, 10,464,529,293 bytes free
by that ceiling, warning level 0.

Temporary operator units/timer overrides were removed. The eight original unit
definition files, production `.env` bytes/mode 0600 and bot start timestamp were
unchanged. The bot stayed active. Daily recovery, freshness and capacity timers
remain enabled; next primary slot is 28 November 03:00 Samara, catch-up 04:30,
and watchdog 06:05. Final targeted suite: 58 tests OK, including 3 local Windows
skips; compile, secret scan and diff checks passed. Real Linux/FUSE multipart
and full restoration checks were performed on the production host in isolation.

## Legacy GitHub workflows retired

The GitHub backup runs on 24–27 November at `d68a0a6` used the old Hetzner data.
All four failed at `daily-create` with
`Daily recovery capacity preflight failed (reason=backup_budget)`. The exact
preflight code measured a 17,264,512,747-byte projected high water against its
17,179,869,184-byte (16 GiB) limit. This was not REG.Облако's 20 GB quota.
The standalone `readback` job is intentionally skipped on ordinary schedules;
the in-job upload/readback gates also did not run after creation failed.
The GitHub freshness job queried only the last ten scheduled GitHub backup runs
and failed with `No successful scheduled Ravuna recovery was found.`

Evidence: [27 November backup](https://github.com/vinersamreg-sudo/photo-bot/actions/runs/45942058787)
and [GitHub freshness failure](https://github.com/vinersamreg-sudo/photo-bot/actions/runs/45910313942).
Neither workflow schedules, stores, verifies or alerts for the VDSina/REG path.

After the two current points and independent watchdog were verified, exactly
these GitHub workflow states changed from active to `disabled_manually`:

- `backup.yml`: Ravuna encrypted production backup.
- `backup-watchdog.yml`: Ravuna backup freshness watchdog.

Their cron schedules cannot execute while disabled. The YAML definitions remain
as legacy history; they were not deleted. No queued/in-progress scheduled run
required cancellation. All other workflow states were unchanged. No global
GitHub notification, CI/CD, deployment or critical MAX setting was disabled.
No additional recurring Ravuna backup workflow/cron was found in the inspected
inventories; old one-time migration/proof units and deployment rollback snapshots
were left intact. Root cron on the old host had no matching backup/recovery job.
