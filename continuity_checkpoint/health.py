"""Operational health and observed capacity of the local checkpoint store.

Capacity defaults deliberately fail health before the complete-backup limits:
80% of supported database size / per-table rows, and a 512 MiB free-space floor.
These are operational warning thresholds, not reservations or a guarantee that
the next capture/export can complete. Filesystem observations concern only the
store's filesystem, not a separately configured backup destination.
"""

from datetime import datetime, timezone
import math
import shutil
import sqlite3

from .backup import MAX_DATABASE_BYTES, MAX_RECORDS
from .db import CheckpointError, Store, utcnow
from .ledger import load_state
from .runner import runner_status
from .snapshots import verify_snapshot


DEFAULT_MIN_FREE_BYTES = 512 * 1024 * 1024
DEFAULT_MAX_DATABASE_BYTES = MAX_DATABASE_BYTES * 4 // 5
DEFAULT_MAX_TABLE_RECORDS = MAX_RECORDS * 4 // 5
_TABLES = ("states", "snapshots", "blobs", "actions", "action_events")
_ROW_SCAN_LIMIT = MAX_RECORDS + 1


def _capacity_thresholds(min_free_bytes, max_database_bytes, max_table_records):
    values = {
        "min_free_bytes": (DEFAULT_MIN_FREE_BYTES if min_free_bytes is None else min_free_bytes),
        "max_database_bytes": (DEFAULT_MAX_DATABASE_BYTES if max_database_bytes is None
                               else max_database_bytes),
        "max_table_records": (DEFAULT_MAX_TABLE_RECORDS if max_table_records is None
                              else max_table_records),
    }
    maxima = {"min_free_bytes": (1 << 63) - 1,
              "max_database_bytes": MAX_DATABASE_BYTES, "max_table_records": MAX_RECORDS}
    for name, value in values.items():
        if type(value) is not int or not 0 < value <= maxima[name]:
            raise CheckpointError(f"Capacity {name} must be a positive integer at most {maxima[name]}")
    return values


def assess_capacity(store, *, min_free_bytes=None, max_database_bytes=None,
                    max_table_records=None):
    """Observe bounded record counts and free space without reading blob contents.

Database page/count observations share a SQLite read view. The file-size and
filesystem-space observations follow that view and can change immediately.
Counts at the scan cap are lower bounds rather than claimed exact totals.
"""
    thresholds = _capacity_thresholds(min_free_bytes, max_database_bytes, max_table_records)
    with store.read_transaction():
        page_size = store.conn.execute("PRAGMA page_size").fetchone()[0]
        page_count = store.conn.execute("PRAGMA page_count").fetchone()[0]
        free_pages = store.conn.execute("PRAGMA freelist_count").fetchone()[0]
        counts = {}
        for table in _TABLES:
            # Table names are this fixed internal allowlist; the bound is a SQL
            # parameter. LIMIT prevents a new unbounded row scan on huge stores.
            count = store.conn.execute(
                f"SELECT count(*) FROM (SELECT 1 FROM {table} LIMIT ?)",
                (_ROW_SCAN_LIMIT,),
            ).fetchone()[0]
            counts[table] = {"observed_rows": count, "exact": count < _ROW_SCAN_LIMIT}
    store_file_bytes = store.path.stat().st_size
    page_bytes = page_count * page_size
    database_bytes = max(store_file_bytes, page_bytes)
    disk = shutil.disk_usage(store.path)
    reasons = []
    if database_bytes >= thresholds["max_database_bytes"]:
        reasons.append("database_size_threshold_reached")
    for table, record in counts.items():
        if record["observed_rows"] >= thresholds["max_table_records"]:
            reasons.append(f"table_record_threshold_reached:{table}")
    if disk.free < thresholds["min_free_bytes"]:
        reasons.append("store_filesystem_low_free_space")
    return {
        "observed": True, "healthy": not reasons, "observed_utc": utcnow(),
        "store_id": store.store_id, "reasons": reasons, "thresholds": thresholds,
        "database": {"observed_bytes": database_bytes, "file_bytes": store_file_bytes,
                     "page_bytes": page_bytes, "page_size": page_size,
                     "page_count": page_count, "reusable_pages": free_pages,
                     "reusable_bytes": free_pages * page_size},
        "tables": counts, "row_scan_limit_per_table": _ROW_SCAN_LIMIT,
        "filesystem": {"path": str(store.path), "total_bytes": disk.total,
                       "used_bytes": disk.used, "free_bytes": disk.free},
        "complete_backup_limits": {"database_bytes": MAX_DATABASE_BYTES,
                                   "records_per_table": MAX_RECORDS},
        "scope": "Observed local store capacity; free space is not reserved and can change immediately. "
                 "Backup-destination capacity and future operation success are not established.",
    }


