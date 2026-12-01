"""Bounded scheduled-backup operations with verified, durable receipts.

This module writes only to the configured filesystem. It neither transports
artifacts to a remote provider nor establishes an independent failure domain.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import uuid

from .backup import export_backup, verify_backup
from .db import CheckpointError, Store, _checked_path, canonical, digest, utcnow
from .project import _number, _path, _unique
from .runner import _atomic_json, _private_fd


MAX_CONFIG_BYTES = 64 * 1024
MAX_STATUS_BYTES = 64 * 1024
_SCOPE = "Configured destination filesystem; remote retention and independent failure domain are not established."


class BackupBusy(CheckpointError):
    """Another cooperating backup cycle owns this store's lock."""


@dataclass(frozen=True)
class BackupConfig:
    path: Path
    project: str
    store: Path
    backup_directory: Path
    key_file: Path | None
    timeout_seconds: float
    maximum_age_seconds: float
    sha256: str


def load_backup_config(path):
    """Load strict JSON; relative paths resolve against the configuration file."""
    path = _checked_path(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise CheckpointError("Backup configuration must be a regular file")
            payload = handle.read(MAX_CONFIG_BYTES + 1)
        if len(payload) > MAX_CONFIG_BYTES:
            raise CheckpointError("Backup configuration exceeds 64 KiB")
        value = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique)
    except (OSError, ValueError, RecursionError) as exc:
        raise CheckpointError(f"Cannot read backup configuration: {exc}") from exc
    required = {"format_version", "project", "store", "backup_directory"}
    optional = {"key_file", "timeout_seconds", "maximum_age_seconds"}
    if type(value) is not dict or not required.issubset(value) or set(value) - required - optional:
        raise CheckpointError("Backup configuration requires format_version, project, store and backup_directory; optional fields are key_file, timeout_seconds and maximum_age_seconds")
    if type(value["format_version"]) is not int or value["format_version"] != 1:
        raise CheckpointError("Unsupported backup configuration version")
    project = value["project"]
    if (type(project) is not str or not project.strip() or len(project) > 200
            or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in project)):
        raise CheckpointError("Backup project must be a nonempty name of at most 200 characters")
    store = _path(value["store"], path.parent, "store")
    directory = _path(value["backup_directory"], path.parent, "backup_directory")
    key = _path(value["key_file"], path.parent, "key_file") if "key_file" in value else None
    if not store.parent.is_dir() or not directory.is_dir():
        raise CheckpointError("Backup store parent and backup_directory must already be directories")
    if store.is_relative_to(directory):
        raise CheckpointError("The live store must be outside backup_directory")
    if key is not None and (key.is_relative_to(directory) or key in (store, path)):
        raise CheckpointError("The encryption key must be separate from the store/configuration and outside backup_directory")
    if path.is_relative_to(directory):
        raise CheckpointError("Backup configuration must be outside backup_directory")
    timeout = _number(value.get("timeout_seconds", 60), "timeout_seconds", 1, 3600)
    maximum_age = _number(value.get("maximum_age_seconds", 900), "maximum_age_seconds", 1, 31_536_000)
    normalized = {"format_version": 1, "project": project, "store": str(store),
                  "backup_directory": str(directory), "key_file": str(key) if key else None,
                  "timeout_seconds": timeout, "maximum_age_seconds": maximum_age}
    return BackupConfig(path, project, store, directory, key, timeout, maximum_age,
                        digest(canonical(normalized).encode("utf-8")))


def _paths(config):
    return {"lock": Path(str(config.store) + ".backup.lock"),
            "status": Path(str(config.store) + ".backup.status.json")}


@contextmanager
def backup_lock(config):
    """Serialize cooperating exporters for a store; closing releases the lock."""
    try:
        fd = _private_fd(_paths(config)["lock"], os.O_RDWR | os.O_CREAT)
    except OSError as exc:
        raise CheckpointError(f"Cannot open backup-cycle lock: {exc}") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupBusy("Another backup cycle is active for this store") from exc
        yield
    finally:
        os.close(fd)


def _token(value, length):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{%d}" % length, value) is not None


