# Reference notification navigation coordinator

`router.mjs` exports `initialState()`, `step(state, event)` and `canCommitUIEffect(state, effect)`. It is a deterministic, dependency-free JavaScript state machine. It neither reads notifications nor opens views, changes accounts, makes requests, or marks results read. Returned effects describe proposed work for an adapter.

**This is an independently written reference model, not ChatGPT source, an iOS integration, or a demonstrated fix for the recorded defect.** Its event names and fields are a proposed interface. In particular, they are not claimed to be the current OpenAI push schema or Apple APNs fields.

## IDs, ownership and lifetime

IDs must be strings of 1–256 UTF-16 code units, with no surrounding whitespace or control characters. IDs are compared exactly; there is no normalization, account guessing, task-to-latest-chat fallback, or substitution of the currently visible conversation. The model uses `accountId` and `workspaceId` together as scope. Real products must map their own identity and authorization model to that abstraction.

The adapter owns `intentId`, which identifies **one deliberate user activation**. It must reuse that ID if multiple platform callbacks describe the same activation. A later deliberate retap needs a **new** intent ID, even when the notification and result IDs are unchanged. Dismissal and foreground notification presentation are not activations. The reducer cannot infer this distinction from an APNs message identifier alone.

Accepted activation IDs are retained in `seenIntentIds` for the lifetime of this state chain. Thus a late duplicate of activation A cannot supersede a newer activation B. There is no global cache and no deduplication by notification or run ID. This simple list has no eviction policy; a production adapter needs a retention design that bounds memory without treating an outstanding duplicate as a new activation.

Tokens such as `resolve:1` are unique only within one continuous state chain. There is **no process persistence or cross-instance token namespace**. If a real app replaces the coordinator while older asynchronous operations can still call back, its adapter must isolate those operations by a separate coordinator-instance epoch or invalidate their callbacks. Persisting pending work, migrating state, and crash recovery are outside this model.

## Events

| Event | Fields and behavior |
|---|---|
| `OPEN` | `{ intentId, action, notificationId, runId, accountId, workspaceId }`. Only `action: 'open'` claims navigation. Other actions, including `dismiss` and `foreground`, are ignored. A valid new activation supersedes older pending work and clears the previous displayed target. Duplicate activation IDs have no effect. |
| Invalid `OPEN` | An `action: 'open'` event with missing or invalid IDs cancels prior pending work, claims navigation, clears content and emits `SHOW_ERROR` with `reason: 'invalid-notification'`. Validation occurs before duplicate suppression. It does not throw or guess a target. A new valid activation can recover; `RETRY` cannot reconstruct missing identity. |
| `SESSION` | `{ session: { accountId, workspaceId } \| null }`. A changed scope/logout clears displayed content and invalidates any active token. Unfulfilled pending intent is retained, but resolution waits for its matching scope. An identical session event does not restart work. |
| `READY` | `{ ready: boolean }`. A changed readiness value invalidates active work, retaining unfulfilled intent. An identical value is a no-op. Resolution starts only when both the session scope and UI readiness match. |
| `RESTORE` | `{ target: { accountId, workspaceId, conversationId, messageId, runId? } }`. Requests restoration only before any explicit notification or manual navigation has claimed ownership, and only when ready in matching scope. Restoration cannot override a waiting, failed, presenting or completed explicit intent. |
| `RESOLVED` | `{ token, target: { runId, accountId, workspaceId, conversationId, messageId } }`. Only the currently resolving token is accepted. All target IDs must be valid, with the requested run and scope. The result requests presentation; it does not establish that the result is visible. |
| `PRESENTED` | `{ token, target }`. The adapter must report the **actual displayed** target after presentation, not echo the request before rendering. Every target ID must match the resolved destination. Only this exact confirmation enters `shown` and emits one acknowledgment. A mismatched target produces an explicit error. |
| `FAILED` | `{ token, reason, retryable? }`. A current-token failure emits an explicit error and retains pending intent. Reason strings are limited to 512 UTF-16 code units; missing/invalid reasons become `request-failed`. A stale token is ignored. |
| `RETRY` | No additional fields. Invalidates existing work for an unfulfilled intent and, when eligible, issues a new token. While not ready or in the wrong scope, it waits. `retryable` is an adapter-facing UI hint, not an authorization grant; an explicitly supplied `RETRY` still uses the same validated intent. |
| `MANUAL_NAVIGATION` | `{ target }`, with the same target shape as `RESTORE`. Reports a user's manual navigation, cancels pending work, and claims navigation. The displayed target is accepted only when ready and scoped correctly; otherwise it is cleared. Late resolution/presentation callbacks cannot override this action. It never acknowledges a scheduled result. |

Unknown event types and malformed developer-owned `SESSION`, `READY`, `RESTORE` and `MANUAL_NAVIGATION` inputs throw a `TypeError` without modifying inputs. Invalid current-token resolver/presentation output becomes an explicit `SHOW_ERROR`. Stale callbacks are ignored before their output is validated.

