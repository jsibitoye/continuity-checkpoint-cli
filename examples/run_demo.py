#!/usr/bin/env python3
"""Run controlled recovery experiments against disposable synthetic data.

No API, model, remote service, or real project is used. Child processes exit at
specified boundaries; this is not a power-failure or hosted-ChatGPT test.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from continuity_checkpoint.db import Store
from continuity_checkpoint.ledger import begin_action, confirm_action, list_actions, save_state
from continuity_checkpoint.snapshots import create_snapshot, verify_snapshot

OPERATION_KEY = "synthetic-close-room-1"
INTENT = {"operation": "close_test_room", "room_id": "synthetic-room-1"}


def now():
    return datetime.now(timezone.utc).isoformat()


def state(version=1):
    value = {
        "goal": "Preserve a synthetic login project and its approved requirements.",
        "requirements": [{"id": "R1", "text": "Use a single-column login form.",
                          "status": "active", "superseded_by": None}],
        "decisions": [{"id": "D1", "text": "Record completed actions before a successor repeats them."}],
        "next_steps": ["Verify the form on a narrow viewport."],
        "unknowns": ["No live authentication service has been connected."],
    }
    if version == 2:
        value["requirements"][0].update(status="superseded", superseded_by="R2")
        value["requirements"].append({"id": "R2", "text": "Use the approved two-column login layout.",
                                      "status": "active", "superseded_by": None})
        value["next_steps"] = ["Update the restored one-column source to requirement R2."]
    return value


def fingerprint(root):
    return {
        p.relative_to(root).as_posix(): {
            "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
            "size": p.stat().st_size,
            "mode": stat.S_IMODE(p.stat().st_mode),
        }
        for p in sorted(root.rglob("*")) if p.is_file()
    }


def worker(mode, store_path, service_path):
    if mode == "commit-and-crash":
        with Store(store_path) as store:
            action = begin_action(store, OPERATION_KEY, INTENT)
            if action["status"] != "uncertain" or not action["new_attempt_recorded"]:
                raise RuntimeError("Synthetic crash worker requires an attempt newly recorded by this invocation.")
        # Deliberately perform one operation after the local attempt is durable.
        with sqlite3.connect(service_path) as service:
            service.execute("INSERT INTO operations VALUES (?,?,?)", (
                OPERATION_KEY, "synthetic-operation-1", json.dumps({"status": "closed"})))
        # The service committed. No acknowledgement reaches the local action log.
        os._exit(87)

    if mode == "reconcile":
        with Store(store_path) as store:
            action = next(a for a in list_actions(store) if a["key"] == OPERATION_KEY)
            before = action["status"]
            if action["disposition"] != "reconcile_before_retry":
                raise RuntimeError("Expected a pending operation that requires external readback.")
            # SELECT only: recovery does not repeat the external mutation.
            with sqlite3.connect(service_path) as service:
                row = service.execute("SELECT resource_id,result FROM operations WHERE key=?", (OPERATION_KEY,)).fetchone()
                count = service.execute("SELECT count(*) FROM operations").fetchone()[0]
            if row is None:
                raise RuntimeError("Readback cannot establish an outcome; refusing to guess or retry.")
            confirmed = confirm_action(store, OPERATION_KEY, {
                "external_id": row[0], "observed_at": now(), "verification": "service_readback",
                "result": json.loads(row[1]),
            })
            print(json.dumps({"before_status": before, "after_status": confirmed["status"],
                              "disposition": confirmed["disposition"], "service_mutations": count,
                              "action_event_count": confirmed["event_count"]}, sort_keys=True))
        return
    raise ValueError(f"Unknown worker: {mode}")


def execute(args, *, expect=0):
    process = subprocess.run([sys.executable, *args], cwd=ROOT, capture_output=True,
                             text=True, timeout=30)
    if process.returncode != expect:
        raise RuntimeError(f"Subprocess exited {process.returncode}; expected {expect}: {process.stderr}")
    return process


def run_demo(output):
    started = now()
    scenarios = []
    with tempfile.TemporaryDirectory(prefix="continuity-demo-") as directory:
        base = Path(directory)
        workspace = base / "synthetic-project"
        (workspace / "src/empty").mkdir(parents=True)
        (workspace / "assets").mkdir()
        (workspace / "src/login.html").write_bytes(b"<!doctype html><form class='single-column'>Synthetic login</form>\n")
        (workspace / "src/theme.css").write_bytes(b".single-column { display: grid; max-width: 24rem; }\n")
        (workspace / "assets/reference.bin").write_bytes(bytes(range(256)) * 4)
        (workspace / "untracked-note.txt").write_bytes("Uncommitted fixture: preserve café and next steps.\n".encode())
        (workspace / "verify.sh").write_bytes(b"#!/bin/sh\nprintf 'synthetic fixture only\\n'\n")
        (workspace / "verify.sh").chmod(0o750)
        expected_files = fingerprint(workspace)
        includes = ["src", "assets", "untracked-note.txt", "verify.sh"]
        store_path = base / "persistent-for-demo.sqlite3"
        with Store.initialize(store_path, "synthetic-continuity-demo") as store:
            first_state = save_state(store, state(1), expected_revision=0)
            manifest = create_snapshot(store, workspace, includes)
            before_blobs = store.conn.execute("SELECT count(*) FROM blobs").fetchone()[0]
            checked = verify_snapshot(store, manifest["id"])

        # Kill a child during a second transaction; the published first checkpoint survives.
        (workspace / "untracked-note.txt").write_text("This uncommitted checkpoint must not publish.\n")
        crash_source = (
            "from continuity_checkpoint.db import Store\n"
            "from continuity_checkpoint.snapshots import create_snapshot\n"
            "import os,sys\n"
            "def fault(phase):\n"
            "    if phase == 'after_blobs': os._exit(87)\n"
            "with Store(sys.argv[1]) as s: create_snapshot(s,sys.argv[2],['src','assets','untracked-note.txt','verify.sh'],_fault=fault)"
        )
        killed = execute(["-c", crash_source, str(store_path), str(workspace)], expect=87)
        with Store(store_path) as store:
            after = verify_snapshot(store)
            snapshot_count = store.conn.execute("SELECT count(*) FROM snapshots").fetchone()[0]
            after_blobs = store.conn.execute("SELECT count(*) FROM blobs").fetchone()[0]
            newest_state = save_state(store, state(2), expected_revision=1)
        rollback_pass = (after["manifest"]["id"] == manifest["id"] and snapshot_count == 1 and after_blobs == before_blobs)
        scenarios.append({"id": "T1", "name": "Checkpoint transaction interrupted before publication",
                          "passed": rollback_pass,
                          "expected": {"child_exit": 87, "published_snapshots": 1, "blob_count": before_blobs},
                          "observed": {"child_exit": killed.returncode, "published_snapshots": snapshot_count,
                                       "blob_count": after_blobs, "last_good_snapshot_unchanged": after["manifest"]["id"] == manifest["id"]}})

        # Remove only this demo-created workspace. The separate checkpoint remains.
        shutil.rmtree(workspace)
        restored = base / "restored-project"
        restore_process = execute(["-m", "continuity_checkpoint", "--store", str(store_path), "restore",
                                   "--snapshot", manifest["id"], "--target", str(restored)])
        restore_receipt = json.loads(restore_process.stdout)
        actual_files = fingerprint(restored)
        byte_count = sum(f["size"] for f in expected_files.values())
        match_count = sum(actual_files.get(k) == v for k, v in expected_files.items())
        restore_pass = (actual_files == expected_files and (restored / "src/empty").is_dir()
                        and restore_receipt["restored"])
        scenarios.append({"id": "T2", "name": "Exact restore after synthetic workspace deletion in a fresh process",
                          "passed": bool(restore_pass),
                          "expected": {"files": len(expected_files), "bytes": byte_count, "empty_directory": True},
                          "observed": {"files": len(actual_files), "matching_file_hash_size_mode": match_count,
                                       "bytes": sum(f["size"] for f in actual_files.values()),
                                       "empty_directory": (restored / "src/empty").is_dir(),
                                       "unexpected_files": sorted(set(actual_files) - set(expected_files))}})

        service_path = base / "synthetic-service.sqlite3"
        with sqlite3.connect(service_path) as service:
            service.execute("CREATE TABLE operations(key TEXT PRIMARY KEY, resource_id TEXT, result TEXT)")
        command = [str(Path(__file__).resolve()), "--store", str(store_path), "--service", str(service_path)]
        action_crash = execute(command + ["--worker", "commit-and-crash"], expect=87)
        with Store(store_path) as pending:
            pending_action = list_actions(pending)[0]
        reconciled = json.loads(execute(command + ["--worker", "reconcile"]).stdout)
        action_pass = (pending_action["disposition"] == "reconcile_before_retry"
                       and reconciled["service_mutations"] == 1
                       and reconciled["after_status"] == "confirmed"
                       and reconciled["disposition"] == "do_not_repeat")
        scenarios.append({"id": "T3", "name": "External commit followed by lost acknowledgement and readback",
                          "passed": bool(action_pass),
                          "expected": {"child_exit": 87, "pending_disposition": "reconcile_before_retry",
                                       "service_mutations": 1, "final_disposition": "do_not_repeat"},
                          "observed": {"child_exit": action_crash.returncode,
                                       "pending_disposition": pending_action["disposition"], **reconciled}})

        resume = json.loads(execute(["-m", "continuity_checkpoint", "--store", str(store_path), "resume",
                                     "--snapshot", manifest["id"]]).stdout)
        latest_requirements = resume["latest_state"]["state"]["requirements"]
        active = [r["id"] for r in latest_requirements if r["status"] == "active"]
        superseded = [r["id"] for r in latest_requirements if r["status"] == "superseded"]
        state_pass = (resume["snapshot_is_stale"] is True and resume["snapshot_state"]["revision"] == 1
                      and resume["latest_state"]["revision"] == 2 and active == ["R2"] and superseded == ["R1"]
                      and resume["workspace_freshness"] == "not_checked")
        scenarios.append({"id": "T4", "name": "Fresh continuation identifies newer requirements than restored source",
                          "passed": bool(state_pass),
                          "expected": {"snapshot_revision": 1, "latest_revision": 2, "snapshot_is_stale": True,
                                       "active_requirement_ids": ["R2"], "superseded_requirement_ids": ["R1"],
                                       "workspace_freshness": "not_checked"},
                          "observed": {"snapshot_revision": resume["snapshot_state"]["revision"],
                                       "latest_revision": resume["latest_state"]["revision"],
                                       "snapshot_is_stale": resume["snapshot_is_stale"],
                                       "active_requirement_ids": active, "superseded_requirement_ids": superseded,
                                       "workspace_freshness": resume["workspace_freshness"]}})
        continued_action = next(a for a in resume["actions"] if a["key"] == OPERATION_KEY)
        scenarios.append({"id": "T5", "name": "Old source checkpoint uses latest completed-action ledger",
                          "passed": (continued_action["disposition"] == "do_not_repeat"
                                     and continued_action["event_count"] == 2),
                          "expected": {"action_disposition": "do_not_repeat", "event_count": 2},
                          "observed": {"action_disposition": continued_action["disposition"],
                                       "event_count": continued_action["event_count"]}})
        sample_handoff = {
            "scope": "Synthetic demonstration only. Temporary store and restored workspace were removed after measurement.",
            "source_snapshot_id": manifest["id"],
            "source_manifest_sha256": checked["manifest_sha256"],
            "snapshot_state": resume["snapshot_state"], "latest_state": resume["latest_state"],
            "snapshot_is_stale": resume["snapshot_is_stale"], "actions": resume["actions"],
            "workspace_freshness": resume["workspace_freshness"],
            "instructions": resume["instructions"],
            "remaining_implementation_work": "The restored source is byte-identical to revision 1. Implement and verify the newer R2 requirement before claiming completion.",
        }
        measurements = {"expected_files": expected_files, "restored_files": actual_files}

    result = {
        "format_version": 1, "started_utc": started, "finished_utc": now(),
        "scope": "Controlled local fault injection with disposable synthetic data; no hosted ChatGPT or real external service was tested.",
        "environment": {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
                        "operating_system": platform.system(), "machine": platform.machine()},
        "scenario_count": len(scenarios), "passed": all(s["passed"] for s in scenarios),
        "passed_scenarios": sum(s["passed"] for s in scenarios), "scenarios": scenarios,
        "file_measurements": measurements,
        "limitations": [
            "No real one-hour inactivity timeout, ChatGPT maximum-length transition, or model continuation was reproduced.",
            "Process termination tests are not operating-system crash, power-loss, or storage-device durability tests.",
            "The fake service exposes an operation-key readback. Real services may not provide this capability.",
            "The checkpoint database survived by construction outside the deleted workspace; losing both is unrecoverable here.",
            "Hashes prove agreement with this store, not authenticity against a malicious store editor.",
            "The resumed packet flags newer requirements; it does not implement them or prove a model follows them.",
        ],
    }
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    handoff_path = output.with_suffix(".handoff.json")
    handoff_path.write_text(json.dumps(sample_handoff, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"passed": result["passed"], "passed_scenarios": result["passed_scenarios"],
                      "scenario_count": result["scenario_count"], "results": str(output),
                      "sample_handoff": str(handoff_path)}, sort_keys=True))
    return 0 if result["passed"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="results/demo_results.json")
    parser.add_argument("--worker", choices=["commit-and-crash", "reconcile"], help=argparse.SUPPRESS)
    parser.add_argument("--store", help=argparse.SUPPRESS)
    parser.add_argument("--service", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        if not args.store or not args.service:
            parser.error("Workers require --store and --service")
        worker(args.worker, args.store, args.service)
        return 0
    return run_demo(args.output)


if __name__ == "__main__":
    raise SystemExit(main())
