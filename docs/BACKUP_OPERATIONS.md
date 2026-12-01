# Scheduled, verified backup operations

`backup-cycle` creates one complete backup of the configured checkpoint store,
reads the published file back, and records a successful operation only after
that readback matches its export receipt. `backup-health` verifies the exact
recorded artifact again and checks its age. These operations use the complete
backup format described in [BACKUP_FORMAT.md](BACKUP_FORMAT.md).

The destination is a configured filesystem directory. An export to that
directory does not prove that a copy exists on another device, survives a host
loss, or has been retained by a remote provider. Transport, provider retention,
separate key recovery and restoration from an independently retained copy remain
deployment qualifications. Receipts explicitly report remote durability as
`not_established`.

## Separate configuration

Use a separate JSON file for complete-store backup operations. For example,
`/srv/continuity/config/backup.json` could contain:

```json
{
  "format_version": 1,
  "project": "my-project",
  "store": "../state/project.sqlite3",
  "backup_directory": "../backups",
  "key_file": "../keys/backup.key",
  "timeout_seconds": 60,
  "maximum_age_seconds": 900
}
```

All relative paths resolve against the configuration file's directory, regardless
of the process's working directory. The store's parent and the backup directory
must already exist. The store must have the configured project name and a
version 2 store identity. Migrate a legacy store using the existing backed-up
`migrate` operation before scheduling it.

| Field | Required | Bounds and meaning |
|---|---|---|
| `format_version` | Yes | Integer `1`; booleans are rejected |
| `project` | Yes | Nonempty name, at most 200 characters, no control characters |
| `store` | Yes | Existing store path, outside the backup directory |
| `backup_directory` | Yes | Existing directory for new full backup files |
| `key_file` | No | Separate private binary key; omission produces plaintext backups |
| `timeout_seconds` | No | Finite number from 1 through 3,600; default 60 |
| `maximum_age_seconds` | No | Finite number from 1 through 31,536,000; default 900 |

Unknown fields, duplicate JSON keys, nonregular configuration files, malformed
paths, symlinks in paths, explicit `null` keys and configurations over 64 KiB are
rejected. The key must be outside the backup directory and cannot be the store
or configuration file. The configuration must also be outside that directory.
These path checks prevent accidental inclusion; distinct directory names do not
establish independent devices or providers.

Generate a new key with `continuity-checkpoint backup-keygen --target PATH` and
retain its recovery copy separately. Never put the key into a repository,
captured source set or backup directory. Existing key ownership and permission
checks apply. Key bytes never appear in receipts. The configuration fingerprint
contains resolved paths and settings, including the key path, rather than the
key bytes. Changing a key at the same path is detected when an existing encrypted
artifact fails verification; retain the old key for its old backups.

## Run and observe one cycle

```sh
continuity-checkpoint backup-cycle --config /srv/continuity/config/backup.json
continuity-checkpoint backup-status --config /srv/continuity/config/backup.json
continuity-checkpoint backup-health --config /srv/continuity/config/backup.json
```

A healthy `backup-health` exits 0. A valid but unhealthy result exits 3.
Configuration, file, lock and verification errors that prevent a valid operation
exit 2. `backup-status` is an observation command: an exit of 0 means status was
read successfully, not that the backup is healthy. `backup-cycle` exits 0 only
after the success receipt is durably written. The health command supports a
finite positive `--max-age SECONDS` override up to one year.

Every cycle exports a full store, even when no records have changed. Filenames
contain the store identity, UTC time and a random operation-independent suffix.
Existing targets are never replaced. The underlying exporter publishes with an
exclusive filesystem link and flushes the containing directory. Filesystems
that cannot meet that publication contract fail the operation.

The cycle checks the project and store identity before export, verifies the
published file against the export hashes, sizes, identity and logical inventory,
then checks that the selected live store has not been replaced. Only then does it
write the verified success receipt. Concurrent new store records can arrive
after the copied SQLite state. Backup health does not claim to include those
later records or workspace changes that the capture process has not saved.

Capture and backup operations are separate. Keep the existing capture process
running to preserve selected files and decisions, and run backups to preserve
the resulting store. An active timer without successful backup-health evidence
does not establish protection.

## Lock, receipt and interruption behavior

Two owner-private sidecars sit beside the selected store:

- `<store>.backup.lock` holds the cooperating operating-system file lock.
- `<store>.backup.status.json` holds the current attempt and the most recent
  verified success, each with its operation, configuration and store identities.

