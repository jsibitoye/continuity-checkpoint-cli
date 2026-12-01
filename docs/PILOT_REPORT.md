# Independent project recovery: measured result

The controlled pilot passed on public commit
`1d255a5b6cfd8080294e08ff132702ee68cb5ac6` in
[workflow 46668619250](https://github.com/jsibitoye/continuity-checkpoint-cli/actions/runs/46668619250).
[Machine-readable evidence](evidence/INDEPENDENT_PROJECT_PILOT.json) preserves the
producer and consumer reports and the separate authenticated runner readback.

## What was exercised

The project was an isolated copy of the existing
[HeursticBinPackaging scheduler](https://github.com/jsibitoye/HeursticBinPackaging/tree/98c781f1b579b3606be784b69e817a36c9b22270):
six selected Python files totaling 5,587 bytes. The harness also captured its
acceptance script and source manifest. The upstream repository was not changed.

The original scheduler accepted a 21-minute task into a bin with capacity 20.
The pilot reproduced that behavior, saved a new requirement before changing
the code, added a narrow oversized-task guard in the isolated copy, and saved
the corrected version.

Four application tests ran against each version before capture and after
recovery. They checked a deterministic valid schedule and its invariants,
empty input, the exact-capacity boundary, and the version's expected oversized
task behavior. The valid workload produced bin loads 19 and 17.

| Recovered state | Baseline | Corrected |
|---|---:|---:|
| Snapshot source-state revision | 1 | 2 |
| Latest saved requirement revision | 2 | 2 |
| Selected files | 8 | 8 |
| Selected bytes | 12,397 | 12,547 |
| Restored hashes and permission modes | All matched | All matched |
| Application tests after recovery | 4 passed | 4 passed |
| Oversized task | Original invalid bin reproduced | Rejected with ValueError |
| Source snapshot stale against current requirements | Yes | No |

A passing baseline characterization does not mean its invalid bin meets the
new capacity requirement. The old files and newer requirement were both retained.
Both continuation packets correctly reported workspace freshness as
`not_checked`; the pilot makes no claim about uncaptured edits.

## Recovery and independent observations

The producer removed its disposable original workspace and store after creating
the complete encrypted test backup. The consumer's checkout workspace was
explicitly verified empty. It used only the transferred wheel, harness, backup
and separately transferred disposable key.

Authenticated job readback confirmed producer runner 1000000768 and consumer
runner 1000000769 in the same exact run/attempt/commit. The consumer restored both
snapshots and both requirement revisions and reran the project acceptance checks.

The test backup was 70,575 bytes. Preparation took 1.803489 seconds, including
source acquisition. The recovery invocation took 0.399193 seconds after download
and installation. These are timings for a small controlled fixture; they exclude
wheel construction, dependency installation and artifact transfer and do not
establish a recovery-time guarantee or a productivity improvement.

## Utility verification on that commit

| Python | Source tests | JavaScript bridge tests | Installed release checks |
|---|---:|---:|---:|
| 3.12.16 | 153 passed | 26 passed | 51 passed |
| 3.13.18 | 153 passed | 26 passed | 51 passed |
| 3.14.10 | 153 passed | 26 passed | 51 passed |

There were no failed, errored or skipped source tests. Bridge tests ran on
Node 24.23.0. The existing separate-job synthetic recovery also passed. The
publication job was correctly skipped for this branch run.

## Reproduce and interpret the result

See [the pilot instructions](../examples/pilots/heuristic_scheduler/README.md)
and its pinned source manifest. Every release run repeats the gates on the
tagged source and provides fresh reports. Permanent release evidence includes
the normalized reports, explicit per-file recovery records and authenticated
runner corroboration. Disposable transfer backups and keys are excluded.

This demonstrates recovery of an independently existing project's selected
files, requirement history and acceptance behavior across separate CI jobs.
It does not establish real user adoption, production deployment, actual hosted
ChatGPT workspace-loss recovery, unattended capture, independent key custody,
account-loss recovery or OpenAI acceptance. The public test key and backup were
within the same account, and the capacity change does not validate every possible
scheduler input.
