# Continuity Checkpoint: technical contribution and incident evidence

**Joshua Seyi Ibitoye (`jsibitoye`) · December 2, 2026**

This dossier requests technical review of a verifiable continuation contract and
its independent, ChatGPT-assisted reference implementation. It also supplies the
retained evidence for a reported interruption of coding work in ChatGPT Work.

## Start here

| Material | Purpose |
| --- | --- |
| [Technical contribution](TECHNICAL_CONTRIBUTION.md) | Proposed behavior, implemented mechanisms, measured results and attribution request |
| [Incident report](INCIDENT_REPORT.md) | The specific reported observation, expected behavior, impact and evidentiary limits |
| [Screenshot transcription](SCREENSHOT_TRANSCRIPTION.md) | Public text derivative of the original screenshot, with its original-file identity |
| [Requested evidence and capture procedure](REQUESTED_EVIDENCE.md) | What is supplied, what has not been recovered, and how a future observation should be recorded |
| [Evidence manifest](EVIDENCE_MANIFEST.json) | Document identities, original-artifact provenance and exact release anchors |
| [Public technical preview](https://github.com/jsibitoye/continuity-checkpoint-cli/releases/tag/v0.2.1-preview.1) | Source archive, installable wheel, permanent verification evidence and checksums |
| [Measured recovery pilot](https://github.com/jsibitoye/continuity-checkpoint-cli/blob/13da99d1a6a66197bcaab085ff48f93d585d3f60/docs/PILOT_REPORT.md) | Recovery of a separate, already-public scheduler project using synthetic operational state |
| [Existing Codex proposal](https://github.com/openai/codex/issues/55485#issuecomment-7311969850) | Recovery-contract proposal and runnable acceptance fixture in the existing discussion |

The documents in this folder can be read individually without access to a
private Drive folder. GitHub also provides **Raw** and **Download raw file**
controls for each document.

## What each type of evidence establishes

The incident screenshot records an assistant's report that its original working
directory was empty. The original screenshot has been supplied privately to
Support. The public transcription omits unrelated browser and conversation
content.

The release tests and pilot demonstrate behavior of the independent utility
against identified inputs. They do not reproduce the historical hosted
ChatGPT incident, identify its cause, or establish that OpenAI has adopted a fix.

No verified HAR for the historical incident is included. A search of the
retained records reviewed for this submission did not recover one. Some
archived binary contents and the original desktop browser remain outside that
completed inspection. That limitation is not a claim that no HAR exists.

## Release identity

- Preview: `v0.2.1-preview.1`; runtime package: `0.2.1`.
- Tested release source: `13da99d1a6a66197bcaab085ff48f93d585d3f60`.
- [Successful release workflow](https://github.com/jsibitoye/continuity-checkpoint-cli/actions/runs/46672242240).
- [Release manifest](https://github.com/jsibitoye/continuity-checkpoint-cli/releases/download/v0.2.1-preview.1/PUBLIC_RELEASE_MANIFEST.json)
  and [checksums](https://github.com/jsibitoye/continuity-checkpoint-cli/releases/download/v0.2.1-preview.1/SHA256SUMS.txt).

This documentation supplements that release. It does not replace its assets,
move its tag, or change the runtime. The technical preview retains the
repository's [rights notice](../../LICENSE); public availability does not grant
a general reuse license.

## Review request

Please assess the continuation contract, failure cases and evidence for useful
engineering or product improvements, or identify the appropriate review channel.
Keep Joshua Seyi Ibitoye / `jsibitoye` associated with the work. If it is used or
informs an improvement, written acknowledgment of that contribution is requested.
Publication and submission do not establish acceptance, adoption or novelty.
