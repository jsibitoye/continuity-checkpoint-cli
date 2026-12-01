# Operations and recovery

## Supported deployment boundary

This release is a local Linux utility for one trusted operator per store, using
Python 3.12 or newer and a filesystem supporting the required locking and atomic
publication operations. The operator must retain the store outside the source
workspace. Source selection, state updates, action confirmations and backup
publication are explicit operations; the utility does not control ChatGPT's
runtime or automatically inspect its previous conversations.

The automated capture runner and the backup workflow are separate. A healthy
local watcher proves only its observed local checkpoint coverage. Off-host
protection requires an independently retained copy and a successful retrieval and
verification of that exact version. A successful local export alone is not proof
of remote retention.

## Initial deployment

Install the release into a dedicated Python virtual environment. Run its tests
and a synthetic restore on the actual target host before protecting valuable
work. Keep the source directory, checkpoint directory and encryption-key location
separate. The checkpoint directory must be a trusted local directory, not a live
SQLite store opened directly on a network share.

Create the store and save the first requirements state. Replace every example
absolute path and project name with the intended deployment values:

```bash
continuity-checkpoint --store /persistent/checkpoints/project.sqlite3 init --project my-project
continuity-checkpoint --store /persistent/checkpoints/project.sqlite3 state --file /work/project-state.json --expected-revision 0
continuity-checkpoint capture --config /persistent/config/project.json
continuity-checkpoint health --config /persistent/config/project.json --max-age 180
```

The configuration format and exclusion semantics are documented in
`AUTOMATIC_CAPTURE.md`. Review its exclusion receipt: the filename policy does
not detect credentials embedded in ordinary source code. A required file omitted
from the include list is outside the recovery guarantee.

For a version 1 store, use an explicit migration with a new backup path before
starting a version 2 writer:

```bash
continuity-checkpoint --store /persistent/checkpoints/project.sqlite3 migrate --backup /persistent/backups/before-v2-migration.ccb
```

Migration must complete and verify successfully. If it reports that the store
changed after its backup, stop other writers and retry with a new backup filename.
Do not bypass the version check or overwrite the pre-migration backup.

## Run as a supervised user service

`deploy/continuity-checkpoint.service.example` is a systemd **user** unit template.
Replace the virtual-environment executable and project-configuration paths, save
it as `continuity-checkpoint.service` under `~/.config/systemd/user/`, and validate
it on the intended host. None of the following commands has been run as part of
the release's local process tests:

```bash
systemd-analyze --user verify ~/.config/systemd/user/continuity-checkpoint.service
systemctl --user daemon-reload
systemctl --user enable --now continuity-checkpoint.service
systemctl --user status continuity-checkpoint.service
journalctl --user -u continuity-checkpoint.service --since today
```

The template restarts failed processes after ten seconds and limits starts to
three within five minutes. A persistent configuration or storage error therefore
does not restart forever. After correcting the cause, clear the failed state and
start it again. Its private file mask and no-new-privileges setting apply to the
service process. These behaviors follow the systemd unit, service and execution
documentation.[1][2][3]

The template leaves `PrivateTmp` disabled. Enabling it for a user service depends
on host namespace support and changes temporary-directory visibility. Validate
that choice on the deployment host; do not enable mount restrictions that hide
the configured source or prevent writes to the checkpoint directory.[3]

This is a user-session service. Do not assume it runs when the user's service
manager is absent or the machine is off. If unattended operation across logouts
is required, the host administrator must configure and verify the appropriate
user-manager lifecycle or a dedicated system service. The distributed template
does not establish that deployment condition.

Configuration is loaded at process start. After a deliberate configuration change,
restart the service and check that status reports the current configuration hash.

## Health and recovery targets

Check both process state and checkpoint coverage:

```bash
continuity-checkpoint status --config /persistent/config/project.json
continuity-checkpoint health --config /persistent/config/project.json --max-age 180 --require-running
continuity-checkpoint --store /persistent/checkpoints/project.sqlite3 verify-store
```

`status` exposes the last recorded result, actual OS lock activity, store identity
and configuration match. It does not rescan current source files. Treat an error,
an interrupted record, a changed store identity or repeated `deferred` results as
conditions requiring investigation. A historical `last_verified` record is useful
for recovery but does not prove that the newest edits were saved.

For an interval of 60 seconds and a quiet window of one second, the intended normal
capture lag is on the order of the interval plus quiet/capture/verification time.
That is not a guaranteed one-minute recovery point objective. Continuous writes,
storage failures, a stopped process or a sleeping host can make the lag unbounded.
Monitor the actual age of the latest successful receipt against the project's
chosen limit. Remote recovery lag also includes export and transfer time.

### Capacity thresholds

Health now observes database file/page size, bounded counts in the state,
snapshot, blob, action and action-event tables, and free space on the store's
filesystem. Default warning thresholds are 429,496,729 database bytes, 80,000
records per table and a 536,870,912-byte free-space floor. Database/record counts
at their threshold fail health; free space below its floor fails health. This
makes health stricter than in release candidate 1, even if the last capture is
recent and verifies correctly.

```bash
continuity-checkpoint health --config /persistent/config/project.json --min-free-bytes 1073741824 --max-database-bytes 402653184 --max-table-records 75000
```

Thresholds must be positive integers; database and record thresholds cannot
exceed the complete-backup format's 512 MiB and 100,000-row limits. Counts inspect
at most 100,001 rows per table; a count at that scan cap is explicitly a lower
bound. Free space is an observation, not reserved storage, and concerns the
store filesystem only. The backup destination can fail independently. Health
returns JSON on stdout with exit code 3 when unhealthy; invalid arguments and
operational exceptions produce JSON on stderr with exit code 2. Monitoring must
route either failure to a real operator; no alert transport is installed by this
utility.

