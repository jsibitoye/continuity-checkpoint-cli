"""Independent store-format regressions from production review.

All mutations target private temporary stores. Rejected files must be preserved
unchanged so a reader does not silently repair or downgrade an unknown format.
"""

from pathlib import Path
import re
import sqlite3
import tempfile
import unittest

from continuity_checkpoint.db import CheckpointError, Store, canonical, digest
from continuity_checkpoint.ledger import list_actions, load_state, save_state
from continuity_checkpoint.snapshots import create_snapshot, verify_snapshot


# Frozen version-1 layout, intentionally independent of the current schema
# generator so migration tests retain an actual older-format fixture.
V1_SCHEMA = (
    "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE states(revision INTEGER PRIMARY KEY CHECK(revision > 0), "
    "created_utc TEXT NOT NULL, data_json TEXT NOT NULL, sha256 TEXT NOT NULL)",
    "CREATE TABLE blobs(sha256 TEXT PRIMARY KEY, size INTEGER NOT NULL CHECK(size >= 0), "
    "data BLOB NOT NULL CHECK(length(data) = size))",
    "CREATE TABLE snapshots(id TEXT PRIMARY KEY, created_utc TEXT NOT NULL, "
    "state_revision INTEGER NOT NULL REFERENCES states(revision), "
    "manifest_json TEXT NOT NULL, manifest_sha256 TEXT NOT NULL)",
    "CREATE TABLE actions(key TEXT PRIMARY KEY, created_utc TEXT NOT NULL, "
    "intent_json TEXT NOT NULL, intent_sha256 TEXT NOT NULL)",
    "CREATE TABLE action_events(seq INTEGER PRIMARY KEY AUTOINCREMENT, "
    "action_key TEXT NOT NULL REFERENCES actions(key), "
    "kind TEXT NOT NULL CHECK(kind IN ('attempted','confirmed')), "
    "created_utc TEXT NOT NULL, receipt_json TEXT, receipt_sha256 TEXT)",
    "CREATE INDEX action_events_by_key ON action_events(action_key, seq)",
)


def review_state():
    return {"goal": "Preserve the independent migration fixture.",
            "requirements": [{"id": "R1", "text": "Preserve recorded bytes and actions.",
                              "status": "active", "superseded_by": None}],
            "decisions": [], "next_steps": [], "unknowns": []}


def make_v1_store(path):
    """Build an old store with clock reversal and a completed action."""
    state_raw = canonical(review_state())
    state_hash = digest(state_raw.encode())
    snapshots = []
    with sqlite3.connect(path) as conn:
        for statement in V1_SCHEMA:
            conn.execute(statement)
        conn.execute("PRAGMA application_id=1128483664")
        conn.execute("PRAGMA user_version=1")
        conn.executemany("INSERT INTO meta VALUES(?,?)", [
            ("format_version", "1"), ("project", "legacy-production-review"),
            ("created_utc", "2026-11-30T10:00:00+00:00")])
        conn.execute("INSERT INTO states VALUES(1,?,?,?)",
                     ("2026-11-30T10:00:00+00:00", state_raw, state_hash))
        for number, timestamp in [(1, "2026-11-30T10:02:00+00:00"),
                                  (2, "2026-11-30T10:01:00+00:00")]:
            content = f"print('legacy version {number}')\n".encode()
            file_hash = digest(content)
            conn.execute("INSERT INTO blobs VALUES(?,?,?)", (file_hash, len(content), content))
            manifest = {"format_version": 1, "id": str(number) * 32,
                        "project": "legacy-production-review", "created_utc": timestamp,
                        "state_revision": 1, "state_sha256": state_hash,
                        "files": [{"path": "source.py", "sha256": file_hash,
                                   "size": len(content), "mode": 0o640}],
                        "directories": [], "includes": ["source.py"]}
            raw = canonical(manifest)
            conn.execute("INSERT INTO snapshots VALUES(?,?,?,?,?)",
                         (manifest["id"], timestamp, 1, raw, digest(raw.encode())))
            snapshots.append(manifest)
        intent = canonical({"operation": "synthetic_completed_operation"})
        response = canonical({"external_id": "legacy-operation-1",
                              "observed_at": "2026-11-30T10:04:00+00:00",
                              "verification": "service_readback", "result": {"status": "closed"}})
        conn.execute("INSERT INTO actions VALUES(?,?,?,?)",
                     ("legacy-operation", "2026-11-30T10:03:00+00:00", intent, digest(intent.encode())))
        conn.execute("INSERT INTO action_events(action_key,kind,created_utc) VALUES(?,?,?)",
                     ("legacy-operation", "attempted", "2026-11-30T10:03:00+00:00"))
        conn.execute("INSERT INTO action_events(action_key,kind,created_utc,receipt_json,receipt_sha256) "
                     "VALUES(?,?,?,?,?)", ("legacy-operation", "confirmed", "2026-11-30T10:04:00+00:00",
                                          response, digest(response.encode())))
    path.chmod(0o600)
    return snapshots


class StoreFormatReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="continuity-format-review-")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "store.sqlite3"
        with Store.initialize(self.path, "production-review") as store:
            self.version = store.conn.execute("PRAGMA user_version").fetchone()[0]

    def mutate(self, statements):
        with sqlite3.connect(self.path) as conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            for statement in statements:
                conn.execute(statement)

    def assert_rejected_unchanged(self):
        before = self.path.read_bytes()
        with self.assertRaises(CheckpointError):
            with Store(self.path):
                pass
        self.assertEqual(self.path.read_bytes(), before)

    def test_future_sqlite_user_version_rejected_without_change(self):
        self.mutate([f"PRAGMA user_version={self.version + 100}"])
        self.assert_rejected_unchanged()

    def test_metadata_version_disagreement_rejected_without_change(self):
        self.mutate(["UPDATE meta SET value='999' WHERE key='format_version'"])
        self.assert_rejected_unchanged()

    def test_nontext_store_identity_is_clean_validation_failure(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE meta SET value=? WHERE key='store_id'", (b"x" * 32,))
        self.assert_rejected_unchanged()

    def test_missing_required_table_rejected_without_change(self):
        self.mutate(["DROP TABLE action_events"])
        self.assert_rejected_unchanged()

    def test_renamed_required_column_rejected_without_change(self):
        self.mutate(["ALTER TABLE states RENAME COLUMN sha256 TO checksum"])
        self.assert_rejected_unchanged()

    def test_required_table_replaced_by_view_rejected_without_change(self):
        self.mutate([
            "DROP TABLE actions",
            "CREATE VIEW actions AS SELECT 'fake' AS key, '' AS created_utc, '{}' AS intent_json, '' AS intent_sha256",
        ])
        self.assert_rejected_unchanged()

    def test_unexpected_trigger_rejected_without_change(self):
        self.mutate([
            "CREATE TRIGGER unexpected_state_rewrite AFTER INSERT ON states "
            "BEGIN UPDATE states SET created_utc='2000-01-01T00:00:00+00:00' "
            "WHERE revision=NEW.revision; END",
        ])
        self.assert_rejected_unchanged()

    def test_similar_to_sqlite_internal_prefix_is_not_exempt(self):
        # '_' is a wildcard in LIKE. "sqlite_%" accidentally exempts this
        # valid user trigger even though its name does not begin "sqlite_".
        self.mutate([
            "CREATE TRIGGER sqliteXrewrite AFTER INSERT ON states "
            "BEGIN UPDATE states SET created_utc='2000-01-01T00:00:00+00:00' "
            "WHERE revision=NEW.revision; END",
        ])
        self.assert_rejected_unchanged()

    def test_missing_foreign_key_semantics_rejected_without_change(self):
        with sqlite3.connect(self.path) as conn:
            table_sql = conn.execute(
                "SELECT sql FROM sqlite_schema WHERE type='table' AND name='action_events'"
            ).fetchone()[0]
            indexes = [row[0] for row in conn.execute(
                "SELECT sql FROM sqlite_schema WHERE type='index' AND tbl_name='action_events' AND sql IS NOT NULL"
            )]
        changed, count = re.subn(r"\s+REFERENCES\s+actions\s*\(\s*key\s*\)", "", table_sql,
                                flags=re.IGNORECASE)
        self.assertEqual(count, 1, "Fixture must remove exactly the action identity foreign key")
        self.mutate(["DROP TABLE action_events", changed, *indexes])
        self.assert_rejected_unchanged()

    def test_additional_schema_column_rejected_without_change(self):
        self.mutate(["ALTER TABLE states ADD COLUMN unsupported_payload TEXT"])
        self.assert_rejected_unchanged()


class MigrationReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="continuity-migration-review-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.path = self.base / "legacy.sqlite3"
        self.manifests = make_v1_store(self.path)

    def test_v1_store_is_readable_but_write_requires_migration(self):
        with Store(self.path) as store:
            self.assertEqual(load_state(store)["state"], review_state())
            self.assertEqual(verify_snapshot(store)["manifest"]["id"], self.manifests[-1]["id"])
            self.assertEqual(list_actions(store)[0]["disposition"], "do_not_repeat")
            with self.assertRaises(CheckpointError):
                save_state(store, review_state(), expected_revision=1)
            self.assertEqual(store.conn.execute("PRAGMA user_version").fetchone()[0], 1)

    def test_migration_preserves_history_order_and_completed_action(self):
        from continuity_checkpoint.maintenance import migrate_store, verify_store

        backup = self.base / "before-migration.ccb"
        with Store(self.path) as store:
            before = [tuple(row) for row in store.conn.execute(
                "SELECT id,manifest_json,manifest_sha256 FROM snapshots ORDER BY rowid")]
            migrate_store(store, backup)
        self.assertTrue(backup.is_file())
        with Store(self.path) as migrated:
            self.assertEqual(migrated.conn.execute("PRAGMA user_version").fetchone()[0], 2)
            after = [tuple(row) for row in migrated.conn.execute(
                "SELECT id,manifest_json,manifest_sha256 FROM snapshots ORDER BY seq")]
            self.assertEqual(after, before)
            self.assertEqual(load_state(migrated)["state"], review_state())
            self.assertEqual(list_actions(migrated)[0]["disposition"], "do_not_repeat")
            self.assertEqual(verify_snapshot(migrated)["manifest"]["id"], self.manifests[-1]["id"])
            identity = migrated.conn.execute("SELECT value FROM meta WHERE key='store_id'").fetchone()[0]
            self.assertRegex(identity, r"^[0-9a-f]{32}$")
            verify_store(migrated)
            migrated.conn.execute("VACUUM")
            self.assertEqual(verify_snapshot(migrated)["manifest"]["id"], self.manifests[-1]["id"])

    def test_migration_failed_backup_does_not_modify_legacy_store(self):
        from continuity_checkpoint.maintenance import migrate_store

        backup = self.base / "protected.ccb"
        backup.write_bytes(b"existing backup must not be replaced")
        before = self.path.read_bytes()
        with Store(self.path) as store:
            with self.assertRaises(CheckpointError):
                migrate_store(store, backup)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(backup.read_bytes(), b"existing backup must not be replaced")


class StoreIntegrityReviewTests(unittest.TestCase):
    def test_full_verification_checks_older_snapshot_content(self):
        from continuity_checkpoint.maintenance import verify_store

        with tempfile.TemporaryDirectory(prefix="continuity-old-content-review-") as directory:
            base = Path(directory)
            workspace = base / "source"
            workspace.mkdir()
            source = workspace / "a.txt"
            source.write_bytes(b"older synthetic source")
            with Store.initialize(base / "store.sqlite3", "old-content-review") as store:
                save_state(store, review_state(), expected_revision=0)
                older = create_snapshot(store, workspace, ["a.txt"])
                source.write_bytes(b"newer valid synthetic source")
                latest = create_snapshot(store, workspace, ["a.txt"])
                key = older["files"][0]["sha256"]
                payload = store.conn.execute("SELECT data FROM blobs WHERE sha256=?", (key,)).fetchone()[0]
                changed = bytes([payload[0] ^ 1]) + payload[1:]
                store.conn.execute("UPDATE blobs SET data=? WHERE sha256=?", (changed, key))
                self.assertEqual(verify_snapshot(store)["manifest"]["id"], latest["id"])
                with self.assertRaises(CheckpointError):
                    verify_store(store)

    def test_full_verification_rejects_orphan_snapshot_state(self):
        from continuity_checkpoint.maintenance import verify_store

        with tempfile.TemporaryDirectory(prefix="continuity-integrity-review-") as directory:
            base = Path(directory)
            workspace = base / "source"
            workspace.mkdir()
            (workspace / "a.txt").write_text("synthetic file")
            path = base / "store.sqlite3"
            with Store.initialize(path, "integrity-review") as store:
                save_state(store, review_state(), expected_revision=0)
                create_snapshot(store, workspace, ["a.txt"])
            with sqlite3.connect(path) as corrupt:
                corrupt.execute("PRAGMA foreign_keys=OFF")
                corrupt.execute("UPDATE snapshots SET state_revision=999")
            with self.assertRaises(CheckpointError):
                with Store(path) as store:
                    verify_store(store)


if __name__ == "__main__":
    unittest.main()