def assess_health(config, *, max_age=None, require_running=False, min_free_bytes=None,
                  max_database_bytes=None, max_table_records=None):
    max_age = (config.interval_seconds * 2 + config.quiet_seconds + 30) if max_age is None else max_age
    if type(max_age) not in (int, float) or not 0 < max_age <= 31_536_000 or not math.isfinite(max_age):
        raise CheckpointError("Maximum checkpoint age must be finite, positive and at most one year")
    thresholds = _capacity_thresholds(min_free_bytes, max_database_bytes, max_table_records)
    status = runner_status(config)
    reasons = []
    for field, reason in (("configuration_matches", "configuration_changed"),
                          ("store_matches", "store_replaced"),
                          ("project_matches", "project_mismatch")):
        if not status[field]:
            reasons.append(reason)
    if status["interrupted"]:
        reasons.append("runner_interrupted")
    if require_running and not status["runner_active"]:
        reasons.append("runner_not_running")
    record = status["record"] or {}
    if record.get("phase") == "error":
        reasons.append("last_capture_failed")
    last = record.get("last_verified")
    age = None
    capacity = {"observed": False, "healthy": False, "thresholds": thresholds,
                "reasons": ["capacity_observation_failed"]}
    if not last:
        reasons.append("no_verified_capture")
    else:
        if last.get("config_sha256") != config.sha256:
            reasons.append("last_capture_used_different_configuration")
    try:
        with Store(config.store) as store:
            try:
                capacity = assess_capacity(store, **thresholds)
                reasons.extend(capacity["reasons"])
                if status["store_id"] != store.store_id:
                    reasons.append("store_changed_during_health_check")
            except (CheckpointError, OSError, sqlite3.Error) as exc:
                capacity["error"] = str(exc)
                reasons.append("capacity_observation_failed")
            if last:
                try:
                    finished = datetime.fromisoformat(last["finished_utc"])
                    if finished.tzinfo is None or finished.utcoffset() is None:
                        raise ValueError("timezone missing")
                    age = (datetime.now(timezone.utc) - finished).total_seconds()
                    if age < -5:
                        reasons.append("checkpoint_time_is_in_the_future")
                    elif age > max_age:
                        reasons.append("checkpoint_is_too_old")
                    verified = verify_snapshot(store, last["snapshot_id"])
                    if verified["manifest_sha256"] != last["verified_snapshot"]["manifest_sha256"]:
                        reasons.append("checkpoint_receipt_mismatch")
                    if load_state(store)["revision"] != last["state_revision"]:
                        reasons.append("newer_requirements_not_checkpointed")
                except (CheckpointError, KeyError, ValueError, TypeError, OSError, sqlite3.Error) as exc:
                    reasons.append("checkpoint_verification_failed")
                    status["verification_error"] = str(exc)
    except (CheckpointError, OSError, sqlite3.Error) as exc:
        capacity = {"observed": False, "healthy": False, "thresholds": thresholds,
                    "reasons": ["capacity_observation_failed"], "error": str(exc)}
        reasons.append("capacity_observation_failed")
        if last:
            reasons.append("checkpoint_verification_failed")
            status["verification_error"] = str(exc)
    return {"healthy": not reasons, "observed_utc": utcnow(), "reasons": reasons,
            "last_verified_age_seconds": age, "maximum_age_seconds": max_age,
            "require_running": require_running, "status": status, "capacity": capacity,
            "scope": "Local capture health, saved-checkpoint integrity and observed store capacity; "
                     "current source bytes are not re-captured",
            "remote_durability": "not_established"}
