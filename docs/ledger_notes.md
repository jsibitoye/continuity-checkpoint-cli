# State and action ledger: boundaries

The state API appends revisions using an optimistic concurrency guard. A caller
must provide the revision it last read. Existing requirement IDs and text cannot
be dropped or rewritten; a replacement gets a new ID and an explicit supersession
link. Links must resolve to an active requirement without a cycle. Previously
recorded supersession links and decision text remain immutable through this API.
The goal, next steps and unknowns can evolve in a new revision. Decision records
are historical observations, not an automatically interpreted list of current rules.

The checks validate structure and recorded history. They do not determine whether
two active requirements contradict each other, whether the goal change was
authorized, or whether an agent will obey the saved requirements. Acceptance tests
and human review still establish those facts. There is a 2 MiB limit per JSON
payload and a nesting limit of 64; this is a small-project prototype.

The action API records an attempted event before the caller performs an external
action. `begin_action` returns `new_attempt_recorded: true` only when that call
atomically created the attempt; a repeated call with the same key returns `false`.
This marker describes that individual API call, and is not stored as action status.
An adapter may initiate its first service call only after receiving `true`. On
`false`, a lost response, or restart, it must inspect the record and reconcile with
the service instead of treating an uncertain state as permission to run again.
If the process stops after recording the attempt but before calling the service,
recovery still needs a service-specific decision; this prototype has no blind retry
path. Prefer service-supported idempotency keys and authoritative readback where
available. The local ledger alone cannot guarantee exactly-once effects across a
separate service.

The library cannot know whether the external action actually ran. An unconfirmed record is
therefore `uncertain`, with `reconcile_before_retry`. Reusing the same key and intent
does not create a second attempt. Reusing it with different intent is rejected.
A confirmed action gets `do_not_repeat`. The module has no retry or service-call
API and cannot stop unrelated software from ignoring these dispositions.

Confirmation requires a receipt containing an external identifier, a timezone-aware
observation timestamp, a verification label and a result object. The caller must
obtain that receipt from the service or its operation response. The library checks
format and integrity only; it does not authenticate the supplied receipt, verify
that its external identifier matches the intended target, or independently inspect
current external state. Service-specific adapters must do those checks.

Payload SHA-256 checks and logical history checks detect corruption and inconsistent
records. They are not digital signatures. A party that can edit the database and
recompute its hashes can change or erase history without reliable detection.
Use a trusted local store with suitable backups and access controls. SQL writes
outside this library are outside its append-only API contract.

Public API reads check the full saved state history or the action records they
return. Listing actions uses a consistent SQLite read transaction. Action updates
and state writes use the store's write transaction. SQLite coordinates concurrent
writers; calls on a single connection must not be nested or used concurrently.

Implementation references consulted on 30 November 2026:

- Python 3.12 `json`: https://docs.python.org/3.12/library/json.html
- Python 3.12 `datetime`: https://docs.python.org/3.12/library/datetime.html
- Python 3.12 `sqlite3`: https://docs.python.org/3.12/library/sqlite3.html
