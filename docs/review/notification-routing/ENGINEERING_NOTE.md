# Engineering proposal: retain and verify notification navigation intent

**Joshua Seyi Ibitoye (`jsibitoye`), with ChatGPT assistance — December 11, 2026**

## 1. Recorded observation

A user-provided 63.533-second screen recording shows three transitions from iOS Notification Center into ChatGPT. Around 00:12 and 00:30, the app displays the same unrelated conversation that was open at the start. Around 00:43.8, the app is swiped away in the app switcher. A further notification interaction around 00:47 is followed by launch/loading UI and an empty conversation area at 00:53–00:55.

The previously open conversation is also the first entry in the visible chat list. This does not identify whether prior state or list position determines the wrong destination. The first two selected cards are supported by their disappearance from subsequent notification lists; the recording has no touch-location overlay and the third specific card is ambiguous. All three interactions concern a single visible task title and older notifications. The observation does not establish a general failure rate or a shared cause with the desktop issue.

The original recording and its sensitive content are not published in this repository. The detailed evidence has been prepared for private support review. A separate synthetic scheduled task completed, but its delivery was unknown and its notification was not filmed. That control is not the backend identity of any notification in the recording.

## 2. Source access and diagnostic limits

The public `openai/codex` tree inspected at commit `24f95b8ce11b58453b2fc93c0c27e16b8a881034` contained 12,304 entries with `truncated: false`. The inventory found no Swift or Objective-C implementation files, Xcode projects/workspaces, or native iOS AppDelegate/SceneDelegate paths. This describes the examined public tree, not all private OpenAI software.

The public notification files actually inspected have other responsibilities:

