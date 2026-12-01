"""Scheduled-backup receipts and failure recovery use disposable local data."""

from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from continuity_checkpoint.backup import export_backup, generate_backup_key, import_backup
from continuity_checkpoint.backup_runner import (
    BackupBusy, _paths, assess_backup_health, backup_lock, backup_status,
    load_backup_config, run_backup_cycle,
)
from continuity_checkpoint.db import CheckpointError, Store
from continuity_checkpoint.ledger import load_state, save_state
from continuity_checkpoint.snapshots import create_snapshot, restore_snapshot


ROOT = Path(__file__).resolve().parents[1]


class BackupRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="continuity-backup-runner-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        (self.workspace / "main.txt").write_text("synthetic source\n")
        self.store_path = self.base / "project.sqlite3"
        self.directory = self.base / "backups"
        self.directory.mkdir()
        self.config_path = self.base / "backup.json"
        self.data = {"format_version": 1, "project": "backup-runner-test", "store": "project.sqlite3",
                     "backup_directory": "backups", "timeout_seconds": 30,
                     "maximum_age_seconds": 900}
        self.state = {"goal": "Recover synthetic source and decisions", "requirements": [],
                      "decisions": [], "next_steps": ["Verify recovered application"], "unknowns": []}
        with Store.initialize(self.store_path, self.data["project"]) as store:
            save_state(store, self.state, expected_revision=0)
            self.snapshot = create_snapshot(store, self.workspace, ["main.txt"])
            self.store_id = store.store_id
        self.config = self.write_config()

    def write_config(self, **changes):
        value = dict(self.data)
        value.update(changes)
        self.config_path.write_text(json.dumps(value))
        return load_backup_config(self.config_path)

    def record(self):
        return json.loads(_paths(self.config)["status"].read_text())

    def change_record(self, transform):
        path = _paths(self.config)["status"]
        data = json.loads(path.read_text())
        transform(data)
        path.write_text(json.dumps(data))

    def test_plaintext_cycle_preserves_source_and_state_and_has_healthy_receipt(self):
        previous_cwd = Path.cwd()
        try:
            os.chdir(self.directory)
            config = load_backup_config(self.config_path)
            result = run_backup_cycle(config)
        finally:
            os.chdir(previous_cwd)
        self.assertEqual(config.store, self.store_path)
        self.assertEqual(result["store_id"], self.store_id)
        self.assertEqual(result["status"], "verified")
        self.assertFalse(result["verified_backup"]["encrypted"])
        self.assertEqual(self.record()["last_verified"], result)
        self.assertFalse(backup_status(config)["backup_active"])
        self.assertFalse(backup_status(config)["interrupted"])
        self.assertTrue(assess_backup_health(config)["healthy"])
        self.assertEqual(assess_backup_health(config)["remote_durability"], "not_established")
        recovered = self.base / "recovered.sqlite3"
        import_backup(result["backup_path"], recovered)
        with Store(recovered) as store:
            self.assertEqual(load_state(store)["state"], self.state)
            restore_snapshot(store, self.snapshot["id"], self.base / "restored")
        self.assertEqual((self.base / "restored/main.txt").read_text(), "synthetic source\n")

    def test_encrypted_cycle_and_key_rotation_health_without_secret_receipts(self):
        key = self.base / "backup.key"
        generate_backup_key(key)
        config = self.write_config(key_file="backup.key")
        result = run_backup_cycle(config)
        self.assertTrue(result["verified_backup"]["encrypted"])
        self.assertTrue(assess_backup_health(config)["healthy"])
        old_key = key.read_bytes()
        self.assertNotIn(old_key.hex(), json.dumps(result))
        key.write_bytes(os.urandom(32))
        health = assess_backup_health(config)
        self.assertFalse(health["healthy"])
        self.assertIn("backup_verification_failed", health["reasons"])
        self.assertTrue(Path(result["backup_path"]).is_file())

    def test_configuration_rejects_ambiguous_or_unsafe_inputs(self):
        for changes in ({"extra": True}, {"format_version": True}, {"project": "\n"},
                        {"timeout_seconds": True}, {"timeout_seconds": 0},
                        {"maximum_age_seconds": float("inf")}, {"backup_directory": "."},
                        {"key_file": "backups/key"}, {"key_file": "backup.json"},
                        {"key_file": None}, {"backup_directory": "missing"}):
            with self.subTest(changes=changes), self.assertRaises(CheckpointError):
                self.write_config(**changes)
        self.config_path.write_text('{"project":"one","project":"two"}')
        with self.assertRaises(CheckpointError):
            load_backup_config(self.config_path)
        self.config_path.write_text(" " * (64 * 1024 + 1))
        with self.assertRaises(CheckpointError):
            load_backup_config(self.config_path)
        self.config_path.unlink()
        os.mkfifo(self.config_path)
        with self.assertRaises(CheckpointError):
            load_backup_config(self.config_path)

    def test_repeated_cycles_create_distinct_artifacts_without_overwriting(self):
        first = run_backup_cycle(self.config)
        before = Path(first["backup_path"]).read_bytes()
        second = run_backup_cycle(self.config)
        self.assertNotEqual(first["backup_path"], second["backup_path"])
        self.assertEqual(Path(first["backup_path"]).read_bytes(), before)
        self.assertEqual(len(list(self.directory.glob("*.ccbackup"))), 2)
        self.assertEqual(self.record()["last_verified"], second)
        self.assertLess(_paths(self.config)["status"].stat().st_size, 64 * 1024)

    def test_collision_does_not_overwrite_artifact_or_historical_success(self):
        first = run_backup_cycle(self.config)
        target = Path(first["backup_path"])
        before = target.read_bytes()
        with patch("continuity_checkpoint.backup_runner._new_target", return_value=target), self.assertRaises(CheckpointError):
            run_backup_cycle(self.config)
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(self.record()["last_verified"], first)
        self.assertEqual(self.record()["phase"], "error")
        self.assertIn("last_backup_failed", assess_backup_health(self.config)["reasons"])

    def test_published_readback_failure_cannot_replace_success(self):
        first = run_backup_cycle(self.config)
        with patch("continuity_checkpoint.backup_runner.verify_backup", side_effect=CheckpointError("injected readback failure")), self.assertRaises(CheckpointError):
            run_backup_cycle(self.config)
        record = self.record()
        self.assertEqual(record["last_verified"], first)
        self.assertEqual(record["phase"], "error")
        self.assertEqual(record["attempt"]["backup_outcome"], "published_but_success_not_established")
        self.assertTrue(Path(record["attempt"]["attempted_backup_path"]).is_file())
        self.assertEqual(len(list(self.directory.glob("*.ccbackup"))), 2)

    def test_success_receipt_failure_preserves_prior_verified_backup(self):
        from continuity_checkpoint.backup_runner import _write_record
        first = run_backup_cycle(self.config)

        def fail_complete(config, operation, identity, phase, attempt, last):
            if phase == "complete":
                raise OSError("injected status publication failure")
            return _write_record(config, operation, identity, phase, attempt, last)

        with patch("continuity_checkpoint.backup_runner._write_record", side_effect=fail_complete), self.assertRaises(CheckpointError):
            run_backup_cycle(self.config)
        record = self.record()
        self.assertEqual(record["last_verified"], first)
        self.assertEqual(record["attempt"]["backup_outcome"], "verified_but_success_receipt_incomplete")
        self.assertFalse(assess_backup_health(self.config)["healthy"])

    def test_open_failure_then_export_failure_preserve_verified_history(self):
        first = run_backup_cycle(self.config)
        with patch("continuity_checkpoint.backup_runner.Store", side_effect=CheckpointError("injected open failure")), self.assertRaises(CheckpointError):
            run_backup_cycle(self.config)
        self.assertIsNone(self.record()["store_id"])
        self.assertEqual(self.record()["last_verified"], first)
        with patch("continuity_checkpoint.backup_runner.export_backup", side_effect=CheckpointError("injected export failure")), self.assertRaises(CheckpointError):
            run_backup_cycle(self.config)
        self.assertEqual(self.record()["store_id"], self.store_id)
        self.assertEqual(self.record()["last_verified"], first)
        self.assertIn("last_backup_failed", assess_backup_health(self.config)["reasons"])

    def test_overlapping_cycle_leaves_active_status_untouched(self):
        run_backup_cycle(self.config)
        path = _paths(self.config)["status"]
        before = path.read_bytes()
        with backup_lock(self.config):
            self.assertTrue(backup_status(self.config)["backup_active"])
            with self.assertRaises(BackupBusy):
                run_backup_cycle(self.config)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(backup_status(self.config)["backup_active"])

    def test_idle_status_holds_lock_while_reading_the_receipt(self):
        from continuity_checkpoint.backup_runner import _read_record
        run_backup_cycle(self.config)
        observed = False

        def read_with_competing_cycle(path):
            nonlocal observed
            if not observed:
                observed = True
                with self.assertRaises(BackupBusy):
                    run_backup_cycle(self.config)
            return _read_record(path)

        with patch("continuity_checkpoint.backup_runner._read_record", side_effect=read_with_competing_cycle):
            status = backup_status(self.config)
        self.assertTrue(observed)
        self.assertFalse(status["backup_active"])
        self.assertFalse(status["interrupted"])
        self.assertEqual(len(list(self.directory.glob("*.ccbackup"))), 1)

    def test_first_writer_after_absent_lock_probe_is_observed_active(self):
        from continuity_checkpoint.backup_runner import _read_record, _write_record
        operation = "a" * 32
        started = False
        with ExitStack() as writer:
            def start_before_read(path):
                nonlocal started
                if not started:
                    started = True
                    writer.enter_context(backup_lock(self.config))
                    attempt = {"ok": False, "status": "running", "operation_id": operation,
                               "started_utc": datetime.now(timezone.utc).isoformat(),
                               "backup_path": str(self.directory / "first.ccbackup")}
                    _write_record(self.config, operation, self.store_id, "running", attempt, None)
                return _read_record(path)

            with patch("continuity_checkpoint.backup_runner._read_record", side_effect=start_before_read):
                status = backup_status(self.config)
            self.assertTrue(started)
            self.assertTrue(status["backup_active"])
            self.assertFalse(status["interrupted"])
            self.assertEqual(status["record"]["phase"], "running")

    def test_forced_process_exit_leaves_interruption_evidence_and_releases_lock(self):
        marker = self.base / "in-export"
        script = """
import sys,time
from pathlib import Path
from unittest.mock import patch
from continuity_checkpoint.backup_runner import load_backup_config,run_backup_cycle
def blocked(*args,**kwargs):
    Path(sys.argv[2]).write_text('entered synthetic export boundary')
    time.sleep(30)
with patch('continuity_checkpoint.backup_runner.export_backup',side_effect=blocked):
    run_backup_cycle(load_backup_config(sys.argv[1]))
"""
        proc = subprocess.Popen([sys.executable, "-c", script, str(self.config_path), str(marker)],
                                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.01)
            self.assertTrue(marker.exists())
            self.assertTrue(backup_status(self.config)["backup_active"])
            proc.kill()
            proc.wait(timeout=5)
            status = backup_status(self.config)
            self.assertFalse(status["backup_active"])
            self.assertTrue(status["interrupted"])
            health = assess_backup_health(self.config)
            self.assertIn("backup_interrupted", health["reasons"])
            self.assertIn("no_verified_backup", health["reasons"])
            self.assertTrue(run_backup_cycle(self.config)["ok"])
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)

    def test_store_replacement_during_cycle_cannot_claim_success(self):
        first = run_backup_cycle(self.config)

        def replace_after_export(store, target, **kwargs):
            result = export_backup(store, target, **kwargs)
            self.store_path.rename(self.base / "retained-original.sqlite3")
            with Store.initialize(self.store_path, self.data["project"]):
                pass
            return result

        with patch("continuity_checkpoint.backup_runner.export_backup", side_effect=replace_after_export), self.assertRaises(CheckpointError):
            run_backup_cycle(self.config)
        self.assertEqual(self.record()["last_verified"], first)
        self.assertFalse(backup_status(self.config)["store_matches"])
        self.assertIn("store_replaced", assess_backup_health(self.config)["reasons"])

    def test_health_detects_age_configuration_corruption_and_receipt_mismatch(self):
        result = run_backup_cycle(self.config)
        original_record = _paths(self.config)["status"].read_text()
        for seconds, reason in ((1000, "backup_is_too_old"), (-600, "backup_time_is_in_the_future")):
            _paths(self.config)["status"].write_text(original_record)
            self.change_record(lambda r: r["last_verified"].update(finished_utc=(datetime.now(timezone.utc)-timedelta(seconds=seconds)).isoformat()))
            self.assertIn(reason, assess_backup_health(self.config)["reasons"])
        _paths(self.config)["status"].write_text(original_record)
        changed = self.write_config(maximum_age_seconds=1800)
        self.assertIn("configuration_changed", assess_backup_health(changed)["reasons"])
        self.change_record(lambda r: r["last_verified"]["verified_backup"].update(backup_sha256="0"*64))
        self.assertIn("backup_receipt_mismatch", assess_backup_health(self.config)["reasons"])
        _paths(self.config)["status"].write_text(original_record)
        target = Path(result["backup_path"])
        target.write_bytes(b"damaged synthetic archive")
        self.assertIn("backup_verification_failed", assess_backup_health(self.config)["reasons"])

    def test_insecure_or_malformed_sidecars_fail_without_replacement(self):
        for kind in ("symlink", "hardlink", "wide-permissions", "fifo"):
            with self.subTest(kind=kind):
                lock = _paths(self.config)["lock"]
                victim = self.base / ("victim-"+kind)
                victim.write_text("must remain untouched")
                victim.chmod(0o600)
                if kind == "symlink":
                    lock.symlink_to(victim)
                elif kind == "hardlink":
                    os.link(victim,lock)
                elif kind == "wide-permissions":
                    lock.write_text("public metadata")
                    lock.chmod(0o644)
                else:
                    os.mkfifo(lock)
                with self.assertRaises(CheckpointError):
                    run_backup_cycle(self.config)
                self.assertEqual(victim.read_text(), "must remain untouched")
                lock.unlink()
        status = _paths(self.config)["status"]
        status.write_text('{"format_version":1,"format_version":1}')
        status.chmod(0o600)
        before = status.read_bytes()
        with self.assertRaises(CheckpointError):
            run_backup_cycle(self.config)
        self.assertEqual(status.read_bytes(), before)
        self.assertEqual(list(self.directory.iterdir()), [])
        status.unlink()
        run_backup_cycle(self.config)
        original = status.read_text()
        malformed = (
            lambda r: r.update(pid=True),
            lambda r: r.update(operation_id="not-an-operation"),
            lambda r: r.update(project=7),
            lambda r: r.update(updated_utc="2025-01-01T00:00:00"),
            lambda r: r["attempt"].update(status="running"),
            lambda r: r["last_verified"].update(verified_backup=[]),
        )
        for mutate in malformed:
            status.write_text(original)
            self.change_record(mutate)
            before = status.read_bytes()
            with self.assertRaises(CheckpointError):
                backup_status(self.config)
            with self.assertRaises(CheckpointError):
                run_backup_cycle(self.config)
            self.assertEqual(status.read_bytes(), before)
        self.assertEqual(len(list(self.directory.glob("*.ccbackup"))), 1)

    def test_deadline_is_shared_across_export_and_published_verification(self):
        config = self.write_config(timeout_seconds=1)

        def slow_export(store, target, **kwargs):
            result = export_backup(store, target, **kwargs)
            time.sleep(1.05)
            return result

        with patch("continuity_checkpoint.backup_runner.export_backup", side_effect=slow_export), \
             patch("continuity_checkpoint.backup_runner.verify_backup") as verifier, \
             self.assertRaises(CheckpointError):
            run_backup_cycle(config)
        verifier.assert_not_called()
        self.assertEqual(self.record()["phase"], "error")
        self.assertIsNone(self.record()["last_verified"])
        self.assertEqual(len(list(self.directory.glob("*.ccbackup"))), 1)

    def test_wrong_project_and_missing_key_are_recorded_without_success(self):
        config = self.write_config(project="another-project")
        with self.assertRaises(CheckpointError):
            run_backup_cycle(config)
        self.assertEqual(self.record()["phase"], "error")
        self.assertIsNone(self.record()["last_verified"])
        config = self.write_config(key_file="missing.key")
        with self.assertRaises(CheckpointError):
            run_backup_cycle(config)
        self.assertEqual(self.record()["phase"], "error")
        self.assertEqual(list(self.directory.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
