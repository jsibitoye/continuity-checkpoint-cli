#!/usr/bin/env python3
"""Build offline and verify the installed CLI in an isolated Linux environment.

Run from a source checkout. The output directory must be outside that checkout
and empty. All destructive recovery exercises use this script's temporary data.
"""

from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
from email.parser import BytesParser
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback
import venv
import zipfile


ROOT = Path(__file__).resolve().parents[1]


class GateFailure(RuntimeError):
    pass


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def source_files():
    files = [ROOT / "pyproject.toml", ROOT / "README.md"]
    for name in ("LICENSE", "NOTICE", "CONTRIBUTING.md", "SECURITY.md", "CONTINUATION_STATE.json", "CONTINUE_HERE.md", "AGENTS.md", ".gitignore"):
        path = ROOT / name
        if path.is_file() and not path.is_symlink():
            files.append(path)
    for name in ("continuity_checkpoint", "tests", "examples", "scripts", "docs", "deploy", ".github"):
        folder = ROOT / name
        if folder.exists():
            files.extend(path for path in folder.rglob("*")
                         if path.is_file() and not path.is_symlink()
                         and "__pycache__" not in path.parts and path.suffix != ".pyc")
    return sorted(set(files))


def source_hashes():
    return {str(path.relative_to(ROOT)): sha256(path.read_bytes()) for path in source_files()}


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")


def safe_environment():
    environment = os.environ.copy()
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
        environment.pop(key, None)
    environment["PYTHONNOUSERSITE"] = "1"
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    # pip --isolated ignores user configuration and environment, but system
    # configuration can still apply. /dev/null disables configuration files.
    environment["PIP_CONFIG_FILE"] = os.devnull
    return environment


