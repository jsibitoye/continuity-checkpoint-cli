"""Serialized automatic checkpoint capture with durable, explicit run receipts."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import signal
import sqlite3
import stat
import threading
import uuid

from .db import CheckpointError, Store, _checked_path, canonical, utcnow
from .project import ProjectConfig, WorkspaceChanged, select_files, selection_receipt
from .snapshots import SnapshotChanged, create_snapshot, verify_snapshot


MAX_STATUS_BYTES = 4 * 1024 * 1024
MAX_EVENT_LOG_BYTES = 4 * 1024 * 1024


class RunnerBusy(CheckpointError):
    """Another cooperating runner owns this store's process lock."""


def _paths(config):
    name = str(config.store)
    return {"lock": Path(name + ".runner.lock"), "status": Path(name + ".runner.status.json"),
            "events": Path(name + ".runner.events.jsonl")}


def _private_fd(path, flags):
    _checked_path(path)
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
            raise CheckpointError("Runner metadata must be owned regular files without hard links")
        if info.st_mode & 0o077:
            raise CheckpointError("Runner metadata permissions must exclude group and other access")
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def runner_lock(config):
    """Hold an advisory process lock. Never unlink it while another process waits."""
    try:
        fd = _private_fd(_paths(config)["lock"], os.O_RDWR | os.O_CREAT)
    except OSError as exc:
        raise CheckpointError(f"Cannot open runner lock: {exc}") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RunnerBusy("Another checkpoint runner is active for this store") from exc
        yield
    finally:
        os.close(fd)  # Closing releases the OS lock even after process failure.


def _fsync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_json(path, value):
    _checked_path(path)
    payload = (canonical(value) + "\n").encode("utf-8")
    if len(payload) > MAX_STATUS_BYTES:
        raise CheckpointError("Runner status exceeds the bounded metadata size")
    temporary = path.parent / (".continuity-status-" + uuid.uuid4().hex)
    fd = None
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        if fd is not None:
            os.close(fd)
        temporary.unlink(missing_ok=True)


