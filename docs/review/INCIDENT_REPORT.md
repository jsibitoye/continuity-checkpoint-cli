# Reported interruption of coding-work continuity

**Reporter: Joshua Seyi Ibitoye (`jsibitoye`)**  
**Public evidence revision: December 2, 2026**

## Observation and impact

During an ongoing ChatGPT Work coding task, the assistant reported that execution
access had returned but its original working directory was empty. It said it was
checking for surviving source and test artifacts and might need to rebuild
unpublished work from the committed release and recorded requirements.

The retained screenshot supports that visible assistant statement. It is not a
terminal directory listing, filesystem audit, network capture or independent
confirmation that the files were deleted.

The reported impact was uncertainty about the newest unpublished work and the
need to reconstruct it. This motivates an explicit, verifiable recovery point
that identifies both the last preserved batch and any work not known to be saved.

## Expected behavior

On resumption, the workflow should either recover the latest verified project
state or clearly identify the last recoverable checkpoint and the interval of
work outside it. The successor should receive the current requirements,
completed external actions, uncertain outcomes and next unfinished step before
making changes or retrying an operation.

These are proposed product requirements. This report does not assert that the
hosted product currently guarantees them.

## Retained evidence

| Field | Retained value or observation |
| --- | --- |
| Affected surface | ChatGPT Work on the web; coding execution workspace with GitHub integration |
| Visible observation | Assistant statement that execution access had returned and the original working directory was empty |
| Public derivative | [Screenshot transcription](SCREENSHOT_TRANSCRIPTION.md) |
| Original artifact | `IMG_4165.png`, 685,954 bytes |
| Original SHA-256 | `70c3040582f5c72ef360b2ff5ce9f2f0a06ba7cee6696c8f8aa6e798e1ab3d75` |
| Original delivery | Supplied privately to Support; receipt acknowledged |
| Retained reporting window | `2026-11-30T10:31:03Z` through `2026-11-30T10:41:07Z` |
| Meaning of that window | Time during which the problem was reported in retained records; not a measured disappearance interval |
| Exact failure time / last-known-present time | Not established |
| Original conversation URL or ID | Not recovered in the reviewed submission records |
| Complete original conversation | Not recovered or read in full; this report relies on the identified retained evidence |
| Original client OS and exact browser version | Not recorded in the retained incident evidence |
| Request or correlation ID | Not recovered |
| Historical HAR | No verified capture recovered from the inspected records; archive inspection remains incomplete |

The original image contains unrelated browser and conversation content. Its
public derivative retains the incident paragraph and identifies the source
bytes; it is explicitly a transcription, not an edited screenshot.

## What has and has not been reproduced

No controlled reproduction of this hosted incident has been completed. The
historical record is insufficient to supply a reproducible sequence with a
known starting inventory, measured inactivity interval, original client version
and before/after filesystem identity.

Historical troubleshooting is not established in the reviewed records. Fresh
new-conversation, private-window and alternate-browser/device checks for this
dossier have not been performed. A prospective observation procedure is supplied
in [Requested evidence](REQUESTED_EVIDENCE.md).

The independent utility's recovery tests use identified source and controlled
state. Passing those tests does not establish that they trigger, diagnose or fix
the reported hosted behavior.

## Interpretation

The record supports a continuity problem reported during an interrupted coding
workflow. It does not distinguish among deletion, a changed execution
environment, a changed working path, incomplete publication or another cause.

There is no controlled evidence here for a one-hour expiry rule, a connection
between a conversation-length boundary and file disappearance, or a specific
platform retention policy. Separate saved conversations describe other
interruptions; those are not merged into this incident's causal account.

## Requested investigation

Please determine which additional service-side or client observations can
resolve the original environment and recoverability questions. The associated
[technical contribution](TECHNICAL_CONTRIBUTION.md) proposes an observable
continuation contract that would make the saved state and unresolved interval
clear to users and successors.
