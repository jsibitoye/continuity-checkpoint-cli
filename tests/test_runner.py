"""Production runner regressions using disposable source trees and stores."""

from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from continuity_checkpoint.db import CheckpointError, Store
from continuity_checkpoint.ledger import save_state
from continuity_checkpoint.project import load_project, select_files
from continuity_checkpoint.runner import RunnerBusy, run_once, runner_lock, runner_status, watch
from continuity_checkpoint.snapshots import SnapshotChanged, verify_snapshot


ROOT = Path(__file__).resolve().parents[1]


def state():
    return {"goal": "Keep synthetic work recoverable", "requirements": [], "decisions": [],
            "next_steps": ["Run project acceptance tests"], "unknowns": []}


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="continuity-runner-test-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.workspace = self.base / "workspace"
        (self.workspace / "src").mkdir(parents=True)
        (self.workspace / "src/main.py").write_text("print('synthetic')\n")
        self.store_path = self.base / "store.sqlite3"
        with Store.initialize(self.store_path, "runner-test") as store:
            save_state(store, state(), expected_revision=0)
        self.config_path = self.base / "project.json"
        self.data = {"format_version": 1, "project": "runner-test", "workspace": "workspace",
                     "store": "store.sqlite3", "include": ["src"], "exclude": ["*.log"],
                     "quiet_seconds": 0, "interval_seconds": 60}
        self.config = self.write_config()

    def write_config(self, **updates):
        value = dict(self.data)
        value.update(updates)
        self.config_path.write_text(json.dumps(value))
        return load_project(self.config_path)

    def snapshot_count(self):
        with Store(self.store_path) as store:
            return store.conn.execute("SELECT count(*) FROM snapshots").fetchone()[0]

    def test_config_locations_do_not_depend_on_callers_cwd(self):
        before = Path.cwd()
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        try:
            os.chdir(elsewhere)
            configured = load_project(self.config_path)
            result = run_once(configured)
        finally:
            os.chdir(before)
        self.assertEqual(configured.workspace, self.workspace)
        self.assertEqual(result["status"], "created")

    def test_config_rejects_unknown_keys_invalid_paths_and_duplicate_keys(self):
        for updates in ({"unexpected": True}, {"include": ["../escape"]},
                        {"include": []}, {"exclude": ["../*"]}, {"interval_seconds": True},
                        {"quiet_seconds": float("inf")}, {"store": "workspace/store.db"}):
            with self.subTest(updates=updates), self.assertRaises(CheckpointError):
                self.write_config(**updates)
        self.config_path.write_text('{"project":"a","project":"b"}')
        with self.assertRaises(CheckpointError):
            load_project(self.config_path)

    def test_sensitive_generated_and_custom_exclusions_are_reported(self):
        (self.workspace / "src/.env.production").write_text("SYNTHETIC_SECRET=not-real")
        (self.workspace / "src/client.key").write_text("synthetic-key")
        (self.workspace / "src/skip.log").write_text("synthetic log")
        (self.workspace / "src/node_modules").mkdir()
        (self.workspace / "src/node_modules/generated.js").write_text("generated")
        (self.workspace / "src/empty").mkdir()
        result = run_once(self.config)
        self.assertEqual(result["selection"]["excluded_count"], 4)
        self.assertEqual(result["selection"]["included_files"], 1)
        self.assertFalse(result["remote_backup_verified"])
        with Store(self.store_path) as store:
            manifest = verify_snapshot(store)["manifest"]
        self.assertEqual([f["path"] for f in manifest["files"]], ["src/main.py"])
        self.assertNotIn("src/empty", manifest["directories"])

    def test_empty_selection_symlinks_and_special_files_fail_closed(self):
        with self.assertRaises(CheckpointError):
            run_once(self.write_config(exclude=["src"]))
        self.config = self.write_config()
        link = self.workspace / "src/link"
        link.symlink_to(self.base / "outside")
        with self.assertRaises(CheckpointError):
            run_once(self.config)
        link.unlink()
        os.mkfifo(self.workspace / "src/pipe")
        with self.assertRaises(CheckpointError):
            run_once(self.config)
        self.assertEqual(self.snapshot_count(), 0)
        self.assertEqual(runner_status(self.config)["record"]["result"]["status"], "error")

    def test_unchanged_bytes_do_not_grow_snapshots_but_source_and_state_changes_do(self):
        first = run_once(self.config)
        second = run_once(self.config)
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(first["snapshot_id"], second["snapshot_id"])
        self.assertEqual(self.snapshot_count(), 1)
        source = self.workspace / "src/main.py"
        source.write_text(source.read_text())  # Metadata change alone does not change contents.
        self.assertEqual(run_once(self.config)["status"], "unchanged")
        source.write_text("print('a real new synthetic version')\n")
        self.assertEqual(run_once(self.config)["status"], "created")
        changed = state()
        changed["next_steps"] = ["Verify the new requirement"]
        with Store(self.store_path) as store:
            save_state(store, changed, expected_revision=1)
        self.assertEqual(run_once(self.config)["state_revision"], 2)
        self.assertEqual(self.snapshot_count(), 3)

    def test_competing_runner_does_not_replace_the_active_receipt(self):
        first = run_once(self.config)
        with runner_lock(self.config):
            self.assertTrue(runner_status(self.config)["runner_active"])
            with self.assertRaises(RunnerBusy):
                run_once(self.config)
        self.assertEqual(runner_status(self.config)["record"]["result"]["snapshot_id"], first["snapshot_id"])
        self.assertEqual(self.snapshot_count(), 1)

    def test_pristine_status_does_not_create_runner_sidecars(self):
        before = set(self.base.iterdir())
        observed = runner_status(self.config)
        self.assertIsNone(observed["record"])
        self.assertFalse(observed["runner_active"])
        self.assertFalse(observed["interrupted"])
        self.assertEqual(set(self.base.iterdir()), before)

    def test_idle_status_cannot_miss_failure_between_receipt_and_lock_observations(self):
        from continuity_checkpoint.runner import _read_status
        first = run_once(self.config)
        path = Path(str(self.store_path) + ".runner.status.json")
        original = path.read_bytes()
        attempted, blocked = False, False

        def read_then_attempt_failure(path):
            nonlocal attempted, blocked
            sampled = _read_status(path)
            if not attempted:
                attempted = True
                with patch("continuity_checkpoint.runner.select_files", side_effect=CheckpointError("injected competing capture failure")):
                    try:
                        run_once(self.config)
                    except RunnerBusy:
                        blocked = True
                    except CheckpointError:
                        pass  # Before the fix, this failure overwrote the sampled success.
            return sampled

        with patch("continuity_checkpoint.runner._read_status", side_effect=read_then_attempt_failure):
            observed = runner_status(self.config)
        self.assertTrue(attempted)
        self.assertTrue(blocked)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(observed["record"], json.loads(path.read_text()))
        self.assertEqual(observed["record"]["last_verified"]["snapshot_id"], first["snapshot_id"])
        self.assertFalse(observed["runner_active"])
        self.assertFalse(observed["interrupted"])

    def test_completion_during_active_status_read_is_not_interruption(self):
        from continuity_checkpoint.runner import _atomic_json, _read_status
        run_once(self.config)
        path = Path(str(self.store_path) + ".runner.status.json")
        completed = _read_status(path)
        with ExitStack() as writer:
            writer.enter_context(runner_lock(self.config))
            _atomic_json(path, {**completed, "phase": "capturing", "result": None})

            def finish_after_read(path):
                sampled = _read_status(path)
                _atomic_json(path, completed)
                writer.close()
                return sampled

            with patch("continuity_checkpoint.runner._read_status", side_effect=finish_after_read):
                observed = runner_status(self.config)
        self.assertFalse(observed["interrupted"])
        self.assertTrue(observed["runner_active"])
        self.assertEqual(observed["record"]["phase"], "capturing")
        current = runner_status(self.config)
        self.assertFalse(current["runner_active"])
        self.assertFalse(current["interrupted"])
        self.assertEqual(current["record"]["phase"], "stopped")

    def test_first_writer_starting_after_absent_lock_probe_is_observed_active(self):
        from continuity_checkpoint.runner import _atomic_json, _read_status, _status
        with Store(self.store_path) as store:
            instance = {"id": "a" * 32, "store_id": store.store_id}
        started = False
        with ExitStack() as writer:
            def start_before_read(path):
                nonlocal started
                if not started:
                    started = True
                    writer.enter_context(runner_lock(self.config))
                    _atomic_json(path, _status(self.config, instance, "capturing"))
                return _read_status(path)

            with patch("continuity_checkpoint.runner._read_status", side_effect=start_before_read):
                observed = runner_status(self.config)
            self.assertTrue(started)
            self.assertTrue(observed["runner_active"])
            self.assertFalse(observed["interrupted"])
            self.assertEqual(observed["record"]["phase"], "capturing")

    def test_changing_source_is_deferred_without_claiming_current_coverage(self):
        original_select = select_files
        calls = 0

        def mutate_after_first(config):
            nonlocal calls
            selected = original_select(config)
            calls += 1
            if calls == 1:
                (self.workspace / "src/main.py").write_text("changed during quiet window\n")
            return selected

        with patch("continuity_checkpoint.runner.select_files", side_effect=mutate_after_first):
            result = run_once(self.config)
        self.assertEqual(result["status"], "deferred")
        self.assertFalse(result["ok"])
        self.assertTrue(result["retryable"])
        self.assertEqual(self.snapshot_count(), 0)
        self.assertIsNone(runner_status(self.config)["record"]["last_verified"])

    def test_capture_race_is_retryable_and_preserves_previous_verified_receipt(self):
        good = run_once(self.config)
        with patch("continuity_checkpoint.runner.create_snapshot", side_effect=SnapshotChanged("concurrent writer")):
            result = run_once(self.config)
        self.assertEqual(result["status"], "deferred")
        self.assertEqual(runner_status(self.config)["record"]["last_verified"]["snapshot_id"], good["snapshot_id"])

    def test_store_identity_change_invalidates_old_status(self):
        prior = run_once(self.config)
        self.store_path.unlink()
        with Store.initialize(self.store_path, "runner-test") as store:
            save_state(store, state(), expected_revision=0)
        observed = runner_status(self.config)
        self.assertFalse(observed["store_matches"])
        self.assertNotEqual(observed["store_id"], prior["store_id"])
        current = run_once(self.config)
        self.assertTrue(runner_status(self.config)["store_matches"])
        self.assertNotEqual(current["store_id"], prior["store_id"])

    def test_wrong_project_records_failure_and_receipt_failure_never_reports_success(self):
        wrong = self.write_config(project="another-project")
        with self.assertRaises(CheckpointError):
            run_once(wrong)
        self.assertEqual(self.snapshot_count(), 0)
        self.config = self.write_config()
        with patch("continuity_checkpoint.runner._append_event", side_effect=OSError("synthetic receipt write failure")):
            with self.assertRaisesRegex(CheckpointError, "receipt could not be saved"):
                run_once(self.config)
        # The data transaction may have succeeded before receipt storage failed.
        self.assertEqual(self.snapshot_count(), 1)
        self.assertFalse(runner_status(self.config)["runner_active"])
        self.assertTrue(runner_status(self.config)["interrupted"])

    def _start_watcher(self):
        program = ("import json,sys; from continuity_checkpoint.project import load_project; "
                   "from continuity_checkpoint.runner import watch; "
                   "print(json.dumps(watch(load_project(sys.argv[1]))),flush=True)")
        proc = subprocess.Popen([sys.executable, "-c", program, str(self.config_path)],
                                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait()) if proc.poll() is None else None)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            value = runner_status(self.config)
            if value["record"] and value["record"]["phase"] == "waiting":
                return proc
            if proc.poll() is not None:
                self.fail(proc.communicate()[1])
            time.sleep(0.02)
        self.fail("Watcher did not complete its first cycle")

    def test_signal_stops_waiting_watcher_and_persists_stopped_status(self):
        proc = self._start_watcher()
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0, err)
        summary = json.loads(out)
        self.assertTrue(summary["stop_requested"])
        self.assertEqual(summary["created"], 1)
        status = runner_status(self.config)
        self.assertFalse(status["runner_active"])
        self.assertFalse(status["interrupted"])
        self.assertEqual(status["record"]["phase"], "stopped")

    def test_killed_watcher_is_reported_interrupted_and_lock_can_be_reacquired(self):
        proc = self._start_watcher()
        proc.kill()
        proc.communicate(timeout=5)
        status = runner_status(self.config)
        self.assertFalse(status["runner_active"])
        self.assertTrue(status["interrupted"])
        self.assertIsNotNone(status["record"]["last_verified"])
        self.assertEqual(run_once(self.config)["status"], "unchanged")

    def test_bounded_watch_and_pre_requested_stop_do_not_claim_a_checkpoint(self):
        summary = watch(self.config, max_cycles=1)
        self.assertEqual(summary["cycles"], 1)
        self.assertEqual(summary["created"], 1)
        event = threading.Event()
        event.set()
        stopped = watch(self.config, stop_event=event)
        self.assertEqual(stopped["cycles"], 0)
        self.assertIsNone(stopped["last_result"])


if __name__ == "__main__":
    unittest.main()
