# Automatic local capture

The project runner performs explicit file selection, waits for a quiet window,
captures and verifies a checkpoint, and writes an operational receipt. It does
not establish remote backup durability. Use a separate verified backup workflow
to protect against loss of the source host and its checkpoint store.

## Configuration

```json
{
  "format_version": 1,
  "project": "my-project",
  "workspace": "./application",
  "store": "./checkpoints/application.sqlite3",
  "include": ["src", "tests", "pyproject.toml", "README.md"],
  "exclude": ["*.log", "tests/generated"],
  "interval_seconds": 60,
  "quiet_seconds": 1
}
```

Relative workspace and store paths resolve against the configuration file's
directory, regardless of the caller's working directory. The workspace and store
parent must already exist. The store must be outside the protected workspace,
must be initialized with the configured project name, and must have current
schema version 2 before capture. Save a requirements state before the first
capture. Missing stores are not implicitly created by the runner.

The `include` list contains literal relative file or directory roots, not globs.
No root means no implicit inclusion of the whole project. Missing selected roots,
unsafe paths, unknown configuration keys, invalid intervals and malformed JSON
are rejected. The configuration file must be a regular file and at most 64 KiB.

Exclude patterns use Python `fnmatchcase` against relative paths. `/` is not
special to this matcher: `*.log` also matches `src/application.log`. A matching
directory is pruned without enumerating its descendants. These rules are not
Git ignore syntax. Patterns cannot contain path traversal or an absolute path.

The runner also excludes common credential and generated paths by default:
VCS metadata, `.ssh`, `.aws`, `.azure`, `.gnupg`, `.config`, dependency/cache
directories, `.env` variants, `.envrc`, `.npmrc`, `.pypirc`, common private-key
filenames, and `*.pem`, `*.key`, `*.p12`, `*.pfx`, `credentials*.json` and
`secrets*.json`. The default policy also excludes matching template filenames.

This is a filename policy, not secret detection. A token in an ordinary source
file can still be captured. Review selected contents before transmitting a store
or backup. The receipt reports matched excluded paths, reasons and truncation.
Excluded counts refer to matched files or pruned directory entries; the runner
does not claim to count every unenumerated descendant.
The displayed exclusion list is capped at 1,000 entries and 256 KiB of entry
content; a truncation flag distinguishes a partial list from a complete one.

Directory roots expand into an exact regular-file allowlist before capture. The
snapshot function therefore cannot recursively capture a newly appeared secret
file during the interval between selection and capture. Empty directories without
a selected file are omitted in automatic mode; manual snapshots support them.
Selected symlinks and special files fail instead of being followed. Excluded
symlinks are not traversed.

## Run behavior

`capture --config FILE` performs one cycle. `watch --config FILE` repeats with the
configured interval after each completed cycle; `--max-cycles N` bounds the run.
Configuration is loaded when the runner starts. Restart it after a configuration
change. `status --config FILE` reports whether its saved configuration hash matches
the supplied current configuration.

Every cycle checks file metadata and the selected inventory before and after the
quiet window. It also rechecks selection after capture. Ordinary changes are
reported as `deferred`, and the watcher retries next interval. A source change
during capture can leave a verified checkpoint of captured bytes, but it is not
reported as current workspace coverage. Quiet-window and metadata checks do not
freeze writers or guarantee a filesystem-wide point-in-time snapshot.

When source bytes, file permission bits, selected directories and state revision
match the latest verified checkpoint, capture returns `unchanged`. No extra
snapshot is created merely because file timestamps changed. Updated requirements
produce a new source checkpoint reference even when the source bytes are identical.
Corruption in the latest checkpoint is surfaced instead of silently bypassed.

An advisory OS `flock` serializes cooperating runners for each store. A second
runner fails without replacing the active runner's receipt. The lock is released
when its file descriptor closes or its process exits; the lock pathname is not
deleted. Manual database operations remain serialized through SQLite transactions.

`SIGTERM` and `SIGINT` request a graceful stop. A quiet wait or interval wait ends
promptly. If a checkpoint transaction is already in progress, the runner finishes
or reports that operation before stopping. A forced process kill can leave a
capturing/waiting status record, but `status` checks the actual OS lock and marks
that record interrupted when no runner owns the lock.

## Operational receipts

The store has three sidecar paths outside the protected workspace:

- `<store>.runner.lock`: OS process lock.
- `<store>.runner.status.json`: atomically replaced, flushed latest status.
- `<store>.runner.events.jsonl`: flushed operational events, rotated at 4 MiB
  with one previous segment retained.

These files are private to their owner. Symlinks, hard links and nonregular
metadata files are rejected. A crash can leave an incomplete final JSONL line;
the separately atomic status file and transactional checkpoint store remain the
sources used for recovery. Operational log rotation is bounded and is not an
append-only audit history. Requirement and action histories remain in the store.

Successful receipts include the unique store identity, snapshot ID and sequence,
state revision, manifest checksum, selected file counts and the action-event high
water mark observed during verification. A new database at the same path with the
same project name does not inherit the previous database's success status.

The `last_verified` record is explicitly historical. A current deferred/error
record does not claim that the latest edits are saved. `status` does not rescan
the workspace. If receipt persistence fails after a checkpoint commits, the
command reports the uncertainty and directs the caller to inspect the store;
it does not report success from a missing receipt.

## Relevant documentation

- [Python 3.12 fcntl](https://docs.python.org/3.12/library/fcntl.html)
- [Python 3.12 signal](https://docs.python.org/3.12/library/signal.html)
- [Python 3.12 fnmatch](https://docs.python.org/3.12/library/fnmatch.html)
- [Python 3.12 os](https://docs.python.org/3.12/library/os.html)

APIs checked 30 November 2026. Tests exercise local Linux process behavior;
network filesystem locking and sudden power loss are outside those measurements.
