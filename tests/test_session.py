"""Session failure/recovery tests: disposable files, no real provider calls."""

import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from continuity_checkpoint.backup import generate_backup_key, import_backup, export_backup
from continuity_checkpoint.db import CheckpointError, Store, canonical, digest
from continuity_checkpoint.ledger import begin_action, list_actions, load_state, save_state
from continuity_checkpoint.session import (
    accept_backup, accept_source, prepare_session, prepare_session_backup,
    read_session, recover_session, session_status,
)


def fixture_state():
    return {"goal": "Keep the approved source layout.", "requirements": [
        {"id": "R1", "text": "Preserve source bytes", "status": "active", "superseded_by": None}],
        "decisions": [], "next_steps": ["Resume verified source"], "unknowns": []}


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="continuity-session-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.work = self.base / "work"
        self.work.mkdir()
        self.git("init", "--initial-branch=main", "--template=")
        for name in ("AGENTS.md", "CONTINUE_HERE.md", "CONTINUATION_STATE.json"):
            (self.work / name).write_text("Retain the approved layout.\n")
        self.git("add", "--all")
        self.git("commit", "-m", "Base")
        self.parent = self.git("rev-parse", "HEAD")
        (self.work / "source.txt").write_text("Exact source: café\n")
        (self.work / "binary.dat").write_bytes(b"\xff\x00\x01\x80")
        (self.work / "run.sh").write_text("#!/bin/sh\nexit 0\n")
        (self.work / "run.sh").chmod(0o755)
        self.git("add", "--all")
        self.git("commit", "-m", "Frozen batch")
        self.head = self.git("rev-parse", "HEAD")
        self.tree = self.git("rev-parse", "HEAD^{tree}")
        self.store = Store.initialize(self.base / "state.sqlite3", "session-test")
        self.addCleanup(self.store.close)
        save_state(self.store, fixture_state(), expected_revision=0)
        self.directory = self.base / "session"
        self.target = self.base / "Continuity-batch-001.ccbackup"
        self.key = self.base / "recovery.key"
        generate_backup_key(self.key)

    def git(self, *args):
        result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                                 "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
                                cwd=self.work, capture_output=True, timeout=10,
                                env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        return result.stdout.decode().strip()

    def prepare(self, **kwargs):
        args = dict(workspace=self.work, batch_id="batch-001", repository="fixture/checkpoint",
                    branch="batches/001", expected_base=self.parent, directory=self.directory)
        args.update(kwargs)
        return prepare_session(self.store, **args)

    def source_observation(self, plan, **kwargs):
        result = dict(repository=plan["repository"], branch=plan["branch"], commit="c" * 40,
                      tree=plan["source_tree"], parents=[plan["expected_base"]], message=plan["commit_message"],
                      observed_at="2026-12-01T01:00:00+00:00", transport="authenticated_github_connector")
        result.update(kwargs)
        return result

    def source_done(self):
        plan = self.prepare()["plan"]
        accept_source(self.store, plan, self.source_observation(plan))
        return plan

    def backup(self, plan):
        return prepare_session_backup(self.store, plan, workspace=self.work, target=self.target, key_file=self.key)["backup"]

    def ack(self, plan, observation):
        return accept_backup(self.store, plan, observation, key_file=self.key)

    def backup_observation(self, backup, **kwargs):
        result = dict(transport="authenticated_library_connector", library_file_id="libfile_fixture",
                      file_id="file_fixture", version=0, observed_at="2026-12-01T01:05:00+00:00",
                      backup_sha256=backup["backup_sha256"], backup_bytes=backup["backup_bytes"],
                      retrieved_path=str(self.target))
        result.update(kwargs)
        return result

    def test_prepare_freezes_text_binary_modes_and_intent_without_provider_claim(self):
        prepared = self.prepare()
        plan = read_session(prepared["plan_path"])
        self.assertEqual(plan["source_tree"], self.tree)
        self.assertEqual(plan["local_commit"], self.head)
        payload_path = Path(prepared["payload_path"])
        payload = json.loads(payload_path.read_text())
        self.assertEqual(hashlib.sha256(payload_path.read_bytes()).hexdigest(), plan["payload_sha256"])
        self.assertEqual(len(payload["blobs"]), 1)
        self.assertEqual(payload["blobs"][0]["encoding"], "base64")
        entries = {x["path"]: x for x in payload["tree_elements"]}
        self.assertEqual(entries["source.txt"]["content"], "Exact source: café\n")
        self.assertEqual(entries["run.sh"]["mode"], "100755")
        self.assertEqual(entries["binary.dat"]["sha"], payload["blobs"][0]["sha"])
        status = session_status(self.store, plan)
        self.assertEqual(status["phase"], "source_unconfirmed")
        self.assertIsNone(status["backup_action"])
        self.assertFalse(status["source_confirmed"])
        self.assertEqual(status["source_action"]["disposition"], "reconcile_before_retry")
        self.assertEqual(os.stat(prepared["plan_path"]).st_mode & 0o777, 0o600)

    def test_repeated_prepare_reuses_same_frozen_plan_and_events(self):
        first = self.prepare()
        second = self.prepare()
        self.assertEqual(first, second)
        self.assertEqual(len(list_actions(self.store)), 1)
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 1)

    def test_dirty_or_wrong_parent_refuses_publication_intent(self):
        (self.work / "source.txt").write_text("Uncommitted reconstruction")
        with self.assertRaises(CheckpointError):
            self.prepare()
        self.assertEqual(list_actions(self.store), [])
        (self.work / "source.txt").write_text("Exact source: café\n")
        with self.assertRaises(CheckpointError):
            self.prepare(expected_base="a" * 40)
        self.assertEqual(list_actions(self.store), [])

    def test_prepare_rejects_wrong_destination_and_files_inside_checkout(self):
        for args in ({"directory": self.work / "session"}, {"branch": "main"},
                     {"repository": "fixture/checkpoint/elsewhere"}, {"branch": "batch/../main"}):
            with self.subTest(args=args), self.assertRaises(CheckpointError):
                self.prepare(**args)
        self.assertEqual(list_actions(self.store), [])

    def test_same_batch_cannot_bind_new_source_or_destination(self):
        self.prepare()
        with self.assertRaises(CheckpointError):
            self.prepare(branch="batches/other")
        (self.work / "source.txt").write_text("Different approved batch")
        self.git("add", "--all")
        self.git("commit", "-m", "Different")
        with self.assertRaises(CheckpointError):
            self.prepare(expected_base=self.head)

    def test_plan_tampering_rejected_even_with_recomputed_plan_seal(self):
        prepared = self.prepare()
        plan = copy.deepcopy(prepared["plan"])
        plan["branch"] = "batches/other"
        plan["plan_sha256"] = digest(canonical({k: v for k, v in plan.items() if k != "plan_sha256"}).encode())
        with self.assertRaisesRegex(CheckpointError, "immutable source intent"):
            session_status(self.store, plan)
        plan = copy.deepcopy(prepared["plan"])
        plan["source_tree"] = "b" * 40
        Path(prepared["plan_path"]).write_text(json.dumps(plan))
        with self.assertRaises(CheckpointError):
            read_session(prepared["plan_path"])

    def test_source_readback_requires_exact_destination_parent_tree_and_marker(self):
        plan = self.prepare()["plan"]
        for wrong in ({"repository": "fixture/wrong"}, {"branch": "batches/other"}, {"tree": "b" * 40},
                      {"parents": ["a" * 40]}, {"message": "Unrelated commit"}, {"transport": "local"}):
            with self.subTest(wrong=wrong), self.assertRaises(CheckpointError):
                accept_source(self.store, plan, self.source_observation(plan, **wrong))
        self.assertFalse(session_status(self.store, plan)["source_confirmed"])
        first = accept_source(self.store, plan, self.source_observation(plan))
        second = accept_source(self.store, plan, self.source_observation(plan, observed_at="2026-12-01T02:00:00Z"))
        self.assertEqual(first, second)
        self.assertEqual(first["event_count"], 2)
        with self.assertRaises(CheckpointError):
            accept_source(self.store, plan, self.source_observation(plan, commit="d" * 40))

    def test_complete_backup_records_intent_before_export_and_reuses_exact_bytes(self):
        plan = self.source_done()
        first = self.backup(plan)
        self.assertEqual(self.backup(plan)["backup_sha256"], first["backup_sha256"])
        self.assertEqual(session_status(self.store, plan)["phase"], "backup_uncertain")
        recovered_path = self.base / "inspect.sqlite3"
        import_backup(self.target, recovered_path, key_path=self.key)
        with Store(recovered_path) as recovered:
            status = session_status(recovered, plan)
            self.assertTrue(status["source_confirmed"])
            self.assertFalse(status["backup_confirmed"])
            self.assertEqual(status["backup_action"]["intent"]["artifact_name"], self.target.name)
        first_ack = self.ack(plan, self.backup_observation(first))
        second_ack = self.ack(plan, self.backup_observation(first, observed_at="2026-12-01T02:05:00Z"))
        self.assertEqual(first_ack, second_ack)
        self.assertEqual(session_status(self.store, plan)["phase"], "complete")
        self.assertEqual(sum(a["event_count"] for a in list_actions(self.store)), 4)

    def test_backup_requires_source_confirmation_and_deterministic_external_filename(self):
        plan = self.prepare()["plan"]
        with self.assertRaises(CheckpointError):
            self.backup(plan)
        accept_source(self.store, plan, self.source_observation(plan))
        with self.assertRaises(CheckpointError):
            prepare_session_backup(self.store, plan, workspace=self.work, target=self.base / "wrong.ccbackup", key_file=self.key)
        with self.assertRaises(CheckpointError):
            prepare_session_backup(self.store, plan, workspace=self.work, target=self.work / self.target.name, key_file=self.key)
        self.assertIsNone(session_status(self.store, plan)["backup_action"])

    def test_primary_session_rejects_missing_key_and_plaintext_retrieval(self):
        plan = self.source_done()
        with self.assertRaisesRegex(CheckpointError, "separate backup encryption key"):
            prepare_session_backup(self.store, plan, workspace=self.work, target=self.target)
        encrypted = self.backup(plan)
        with self.assertRaisesRegex(CheckpointError, "separate backup encryption key"):
            accept_backup(self.store, plan, self.backup_observation(encrypted))
        plaintext = self.base / "plaintext.ccbackup"
        receipt = export_backup(self.store, plaintext)
        with self.assertRaisesRegex(CheckpointError, "not encrypted|encrypted complete backup"):
            self.ack(plan, self.backup_observation(receipt, retrieved_path=str(plaintext)))
        self.assertFalse(session_status(self.store, plan)["backup_confirmed"])

    def test_backup_boundary_is_protected_checkout_inside_an_outer_runtime_repository(self):
        subprocess.run(["git", "init", "--initial-branch=runtime", "--template=", str(self.base)],
                       check=True, capture_output=True, timeout=10)
        plan = self.source_done()
        with self.assertRaisesRegex(CheckpointError, "outside the protected workspace"):
            prepare_session_backup(self.store, plan, workspace=self.work,
                                   target=self.work / self.target.name, key_file=self.key)
        self.assertIsNone(session_status(self.store, plan)["backup_action"])
        # An unrelated ancestor repository must not turn the sibling recovery
        # directory into part of the protected nested project.
        backup = self.backup(plan)
        self.assertTrue(backup["verified"])
        self.assertTrue(backup["encrypted"])

    def test_backup_requires_current_exact_checkout_root_without_symlink_substitution(self):
        plan = self.source_done()
        nested = self.work / "subdirectory"
        nested.mkdir()
        alias = self.base / "workspace-alias"
        alias.symlink_to(self.work, target_is_directory=True)
        for workspace in (nested, alias, self.base):
            with self.subTest(workspace=workspace), self.assertRaises(CheckpointError):
                prepare_session_backup(self.store, plan, workspace=workspace,
                                       target=self.target, key_file=self.key)
        self.assertIsNone(session_status(self.store, plan)["backup_action"])

    def test_lost_backup_acknowledgment_recovers_plan_payload_and_reconciles_once(self):
        plan = self.source_done()
        backup = self.backup(plan)
        original_payload = (self.directory / "source-payload.json").read_bytes()
        shutil.rmtree(self.directory)
        shutil.rmtree(self.work)
        recovery_path = self.base / "recovered.sqlite3"
        import_backup(self.target, recovery_path, key_path=self.key)
        with Store(recovery_path) as recovered:
            hydrated = recover_session(recovered, batch_id="batch-001", directory=self.base / "new-session")
            self.assertEqual(hydrated["plan"], plan)
            self.assertEqual(Path(hydrated["payload_path"]).read_bytes(), original_payload)
            self.assertEqual(session_status(recovered, plan)["phase"], "backup_uncertain")
            receipt = accept_backup(recovered, plan, self.backup_observation(backup), key_file=self.key)
            self.assertEqual(receipt["event_count"], 2)
            self.assertEqual(session_status(recovered, plan)["phase"], "complete")

    def test_retrieved_backup_tampering_or_wrong_version_is_not_confirmed(self):
        plan = self.source_done()
        backup = self.backup(plan)
        for wrong in ({"backup_sha256": "0" * 64}, {"backup_bytes": 1}, {"version": True},
                      {"file_id": "wrong"}, {"transport": "local"}):
            with self.subTest(wrong=wrong), self.assertRaises(CheckpointError):
                self.ack(plan, self.backup_observation(backup, **wrong))
        damaged = self.base / "damaged.ccbackup"
        damaged.write_bytes(self.target.read_bytes()[:100])
        with self.assertRaises(CheckpointError):
            self.ack(plan, self.backup_observation(backup, retrieved_path=str(damaged)))
        self.assertFalse(session_status(self.store, plan)["backup_confirmed"])
        self.ack(plan, self.backup_observation(backup))
        with self.assertRaises(CheckpointError):
            self.ack(plan, self.backup_observation(backup, version=1))

    def test_recovery_never_overwrites_changed_payload_or_other_store(self):
        plan = self.prepare()["plan"]
        payload = self.directory / "source-payload.json"
        payload.write_text("preserve this conflicting artifact")
        with self.assertRaises(CheckpointError):
            recover_session(self.store, batch_id="batch-001", directory=self.directory)
        self.assertEqual(payload.read_text(), "preserve this conflicting artifact")
        with Store.initialize(self.base / "other.sqlite3", "session-test") as other:
            save_state(other, fixture_state(), expected_revision=0)
            with self.assertRaises(CheckpointError):
                session_status(other, plan)

    def test_newer_state_survives_acceptance_of_a_prior_frozen_batch(self):
        plan = self.source_done()
        backup = self.backup(plan)
        newer = fixture_state()
        newer["next_steps"] = ["Use this newer instruction after recovery"]
        save_state(self.store, newer, expected_revision=1)
        self.ack(plan, self.backup_observation(backup))
        self.assertEqual(load_state(self.store)["revision"], 2)
        self.assertEqual(load_state(self.store)["state"]["next_steps"], newer["next_steps"])
        status = session_status(self.store, plan)
        self.assertEqual(status["phase"], "complete")
        self.assertEqual(status["latest_state_revision"], 2)
        self.assertEqual(status["backup_state_revision"], 1)
        self.assertTrue(status["newer_state_not_in_saved_backup"])
        self.assertFalse(status["current_state_fully_backed_up"])

    def test_store_coverage_excludes_own_ack_but_reports_newer_unbacked_actions(self):
        plan = self.source_done()
        backup = self.backup(plan)
        self.ack(plan, self.backup_observation(backup))
        status = session_status(self.store, plan)
        self.assertTrue(status["current_state_fully_backed_up"])
        self.assertEqual(status["newer_action_events_not_in_saved_backup"], 0)
        begin_action(self.store, "later-action", {"operation": "preserve later uncertain effect"})
        status = session_status(self.store, plan)
        self.assertEqual(status["phase"], "complete")
        self.assertEqual(status["newer_action_events_not_in_saved_backup"], 1)
        self.assertFalse(status["current_state_fully_backed_up"])

    def test_process_lock_and_source_bounds_reject_concurrent_or_oversized_operations(self):
        lock = Path(str(self.store.path) + ".session.lock")
        fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(CheckpointError, "Another session"):
                self.prepare()
        finally:
            os.close(fd)
        with patch("continuity_checkpoint.session.MAX_SOURCE_BYTES", 1), self.assertRaises(CheckpointError):
            self.prepare()
        self.assertEqual(list_actions(self.store), [])


if __name__ == "__main__":
    unittest.main()
