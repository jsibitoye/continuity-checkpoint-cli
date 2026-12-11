import test from 'node:test';
import assert from 'node:assert/strict';
import { initialState, step, canCommitUIEffect } from '../router.mjs';

// Synthetic behavior checks for the proposed reducer. No ChatGPT/iOS code is run.
const session = { accountId: 'account-A', workspaceId: 'workspace-A' };
const target = (runId = 'run-B', overrides = {}) => ({
  ...session, runId, conversationId: `conversation-for-${runId}`,
  messageId: `message-for-${runId}`, ...overrides,
});
const open = (runId = 'run-B', overrides = {}) => ({
  type: 'OPEN', action: 'open', intentId: `activation-${runId}`,
  notificationId: `notification-${runId}`, runId, ...session, ...overrides,
});
function freeze(value) {
  if (value && typeof value === 'object' && !Object.isFrozen(value)) {
    Object.freeze(value);
    for (const child of Object.values(value)) freeze(child);
  }
  return value;
}
function harness() {
  let state = initialState();
  const effects = [];
  return {
    get state() { return state; }, effects,
    send(event) {
      const output = step(freeze(state), freeze(structuredClone(event)));
      assert.ok(output && output.state && Array.isArray(output.effects));
      state = output.state;
      effects.push(...output.effects);
      return output.effects;
    },
  };
}
function ready(h) {
  h.send({ type: 'SESSION', session });
  h.send({ type: 'READY', ready: true });
}
const ofType = (effects, type) => effects.filter(e => e.type === type);
function one(effects, type) {
  const matches = ofType(effects, type);
  assert.equal(matches.length, 1, `Expected one ${type}: ${JSON.stringify(effects)}`);
  return matches[0];
}
function resolved(h, request, destination = target(request.runId)) {
  return h.send({ type: 'RESOLVED', token: request.token, target: destination });
}
function shown(h, presentation) {
  return h.send({ type: 'PRESENTED', token: presentation.token, target: presentation.target });
}

test('warm app opens the exact notified run and message rather than the restored chat', () => {
  const h = harness(); ready(h);
  h.send({ type: 'RESTORE', target: target('unrelated') });
  const request = one(h.send(open()), 'RESOLVE');
  assert.equal(request.runId, 'run-B');
  assert.equal(request.accountId, session.accountId);
  assert.equal(request.workspaceId, session.workspaceId);
  const presentation = one(resolved(h, request), 'PRESENT_TARGET');
  assert.deepEqual(presentation.target, target());
  assert.equal(ofType(h.effects, 'ACKNOWLEDGE_RESULT').length, 0);
  one(shown(h, presentation), 'ACKNOWLEDGE_RESULT');
  assert.deepEqual(h.state.displayed, target());
});

for (const order of [
  ['open', 'session', 'ready'], ['open', 'ready', 'session'],
  ['session', 'open', 'ready'], ['session', 'ready', 'open'],
  ['ready', 'open', 'session'], ['ready', 'session', 'open'],
]) {
  test(`cold-start intent is retained for initialization order ${order.join(' -> ')}`, () => {
    const h = harness();
    const events = { open: open(), session: { type: 'SESSION', session }, ready: { type: 'READY', ready: true } };
    for (let i = 0; i < order.length; i++) {
      h.send(events[order[i]]);
      assert.equal(ofType(h.effects, 'RESOLVE').length, i === 2 ? 1 : 0);
    }
    const request = one(h.effects, 'RESOLVE');
    one(shown(h, one(resolved(h, request), 'PRESENT_TARGET')), 'ACKNOWLEDGE_RESULT');
    assert.deepEqual(h.state.displayed, target());
  });
}

test('restoration cannot replace a notification waiting for initialization', () => {
  const h = harness(); h.send(open());
  h.send({ type: 'RESTORE', target: target('unrelated') });
  assert.equal(ofType(h.effects, 'PRESENT_RESTORED').length, 0);
  ready(h);
  assert.equal(one(h.effects, 'RESOLVE').runId, 'run-B');
});

test('restoration cannot overwrite a pending or displayed notification target', () => {
  const h = harness(); ready(h);
  const request = one(h.send(open()), 'RESOLVE');
  assert.equal(ofType(h.send({ type: 'RESTORE', target: target('unrelated') }), 'PRESENT_RESTORED').length, 0);
  const presentation = one(resolved(h, request), 'PRESENT_TARGET');
  assert.equal(ofType(h.send({ type: 'RESTORE', target: target('unrelated') }), 'PRESENT_RESTORED').length, 0);
  shown(h, presentation);
  assert.equal(ofType(h.send({ type: 'RESTORE', target: target('unrelated') }), 'PRESENT_RESTORED').length, 0);
  assert.deepEqual(h.state.displayed, target());
});