Readiness/session changes automatically reconsider an unfulfilled intent once its conditions become valid. Thus a lifecycle change can retry a previously failed intent with a new token. `RETRY` is the explicit way to do so while lifecycle state remains unchanged.

## Effects

| Effect | Adapter responsibility |
|---|---|
| `CLEAR_CONTENT` | Remove or cover the previously displayed conversation while waiting or showing an error. A pending/error screen should communicate its status rather than resemble an empty successful result. |
| `RESOLVE` | `{ token, runId, accountId, workspaceId }`: resolve the exact result destination under the specified authenticated scope. Return `RESOLVED` or `FAILED` carrying the same token. The adapter/server must enforce authorization; ID equality alone is not authorization. |
| `PRESENT_TARGET` | `{ token, target }`: present the resolved conversation and message. Return `PRESENTED` with the actual destination once visible, or `FAILED`. |
| `PRESENT_RESTORED` | `{ target }`: restore a previous view when no explicit intent owns navigation. This effect cannot acknowledge a task result. |
| `SHOW_ERROR` | `{ reason, retryable, token? }`: present a useful error/status rather than falling back silently to a different chat. Reasons here are model codes or bounded adapter input, not a prescribed end-user copy deck. |
| `ACKNOWLEDGE_RESULT` | `{ token, intentId, notificationId, runId, accountId, workspaceId, target }`: proposes acknowledgment only after exact presentation confirmation. A production adapter must determine whether such a write is supported and authorized and make any transport retry idempotent. The reducer itself makes no write. |

Each visible effect (`CLEAR_CONTENT`, `PRESENT_RESTORED`, `PRESENT_TARGET` and `SHOW_ERROR`) also has a `revision` equal to the returned state's revision. The exported `canCommitUIEffect(state, effect)` rejects an effect from an earlier semantic state, along with malformed and non-UI effects. It additionally checks the effect's current purpose:

- `CLEAR_CONTENT` requires `displayed` and `error` both to be null. This prevents a delayed clear from erasing a same-batch error. `SHOW_ERROR` must replace or cover previous content itself.
- `SHOW_ERROR` requires the current error phase, reason and retryability to match.
- `PRESENT_RESTORED` requires the restored phase, no explicit navigation owner, readiness, matching scope and the exact restored target.
- `PRESENT_TARGET` requires the presenting phase, readiness, matching scope, the current request token, and the exact resolved run/conversation/message target.

The native adapter **must call this guard atomically with the actual view commit on a serialized UI executor, without an asynchronous gap between validation and mutation**. Asynchronous preparation may occur earlier, but the guard must run after that work, immediately at commit. A successful earlier guard is not a reusable permission to commit later. Superseded presentation, restoration, clearing and error effects must be discarded. This exported guard makes the contract testable; it is not an installed iOS hook and cannot constrain an adapter that bypasses it.

Ignoring a stale `PRESENTED` callback alone protects reducer state but cannot undo a native view that an adapter already displayed incorrectly. Effects awaiting execution must not outlive the coordinator instance that issued them. The guard rejects stale effects; it does not replay them. A real UI host must reconcile its view with current state when a readiness transition interrupts uncommitted rendering.

## State and immutability

The public state exposes `revision`, `phase`, `ready`, `session`, `navigationClaimed`, `pending`, `requestToken`, `resolvedTarget`, `displayed`, `error`, `seenIntentIds`, `sequence` and `waitingFor`. Phases include `idle`, `waiting`, `resolving`, `presenting`, `shown`, `error`, `restored` and `manual`.

`revision` starts at zero and advances only when the known semantic state changes. Ignored/stale callbacks, duplicate activations and identical `READY`/`SESSION` events do not invalidate a still-current presentation effect. This reference determines change using `JSON.stringify` on copied known state fields excluding `revision`; it favors inspectability over performance. The comparison includes the activation-ID history, so production code should use explicit change tracking or an equivalent bounded approach when appropriate.

`pending` represents only unfulfilled notification intent. It becomes null after exact presentation confirmation, invalid notification input, or manual navigation. `navigationClaimed` remains true once explicit navigation has occurred during this coordinator lifetime; startup restoration can never reclaim ownership later.

For explicit notification navigation, `displayed` is set only after `PRESENTED`. For manual navigation it reflects the adapter's navigation report; for restoration it reflects the modeled restoration selection. `ready: false` means it is not a claim that a native view is currently visible, even when a previously confirmed target is retained. Session changes always clear it.

Each transition copies the known state fields and returned target/pending values. It does not mutate the input state or event, and effect target objects do not alias the returned state's target objects. Do not hand-edit the state: feed the state returned by `initialState` or the previous transition into the next call.

## Explicit boundaries

This model has no iOS delegate/scene bridge, APNs parsing, authentication implementation, native view renderer, process persistence, backend result lookup, accessibility behavior, transport cancellation, telemetry collection or production error UI. Stale callbacks are ignored by token; the model does not cancel the underlying request. Successful model tests would validate this proposed contract, not establish the cause or repair of the observed ChatGPT app behavior.
