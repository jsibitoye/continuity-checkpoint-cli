# Qualify a deployment host

`scripts/qualify_host.py` produces machine-readable observations from the machine,
Python interpreter and filesystem where it actually runs. It exercises a small
synthetic recovery fixture under a directory selected by the operator. It does
not install software, create a real project store, enable a service, call an
external service or alter the protected project's data.

A passing report means the required probes requested in that invocation passed.
It always records `production_readiness: "not_determined"`: a short filesystem
probe cannot establish ongoing supervision, backup cadence, recovery after a
reboot, remote retention or the protected application's correctness.

## Use the installed release

Install the tested wheel with the intended runtime and retain the matching
release evidence. Copy the qualification script from that same source revision.
Run it with the **installed virtual environment's Python**, from a directory
outside the source checkout:

```bash
/persistent/continuity-venv/bin/python -I /downloads/continuity_checkpoint/scripts/qualify_host.py \
  --test-parent /persistent/checkpoints \
  --expected-version 0.2.1 \
  --project-config /persistent/config/project.json \
  --unit continuity-checkpoint.service \
  --with-encryption \
  --output /persistent/qualification/host-001.json
```

Replace all paths and the expected version with the deployment's actual values.
The test parent and report parent must already exist. Paths to those parents must
be absolute, contain no traversal and use no symlink components. The script
creates a private temporary subdirectory under the test parent and removes only
that subdirectory. Use the same filesystem intended for the checkpoint store.
When source/restoration and store paths use different filesystems, qualify each
filesystem separately; one selected test parent does not validate other mounts.

Default mode does not add the source checkout to Python's import path. It records
the Python executable, imported package version and module location, and checks
that the imported module agrees with installed distribution metadata. A module
loaded from the script's source checkout cannot pass installed mode, even when
an editable distribution has matching version metadata. The console-entry path
and its existence are recorded; fixture operations use public package APIs with
the selected interpreter. The separate release gate tests the console entry point.

`--expected-version` rejects a different imported version before creating the
fixture. It does not independently authenticate the package or source revision;
retain and check the tested wheel/source digests from the release record.

For local engineering only, use `--source-checkout`. This explicitly loads this
script's checkout and labels the result `requested_mode: "source_checkout"` with
`distribution_verified: false`. It is useful for development acceptance and is
not evidence that an installed distribution on another host works.

## What is exercised

| Observation | Actual operation |
| --- | --- |
| Platform/runtime | Records Linux, Python, SQLite and the imported package/interpreter identity |
| Filesystem capacity | Observes free/total bytes and device identity at the selected test parent |
| Flush operations | Writes a fixture file and calls file and directory `fsync` |
| Process locking | A separate Python process cannot obtain a held `flock`, then obtains it after release |
| SQLite serialization | Rejects a second immediate writer while the fixture store holds a transaction |
| Source capture | Captures a UTF-8 fixture, binary data, executable permissions and an empty directory |
| Complete plaintext recovery | Exports and reads back a complete backup, removes the fixture's original source/store, imports and restores into new paths |
| Optional encrypted recovery | Repeats recovery using a newly generated disposable key when `--with-encryption` is selected |
| No-overwrite restoration | Refuses a second restore into an existing fixture target and verifies existing contents remain intact |
| Cleanup | Removes the private fixture directory after normal completion; exceptions also trigger temporary-directory cleanup |
| Optional deployment configuration | Validates the supplied configuration, source selection metadata, supported store schema/project identity and an existing requirement revision |
| Optional supervisor | Reads selected current properties from `systemctl --user show`; no lifecycle command is run |

Encryption uses a generated key inside the disposable fixture. No production key
is read, printed or retained. When encryption was not requested, its result is
`not_applicable`. When requested but the optional dependency is missing, the
probe fails; it is not silently skipped.

The actual configured store is opened with SQLite `mode=ro` and `query_only=ON`.
Source selection reads directory/file metadata, not file contents. This observes
configuration and identity without capturing new source or modifying state. It
does not verify the complete real store or application; use `verify-store` and
the project's acceptance procedure for those duties. A changed selection,
unsupported schema, missing requirements or project mismatch fails that check.

The supervisor name must be one literal, bounded `.service` or `.timer` unit.
Paths, wildcards, leading options and spaces are rejected. An explicitly requested
unit passes its observation only when `systemctl` succeeds and reports it loaded
and active. The report retains `SubState` and `UnitFileState`; active does not
mean enabled at boot, continuously running or successfully restarted. An absent
binary, inaccessible user manager or inactive requested unit fails. Omitting
`--unit` records `not_applicable` and makes no claim about manager activity.

## Capacity, deadlines and output

The default minimum free-space threshold is 16 MiB for this small fixture.
`--minimum-free-bytes N` sets a different nonnegative threshold. This value is
neither a workload-sizing recommendation nor a reservation. The filesystem may
change after observation; quota behavior and full-capacity operation are not
simulated. The script never intentionally fills a disk.

`--probe-timeout` defaults to 15 seconds and accepts a finite value greater than
zero and no larger than 120 seconds. It applies to each subprocess and existing
backup API's cooperative timeout. It is not a single wall-clock deadline for the
whole report, and it cannot promise to preempt a kernel call blocked on storage.

The command writes JSON to stdout. When `--output` is provided it also publishes
an owner-only JSON report through a new path; it refuses an existing path and
never overwrites a prior report. Use a unique filename for each observation.
The report contains timestamps, individual required/optional checks, observed
values and limits. Results use exactly `pass`, `fail` or `not_applicable`.

| Exit code | Meaning |
| --- | --- |
| `0` | All required probes requested in this invocation passed |
| `3` | At least one required probe failed; inspect the JSON report |
| `2` | Invalid command options or report-publication error; validation/publication errors are JSON on stderr, while argument-parser errors use its usage text |

An invalid test parent or failed runtime import is a failed probe (`3`); an
invalid output path is a publication/input error (`2`).

If a fixture step fails, `local_probe_completion` records the exception class and
bounded error text. A crash or forced termination can leave the private fixture
behind. Remove such a directory only after identifying it as this probe's own
disposable data; no broad directory cleanup command is part of this script.

## Evidence still needed for production

Run this command on the intended persistent host and preserve its report with
the release digest. A development runtime passing these probes establishes only
that development-runtime observation. Then separately observe the actual
service's stop/start/restart and user-manager lifecycle, disk/health monitoring,
alert delivery, scheduled backup/transfer behavior, independent key recovery and
an exact-version restore on a clean host. Run the protected application's own
acceptance tests after recovery. Physical power loss and remote/network-filesystem
locking guarantees are not established by this fixture.

## Primary documentation

Implementation references checked 30 November 2026:

- [Python 3.12 tempfile](https://docs.python.org/3.12/library/tempfile.html)
- [Python 3.12 fcntl](https://docs.python.org/3.12/library/fcntl.html)
- [Python 3.12 shutil](https://docs.python.org/3.12/library/shutil.html)
- [Python 3.12 subprocess](https://docs.python.org/3.12/library/subprocess.html)
- [Python 3.12 sqlite3](https://docs.python.org/3.12/library/sqlite3.html)
- [systemctl](https://www.freedesktop.org/software/systemd/man/latest/systemctl.html)

The report uses actual returned outcomes; the documentation describes API
semantics and is not a substitute for deployment evidence.