def _append_event(path, value):
    """Bound operational logs to current + one previous 4 MiB segment.

    These are operational receipts, not the authoritative state/action ledger.
    A killed append may leave an incomplete final line; status is separately
    written atomically and the SQLite checkpoint remains authoritative.
    """
    payload = (canonical(value) + "\n").encode("utf-8")
    if len(payload) > MAX_EVENT_LOG_BYTES:
        raise CheckpointError("Runner event exceeds the bounded log segment size")
    fd = _private_fd(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    try:
        if os.fstat(fd).st_size + len(payload) > MAX_EVENT_LOG_BYTES:
            os.close(fd)
            fd = None
            previous = Path(str(path) + ".1")
            _checked_path(previous)
            os.replace(path, previous)
            _fsync_directory(path.parent)
            fd = _private_fd(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
        view = memoryview(payload)
        while view:
            size = os.write(fd, view)
            if not size:
                raise CheckpointError("Unable to append runner event")
            view = view[size:]
        os.fsync(fd)
    finally:
        if fd is not None:
            os.close(fd)


def _read_status(path):
    if not path.exists():
        if path.is_symlink():
            raise CheckpointError("Runner status cannot be a dangling symlink")
        return None
    fd = _private_fd(path, os.O_RDONLY)
    with os.fdopen(fd, "rb") as handle:
        payload = handle.read(MAX_STATUS_BYTES + 1)
    if len(payload) > MAX_STATUS_BYTES:
        raise CheckpointError("Runner status exceeds the bounded metadata size")
    try:
        value = json.loads(payload)
    except (ValueError, RecursionError) as exc:
        raise CheckpointError("Stored runner status is malformed") from exc
    if type(value) is not dict or value.get("format_version") != 1:
        raise CheckpointError("Unsupported runner status format")
    return value


def runner_status(config):
    """Observe a receipt and the OS lock without inferring liveness from a PID.

    An acquired idle lock is held through receipt and store identity reads.
    A busy lock is an active observation at probe time; the writer may finish
    before this call returns. Neither case guarantees future runner activity.
    """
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
            value = _read_status(paths["status"])
            if fd is not None or value is None:
                break
            # A first writer may create its lock and receipt after the absent
            # lock probe. Recheck once, without creating pristine metadata.
        with Store(config.store) as store:
            identity = store.store_id
            project_matches = store.project == config.project
    finally:
        if fd is not None:
            os.close(fd)
    stale_configuration = bool(value and value.get("config_sha256") != config.sha256)
    store_matches = bool(value is None or value.get("store_id") == identity)
    phase = value.get("phase") if value else None
    return {"format_version": 1, "project": config.project, "observed_utc": utcnow(),
            "runner_active": active, "configuration_matches": not stale_configuration,
            "store_id": identity, "store_matches": store_matches, "project_matches": project_matches,
            "interrupted": bool(value and store_matches and not active and phase in ("capturing", "waiting")),
            "record": value,
            "freshness": "Receipt and lock observation only; activity can change after the probe. "
                         "Current workspace bytes are not checked by status."}


def _status(config, instance, phase, result=None, last_verified=None):
    return {"format_version": 1, "project": config.project, "config_sha256": config.sha256,
            "instance_id": instance["id"], "store_id": instance["store_id"],
            "pid": os.getpid(), "updated_utc": utcnow(),
            "phase": phase, "result": result, "last_verified": last_verified,
            "backup_scope": "Local checkpoint only; remote durability is not established by this runner."}


def _record(config, instance, phase, result, last_verified):
    _append_event(_paths(config)["events"], result)
    _atomic_json(_paths(config)["status"], _status(config, instance, phase, result, last_verified))


def _capture(config, instance, stop_event, *, watching, last_verified):
    started = utcnow()
    _atomic_json(_paths(config)["status"], _status(config, instance, "capturing", last_verified=last_verified))
    published = None
    try:
        if stop_event.is_set():
            result = {"ok": False, "status": "stopped", "started_utc": started,
                      "finished_utc": utcnow(), "checkpoint_completed": False}
            _record(config, instance, "stopped", result, last_verified)
            return result
        first = select_files(config)
        if stop_event.wait(config.quiet_seconds):
            result = {"ok": False, "status": "stopped", "started_utc": started,
                      "finished_utc": utcnow(), "checkpoint_completed": False}
            _record(config, instance, "stopped", result, last_verified)
            return result
        selected = select_files(config)
        if first != selected:
            result = {"ok": False, "status": "deferred", "retryable": True,
                      "started_utc": started, "finished_utc": utcnow(),
                      "error": "Workspace changed during the quiet window; no snapshot was published",
                      "selection": selection_receipt(selected)}
            _record(config, instance, "waiting" if watching else "stopped", result, last_verified)
            return result
        with Store(config.store) as store:
            if store.project != config.project:
                raise CheckpointError("Configured project does not match the checkpoint store")
            if store.store_id != instance["store_id"]:
                raise CheckpointError("The checkpoint store was replaced while this runner was active")
            old = None
            if store.conn.execute("SELECT 1 FROM snapshots LIMIT 1").fetchone() is not None:
                old = verify_snapshot(store)["manifest"]["id"]
            manifest = create_snapshot(store, config.workspace, selected["files"], deduplicate=True)
            published = manifest["id"]
            with store.read_transaction():
                verified = verify_snapshot(store, published)
                action_hwm = store.conn.execute("SELECT COALESCE(MAX(seq),0) FROM action_events").fetchone()[0]
        # Check the allowlist again: source changes around capture are surfaced.
        after = select_files(config)
        source_changed = selected != after
        result = {"ok": not source_changed, "status": "deferred" if source_changed else
                  ("unchanged" if old == published else "created"),
                  "started_utc": started, "finished_utc": utcnow(),
                  "config_sha256": config.sha256, "snapshot_id": published,
                  "store_id": instance["store_id"], "action_event_high_water_mark": action_hwm,
                  "state_revision": manifest["state_revision"],
                  "verified_snapshot": {key: value for key, value in verified.items() if key != "manifest"},
                  "selection": selection_receipt(selected),
                  "capture_consistency": "Metadata/inventory checks around capture; writers are not frozen.",
                  "remote_backup_verified": False}
        if source_changed:
            result.update(retryable=True, checkpoint_completed=True,
                          error="A verified checkpoint was committed, but source changed around capture; retry for current coverage")
        else:
            last_verified = result
        _record(config, instance, "waiting" if watching else "stopped", result, last_verified)
        return result
    except (WorkspaceChanged, SnapshotChanged) as exc:
        result = {"ok": False, "status": "deferred", "retryable": True,
                  "started_utc": started, "finished_utc": utcnow(),
                  "error": str(exc), "snapshot_id_if_committed": published,
                  "store_id": instance["store_id"]}
        _record(config, instance, "waiting" if watching else "stopped", result, last_verified)
        return result
    except (CheckpointError, OSError, sqlite3.Error, ValueError, TypeError) as exc:
        result = {"ok": False, "status": "error", "started_utc": started, "finished_utc": utcnow(),
                  "error": str(exc), "snapshot_id_if_committed": published,
                  "checkpoint_outcome": "verified_or_committed_but_receipt_incomplete" if published else "not_established"}
        try:
            _record(config, instance, "error", result, last_verified)
        except (CheckpointError, OSError, sqlite3.Error) as logging_error:
            raise CheckpointError(f"Capture failed ({exc}); runner receipt could not be saved ({logging_error}). Inspect the store before retrying.") from exc
        raise CheckpointError(f"Capture failed: {exc}; inspect durable runner status before retrying") from exc


def run_once(config):
    with runner_lock(config):
        with Store(config.store) as store:
            instance = {"id": uuid.uuid4().hex, "store_id": store.store_id}
        previous = _read_status(_paths(config)["status"])
        last = previous.get("last_verified") if previous and previous.get("store_id") == instance["store_id"] else None
        return _capture(config, instance, threading.Event(), watching=False, last_verified=last)


@contextmanager
def _stop_signals(event):
    handlers = {}
    if threading.current_thread() is threading.main_thread():
        for signum in (signal.SIGTERM, signal.SIGINT):
            handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, lambda _signum, _frame: event.set())
    try:
        yield
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)


