"""Meaningful host-probe acceptance and failure observations; no real service changes."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from continuity_checkpoint import __version__
from continuity_checkpoint.db import CheckpointError, Store
from continuity_checkpoint.ledger import save_state


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/qualify_host.py"
SPEC = importlib.util.spec_from_file_location("qualify_host_test_target", SCRIPT)
host = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(host)


def state():
    return {"goal": "Real configuration inspection fixture.", "requirements": [],
            "decisions": [], "next_steps": [], "unknowns": []}


class HostQualificationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.probes = self.base / "probes"
        self.probes.mkdir()

    def tearDown(self):
        self.temporary.cleanup()

    def checks(self, report):
        return {item["name"]: item for item in report["checks"]}

    def test_actual_local_mechanisms_recover_and_clean_only_the_fixture(self):
        sentinel = self.probes / "operator-file.txt"
        sentinel.write_text("Must remain unchanged")
        before = sentinel.read_bytes()
        result = host.qualify_host(self.probes, source_checkout=True,
                                   expected_version=__version__, with_encryption=True)
        checks = self.checks(result)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["production_readiness"], "not_determined")
        self.assertEqual(checks["runtime_identity"]["detail"]["requested_mode"], "source_checkout")
        self.assertFalse(checks["runtime_identity"]["detail"]["distribution_verified"])
        self.assertEqual(checks["filesystem_flush_and_process_lock"]["status"], "pass")
        for kind in ("plaintext", "encrypted"):
            observation = checks[kind + "_complete_recovery_and_publication"]["detail"]
            self.assertTrue(observation["original_fixture_removed"])
            self.assertTrue(observation["existing_target_refused"])
            self.assertEqual(len(observation["files"]), 3)
        self.assertEqual(checks["deployment_configuration"]["status"], "not_applicable")
        self.assertEqual(checks["user_supervisor_observation"]["status"], "not_applicable")
        self.assertEqual(list(self.probes.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_bytes(), before)

    def test_inspects_real_configuration_without_modifying_source_or_store(self):
        workspace = self.base / "application"
        workspace.mkdir()
        (workspace / "source.txt").write_text("Original approved source")
        store_path = self.base / "application.sqlite3"
        with Store.initialize(store_path, "actual-config") as store:
            save_state(store, state(), expected_revision=0)
            identity = store.store_id
        config = self.base / "project.json"
        config.write_text(json.dumps({"format_version": 1, "project": "actual-config",
                                      "workspace": "application", "store": "application.sqlite3",
                                      "include": ["source.txt"]}))
        before_store = store_path.read_bytes()
        before_source = (workspace / "source.txt").read_bytes()
        with patch.object(host, "_fixture"):
            result = host.qualify_host(self.probes, project_config=config, source_checkout=True)
        check = self.checks(result)["deployment_configuration"]
        self.assertTrue(result["passed"], result)
        self.assertEqual(check["detail"]["store_id"], identity)
        self.assertEqual(check["detail"]["selected_files"], 1)
        self.assertEqual(store_path.read_bytes(), before_store)
        self.assertEqual((workspace / "source.txt").read_bytes(), before_source)
        value = json.loads(config.read_text())
        value["project"] = "wrong-project"
        config.write_text(json.dumps(value))
        with patch.object(host, "_fixture"):
            failed = host.qualify_host(self.probes, project_config=config, source_checkout=True)
        self.assertFalse(failed["passed"])
        self.assertEqual(self.checks(failed)["deployment_configuration"]["status"], "fail")
        self.assertEqual(store_path.read_bytes(), before_store)

    def test_expected_version_and_disk_threshold_fail_before_fixture(self):
        with patch.object(host, "_fixture") as fixture:
            result = host.qualify_host(self.probes, source_checkout=True, expected_version="not-this-release")
            self.assertFalse(result["passed"])
            fixture.assert_not_called()
        usage = shutil.disk_usage(self.probes)
        with patch.object(host, "_fixture") as fixture:
            result = host.qualify_host(self.probes, source_checkout=True,
                                       minimum_free_bytes=usage.total + 1)
            self.assertFalse(result["passed"])
            self.assertEqual(self.checks(result)["fixture_filesystem_capacity"]["status"], "fail")
            fixture.assert_not_called()
        self.assertEqual(list(self.probes.iterdir()), [])

    def test_default_mode_rejects_checkout_even_with_matching_distribution_metadata(self):
        # An editable installation or leaked checkout path must not count as a
        # clean installed-wheel qualification merely because versions match.
        distribution = SimpleNamespace(version=__version__,
                                       locate_file=lambda name: SCRIPT.parent.parent / name)
        with patch.object(host.importlib.metadata, "distribution", return_value=distribution), patch.object(host, "_fixture") as fixture:
            result = host.qualify_host(self.probes)
        self.assertFalse(result["passed"])
        fixture.assert_not_called()
        self.assertIn("Source checkout import", self.checks(result)["local_probe_completion"]["detail"]["error"])

    def test_library_errors_are_machine_readable_failures_and_cleanup_runs(self):
        def failure(path, *args, **kwargs):
            (path / "owned-only").write_text("fixture")
            raise CheckpointError("Synthetic unavailable optional dependency")
        with patch.object(host, "_fixture", side_effect=failure):
            result = host.qualify_host(self.probes, source_checkout=True)
        self.assertFalse(result["passed"])
        check = self.checks(result)["local_probe_completion"]
        self.assertEqual(check["detail"]["error_type"], "CheckpointError")
        self.assertEqual(list(self.probes.iterdir()), [])

    def test_readonly_supervisor_observation_distinguishes_inactive_and_active(self):
        inactive = subprocess.CompletedProcess([], 0, "Id=continuity-checkpoint.service\nLoadState=loaded\nActiveState=inactive\nSubState=dead\nUnitFileState=enabled\n", "")
        active = subprocess.CompletedProcess([], 0, "Id=continuity-checkpoint.service\nLoadState=loaded\nActiveState=active\nSubState=running\nUnitFileState=enabled\n", "")
        with patch.object(host.shutil, "which", return_value="/usr/bin/systemctl"), patch.object(host.subprocess, "run", side_effect=[inactive, active]) as runner:
            self.assertEqual(host._supervisor("continuity-checkpoint.service", 2)[0], "fail")
            self.assertEqual(host._supervisor("continuity-checkpoint.service", 2)[0], "pass")
        for call in runner.call_args_list:
            argv = call.args[0]
            self.assertIn("show", argv)
            self.assertFalse(set(argv) & {"enable", "start", "stop", "restart", "daemon-reload"})
            self.assertEqual(call.kwargs["timeout"], 2)
        with patch.object(host.shutil, "which", return_value=None):
            self.assertEqual(host._supervisor("continuity-checkpoint.service", 2)[0], "fail")
            self.assertEqual(host._supervisor(None, 2)[0], "not_applicable")

    def test_rejects_unsafe_inputs_and_never_overwrites_reports(self):
        for unit in ("--system", "../other.service", "*.service", "name.service --all", ""):
            with self.assertRaises(host.QualificationError):
                host.qualify_host(self.probes, unit=unit, source_checkout=True)
        for timeout in (float("nan"), float("inf"), 0, -1, 121, True):
            with self.assertRaises(host.QualificationError):
                host.qualify_host(self.probes, probe_timeout=timeout, source_checkout=True)
        alias = self.base / "alias"
        alias.symlink_to(self.probes, target_is_directory=True)
        with patch.object(host, "_fixture") as fixture:
            result = host.qualify_host(alias, source_checkout=True)
            self.assertFalse(result["passed"])
            fixture.assert_not_called()
        report = self.base / "result.json"
        host.write_report(report, {"observed": "first"})
        original = report.read_bytes()
        with self.assertRaises(FileExistsError):
            host.write_report(report, {"observed": "second"})
        self.assertEqual(report.read_bytes(), original)
        self.assertEqual(report.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.base.glob(".host-report-*")), [])
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), patch.object(host, "qualify_host") as probe:
            code = host.main(["--test-parent", str(self.probes), "--output", str(report)])
        self.assertEqual(code, 2)
        probe.assert_not_called()
        self.assertIn("already exists", json.loads(stderr.getvalue())["error"])


if __name__ == "__main__":
    unittest.main()
