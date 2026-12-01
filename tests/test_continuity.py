"""Synthetic failure tests: no network or user workspaces are touched."""

from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from continuity_checkpoint.db import CheckpointError, Store, canonical, digest
from continuity_checkpoint.ledger import (
    begin_action, confirm_action, list_actions, load_state, save_state,
)
from continuity_checkpoint.snapshots import (
    create_snapshot, restore_snapshot, verify_snapshot,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def initial_state():
    return {
        "goal": "Build the synthetic login screen without losing approved decisions.",
        "requirements": [{"id": "R1", "text": "Use a single-column login form.",
                          "status": "active", "superseded_by": None}],
        "decisions": [{"id": "D1", "text": "Preserve the source and next steps together."}],
        "next_steps": ["Verify the form on a narrow viewport."],
        "unknowns": ["No live authentication service has been connected."],
    }


def updated_state():
    value = initial_state()
    value["requirements"][0].update(status="superseded", superseded_by="R2")
    value["requirements"].append({"id": "R2", "text": "Use the approved two-column login layout.",
                                  "status": "active", "superseded_by": None})
    value["next_steps"] = ["Update the older one-column source to requirement R2."]
    return value


def receipt():
    return {"external_id": "synthetic-operation-1", "observed_at": "2026-11-30T12:00:00+00:00",
            "verification": "service_readback", "result": {"status": "closed"}}


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="continuity-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        (self.workspace / "src").mkdir()
        (self.workspace / "src/login.html").write_bytes(b"<form class='one-column'>Login</form>\n")
        (self.workspace / "src/empty").mkdir()
        (self.workspace / "payload.bin").write_bytes(bytes(range(256)))
        (self.workspace / "untracked.txt").write_bytes("Uncommitted requirement: preserve café.\n".encode())
        (self.workspace / "run.sh").write_bytes(b"#!/bin/sh\nprintf 'synthetic only\\n'\n")
        (self.workspace / "run.sh").chmod(0o750)
        self.includes = ["src", "payload.bin", "untracked.txt", "run.sh"]
        self.store_path = self.base / "checkpoints.sqlite3"
        self.store = Store.initialize(self.store_path, "synthetic-tests")
        self.addCleanup(lambda: self.store.close())
        save_state(self.store, initial_state(), expected_revision=0)

    def snapshot(self):
        return create_snapshot(self.store, self.workspace, self.includes)

    def run_python(self, source, *args):
        return subprocess.run([sys.executable, "-c", source, *map(str, args)], cwd=PROJECT_ROOT,
                              capture_output=True, text=True, timeout=20)

    def replace_manifest(self, manifest):
        encoded = canonical(manifest)
        self.store.conn.execute(
            "UPDATE snapshots SET manifest_json=?, manifest_sha256=? WHERE id=?",
            (encoded, digest(encoded.encode()), manifest["id"]),
        )

    def test_exact_restore_after_workspace_loss_in_fresh_process(self):
        before = {str(p.relative_to(self.workspace)): (p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
                  for p in self.workspace.rglob("*") if p.is_file()}
        manifest = self.snapshot()
        self.store.close()
        shutil.rmtree(self.workspace)  # Only the directory created by this test.
        target = self.base / "restored"
        process = self.run_python(
            "from continuity_checkpoint.db import Store\n"
            "from continuity_checkpoint.snapshots import restore_snapshot\n"
            "import json,sys\n"
            "with Store(sys.argv[1]) as s: print(json.dumps(restore_snapshot(s,sys.argv[2],sys.argv[3])))",
            self.store_path, manifest["id"], target)
        self.assertEqual(process.returncode, 0, process.stderr)
        result = json.loads(process.stdout)
        self.assertTrue(result["restored"])
        actual = {str(p.relative_to(target)): (p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
                  for p in target.rglob("*") if p.is_file()}
        self.assertEqual(before, actual)
        self.assertTrue((target / "src/empty").is_dir())
        self.assertEqual(result["file_count"], len(before))
        self.assertEqual(result["byte_count"], sum(len(x[0]) for x in before.values()))

    def test_process_exit_during_snapshot_preserves_last_commit(self):
        prior = self.snapshot()
        original_blobs = self.store.conn.execute("SELECT count(*) FROM blobs").fetchone()[0]
        (self.workspace / "untracked.txt").write_text("new bytes that must not partly commit")
        self.store.close()
        process = self.run_python(
            "from continuity_checkpoint.db import Store\n"
            "from continuity_checkpoint.snapshots import create_snapshot\n"
            "import os,sys\n"
            "def fault(phase):\n"
            "    if phase == 'after_blobs': os._exit(87)\n"
            "with Store(sys.argv[1]) as s: create_snapshot(s,sys.argv[2],['src','payload.bin','untracked.txt','run.sh'],_fault=fault)",
            self.store_path, self.workspace)
        self.assertEqual(process.returncode, 87, process.stderr)
        with Store(self.store_path) as reopened:
            self.assertEqual(reopened.conn.execute("SELECT count(*) FROM snapshots").fetchone()[0], 1)
            self.assertEqual(reopened.conn.execute("SELECT count(*) FROM blobs").fetchone()[0], original_blobs)
            self.assertEqual(verify_snapshot(reopened)["manifest"]["id"], prior["id"])

    def test_blob_tampering_and_missing_content_are_detected(self):
        manifest = self.snapshot()
        key = manifest["files"][0]["sha256"]
        original = self.store.conn.execute("SELECT data FROM blobs WHERE sha256=?", (key,)).fetchone()[0]
        tampered = bytes([original[0] ^ 1]) + original[1:]
        self.store.conn.execute("UPDATE blobs SET data=? WHERE sha256=?", (tampered, key))
        with self.assertRaises(CheckpointError):
            verify_snapshot(self.store, manifest["id"])
        self.store.conn.execute("UPDATE blobs SET data=? WHERE sha256=?", (original, key))
        self.store.conn.execute("DELETE FROM blobs WHERE sha256=?", (key,))
        with self.assertRaises(CheckpointError):
            restore_snapshot(self.store, manifest["id"], self.base / "rejected")
        self.assertFalse((self.base / "rejected").exists())

    def test_manifest_and_state_hash_tampering_are_detected(self):
        manifest = self.snapshot()
        original = self.store.conn.execute("SELECT manifest_json FROM snapshots WHERE id=?", (manifest["id"],)).fetchone()[0]
        self.store.conn.execute("UPDATE snapshots SET manifest_json=? WHERE id=?", (original + " ", manifest["id"]))
        with self.assertRaises(CheckpointError):
            verify_snapshot(self.store, manifest["id"])
        self.store.conn.execute("UPDATE snapshots SET manifest_json=? WHERE id=?", (original, manifest["id"]))
        self.store.conn.execute("UPDATE states SET data_json=? WHERE revision=1", (canonical(updated_state()),))
        with self.assertRaises(CheckpointError):
            verify_snapshot(self.store, manifest["id"])

    def test_rehashed_path_traversal_and_duplicates_still_rejected(self):
        original = self.snapshot()
        bad_paths = ["../escaped.txt", "/tmp/escaped.txt", "a/../../escaped.txt", "a\\..\\escaped.txt"]
        for path in bad_paths:
            with self.subTest(path=path):
                manifest = copy.deepcopy(original)
                manifest["files"][0]["path"] = path
                self.replace_manifest(manifest)
                with self.assertRaises(CheckpointError):
                    restore_snapshot(self.store, manifest["id"], self.base / "rejected")
                self.assertFalse((self.base / "rejected").exists())
        duplicate = copy.deepcopy(original)
        duplicate["files"].append(copy.deepcopy(duplicate["files"][0]))
        self.replace_manifest(duplicate)
        with self.assertRaises(CheckpointError):
            verify_snapshot(self.store, duplicate["id"])

    def test_store_inside_workspace_and_escaping_includes_rejected(self):
        nested_path = self.workspace / "nested.sqlite3"
        with Store.initialize(nested_path, "bad-location") as nested:
            save_state(nested, initial_state(), expected_revision=0)
            with self.assertRaises(CheckpointError):
                create_snapshot(nested, self.workspace, ["src"])
        for paths in [[], ["../outside"], [str(self.workspace / "src")]]:
            with self.subTest(paths=paths), self.assertRaises(CheckpointError):
                create_snapshot(self.store, self.workspace, paths)

    def test_symlinks_and_special_files_rejected(self):
        outside = self.base / "outside.txt"
        outside.write_text("must not follow")
        (self.workspace / "link").symlink_to(outside)
        with self.assertRaises(CheckpointError):
            create_snapshot(self.store, self.workspace, ["link"])
        (self.workspace / "src/link").symlink_to(outside)
        with self.assertRaises(CheckpointError):
            self.snapshot()
        (self.workspace / "src/link").unlink()
        os.mkfifo(self.workspace / "pipe")
        with self.assertRaises(CheckpointError):
            create_snapshot(self.store, self.workspace, ["pipe"])

    def test_restore_refuses_existing_target_and_symlink_ancestor(self):
        manifest = self.snapshot()
        target = self.base / "existing"
        target.mkdir()
        protected = target / "keep.txt"
        protected.write_text("untouched")
        with self.assertRaises(CheckpointError):
            restore_snapshot(self.store, manifest["id"], target)
        self.assertEqual(protected.read_text(), "untouched")
        empty_target = self.base / "existing-empty"
        empty_target.mkdir()
        with self.assertRaises(CheckpointError):
            restore_snapshot(self.store, manifest["id"], empty_target)
        dangling = self.base / "dangling"
        dangling.symlink_to(self.base / "missing")
        with self.assertRaises(CheckpointError):
            restore_snapshot(self.store, manifest["id"], dangling)
        link_parent = self.base / "parent-link"
        link_parent.symlink_to(target, target_is_directory=True)
        with self.assertRaises(CheckpointError):
            restore_snapshot(self.store, manifest["id"], link_parent / "child")
        self.assertFalse((target / "child").exists())

    def test_explicit_supersession_preserves_history_and_rejects_stale_writer(self):
        updated = save_state(self.store, updated_state(), expected_revision=1)
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(load_state(self.store, 1)["state"], initial_state())
        self.assertEqual(load_state(self.store)["state"]["requirements"][1]["id"], "R2")
        with self.assertRaises(CheckpointError):
            save_state(self.store, initial_state(), expected_revision=1)
        self.assertEqual(load_state(self.store)["revision"], 2)

    def test_requirement_history_cannot_be_silently_rewritten_or_dropped(self):
        changed = initial_state()
        changed["requirements"][0]["text"] = "Silently changed the layout"
        dropped = initial_state()
        dropped["requirements"] = []
        for value in [changed, dropped]:
            with self.subTest(value=value), self.assertRaises(CheckpointError):
                save_state(self.store, value, expected_revision=1)
        self.assertEqual(load_state(self.store)["revision"], 1)

    def test_invalid_supersession_graph_and_reactivation_rejected(self):
        missing = initial_state()
        missing["requirements"][0].update(status="superseded", superseded_by="missing")
        cycle = updated_state()
        cycle["requirements"][1].update(status="superseded", superseded_by="R1")
        for value in [missing, cycle]:
            with self.subTest(value=value), self.assertRaises(CheckpointError):
                save_state(self.store, value, expected_revision=1)
        save_state(self.store, updated_state(), expected_revision=1)
        reactivated = updated_state()
        reactivated["requirements"][0].update(status="active", superseded_by=None)
        with self.assertRaises(CheckpointError):
            save_state(self.store, reactivated, expected_revision=2)

    def test_action_key_is_idempotent_and_intent_conflict_rejected(self):
        intent = {"operation": "close_room", "room": "synthetic-1"}
        first = begin_action(self.store, "close-1", intent)
        second = begin_action(self.store, "close-1", intent)
        self.assertEqual(first["status"], "uncertain")
        self.assertTrue(first["new_attempt_recorded"])
        self.assertFalse(second["new_attempt_recorded"])
        self.assertEqual(second["disposition"], "reconcile_before_retry")
        self.assertEqual(second["event_count"], 1)
        with self.assertRaises(CheckpointError):
            begin_action(self.store, "close-1", {"operation": "close_room", "room": "different"})

    def test_competing_begin_calls_record_one_attempt(self):
        barrier = threading.Barrier(2)

        def attempt():
            with Store(self.store_path) as independent:
                barrier.wait(timeout=10)
                return begin_action(independent, "competing-key", {"operation": "synthetic_write"})

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(attempt) for _ in range(2)]
            outcomes = [f.result(timeout=15) for f in futures]
        self.assertEqual(sum(item["new_attempt_recorded"] for item in outcomes), 1)
        self.assertTrue(all(item["disposition"] == "reconcile_before_retry" for item in outcomes))
        self.assertEqual(list_actions(self.store)[0]["event_count"], 1)

    def test_confirmation_is_idempotent_and_mismatched_receipt_rejected(self):
        with self.assertRaises(CheckpointError):
            confirm_action(self.store, "not-attempted", receipt())
        begin_action(self.store, "close-1", {"operation": "close_room"})
        first = confirm_action(self.store, "close-1", receipt())
        second = confirm_action(self.store, "close-1", receipt())
        self.assertEqual(first["status"], "confirmed")
        self.assertEqual(second["disposition"], "do_not_repeat")
        self.assertEqual(second["event_count"], 2)
        changed = receipt()
        changed["external_id"] = "different"
        with self.assertRaises(CheckpointError):
            confirm_action(self.store, "close-1", changed)

    def test_action_intent_and_receipt_tampering_detected(self):
        begin_action(self.store, "close-1", {"operation": "close_room"})
        self.store.conn.execute("UPDATE actions SET intent_json=? WHERE key='close-1'", ('{"changed":true}',))
        with self.assertRaises(CheckpointError):
            list_actions(self.store)
        self.store.conn.execute("DELETE FROM action_events WHERE action_key='close-1'")
        self.store.conn.execute("DELETE FROM actions WHERE key='close-1'")
        begin_action(self.store, "close-2", {"operation": "close_room"})
        confirm_action(self.store, "close-2", receipt())
        self.store.conn.execute("UPDATE action_events SET receipt_json=? WHERE kind='confirmed'", ('{"forged":true}',))
        with self.assertRaises(CheckpointError):
            list_actions(self.store)

    def test_action_receipt_requires_time_zone_and_verification_method(self):
        begin_action(self.store, "close-1", {"operation": "close_room"})
        bad_time = receipt()
        bad_time["observed_at"] = "2026-11-30T12:00:00"
        bad_method = receipt()
        bad_method["verification"] = "assistant_guess"
        for value in [bad_time, bad_method]:
            with self.subTest(value=value), self.assertRaises(CheckpointError):
                confirm_action(self.store, "close-1", value)
        self.assertEqual(list_actions(self.store)[0]["status"], "uncertain")

    def test_external_commit_before_crash_is_reconciled_without_repeat(self):
        service_path = self.base / "service.sqlite3"
        with sqlite3.connect(service_path) as service:
            service.execute("CREATE TABLE operations(key TEXT PRIMARY KEY, resource_id TEXT, result TEXT)")
        self.store.close()
        command = [sys.executable, str(PROJECT_ROOT / "examples/run_demo.py")]
        crashed = subprocess.run(command + ["--worker", "commit-and-crash", "--store", str(self.store_path),
                                 "--service", str(service_path)], cwd=PROJECT_ROOT,
                                 capture_output=True, text=True, timeout=20)
        self.assertEqual(crashed.returncode, 87, crashed.stderr)
        with Store(self.store_path) as pending:
            self.assertEqual(list_actions(pending)[0]["disposition"], "reconcile_before_retry")
        resumed = subprocess.run(command + ["--worker", "reconcile", "--store", str(self.store_path),
                                 "--service", str(service_path)], cwd=PROJECT_ROOT,
                                 capture_output=True, text=True, timeout=20)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        result = json.loads(resumed.stdout)
        self.assertEqual(result["before_status"], "uncertain")
        self.assertEqual(result["after_status"], "confirmed")
        self.assertEqual(result["service_mutations"], 1)
        self.assertEqual(result["disposition"], "do_not_repeat")

    def test_fresh_cli_resume_exposes_latest_state_and_action_ledger(self):
        manifest = self.snapshot()
        save_state(self.store, updated_state(), expected_revision=1)
        begin_action(self.store, "close-1", {"operation": "close_room"})
        confirm_action(self.store, "close-1", receipt())
        process = subprocess.run([sys.executable, "-m", "continuity_checkpoint", "--store", str(self.store_path),
                                  "resume", "--snapshot", manifest["id"]], cwd=PROJECT_ROOT,
                                 capture_output=True, text=True, timeout=20)
        self.assertEqual(process.returncode, 0, process.stderr)
        packet = json.loads(process.stdout)
        self.assertTrue(packet["snapshot_is_stale"])
        self.assertEqual(packet["snapshot_state"]["revision"], 1)
        self.assertEqual(packet["latest_state"]["revision"], 2)
        self.assertEqual(packet["actions"][0]["disposition"], "do_not_repeat")
        self.assertEqual(packet["workspace_freshness"], "not_checked")

    def test_cli_argument_errors_are_json_on_stderr(self):
        commands = [[], ["--store", str(self.store_path), "unknown-command"],
                    ["--store", str(self.store_path), "state", "--file", "irrelevant", "--expected-revision", "abc"]]
        for args in commands:
            with self.subTest(args=args):
                process = subprocess.run([sys.executable, "-m", "continuity_checkpoint", *args],
                                         cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=5)
                self.assertEqual(process.returncode, 2)
                self.assertEqual(process.stdout, "")
                error = json.loads(process.stderr)
                self.assertFalse(error["ok"])
                self.assertIn("Command usage error", error["error"])
                self.assertNotIn("Traceback", process.stderr)

    def test_cli_json_inputs_reject_fifo_directory_and_oversize_file(self):
        fifo = self.base / "input-pipe"
        os.mkfifo(fifo)
        large = self.base / "large.json"
        large.write_bytes(b" " * (1024 * 1024 + 1))
        for path in [fifo, self.workspace, large]:
            with self.subTest(path=path):
                process = subprocess.run([sys.executable, "-m", "continuity_checkpoint", "--store", str(self.store_path),
                                          "state", "--file", str(path), "--expected-revision", "1"],
                                         cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=3)
                self.assertEqual(process.returncode, 2)
                self.assertEqual(process.stdout, "")
                error = json.loads(process.stderr)
                self.assertFalse(error["ok"])
                self.assertNotIn("Traceback", process.stderr)
                if path == large:
                    self.assertIn("1 MiB", error["error"])
        self.assertEqual(load_state(self.store)["revision"], 1)

    def test_cli_deep_json_returns_structured_error_without_traceback(self):
        deep = self.base / "deep.json"
        original = load_state(self.store)
        for depth in (65, 20000):
            with self.subTest(depth=depth):
                deep.write_text("[" * depth + "0" + "]" * depth)
                process = subprocess.run([sys.executable, "-m", "continuity_checkpoint", "--store", str(self.store_path),
                                          "state", "--file", str(deep), "--expected-revision", "1"],
                                         cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=5)
                self.assertEqual(process.returncode, 2)
                self.assertEqual(process.stdout, "")
                error = json.loads(process.stderr)
                self.assertFalse(error["ok"])
                # The decoder's recursion ceiling varies by Python version.
                # If decoding succeeds, our explicit depth limit must reject it.
                self.assertIn(error["type"], ("RecursionError", "CheckpointError"))
                if error["type"] == "CheckpointError":
                    self.assertEqual(error["error"], "JSON payload exceeds the supported nesting depth")
                self.assertNotIn("Traceback", process.stderr)
                self.assertEqual(load_state(self.store), original)

    def test_destination_created_at_publication_is_not_overwritten(self):
        import continuity_checkpoint.snapshots as snapshots_module
        manifest = self.snapshot()
        target = self.base / "raced-destination"
        original = snapshots_module._rename_noreplace
        identity = {}

        def race(parent_fd, source, destination):
            os.mkdir(destination, dir_fd=parent_fd)
            identity["inode"] = os.stat(destination, dir_fd=parent_fd).st_ino
            return original(parent_fd, source, destination)

        with patch.object(snapshots_module, "_rename_noreplace", race):
            with self.assertRaises(CheckpointError):
                restore_snapshot(self.store, manifest["id"], target)
        self.assertEqual(target.stat().st_ino, identity["inode"])
        self.assertEqual(list(target.iterdir()), [])
        self.assertEqual(list(self.base.glob(".continuity-restore-*")), [])

    def test_missing_store_is_not_created_and_corrupt_store_is_rejected(self):
        missing = self.base / "missing.sqlite3"
        with self.assertRaises(CheckpointError):
            Store(missing)
        self.assertFalse(missing.exists())
        corrupt = self.base / "corrupt.sqlite3"
        bad_bytes = b"This is not a SQLite checkpoint database.\n"
        corrupt.write_bytes(bad_bytes)
        with self.assertRaises(CheckpointError):
            Store(corrupt)
        self.assertEqual(corrupt.read_bytes(), bad_bytes)


if __name__ == "__main__":
    unittest.main()
