# Independent scheduler recovery pilot

This pilot uses an isolated copy of an existing project:
https://github.com/jsibitoye/HeursticBinPackaging/tree/98c781f1b579b3606be784b69e817a36c9b22270

It checks whether Continuity Checkpoint preserves two source versions, their
requirements and the application's behavior across separate CI jobs. A passing
workflow is evidence of a controlled technical recovery exercise. It is not
evidence of real user adoption, actual ChatGPT workspace loss, unattended capture,
independent account/key recovery, or an upstream product contribution being accepted.

## Inputs and source boundary

The source locator pins commit
98c781f1b579b3606be784b69e817a36c9b22270 and tree
71395699e83b74f2e284d714a7348774b224d91a. Only six Python source files, totaling
5,587 bytes, are fetched. The producer checks the exact commit/tree, every
selected Git blob and its byte count before execution. No Git history,
author emails, tracked bytecode, private operational store, customer data, or
real recovery key is copied.

The upstream project remains separately owned. This pilot does not grant a new
license to that project or change its repository. The original source is fetched
at execution time rather than vendored into this utility's source distribution.

## Application change and acceptance

The deterministic workload uses capacity 20 and durations T1=12, T2=8, T3=7,
T4=5, T5=4. T1/T2 and T3/T4 conflict. The expected schedule is
[[T1,T3],[T2,T4,T5]], with loads 19 and 17.

Four application tests cover that schedule and its invariants, empty input,
an exact-capacity task, and an oversized task. Baseline mode deliberately
reproduces the existing behavior: a 21-minute task becomes a bin despite
capacity 20. Passing baseline characterization does not mean that behavior
satisfies the capacity contract.

The isolated copy receives a narrow change that converts the task iterable to
a list and rejects any task exceeding capacity with ValueError before scheduling.
Fixed mode requires rejection and preservation of the valid-input results.
This does not establish complete input validation or optimal scheduling.

The producer adds its acceptance script and source manifest, so each captured
workspace contains eight selected files. The acceptance script is executable;
all eight file hashes, byte counts and permission modes must survive recovery.

## Recovery sequence

1. Install the exact built wheel and cryptography 50.0.0 in a dedicated Linux
   virtual environment.
2. Acquire and verify the pinned public source; execute baseline characterization.
3. Save state revision 1 and baseline snapshot S1.
4. Save state revision 2 with the capacity requirement. Verify that resuming S1
   reports its older source state and the newer current requirement.
5. Apply the isolated change, pass fixed acceptance, and save snapshot S2.
6. Verify and export the complete store. Remove the disposable original
   workspace and store.
7. On another CI job, install the transferred wheel without checking out source.
   Verify the transferred checksums, import the backup and restore S1 and S2 to
   separate new directories.
8. Match all restored hashes and modes, compare the two state revisions, and
   rerun the corresponding application acceptance against each restored copy.
9. Authenticate the GitHub job records and distinct nonzero assigned runner IDs
   before accepting the stronger separate-runner claim.

The consumer requires the CI checkout workspace to be empty and compares installed
package file bytes against the exact transferred wheel. Manual runs leave the
host-wide checkout-absence observation unclaimed. Application tests import only the selected restored scheduler and sibling
modules. Bytecode generation is disabled so acceptance does not alter captures.

## Local invocation

These examples assume the wheel is already installed in a dedicated Linux
virtual environment and the optional encryption dependency is installed there.
All output directories must be new and their parents must already exist.

~~~bash
/path/to/venv/bin/python -I -B scripts/independent_project_pilot.py prepare \
  --assets-dir examples/pilots/heuristic_scheduler \
  --wheel /path/to/continuity_checkpoint-0.2.1-py3-none-any.whl \
  --output /new/pilot-transfer \
  --key-output /new/pilot-key \
  --commit FULL_UTILITY_COMMIT

/path/to/consumer-venv/bin/python -I -B /new/pilot-transfer/independent_project_pilot.py recover \
  --input /new/pilot-transfer \
  --key-file /new/pilot-key/pilot-disposable-key.bin \
  --output /new/pilot-recovery \
  --expected-commit FULL_UTILITY_COMMIT
~~~

CI adds --require-separate-job. Running both commands locally does not establish
a separate-runner result.

## Transfer artifacts and evidence

Public CI transfer artifacts contain only the selected already-public source,
synthetic requirements, harness, wheel and a disposable test backup/key. They
are retained for one day and excluded from release assets. The key travels as
a separate artifact to exercise the mechanics; both artifacts are public test
material in the same account. This does not provide independent key custody or
confidentiality against someone able to download both.

The normalized pilot_consumer_report.json contains results, counts, immutable
inputs, hashes, durations and evidence limits. It contains no source bytes,
backup contents, key bytes or absolute workspace paths. It leaves authenticated
runner corroboration pending; the release publisher records that separate
observation.

Durations measure the individual prepare/recover invocations. They exclude wheel
building, artifact download and dependency installation. No speedup, recovery
time guarantee or large-project performance claim is derived from this workload.

The first completed qualification is recorded in [the measured report](../../../docs/PILOT_REPORT.md).
Each release run repeats this exercise on its exact source commit. A checked-in
workflow alone does not establish a successful run.

## Primary documentation

- https://docs.python.org/3.12/library/unittest.html
- https://docs.github.com/en/actions/tutorials/store-and-share-data
- https://docs.github.com/en/actions/reference/runners/github-hosted-runners