| Source | Observed responsibility |
|---|---|
| [TUI notification module](https://github.com/openai/codex/blob/24f95b8ce11b58453b2fc93c0c27e16b8a881034/codex-rs/tui/src/notifications/mod.rs) | Selects OSC9/OSC777/BEL terminal notification backends. |
| [TurnCompletedNotification](https://github.com/openai/codex/blob/24f95b8ce11b58453b2fc93c0c27e16b8a881034/codex-rs/app-server-protocol/schema/typescript/v2/TurnCompletedNotification.ts) | A Codex app-server event containing a thread ID and turn; no evidence establishes it as the ChatGPT mobile push schema. |
| [Local notification callback test](https://github.com/openai/codex/blob/24f95b8ce11b58453b2fc93c0c27e16b8a881034/codex-rs/core/tests/suite/user_notification.rs) | Exercises a configured local command receiving a turn-completion event. |

Changing those paths would not constitute a demonstrated fix for the iOS behavior. The current [Codex contribution policy](https://github.com/openai/codex/blob/main/docs/contributing.md) accepts issue analysis and reproductions, and says external code PRs are not accepted. The proposal therefore asks the owning mobile team to assess an integration contract rather than treating this repository as the app's source.

A scoped task-metadata inspection confirmed an existing configured conversation, but did not expose the delivered push payload or the original result destinations for the filmed alerts. A run around 14:24:40 CST is temporally consistent with a notification marked 58 minutes old at approximately 15:23; the API did not expose the historical result body or delivery identity needed to establish that pairing. Private identifiers are deliberately omitted here. A later run's empty result fields cannot explain an earlier recorded alert.

## 3. Distinguish the possible defects before selecting a production patch

| Hypothesis | Observation needed to establish or reject it | Appropriate response if established |
|---|---|---|
| Wrong or missing destination in the delivered payload | Correlate one delivered notification with its authoritative result and inspect the destination actually received by the app. | Correct payload construction or destination resolution. A coordinator cannot reconstruct an unknown target by guessing a chat. |
| Notification navigation is lost during startup | A valid target reaches a callback before the navigation container is ready, then no corresponding navigation occurs. | Retain the intent and execute it when prerequisites are satisfied. |
| Restored state overwrites the selected destination | Target B is received/resolved or displayed, then a later restoration event displays prior chat A. | Give explicit user navigation precedence over restoration for that activation. |
| Asynchronous resolution or loading becomes obsolete | An earlier request finishes after a later user selection and its result is committed. | Gate resolution and rendering against the current intent token. |
| Target loading fails without a useful result | Correct target and scope are known, but fetch/auth/render fails and the user sees an empty/unrelated surface. | Surface a specific recoverable error; retain a retryable intent where appropriate. |

These are hypotheses and conditional fixes. The recording does not choose between them.

## 4. Platform entry points to inspect

Apple documents a response handler on `UNUserNotificationCenterDelegate` and a notification response in scene connection options. The delegate must be registered before launch completes; the response callback must complete as documented. When a scene is connected for a notification, `UIScene.ConnectionOptions.notificationResponse` provides its initiating response. Scene restoration supplies its own saved state. [Apple delegate documentation](https://developer.apple.com/documentation/usernotifications/unusernotificationcenterdelegate.md), [response callback](https://developer.apple.com/documentation/usernotifications/unusernotificationcenterdelegate/usernotificationcenter(_:didreceive:withcompletionhandler:).md), [scene notification response](https://developer.apple.com/documentation/uikit/uiscene/connectionoptions/notificationresponse.md), [scene creation/restoration](https://developer.apple.com/documentation/uikit/uiscenedelegate/scene(_:willconnectto:options:).md).

A proposed native adapter should normalize applicable entry paths into one scoped navigation request. It should distinguish an explicit open action from dismissal or mere foreground delivery. Any system completion callback should be handled once after the app has processed/retained the response, independently of the later UI-display acknowledgment; this proposal does not make network completion a prerequisite for returning to the notification framework.

Apple's `aps.thread-id` groups notifications. It is not a guarantee of application conversation navigation. Custom payload data may identify the app's destination, but the actual ChatGPT key names and resolver are unknown here. [Apple payload documentation](https://developer.apple.com/documentation/usernotifications/generating-a-remote-notification.md), [custom userInfo](https://developer.apple.com/documentation/usernotifications/unnotificationcontent/userinfo.md).

## 5. Proposed coordination contract

The executable model uses synthetic `intentId`, `notificationId`, `runId`, `accountId` and `workspaceId` fields. These are proposed interface names, not extracted ChatGPT payload keys.

1. **Capture a valid user selection.** Retain its stable result identity. A malformed target causes an explicit error instead of silently restoring an unrelated chat.
2. **Wait for prerequisites.** Require the correct authenticated account/workspace and a usable navigation container. Keep an unfulfilled request when readiness changes. Do not switch accounts without the user's own account flow.
3. **Resolve the selected result.** Use its authoritative run/result mapping. A task's current conversation can differ from the conversation of an older result; the [Tasks documentation](https://help.openai.com/en/articles/10291617-scheduled-tasks-in-chatgpt) explains that future runs can move to a new chat after a length limit. An old notification must not be rewritten to the latest task destination simply because it is newer.
4. **Protect the current intent.** A later explicit tap or manual navigation invalidates older asynchronous work. A delayed duplicate callback for an older activation must not become a new user selection. Restoring prior state is a fallback only when no explicit navigation has claimed the surface.
5. **Request an exact presentation.** Require the conversation and notified message/result, within the correct account/workspace. The model emits a presentation request; the host performs it.
6. **Verify display before acknowledgment.** A matching display acknowledgment completes the model's request. Resolving a target, opening the app, or displaying only the right conversation is not equivalent to displaying the notified result.
7. **Provide a failure path.** Failed or unavailable destinations produce a visible, specific error. A retry uses a new token so callbacks from the abandoned attempt cannot complete it.

The reference code includes a revision stamp and `canCommitUIEffect(state, effect)` for every visible effect. The production adapter must execute the check and visible mutation atomically on its serialized UI executor. This includes restored views, content clearing and error views, as well as the notified result. Otherwise obsolete work could replace or obscure a newer destination even though its acknowledgment is rejected. A cleared request token alone cannot validate an error view; the revision and current intended state matter.

Independent review identified a specific gap in a reducer-only implementation: after result B is confirmed, a previously queued restoration of A or content-clear effect can still change the physical UI while the reducer records B. The additional commit-guard cases address that model-level counterexample. This is a defect found and corrected in the reference design, not a diagnosed ChatGPT implementation defect.

The guard prevents stale effects from committing; it does not automatically replay an effect invalidated by another state change. The host must render the latest intended state when necessary. Immediate effect batches should be handled serially, and asynchronous preparation must revalidate at the actual commit without an intervening asynchronous gap. No native renderer is included or claimed to have been tested.

The adapter also owns duplicate-callback correlation. `intentId` denotes one user activation across applicable callbacks; a later deliberate tap on the same delivered notification uses a new activation ID. A notification ID alone cannot provide this distinction. The model's in-memory deduplication is not an exactly-once or cross-process guarantee.

## 6. Minimum decisive trace for the owning team

Use a single uniquely marked result in conversation B and leave unrelated conversation A open. Correlate one tap with the following events:

| Event | Minimum useful observation |
|---|---|
| Response received | Entry point, action type, attempt correlation token, whether required destination data is present. |
| Target resolved | Whether the resolved run/result and destination match the authoritative record and active account/workspace. |
| Navigation requested | Current intent generation, UI readiness and requested target. |
| Restoration/navigation event | Source and ordering of any competing restoration or user navigation. |
| Display committed | The actual displayed conversation and message/result, or a specific error. |

Use synthetic identifiers in shared traces or scoped, reviewable pseudonyms; do not log full notification bodies, tokens or unrelated conversation content. A correct target followed by a restoration to A is evidence for an overwrite; an absent or wrong target at receipt points to a different boundary. Repeat after swiping the app away only as needed to distinguish startup-specific behavior.

## 7. Verification and remaining work

The accompanying test suite exercises the proposed pure coordination contract on Node.js with synthetic event sequences. A result manifest records the exact source/test hashes and measured outcome. This validates the reference implementation against those cases; it does not test Apple's delivery behavior, ChatGPT's payload, authentication, backend resolution, native rendering or process persistence.

Acceptance of a real fix requires integrating the relevant change into the actual client, running the recorded scenario and a uniquely correlated fresh notification, checking both existing-app and startup paths, and verifying the exact displayed result. An app version and test evidence would then support a fix claim. No such integration or app-build verification has occurred here.

## 8. Technical review and attribution request

Please route this material to the ChatGPT mobile notification/navigation owners. The specific review questions are: which boundary receives or loses the intended destination; whether the proposed precedence and acknowledgment contract fits the real app; and what supported route exists for contributing a patch or targeted regression tests against the actual integration interfaces.

Please retain **Joshua Seyi Ibitoye (`jsibitoye`)** as the problem reporter and contributor of the evidence, specification and ChatGPT-assisted reference work. If this analysis or implementation informs an improvement, written acknowledgment with the contribution link is requested. The repository's existing rights notice remains applicable; publication and review do not establish adoption or a general reuse grant.
