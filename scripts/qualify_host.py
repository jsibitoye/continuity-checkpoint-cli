#!/usr/bin/env python3
"""Observe host prerequisites and recover a disposable fixture on a chosen filesystem.

Run with the intended installed Python. --source-checkout is an explicit local
engineering mode; it does not qualify an installed distribution. This command
never installs packages, enables services, or writes to a configured real store.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib
import importlib.metadata
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
UNIT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@:-]{0,199}\.(?:service|timer)\Z")
DEFAULT_MIN_FREE_BYTES = 16 * 1024 * 1024
LOCK_PROBE = """import fcntl,json,os,sys
fd=os.open(sys.argv[1],os.O_RDWR|os.O_NOFOLLOW)
try:
 try:
  fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
 except BlockingIOError:
  print(json.dumps({'lock':'blocked'}))
 else:
  print(json.dumps({'lock':'acquired'}))
finally:
 os.close(fd)
"""


class QualificationError(Exception):
    pass


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def _trusted_path(value, *, directory=False):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise QualificationError("Use an absolute path without traversal")
    for part in (path, *path.parents):
        if part.is_symlink():
            raise QualificationError("Symlink path components are not supported")
    if directory and not path.is_dir():
        raise QualificationError("Test/output parent must be an existing directory")
    return path


def _positive_number(value, field):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 120:
        raise QualificationError(f"{field} must be finite, positive and at most 120 seconds")
    return float(value)


def _environment():
    env = os.environ.copy()
    for key in ("PYTHONPATH", "PYTHONHOME"):
        env.pop(key, None)
    env.update(PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
               SYSTEMD_PAGER="cat", SYSTEMD_COLORS="0")
    return env


def _check(report, name, status, detail, *, required=True):
    assert status in ("pass", "fail", "not_applicable")
    item = {"name": name, "status": status, "required": required, "detail": detail}
    report["checks"].append(item)
    return status == "pass"


def _load_runtime(source_checkout, expected_version):
    if source_checkout and str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    package = importlib.import_module("continuity_checkpoint")
    location = Path(package.__file__).resolve()
    result = {"package_version": package.__version__, "module_path": str(location),
              "requested_mode": "source_checkout" if source_checkout else "installed",
              "python_executable": sys.executable,
              "console_entry_path": str(Path(sysconfig.get_path("scripts")) / "continuity-checkpoint")}
    result["console_entry_exists"] = Path(result["console_entry_path"]).is_file()
    if source_checkout:
        if location != ROOT / "continuity_checkpoint" / "__init__.py":
            raise QualificationError("Imported package is not this explicit source checkout")
        result["distribution_verified"] = False
    else:
        try:
            distribution = importlib.metadata.distribution("continuity-checkpoint")
        except importlib.metadata.PackageNotFoundError as exc:
            raise QualificationError("No installed distribution found; use its virtual-environment Python, or explicitly choose --source-checkout for a local probe") from exc
        expected_path = Path(distribution.locate_file("continuity_checkpoint/__init__.py")).resolve()
        if location != expected_path or distribution.version != package.__version__:
            raise QualificationError("Imported module path/version does not match installed distribution metadata")
        if location == ROOT / "continuity_checkpoint" / "__init__.py":
            raise QualificationError("Source checkout import cannot qualify an installed distribution")
        result["distribution_verified"] = True
        result["distribution_version"] = distribution.version
    if expected_version is not None and package.__version__ != expected_version:
        raise QualificationError(f"Loaded package version {package.__version__} does not match expected version {expected_version}")
    return result


def _supervisor(unit, timeout):
    executable = shutil.which("systemctl")
    if unit is None:
        return "not_applicable", {"systemctl": executable, "reason": "No service or timer unit requested; no manager state was queried"}
    if not executable:
        return "fail", {"systemctl": None, "unit": unit, "reason": "systemctl unavailable"}
    properties = ("Id", "LoadState", "ActiveState", "SubState", "UnitFileState", "FragmentPath")
    command = [executable, "--user", "--no-pager", "show", unit,
               "--property=" + ",".join(properties)]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                                env=_environment(), check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "fail", {"systemctl": executable, "unit": unit, "reason": str(exc)}
    values = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator and key in properties:
            values[key] = value[:2048]
    detail = {"systemctl": executable, "unit": unit, "returncode": result.returncode,
              "properties": values, "error": result.stderr[-2048:],
              "scope": "Current user-manager observation only; no enable/start/restart operation was run"}
    active = (result.returncode == 0 and values.get("LoadState") == "loaded"
              and values.get("ActiveState") == "active")
    # This observation is deliberately not a promise about a restart or reboot.
    return ("pass" if active else "fail"), detail


def _configuration(config_path):
    from continuity_checkpoint.db import validate_schema
    from continuity_checkpoint.project import load_project, select_files
    config = load_project(config_path)
    selection = select_files(config)
    # mode=ro retains normal SQLite locking, unlike immutable=1. No Store(mode=rw)
    # is used for the operator's actual database or its connection settings.
    conn = sqlite3.connect(config.store.as_uri() + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        version, meta = validate_schema(conn)
        if version != 2 or meta["project"] != config.project:
            raise QualificationError("Configured store schema or project identity does not match this deployment")
        revision = conn.execute("SELECT MAX(revision) FROM states").fetchone()[0]
        if revision is None:
            raise QualificationError("Configured store has no saved requirements state")
    finally:
        conn.close()
    return {"path": str(config.path), "config_sha256": config.sha256,
            "project": config.project, "workspace": str(config.workspace),
            "store": str(config.store), "store_id": meta["store_id"],
            "schema_version": version, "latest_state_revision": revision,
            "selected_files": len(selection["files"]),
            "excluded_entries": selection["excluded_count"],
            "scope": "Configuration, source metadata selection and readonly store identity; no source capture or application acceptance"}


def _fixture(base, report, *, with_encryption, timeout):
    import fcntl
    from continuity_checkpoint.db import CheckpointError, Store
    from continuity_checkpoint.ledger import load_state, save_state
    from continuity_checkpoint.snapshots import create_snapshot, restore_snapshot, verify_snapshot
    from continuity_checkpoint.backup import export_backup, generate_backup_key, import_backup, verify_backup
    from continuity_checkpoint.maintenance import verify_store

    # Every path below belongs to this function's newly created private fixture.
    lock = base / "probe.lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, b"continuity-checkpoint-disposable-host-probe\n")
        os.fsync(fd)
        directory_fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        blocked = subprocess.run([sys.executable, "-c", LOCK_PROBE, str(lock)],
                                 cwd=base, env=_environment(), capture_output=True,
                                 text=True, timeout=timeout, check=True)
        if json.loads(blocked.stdout) != {"lock": "blocked"}:
            raise QualificationError("A second process acquired an already-held lock")
        fcntl.flock(fd, fcntl.LOCK_UN)
        acquired = subprocess.run([sys.executable, "-c", LOCK_PROBE, str(lock)],
                                  cwd=base, env=_environment(), capture_output=True,
                                  text=True, timeout=timeout, check=True)
        if json.loads(acquired.stdout) != {"lock": "acquired"}:
            raise QualificationError("Second process could not acquire the released lock")
    finally:
        os.close(fd)
    _check(report, "filesystem_flush_and_process_lock", "pass",
           {"file_fsync": True, "directory_fsync": True, "held_lock_excludes_child": True,
            "released_lock_available_to_child": True})

    original = base / "original"
    workspace = original / "workspace"
    (workspace / "data/empty").mkdir(parents=True)
    source = {"data/design.txt": ("Retain the approved login layout.\n".encode(), 0o640),
              "data/binary.bin": (bytes(range(256)) * 4, 0o600),
              "data/run.sh": (b"#!/bin/sh\nexit 0\n", 0o750)}
    for name, (content, mode) in source.items():
        path = workspace / name
        path.write_bytes(content)
        path.chmod(mode)
    state = {"goal": "Recover this disposable host fixture.",
             "requirements": [{"id": "R1", "text": "Retain the approved layout.",
                               "status": "active", "superseded_by": None}],
             "decisions": [], "next_steps": [], "unknowns": []}
    store_path = original / "fixture.sqlite3"
    plain = base / "complete.ccbackup"
    encrypted = base / "complete.encrypted.ccbackup"
    key = base / "fixture.key"
    with Store.initialize(store_path, "host-qualification-fixture") as store:
        saved_state = save_state(store, state, expected_revision=0)
        snapshot = create_snapshot(store, workspace, ["data"])
        verified = verify_snapshot(store, snapshot["id"])
        # Check actual SQLite writer exclusion on this filesystem, without
        # waiting for the normal five-second busy timeout.
        with store.transaction():
            competing = sqlite3.connect(store_path, timeout=0, isolation_level=None)
            try:
                try:
                    competing.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc).lower():
                        raise
                else:
                    competing.execute("ROLLBACK")
                    raise QualificationError("SQLite permitted competing immediate writers")
            finally:
                competing.close()
        _check(report, "sqlite_capture_and_writer_exclusion", "pass",
               {"file_count": verified["file_count"], "bytes": verified["byte_count"],
                "state_revision": saved_state["revision"], "competing_writer_rejected": True})
        plain_receipt = export_backup(store, plain, timeout=timeout)
        if verify_backup(plain, timeout=timeout)["backup_sha256"] != plain_receipt["backup_sha256"]:
            raise QualificationError("Published backup readback checksum differs")
        encrypted_receipt = None
        if with_encryption:
            generate_backup_key(key)
            encrypted_receipt = export_backup(store, encrypted, key_path=key, timeout=timeout)
            if verify_backup(encrypted, key_path=key, timeout=timeout)["backup_sha256"] != encrypted_receipt["backup_sha256"]:
                raise QualificationError("Published encrypted backup readback differs")
    shutil.rmtree(original)
    for label, archive, use_key in (("plaintext", plain, None),
                                    *(([("encrypted", encrypted, key)]) if with_encryption else [])):
        imported_path = base / (label + ".sqlite3")
        import_backup(archive, imported_path, key_path=use_key, timeout=timeout)
        target = base / (label + "-restored")
        with Store(imported_path) as restored_store:
            whole = verify_store(restored_store, timeout=timeout)
            restore_snapshot(restored_store, snapshot["id"], target)
            observed = {}
            for name, (content, mode) in source.items():
                path = target / name
                actual = path.read_bytes()
                if actual != content or stat.S_IMODE(path.stat().st_mode) != mode:
                    raise QualificationError("Restored fixture bytes or mode differ")
                observed[name] = {"sha256": hashlib.sha256(actual).hexdigest(),
                                  "bytes": len(actual), "mode": oct(mode)}
            if not (target / "data/empty").is_dir() or load_state(restored_store)["state"] != state:
                raise QualificationError("Restored fixture directory/state differs")
            try:
                restore_snapshot(restored_store, snapshot["id"], target)
            except CheckpointError:
                pass
            else:
                raise QualificationError("Restore accepted an existing target")
            if (target / "data/design.txt").read_bytes() != source["data/design.txt"][0]:
                raise QualificationError("Rejected restore changed existing data")
            _check(report, label + "_complete_recovery_and_publication", "pass",
                   {"original_fixture_removed": not original.exists(),
                    "complete_store_verified": whole["verified"], "files": observed,
                    "empty_directory_restored": True, "state_restored": True,
                    "existing_target_refused": True, "encrypted": use_key is not None})
    if not with_encryption:
        _check(report, "encrypted_complete_recovery_and_publication", "not_applicable",
               {"reason": "Optional encrypted path not requested"}, required=False)


def qualify_host(test_parent, *, project_config=None, unit=None, expected_version=None,
                 source_checkout=False, with_encryption=False,
                 minimum_free_bytes=DEFAULT_MIN_FREE_BYTES, probe_timeout=15.0):
    """Return observations; never enable services or modify real project data."""
    started = time.monotonic()
    timeout = _positive_number(probe_timeout, "Probe timeout")
    if type(minimum_free_bytes) is not int or not 0 <= minimum_free_bytes <= 2 ** 63 - 1:
        raise QualificationError("Minimum free bytes must be a nonnegative integer")
    if unit is not None and (type(unit) is not str or not UNIT_NAME.fullmatch(unit)):
        raise QualificationError("Unit must be one bounded literal .service or .timer name")
    report = {"format_version": 1, "started_utc": utcnow(), "passed": False,
              "production_readiness": "not_determined", "checks": [],
              "environment": {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
                              "system": platform.system(), "machine": platform.machine()},
              "scope": "Observed local filesystem/recovery mechanisms and optional readonly deployment observations",
              "unverified_operations": ["Persistent host lifetime and storage-device power-loss behavior",
                                        "Supervisor restart/reboot/logout behavior",
                                        "Recurring remote backup, retention, independent key recovery and alerts",
                                        "Protected application acceptance and recovery objectives"]}
    supported = sys.platform.startswith("linux") and sys.version_info >= (3, 12)
    _check(report, "supported_platform", "pass" if supported else "fail",
           {"required": "Linux, Python 3.12+"})
    if supported:
        runtime_verified = False
        try:
            runtime = _load_runtime(source_checkout, expected_version)
            _check(report, "runtime_identity", "pass", runtime)
            runtime_verified = True
            parent = _trusted_path(test_parent, directory=True)
            usage = shutil.disk_usage(parent)
            enough = usage.free >= minimum_free_bytes
            _check(report, "fixture_filesystem_capacity", "pass" if enough else "fail",
                   {"test_parent": str(parent), "device": parent.stat().st_dev,
                    "free_bytes": usage.free, "total_bytes": usage.total,
                    "minimum_free_bytes": minimum_free_bytes,
                    "scope": "Point-in-time observation; space is not reserved"})
            if enough:
                with tempfile.TemporaryDirectory(prefix="continuity-host-probe-", dir=parent) as temporary:
                    fixture = Path(temporary)
                    _fixture(fixture, report, with_encryption=with_encryption, timeout=timeout)
                removed = not fixture.exists()
                _check(report, "fixture_cleanup", "pass" if removed else "fail",
                       {"private_fixture_removed": removed})
        except Exception as exc:
            _check(report, "local_probe_completion", "fail",
                   {"error_type": type(exc).__name__, "error": str(exc)[:4096]})
        if project_config is None:
            _check(report, "deployment_configuration", "not_applicable",
                   {"reason": "No actual project configuration supplied"}, required=False)
        elif not runtime_verified:
            _check(report, "deployment_configuration", "not_applicable",
                   {"reason": "Runtime identity failed; actual project was not inspected"})
        else:
            try:
                _check(report, "deployment_configuration", "pass", _configuration(project_config))
            except Exception as exc:
                _check(report, "deployment_configuration", "fail",
                       {"error_type": type(exc).__name__, "error": str(exc)[:4096]})
        status, detail = _supervisor(unit, timeout)
        _check(report, "user_supervisor_observation", status, detail, required=unit is not None)
    report["passed"] = all(x["status"] == "pass" for x in report["checks"] if x["required"])
    report["finished_utc"] = utcnow()
    report["elapsed_seconds"] = round(time.monotonic() - started, 6)
    return report


def write_report(path, report):
    """Publish private JSON once, without replacing any existing target."""
    target = _trusted_path(path)
    _trusted_path(target.parent, directory=True)
    raw = (json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
    fd, temporary = tempfile.mkstemp(prefix=".host-report-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, target, follow_symlinks=False)
        directory_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test-parent", required=True, help="Existing trusted absolute directory for disposable filesystem probes")
    parser.add_argument("--project-config", help="Optional actual project config; inspected without capturing or modifying its store")
    parser.add_argument("--unit", help="Optional systemd user service/timer that must currently be loaded and active")
    parser.add_argument("--expected-version")
    parser.add_argument("--source-checkout", action="store_true", help="Explicit source probe; does not qualify an installed distribution")
    parser.add_argument("--with-encryption", action="store_true", help="Exercise encryption using a generated disposable key")
    parser.add_argument("--minimum-free-bytes", type=int, default=DEFAULT_MIN_FREE_BYTES)
    parser.add_argument("--probe-timeout", type=float, default=15.0, help="Per-subprocess/backup cooperative timeout, at most 120 seconds")
    parser.add_argument("--output", help="New absolute report path; an existing path is never overwritten")
    args = parser.parse_args(argv)
    try:
        if args.output:
            output = _trusted_path(args.output)
            _trusted_path(output.parent, directory=True)
            if output.exists():
                raise QualificationError("Output report already exists")
        report = qualify_host(args.test_parent, project_config=args.project_config, unit=args.unit,
                              expected_version=args.expected_version, source_checkout=args.source_checkout,
                              with_encryption=args.with_encryption, minimum_free_bytes=args.minimum_free_bytes,
                              probe_timeout=args.probe_timeout)
        if args.output:
            write_report(args.output, report)
        print(json.dumps(report, sort_keys=True, allow_nan=False))
        return 0 if report["passed"] else 3
    except (QualificationError, OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