def watch(config, *, stop_event=None, max_cycles=None, on_result=None):
    """Watch until signaled or bounded by max_cycles; permanent errors stop safely."""
    if max_cycles is not None and (type(max_cycles) is not int or max_cycles < 1):
        raise CheckpointError("max_cycles must be a positive integer")
    event = stop_event if stop_event is not None else threading.Event()
    counts = {"created": 0, "unchanged": 0, "deferred": 0}
    cycles = 0
    with runner_lock(config), _stop_signals(event):
        with Store(config.store) as store:
            instance = {"id": uuid.uuid4().hex, "store_id": store.store_id}
        previous = _read_status(_paths(config)["status"])
        last = previous.get("last_verified") if previous and previous.get("store_id") == instance["store_id"] else None
        last_result = None
        while not event.is_set() and (max_cycles is None or cycles < max_cycles):
            last_result = _capture(config, instance, event, watching=True, last_verified=last)
            cycles += 1
            if last_result["status"] in counts:
                counts[last_result["status"]] += 1
            if last_result["ok"]:
                last = last_result
            if on_result is not None:
                on_result(last_result)
            if last_result["status"] == "stopped" or (max_cycles is not None and cycles >= max_cycles):
                break
            event.wait(config.interval_seconds)
        summary = {"ok": True, "status": "stopped", "cycles": cycles, **counts,
                   "stopped_utc": utcnow(), "stop_requested": event.is_set(),
                   "last_cycle_verified": bool(last_result and last_result["ok"]),
                   "coverage_scope": "Last successful observation; no filesystem freeze.",
                   "last_result": last_result}
        _atomic_json(_paths(config)["status"], _status(config, instance, "stopped", last_result, last))
        return summary
