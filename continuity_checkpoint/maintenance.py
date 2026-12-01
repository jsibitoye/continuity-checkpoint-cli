"""Whole-store verification, guarded migration, and explicit snapshot retention."""

import json
import math
import sqlite3
import time
import uuid

from .backup import _inspect_store, export_backup
from .db import (CheckpointError, CURRENT_SCHEMA_VERSION, SNAPSHOTS_V2,
                 utcnow, validate_schema)


def _deadline(timeout):
    if type(timeout) not in (int, float) or not 0.1 <= timeout <= 3600 or not math.isfinite(timeout):
        raise CheckpointError("Maintenance timeout must be between 0.1 and 3600 seconds")
    return time.monotonic() + timeout


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining < 0.1:
        raise CheckpointError("Maintenance operation exceeded its cooperative time budget")
    return remaining


def _inventory(store, deadline):
    with store.read_transaction():
        version, values = validate_schema(store.conn)
        if version != store.schema_version or values.get("store_id") != store.store_id:
            raise CheckpointError("Store identity or schema changed on the open connection")
        try:
            return _inspect_store(store, deadline)
        except sqlite3.Error as exc:
            raise CheckpointError(f"Whole-store verification failed: {exc}") from exc


def verify_store(store, *, timeout=30.0):
    """Verify every retained snapshot, blob, state revision and action event."""
    inventory = _inventory(store, _deadline(timeout))
    return {"verified": True, "verified_utc": utcnow(), **inventory,
            "scope": "All retained records in one SQLite view; hashes are not signatures",
            "remote_durability": "not_established"}


