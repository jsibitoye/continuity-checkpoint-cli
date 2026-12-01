"""Fresh-process contracts for scheduled backup and capacity monitoring."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from continuity_checkpoint.db import Store
from continuity_checkpoint.ledger import save_state


ROOT = Path(__file__).resolve().parents[1]


class OperationsCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="continuity-ops-cli-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        (self.workspace / "main.py").write_text("print('fixture')\n")
        self.store = self.base / "store.sqlite3"
        with Store.initialize(self.store, "operations-cli") as store:
            save_state(store, {"goal": "Exercise operational commands", "requirements": [],
                               "decisions": [], "next_steps": [], "unknowns": []}, expected_revision=0)
        self.config = self.base / "project.json"
        self.config.write_text(json.dumps({
            "format_version": 1, "project": "operations-cli", "workspace": "workspace",
            "store": "store.sqlite3", "include": ["main.py"], "quiet_seconds": 0,
            "interval_seconds": 1,
        }))
        self.destination = self.base / "backups"
        self.destination.mkdir()
        self.backup_config = self.base / "backup.json"
        self.backup_config.write_text(json.dumps({
            "format_version": 1, "project": "operations-cli", "store": "store.sqlite3",
            "backup_directory": "backups", "timeout_seconds": 10,
        }))

    def cli(self, *args, expected=0):
        result = subprocess.run([sys.executable, "-m", "continuity_checkpoint", *map(str, args)],
                                cwd=ROOT, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(result.stdout if expected == 2 else result.stderr)
        return json.loads(result.stderr if expected == 2 else result.stdout)

    def test_backup_health_follows_exact_artifact_and_new_success(self):
        self.cli("capture", "--config", self.config)
        missing = self.cli("backup-health", "--config", self.backup_config, expected=3)
        self.assertIn("no_verified_backup", missing["reasons"])
        first = self.cli("backup-cycle", "--config", self.backup_config)
        self.assertTrue(first["ok"])
        healthy = self.cli("backup-health", "--config", self.backup_config, "--max-age", "60")
        self.assertTrue(healthy["healthy"])
        self.assertEqual(healthy["remote_durability"], "not_established")
        old_path = Path(first["backup_path"])
        old_path.write_bytes(b"damaged synthetic backup")
        damaged = self.cli("backup-health", "--config", self.backup_config, expected=3)
        self.assertIn("backup_verification_failed", damaged["reasons"])
        second = self.cli("backup-cycle", "--config", self.backup_config)
        self.assertNotEqual(second["backup_path"], first["backup_path"])
        self.assertEqual(old_path.read_bytes(), b"damaged synthetic backup")
        status = self.cli("backup-status", "--config", self.backup_config)
        self.assertEqual(status["record"]["last_verified"]["operation_id"], second["operation_id"])
        self.assertTrue(self.cli("backup-health", "--config", self.backup_config)["healthy"])

    def test_capacity_flags_and_unhealthy_exit_are_machine_readable(self):
        self.cli("capture", "--config", self.config)
        healthy = self.cli("health", "--config", self.config, "--min-free-bytes", "1")
        self.assertTrue(healthy["capacity"]["observed"])
        database = self.cli("health", "--config", self.config, "--max-database-bytes", "1", expected=3)
        self.assertIn("database_size_threshold_reached", database["reasons"])
        records = self.cli("health", "--config", self.config, "--max-table-records", "1", expected=3)
        self.assertIn("table_record_threshold_reached:states", records["reasons"])
        for flag, value in (("--min-free-bytes", "0"), ("--max-database-bytes", "-1"),
                            ("--max-table-records", "100001"), ("--max-table-records", "1.5")):
            with self.subTest(flag=flag, value=value):
                self.assertFalse(self.cli("health", "--config", self.config, flag, value, expected=2)["ok"])

    def test_operational_commands_reject_ambiguous_store_and_invalid_age(self):
        for command in ("backup-cycle", "backup-status", "backup-health"):
            with self.subTest(command=command):
                error = self.cli("--store", self.store, command, "--config", self.backup_config, expected=2)
                self.assertIn("do not also pass --store", error["error"])
        self.assertEqual(list(self.destination.iterdir()), [])
        self.cli("backup-health", "--config", self.backup_config, "--max-age", "nan", expected=2)


if __name__ == "__main__":
    unittest.main()
