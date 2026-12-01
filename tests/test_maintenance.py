"""Guarded destructive maintenance tests on disposable stores only."""

import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from continuity_checkpoint.backup import generate_backup_key, import_backup, verify_backup
from continuity_checkpoint.db import CheckpointError, Store
from continuity_checkpoint.ledger import begin_action, list_actions, load_state, save_state
from continuity_checkpoint.maintenance import migrate_store, prune_snapshots, verify_store
from continuity_checkpoint.snapshots import create_snapshot, verify_snapshot
from continuity_checkpoint.session import accept_backup, accept_source, prepare_session, prepare_session_backup, recover_session
from tests.test_backup import state
from tests.test_production_review import make_v1_store


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="continuity-maintenance-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.source = self.workspace / "source.txt"
        self.path = self.base / "store.sqlite3"
        self.store = Store.initialize(self.path, "maintenance-test")
        self.addCleanup(self.store.close)
        save_state(self.store, state(), expected_revision=0)
        self.manifests = []
        for version in range(4):
            self.source.write_text(f"synthetic source version {version}")
            self.manifests.append(create_snapshot(self.store, self.workspace, ["source.txt"]))
        save_state(self.store, state(2), expected_revision=1)
        begin_action(self.store, "preserve-action", {"operation": "synthetic-pending"})

    def test_retention_plan_is_read_only_and_apply_requires_new_backup(self):
        before = verify_store(self.store)
        plan = prune_snapshots(self.store, 2)
        self.assertFalse(plan["applied"])
        self.assertEqual(plan["retained_snapshot_ids"], [m["id"] for m in reversed(self.manifests[-2:])])
        self.assertEqual(len(plan["remove_snapshot_ids"]), 2)
        self.assertEqual(verify_store(self.store)["logical_sha256"], before["logical_sha256"])
        with self.assertRaises(CheckpointError):
            prune_snapshots(self.store, 2, apply=True)
        protected = self.base / "old-backup.ccbk"
        protected.write_bytes(b"existing")
        with self.assertRaises(CheckpointError):
            prune_snapshots(self.store, 2, apply=True, backup_path=protected)
        self.assertEqual(protected.read_bytes(), b"existing")
        self.assertEqual(verify_store(self.store)["logical_sha256"], before["logical_sha256"])

    def test_retention_keeps_latest_source_and_all_state_and_action_history(self):
        before_state = load_state(self.store)
        before_actions = list_actions(self.store)
        backup = self.base / "before-prune.ccbk"
        result = prune_snapshots(self.store, 2, apply=True, backup_path=backup)
        self.assertTrue(result["applied"])
        self.assertEqual(result["removed_snapshots"], 2)
        self.assertEqual(result["removed_blobs"], 2)
        self.assertEqual(verify_snapshot(self.store)["manifest"]["id"], self.manifests[-1]["id"])
        self.assertEqual(load_state(self.store), before_state)
        self.assertEqual(load_state(self.store, 1)["state"], state())
        self.assertEqual(list_actions(self.store), before_actions)
        remaining = {row[0] for row in self.store.conn.execute("SELECT sha256 FROM blobs")}
        referenced = {f["sha256"] for m in self.manifests[-2:] for f in m["files"]}
        self.assertEqual(remaining, referenced)
        saved = verify_backup(backup)
        self.assertEqual(saved["manifest"]["store"]["counts"]["snapshots"], 4)
        restored_path = self.base / "before-prune.sqlite3"
        import_backup(backup, restored_path)
        with Store(restored_path) as restored:
            for manifest in self.manifests:
                verify_snapshot(restored, manifest["id"])
            self.assertEqual(list_actions(restored), before_actions)

    def test_source_change_after_backup_prevents_pruning(self):
        import continuity_checkpoint.maintenance as maintenance
        actual = maintenance.export_backup

        def with_later_commit(store, *args, **kwargs):
            receipt = actual(store, *args, **kwargs)
            with Store(self.path) as writer:
                begin_action(writer, "new-after-backup", {"operation": "synthetic-late"})
            return receipt

        with patch.object(maintenance, "export_backup", side_effect=with_later_commit):
            with self.assertRaisesRegex(CheckpointError, "changed after backup"):
                prune_snapshots(self.store, 2, apply=True, backup_path=self.base / "stale.ccbk")
        self.assertEqual(self.store.conn.execute("SELECT count(*) FROM snapshots").fetchone()[0], 4)
        self.assertEqual(len(list_actions(self.store)), 2)

    def test_valid_rewrite_without_count_change_is_stale_for_retention(self):
        import continuity_checkpoint.maintenance as maintenance
        actual = maintenance.export_backup

        def with_metadata_rewrite(store, *args, **kwargs):
            receipt = actual(store, *args, **kwargs)
            # A valid metadata rewrite with unchanged record counts/high-water
            # marks still changes the logical digest. No user store is touched.
            with sqlite3.connect(self.path) as writer:
                writer.execute("UPDATE meta SET value='2026-11-30T14:00:00+00:00' WHERE key='created_utc'")
            return receipt

        with patch.object(maintenance, "export_backup", side_effect=with_metadata_rewrite):
            with self.assertRaisesRegex(CheckpointError, "changed after backup"):
                prune_snapshots(self.store, 2, apply=True, backup_path=self.base / "logical-stale.ccbk")
        self.assertEqual(self.store.conn.execute("SELECT count(*) FROM snapshots").fetchone()[0], 4)

    def test_post_delete_validation_failure_rolls_back_retention(self):
        import continuity_checkpoint.maintenance as maintenance
        actual = maintenance._inventory
        before = verify_store(self.store)["logical_sha256"]

        def reject_pruned(store, deadline):
            result = actual(store, deadline)
            if result["counts"]["snapshots"] < 4:
                raise CheckpointError("Injected after-delete validation failure")
            return result

        backup = self.base / "rollback-prune.ccbk"
        with patch.object(maintenance, "_inventory", side_effect=reject_pruned):
            with self.assertRaisesRegex(CheckpointError, "after-delete"):
                prune_snapshots(self.store, 2, apply=True, backup_path=backup)
        self.assertEqual(verify_store(self.store)["logical_sha256"], before)
        self.assertTrue(verify_backup(backup)["verified"])

    def test_post_migration_validation_failure_restores_legacy_schema(self):
        import continuity_checkpoint.maintenance as maintenance
        legacy_path = self.base / "legacy.sqlite3"
        manifests = make_v1_store(legacy_path)
        actual = maintenance._inventory
        backup = self.base / "rollback-migration.ccbk"

        def reject_new_schema(store, deadline):
            result = actual(store, deadline)
            if store.schema_version == 2:
                raise CheckpointError("Injected after-migration validation failure")
            return result

        with Store(legacy_path) as legacy:
            before = verify_store(legacy)["logical_sha256"]
            with patch.object(maintenance, "_inventory", side_effect=reject_new_schema):
                with self.assertRaisesRegex(CheckpointError, "after-migration"):
                    migrate_store(legacy, backup)
            self.assertEqual(legacy.schema_version, 1)
            self.assertIsNone(legacy.store_id)
            self.assertEqual(verify_store(legacy)["logical_sha256"], before)
        with Store(legacy_path) as reopened:
            self.assertEqual(reopened.schema_version, 1)
            self.assertEqual(verify_snapshot(reopened)["manifest"]["id"], manifests[-1]["id"])
        self.assertTrue(verify_backup(backup)["verified"])
        self.assertEqual(verify_backup(backup)["manifest"]["store"]["schema_version"], 1)

    def session_fixture(self):
        def git(*args):
            result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                                     "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
                                    cwd=self.workspace, check=True, capture_output=True, timeout=10)
            return result.stdout.decode().strip()
        git("init", "--initial-branch=main", "--template=")
        for name in ("AGENTS.md", "CONTINUE_HERE.md", "CONTINUATION_STATE.json"):
            (self.workspace / name).write_text("Keep the approved source.")
        git("add", "--all")
        git("commit", "-m", "Base")
        parent = git("rev-parse", "HEAD")
        self.source.write_text("Source frozen for the pending publication")
        git("add", "--all")
        git("commit", "-m", "Batch")
        plan = prepare_session(self.store, workspace=self.workspace, batch_id="retention-fixture",
                               repository="fixture/repository", branch="batch/retention", expected_base=parent,
                               directory=self.base / "session")["plan"]
        self.source.write_text("Newer work must not discard the pending publication")
        create_snapshot(self.store, self.workspace, ["source.txt"])
        observation = {"repository": plan["repository"], "branch": plan["branch"], "commit": "c" * 40,
                       "tree": plan["source_tree"], "parents": [parent], "message": plan["commit_message"],
                       "observed_at": "2026-12-01T01:00:00Z", "transport": "authenticated_github_connector"}
        return plan, observation

    def test_retention_protects_incomplete_session_even_after_newer_snapshots(self):
        session, observation = self.session_fixture()
        before = verify_store(self.store)["logical_sha256"]
        plan = prune_snapshots(self.store, 1)
        self.assertTrue(plan["blocked_by_incomplete_sessions"])
        self.assertIn(session["snapshot_id"], plan["protected_session_snapshot_ids"])
        self.assertIn(session["snapshot_id"], plan["blocked_snapshot_ids"])
        target = self.base / "must-not-export.ccbackup"
        with self.assertRaisesRegex(CheckpointError, "incomplete session"):
            prune_snapshots(self.store, 1, apply=True, backup_path=target)
        self.assertFalse(target.exists())
        self.assertEqual(verify_store(self.store)["logical_sha256"], before)
        accept_source(self.store, session, observation)
        self.assertTrue(prune_snapshots(self.store, 1)["blocked_by_incomplete_sessions"])
        key = self.base / "key"
        generate_backup_key(key)
        prepare_session_backup(self.store, session,
                               target=self.base / "Continuity-retention-fixture.ccbackup", workspace=self.workspace, key_file=key)
        self.assertTrue(prune_snapshots(self.store, 1)["blocked_by_incomplete_sessions"])

    def test_completed_session_prunes_only_with_recoverable_full_backup(self):
        session, observation = self.session_fixture()
        accept_source(self.store, session, observation)
        key = self.base / "key"
        generate_backup_key(key)
        target = self.base / "Continuity-retention-fixture.ccbackup"
        backup = prepare_session_backup(self.store, session, target=target, workspace=self.workspace, key_file=key)["backup"]
        accept_backup(self.store, session, {"transport": "authenticated_library_connector",
                      "library_file_id": "libfile_fixture", "file_id": "file_fixture", "version": 0,
                      "observed_at": "2026-12-01T01:05:00Z", "backup_sha256": backup["backup_sha256"],
                      "backup_bytes": backup["backup_bytes"], "retrieved_path": str(target)}, key_file=key)
        plan = prune_snapshots(self.store, 1)
        self.assertFalse(plan["blocked_by_incomplete_sessions"])
        archived = self.base / "before-session-retention.ccbackup"
        applied = prune_snapshots(self.store, 1, apply=True, backup_path=archived, key_path=key)
        self.assertTrue(applied["applied"])
        # The completed session's original frozen snapshot is archived. A later
        # retention plan must tolerate that without treating it as incomplete.
        self.assertFalse(prune_snapshots(self.store, 1)["blocked_by_incomplete_sessions"])
        restored_path = self.base / "archived.sqlite3"
        import_backup(archived, restored_path, key_path=key)
        with Store(restored_path) as restored:
            recovered = recover_session(restored, batch_id="retention-fixture", directory=self.base / "archived-plan")
            self.assertEqual(recovered["plan"], session)


if __name__ == "__main__":
    unittest.main()
