# Workspace continuity observation supplement — 2026-12-08

Joshua Seyi Ibitoye (jsibitoye), with ChatGPT assistance. Independent diagnostic aid for review, under the existing repository rights notice. This supplements the December 2 dossier and does not alter the released CLI runtime or establish an OpenAI product defect.

## New executable diagnostic

[workspace_probe.py](workspace_probe.py) uses synthetic canaries and a read-only observation step to compare expected source bytes, a requirement revision, and pending work after a continuation. A separate retained seed receipt provides the comparison reference. The observer never seeds, repairs, or restores missing data. It reports a different path separately from byte equality; a path is not a storage identity. This is not a security boundary against concurrent hostile writes.

SHA-256 of exact locally tested script: `2a022a6edc2017a2c26996afeb5dd815fe9c13b32362d0f9e9e45f2c350edf5e`.

Local verification: Debian GNU/Linux 13, x86_64, Python 3.13.5, Linux kernel 6.18.64. All 14 embedded unittest cases passed, with no skips or failures. A separate CLI driver invoked the program in fresh processes, preserving the seed receipt outside the disposable workspace. Five checked observation outcomes matched expectations:

| Scenario | Exit | Outcome |
| --- | ---: | --- |
| Seed revision 2 | 0 | Three exact matches |
| Fresh process observes same revision | 0 | Three exact matches; file receipts equal baseline |
| Deliberately simulated revision 1 at identical root path | 2 | Payload matches; requirement and pending-work revisions mismatch |
| Deliberately removed synthetic pending file | 2 | Missing pending file reported; not recreated |
| Deliberately removed disposable workspace | 2 | Missing workspace reported; not recreated |

These are synthetic local checks, not observations of hosted ChatGPT Work, browser versions, server recovery, persistence duration, or a HAR. The tool does not test whether a model obeys requirements. It uses expected deterministic bytes, not an authenticity mechanism. Local checks did not qualify Windows or macOS. The stated minimum Python version is an implementation compatibility target, not a tested version matrix.

## Reproduction procedure for an authorized actual Work session

Run the embedded tests using `python workspace_probe.py self-test`. Choose an existing, explicitly disposable workspace directory. Use the actual execution environment's terminal:

```sh
python workspace_probe.py seed --workspace /path/to/disposable/workspace --revision 2
```

Retain the entire JSON output externally, including the generated run ID, path text and each expected and observed length/digest. Keep the probe source independently accessible, without storing it in the canary directory. After an immediate same-task baseline check and then a supported interruption/resume, run:

```sh
python workspace_probe.py observe --workspace /path/to/disposable/workspace \
  --expected-workspace /path/to/disposable/workspace --run-id ACTUAL_SEED_RUN_ID --revision 2
```

Use the actual resumed root for --workspace if different, and retain the original root for --expected-workspace. Do not rerun seed, recreate or restore files during observation. Observe reports the result, including missing and not-inspected states, without a write. A same-path result does not prove that the same storage was attached; a missing directory is not proof of permanent loss. Repeat in a separate new Work conversation, a private browser window, and alternate browser/device where safe and applicable, recording environment and exact steps separately. Do not assume distinct tasks share a workspace. Capture the network log before the resume attempt with Preserve log; share a reviewed sanitized HAR and identifiers privately if the issue occurs. See [official support guidance](https://help.openai.com/en/articles/6614161-how-can-i-contact-support).

## Current upstream source observations

Read-only inspection at Codex commit [ba4acf380d867a9369b8f3131166e0b5af6b01dc](https://github.com/openai/codex/commit/ba4acf380d867a9369b8f3131166e0b5af6b01dc) shows:

- [Thread goal continuation](https://github.com/openai/codex/blob/ba4acf380d867a9369b8f3131166e0b5af6b01dc/codex-rs/ext/goal/templates/goals/continuation.md#L1-L35) preserves an active objective and calls for current-state verification. This is meaningful existing capability, not evidence of adoption of this contribution.
- [History normalization](https://github.com/openai/codex/blob/ba4acf380d867a9369b8f3131166e0b5af6b01dc/codex-rs/core/src/context_manager/normalize.rs#L63-L139) still synthesizes missing function/custom/local-shell call results as aborted. [The stable ID helper](https://github.com/openai/codex/blob/ba4acf380d867a9369b8f3131166e0b5af6b01dc/codex-rs/core/src/context_manager/normalize.rs#L156-L169) identifies these as prompt-only outputs for cache stability. A stable synthetic output ID is not proof that an external write failed, succeeded, or may be retried. [Interruption guidance](https://github.com/openai/codex/blob/ba4acf380d867a9369b8f3131166e0b5af6b01dc/codex-rs/core/src/context/turn_aborted.rs#L11-L13) explicitly recognizes partial execution. This reinforces, without reproducing a Codex duplicate effect, the distinction in the earlier [five-case acceptance fixture](https://github.com/openai/codex/issues/55485#issuecomment-7311969850).
- The new diagnostic covers a different evidence boundary: even where the apparent root and payload bytes agree, newer requirement and pending-work state must be independently verified. A checked result can support, but cannot itself enforce, the continuation contract.

This is a scoped source review and tested prospective measurement tool. No Codex build, hosted Work reproduction, or independent external evaluator result is claimed. The original incident diagnostics remain outstanding. The earlier [implementation and test submission](https://github.com/openai/codex/issues/55485#issuecomment-7350530415) and released preview remain distinct. Review of the specification and acceptance cases is requested; no upstream acceptance, implementation, novelty or attribution is asserted.
