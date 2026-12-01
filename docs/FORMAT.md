# Store, API and command formats — 0.2.1

This contract describes the implemented Linux utility. It requires Python 3.12
or newer and trusted local filesystem directories. The core has no mandatory
third-party runtime dependency. Authenticated backup encryption uses the optional
`cryptography>=50.0.0,<51` dependency; version 50.0.0 was exercised. The utility
does not call a model or recover an inaccessible conversation.

## Version layers and compatibility

| Layer | Current value | Meaning |
|---|---|---|
| Package | `0.2.1` | Public technical preview; distinct from unchanged data versions |
| SQLite `application_id` | `1128483664` | Store application identity |
| SQLite `user_version` and `meta.format_version` | `2` and text `"2"` | Store schema version |
| Snapshot manifest `format_version` | `1` | File/state manifest format; unchanged by the schema upgrade |
| Backup manifest `version` | `1` | Complete-store archive format |
| Project configuration and runner status `format_version` | `1` | Local configuration and receipts |

One project occupies one SQLite store. New stores have a random UUID expressed
as 32 lowercase hexadecimal characters in `meta.store_id`. New snapshot
manifests, backup inventories and runner receipts carry that identity. Importing
a backup preserves it. A project name alone is not a unique store identity.

Version 1 stores remain readable and exportable. Normal writes require explicit
migration. Migration first publishes a new verified complete-store backup, checks
that the live logical inventory still matches under its write lock, upgrades the
schema, and verifies the result in the same transaction. Failure rolls back the
schema and metadata changes; the pre-upgrade backup remains available. Opening a
store never silently upgrades it. Unsupported versions, altered schema objects,
mismatched metadata and invalid store identities are rejected.

## Database contract

`Store(path)` opens an existing store and never creates a missing file.
`Store.initialize(path, project)` creates a new private store and refuses an
existing path. Both support context managers. A store exposes `.conn`, `.path`,
`.project`, `.schema_version` and `.store_id`; the last is `None` for an ordinary
legacy version 1 store.

Schema version 2 uses these application tables and explicit index:

```sql
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE states(
    revision INTEGER PRIMARY KEY CHECK(revision > 0),
    created_utc TEXT NOT NULL, data_json TEXT NOT NULL, sha256 TEXT NOT NULL);
CREATE TABLE blobs(
    sha256 TEXT PRIMARY KEY, size INTEGER NOT NULL CHECK(size >= 0),
    data BLOB NOT NULL CHECK(length(data) = size));
CREATE TABLE snapshots(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE, created_utc TEXT NOT NULL,
    state_revision INTEGER NOT NULL REFERENCES states(revision),
    manifest_json TEXT NOT NULL, manifest_sha256 TEXT NOT NULL);
CREATE TABLE actions(
    key TEXT PRIMARY KEY, created_utc TEXT NOT NULL,
    intent_json TEXT NOT NULL, intent_sha256 TEXT NOT NULL);
CREATE TABLE action_events(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    action_key TEXT NOT NULL REFERENCES actions(key),
    kind TEXT NOT NULL CHECK(kind IN ('attempted','confirmed')),
    created_utc TEXT NOT NULL, receipt_json TEXT, receipt_sha256 TEXT);
CREATE INDEX action_events_by_key ON action_events(action_key, seq);
```

SQLite also creates the indexes and sequence table implied by this DDL. Validation
compares the complete expected schema, including those objects. Additional tables,
columns, views, triggers or indexes are unsupported. Metadata includes `project`,
`format_version`, `created_utc` and, for version 2, `store_id`. Migration adds
its timestamp and the pre-upgrade backup checksum.

The latest version 2 snapshot has the greatest explicit `seq`, not the greatest
timestamp. Gaps after retention are valid. Version 1 used an implicit rowid with a
text primary key. Migration copies its currently observed row order into explicit
sequence numbers; it cannot reconstruct an order already changed by another tool.

Connections enforce foreign keys, DELETE journaling, synchronous EXTRA,
`trusted_schema=OFF` and the available SQLite defensive setting. Store paths
must not use symlinks. Trusted directories and compatible local locking/sync
semantics remain required.

