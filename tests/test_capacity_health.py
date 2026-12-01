"""Observed capacity gates on disposable stores; no disk-exhaustion exercise."""

from collections import namedtuple
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from continuity_checkpoint.backup import MAX_DATABASE_BYTES, MAX_RECORDS
from continuity_checkpoint.db import CheckpointError, Store
from continuity_checkpoint.health import (
    DEFAULT_MAX_DATABASE_BYTES, DEFAULT_MAX_TABLE_RECORDS, DEFAULT_MIN_FREE_BYTES,
    assess_capacity, assess_health,
)
from continuity_checkpoint.ledger import save_state
from continuity_checkpoint.project import load_project
from continuity_checkpoint.runner import run_once


DiskUsage = namedtuple("DiskUsage", "total used free")
AMPLE_DISK = DiskUsage(10 * 1024**3, 2 * 1024**3, 8 * 1024**3)


class CapacityHealthTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="continuity-capacity-test-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        (self.workspace / "main.txt").write_text("synthetic project source\n")
        self.path = self.base / "store.sqlite3"
        with Store.initialize(self.path, "capacity-test") as store:
            save_state(store, {"goal": "Preserve a small synthetic project", "requirements": [],
                               "decisions": [], "next_steps": [], "unknowns": []},
                       expected_revision=0)
        config_path = self.base / "project.json"
        config_path.write_text(json.dumps({
            "format_version": 1, "project": "capacity-test", "workspace": "workspace",
            "store": "store.sqlite3", "include": ["main.txt"],
            "interval_seconds": 60, "quiet_seconds": 0,
        }))
        self.config = load_project(config_path)

    def health(self, **kwargs):
        with patch("continuity_checkpoint.health.shutil.disk_usage", return_value=AMPLE_DISK):
            return assess_health(self.config, **kwargs)

    def test_default_health_reports_capacity_without_mutating_database(self):
        captured = run_once(self.config)
        before = self.path.read_bytes()
        with patch("continuity_checkpoint.health.shutil.disk_usage", return_value=AMPLE_DISK) as disk:
            result = assess_health(self.config, max_age=60, require_running=False)
        self.assertTrue(result["healthy"])
        capacity = result["capacity"]
        self.assertTrue(capacity["observed"])
        self.assertEqual(capacity["store_id"], captured["store_id"])
        self.assertEqual(capacity["database"]["file_bytes"], len(before))
        self.assertEqual(capacity["database"]["page_bytes"], len(before))
        self.assertEqual(capacity["thresholds"], {
            "min_free_bytes": DEFAULT_MIN_FREE_BYTES,
            "max_database_bytes": DEFAULT_MAX_DATABASE_BYTES,
            "max_table_records": DEFAULT_MAX_TABLE_RECORDS,
        })
        self.assertEqual(capacity["tables"], {
            "states": {"observed_rows": 1, "exact": True},
            "snapshots": {"observed_rows": 1, "exact": True},
            "blobs": {"observed_rows": 1, "exact": True},
            "actions": {"observed_rows": 0, "exact": True},
            "action_events": {"observed_rows": 0, "exact": True},
        })
        disk.assert_called_once_with(self.path)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(result["remote_durability"], "not_established")

    def test_capacity_remains_visible_without_a_verified_capture(self):
        result = self.health()
        self.assertFalse(result["healthy"])
        self.assertIn("no_verified_capture", result["reasons"])
        self.assertTrue(result["capacity"]["observed"])
        self.assertTrue(result["capacity"]["healthy"])
        self.assertEqual(result["capacity"]["tables"]["states"]["observed_rows"], 1)

    def test_configured_database_and_record_thresholds_gate_existing_capture(self):
        run_once(self.config)
        size = self.path.stat().st_size
        result = self.health(max_database_bytes=size, max_table_records=1)
        self.assertFalse(result["healthy"])
        self.assertIn("database_size_threshold_reached", result["reasons"])
        self.assertIn("table_record_threshold_reached:states", result["reasons"])
        self.assertIn("table_record_threshold_reached:snapshots", result["reasons"])
        self.assertIn("table_record_threshold_reached:blobs", result["reasons"])
        self.assertTrue(self.health(max_database_bytes=size + 1, max_table_records=2)["healthy"])

    def test_free_space_floor_uses_observed_store_filesystem_and_inclusive_boundary(self):
        run_once(self.config)
        floor = 700_000
        for free, expected in ((floor - 1, False), (floor, True)):
            with self.subTest(free=free), patch(
                "continuity_checkpoint.health.shutil.disk_usage",
                return_value=DiskUsage(floor * 4, floor * 4 - free, free),
            ):
                result = assess_health(self.config, min_free_bytes=floor)
                self.assertEqual(result["healthy"], expected)
                self.assertEqual("store_filesystem_low_free_space" in result["reasons"], not expected)
                self.assertEqual(result["capacity"]["filesystem"]["free_bytes"], free)

    def test_invalid_capacity_thresholds_fail_before_observation(self):
        invalid = (True, False, 0, -1, 1.5, float("nan"), float("inf"), "100")
        for field in ("min_free_bytes", "max_database_bytes", "max_table_records"):
            for value in invalid:
                with self.subTest(field=field, value=value), patch(
                    "continuity_checkpoint.health.runner_status"
                ) as status, self.assertRaises(CheckpointError):
                    assess_health(self.config, **{field: value})
                status.assert_not_called()
        for field, maximum in (("min_free_bytes", (1 << 63) - 1),
                               ("max_database_bytes", MAX_DATABASE_BYTES),
                               ("max_table_records", MAX_RECORDS)):
            with self.subTest(field=field), self.assertRaises(CheckpointError):
                self.health(**{field: maximum + 1})
        with Store(self.path) as store, self.assertRaises(CheckpointError):
            assess_capacity(store, max_table_records=False)

    def test_filesystem_observation_error_cannot_report_capacity_healthy(self):
        run_once(self.config)
        with patch("continuity_checkpoint.health.shutil.disk_usage", side_effect=OSError("fixture unavailable")):
            result = assess_health(self.config)
        self.assertFalse(result["healthy"])
        self.assertIn("capacity_observation_failed", result["reasons"])
        self.assertFalse(result["capacity"]["observed"])
        self.assertFalse(result["capacity"]["healthy"])
        self.assertIn("fixture unavailable", result["capacity"]["error"])
        self.assertNotIn("checkpoint_verification_failed", result["reasons"])

    def test_capacity_counts_do_not_mask_corrupt_checkpoint_content(self):
        run_once(self.config)
        with Store(self.path) as store, store.transaction() as conn:
            original = conn.execute("SELECT data FROM blobs").fetchone()[0]
            conn.execute("UPDATE blobs SET data=?", (b"X" + original[1:],))
        result = self.health()
        self.assertFalse(result["healthy"])
        self.assertIn("checkpoint_verification_failed", result["reasons"])
        self.assertTrue(result["capacity"]["observed"])
        self.assertTrue(result["capacity"]["healthy"])

    def test_row_count_is_bounded_and_marks_large_total_as_lower_bound(self):
        # This small disposable record-only fixture exercises the format's
        # actual count boundary; it does not allocate large blobs or fill disk.
        with Store(self.path) as store:
            with store.transaction() as conn:
                conn.executemany(
                    "INSERT INTO actions(key,intent_json,intent_sha256,created_utc) VALUES(?,?,?,?)",
                    ((f"fixture-{i}", "{}", hashlib.sha256(b"{}").hexdigest(),
                      "2026-11-30T00:00:00+00:00") for i in range(MAX_RECORDS + 3)),
                )
            with patch("continuity_checkpoint.health.shutil.disk_usage", return_value=AMPLE_DISK):
                result = assess_capacity(store)
        self.assertEqual(result["row_scan_limit_per_table"], MAX_RECORDS + 1)
        self.assertEqual(result["tables"]["actions"], {
            "observed_rows": MAX_RECORDS + 1, "exact": False,
        })
        self.assertIn("table_record_threshold_reached:actions", result["reasons"])
        self.assertFalse(result["healthy"])


if __name__ == "__main__":
    unittest.main()
