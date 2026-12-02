# Requested evidence and prospective observation procedure

**Status date: December 2, 2026**

## Evidence supplied and outstanding fields

| Requested material | Current status | Location or qualification |
| --- | --- | --- |
| Accessible technical documents | Supplied publicly as individual readable files | [Dossier index](README.md), [technical contribution](TECHNICAL_CONTRIBUTION.md), [incident report](INCIDENT_REPORT.md) |
| Source, installation package and verification evidence | Published and tied to an exact release commit | [Public preview](https://github.com/jsibitoye/continuity-checkpoint-cli/releases/tag/v0.2.1-preview.1) and its six assets |
| Incident screenshot | Original supplied privately; public text derivative available | [Screenshot transcription](SCREENSHOT_TRANSCRIPTION.md), original hash and size preserved |
| Steps that reliably reproduce the hosted incident | Not established | Retained observation is described in [Incident report](INCIDENT_REPORT.md); procedure below is prospective |
| Historical troubleshooting | Not established in the reviewed records | Do not infer that no earlier troubleshooting occurred |
| New Work conversation using noncritical files | Not performed for this follow-up | Record an actual result when the appropriate browser environment is available |
| Private-window troubleshooting | Not performed for this follow-up | Do not label a planned check as a result |
| Another browser or device | Not performed for this follow-up | Record its exact environment and actual result separately |
| Original device, OS and exact browser version | Not recovered | Current CI or utility test environments cannot fill historical client fields |
| Exact occurrence timestamp and timezone | Failure time unknown; reporting window retained | `2026-11-30T10:31:03Z–10:41:07Z`, explicitly a reporting window |
| Affected conversation URL and request ID | Not recovered from reviewed incident records | For a new observation, capture the actual identifiers and supply them privately |
| Sanitized historical HAR | No verified capture recovered | Search covered accessible saved-file metadata/text, repository history, mail attachments and Drive; some archived binary contents and the originating browser remain uninspected |
| Fresh HAR covering a reproduced occurrence | Not captured | No new reproduction is claimed |

A HAR is browser network evidence. Source commits, screenshots, copied
conversation text, application load-test traces and the utility's CI reports do
not substitute for a HAR of the affected ChatGPT interaction. A historical
capture cannot be reconstructed from those materials.

The original private ZIP contains technical material and proposed observation
procedures. It is not represented as an original network capture. The current
public documents and release give reviewers direct access to the shareable
technical content without depending on that private folder.

## Prospective capture procedure

This is an unperformed procedure, not an incident result.

1. Use disposable, noncritical files. Record the conversation URL, client
   versions, device, timezone, initial file inventory and hashes.
2. Open browser developer tools and select **Network**. Enable **Preserve log**
   and clear earlier requests before the resume attempt.
3. Record the actual sequence and timestamps while reproducing the unexpected
   behavior. Preserve the resulting inventory and any visible request ID.
4. Export **HAR (sanitized)**. Review headers, query strings, request bodies,
   response bodies and personal identifiers before sharing.
5. Keep the original private; publish only a reviewed derivative, with its own
   checksum and a description of removed fields. Provide sensitive incident
   identifiers privately to Support.
6. If the behavior does not recur, report that result and observation duration.
   Do not describe an ordinary successful session as a reproduced failure.

Source: [OpenAI Support's current HAR guidance](https://help.openai.com/en/articles/6614161-how-can-i-contact-support),
checked December 2, 2026.

## Observation record for a future test

Leave unknown fields unknown; do not infer them from another device or CI run.

| Field | Record |
| --- | --- |
| Conversation and project reference | Private record |
| Start and end timestamps with timezone | Not yet observed |
| Browser name and full version | Not yet observed |
| OS name and full version; device type | Not yet observed |
| Normal/private session; alternate device if used | Not yet observed |
| Initial workspace identity, file count and hashes | Not yet observed |
| Exact actions and elapsed interval | Not yet observed |
| Observed result and after-state identity | Not yet observed |
| Request/correlation ID, if available | Not yet observed |
| Original and sanitized HAR identities | Not yet captured |
| Redaction record and remaining diagnostic limits | Not yet applicable |