def _timestamp(value):
    if type(value) is not str:
        return False
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.tzinfo is not None and parsed.utcoffset() is not None
    except ValueError:
        return False


def _record_path(value):
    return (type(value) is str and Path(value).is_absolute()
            and not any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value))


def _success_record(value):
    if type(value) is not dict:
        return False
    required = {"ok", "status", "operation_id", "started_utc", "finished_utc",
                "config_sha256", "store_id", "backup_path", "verified_backup",
                "remote_durability", "scope"}
    receipt = value.get("verified_backup")
    return (set(value) == required and value.get("ok") is True
            and value.get("status") == "verified" and _token(value.get("operation_id"), 32)
            and _timestamp(value.get("started_utc")) and _timestamp(value.get("finished_utc"))
            and _token(value.get("config_sha256"), 64) and _token(value.get("store_id"), 32)
            and _record_path(value.get("backup_path")) and type(receipt) is dict
            and receipt.get("verified") is True and type(receipt.get("encrypted")) is bool
            and all(_token(receipt.get(key), 64) for key in
                    ("backup_sha256", "database_sha256", "logical_sha256"))
            and all(type(receipt.get(key)) is int and receipt[key] > 0 for key in
                    ("backup_bytes", "database_bytes"))
            and _token(receipt.get("store_id"), 32) and type(receipt.get("manifest")) is dict
            and type(receipt.get("high_water_marks")) is dict
            and value.get("remote_durability") == "not_established" and value.get("scope") == _SCOPE)


def _read_record(path):
    if not path.exists() and not path.is_symlink():
        return None
    try:
        fd = _private_fd(path, os.O_RDONLY)
        with os.fdopen(fd, "rb") as handle:
            payload = handle.read(MAX_STATUS_BYTES + 1)
        if len(payload) > MAX_STATUS_BYTES:
            raise CheckpointError("Backup status exceeds 64 KiB")
        value = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique)
    except (OSError, ValueError, RecursionError) as exc:
        raise CheckpointError(f"Cannot read backup status: {exc}") from exc
    required = {"format_version", "project", "config_sha256", "store_id", "operation_id",
                "pid", "updated_utc", "phase", "attempt", "last_verified", "scope"}
    if (type(value) is not dict or set(value) != required
            or type(value.get("format_version")) is not int or value["format_version"] != 1
            or value.get("phase") not in ("running", "complete", "error")
            or type(value.get("attempt")) is not dict
            or (value.get("last_verified") is not None and not _success_record(value["last_verified"]))
            or not _token(value.get("config_sha256"), 64)
            or (value.get("store_id") is not None and not _token(value["store_id"], 32))
            or not _token(value.get("operation_id"), 32)
            or type(value.get("pid")) is not int or value["pid"] <= 0
            or not _timestamp(value.get("updated_utc")) or value.get("scope") != _SCOPE
            or type(value.get("project")) is not str or not value["project"].strip()
            or len(value["project"]) > 200
            or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value["project"])):
        raise CheckpointError("Stored backup status is malformed or unsupported")
    attempt, phase = value["attempt"], value["phase"]
    valid = (attempt.get("operation_id") == value["operation_id"]
             and _timestamp(attempt.get("started_utc")))
    if phase == "complete":
        valid = valid and _success_record(attempt) and value["store_id"] is not None
    elif phase == "running":
        valid = (valid and attempt.get("ok") is False and attempt.get("status") == "running"
                 and _record_path(attempt.get("backup_path")) and value["store_id"] is not None)
    else:
        valid = (valid and attempt.get("ok") is False and attempt.get("status") == "error"
                 and _timestamp(attempt.get("finished_utc")) and type(attempt.get("error")) is str
                 and (attempt.get("attempted_backup_path") is None
                      or _record_path(attempt["attempted_backup_path"]))
                 and attempt.get("backup_outcome") in
                     ("not_established", "published_but_success_not_established",
                      "verified_but_success_receipt_incomplete"))
    if not valid:
        raise CheckpointError("Stored backup attempt is malformed or unsupported")
    # Reject non-finite numbers and values outside the store's canonical JSON contract.
    canonical(value)
    return value


