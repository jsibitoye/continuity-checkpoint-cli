/**
 * Executable reference model for notification-directed navigation.
 *
 * This is a proposed coordinator with a synthetic adapter interface. It was not
 * imported from ChatGPT, is not integrated with ChatGPT or iOS, and is not a
 * demonstrated fix for the recorded ChatGPT behavior. Effects are descriptions
 * for an adapter to execute; this module performs no I/O or account actions.
 *
 * intentId identifies ONE user activation, not a notification or APNs field.
 * The adapter must reuse it for duplicate callbacks from that activation and
 * allocate a new one when the user deliberately taps the notification again.
 */

const MAX_ID_LENGTH = 256;
const MAX_REASON_LENGTH = 512;
const OPEN_IDS = [
  "intentId", "notificationId", "runId", "accountId", "workspaceId",
];
const TARGET_IDS = [
  "runId", "accountId", "workspaceId", "conversationId", "messageId",
];
const UI_EFFECTS = new Set([
  "CLEAR_CONTENT", "PRESENT_RESTORED", "PRESENT_TARGET", "SHOW_ERROR",
]);

function record(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function validId(value) {
  return typeof value === "string"
    && value.length > 0
    && value.length <= MAX_ID_LENGTH
    && value.trim() === value
    && !/[\u0000-\u001f\u007f]/u.test(value);
}

function sameScope(left, right) {
  return left !== null && right !== null
    && left.accountId === right.accountId
    && left.workspaceId === right.workspaceId;
}

function copySession(session) {
  return session === null ? null : {
    accountId: session.accountId,
    workspaceId: session.workspaceId,
  };
}

function copyTarget(target) {
  if (target === null) return null;
  const copied = {
    accountId: target.accountId,
    workspaceId: target.workspaceId,
    conversationId: target.conversationId,
    messageId: target.messageId,
  };
  if (target.runId !== undefined) copied.runId = target.runId;
  return copied;
}

function copyPending(pending) {
  if (pending === null) return null;
  return Object.fromEntries(OPEN_IDS.map((key) => [key, pending[key]]));
}

function copyState(state) {
  return {
    revision: state.revision,
    phase: state.phase,
    ready: state.ready,
    session: copySession(state.session),
    navigationClaimed: state.navigationClaimed,
    pending: copyPending(state.pending),
    requestToken: state.requestToken,
    resolvedTarget: copyTarget(state.resolvedTarget),
    displayed: copyTarget(state.displayed),
    error: state.error === null ? null : { ...state.error },
    seenIntentIds: [...state.seenIntentIds],
    sequence: state.sequence,
    waitingFor: [...state.waitingFor],
  };
}

// Deliberately simple reference implementation: compare the known plain state
// fields, excluding revision. Production code may track semantic changes
// directly instead of serializing the state and activation-ID history.
function semanticSignature(state) {
  const { revision: _revision, ...semantic } = copyState(state);
  return JSON.stringify(semantic);
}

function validTarget(target, requireRun) {
  if (!record(target)) return false;
  const required = requireRun ? TARGET_IDS : TARGET_IDS.slice(1);
  return required.every((key) => validId(target[key]))
    && (target.runId === undefined || validId(target.runId));
}

function requireTarget(target, eventType) {
  if (!validTarget(target, false)) {
    throw new TypeError(`${eventType}.target must contain valid scoped target IDs`);
  }
  return copyTarget(target);
}

function requireSession(session) {
  if (session === null) return null;
  if (!record(session)
      || !validId(session.accountId)
      || !validId(session.workspaceId)) {
    throw new TypeError("SESSION.session must be null or contain valid scope IDs");
  }
  return copySession(session);
}

function clearRequest(state) {
  state.requestToken = null;
  state.resolvedTarget = null;
}

function startWhenEligible(state, effects) {
  if (state.pending === null || state.requestToken !== null) return;
  state.waitingFor = [];
  if (!state.ready) state.waitingFor.push("ui");
  if (state.session === null) state.waitingFor.push("session");
  else if (!sameScope(state.session, state.pending)) state.waitingFor.push("scope");
  if (state.waitingFor.length > 0) {
    state.phase = "waiting";
    return;
  }
  if (!Number.isSafeInteger(state.sequence) || state.sequence >= Number.MAX_SAFE_INTEGER) {
    throw new RangeError("Reference coordinator token sequence exhausted");
  }
  state.sequence += 1;
  state.requestToken = `resolve:${state.sequence}`;
  state.phase = "resolving";
  effects.push({
    type: "RESOLVE",
    token: state.requestToken,
    runId: state.pending.runId,
    accountId: state.pending.accountId,
    workspaceId: state.pending.workspaceId,
  });
}

function reportError(state, effects, reason, retryable, token = null) {
  clearRequest(state);
  state.phase = "error";
  state.displayed = null;
  state.waitingFor = [];
  state.error = { reason, retryable };
  effects.push({ type: "CLEAR_CONTENT" });
  const errorEffect = { type: "SHOW_ERROR", reason, retryable };
  if (token !== null) errorEffect.token = token;
  effects.push(errorEffect);
}

function tokenMatches(state, event, phase = null) {
  return state.requestToken !== null
    && event.token === state.requestToken
    && (phase === null || state.phase === phase);
}

function exactTarget(left, right) {
  return TARGET_IDS.every((key) => left[key] === right[key]);
}

/** Start one coordinator lifetime. Persisting/restarting it is out of scope. */
export function initialState() {
  return {
    revision: 0,
    phase: "idle",
    ready: false,
    session: null,
    navigationClaimed: false,
    pending: null,
    requestToken: null,
    resolvedTarget: null,
    displayed: null,
    error: null,
    seenIntentIds: [],
    sequence: 0,
    waitingFor: [],
  };
}

/**
 * Validate a visible effect at the actual UI commit boundary.
 *
 * The host MUST call this guard atomically with the view change on a serialized
 * UI executor, with no asynchronous gap after the check. This is a testable
 * guard, not a native bridge; it cannot stop an adapter that bypasses it.
 * Non-UI effects and malformed inputs are rejected.
 */
export function canCommitUIEffect(state, effect) {
  try {
    if (!record(state) || !record(effect)
        || !Number.isSafeInteger(state.revision) || state.revision < 0
        || effect.revision !== state.revision
        || !UI_EFFECTS.has(effect.type)) return false;

    switch (effect.type) {
      case "CLEAR_CONTENT":
        // SHOW_ERROR replaces/covers content; a same-batch clear must not erase
        // it if an adapter happens to receive the clear after the error effect.
        return state.displayed === null && state.error === null;

      case "SHOW_ERROR":
        return state.phase === "error"
          && record(state.error)
          && typeof state.error.reason === "string"
          && state.error.reason.trim().length > 0
          && state.error.reason.length <= MAX_REASON_LENGTH
          && typeof state.error.retryable === "boolean"
          && effect.reason === state.error.reason
          && effect.retryable === state.error.retryable;

      case "PRESENT_RESTORED":
        return state.phase === "restored"
          && state.navigationClaimed === false
          && state.ready === true
          && validTarget(effect.target, false)
          && validTarget(state.displayed, false)
          && sameScope(state.session, effect.target)
          && exactTarget(effect.target, state.displayed);

      case "PRESENT_TARGET":
        return state.phase === "presenting"
          && state.ready === true
          && validId(state.requestToken)
          && effect.token === state.requestToken
          && validTarget(effect.target, true)
          && validTarget(state.resolvedTarget, true)
          && record(state.pending)
          && OPEN_IDS.every((key) => validId(state.pending[key]))
          && sameScope(state.session, effect.target)
          && sameScope(state.pending, effect.target)
          && state.pending.runId === effect.target.runId
          && exactTarget(effect.target, state.resolvedTarget);

      default:
        return false;
    }
  } catch {
    return false;
  }
}

/**
 * Pure transition: step(state, event) -> { state, effects }.
 *
 * Pass state returned by initialState/step. Inputs are never modified. Unknown
 * event types and malformed developer-owned session/restoration/manual events
 * throw. Malformed OPEN payloads instead produce an explicit recoverable UI
 * error state, with no guessed route and no acknowledgment.
 */
export function step(previous, event) {
  if (!record(event) || typeof event.type !== "string") {
    throw new TypeError("An event with a string type is required");
  }
  const state = copyState(previous);
  const effects = [];

  switch (event.type) {
    case "OPEN": {
      // Delivery, foreground display, and dismissal do not imply user intent.
      if (event.action !== "open") break;
      if (!OPEN_IDS.every((key) => validId(event[key]))) {
        state.navigationClaimed = true;
        state.pending = null;
        reportError(state, effects, "invalid-notification", false);
        break;
      }
      // Activation IDs, not run/notification IDs, suppress duplicate callbacks.
      if (state.seenIntentIds.includes(event.intentId)) break;
      state.seenIntentIds.push(event.intentId);
      state.navigationClaimed = true;
      state.pending = copyPending(event);
      state.displayed = null;
      state.error = null;
      clearRequest(state);
      effects.push({ type: "CLEAR_CONTENT" });
      startWhenEligible(state, effects);
      break;
    }

    case "SESSION": {
      const session = requireSession(event.session);
      const unchanged = state.session === null && session === null
        || sameScope(state.session, session);
      if (unchanged) break;
      state.session = session;
      state.displayed = null;
      clearRequest(state);
      effects.push({ type: "CLEAR_CONTENT" });
      if (state.pending !== null) {
        state.error = null;
        startWhenEligible(state, effects);
      } else if (state.phase !== "error") {
        state.phase = "idle";
        state.waitingFor = [];
      }
      break;
    }

    case "READY": {
      if (typeof event.ready !== "boolean") {
        throw new TypeError("READY.ready must be a boolean");
      }
      if (event.ready === state.ready) break;
      state.ready = event.ready;
      clearRequest(state);
      if (state.pending !== null) {
        state.error = null;
        startWhenEligible(state, effects);
      }
      break;
    }

    case "RESTORE": {
      const target = requireTarget(event.target, "RESTORE");
      if (state.navigationClaimed || !state.ready || !sameScope(state.session, target)) break;
      state.displayed = copyTarget(target);
      state.phase = "restored";
      effects.push({ type: "PRESENT_RESTORED", target: copyTarget(target) });
      break;
    }

    case "RESOLVED": {
      if (!tokenMatches(state, event, "resolving")) break;
      const target = event.target;
      const pending = state.pending;
      if (!validTarget(target, true)
          || pending === null
          || target.runId !== pending.runId
          || !sameScope(target, pending)) {
        reportError(state, effects, "invalid-resolved-target", true, event.token);
        break;
      }
      state.resolvedTarget = copyTarget(target);
      state.phase = "presenting";
      effects.push({ type: "PRESENT_TARGET", token: event.token, target: copyTarget(target) });
      break;
    }

    case "PRESENTED": {
      if (!tokenMatches(state, event, "presenting")) break;
      if (!validTarget(event.target, true)
          || state.resolvedTarget === null
          || !exactTarget(event.target, state.resolvedTarget)) {
        reportError(state, effects, "presented-target-mismatch", true, event.token);
        break;
      }
      const pending = state.pending;
      const target = copyTarget(state.resolvedTarget);
      state.displayed = copyTarget(target);
      state.phase = "shown";
      state.pending = null;
      state.error = null;
      state.waitingFor = [];
      clearRequest(state);
      effects.push({
        type: "ACKNOWLEDGE_RESULT",
        token: event.token,
        intentId: pending.intentId,
        notificationId: pending.notificationId,
        runId: target.runId,
        accountId: target.accountId,
        workspaceId: target.workspaceId,
        target: copyTarget(target),
      });
      break;
    }

    case "FAILED": {
      if (!tokenMatches(state, event)) break;
      const reason = typeof event.reason === "string"
        && event.reason.trim().length > 0
        && event.reason.length <= MAX_REASON_LENGTH
        ? event.reason : "request-failed";
      reportError(state, effects, reason, event.retryable !== false, event.token);
      break;
    }

    case "RETRY": {
      if (state.pending === null) break;
      clearRequest(state);
      state.error = null;
      startWhenEligible(state, effects);
      break;
    }

    case "MANUAL_NAVIGATION": {
      const target = requireTarget(event.target, "MANUAL_NAVIGATION");
      state.navigationClaimed = true;
      state.pending = null;
      state.error = null;
      state.waitingFor = [];
      clearRequest(state);
      state.phase = "manual";
      if (state.ready && sameScope(state.session, target)) {
        state.displayed = copyTarget(target);
      } else {
        state.displayed = null;
        effects.push({ type: "CLEAR_CONTENT" });
      }
      break;
    }

    default:
      throw new TypeError(`Unknown event type: ${event.type}`);
  }

  if (semanticSignature(state) !== semanticSignature(previous)) {
    if (!Number.isSafeInteger(state.revision)
        || state.revision < 0
        || state.revision >= Number.MAX_SAFE_INTEGER) {
      throw new RangeError("Reference coordinator revision exhausted");
    }
    state.revision += 1;
  }
  const stampedEffects = effects.map((effect) => UI_EFFECTS.has(effect.type)
    ? { ...effect, revision: state.revision }
    : effect);
  return { state, effects: stampedEffects };
}
