# Notification navigation: reference coordinator and regression cases

**Problem owner and contributor:** Joshua Seyi Ibitoye (`jsibitoye`)  
**Development and review:** with ChatGPT assistance  
**Date:** December 11, 2026

This is an independent, executable reference proposal for preserving a selected notification's destination across application initialization and competing navigation events. It accompanies a recorded ChatGPT iOS navigation symptom and the [existing public observation](https://github.com/openai/codex/issues/46665#issuecomment-7610023712).

**Status:** proposed behavior and independently testable model. It is not a patch to ChatGPT, an iOS application, a reproduction of ChatGPT's internal implementation, or evidence that the product defect has been fixed. The actual notification payload and native routing implementation are not accessible in the public source examined.

## What this contributes

- A concrete navigation contract: retain the selected result, wait for the matching account/workspace and UI, prevent obsolete restoration or responses from replacing a newer selection, and report success only after the exact target is displayed.
- An executable reducer and a revision-based visible-effect commit guard in [router.mjs](router.mjs), with no dependencies or network operations.
- Independent acceptance tests in [tests/router.test.mjs](tests/router.test.mjs), including startup orderings, stale work, changed task conversations, duplicate delivery, scope checks, unavailable targets and precise display acknowledgment.
- An [engineering note](ENGINEERING_NOTE.md) separating observed evidence, hypotheses, required diagnostics, and native integration responsibilities.
- An [API description](API.md) and a manifest tying measured results to exact source bytes.

## Run the checks

From this directory, with Node.js 24:

```sh
node --test tests/router.test.mjs
```

There are no third-party packages to install. Tests use synthetic identifiers. They do not connect to ChatGPT, receive APNs pushes, modify tasks, or access an account. The measured environment and results are recorded in `EVIDENCE_MANIFEST.json` after execution.

## Native integration boundary

An actual app would need adapters for its payload, authentication, scene lifecycle, resolver, and renderer. The exported `canCommitUIEffect(state, effect)` checks whether a proposed visible effect still belongs to the current revision and intended view. The host must use that check atomically with the visible mutation, on its serialized UI executor. This applies to restoration, clearing, errors and target presentation. Rejecting a late acknowledgment cannot undo a view that an uncontrolled renderer already displayed. The package does not implement or validate the native adapters.

The guard invalidates obsolete effects; it does not automatically replay them. The host must render current state when a necessary old effect has been superseded, and an error presentation must replace or cover the old content. Native scheduling, animations and view visibility remain integration responsibilities.

The activation identifier in this model is a proposed adapter contract, not a known ChatGPT/APNs key. Duplicate callback correlation and storage lifetime must be designed against the real client. Pending state is in memory; it does not survive process termination.

## Contribution and attribution

This material is offered for technical review as a problem specification, candidate coordination mechanism and regression specification. Please retain Joshua Seyi Ibitoye / `jsibitoye` with any review record and acknowledge the contribution if it informs an improvement. Publication alone does not establish acceptance, novelty or adoption.

This is separate from the continuity utility hosted in the parent repository. Its tests do not qualify the continuity release, and continuity release results do not qualify this model. The repository's [existing rights notice](../../../LICENSE) applies; this is not presented as an open-source release or a general reuse grant.
