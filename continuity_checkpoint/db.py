"""Small explicit-transaction SQLite store. Python 3.12+; local filesystems only."""

from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import uuid


class CheckpointError(Exception):
    """A validation, recovery, or integrity condition the caller must resolve."""


def canonical(value):
    """Return deterministic JSON for ordinary JSON values, rejecting NaN/Infinity."""
    def validate(obj):
        if obj is None or type(obj) in (str, int, float, bool):
            return
        if type(obj) is list:
            for item in obj:
                validate(item)
            return
        if type(obj) is dict and all(type(k) is str for k in obj):
            for item in obj.values():
                validate(item)
            return
        raise CheckpointError("Use only JSON values and string object keys")

    validate(value)
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise CheckpointError(f"Invalid JSON value: {exc}") from exc


def digest(data):
    return hashlib.sha256(data).hexdigest()


def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


APPLICATION_ID = 1128483664
CURRENT_SCHEMA_VERSION = 2

SCHEMA_V1 = (
    "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE states(
        revision INTEGER PRIMARY KEY CHECK(revision > 0),
        created_utc TEXT NOT NULL, data_json TEXT NOT NULL, sha256 TEXT NOT NULL)""",
    """CREATE TABLE blobs(
        sha256 TEXT PRIMARY KEY, size INTEGER NOT NULL CHECK(size >= 0),
        data BLOB NOT NULL CHECK(length(data) = size))""",
    """CREATE TABLE snapshots(
        id TEXT PRIMARY KEY, created_utc TEXT NOT NULL,
        state_revision INTEGER NOT NULL REFERENCES states(revision),
        manifest_json TEXT NOT NULL, manifest_sha256 TEXT NOT NULL)""",
    """CREATE TABLE actions(
        key TEXT PRIMARY KEY, created_utc TEXT NOT NULL,
        intent_json TEXT NOT NULL, intent_sha256 TEXT NOT NULL)""",
    """CREATE TABLE action_events(
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        action_key TEXT NOT NULL REFERENCES actions(key),
        kind TEXT NOT NULL CHECK(kind IN ('attempted','confirmed')),
        created_utc TEXT NOT NULL, receipt_json TEXT, receipt_sha256 TEXT)""",
    "CREATE INDEX action_events_by_key ON action_events(action_key, seq)",
)

SNAPSHOTS_V2 = """CREATE TABLE snapshots(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE, created_utc TEXT NOT NULL,
    state_revision INTEGER NOT NULL REFERENCES states(revision),
    manifest_json TEXT NOT NULL, manifest_sha256 TEXT NOT NULL)"""
SCHEMA = tuple(SNAPSHOTS_V2 if s.startswith("CREATE TABLE snapshots(") else s for s in SCHEMA_V1)


def _sql_signature(sql):
    # Normalize syntax whitespace/case, but never lowercase string literals.
    tokens = re.findall(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|[A-Za-z_][A-Za-z_0-9]*|[^\s]", sql or "")
    return tuple(t if t.startswith("'") else t.strip('"').casefold() for t in tokens)


def _schema_objects(conn):
    return {(row[0], row[1], row[2]): _sql_signature(row[3]) for row in conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_schema")}


@lru_cache(maxsize=2)
def _expected_schema(version):
    conn = sqlite3.connect(":memory:")
    try:
        for statement in (SCHEMA_V1 if version == 1 else SCHEMA):
            conn.execute(statement)
        return _schema_objects(conn)
    finally:
        conn.close()


def validate_schema(conn):
    if conn.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
        raise CheckpointError("File is not a Continuity Checkpoint store")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in (1, CURRENT_SCHEMA_VERSION):
        raise CheckpointError(f"Unsupported store schema version: {version}")
    if _schema_objects(conn) != _expected_schema(version):
        raise CheckpointError("Store schema does not match its declared version")
    values = dict(conn.execute("SELECT key,value FROM meta"))
    if values.get("format_version") != str(version):
        raise CheckpointError("Store metadata and schema version disagree")
    project = values.get("project")
    if type(project) is not str or not project.strip() or len(project) > 200:
        raise CheckpointError("Store project identity is invalid")
    if version == 2 and (type(values.get("store_id")) is not str
                         or not re.fullmatch(r"[a-f0-9]{32}", values["store_id"])):
        raise CheckpointError("Store identifier is missing or invalid")
    return version, values


def _checked_path(path):
    """Reject symlinks in store path. Parent remains a trusted local directory."""
    path = Path(os.path.abspath(os.fspath(path)))
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            raise CheckpointError(f"Store path must not use symlinks: {part}")
    return path


def _fsync_parent(path):
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Store:
    """One project per database. Never silently create a missing store on reopen."""

    def __init__(self, path):
        if sys.version_info < (3, 12):
            raise CheckpointError("Python 3.12 or newer is required")
        if not sys.platform.startswith("linux"):
            raise CheckpointError("This release supports Linux local filesystems only")
        self.path = _checked_path(path)
        try:
            if not stat.S_ISREG(self.path.stat().st_mode):
                raise CheckpointError("Store must be a regular file")
            self.conn = self._connect(self.path)
            if self.conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise CheckpointError("SQLite integrity check failed")
            self.schema_version, values = validate_schema(self.conn)
            self.project = values["project"]
            self.store_id = values.get("store_id")
        except (sqlite3.Error, OSError, KeyError, CheckpointError) as exc:
            if hasattr(self, "conn"):
                self.conn.close()
            if isinstance(exc, CheckpointError):
                raise
            raise CheckpointError(f"Cannot open store: {exc}") from exc

    @staticmethod
    def _connect(path):
        conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True,
                               timeout=5.0, autocommit=True)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA trusted_schema=OFF")
            if conn.execute("PRAGMA trusted_schema").fetchone()[0] != 0:
                raise CheckpointError("SQLite trusted_schema control is required")
            if hasattr(sqlite3, "SQLITE_DBCONFIG_DEFENSIVE"):
                conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
            # VACUUM uses an internal attached database; one slot permits that
            # supported maintenance operation without an unbounded attach limit.
            conn.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 1)
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=EXTRA")
            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise CheckpointError("Store requires SQLite DELETE journal mode")
            if conn.execute("PRAGMA synchronous").fetchone()[0] != 3:
                raise CheckpointError("Unable to enable required SQLite synchronous mode")
        except BaseException:
            conn.close()
            raise
        return conn

    @classmethod
    def initialize(cls, path, project):
        if sys.version_info < (3, 12) or not sys.platform.startswith("linux"):
            raise CheckpointError("This release requires Linux and Python 3.12+")
        if type(project) is not str or not project.strip() or len(project) > 200:
            raise CheckpointError("Project must be a nonempty string of at most 200 characters")
        path = _checked_path(path)
        if not path.parent.is_dir():
            raise CheckpointError("Store parent directory must already exist")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except OSError as exc:
            raise CheckpointError(f"Cannot create new store: {exc}") from exc
        os.close(fd)
        conn = None
        try:
            conn = cls._connect(path)
            conn.execute("BEGIN IMMEDIATE")
            for statement in SCHEMA:
                conn.execute(statement)
            conn.executemany("INSERT INTO meta(key,value) VALUES(?,?)", [
                ("format_version", "2"), ("project", project),
                ("store_id", uuid.uuid4().hex), ("created_utc", utcnow())])
            conn.execute(f"PRAGMA application_id={APPLICATION_ID}")
            conn.execute("PRAGMA user_version=2")
            conn.execute("COMMIT")
            conn.close()
            conn = None
            _fsync_parent(path)
        except BaseException:
            if conn is not None:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                conn.close()
            # Only remove the file we exclusively created during this call.
            path.unlink(missing_ok=True)
            raise
        return cls(path)

    @contextmanager
    def transaction(self, *, allow_legacy=False):
        if self.conn.in_transaction:
            raise CheckpointError("Nested transactions are not supported")
        if self.schema_version != CURRENT_SCHEMA_VERSION and not allow_legacy:
            raise CheckpointError("Legacy store is readable; run migrate with a verified backup before writing")
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise

    @contextmanager
    def read_transaction(self):
        """Hold one consistent SQLite read view while composing a resume packet."""
        if self.conn.in_transaction:
            # Read helpers may compose inside an existing read or write view.
            yield self.conn
            return
        self.conn.execute("BEGIN")
        try:
            yield self.conn
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
