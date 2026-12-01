"""End-to-end command wiring and local health gates in fresh processes."""

from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

from continuity_checkpoint.db import Store


ROOT = Path(__file__).resolve().parents[1]


class ProductionCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="continuity-cli-test-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.workspace = self.base / "workspace"
        (self.workspace / "src").mkdir(parents=True)
        self.source = self.workspace / "src/main.py"
        self.source.write_text("print('synthetic')\n")
        self.store = self.base / "store.sqlite3"
        self.state_path = self.base / "state.json"
        self.state = {"goal": "CLI recovery acceptance", "requirements": [], "decisions": [],
                      "next_steps": ["Check captured source"], "unknowns": []}
        self.state_path.write_text(json.dumps(self.state))
        self.config_path = self.base / "project.json"
        self.config = {"format_version": 1, "project": "cli-test", "workspace": "workspace",
                       "store": "store.sqlite3", "include": ["src"], "quiet_seconds": 0,
                       "interval_seconds": 1}
        self.config_path.write_text(json.dumps(self.config))
        created = self.cli("--store", self.store, "init", "--project", "cli-test")
        self.assertEqual(created["schema_version"], 2)
        self.cli("--store", self.store, "state", "--file", self.state_path, "--expected-revision", "0")

    def process(self, *args):
        return subprocess.run([sys.executable, "-m", "continuity_checkpoint", *map(str, args)],
                              cwd=ROOT, capture_output=True, text=True, timeout=20)

    def cli(self, *args, expected=0):
        proc = self.process(*args)
        self.assertEqual(proc.returncode, expected, proc.stderr + proc.stdout)
        self.assertNotIn("Traceback", proc.stderr)
        payload = proc.stderr if expected == 2 else proc.stdout
        return json.loads(payload)

    def count(self):
        with Store(self.store) as store:
            return store.conn.execute("SELECT count(*) FROM snapshots").fetchone()[0]

    def test_initialize_capture_health_and_config_store_selection(self):
        self.cli("health", "--config", self.config_path, expected=3)
        captured = self.cli("capture", "--config", self.config_path)
        self.assertTrue(captured["ok"])
        self.assertEqual(captured["verified_snapshot"]["file_count"], 1)
        healthy = self.cli("health", "--config", self.config_path, "--max-age", "60")
        self.assertTrue(healthy["healthy"])
        self.assertEqual(healthy["remote_durability"], "not_established")
        self.assertEqual(healthy["status"]["store_id"], captured["store_id"])
        conflict = self.cli("--store", self.store, "capture", "--config", self.config_path, expected=2)
        self.assertIn("do not also pass --store", conflict["error"])
        self.cli("verify-store", expected=2)
        self.assertEqual(self.count(), 1)

    def test_health_detects_stale_receipt_and_requires_live_runner(self):
        self.cli("capture", "--config", self.config_path)
        not_running = self.cli("health", "--config", self.config_path, "--require-running", expected=3)
        self.assertIn("runner_not_running", not_running["reasons"])
        status_path = Path(str(self.store) + ".runner.status.json")
        value = json.loads(status_path.read_text())
        value["last_verified"]["finished_utc"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        status_path.write_text(json.dumps(value))
        stale = self.cli("health", "--config", self.config_path, "--max-age", "120", expected=3)
        self.assertIn("checkpoint_is_too_old", stale["reasons"])

    def test_health_rejects_changed_config_and_new_requirements_until_capture(self):
        self.cli("capture", "--config", self.config_path)
        self.config["include"] = ["src/main.py"]
        self.config_path.write_text(json.dumps(self.config))
        changed = self.cli("health", "--config", self.config_path, expected=3)
        self.assertIn("configuration_changed", changed["reasons"])
        self.cli("capture", "--config", self.config_path)
        self.state["next_steps"] = ["Implement the newly agreed follow-up"]
        self.state_path.write_text(json.dumps(self.state))
        self.cli("--store", self.store, "state", "--file", self.state_path, "--expected-revision", "1")
        newer = self.cli("health", "--config", self.config_path, expected=3)
        self.assertIn("newer_requirements_not_checkpointed", newer["reasons"])
        self.cli("capture", "--config", self.config_path)
        self.assertTrue(self.cli("health", "--config", self.config_path)["healthy"])

    def test_watch_outputs_json_lines_and_bounded_summary(self):
        process = self.process("watch", "--config", self.config_path, "--max-cycles", "2")
        self.assertEqual(process.returncode, 0, process.stderr)
        lines = [json.loads(line) for line in process.stdout.splitlines()]
        self.assertEqual([row["event"] for row in lines], ["capture", "capture", "watch_stopped"])
        self.assertEqual(lines[0]["status"], "created")
        self.assertEqual(lines[1]["status"], "unchanged")
        self.assertEqual(lines[2]["cycles"], 2)
        self.assertTrue(lines[2]["last_cycle_verified"])
        self.assertEqual(self.count(), 1)

    def test_bounded_watch_returns_exit_three_when_final_source_is_busy(self):
        self.config["quiet_seconds"] = 0.3
        self.config_path.write_text(json.dumps(self.config))
        stopped = threading.Event()

        def writer():
            count = 0
            while not stopped.wait(0.005):
                count += 1
                self.source.write_text(f"concurrent edit {count}\n")

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            process = self.process("watch", "--config", self.config_path, "--max-cycles", "1")
        finally:
            stopped.set()
            thread.join(timeout=5)
        self.assertEqual(process.returncode, 3, process.stderr + process.stdout)
        lines = [json.loads(line) for line in process.stdout.splitlines()]
        self.assertEqual(lines[0]["status"], "deferred")
        self.assertFalse(lines[-1]["last_cycle_verified"])
        self.assertEqual(lines[-1]["deferred"], 1)
        self.assertEqual(self.count(), 0)

    def _backup_roundtrip(self, *, encrypted):
        capture = self.cli("capture", "--config", self.config_path)
        key_args = []
        if encrypted:
            key = self.base / "backup.key"
            created = self.cli("backup-keygen", "--target", key)
            self.assertEqual(key.stat().st_size, 32)
            self.assertNotIn(key.read_bytes().hex(), json.dumps(created))
            key_args = ["--key-file", key]
        backup = self.base / "project.ccb"
        exported = self.cli("--store", self.store, "backup-export", "--target", backup, *key_args)
        self.assertEqual(exported["encrypted"], encrypted)
        verified = self.cli("backup-verify", "--file", backup, *key_args)
        self.assertTrue(verified["verified"])
        self.assertEqual(exported["backup_sha256"], verified["backup_sha256"])
        self.store.unlink()
        shutil.rmtree(self.workspace)
        recovered = self.base / "recovered.sqlite3"
        self.cli("backup-import", "--file", backup, "--target", recovered, *key_args)
        self.cli("--store", recovered, "verify-store")
        target = self.base / "recovered-workspace"
        self.cli("--store", recovered, "restore", "--snapshot", capture["snapshot_id"], "--target", target)
        self.assertEqual((target / "src/main.py").read_text(), "print('synthetic')\n")

    def test_plain_backup_cli_recovers_after_original_store_and_source_are_removed(self):
        self._backup_roundtrip(encrypted=False)

    @unittest.skipUnless(importlib.util.find_spec("cryptography"), "Optional encryption dependency is not installed")
    def test_keygen_and_encrypted_backup_cli_roundtrip(self):
        self._backup_roundtrip(encrypted=True)

    def test_retention_plan_is_read_only_and_apply_requires_backup(self):
        for number in range(3):
            self.source.write_text(f"version {number}\n")
            self.cli("capture", "--config", self.config_path)
        self.cli("--store", self.store, "prune", "--keep-latest", "1")
        self.assertEqual(self.count(), 3)
        self.cli("--store", self.store, "prune", "--keep-latest", "1", "--apply", expected=2)
        self.assertEqual(self.count(), 3)
        backup = self.base / "before-prune.ccb"
        result = self.cli("--store", self.store, "prune", "--keep-latest", "1", "--apply", "--backup", backup)
        self.assertTrue(result["applied"])
        self.assertEqual(self.count(), 1)
        self.assertTrue(self.cli("backup-verify", "--file", backup)["verified"])


if __name__ == "__main__":
    unittest.main()