test('duplicate callbacks for one activation dispatch only once', () => {
  const h = harness(); ready(h); h.send(open()); h.send(open());
  assert.equal(ofType(h.effects, 'RESOLVE').length, 1);
});

test('later deliberate retap of the same notification is allowed with a new activation ID', () => {
  const h = harness(); ready(h);
  const request = one(h.send(open()), 'RESOLVE');
  shown(h, one(resolved(h, request), 'PRESENT_TARGET'));
  const again = one(h.send(open('run-B', { intentId: 'activation-retap' })), 'RESOLVE');
  assert.equal(again.runId, request.runId);
  assert.notEqual(again.token, request.token);
});

test('newest explicit selection wins when older resolution finishes late', () => {
  const h = harness(); ready(h);
  const older = one(h.send(open('run-A')), 'RESOLVE');
  const newer = one(h.send(open('run-B')), 'RESOLVE');
  assert.equal(ofType(resolved(h, older), 'PRESENT_TARGET').length, 0);
  const presentation = one(resolved(h, newer), 'PRESENT_TARGET');
  shown(h, presentation);
  assert.deepEqual(h.state.displayed, target('run-B'));
});

test('a delayed duplicate of an older activation cannot supersede a newer selection', () => {
  const h = harness(); ready(h);
  h.send(open('run-A')); const newest = one(h.send(open('run-B')), 'RESOLVE');
  assert.equal(ofType(h.send(open('run-A')), 'RESOLVE').length, 0);
  shown(h, one(resolved(h, newest), 'PRESENT_TARGET'));
  assert.deepEqual(h.state.displayed, target('run-B'));
});

test('an obsolete presentation acknowledgment cannot complete the newer notification', () => {
  const h = harness(); ready(h);
  const older = one(h.send(open('run-A')), 'RESOLVE');
  const oldPresentation = one(resolved(h, older), 'PRESENT_TARGET');
  const newer = one(h.send(open('run-B')), 'RESOLVE');
  assert.equal(ofType(shown(h, oldPresentation), 'ACKNOWLEDGE_RESULT').length, 0);
  shown(h, one(resolved(h, newer), 'PRESENT_TARGET'));
  assert.deepEqual(h.state.displayed, target('run-B'));
});

test('a historical run retains its original target when a task has moved chats', () => {
  const h = harness(); ready(h);
  const request = one(h.send(open('historical-run')), 'RESOLVE');
  const oldTarget = target('historical-run', { conversationId: 'archived-original-chat', messageId: 'old-result-message' });
  const presentation = one(resolved(h, request, oldTarget), 'PRESENT_TARGET');
  assert.deepEqual(presentation.target, oldTarget);
  shown(h, presentation);
  assert.equal(h.state.displayed.conversationId, 'archived-original-chat');
});

test('a resolver returning a different run is rejected rather than substituted', () => {
  const h = harness(); ready(h); const request = one(h.send(open()), 'RESOLVE');
  const effects = resolved(h, request, target('latest-run'));
  one(effects, 'SHOW_ERROR');
  assert.equal(ofType(effects, 'PRESENT_TARGET').length, 0);
  assert.equal(ofType(h.effects, 'ACKNOWLEDGE_RESULT').length, 0);
});

for (const field of ['accountId', 'workspaceId']) {
  test(`resolver cannot cross the selected ${field}`, () => {
    const h = harness(); ready(h); const request = one(h.send(open()), 'RESOLVE');
    const effects = resolved(h, request, target('run-B', { [field]: 'different-scope' }));
    one(effects, 'SHOW_ERROR');
    assert.equal(ofType(effects, 'PRESENT_TARGET').length, 0);
  });
}

test('wrong account waits and only resolves after an explicit matching session', () => {
  const h = harness();
  h.send({ type: 'READY', ready: true });
  h.send({ type: 'SESSION', session: { ...session, accountId: 'other-account' } });
  h.send(open());
  assert.equal(ofType(h.effects, 'RESOLVE').length, 0);
  one(h.send({ type: 'SESSION', session }), 'RESOLVE');
});

