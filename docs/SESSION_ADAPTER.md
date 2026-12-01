# Optional active-session adapter

The Python session state machine freezes source and records intent.
`scripts/session_bridge.js` performs provider operations through explicitly
supplied, authorized tools. Both must come from the same verified revision.

This is a reference integration for an active ChatGPT environment exposing the
required GitHub, Library and local execution capabilities. It is not a generic
OpenAI API or Agents SDK integration. These capabilities are not provided by
installing the Python package; check availability in the current environment.

## Destination and source contract

The bridge requires an authenticated **private** GitHub repository and a
**non-default** batch branch. Keep these checks. Publishing this utility's source
does not authorize publishing the user's captured project.

The transfer profile supports SHA-1 Git repositories, at most 2,000 regular
tracked files and 8 MiB of source. Symlinks and submodules are excluded. Git is
required. Track `AGENTS.md`, `CONTINUE_HERE.md` and `CONTINUATION_STATE.json`
in the protected project.

Save current requirements first. Start with the authenticated accepted base and
one coherent local commit directly above it. Keep the operational store, session
directory and encryption key outside the protected checkout.

## Prepare

Uppercase arguments below are caller-supplied values. Obtain the full base
commit through authenticated provider readback.

```sh
continuity-checkpoint --store STORE session-prepare \
  --workspace CHECKOUT --batch-id UNIQUE_BATCH_ID \
  --repository OWNER/PRIVATE_REPOSITORY --branch batches/UNIQUE_BATCH_ID \
  --expected-base AUTHENTICATED_BASE_COMMIT \
  --directory PRIVATE_SESSION_DIRECTORY
```

Preparation verifies the workspace and index against the local commit, captures
the selected source and state, and records publication intent. It writes a sealed
plan and source payload. A batch ID cannot be rebound to different contents.

The provider may assign a different commit identity from the local commit.
Acceptance compares the source tree, expected parent and operation marker,
followed by authenticated readback.

## Execute and reconcile

Resolve the current Library skill and its upload, transfer and download helpers.
Use verified current paths; do not copy helper paths from an earlier session.
The default bridge also requires a working local Python environment and explicit
absolute paths for checkout, workspace root, store, plan and separate key.

Evaluate the verified bridge in the authorized code-mode runtime to obtain
`createSessionBridge`. Supply its `tools` object and the configuration fields
`python`, `checkout`, `workspaceRoot`, `storePath`, `planPath`, `keyPath`,
`uploadHelperPath`, `transferHelperPath` and `downloadHelperPath`. Run
`bridge.run()`.

The stages are:

1. Publish source through guarded Git operations and read back the exact branch,
   commit, tree, parent and marker.
2. Export an encrypted complete backup, transfer it, retrieve the exact saved
   version, and import and verify it against the frozen source and receipt.
3. Save and retrieve a separate completion receipt for that backup.

The bridge does not merge into the default branch. Exact-commit CI and integration
remain separate acceptance steps. Do not commit private stores, keys, signed
URLs, raw transfer responses or provider file locators.

On interruption, inspect `session-status --plan PLAN` with the correct `--store`.
Reconcile provider state before retrying effects. An empty or ambiguous lookup
does not prove an upload never happened. Completed reruns revalidate the exact
saved backup version; missing or changed artifacts fail rather than trigger a
replacement upload.

After recovering a complete backup and its separate key:

```sh
continuity-checkpoint backup-import \
  --file SAVED_BACKUP --key-file SEPARATE_KEY --target NEW_STORE
continuity-checkpoint --store NEW_STORE session-recover \
  --batch-id SAVED_BATCH_ID --directory NEW_PRIVATE_SESSION_DIRECTORY
```

Reconnect the recovered plan to currently authorized tools, preserving newer
source, requirements and receipts.

## Evidence boundary

The adapter cannot run after its active session stops, reconstruct uncaptured
conversation history or ensure independent recovery of an account and its keys.
Mocked contract tests are not evidence of a live provider operation. Supplied
observation JSON does not authenticate itself.

Acceptance requires actual provider readback and retrieved-backup verification.
See [the acceptance gates](PRIMARY_PRODUCTION_GATES.md). Missing capabilities
mean the integration is unavailable in that environment; do not extract
credentials or invent a successful operation.