def _write_record(config, operation, store_id, phase, attempt, last_verified):
    path = _paths(config)["status"]
    # Do not replace insecure metadata files merely because os.replace permits it.
    if path.exists() or path.is_symlink():
        fd = _private_fd(path, os.O_RDONLY)
        os.close(fd)
    record = {"format_version": 1, "project": config.project, "config_sha256": config.sha256,
              "store_id": store_id, "operation_id": operation, "pid": os.getpid(),
              "updated_utc": utcnow(), "phase": phase, "attempt": attempt,
              "last_verified": last_verified, "scope": _SCOPE}
    if len(canonical(record).encode("utf-8")) + 1 > MAX_STATUS_BYTES:
        raise CheckpointError("Backup status exceeds 64 KiB")
    _atomic_json(path, record)


def _check_store(store, config, expected_id=None):
    if store.project != config.project:
        raise CheckpointError("Configured backup project does not match the store")
    if store.schema_version != 2 or not store.store_id:
        raise CheckpointError("Scheduled backups require a migrated version 2 store")
    if expected_id is not None and store.store_id != expected_id:
        raise CheckpointError("The checkpoint store was replaced during this backup cycle")
    return store.store_id


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CheckpointError("Backup cycle exceeded its cooperative timeout")
    return remaining


def _new_target(config, store_id):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return config.backup_directory / (f"checkpoint-{store_id}-{stamp}-{uuid.uuid4().hex}.ccbackup")


_RECEIPT_FIELDS = ("backup_sha256", "backup_bytes", "database_sha256", "database_bytes",
                   "store_id", "logical_sha256", "high_water_marks", "encrypted")


