#!/usr/bin/env python3
"""One bounded synthetic workload acceptance run, not a performance benchmark.

Only disposable TemporaryDirectory inputs are created or deleted. A separate
worker process makes Linux ru_maxrss attributable to this workload process.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import resource
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from continuity_checkpoint import __version__
from continuity_checkpoint.backup import export_backup, generate_backup_key, import_backup
from continuity_checkpoint.db import Store
from continuity_checkpoint.ledger import save_state
from continuity_checkpoint.snapshots import create_snapshot, restore_snapshot


SOURCE_FILES = 2_000
SOURCE_FILE_BYTES = 4_096
BINARY_BYTES = 1024 * 1024
UNCHANGED_CAPTURES = 10
CHANGED_CAPTURES = 10
CHANGED_FILES_PER_CAPTURE = 20


def now():
    return datetime.now(timezone.utc).isoformat()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def rss_bytes():
    # Linux getrusage(2) reports ru_maxrss in KiB; this runner rejects other OSes.
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024


def payload(number, revision):
    prefix = f"# Synthetic bounded workload; revision {revision}\ndef sample_{number}():\n    return {number}\n".encode()
    filler = b"# synthetic source fixture, not application data\n"
    return (prefix + filler * (SOURCE_FILE_BYTES // len(filler) + 1))[:SOURCE_FILE_BYTES]


def source_path(workspace, number):
    return workspace / "src" / f"group-{number // 100:02d}" / f"sample-{number:04d}.py"


def inventory(workspace):
    return {path.relative_to(workspace).as_posix(): {
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "bytes": path.stat().st_size,
                "mode": stat.S_IMODE(path.stat().st_mode),
            }
            for path in sorted(workspace.rglob("*")) if path.is_file()}


def inventory_digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def source_hashes():
    return {name: hashlib.sha256((ROOT / "continuity_checkpoint" / name).read_bytes()).hexdigest()
            for name in ("__init__.py", "db.py", "ledger.py", "snapshots.py", "backup.py")}


def workload():
    if not sys.platform.startswith("linux"):
        raise RuntimeError("This measurement script supports Linux only")
    import cryptography

    started = now()
    wall_start = time.perf_counter()
    hashes_before = source_hashes()
    phases = []

    def measured(name, operation):
        phase_start = time.perf_counter()
        result = operation()
        phases.append({"phase": name, "seconds": round(time.perf_counter() - phase_start, 6),
                       "worker_process_peak_rss_bytes_after_phase": rss_bytes()})
        return result

    state = {"goal": "Measure a bounded synthetic continuity workload without making performance guarantees.",
             "requirements": [{"id": "R1", "text": "Restore all selected synthetic bytes exactly.",
                               "status": "active", "superseded_by": None}],
             "decisions": [], "next_steps": ["Inspect measured results."], "unknowns": []}

    with tempfile.TemporaryDirectory(prefix="continuity-workload-") as directory:
        base = Path(directory)
        original_host = base / "original-host-files"
        original_host.mkdir()
        workspace = original_host / "workspace"
        workspace.mkdir()

        def fixtures():
            for number in range(SOURCE_FILES):
                path = source_path(workspace, number)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(payload(number, 0))
                path.chmod(0o640)
            (workspace / "binary.bin").write_bytes(bytes(range(256)) * (BINARY_BYTES // 256))
            (workspace / "binary.bin").chmod(0o600)

        measured("fixture_creation", fixtures)
        fixture_bytes = SOURCE_FILES * SOURCE_FILE_BYTES + BINARY_BYTES
        require(fixture_bytes < 32 * 1024 * 1024, "Fixture exceeds the workload input cap")
        includes = ["src", "binary.bin"]
        store_path = original_host / "store.sqlite3"
        unchanged_ids, changed_ids, changed_counts = [], [], []
        with Store.initialize(store_path, "bounded-workload") as store:
            save_state(store, state, expected_revision=0)
            first = measured("initial_capture", lambda: create_snapshot(store, workspace, includes, deduplicate=True))
            for index in range(UNCHANGED_CAPTURES):
                manifest = measured(f"unchanged_capture_{index + 1:02d}",
                                    lambda: create_snapshot(store, workspace, includes, deduplicate=True))
                unchanged_ids.append(manifest["id"])
            after_unchanged = store.conn.execute("SELECT count(*) FROM snapshots").fetchone()[0]
            require(after_unchanged == 1 and set(unchanged_ids) == {first["id"]},
                    "Unchanged capture published another snapshot")
            for index in range(CHANGED_CAPTURES):
                for offset in range(CHANGED_FILES_PER_CAPTURE):
                    number = index * CHANGED_FILES_PER_CAPTURE + offset
                    source_path(workspace, number).write_bytes(payload(number, index + 1))
                manifest = measured(f"changed_capture_{index + 1:02d}",
                                    lambda: create_snapshot(store, workspace, includes, deduplicate=True))
                changed_ids.append(manifest["id"])
                changed_counts.append(store.conn.execute("SELECT count(*) FROM snapshots").fetchone()[0])
            expected_counts = list(range(2, CHANGED_CAPTURES + 2))
            require(changed_counts == expected_counts and len(set(changed_ids)) == CHANGED_CAPTURES,
                    "Changed captures did not produce the expected new snapshots")
            snapshots = store.conn.execute("SELECT count(*) FROM snapshots").fetchone()[0]
            blobs = store.conn.execute("SELECT count(*) FROM blobs").fetchone()[0]
            expected_blobs = SOURCE_FILES + 1 + CHANGED_CAPTURES * CHANGED_FILES_PER_CAPTURE
            require(blobs == expected_blobs, "Content deduplication produced an unexpected blob count")
            expected_inventory = measured("final_source_inventory", lambda: inventory(workspace))
            require(len(expected_inventory) == SOURCE_FILES + 1, "Unexpected source file count")
            key_path = base / "separate-key.bin"
            generate_backup_key(key_path)
            backup_path = base / "retained-backup.ccbk"
            exported = measured("encrypted_complete_store_export",
                                lambda: export_backup(store, backup_path, key_path=key_path, timeout=60.0))
            require(exported["manifest"]["store"]["counts"]["snapshots"] == 11,
                    "Backup did not include all retained snapshots")
            database_bytes = store_path.stat().st_size

        # Only this script's disposable original workspace/store is removed.
        measured("delete_original_workspace_and_store", lambda: shutil.rmtree(original_host))
        recovered_store = base / "recovered-store.sqlite3"
        imported = measured("encrypted_complete_store_import",
                            lambda: import_backup(backup_path, recovered_store, key_path=key_path, timeout=60.0))
        require(imported["database_sha256"] == exported["database_sha256"],
                "Imported database bytes differ from the verified exported copy")
        recovered_workspace = base / "recovered-workspace"
        with Store(recovered_store) as recovered:
            restored = measured("restore_latest_workspace",
                                lambda: restore_snapshot(recovered, changed_ids[-1], recovered_workspace))
        actual_inventory = measured("restored_source_inventory", lambda: inventory(recovered_workspace))
        matches = sum(actual_inventory.get(path) == details for path, details in expected_inventory.items())
        require(actual_inventory == expected_inventory, "Restored files differ from the expected final source")
        require(restored["byte_count"] == fixture_bytes, "Restored byte count is incorrect")
        expected_digest, restored_digest = inventory_digest(expected_inventory), inventory_digest(actual_inventory)
        observations = {
            "input_file_count": len(expected_inventory), "input_bytes": fixture_bytes,
            "snapshot_count_after_unchanged_captures": after_unchanged,
            "snapshot_counts_after_each_changed_capture": changed_counts,
            "final_snapshot_count": snapshots, "unique_blob_count": blobs,
            "live_database_bytes": database_bytes,
            "encrypted_backup_bytes": exported["backup_bytes"],
            "restored_file_count": len(actual_inventory), "matching_hash_size_mode_records": matches,
            "restored_bytes": restored["byte_count"],
            "expected_inventory_sha256": expected_digest,
            "restored_inventory_sha256": restored_digest,
            "imported_database_hash_matches_export": imported["database_sha256"] == exported["database_sha256"],
        }

    hashes_after = source_hashes()
    require(hashes_before == hashes_after, "Relevant source files changed during measurement")
    return {
        "format_version": 1, "started_utc": started, "finished_utc": now(), "passed": True,
        "scope": "One bounded local synthetic acceptance workload in a dedicated child process; not a performance SLA or general benchmark.",
        "environment": {"operating_system": platform.system(), "kernel": platform.release(),
                        "machine": platform.machine(), "python": platform.python_version(),
                        "sqlite": sqlite3.sqlite_version, "cryptography": cryptography.__version__,
                        "tool_version": __version__, "logical_cpu_count": os.cpu_count()},
        "workload": {"source_file_count": SOURCE_FILES, "source_file_bytes": SOURCE_FILE_BYTES,
                     "binary_fixture_bytes": BINARY_BYTES, "unchanged_captures": UNCHANGED_CAPTURES,
                     "changed_captures": CHANGED_CAPTURES, "files_changed_per_capture": CHANGED_FILES_PER_CAPTURE,
                     "maximum_fixture_input_bytes": 32 * 1024 * 1024},
        "expected": {"input_file_count": 2001, "input_bytes": 9_240_576,
                     "snapshot_count_after_unchanged_captures": 1, "final_snapshot_count": 11,
                     "unique_blob_count": 2201, "matching_hash_size_mode_records": 2001,
                     "imported_database_hash_matches_export": True},
        "observed": observations, "phases": phases,
        "worker_total_seconds": round(time.perf_counter() - wall_start, 6),
        "worker_peak_rss_bytes": rss_bytes(),
        "rss_measurement": "resource.getrusage(RUSAGE_SELF).ru_maxrss * 1024 on Linux; cumulative worker-process high-water mark including imports and fixtures, not incremental per-phase allocation or system-wide memory.",
        "source_sha256": hashes_before,
        "measurement_script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "limitations": [
            "One run on one shared Linux runtime; hardware/storage characteristics and OS cache state were not controlled.",
            "Repeated captures use a warm filesystem cache; timing values must not be extrapolated into deployment guarantees.",
            "The backup and key survived by construction on the same host outside the deleted test directory; off-host transport was not measured.",
            "No actual ChatGPT interruption, power failure, physical-device loss or concurrent-writer performance scenario was tested here.",
            "The input is a synthetic small-source-tree workload, not all supported size limits or all user projects.",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    output = Path(args.output).absolute()
    output.parent.mkdir(parents=True, exist_ok=True)
    if args.worker:
        result = workload()
        output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return 0
    started = time.perf_counter()
    process = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--worker", "--output", str(output)],
                             cwd=ROOT, capture_output=True, text=True, timeout=240)
    if process.returncode:
        sys.stderr.write(process.stderr)
        return process.returncode
    result = json.loads(output.read_text(encoding="utf-8"))
    result["supervisor_elapsed_seconds"] = round(time.perf_counter() - started, 6)
    result["worker_exit_code"] = process.returncode
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"passed": result["passed"], "worker_total_seconds": result["worker_total_seconds"],
                      "worker_peak_rss_bytes": result["worker_peak_rss_bytes"],
                      "observed": result["observed"], "results": str(output)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