def migrate_store(store, backup_path, *, key_path=None, timeout=30.0):
    """Upgrade v1 only after publishing a verified complete-store backup.

    The legacy store's observed row order is preserved. An original historical
    order already changed outside this utility cannot be inferred or repaired.
    """
    if store.schema_version == CURRENT_SCHEMA_VERSION:
        return {"migrated": False, "schema_version": store.schema_version,
                "store_id": store.store_id, "reason": "Already at the current schema"}
    if store.schema_version != 1:
        raise CheckpointError("No supported migration from this store version")
    deadline = _deadline(timeout)
    backup = export_backup(store, backup_path, key_path=key_path, timeout=_remaining(deadline))
    expected = backup["manifest"]["store"]
    old_version, old_identity = store.schema_version, store.store_id
    identity = uuid.uuid4().hex
    try:
        with store.transaction(allow_legacy=True) as conn:
            if _inventory(store, deadline) != expected:
                raise CheckpointError("Store changed after the migration backup; migration was not applied")
            conn.execute(SNAPSHOTS_V2.replace("CREATE TABLE snapshots(", "CREATE TABLE snapshots_upgrade("))
            conn.execute("""INSERT INTO snapshots_upgrade(id,created_utc,state_revision,manifest_json,manifest_sha256)
                SELECT id,created_utc,state_revision,manifest_json,manifest_sha256
                FROM snapshots ORDER BY rowid""")
            conn.execute("DROP TABLE snapshots")
            conn.execute("ALTER TABLE snapshots_upgrade RENAME TO snapshots")
            conn.execute("UPDATE meta SET value='2' WHERE key='format_version'")
            conn.execute("INSERT INTO meta(key,value) VALUES('store_id',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (identity,))
            conn.executemany("INSERT INTO meta(key,value) VALUES(?,?)", [
                ("migration_1_to_2_utc", utcnow()),
                ("migration_1_to_2_backup_sha256", backup["backup_sha256"]),
            ])
            conn.execute("PRAGMA user_version=2")
            store.schema_version, store.store_id = 2, identity
            after = _inventory(store, deadline)
            if after["counts"] != expected["counts"]:
                raise CheckpointError("Migration changed a retained record count")
    except BaseException:
        store.schema_version, store.store_id = old_version, old_identity
        raise
    return {"migrated": True, "from_version": 1, "schema_version": 2,
            "store_id": identity, "backup": backup, "inventory": after,
            "ordering": "Preserved the observed legacy row order; future snapshots use explicit sequence IDs"}


def _plan(store, keep_latest):
    rows = store.conn.execute("SELECT id,seq FROM snapshots ORDER BY seq DESC").fetchall()
    retain, remove = rows[:keep_latest], rows[keep_latest:]
    protected = _incomplete_session_snapshots(store)
    blocked = sorted(protected.intersection(r["id"] for r in remove))
    return {"keep_latest": keep_latest, "retained_snapshot_ids": [r["id"] for r in retain],
            "remove_snapshot_ids": [r["id"] for r in remove],
            "current_snapshots": len(rows), "store_id": store.store_id,
            "protected_session_snapshot_ids": sorted(protected),
            "blocked_snapshot_ids": blocked, "blocked_by_incomplete_sessions": bool(blocked)}


def _incomplete_session_snapshots(store):
    """Do not delete the only frozen source for an unfinished external transfer."""
    from .handoff import _oid
    from .ledger import list_actions
    from .session import _backup_intent, _keys, _validate_plan

    actions = {a["key"]: a for a in list_actions(store)}
    protected = set()
    for action in actions.values():
        intent = action["intent"]
        if intent.get("operation") != "session_source_publication":
            continue
        if set(intent) != {"operation", "plan"}:
            raise CheckpointError("Session source intent is malformed; retention requires reconciliation")
        plan = intent["plan"]
        _validate_plan(plan)
        source_key, backup_key = _keys(plan["batch_id"])
        if action["key"] != source_key or plan["store_id"] != store.store_id or plan["project"] != store.project:
            raise CheckpointError("Session intent identity mismatch; retention requires reconciliation")
        complete = False
        if action["status"] == "confirmed":
            result = action["receipt"]["result"]
            if (result.get("plan_sha256") != plan["plan_sha256"] or
                    not _oid(result.get("commit"), 40) or result.get("tree") != plan["source_tree"]):
                raise CheckpointError("Session source receipt mismatch; retention requires reconciliation")
            backup = actions.get(backup_key)
            if backup is not None:
                if backup["intent"] != _backup_intent(plan, action):
                    raise CheckpointError("Session backup intent mismatch; retention requires reconciliation")
                if backup["status"] == "confirmed":
                    receipt = backup["receipt"]["result"]
                    complete = (receipt.get("plan_sha256") == plan["plan_sha256"] and
                                receipt.get("retrieved_backup_verified") is True and receipt.get("encrypted") is True)
        if not complete:
            if store.conn.execute("SELECT 1 FROM snapshots WHERE id=?", (plan["snapshot_id"],)).fetchone() is None:
                raise CheckpointError("An incomplete session snapshot is missing; recover it before retention")
            protected.add(plan["snapshot_id"])
    return protected


def prune_snapshots(store, keep_latest, *, backup_path=None, key_path=None,
                    apply=False, timeout=30.0):
    """Plan by default; apply only with a newly created, verified full backup.

    Requirement and action histories are never pruned. A successful DELETE makes
    pages reusable inside SQLite; it does not promise physical file shrinkage or
    secure erasure. No scheduled deletion is enabled by this utility.
    """
    if type(keep_latest) is not int or not 1 <= keep_latest <= 100_000:
        raise CheckpointError("keep_latest must be an integer from 1 to 100000")
    if store.schema_version != 2:
        raise CheckpointError("Migrate the store before managing snapshot retention")
    deadline = _deadline(timeout)
    with store.read_transaction():
        before = _inventory(store, deadline)
        plan = _plan(store, keep_latest)
    if apply and plan["blocked_by_incomplete_sessions"]:
        raise CheckpointError("Retention would remove an incomplete session snapshot; reconcile its publication and backup first")
    if not apply or not plan["remove_snapshot_ids"]:
        return {"applied": False, **plan, "backup_required_for_apply": True,
                "reason": "Incomplete session snapshots must be preserved" if plan["blocked_by_incomplete_sessions"] else
                          "Plan only" if not apply else "Nothing to prune"}
    if backup_path is None:
        raise CheckpointError("Applying retention requires a new verified backup destination")
    backup = export_backup(store, backup_path, key_path=key_path, timeout=_remaining(deadline))
    if backup["manifest"]["store"] != before:
        raise CheckpointError("Store changed after the retention plan; no snapshots were pruned")
    with store.transaction() as conn:
        if _inventory(store, deadline) != backup["manifest"]["store"]:
            raise CheckpointError("Store changed after backup; no snapshots were pruned")
        if _plan(store, keep_latest) != plan:
            raise CheckpointError("Retention plan changed; no snapshots were pruned")
        conn.executemany("DELETE FROM snapshots WHERE id=?", [(sid,) for sid in plan["remove_snapshot_ids"]])
        referenced = set()
        for row in conn.execute("SELECT manifest_json FROM snapshots"):
            referenced.update(item["sha256"] for item in json.loads(row[0])["files"])
        unused = [row[0] for row in conn.execute("SELECT sha256 FROM blobs") if row[0] not in referenced]
        conn.executemany("DELETE FROM blobs WHERE sha256=?", [(sha,) for sha in unused])
        after = _inventory(store, deadline)
    return {"applied": True, **plan, "removed_snapshots": len(plan["remove_snapshot_ids"]),
            "removed_blobs": len(unused), "backup": backup, "inventory": after,
            "state_and_action_history_preserved": True,
            "physical_file_shrinkage": "not_requested", "secure_erasure": "not_claimed"}