def run_backup_cycle(config):
    """Export once, reread the published artifact, then durably record success.

    A failure never replaces the historical success or deletes an artifact.
    Abrupt termination leaves a running record, detectable after its OS lock is gone.
    """
    with backup_lock(config):
        previous = _read_record(_paths(config)["status"])
        last = previous.get("last_verified") if previous else None
        operation, started = uuid.uuid4().hex, utcnow()
        identity, target, published, verified = None, None, False, False
        deadline = time.monotonic() + config.timeout_seconds
        try:
            with Store(config.store) as store:
                identity = _check_store(store, config)
                if last and last.get("store_id") != identity:
                    last = None
                target = _new_target(config, identity)
                attempt = {"ok": False, "status": "running", "started_utc": started,
                           "operation_id": operation, "backup_path": str(target)}
                _write_record(config, operation, identity, "running", attempt, last)
                exported = export_backup(store, target, key_path=config.key_file,
                                         timeout=_remaining(deadline))
                published = True
            receipt = verify_backup(target, key_path=config.key_file, timeout=_remaining(deadline))
            if (not receipt.get("verified") or any(receipt.get(k) != exported.get(k) for k in _RECEIPT_FIELDS)
                    or receipt["store_id"] != identity
                    or receipt["manifest"]["store"]["project"] != config.project
                    or receipt["encrypted"] != (config.key_file is not None)):
                raise CheckpointError("Published backup readback does not match its export receipt")
            with Store(config.store) as current:
                _check_store(current, config, identity)
            _remaining(deadline)
            verified = True
            result = {"ok": True, "status": "verified", "operation_id": operation,
                      "started_utc": started, "finished_utc": utcnow(),
                      "config_sha256": config.sha256, "store_id": identity,
                      "backup_path": str(target), "verified_backup": receipt,
                      "remote_durability": "not_established", "scope": _SCOPE}
            _write_record(config, operation, identity, "complete", result, result)
            return result
        except (CheckpointError, OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            result = {"ok": False, "status": "error", "operation_id": operation,
                      "started_utc": started, "finished_utc": utcnow(), "error": str(exc),
                      "attempted_backup_path": str(target) if target else None,
                      "backup_outcome": "verified_but_success_receipt_incomplete" if verified else
                          ("published_but_success_not_established" if published else "not_established")}
            try:
                _write_record(config, operation, identity, "error", result, last)
            except (CheckpointError, OSError, sqlite3.Error, ValueError, TypeError) as logging_error:
                raise CheckpointError(f"Backup cycle failed ({exc}); its status could not be saved ({logging_error}). Inspect the attempted destination before retrying.") from exc
            raise CheckpointError(f"Backup cycle failed: {exc}; inspect durable backup status before retrying") from exc


def backup_status(config):
    """Observe the last receipt and actual lock; no PID-based liveness assumption."""
    paths = _paths(config)
    active, fd = False, None
    try:
        for _ in range(2):
            if paths["lock"].exists() or paths["lock"].is_symlink():
                fd = _private_fd(paths["lock"], os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    active = True
            # Retain an acquired idle lock through the observation. A busy lock
            # is an active point-in-time sample, never interruption evidence.
            record = _read_record(paths["status"])
            if fd is not None or record is None:
                break
            # A first writer can publish its lock and receipt after the initial
            # absence check. Recheck once without creating pristine sidecars.
        with Store(config.store) as store:
            identity = store.store_id
            project_matches = store.project == config.project
            schema_supported = store.schema_version == 2 and bool(identity)
    finally:
        if fd is not None:
            os.close(fd)
    matches = record is None or record.get("store_id") == identity
    return {"format_version": 1, "project": config.project, "observed_utc": utcnow(),
            "store_id": identity, "store_matches": matches, "project_matches": project_matches,
            "schema_supported": schema_supported,
            "configuration_matches": record is None or record.get("config_sha256") == config.sha256,
            "backup_active": active,
            "interrupted": bool(record and not active and record.get("phase") == "running"),
            "record": record, "scope": _SCOPE}


def assess_backup_health(config, *, max_age=None):
    """Verify the recorded exact artifact and age, not current uncopied store bytes."""
    max_age = config.maximum_age_seconds if max_age is None else max_age
    if type(max_age) not in (int, float) or not math.isfinite(max_age) or not 0 < max_age <= 31_536_000:
        raise CheckpointError("Maximum backup age must be finite, positive and at most one year")
    status = backup_status(config)
    reasons = []
    for field, reason in (("configuration_matches", "configuration_changed"),
                          ("store_matches", "store_replaced"), ("project_matches", "project_mismatch"),
                          ("schema_supported", "unsupported_store_schema")):
        if not status[field]:
            reasons.append(reason)
    if status["interrupted"]:
        reasons.append("backup_interrupted")
    record = status["record"] or {}
    if record.get("phase") == "error":
        reasons.append("last_backup_failed")
    last, age = record.get("last_verified"), None
    if not last:
        reasons.append("no_verified_backup")
    else:
        if last.get("config_sha256") != config.sha256:
            reasons.append("last_backup_used_different_configuration")
        if last.get("store_id") != status["store_id"]:
            reasons.append("last_backup_belongs_to_different_store")
        try:
            if last.get("ok") is not True or last.get("status") != "verified":
                raise ValueError("Historical backup receipt does not represent a verified success")
            finished = datetime.fromisoformat(last["finished_utc"])
            if finished.tzinfo is None or finished.utcoffset() is None:
                raise ValueError("Backup timestamp has no timezone")
            age = (datetime.now(timezone.utc) - finished).total_seconds()
            if age < -5:
                reasons.append("backup_time_is_in_the_future")
            elif age > max_age:
                reasons.append("backup_is_too_old")
            target = _checked_path(last["backup_path"])
            if target.parent != config.backup_directory:
                raise ValueError("Historical backup is outside the configured destination")
            saved = last["verified_backup"]
            receipt = verify_backup(target, key_path=config.key_file, timeout=config.timeout_seconds)
            if (not receipt["verified"] or any(receipt.get(k) != saved.get(k) for k in _RECEIPT_FIELDS)
                    or receipt["store_id"] != last["store_id"]
                    or receipt["manifest"]["store"]["project"] != config.project
                    or receipt["encrypted"] != (config.key_file is not None)):
                reasons.append("backup_receipt_mismatch")
        except (CheckpointError, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            reasons.append("backup_verification_failed")
            status["verification_error"] = str(exc)
    return {"healthy": not reasons, "observed_utc": utcnow(), "reasons": reasons,
            "last_verified_age_seconds": age, "maximum_age_seconds": max_age,
            "status": status, "remote_durability": "not_established",
            "scope": "Recorded backup integrity and age; current uncopied store records and remote retention are not checked."}