The lock is scoped to the store path, so different backup configurations pointing
to the same store serialize their cycles. A second active cycle fails without
changing the active operation's receipt. Closing the file descriptor or process
exit releases the lock; the lock file itself is not deleted. Status probes the
actual lock instead of treating a stored process number as proof of liveness.
This is a cooperating-process lock on a trusted filesystem, not protection
against a hostile process running as the same user.

Status is replaced atomically and flushed. It is bounded at 64 KiB and stores
one current attempt plus one historical verified success. There is no growing
application event log. Sidecars must be regular, singly linked files owned by
the current user without group or other access. Insecure or malformed sidecars
fail closed and are not silently replaced or repaired.

A failed attempt preserves the last verified receipt. Health still reports
`last_backup_failed` so an older successful backup cannot conceal a new failure.
A terminated process can leave phase `running`; when the lock is no longer held,
status marks the attempt interrupted and health reports `backup_interrupted`.
During a live new attempt, a recent valid historical success can still satisfy
the backup freshness check.

An interruption or receipt-write failure can occur after publication. The final
backup file may exist even though success was never recorded. Error receipts
distinguish an unestablished outcome, publication without established success,
and a verified artifact whose success receipt could not be completed. Inspect
the attempted path and use `backup-verify` before relying on such an artifact.
The next cycle uses a fresh name; it does not overwrite or delete that file.
Failure while saving the error receipt is reported explicitly. No system can
write durable interruption evidence while its storage is unavailable.

Configuration changes invalidate the current configuration match. Store
replacement invalidates the identity match. A subsequent successful cycle under
the selected configuration establishes new evidence. Old files and earlier
receipts are not proof of the new store's protection. Receipt metadata and
checksums are not signatures against an actor who can replace both evidence and
archive; the trusted filesystem and encryption boundaries still apply.

## Operating bounds

The configured timeout is one cooperative budget shared by export and published
readback. Deadline checks cannot interrupt a blocked kernel call or force a
filesystem to respond. Opening the store and publishing status also require
filesystem access. Use an external supervisor for a hard process limit, with
enough time for normal completion and durable receipt publication.

Existing format bounds remain: a copied SQLite database of at most 512 MiB and
at most 100,000 records per checked table. Every health check rereads and verifies
the full selected backup; it is intentionally more expensive than status.
Allow staging capacity for the database copy, archive, optional encrypted copy
and the published-file verification pass. Encrypted verification uses private
temporary plaintext. A hard termination can leave private staging files; their
inspection and removal is an operator task.

There is no archive retention or deletion automation. Repeated full backups grow
the destination until an operator applies a separate retention policy. Monitor
the destination's available capacity as well as the live store's capacity, and
keep enough space for a new full backup and verification. A health check validates
one recorded file, not all older files or provider retention. Do not delete the
only independently verified recoverable copy or its key.

## Example systemd user timer

The example files are
`deploy/continuity-checkpoint-backup.service.example` and
`deploy/continuity-checkpoint-backup.timer.example`. Replace their absolute
executable and configuration paths, save them as `.service` and `.timer` in the
intended user's unit directory, and validate them on that host before enabling
the timer. The template's five-minute calendar schedule is paired with the
default fifteen-minute maximum backup age.

The service performs one cycle and exits. The timer activates that service; an
already active matching service is not started a second time. `Persistent=true`
can cause one catch-up activation when the timer resumes after a missed calendar
event. It does not reconstruct every missed backup or run while the host is
offline. User-manager lifetime, log retention and the destination mount must be
qualified on the actual host.

The example's 120-second service start timeout should exceed the configured
60-second cooperative budget. Increase the external limit when increasing the
configured budget. The service deliberately does not use `RemainAfterExit`: a
completed oneshot service should become inactive so later timer events can run.
Journal retention belongs to the host's logging configuration; this utility does
not add an unbounded sidecar log.

After installation, observe at least one real timer activation, run backup-health,
and restore a retained copy into a fresh store and workspace. Record those
results in the host qualification evidence. Merely installing these templates
does not complete that qualification or prove remote recovery.

## Primary documentation consulted

- [Python 3.12 flock](https://docs.python.org/3.12/library/fcntl.html#fcntl.flock)
- [Python 3.12 file descriptors, fsync and replacement](https://docs.python.org/3.12/library/os.html)
- [systemd timer behavior and persistence](https://www.freedesktop.org/software/systemd/man/latest/systemd.timer.html)
- [systemd oneshot service behavior](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)

Checked 30 November 2026. Local tests exercise backup verification, refusal to
overwrite, shared deadlines, malformed sidecars, store replacement, encryption,
and forced process termination. They do not simulate power loss, disconnected
devices, remote retention or recovery of an unavailable encryption key.
