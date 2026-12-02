# Continuity Checkpoint CLI

A Linux command-line utility for preserving selected project files, explicit
requirements, decisions and external-action records, then recovering them from
verified checkpoints.

Created by Joshua Seyi Ibitoye (`jsibitoye`) with ChatGPT assistance. This is an
independent utility. It does not modify hosted ChatGPT or recover uncaptured conversations.

**Public technical preview:** release tag `v0.2.1-preview.1`, runtime version
`0.2.1`. No open-source or general reuse license has been selected; see
[LICENSE](LICENSE). The independent-project pilot and three-version verification passed;
[read the measured result](docs/PILOT_REPORT.md). The release assets have their own
exact-commit verification manifest and checksums.

## Technical contribution and incident evidence

[Read the public review dossier](docs/review/README.md) for the proposed
continuation contract, retained incident observation, requested-evidence status
and attribution request. The dossier distinguishes the hosted incident report
from this independent utility's measured recovery results.

## What it preserves

- Selected file bytes and permission bits, verified before restoration.
- Immutable requirement and decision revisions, including explicit supersession.
- External-action intent, uncertain outcomes and supplied confirmation receipts.
- Complete retained store contents in verifiable backups, optionally encrypted.
- A continuation packet combining source state, current requirements and actions.

Repeated capture, backup scheduling, health checks and host probes are included.
An optional [session adapter](docs/SESSION_ADAPTER.md) integrates with specific
authorized tools in an active ChatGPT environment.

## Requirements

Linux, Python 3.12 or newer, SQLite support, and a trusted local filesystem with
advisory locks, hard links and Linux `renameat2(RENAME_NOREPLACE)` support.
Windows, macOS and a live store on a network filesystem are outside this preview's
supported scope. Git is required for handoff and session operations.

The base Python runtime has no third-party dependencies. Encrypted backups
require the optional `cryptography>=50.0.0,<51` dependency. Node is needed for
JavaScript contract tests, not for the local CLI.

## Install a verified preview

Use these commands after the public tag exists and its exact commit has passed
the published release checks. Check [Releases](https://github.com/jsibitoye/continuity-checkpoint-cli/releases)
and [Actions](https://github.com/jsibitoye/continuity-checkpoint-cli/actions).
A version string or workflow file alone is not verification.

```sh
git clone --branch v0.2.1-preview.1 --depth 1 \
  https://github.com/jsibitoye/continuity-checkpoint-cli.git
cd continuity-checkpoint-cli
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
continuity-checkpoint --version
continuity-checkpoint --help
```

For encrypted backups, install from the same verified checkout:

```sh
python -m pip install '.[encryption]'
```

No PyPI publication is implied. A built wheel may instead be installed from a
published release after checking its checksum and source identity.

## Disposable capture and recovery example

Run with the installed command available. This uses synthetic data and a
**plaintext** backup. Temporary files demonstrate the mechanism; they do not
provide durable or independent storage.

```sh
demo_dir="$(mktemp -d)"
mkdir "$demo_dir/work"
printf 'checkpoint example\n' > "$demo_dir/work/note.txt"
cat > "$demo_dir/state.json" <<'JSON'
{
  "goal": "Recover the synthetic note.",
  "requirements": [],
  "decisions": [],
  "next_steps": ["Compare the recovered note with the original."],
  "unknowns": []
}
JSON

continuity-checkpoint --store "$demo_dir/store.sqlite3" init --project demo
continuity-checkpoint --store "$demo_dir/store.sqlite3" state \
  --file "$demo_dir/state.json" --expected-revision 0
continuity-checkpoint --store "$demo_dir/store.sqlite3" snapshot \
  --workspace "$demo_dir/work" --include note.txt > "$demo_dir/snapshot.json"
continuity-checkpoint --store "$demo_dir/store.sqlite3" backup-export \
  --target "$demo_dir/demo.ccbackup"

continuity-checkpoint backup-import \
  --file "$demo_dir/demo.ccbackup" --target "$demo_dir/recovered.sqlite3"
continuity-checkpoint --store "$demo_dir/recovered.sqlite3" verify-store
continuity-checkpoint --store "$demo_dir/recovered.sqlite3" resume

snapshot_id="$(python -c 'import json,sys; print(json.load(sys.stdin)["id"])' < "$demo_dir/snapshot.json")"
continuity-checkpoint --store "$demo_dir/recovered.sqlite3" restore \
  --snapshot "$snapshot_id" --target "$demo_dir/restored"
cmp "$demo_dir/work/note.txt" "$demo_dir/restored/note.txt"
```

Import and restoration require new destinations. Keep the store outside the
protected workspace. For real projects, select intended files, save actual
requirements, transfer verified backups to independent storage and test recovery
with the application's own acceptance checks.

For encryption, generate a key with `backup-keygen --target PATH`, then supply
`--key-file PATH` to export, verification and import. Retain a separately
recoverable key; losing it prevents encrypted-backup recovery.

## Limits that affect recovery

Only successfully captured selections can be restored. Quiet-period capture
does not freeze concurrent writers or infer unsaved edits. The live SQLite store
is plaintext even when exported backups are encrypted.

Snapshots are bounded to 64 MiB per file, 256 MiB of selected bytes and 10,000
entries. Complete-store backup limits include a 512 MiB database and 100,000
records per checked table. Restoration does not preserve ownership, timestamps,
ACLs, extended attributes, directory modes or hard-link relationships.

Hashes check consistency, not authenticity against an actor who can rewrite
both data and hashes. Recorded receipts are supplied evidence; adapters must
authenticate provider observations. There is no general exactly-once guarantee.
Reconcile uncertain operations before retrying.

A passing process-interruption test is not a power-loss test. A passing host
probe does not qualify unattended operation, alerts, independent key custody or
the protected application's correctness.

## Documentation

- [Formats and CLI contract](docs/FORMAT.md)
- [Capture operation](docs/AUTOMATIC_CAPTURE.md)
- [Backup format](docs/BACKUP_FORMAT.md) and [backup operation](docs/BACKUP_OPERATIONS.md)
- [Operations](docs/OPERATIONS.md) and [host qualification](docs/HOST_QUALIFICATION.md)
- [Session adapter](docs/SESSION_ADAPTER.md)
- [Acceptance gates](docs/PRIMARY_PRODUCTION_GATES.md)
- [Release process](docs/RELEASE_PROCESS.md)
- [Independent scheduler pilot](examples/pilots/heuristic_scheduler/README.md)
- [Continuation instructions](CONTINUE_HERE.md)

Only evidence tied to an exact public source commit and artifact establishes a
tested result. The independent-project pilot is a separate acceptance exercise;
its outcome must be recorded after execution.