No universal restore-time objective is claimed. Measure restore duration and
application acceptance checks on the intended host with representative project
sizes. The source-tree limits and in-memory capture design remain relevant to
capacity planning.

## Graceful stops and crashes

Use `systemctl --user stop continuity-checkpoint.service` for an ordinary stop.
The process handles `SIGTERM` and `SIGINT`, interrupts quiet/interval waits, and
finishes or reports an in-flight transaction before exiting. The template gives
it 120 seconds to stop before systemd's final termination behavior applies.[2]

After a forced process kill, inspect status and the store before assuming anything
about the latest attempted capture. SQLite may retain the last committed
checkpoint while rolling back the incomplete update. The runner checks its OS
lock, so a stale PID in a status file is not presented as a live process.

A checkpoint can commit before its operational receipt is saved. If receipt
persistence failed, inspect the verified checkpoint list and manifest rather
than treating the missing receipt as proof that the checkpoint failed. An
interrupted external action requires service-specific readback; do not use
local capture recovery to infer that an external effect did or did not occur.

## Verified backups and encryption keys

Generate a backup key at a new private path and retain a separate recoverable copy
under the operator's key-management process. The key file is sensitive. It should
not be committed to source control, included in the source selection, copied
beside an encrypted backup as its only protection, or pasted into logs.

```bash
continuity-checkpoint backup-keygen --target /private/keys/project-backup.key
continuity-checkpoint --store /persistent/checkpoints/project.sqlite3 backup-export --target /persistent/backups/project-2026-11-30.ccb --key-file /private/keys/project-backup.key
continuity-checkpoint backup-verify --file /persistent/backups/project-2026-11-30.ccb --key-file /private/keys/project-backup.key
```

The authenticated-encryption option requires the declared optional cryptography
dependency. Unencrypted backups preserve the store in plaintext and require
appropriate storage access controls. A lost encryption key prevents decryption;
key recovery must be part of the restore drill. Encryption protects backup
contents, not a compromised account that can also read its key.

Copy the completed, verified backup artifact to an approved independent durable
destination. Then retrieve that exact remote object/version to a different local
path and verify it again. Retain the provider version identifier, backup checksum,
successful readback receipt and restore-drill result. Do not infer that a local
file path is off-host storage or that an upload request proves the bytes arrived.

When export, transfer or verification fails, keep the previous verified remote
copy. Do not delete it as part of an unverified replacement. A file synchronization
tool copying a live SQLite database is not a substitute for this utility's
consistent full-store export.

For recurring complete exports, use the separately configured `backup-cycle`
command and the user-service/timer templates in
[`BACKUP_OPERATIONS.md`](BACKUP_OPERATIONS.md). Its status distinguishes the
latest attempt, an interrupted run and the last fully verified artifact.
`backup-health` re-verifies that exact artifact and checks its age. It does not
silently substitute an older backup if the recorded one is damaged, and it does
not establish remote retention or coverage of later uncopied store records.

## Qualify the installed host

[`HOST_QUALIFICATION.md`](HOST_QUALIFICATION.md) describes
`scripts/qualify_host.py`. Run it with the installed environment's Python and
an existing trusted test directory on the intended filesystem. Default mode
checks that the imported package path/version matches installed distribution
metadata; a source-checkout probe must be requested explicitly and is labelled
as such. Disposable fixtures exercise process locking, flush/publication,
complete backup/import and recovery. Real configuration and optional user-unit
observations are read-only. The script does not install or enable a service.

A successful report validates its recorded observations. It leaves production
readiness undetermined until the actual service lifecycle, recurring independent
backup, key recovery, alerting and protected application acceptance are verified.

## Restore drill and incident recovery

Use new target paths; import and restore refuse to overwrite existing data:

```bash
continuity-checkpoint backup-import --file /recovery/downloaded-project.ccb --target /recovery/project.sqlite3 --key-file /private/keys/project-backup.key
continuity-checkpoint --store /recovery/project.sqlite3 verify-store
continuity-checkpoint --store /recovery/project.sqlite3 resume
continuity-checkpoint --store /recovery/project.sqlite3 restore --snapshot SNAPSHOT_ID --target /recovery/application
```

Choose the snapshot ID from the verified continuation output. Reconcile the
latest requirements and action ledger before resuming implementation. Run the
application's own acceptance tests after restoring. Byte identity alone does not
prove that the application works or satisfies its latest requirements.

Perform a restore drill after installing a new release, changing the backup
destination or rotating the key. Record the environment, source/backup identifiers,
verification results, elapsed recovery time and unresolved differences. Preserve
the original evidence when diagnosing an incident instead of reconstructing over
the only remaining copy.

## Retention and resource management

The watcher avoids duplicate snapshots when captured content and saved state are
unchanged. Changed source still grows the store. Inspect disk usage and plan
retention according to the project's required recovery history:

```bash
continuity-checkpoint --store /persistent/checkpoints/project.sqlite3 prune --keep-latest 50
```

That command plans by default. Applying a plan requires `--apply` and a new
verified full-backup destination via `--backup`. Do not discard the required
backup until its recovery purpose has expired. Keep requirement and action
history independent of source-snapshot retention. Follow the maintenance
receipt's counts rather than assuming an SQLite file immediately shrinks after
rows are removed.

## References

1. [systemd.unit](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html)
2. [systemd.service](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)
3. [systemd.exec](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html)

Official references checked 30 November 2026. The service template is deployment
guidance; no claim is made that a user service, host-wide daemon, remote backup
schedule or ChatGPT integration is running.