class ReleaseGate:
    def __init__(self, output, skip_suite):
        self.output = output
        self.skip_suite = skip_suite
        self.started = time.perf_counter()
        self.report = {
            "format_version": 1, "started_utc": utcnow(), "passed": False,
            "scope": "Linux offline wheel build and installed CLI recovery with synthetic data; source suite unless explicitly skipped.",
            "complete_release_gate": not skip_suite,
            "remote_ci_executed": os.environ.get("GITHUB_ACTIONS") == "true", "tests": [], "commands": [],
            "environment": {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
                            "operating_system": platform.system(), "machine": platform.machine()},
            "build_tools": {name: importlib.metadata.version(name) for name in ("pip", "setuptools", "wheel")},
            "source_hashes": source_hashes(),
        }
        if self.report["remote_ci_executed"]:
            self.report["github_actions"] = {key: os.environ.get(key) for key in
                                             ("GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_SHA")}
        self.env = safe_environment()

    def require(self, name, condition, detail=None):
        self.report["tests"].append({"name": name, "passed": bool(condition), **({"detail": detail} if detail is not None else {})})
        if not condition:
            raise GateFailure(name)

    def run(self, command, cwd, expected=0, timeout=120):
        started = time.perf_counter()
        result = subprocess.run([str(item) for item in command], cwd=cwd, env=self.env,
                                capture_output=True, text=True, timeout=timeout)
        self.report["commands"].append({
            "argv": [str(item) for item in command], "cwd": str(cwd),
            "returncode": result.returncode, "expected_returncode": expected,
            "seconds": round(time.perf_counter() - started, 6),
            "stdout": result.stdout, "stderr": result.stderr,
        })
        if result.returncode != expected:
            raise GateFailure(f"Command returned {result.returncode}, expected {expected}: {command!r}\n{result.stderr[-4000:]}")
        return result

    def cli(self, *args, expected=0):
        result = self.run([self.entry, *args], self.outside, expected=expected)
        return json.loads(result.stdout if expected in (0, 3) else result.stderr)

    def workflow(self, base):
        original = base / "original"
        workspace = original / "workspace"
        workspace.mkdir(parents=True)
        (workspace / "source" / "empty").mkdir(parents=True)
        content = {"source/login.txt": "Approved layout: left label → right input.\n".encode(),
                   "source/binary.bin": bytes(range(256)) * 17,
                   "source/run.sh": b"#!/bin/sh\nprintf '%s\\n' synthetic-only\n"}
        for name, data in content.items():
            (workspace / name).write_bytes(data)
            (workspace / name).chmod(0o750 if name.endswith(".sh") else 0o640)
        store = original / "state.sqlite3"
        created = self.cli("--store", store, "init", "--project", "installed-release-fixture")
        self.require("installed_init_creates_v2_store", created["created"] and created["schema_version"] == 2)
        state = {
            "goal": "Recover bytes and decisions after losing the fixture workspace.",
            "requirements": [{"id": "R1", "text": "Keep the original approved login layout.",
                              "status": "active", "superseded_by": None}],
            "decisions": [{"id": "D1", "text": "Record confirmed and uncertain external operations separately."}],
            "next_steps": ["Run project acceptance checks after restoration."],
            "unknowns": ["The external operation in this fixture is synthetic."],
        }
        first_state = original / "state-v1.json"
        write_json(first_state, state)
        saved = self.cli("--store", store, "state", "--file", first_state, "--expected-revision", "0")
        self.require("installed_state_saved", saved["revision"] == 1 and saved["state"] == state)
        first = self.cli("--store", store, "snapshot", "--workspace", workspace, "--include", "source")
        first_verified = self.cli("--store", store, "verify", "--snapshot", first["id"])
        self.require("installed_snapshot_verified", first_verified["verified"] and first_verified["file_count"] == len(content))

        latest = copy.deepcopy(state)
        latest["requirements"][0].update(status="superseded", superseded_by="R2")
        latest["requirements"].append({"id": "R2", "text": "Use the subsequently approved stacked login layout.",
                                       "status": "active", "superseded_by": None})
        latest["next_steps"] = ["Apply the revised layout; the older snapshot intentionally predates it."]
        second_state = original / "state-v2.json"
        write_json(second_state, latest)
        updated = self.cli("--store", store, "state", "--file", second_state, "--expected-revision", "1")
        self.require("installed_requirements_supersession_saved", updated["revision"] == 2 and updated["state"] == latest)
        intent = original / "intent.json"
        write_json(intent, {"operation": "synthetic-confirmed-change", "resource": "fixture-only"})
        begun = self.cli("--store", store, "action-begin", "--key", "confirmed-operation", "--intent", intent)
        receipt = {"external_id": "synthetic-operation-1", "observed_at": utcnow(),
                   "verification": "service_readback", "result": {"status": "completed"}}
        receipt_file = original / "receipt.json"
        write_json(receipt_file, receipt)
        confirmed = self.cli("--store", store, "action-confirm", "--key", "confirmed-operation", "--receipt", receipt_file)
        repeated = self.cli("--store", store, "action-begin", "--key", "confirmed-operation", "--intent", intent)
        self.require("installed_action_receipt_and_repeat_guard", begun["new_attempt_recorded"]
                     and confirmed["receipt"] == receipt and confirmed["event_count"] == 2
                     and repeated["new_attempt_recorded"] is False and repeated["disposition"] == "do_not_repeat")
        write_json(intent, {"operation": "synthetic-unconfirmed-change", "resource": "fixture-only"})
        uncertain = self.cli("--store", store, "action-begin", "--key", "uncertain-operation", "--intent", intent)
        self.require("installed_uncertain_action_requires_reconciliation", uncertain["disposition"] == "reconcile_before_retry")

        backup = base / "complete-store.ccbk"
        exported = self.cli("--store", store, "backup-export", "--target", backup)
        verified = self.cli("backup-verify", "--file", backup)
        self.require("installed_plaintext_complete_backup_verified", exported["verified"] and not exported["encrypted"]
                     and verified["backup_sha256"] == sha256(backup.read_bytes())
                     and verified["database_sha256"] == exported["database_sha256"]
                     and exported["high_water_marks"] == {"state_revision": 2, "snapshot_seq": 1, "action_event_seq": 3})

        key = base / "encryption-key.bin"
        self.cli("backup-keygen", "--target", key)
        rejected_archive = base / "requires-extra.ccbk"
        absent_crypto = self.cli("--store", store, "backup-export", "--target", rejected_archive, "--key-file", key, expected=2)
        self.require("missing_optional_crypto_fails_without_publishing", "optional cryptography" in absent_crypto["error"]
                     and not rejected_archive.exists() and key.stat().st_mode & 0o777 == 0o600)

        # This path was created by this method and contains only synthetic data.
        shutil.rmtree(original)
        self.require("fixture_original_workspace_and_store_removed", not original.exists())
        recovered = base / "recovered.sqlite3"
        imported = self.cli("backup-import", "--file", backup, "--target", recovered)
        self.require("installed_import_preserves_database_bytes", imported["imported"]
                     and sha256(recovered.read_bytes()) == exported["database_sha256"])
        whole = self.cli("--store", recovered, "verify-store")
        self.require("installed_recovered_store_verified", whole["verified"])
        target = base / "restored"
        restored = self.cli("--store", recovered, "restore", "--snapshot", first["id"], "--target", target)
        file_observations = {}
        for name, data in content.items():
            path = target / name
            mode = path.stat().st_mode & 0o777
            file_observations[name] = {"sha256": sha256(path.read_bytes()), "bytes": path.stat().st_size, "mode": oct(mode)}
            self.require("restored_bytes_and_permissions:" + name, path.read_bytes() == data
                         and mode == (0o750 if name.endswith(".sh") else 0o640))
        self.require("installed_restore_keeps_empty_directory", restored["restored"] and (target / "source/empty").is_dir())
        packet = self.cli("--store", recovered, "resume", "--snapshot", first["id"])
        actions = {entry["key"]: entry for entry in packet["actions"]}
        self.require("installed_resume_preserves_both_state_revisions", packet["snapshot_state"]["state"] == state
                     and packet["latest_state"]["state"] == latest and packet["snapshot_is_stale"] is True
                     and packet["workspace_freshness"] == "not_checked")
        self.require("installed_resume_preserves_identity_and_action_evidence", packet["store_id"] == created["store_id"]
                     and actions["confirmed-operation"]["receipt"] == receipt
                     and actions["confirmed-operation"]["disposition"] == "do_not_repeat"
                     and actions["uncertain-operation"]["disposition"] == "reconcile_before_retry")
        self.report["recovery_evidence"] = {
            "store_id": created["store_id"], "snapshot_id": first["id"],
            "backup_sha256": exported["backup_sha256"], "database_sha256": exported["database_sha256"],
            "high_water_marks": exported["high_water_marks"], "restored_files": file_observations,
            "restored_empty_directory": "source/empty", "snapshot_state_revision": 1, "latest_state_revision": 2,
            "source_data": "Disposable synthetic fixture; no external operation executed.",
        }
        self.recovery_packet = packet

    def encrypted_workflow(self, base, wheel):
        """Use the built wheel with the host's already installed crypto extra.

        This second environment deliberately exposes host dependencies. It is
        separately reported and cannot replace the clean base-install gate.
        """
        crypto_version = importlib.metadata.version("cryptography")
        self.require("host_encryption_dependency_matches_supported_major", crypto_version.split(".")[0] == "50", crypto_version)
        enabled = base / "venv-with-host-dependencies"
        venv.EnvBuilder(with_pip=False, system_site_packages=True).create(enabled)
        python = enabled / "bin/python"
        # Install into this fresh temporary venv even if the host already has
        # a distribution with the same version. Do not uninstall host packages.
        self.run([sys.executable, "-m", "pip", "--isolated", "--python", python, "install", "--no-index", "--no-deps",
                  "--ignore-installed", "--disable-pip-version-check", wheel], self.outside)
        probe = self.run([python, "-I", "-c",
            "import continuity_checkpoint as c, cryptography as k, json; "
            "print(json.dumps({'module_file':c.__file__, 'cryptography_file':k.__file__, 'cryptography_version':k.__version__}))"], self.outside)
        identity = json.loads(probe.stdout)
        self.require("encrypted_commands_use_installed_wheel_with_host_crypto", Path(identity["module_file"]).is_relative_to(enabled)
                     and identity["cryptography_version"] == crypto_version, identity)
        self.entry = enabled / "bin/continuity-checkpoint"
        archive, key = base / "encrypted-store.ccbk", base / "encryption-key.bin"
        exported = self.cli("--store", base / "recovered.sqlite3", "backup-export", "--target", archive, "--key-file", key)
        verified = self.cli("backup-verify", "--file", archive, "--key-file", key)
        self.require("installed_encrypted_backup_verified", exported["encrypted"] and verified["encrypted"]
                     and verified["backup_sha256"] == sha256(archive.read_bytes())
                     and verified["database_sha256"] == exported["database_sha256"])
        wrong_key = base / "wrong-key.bin"
        self.cli("backup-keygen", "--target", wrong_key)
        rejected = base / "wrong-key-store.sqlite3"
        self.cli("backup-import", "--file", archive, "--target", rejected, "--key-file", wrong_key, expected=2)
        self.require("installed_wrong_key_fails_without_publishing", not rejected.exists())
        tampered = base / "tampered.ccbk"
        payload = bytearray(archive.read_bytes())
        payload[-17] ^= 1
        tampered.write_bytes(payload)
        rejected_tampering = base / "tampered-store.sqlite3"
        self.cli("backup-import", "--file", tampered, "--target", rejected_tampering, "--key-file", key, expected=2)
        self.require("installed_encrypted_tampering_fails_without_publishing", not rejected_tampering.exists())
        recovered = base / "encrypted-recovered.sqlite3"
        imported = self.cli("backup-import", "--file", archive, "--target", recovered, "--key-file", key)
        self.require("installed_encrypted_import_preserves_database_bytes", imported["imported"]
                     and sha256(recovered.read_bytes()) == exported["database_sha256"])
        snapshot_id = self.report["recovery_evidence"]["snapshot_id"]
        packet = self.cli("--store", recovered, "resume", "--snapshot", snapshot_id)
        self.require("installed_encrypted_recovery_preserves_states_and_actions", all(
            packet[field] == self.recovery_packet[field]
            for field in ("store_id", "snapshot_state", "latest_state", "actions", "snapshot_is_stale")))
        target = base / "encrypted-restored"
        restored = self.cli("--store", recovered, "restore", "--snapshot", snapshot_id, "--target", target)
        self.require("installed_encrypted_restore_preserves_files", restored["restored"]
                     and (target / "source/empty").is_dir()
                     and all(sha256((target / name).read_bytes()) == observation["sha256"]
                             and oct((target / name).stat().st_mode & 0o777) == observation["mode"]
                             for name, observation in self.report["recovery_evidence"]["restored_files"].items()))
        self.report["encryption_evidence"] = {
            "environment": "Separate venv with system_site_packages=True; wheel installed there, crypto inherited from host.",
            "cryptography_version": crypto_version, "backup_sha256": exported["backup_sha256"],
            "database_sha256": exported["database_sha256"], "wrong_key_rejected": True,
            "tampering_rejected": True, "state_action_and_file_recovery_verified": True,
        }

    def operations_workflow(self, base, stage, version):
        """Exercise monitoring and the host probe through the installed wheel."""
        project = base / "operating-project.json"
        write_json(project, {"format_version": 1, "project": "installed-release-fixture",
                             "workspace": str(base / "encrypted-restored"),
                             "store": str(base / "recovered.sqlite3"), "include": ["source"],
                             "interval_seconds": 1, "quiet_seconds": 0})
        captured = self.cli("capture", "--config", project)
        healthy = self.cli("health", "--config", project, "--max-age", "60")
        self.require("installed_capture_and_capacity_health", captured["ok"] and healthy["healthy"]
                     and healthy["capacity"]["observed"]
                     and healthy["capacity"]["store_id"] == captured["store_id"])
        pressure = self.cli("health", "--config", project, "--max-database-bytes", "1", expected=3)
        self.require("installed_capacity_threshold_returns_unhealthy", not pressure["healthy"]
                     and "database_size_threshold_reached" in pressure["reasons"])
        self.cli("health", "--config", project, "--max-table-records", "100001", expected=2)
        directory = base / "operating-backups"
        directory.mkdir()
        backup_config = base / "operating-backup.json"
        write_json(backup_config, {"format_version": 1, "project": "installed-release-fixture",
                                  "store": str(base / "recovered.sqlite3"),
                                  "backup_directory": str(directory),
                                  "key_file": str(base / "encryption-key.bin"),
                                  "timeout_seconds": 30, "maximum_age_seconds": 60})
        absent = self.cli("backup-health", "--config", backup_config, expected=3)
        self.require("installed_backup_health_requires_verified_artifact", "no_verified_backup" in absent["reasons"])
        first = self.cli("backup-cycle", "--config", backup_config)
        second = self.cli("backup-cycle", "--config", backup_config)
        status = self.cli("backup-status", "--config", backup_config)
        backup_health = self.cli("backup-health", "--config", backup_config)
        first_path, second_path = Path(first["backup_path"]), Path(second["backup_path"])
        self.require("installed_backup_cycle_preserves_distinct_verified_artifacts", first["ok"] and second["ok"]
                     and first_path != second_path and first_path.exists() and second_path.exists()
                     and sha256(first_path.read_bytes()) == first["verified_backup"]["backup_sha256"]
                     and sha256(second_path.read_bytes()) == second["verified_backup"]["backup_sha256"])
        self.require("installed_backup_receipt_and_health_agree", backup_health["healthy"]
                     and status["record"]["phase"] == "complete"
                     and status["record"]["last_verified"]["operation_id"] == second["operation_id"]
                     and second["verified_backup"]["encrypted"]
                     and backup_health["remote_durability"] == "not_established")
        # Tamper only the disposable second artifact. Health must not silently
        # fall back to the older successful copy when its recorded copy is bad.
        second_path.write_bytes(b"corrupt release-gate fixture")
        corrupt = self.cli("backup-health", "--config", backup_config, expected=3)
        self.require("installed_backup_health_detects_recorded_artifact_corruption",
                     "backup_verification_failed" in corrupt["reasons"])
        self.report["operations_evidence"] = {
            "capture": captured, "health": healthy, "capacity_warning": pressure,
            "first_backup": first, "second_backup": second, "backup_status": status,
            "backup_health_before_corruption": backup_health,
            "backup_health_after_corruption": corrupt,
        }
        probe_parent = base / "host-probe"
        probe_parent.mkdir()
        report_path = self.output / "host_qualification.json"
        python = base / "venv-with-host-dependencies/bin/python"
        result = self.run([python, "-I", stage / "scripts/qualify_host.py",
                           "--test-parent", probe_parent, "--project-config", project,
                           "--expected-version", version, "--with-encryption", "--output", report_path],
                          self.outside)
        host = json.loads(result.stdout)
        identity = next(check for check in host["checks"] if check["name"] == "runtime_identity")
        self.require("installed_host_probe_qualifies_mechanisms_and_runtime_identity", host["passed"]
                     and identity["detail"]["distribution_verified"]
                     and identity["detail"]["package_version"] == version)
        self.require("host_probe_keeps_actual_production_deployment_unqualified",
                     host["production_readiness"] == "not_determined" and not list(probe_parent.iterdir()))
        self.report["host_qualification_report"] = "host_qualification.json"

    def handoff_workflow(self, base):
        """Exercise the installed command against an isolated Git fixture."""
        workspace = base / "handoff-workspace"
        workspace.mkdir()
        git = ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
               "-c", "user.name=Continuity Fixture", "-c", "user.email=fixture@example.invalid"]
        self.run([*git, "init", "--initial-branch=main", "--template="], workspace)
        (workspace / "AGENTS.md").write_text("Read the saved continuation before editing.\n")
        (workspace / "CONTINUE_HERE.md").write_text("Preserve the approved login layout.\n")
        write_json(workspace / "CONTINUATION_STATE.json", {
            "goal": "Preserve the approved login layout", "requirements": [], "decisions": [],
            "next_steps": ["Run application acceptance checks"], "unknowns": []})
        (workspace / "login.py").write_text("layout = 'approved'\n")
        self.run([*git, "add", "--", "AGENTS.md", "CONTINUE_HERE.md", "CONTINUATION_STATE.json", "login.py"], workspace)
        self.run([*git, "commit", "-m", "Synthetic handoff fixture"], workspace)
        commit = self.run([*git, "rev-parse", "HEAD"], workspace).stdout.strip()
        tree = self.run([*git, "rev-parse", "HEAD^{tree}"], workspace).stdout.strip()
        arguments = ("handoff-check", "--workspace", workspace,
                     "--expected-commit", commit, "--expected-tree", tree)
        checked = self.cli(*arguments)
        self.require("installed_handoff_matches_exact_git_identity_without_remote_claim",
                     checked["passed"] and checked["local_worktree_matches_supplied_git_identity"]
                     and checked["remote_verification_performed"] is False)
        self.run([*git, "update-index", "--skip-worktree", "login.py"], workspace)
        (workspace / "login.py").write_text("layout = 'unpublished change'\n")
        changed = self.cli(*arguments, expected=3)
        self.require("installed_handoff_rejects_unpublished_bytes_hidden_by_index_flags",
                     not changed["passed"] and not changed["local_worktree_matches_supplied_git_identity"]
                     and changed["remote_verification_performed"] is False)

        # A real installed CLI must freeze and recover a plan without relying on
        # the original session directory or falsely confirming a remote effect.
        self.run([*git, "update-index", "--no-skip-worktree", "login.py"], workspace)
        self.run([*git, "add", "--", "login.py"], workspace)
        self.run([*git, "commit", "-m", "Synthetic session batch"], workspace)
        store = base / "session.sqlite3"
        self.cli("--store", store, "init", "--project", "installed-session-fixture")
        self.cli("--store", store, "state", "--file", workspace / "CONTINUATION_STATE.json", "--expected-revision", "0")
        prepared = self.cli("--store", store, "session-prepare", "--workspace", workspace,
                            "--batch-id", "installed-fixture", "--repository", "fixture/repository",
                            "--branch", "batch/installed-fixture", "--expected-base", commit,
                            "--directory", base / "session-prepared")
        status = self.cli("--store", store, "session-status", "--plan", prepared["plan_path"])
        self.require("installed_session_preparation_does_not_claim_remote_success",
                     prepared["prepared"] and not status["source_confirmed"] and not status["backup_confirmed"]
                     and status["phase"] == "source_unconfirmed")
        shutil.rmtree(base / "session-prepared")
        recovered = self.cli("--store", store, "session-recover", "--batch-id", "installed-fixture",
                             "--directory", base / "session-recovered")
        self.require("installed_session_plan_recovers_from_snapshot_and_ledger",
                     recovered["plan"] == prepared["plan"]
                     and sha256(Path(recovered["payload_path"]).read_bytes()) == prepared["plan"]["payload_sha256"])

    def execute(self):
        self.require("linux_runtime", platform.system() == "Linux")
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.report["version"] = project["version"]
        with tempfile.TemporaryDirectory(prefix="continuity-installed-release-") as name:
            base = Path(name)
            stage = base / "source"
            stage.mkdir()
            for relative in self.report["source_hashes"]:
                destination = stage / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / relative, destination)
            self.require("staged_sources_match_recorded_hashes", all(
                sha256((stage / relative).read_bytes()) == digest
                for relative, digest in self.report["source_hashes"].items()))
            if not self.skip_suite:
                self.run([sys.executable, stage / "tests/run_suite.py", "--output", self.output / "test_results.json"],
                         stage, timeout=240)
                suite = json.loads((self.output / "test_results.json").read_text())
                self.require("source_contract_and_fault_suite", suite["passed"] and suite["tests_run"] > 0 and suite["skipped"] == 0,
                             {key: suite[key] for key in ("tests_run", "failures", "errors", "skipped")})
                node = shutil.which("node")
                self.require("bridge_test_runtime_available", node is not None)
                node_version = self.run([node, "--version"], stage).stdout.strip()
                bridge = self.run([node, "--test", "--test-reporter=tap", stage / "tests/test_session_bridge.cjs"], stage)
                counts = {name: int(value) for name, value in re.findall(
                    r"^# (tests|pass|fail|cancelled|skipped|todo) (\d+)\s*$", bridge.stdout, re.MULTILINE)}
                self.require("authenticated_bridge_contract_and_interruption_suite",
                             counts.get("tests", 0) > 0 and counts.get("pass") == counts.get("tests")
                             and all(counts.get(name) == 0 for name in ("fail", "cancelled", "skipped", "todo")),
                             {"node": node_version, **counts})
            else:
                self.report["source_suite"] = "Skipped by explicit --skip-suite; this is an installed-package smoke run."
            self.run([sys.executable, "-m", "pip", "--isolated", "wheel", "--no-index", "--no-deps",
                      "--no-build-isolation", "--disable-pip-version-check", "--wheel-dir", self.output, stage], stage)
            wheels = list(self.output.glob("*.whl"))
            self.require("exactly_one_wheel_built", len(wheels) == 1)
            wheel = wheels[0]
            with zipfile.ZipFile(wheel) as archive:
                names = archive.namelist()
                metadata_names = [name for name in names if name.endswith(".dist-info/METADATA")]
                self.require("wheel_metadata_present", len(metadata_names) == 1)
                metadata = BytesParser().parsebytes(archive.read(metadata_names[0]))
                requirements = metadata.get_all("Requires-Dist", [])
                self.require("wheel_has_no_mandatory_runtime_dependencies", not any("extra ==" not in req for req in requirements), requirements)
                self.require("wheel_metadata_version_matches_project", metadata["Version"] == project["version"])
                package_paths = {name for name in self.report["source_hashes"] if name.startswith("continuity_checkpoint/") and name.endswith(".py")}
                self.require("all_package_source_bytes_match_wheel", package_paths.issubset(names) and all(
                    sha256(archive.read(path)) == self.report["source_hashes"][path] for path in package_paths))
                self.require("wheel_excludes_test_and_evidence_files", all(
                    name.startswith("continuity_checkpoint/") or name.startswith("continuity_checkpoint-" + project["version"] + ".dist-info/")
                    for name in names))
            self.report["wheel"] = {"filename": wheel.name, "sha256": sha256(wheel.read_bytes()), "bytes": wheel.stat().st_size}
            isolated = base / "venv"
            venv.EnvBuilder(with_pip=False, system_site_packages=False).create(isolated)
            python = isolated / "bin/python"
            self.outside = base / "outside-source"
            self.outside.mkdir()
            self.run([sys.executable, "-m", "pip", "--isolated", "--python", python, "install", "--no-index", "--no-deps",
                      "--disable-pip-version-check", wheel], self.outside)
            probe = self.run([python, "-I", "-c",
                "import importlib.metadata as m, importlib.util as u, json, sys, continuity_checkpoint as c; "
                "print(json.dumps({'module_file':c.__file__,'version':m.version('continuity-checkpoint'),"
                "'prefix':sys.prefix,'base_prefix':sys.base_prefix,'cryptography_present':u.find_spec('cryptography') is not None,"
                "'distributions': sorted(d.metadata['Name'] for d in m.distributions())}))"], self.outside)
            identity = json.loads(probe.stdout)
            self.require("clean_venv_loads_only_installed_distribution", Path(identity["module_file"]).is_relative_to(isolated)
                         and identity["prefix"] != identity["base_prefix"] and identity["version"] == project["version"]
                         and identity["distributions"] == ["continuity-checkpoint"] and not identity["cryptography_present"], identity)
            self.entry = isolated / "bin/continuity-checkpoint"
            reported = self.run([self.entry, "--version"], self.outside).stdout.strip()
            self.require("installed_console_entry_version", reported == project["version"])
            self.workflow(base)
            self.handoff_workflow(base)
            self.encrypted_workflow(base, wheel)
            self.operations_workflow(base, stage, project["version"])
        after = source_hashes()
        changed = sorted(path for path in set(after) | set(self.report["source_hashes"])
                         if after.get(path) != self.report["source_hashes"].get(path))
        self.require("source_inputs_unchanged_during_verification", not changed, changed)
        self.report["passed"] = True

    def finish(self):
        self.report["finished_utc"] = utcnow()
        self.report["seconds"] = round(time.perf_counter() - self.started, 6)
        commands = self.report.pop("commands")
        write_json(self.output / "command_results.json", commands)
        self.report["command_log"] = "command_results.json"
        write_json(self.output / "release_results.json", self.report)
        summary = {"passed": self.report["passed"], "version": self.report.get("version"),
                   "release_checks": len(self.report["tests"]), "wheel": self.report.get("wheel"),
                   "source_identity": self.report.get("github_actions"),
                   "source_suite": next((check.get("detail") for check in self.report["tests"]
                                         if check["name"] == "source_contract_and_fault_suite"), None),
                   "bridge": next((check.get("detail") for check in self.report["tests"]
                                   if check["name"] == "authenticated_bridge_contract_and_interruption_suite"), None),
                   "failed_checks": [check["name"] for check in self.report["tests"] if not check["passed"]]}
        if "error" in self.report:
            summary["error"] = {"type": self.report["error"]["type"],
                                "message": self.report["error"]["message"][:1000]}
        print("PUBLIC_RELEASE_GATE " + json.dumps(summary, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True, help="Empty directory outside the source checkout")
    parser.add_argument("--skip-suite", action="store_true", help="Installed-package smoke check only; not the complete release gate")
    args = parser.parse_args()
    output = args.output_dir.resolve()
    if output == ROOT or output.is_relative_to(ROOT):
        parser.error("The output directory must be outside the source checkout")
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        parser.error("The output directory must be empty; choose a new directory for each attempt")
    gate = ReleaseGate(output, args.skip_suite)
    try:
        gate.execute()
    except Exception as exc:
        gate.report["error"] = {"type": type(exc).__name__, "message": str(exc)}
        (output / "failure_traceback.txt").write_text(traceback.format_exc(), encoding="utf-8")
    finally:
        gate.finish()
    return 0 if gate.report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