`store.transaction()` explicitly begins IMMEDIATE and commits or rolls back;
write transactions must not nest. `store.read_transaction()` provides one coherent
read view and composes with an existing transaction. Migration-only
`allow_legacy=True` is not a general compatibility write mode. The ordinary
connection lock timeout is five seconds.

`canonical(value)` emits deterministic JSON with sorted keys and compact
separators; it rejects non-JSON values and nonfinite numbers. `digest(bytes)`
is hexadecimal SHA-256. `utcnow()` emits timezone-aware UTC.
`CheckpointError` describes validation, integrity and recovery conditions.
Stored hashes detect mismatches; they are not signatures against a writer able
to replace both data and hashes.

## Requirements and action ledger

`save_state(store, state, expected_revision=N)` requires the current revision,
using zero for the initial save. Revisions are contiguous positive integers.
`load_state(store, revision=None)` verifies the entire saved state history and
returns the requested or latest revision. Both return `revision`, `sha256`,
`created_utc` and `state`.

The state has exactly these fields:

```json
{
  "goal": "Nonempty goal",
  "requirements": [
    {"id": "R1", "text": "Requirement", "status": "active", "superseded_by": null}
  ],
  "decisions": [{"id": "D1", "text": "Decision"}],
  "next_steps": ["Next step"],
  "unknowns": ["Unresolved question"]
}
```

Requirement and decision IDs/text cannot be removed or rewritten. Requirements
can become `superseded` with an explicit valid replacement ID; the graph must be
acyclic and terminate in an active requirement. A superseded item cannot be
reactivated or redirected. Goal, next steps and unknowns may change. These are
structural/history checks, not semantic contradiction detection or enforcement
of model behavior. Ledger JSON has a 2 MiB limit and maximum nesting depth 64.

`begin_action(store, key, intent)` records an attempt before the caller performs
an external operation. Intent is a nonempty JSON object. Repeating the same key
and intent returns the existing record; a different intent conflicts.
`new_attempt_recorded` is true only for the invocation inserting the attempt,
false for repeated begins, and absent from list/confirm results.

`confirm_action(store, key, receipt)` requires a known attempt and a receipt
containing nonempty `external_id`, timezone-aware ISO `observed_at`,
`verification` equal to `service_readback` or `operation_response`, and a
`result` JSON object. Identical confirmation is idempotent; different confirmation
fails. `list_actions(store)` validates and lists current records in key order.

Unconfirmed actions are `uncertain` with disposition `reconcile_before_retry`.
Confirmed actions have disposition `do_not_repeat`. There is no automatic
negative-confirmation, cancellation or retry transition. Supplied receipts are
not independently authenticated. External effects and local commits do not share
a transaction.

## Workspace snapshots

`create_snapshot(store, workspace, includes, deduplicate=False)` requires saved
state and nonempty explicit relative includes. Directories recurse. File content
is read into bounded memory; blobs and manifest commit together. The store must
be outside the workspace.

New manifest fields are:

```text
format_version: 1
id, project, store_id, created_utc
state_revision, state_sha256
files: [{path, sha256, size, mode}]
directories: [relative path]
includes: [explicit input path]
```

Legacy manifests without `store_id` remain readable; a present identity must
match the store. Files and required ancestor directories are represented. Direct
snapshot calls can preserve empty directories. File modes preserve permission
bits `0777`; ownership, timestamps, ACLs, extended attributes, hardlink
relationships and sparse allocation are not preserved.

Paths cannot be absolute, traverse parents, contain empty/dot components,
backslashes, colons, control characters or invalid Unicode. Symlinks and special
files are rejected. Capture compares metadata and inventories around reads;
detected changes raise `SnapshotChanged`. Writers are not frozen, so this does
not provide an atomic multi-file view of a running application.

With `deduplicate=True`, the previous snapshot is verified and reused if project,
state revision/hash, file records and directories are unchanged. Equivalent
changed include arguments alone do not create a new snapshot. Manual `snapshot`
creates a new snapshot by default; the runner enables deduplication.

