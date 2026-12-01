# Continue the public preview

Repository: https://github.com/jsibitoye/continuity-checkpoint-cli

Planned preview tag: `v0.2.1-preview.1`. Package runtime: `0.2.1`.

This is a sanitized public source distribution with separate history. Read
README.md, AGENTS.md and CONTINUATION_STATE.json before making changes.

## Establish current state

1. Read the current remote branch, commit and tree.
2. Inspect the release record and exact-commit CI. A queued run is not a pass.
3. Inspect pilot evidence separately; the initial pilot remains unaccepted until
   its actual producer and recovery results are recorded.
4. Preserve existing work and reconcile pending operations before retrying them.

The initial checkpoint is commit `b7be98f7440751a11165793f28b5ef8820aab401`,
a new root commit with no parents. Do not recreate the repository or import
another repository's history.

## Next acceptance work

Complete public-source review, installed-package release verification and the
independent-project pilot. Record exact artifact hashes and test scope. Publish
the preview tag only after its required checks pass.

Keep private material out of this repository and its CI artifacts. Follow
docs/PRIMARY_PRODUCTION_GATES.md. Do not infer unattended service qualification,
hosted ChatGPT recovery or independent key custody from local mechanism tests.