test('session change invalidates old work and clears old visible content', () => {
  const h = harness(); ready(h);
  const first = one(h.send(open('run-A')), 'RESOLVE');
  shown(h, one(resolved(h, first), 'PRESENT_TARGET'));
  const pending = one(h.send(open('run-B')), 'RESOLVE');
  h.send({ type: 'SESSION', session: { accountId: 'other-account', workspaceId: 'other-workspace' } });
  assert.equal(h.state.displayed, null);
  assert.equal(ofType(resolved(h, pending), 'PRESENT_TARGET').length, 0);
  const retried = one(h.send({ type: 'SESSION', session }), 'RESOLVE');
  assert.notEqual(retried.token, pending.token);
});

test('temporarily losing UI readiness retains intent and invalidates old callbacks', () => {
  const h = harness(); ready(h); const old = one(h.send(open()), 'RESOLVE');
  h.send({ type: 'READY', ready: false });
  assert.equal(ofType(resolved(h, old), 'PRESENT_TARGET').length, 0);
  const renewed = one(h.send({ type: 'READY', ready: true }), 'RESOLVE');
  assert.notEqual(renewed.token, old.token);
  shown(h, one(resolved(h, renewed), 'PRESENT_TARGET'));
  assert.deepEqual(h.state.displayed, target());
});

test('temporary failure offers an explicit error and a fresh-token retry', () => {
  const h = harness(); ready(h); const old = one(h.send(open()), 'RESOLVE');
  one(h.send({ type: 'FAILED', token: old.token, reason: 'offline', retryable: true }), 'SHOW_ERROR');
  assert.equal(ofType(h.effects, 'ACKNOWLEDGE_RESULT').length, 0);
  const retry = one(h.send({ type: 'RETRY' }), 'RESOLVE');
  assert.notEqual(retry.token, old.token);
  assert.equal(ofType(resolved(h, old), 'PRESENT_TARGET').length, 0);
  shown(h, one(resolved(h, retry), 'PRESENT_TARGET'));
  assert.deepEqual(h.state.displayed, target());
});

test('unavailable target yields a visible failure without a fallback conversation', () => {
  const h = harness(); ready(h); const request = one(h.send(open()), 'RESOLVE');
  const effects = h.send({ type: 'FAILED', token: request.token, reason: 'unavailable', retryable: false });
  one(effects, 'SHOW_ERROR');
  assert.equal(ofType(effects, 'PRESENT_TARGET').length, 0);
  assert.equal(ofType(effects, 'PRESENT_RESTORED').length, 0);
  assert.equal(ofType(h.send({ type: 'RESTORE', target: target('unrelated') }), 'PRESENT_RESTORED').length, 0);
});

test('displaying only the correct conversation without the notified message is not success', () => {
  const h = harness(); ready(h); const request = one(h.send(open()), 'RESOLVE');
  const presentation = one(resolved(h, request), 'PRESENT_TARGET');
  const effects = h.send({ type: 'PRESENTED', token: presentation.token, target: { ...presentation.target, messageId: 'different-message' } });
  one(effects, 'SHOW_ERROR');
  assert.equal(ofType(h.effects, 'ACKNOWLEDGE_RESULT').length, 0);
});

test('a missing result message identifier is a resolver failure', () => {
  const h = harness(); ready(h); const request = one(h.send(open()), 'RESOLVE');
  const bad = target(); delete bad.messageId;
  one(resolved(h, request, bad), 'SHOW_ERROR');
  assert.equal(ofType(h.effects, 'PRESENT_TARGET').length, 0);
});

test('manual user navigation cancels obsolete notification work', () => {
  const h = harness(); ready(h); const request = one(h.send(open()), 'RESOLVE');
  const chosen = target('manual-choice');
  h.send({ type: 'MANUAL_NAVIGATION', target: chosen });
  assert.equal(ofType(resolved(h, request), 'PRESENT_TARGET').length, 0);
  assert.deepEqual(h.state.displayed, chosen);
});

test('dismissals and foreground deliveries do not navigate', () => {
  const h = harness(); ready(h);
  h.send(open('run-A', { action: 'dismiss' }));
  h.send(open('run-B', { action: 'foreground' }));
  assert.equal(ofType(h.effects, 'RESOLVE').length, 0);
  assert.equal(ofType(h.effects, 'PRESENT_TARGET').length, 0);
});

test('malformed open produces a useful error and supersedes older in-flight intent', () => {
  const h = harness(); ready(h); const old = one(h.send(open('run-A')), 'RESOLVE');
  const invalid = open('run-B'); delete invalid.runId;
  one(h.send(invalid), 'SHOW_ERROR');
  assert.equal(ofType(resolved(h, old), 'PRESENT_TARGET').length, 0);
  assert.equal(ofType(h.send({ type: 'RESTORE', target: target('unrelated') }), 'PRESENT_RESTORED').length, 0);
});