`verify_snapshot(store, snapshot_id=None)` checks the selected manifest, its
state history and referenced bytes and returns `verified`, `manifest`,
`file_count`, `byte_count` and `manifest_sha256`. Omitting the ID means latest.
It does not verify all other snapshots or unreferenced blobs.

`restore_snapshot(store, snapshot_id, target)` verifies before/after writing,
flushes staged files/directories and publishes a complete new directory with
Linux atomic no-replace rename. The target must be absent, including empty
directories and dangling symlinks; its parent must exist and be trusted.
Unsupported publication semantics fail. Failure syncing the parent after
publication explicitly requires inspection before retrying. Abrupt termination
can leave private staging data.

## Complete backup and maintenance

Public backup functions are:

- `generate_backup_key(path)`
- `export_backup(store, target, key_path=None, timeout=30.0)`
- `verify_backup(path, key_path=None, timeout=30.0)`
- `import_backup(path, target, key_path=None, timeout=30.0)`

Export uses SQLite's online backup API, verifies the copied full store and
publishes an immutable new file. Import restores a complete store to an absent
path; workspace restoration is separate. [BACKUP_FORMAT.md](BACKUP_FORMAT.md)
specifies the archive, authenticated encryption and publication formats.

Receipts bind the copied database's SHA-256 and byte length to project, schema
version, store ID, counts, latest state/snapshot, ordered logical fingerprint and
snapshot/state/action-event high-water marks. They identify the exported database
view; later source writes are not silently included.

`verify_store(store, timeout=30.0)` validates schema, SQLite integrity and foreign
keys, every retained state/action/snapshot and all blobs in one read view,
including older snapshots and unreferenced blobs. Its logical fingerprint binds
validated payload hashes and metadata in deterministic order.

`migrate_store(store, backup_path, key_path=None, timeout=30.0)` performs the
version 1 upgrade. `prune_snapshots(store, keep_latest, backup_path=None,
key_path=None, apply=False, timeout=30.0)` plans without changes by default.
Applying a nonempty plan requires a new verified full backup and an exact live
logical-inventory match under the write lock. It retains at least one newest
snapshot, all state/action history and all referenced blobs. Deletion and
post-validation share a transaction. Retention does not shrink the database,
securely erase data or run on a schedule.

## Automatic capture and operational receipts

Configuration requires `format_version: 1`, `project`, `workspace`, `store`
and a nonempty `include` array. Optional fields are `exclude`,
`interval_seconds` (default 60, range 1–86400) and `quiet_seconds` (default 1,
range 0–60). Unknown/duplicate keys fail. Relative workspace/store locations
resolve against the configuration file, never the caller's directory. Normalized
configuration has a SHA-256 identity.

Selection applies built-in sensitive/generated filename exclusions and configured
relative patterns, then captures exact regular-file paths. It does not scan
contents for secrets. Automatic capture requires at least one selected regular
file and does not retain directories without selected files. Exclusion receipts
disclose truncated reporting and count pruned directory entries without claiming
to inspect their descendants.

`run_once(config)` and `watch(config, ...)` serialize cooperating runners with
an OS file lock. They compare selection around a quiet window and after capture,
verify the resulting checkpoint and write bounded private status/events.
Ordinary source changes yield `deferred`; permanent errors stop the watcher.
A committed snapshot with a later receipt error is not reported as proof that
nothing committed. Watch handles SIGTERM/SIGINT and supports a bounded cycle count.

`runner_status(config)` observes lock activity and receipts, not current source
bytes. `assess_health(config, *, max_age=None, require_running=False,
min_free_bytes=None, max_database_bytes=None, max_table_records=None)` checks
identity, configuration, recorded failures, age, saved checkpoint integrity and
newer state revisions. Default maximum age is twice the interval plus quiet time
plus 30 seconds. Capacity checks add default warning thresholds of 512 MiB free
space, 429,496,729 database bytes and 80,000 records per checked table. Capacity
observations inspect at most 100,001 rows per table and label counts reaching
that bound as lower bounds. `assess_capacity(store, ...)` exposes the same
capacity checks for an already opened store. See the thresholds and boundary
rules in [OPERATIONS.md](OPERATIONS.md).
Health does not recapture source or verify a remote backup.
See [AUTOMATIC_CAPTURE.md](AUTOMATIC_CAPTURE.md).

