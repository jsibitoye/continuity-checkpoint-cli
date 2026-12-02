# Continue the public preview

Repository: https://github.com/jsibitoye/continuity-checkpoint-cli

Preview tag: `v0.2.1-preview.1`. Package runtime: `0.2.1`.

Read README.md, AGENTS.md, CONTINUATION_STATE.json and
[the measured pilot result](docs/PILOT_REPORT.md).

## Saved and verified batches

- Initial public root: `b7be98f7440751a11165793f28b5ef8820aab401`, with no parents.
- Reviewed source: `1d2a039bb475b177d7aa3a80f53abf5c2d166e8b`;
  [run46666645976](https://github.com/jsibitoye/continuity-checkpoint-cli/actions/runs/46666645976)
  passed all three Python jobs and separate synthetic recovery.
- Pilot and publisher: `1d255a5b6cfd8080294e08ff132702ee68cb5ac6`;
  [run46668619250](https://github.com/jsibitoye/continuity-checkpoint-cli/actions/runs/46668619250)
  passed all seven required gate/assembly jobs. Branch publication was skipped.
  The independent project was restored on a separately assigned runner.

The final preview release was published at `13da99d1a6a66197bcaab085ff48f93d585d3f60`.
[Release run46672242240](https://github.com/jsibitoye/continuity-checkpoint-cli/actions/runs/46672242240)
passed all eight jobs, including the publisher. Six uploaded assets were
confirmed by provider readback. Permanent evidence includes per-file recovery
hashes and permission modes. Later documentation batches do not change the
release identity or turn those results into certification of newer runtime code.

The December 2 [public review dossier](docs/review/README.md) supplies a focused
incident report, screenshot transcription, evidence-status matrix and technical
contribution. It does not claim a recovered HAR, complete original transcript,
controlled reproduction of the hosted incident, or upstream acceptance.

## Reconcile release state before acting

1. Read the actual remote main, candidate and tag references.
2. Inspect the [preview release](https://github.com/jsibitoye/continuity-checkpoint-cli/releases/tag/v0.2.1-preview.1)
   and its `PUBLIC_RELEASE_MANIFEST.json` and `SHA256SUMS.txt`.
3. Verify that the current tag points to the tested commit and that the six
   allowlisted assets have matching identities, sizes and digests.
4. If publication is confirmed, treat it as completed: do not recreate the
   repository, republish the tag or upload replacement assets.
5. If publication is incomplete or uncertain, inspect the corresponding workflow
   and provider observations. Absence alone does not authorize repeating an
   uncertain external effect.

The exact source commit and current run/attempt are recorded in release assets.
The release-event workflow reruns all gates before its publication job. That
job verifies the preview destination and tag before uploads and again before
recording confirmation. It refuses overwrites.

## Subsequent work

Collect reproducible external feedback and improve demonstrated gaps. A broad
reuse license remains the rights holder's decision. Preserve the technical
preview's evidence limits and the private-destination session adapter guard.

Keep private material out of source and CI artifacts. The public root history
is deliberately independent; never import another repository's private history.
