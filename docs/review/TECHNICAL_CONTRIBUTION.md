# Technical contribution: verifiable continuation checkpoints

**Author and problem owner:** Joshua Seyi Ibitoye (`jsibitoye`)  
**Implementation:** Continuity Checkpoint, developed with ChatGPT assistance  
**Public technical preview:** `v0.2.1-preview.1`; package runtime `0.2.1`

## Purpose

I specified a continuity problem encountered in extended assistant-assisted coding: after an interruption, a successor needs to distinguish saved source, current requirements, completed external actions and unfinished work. A narrative handoff can become stale while any of those change.

This contribution makes the expected recovery behavior inspectable through an independent Linux reference implementation, acceptance cases and retained evidence. It does not modify hosted ChatGPT or establish the cause of a reported product incident. The contribution offered for review is the problem specification, recovery contract and demonstrated implementation behavior.

## Recovery contract

The [implementation and usage documentation](https://github.com/jsibitoye/continuity-checkpoint-cli/blob/13da99d1a6a66197bcaab085ff48f93d585d3f60/README.md) define these responsibilities:

1. **Identify captured source.** Preserve explicitly selected file bytes and permission bits with a verifiable manifest. Restore into a new destination and check the recovered contents. The recovery point covers the successful selection, not later or unselected edits.
2. **Preserve requirement history.** Store immutable requirement and decision revisions with explicit supersession. A continuation packet distinguishes the requirements associated with a source snapshot from newer saved requirements; it must not imply that older source already implements them.
3. **Represent external-action uncertainty.** Record intent and operation identity before dispatch. Preserve confirmed receipts and unresolved outcomes. After a missing acknowledgment, obtain authoritative service evidence before deciding whether another effect is appropriate.
4. **Recover the complete retained store.** Export and verify retained snapshots, state revisions and action history together. Optional authenticated encryption protects exported backups; it does not encrypt the live database.
5. **Verify publication and preservation.** Bind source publication to the expected tree, parent and operation marker, then read it back. Retrieve the exact saved backup version and verify it after import. Preserve a separate completion receipt, because a backup cannot include the future acknowledgment of its own transfer.

The [active-session adapter](https://github.com/jsibitoye/continuity-checkpoint-cli/blob/13da99d1a6a66197bcaab085ff48f93d585d3f60/docs/SESSION_ADAPTER.md) implements publication, backup transfer and receipt preservation when invoked with authorized tools and explicit configuration. Preparation and default-branch integration remain separate steps. Its project-publication destination must be a private repository and a non-default branch. Installing the package does not install an always-running ChatGPT service.

## Verified release

The reviewed release identifies source commit `13da99d1a6a66197bcaab085ff48f93d585d3f60`. Its [release-event workflow, run 46672242240](https://github.com/jsibitoye/continuity-checkpoint-cli/actions/runs/46672242240), completed successfully on attempt 1, including all eight verification, recovery, assembly and publication jobs.

| Linux test environment | Source tests passed | Bridge tests passed | Installed-release checks passed |
| --- | ---: | ---: | ---: |
| Python 3.12.16 | 153 | 26 | 51 |
| Python 3.13.18 | 153 | 26 | 51 |
| Python 3.14.10 | 153 | 26 | 51 |

Source tests had no failures, errors or skips; bridge tests had no failures, cancellations, skips or pending cases. The release also passed separate-job synthetic recovery and the independent-project pilot. Authenticated job metadata corroborated distinct assigned runners for producer and recovery jobs.

The [public release](https://github.com/jsibitoye/continuity-checkpoint-cli/releases/tag/v0.2.1-preview.1) contains six uploaded deliverables: an installation wheel, source ZIP, evidence ZIP, public Git-history bundle, `PUBLIC_RELEASE_MANIFEST.json` and `SHA256SUMS.txt`. The publication receipt binds their identities, sizes and SHA-256 digests to this exact run. These results qualify the identified artifacts, not future revisions.

## Independent-project pilot

The pilot used an isolated copy of the existing [HeursticBinPackaging scheduling project](https://github.com/jsibitoye/HeursticBinPackaging/tree/98c781f1b579b3606be784b69e817a36c9b22270), with generated task data. It captured a baseline, saved a revised requirement, added an oversized-task guard and captured the corrected version without changing the upstream repository.

The producer removed its disposable original workspace and store. A consumer with an empty checkout workspace recovered both snapshots and both requirement revisions using transferred inputs. Each snapshot contained eight selected files. Contents, sizes and permission modes matched; four application cases ran against each version before capture and after recovery.

The baseline deliberately characterized an invalid oversized bin; the corrected version rejected that input. Passing the baseline cases therefore does not mean the old source satisfied the new requirement. The [measured pilot report](https://github.com/jsibitoye/continuity-checkpoint-cli/blob/13da99d1a6a66197bcaab085ff48f93d585d3f60/docs/PILOT_REPORT.md) identifies its earlier qualification run separately. The tagged release repeats the gates and retains its own evidence.

## Limits

This work does not reproduce a hosted ChatGPT incident, recover uncaptured conversations, establish external adoption or qualify unattended deployment. Separate CI runners do not establish independent account or key custody. Hashes establish consistency, not authenticity against someone able to replace both data and hashes. Recorded receipts require trustworthy provider observations; there is no general exactly-once guarantee.

The preview is Linux-focused. Process-interruption tests do not establish power-loss durability, and recovered bytes do not prove that an assistant will obey requirements or that every application input is correct.

## Request for technical review

Please review the continuation contract, evidence boundaries and failure cases, particularly stale requirements, lost acknowledgments and recovery without the original local journal. I also supplied a [focused synthetic acceptance fixture on Codex issue 55485](https://github.com/openai/codex/issues/55485#issuecomment-7311969850); that contribution does not claim a reproduced Codex duplicate effect.

If this specification, analysis or implementation informs subsequent work, I would appreciate acknowledgment of Joshua Seyi Ibitoye (`jsibitoye`) and a link to this contribution. This requests review and conditional attribution; it does not assert novelty, upstream acceptance or endorsement.

The publication remains an all-rights-reserved technical preview under its [license notice](https://github.com/jsibitoye/continuity-checkpoint-cli/blob/13da99d1a6a66197bcaab085ff48f93d585d3f60/LICENSE). Public availability does not grant an open-source or general reuse license.