## Scheduled backup operations

`load_backup_config(path)` loads a separate strict JSON configuration for one
project/store/destination and an optional encryption-key path.
`run_backup_cycle(config)` serializes cooperating cycles per store, exports to a
unique new path, re-verifies the published artifact and persists a success
receipt. A failed attempt preserves historical success without claiming the
attempt succeeded. `backup_status(config)` reports receipt/configuration/store
identity and observed lock activity. `assess_backup_health(config, *, max_age=None)`
checks the recorded exact artifact, failures, interruption and age. Health does
not infer remote retention or coverage of store records written after export.
The configuration, bounded status format, failure behavior and scheduler setup
are documented in [BACKUP_OPERATIONS.md](BACKUP_OPERATIONS.md).

## Current resource limits

| Resource | Implemented bound |
|---|---|
| Regular file | 64 MiB |
| File content per snapshot | 256 MiB |
| Snapshot files plus directories | 10,000 entries |
| Relative path | 64 components; 255 UTF-8 bytes per component |
| State/intent/receipt JSON | 2 MiB; nesting depth 64 |
| Project configuration | 64 KiB; at most 256 exclusion patterns |
| Automatic traversal | 50,000 visited entries; snapshot limits still apply |
| Reported exclusions | 1,000 entries and 256 KiB of serialized entries |
| Runner status/event file | 4 MiB per file; bounded event rotation |
| Backup-cycle configuration/status | 64 KiB each |
| Backup-cycle timeout | Default 60 seconds; range 1–3600 seconds shared by export/readback |
| Backup database | 512 MiB |
| Full-store verification records | 100,000 each in states, snapshots, blobs, actions and action_events |
| Backup manifest | 64 KiB |
| Plain archive | Database cap plus 128 KiB |
| Encrypted archive | Plain archive cap plus 44 bytes |
| Backup/maintenance timeout | Default 30 seconds; range 0.1–3600 seconds |

These are rejection bounds, not throughput or memory guarantees. Full validation
may read historical content repeatedly. Timeouts are cooperative; they cannot
force an operating-system storage call to return. Capture holds a write
transaction while reading source and may contend with state/action writers.
Database size and free space need monitoring before backup limits are reached.

## Command-line contract

The installed `continuity-checkpoint` entry point and
`python -m continuity_checkpoint` dispatch the same commands. Store commands
require `--store PATH` before the subcommand:

```text
init --project NAME
state --file FILE --expected-revision N
snapshot --workspace PATH --include PATH [--include PATH ...]
verify [--snapshot ID]
restore --snapshot ID --target PATH
resume [--snapshot ID]
action-begin --key KEY --intent FILE
action-confirm --key KEY --receipt FILE
actions
verify-store [--timeout SECONDS]
backup-export --target PATH [--key-file KEY] [--timeout SECONDS]
migrate --backup PATH [--key-file KEY] [--timeout SECONDS]
prune --keep-latest N [--apply --backup PATH] [--key-file KEY] [--timeout SECONDS]
```

These commands select inputs independently and reject an extra `--store`:

```text
backup-keygen --target PATH
backup-verify --file PATH [--key-file KEY] [--timeout SECONDS]
backup-import --file PATH --target PATH [--key-file KEY] [--timeout SECONDS]
capture --config PATH
watch --config PATH [--max-cycles N]
status --config PATH
health --config PATH [--max-age SECONDS] [--require-running] [--min-free-bytes N] [--max-database-bytes N] [--max-table-records N]
backup-cycle --config PATH
backup-status --config PATH
backup-health --config PATH [--max-age SECONDS]
```

Ordinary results are JSON stdout; watch emits JSON lines and a final summary.
Operational errors are JSON stderr with exit 2; failed capture/health coverage can
return 3; interruption outside the watch signal handler returns 130. Success is
zero. Help and version output are text.

`resume` combines the verified selected snapshot, its associated state, latest
state and current action ledger in one read view, explicitly reporting stale
snapshot-state association. It does not establish current workspace freshness
or retrieve missing chat history. See [OPERATIONS.md](OPERATIONS.md).