test('repeated readiness and session signals do not redispatch an active resolution', () => {
  const h = harness(); ready(h); h.send(open()); ready(h);
  assert.equal(ofType(h.effects, 'RESOLVE').length, 1);
});

test('duplicate display acknowledgments are idempotent', () => {
  const h = harness(); ready(h); const request = one(h.send(open()), 'RESOLVE');
  const presentation = one(resolved(h, request), 'PRESENT_TARGET');
  shown(h, presentation); shown(h, presentation);
  assert.equal(ofType(h.effects, 'ACKNOWLEDGE_RESULT').length, 1);
});

test('commit guard rejects restoration deferred until after a selected result is shown', () => {
  const h = harness(); ready(h);
  const oldRestore = one(h.send({ type: 'RESTORE', target: target('unrelated') }), 'PRESENT_RESTORED');
  assert.equal(canCommitUIEffect(h.state, oldRestore), true);
  const request = one(h.send(open()), 'RESOLVE');
  shown(h, one(resolved(h, request), 'PRESENT_TARGET'));
  assert.equal(canCommitUIEffect(h.state, oldRestore), false);
});

test('commit guard prevents a deferred clear from erasing the confirmed target', () => {
  const h = harness(); ready(h);
  const effects = h.send(open());
  const oldClear = one(effects, 'CLEAR_CONTENT');
  assert.equal(canCommitUIEffect(h.state, oldClear), true);
  const request = one(effects, 'RESOLVE');
  shown(h, one(resolved(h, request), 'PRESENT_TARGET'));
  assert.equal(canCommitUIEffect(h.state, oldClear), false);
});

test('commit guard invalidates a delayed error when retry succeeds', () => {
  const h = harness(); ready(h); const first = one(h.send(open()), 'RESOLVE');
  const oldError = one(h.send({ type: 'FAILED', token: first.token, reason: 'offline', retryable: true }), 'SHOW_ERROR');
  assert.equal(h.state.requestToken, null);
  assert.equal(canCommitUIEffect(h.state, oldError), true);
  const retry = one(h.send({ type: 'RETRY' }), 'RESOLVE');
  shown(h, one(resolved(h, retry), 'PRESENT_TARGET'));
  assert.equal(canCommitUIEffect(h.state, oldError), false);
});

test('commit guard prioritizes the error view over a same-batch clear', () => {
  const h = harness(); ready(h);
  const invalid = open(); delete invalid.runId;
  const effects = h.send(invalid);
  assert.equal(canCommitUIEffect(h.state, one(effects, 'CLEAR_CONTENT')), false);
  assert.equal(canCommitUIEffect(h.state, one(effects, 'SHOW_ERROR')), true);
});

test('commit guard rejects an obsolete presentation before it mutates the view', () => {
  const h = harness(); ready(h);
  const first = one(h.send(open('run-A')), 'RESOLVE');
  const stalePresentation = one(resolved(h, first), 'PRESENT_TARGET');
  assert.equal(canCommitUIEffect(h.state, stalePresentation), true);
  h.send(open('run-B'));
  assert.equal(canCommitUIEffect(h.state, stalePresentation), false);
});

test('commit guard invalidates presentation on manual navigation and readiness loss', () => {
  for (const invalidator of [
    { type: 'MANUAL_NAVIGATION', target: target('manual') },
    { type: 'READY', ready: false },
    { type: 'SESSION', session: null },
  ]) {
    const h = harness(); ready(h); const request = one(h.send(open()), 'RESOLVE');
    const presentation = one(resolved(h, request), 'PRESENT_TARGET');
    h.send(invalidator);
    assert.equal(canCommitUIEffect(h.state, presentation), false, invalidator.type);
  }
});

test('no-op lifecycle and duplicate callback events do not invalidate a valid presentation', () => {
  const h = harness(); ready(h); const request = one(h.send(open()), 'RESOLVE');
  const presentation = one(resolved(h, request), 'PRESENT_TARGET');
  const revision = h.state.revision;
  ready(h); h.send(open());
  h.send({ type: 'RESOLVED', token: 'obsolete-token', target: target('unrelated') });
  assert.equal(h.state.revision, revision);
  assert.equal(canCommitUIEffect(h.state, presentation), true);
});

test('commit guard rejects malformed or nonvisual effects', () => {
  const h = harness(); ready(h); const request = one(h.send(open()), 'RESOLVE');
  for (const effect of [null, {}, { type: 'PRESENT_TARGET' }, request]) {
    assert.equal(canCommitUIEffect(h.state, effect), false);
  }
});
