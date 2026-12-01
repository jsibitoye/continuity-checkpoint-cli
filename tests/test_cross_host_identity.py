"""Qualification must bind hosted jobs without assuming unique OS fingerprints."""

import contextlib
import copy
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "cross_host_recovery", Path(__file__).resolve().parents[1] / "scripts/cross_host_recovery.py")
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)


class CrossHostIdentityTests(unittest.TestCase):
    def setUp(self):
        self.commit = "a" * 40
        self.producer = {
            "github_actions": True, "runner_environment": "github-hosted",
            "repository": "fixture/project", "run_id": "123", "run_attempt": "1",
            "job": "verify", "commit": self.commit,
            "hostname": "repeated-image-hostname", "machine_id_sha256": "b" * 64,
            "runner_name": "Repeated runner name",
        }
        self.consumer = copy.deepcopy(self.producer)
        self.consumer["job"] = "cross-host-recovery"

    def test_distinct_hosted_jobs_can_share_fingerprints_and_runner_names(self):
        self.assertTrue(recovery.separate_hosted_jobs(self.producer, self.consumer, self.commit))

    def test_same_job_cannot_qualify_even_with_different_host_names(self):
        self.consumer.update(job="verify", hostname="different-host", runner_name="different-runner")
        self.assertFalse(recovery.separate_hosted_jobs(self.producer, self.consumer, self.commit))

    def test_nonhosted_or_nonworkflow_execution_is_rejected(self):
        for key, value in (("github_actions", False), ("github_actions", "true"),
                           ("runner_environment", "self-hosted"), ("runner_environment", None)):
            for side in ("producer", "consumer"):
                producer, consumer = copy.deepcopy(self.producer), copy.deepcopy(self.consumer)
                (producer if side == "producer" else consumer)[key] = value
                with self.subTest(key=key, value=value, side=side):
                    self.assertFalse(recovery.separate_hosted_jobs(producer, consumer, self.commit))

    def test_mismatched_or_missing_workflow_bindings_are_rejected(self):
        for key in ("repository", "run_id", "run_attempt", "commit"):
            for value in ("different", None, ""):
                consumer = copy.deepcopy(self.consumer)
                consumer[key] = value
                with self.subTest(key=key, value=value):
                    self.assertFalse(recovery.separate_hosted_jobs(self.producer, consumer, self.commit))
        self.assertFalse(recovery.separate_hosted_jobs(self.producer, self.consumer, "c" * 40))
        self.assertFalse(recovery.separate_hosted_jobs(None, self.consumer, self.commit))
        self.assertFalse(recovery.separate_hosted_jobs(self.producer, {}, self.commit))

    def failed_run(self, include_producer):
        with tempfile.TemporaryDirectory(prefix="cross-host-diagnostic-test-") as folder:
            root = Path(folder)
            source, output = root / "input", root / "output"
            source.mkdir()
            output.mkdir()
            if include_producer:
                (source / "fixture.json").write_text(json.dumps({"producer": {"environment": self.producer}}))
            argv = ["cross_host_recovery.py", "recover", "--input", str(source),
                    "--output", str(output), "--key-file", str(root / "unused-synthetic-key"),
                    "--expected-commit", self.commit, "--require-separate-job"]
            with patch.object(recovery.sys, "argv", argv), patch.object(recovery, "identity", return_value=self.consumer), \
                    patch.object(recovery, "recover", side_effect=RuntimeError("Injected identity failure")), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(recovery.main(), 1)
            return json.loads((output / "failure_report.json").read_text())

    def test_failed_recovery_retains_both_environment_observations(self):
        report = self.failed_run(True)
        self.assertFalse(report["passed"])
        self.assertEqual(report["error"], "Injected identity failure")
        self.assertEqual(report["producer_environment"], self.producer)
        self.assertEqual(report["consumer_environment"], self.consumer)

    def test_missing_producer_metadata_is_explicit_without_hiding_failure(self):
        report = self.failed_run(False)
        self.assertIsNone(report["producer_environment"])
        self.assertEqual(report["consumer_environment"], self.consumer)
        self.assertEqual(report["error"], "Injected identity failure")


if __name__ == "__main__":
    unittest.main()
