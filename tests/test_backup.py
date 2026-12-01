"""Backup failure/recovery tests use only disposable local data."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from continuity_checkpoint.backup import (
    export_backup, generate_backup_key, import_backup, verify_backup,
)
from continuity_checkpoint.db import CheckpointError, Store, canonical
from continuity_checkpoint.ledger import begin_action, confirm_action, list_actions, load_state, save_state
from continuity_checkpoint.snapshots import create_snapshot, restore_snapshot


def state(version=1):
    value = {"goal": "Preserve this synthetic complete project.",
             "requirements": [{"id": "R1", "text": "Keep the original layout.", "status": "active", "superseded_by": None}],
             "decisions": [{"id": "D1", "text": "Use a separate backup copy."}],
             "next_steps": ["Verify recovery."], "unknowns": []}
    if version == 2:
        value["requirements"][0].update(status="superseded", superseded_by="R2")
        value["requirements"].append({"id": "R2", "text": "Use the newly approved layout.",
                                       "status": "active", "superseded_by": None})
    return value


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="continuity-backup-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.original = self.base / "original-host-files"
        self.original.mkdir()
        self.workspace = self.original / "workspace"
        self.workspace.mkdir()
        (self.workspace / "source.txt").write_text("synthetic-original-source\n")
        self.store_path = self.original / "store.sqlite3"
        self.store = Store.initialize(self.store_path, "backup-test")
        self.addCleanup(self.store.close)
        save_state(self.store, state(), expected_revision=0)
        self.first = create_snapshot(self.store, self.workspace, ["source.txt"])

    def add_latest_state(self):
        save_state(self.store, state(2), expected_revision=1)
        (self.workspace / "source.txt").write_text("synthetic-updated-source\n")
        latest = create_snapshot(self.store, self.workspace, ["source.txt"])
        begin_action(self.store, "done", {"operation": "synthetic-finish"})
        confirm_action(self.store, "done", {"external_id": "synthetic-001",
                       "observed_at": "2026-11-30T14:00:00+00:00", "verification": "service_readback",
                       "result": {"complete": True}})
        begin_action(self.store, "uncertain", {"operation": "synthetic-pending"})
        return latest

    def repackage(self, path, transform):
        with zipfile.ZipFile(path) as archive:
            contents = {info.filename: archive.read(info) for info in archive.infolist()}
        transform(contents)
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as archive:
            for name, data in contents.items():
                archive.writestr(name, data)

    def test_complete_store_recovers_after_original_workspace_and_store_loss(self):
        latest = self.add_latest_state()
        backup = self.base / "separate-copy.ccbk"
        exported = export_backup(self.store, backup)
        self.assertTrue(exported["verified"])
        self.assertEqual(exported["high_water_marks"]["state_revision"], 2)
        self.assertEqual(exported["high_water_marks"]["action_event_seq"], 3)
        self.store.close()
        shutil.rmtree(self.original)  # Only this test's original files are removed.
        recovered = self.base / "recovered.sqlite3"
        imported = import_backup(backup, recovered)
        self.assertEqual(imported["database_sha256"], hashlib.sha256(recovered.read_bytes()).hexdigest())
        self.assertEqual(imported["database_sha256"], exported["database_sha256"])
        with Store(recovered) as store:
            self.assertEqual(load_state(store, 1)["state"], state())
            self.assertEqual(load_state(store)["state"], state(2))
            actions = {item["key"]: item for item in list_actions(store)}
            self.assertEqual(actions["done"]["disposition"], "do_not_repeat")
            self.assertEqual(actions["uncertain"]["disposition"], "reconcile_before_retry")
            old_target, latest_target = self.base / "old-source", self.base / "new-source"
            restore_snapshot(store, self.first["id"], old_target)
            restore_snapshot(store, latest["id"], latest_target)
        self.assertEqual((old_target / "source.txt").read_text(), "synthetic-original-source\n")
        self.assertEqual((latest_target / "source.txt").read_text(), "synthetic-updated-source\n")

    def test_encrypted_roundtrip_wrong_key_and_tampering_fail_closed(self):
        key, wrong = self.base / "key.bin", self.base / "wrong.bin"
        generate_backup_key(key)
        generate_backup_key(wrong)
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        backup = self.base / "encrypted.ccbk"
        result = export_backup(self.store, backup, key_path=key)
        self.assertTrue(result["encrypted"])
        self.assertEqual(verify_backup(backup, key_path=key)["database_sha256"], result["database_sha256"])
        with self.assertRaises(CheckpointError):
            verify_backup(backup)
        with self.assertRaises(CheckpointError):
            import_backup(backup, self.base / "wrong-target", key_path=wrong)
        self.assertFalse((self.base / "wrong-target").exists())
        import_backup(backup, self.base / "good-target", key_path=key)
        payload = bytearray(backup.read_bytes())
        payload[-17] ^= 1
        backup.write_bytes(payload)
        with self.assertRaises(CheckpointError):
            import_backup(backup, self.base / "tampered-target", key_path=key)
        self.assertFalse((self.base / "tampered-target").exists())

    def test_backup_remains_coherent_when_another_writer_commits_during_copy(self):
        (self.workspace / "large.bin").write_bytes(bytes(range(256)) * 8192)
        create_snapshot(self.store, self.workspace, ["source.txt", "large.bin"])
        changed = []

        def progress(status, remaining, total):
            if remaining > 0 and not changed:
                changed.append(True)
                with Store(self.store_path) as writer:
                    save_state(writer, state(2), expected_revision=1)
                    begin_action(writer, "during-copy", {"operation": "synthetic"})

        backup = self.base / "active-writer.ccbk"
        exported = export_backup(self.store, backup, _progress=progress)
        self.assertTrue(changed, "Fixture must exercise a multi-step online backup")
        imported = import_backup(backup, self.base / "coherent.sqlite3")
        self.assertEqual(imported["database_sha256"], exported["database_sha256"])
        with Store(self.base / "coherent.sqlite3") as restored:
            self.assertEqual(load_state(restored)["revision"], 2)
            self.assertEqual(list_actions(restored)[0]["key"], "during-copy")

    def test_export_refuses_corrupt_or_unverifiable_store(self):
        key = self.first["files"][0]["sha256"]
        original = self.store.conn.execute("SELECT data FROM blobs WHERE sha256=?", (key,)).fetchone()[0]
        self.store.conn.execute("UPDATE blobs SET data=? WHERE sha256=?", (bytes([original[0] ^ 1]) + original[1:], key))
        with self.assertRaises(CheckpointError):
            export_backup(self.store, self.base / "rejected.ccbk")
        self.assertFalse((self.base / "rejected.ccbk").exists())

    def test_backup_digest_and_rehashed_inventory_corruption_are_rejected(self):
        backup = self.base / "plain.ccbk"
        export_backup(self.store, backup)
        original = backup.read_bytes()

        def corrupt_db(contents):
            data = bytearray(contents["store.sqlite3"])
            data[-1] ^= 1
            contents["store.sqlite3"] = bytes(data)

        self.repackage(backup, corrupt_db)
        with self.assertRaises(CheckpointError):
            verify_backup(backup)
        backup.write_bytes(original)

        def corrupt_inventory(contents):
            manifest = json.loads(contents["manifest.json"])
            manifest["store"]["counts"]["snapshots"] = 900
            contents["manifest.json"] = canonical(manifest).encode()

        self.repackage(backup, corrupt_inventory)
        with self.assertRaises(CheckpointError):
            import_backup(backup, self.base / "rejected")
        self.assertFalse((self.base / "rejected").exists())

    def test_archive_extra_paths_duplicates_and_compression_are_rejected(self):
        original_path = self.base / "original.ccbk"
        export_backup(self.store, original_path)
        with zipfile.ZipFile(original_path) as archive:
            manifest, data = archive.read("manifest.json"), archive.read("store.sqlite3")
        for name, compression, extra in [
            ("path", zipfile.ZIP_STORED, "../escaped.sqlite3"),
            ("duplicate", zipfile.ZIP_STORED, "store.sqlite3"),
            ("compressed", zipfile.ZIP_DEFLATED, None),
        ]:
            path = self.base / (name + ".ccbk")
            with zipfile.ZipFile(path, "w", compression=compression) as archive:
                archive.writestr("manifest.json", manifest)
                archive.writestr("store.sqlite3", data)
                if extra:
                    import warnings
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", UserWarning)
                        archive.writestr(extra, data)
            with self.subTest(name=name), self.assertRaises(CheckpointError):
                import_backup(path, self.base / (name + "-target"))
        self.assertFalse((self.base / "escaped.sqlite3").exists())

    def test_existing_targets_and_publication_race_do_not_overwrite(self):
        target = self.base / "protected.ccbk"
        target.write_bytes(b"keep")
        with self.assertRaises(CheckpointError):
            export_backup(self.store, target)
        self.assertEqual(target.read_bytes(), b"keep")
        backup = self.base / "valid.ccbk"
        export_backup(self.store, backup)
        with self.assertRaises(CheckpointError):
            import_backup(backup, target)
        self.assertEqual(target.read_bytes(), b"keep")
        raced = self.base / "raced.sqlite3"
        actual_link = os.link

        def link_race(source, destination, **kwargs):
            raced.write_bytes(b"arrived first")
            return actual_link(source, destination, **kwargs)

        with patch("continuity_checkpoint.backup.os.link", side_effect=link_race):
            with self.assertRaises(CheckpointError):
                import_backup(backup, raced)
        self.assertEqual(raced.read_bytes(), b"arrived first")
        self.assertFalse(list(self.base.glob(".continuity-backup-*")))

    def test_oversized_zip_directory_is_rejected_before_zip_parser(self):
        path = self.base / "oversized-directory.ccbk"
        export_backup(self.store, path)
        data = bytearray(path.read_bytes())
        struct.pack_into("<L", data, len(data) - 22 + 12, 0x7FFFFFFF)
        path.write_bytes(data)
        with patch("continuity_checkpoint.backup.zipfile.ZipFile") as parser:
            with self.assertRaises(CheckpointError):
                verify_backup(path)
            parser.assert_not_called()

    def test_symlinks_nonregular_and_insecure_keys_are_rejected(self):
        key = self.base / "key.bin"
        generate_backup_key(key)
        key.chmod(0o644)
        with self.assertRaises(CheckpointError):
            export_backup(self.store, self.base / "bad-key.ccbk", key_path=key)
        key.chmod(0o600)
        linked = self.base / "linked-key"
        linked.symlink_to(key)
        with self.assertRaises(CheckpointError):
            export_backup(self.store, self.base / "link-key.ccbk", key_path=linked)
        pipe = self.base / "pipe"
        os.mkfifo(pipe)
        with self.assertRaises(CheckpointError):
            verify_backup(pipe)
        parent = self.base / "parent"
        parent.mkdir()
        linked_parent = self.base / "linked-parent"
        linked_parent.symlink_to(parent, target_is_directory=True)
        with self.assertRaises(CheckpointError):
            export_backup(self.store, linked_parent / "denied.ccbk")
        with self.assertRaises(CheckpointError):
            generate_backup_key(key)

    def test_failed_copy_and_open_transaction_never_publish(self):
        target = self.base / "interrupted.ccbk"

        def fail(*args):
            raise CheckpointError("Injected failure after a backup page")

        with self.assertRaises(CheckpointError):
            export_backup(self.store, target, _progress=fail)
        self.assertFalse(target.exists())
        self.assertFalse(list(self.base.glob(".continuity-backup-*")))
        with self.store.transaction():
            with self.assertRaises(CheckpointError):
                export_backup(self.store, target)
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
