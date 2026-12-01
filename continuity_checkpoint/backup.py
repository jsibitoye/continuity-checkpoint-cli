"""Verified complete-store backup with optional authenticated encryption.

Backups are immutable new files on a trusted local filesystem. Their destination
is not presumed to be a different host or failure domain. Encryption uses the
cryptography package's AES-256-GCM implementation, never a home-grown cipher.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import struct
import tempfile
import time
import uuid
import zipfile

from .db import CheckpointError, Store, canonical, digest, utcnow
from .ledger import list_actions, load_state
from .snapshots import MAX_FILE_BYTES, verify_snapshot


MAX_DATABASE_BYTES = 512 * 1024 * 1024
MAX_MANIFEST_BYTES = 64 * 1024
MAX_ARCHIVE_BYTES = MAX_DATABASE_BYTES + 128 * 1024
MAX_RECORDS = 100_000
CHUNK = 1024 * 1024
MAGIC = b"CCBK\x01GCM"
HEADER_SIZE = len(MAGIC) + 12 + 8
TAG_SIZE = 16
MAX_BACKUP_BYTES = MAX_ARCHIVE_BYTES + HEADER_SIZE + TAG_SIZE
_HASH = re.compile(r"[0-9a-f]{64}\Z")


def _deadline(timeout):
    if type(timeout) not in (int, float) or not 0.1 <= timeout <= 3600 or not math.isfinite(timeout):
        raise CheckpointError("Backup timeout must be between 0.1 and 3600 seconds")
    return time.monotonic() + timeout


def _check_time(deadline):
    if time.monotonic() > deadline:
        raise CheckpointError("Backup operation exceeded its time limit; no success receipt was issued")


def _absolute(path):
    return Path(os.path.abspath(os.fspath(path)))


def _open_dir(path):
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _regular(path, *, maximum, private=False):
    path = _absolute(path)
    parent_fd = _open_dir(path.parent)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 <= info.st_size <= maximum:
            raise CheckpointError("Backup input must be a regular file within the supported size limit")
        if private and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)):
            raise CheckpointError("Backup key must be owned by this user with permissions 0600 or 0400")
        yield handle, info
        after = os.fstat(handle.fileno())
        if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise CheckpointError("Backup input changed while being read")


def _key(path):
    with _regular(path, maximum=32, private=True) as (handle, info):
        value = handle.read(33)
        if info.st_size != 32 or len(value) != 32:
            raise CheckpointError("Backup key must contain exactly 32 random binary bytes")
        return value


def _crypto():
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:
        raise CheckpointError("Encrypted backups require the optional cryptography dependency") from exc
    return Cipher, algorithms, modes, InvalidTag


def _hash_handle(handle, deadline):
    checksum = hashlib.sha256()
    total = 0
    while chunk := handle.read(CHUNK):
        _check_time(deadline)
        total += len(chunk)
        if total > MAX_BACKUP_BYTES:
            raise CheckpointError("Backup input grew beyond the supported size limit")
        checksum.update(chunk)
    return checksum.hexdigest(), total


def _hash_file(path, deadline):
    with _regular(path, maximum=MAX_BACKUP_BYTES) as (handle, _):
        return _hash_handle(handle, deadline)


def _write_private(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    return os.fdopen(fd, "w+b")


def _flush(handle):
    handle.flush()
    os.fsync(handle.fileno())


@contextmanager
def _staging(target):
    target = _absolute(target)
    if not target.name or target.name in (".", ".."):
        raise CheckpointError("A new backup or store filename is required")
    parent_fd = _open_dir(target.parent)
    stage_name = ".continuity-backup-" + uuid.uuid4().hex
    created = False
    try:
        try:
            os.stat(target.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise CheckpointError("Destination already exists; nothing was overwritten")
        os.mkdir(stage_name, 0o700, dir_fd=parent_fd)
        created = True
        yield target.parent / stage_name, parent_fd, target
    finally:
        try:
            if created:
                shutil.rmtree(stage_name, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)


def _publish(source, parent_fd, target):
    """Link a fully written staged inode under a new name; link never replaces."""
    check_fd = _open_dir(target.parent)
    try:
        before, after = os.fstat(parent_fd), os.fstat(check_fd)
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise CheckpointError("Destination parent changed before publication")
    finally:
        os.close(check_fd)
    source_fd = _open_dir(source.parent)
    try:
        try:
            os.link(source.name, target.name, src_dir_fd=source_fd, dst_dir_fd=parent_fd,
                    follow_symlinks=False)
        except FileExistsError as exc:
            raise CheckpointError("Destination appeared during publication; nothing was overwritten") from exc
    finally:
        os.close(source_fd)
    try:
        os.fsync(parent_fd)
    except OSError as exc:
        raise CheckpointError("Destination was published but directory sync failed; inspect it before retrying") from exc


def _schema_version(store):
    value = store.conn.execute("SELECT value FROM meta WHERE key='format_version'").fetchone()
    if value is None or value[0] not in ("1", "2"):
        raise CheckpointError("Unsupported backup store schema")
    return int(value[0])


def _inspect_store(store, deadline):
    """Inspect one coherent connection view, including an existing write transaction."""
    with store.read_transaction():
        store.conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
        try:
            if store.conn.execute("PRAGMA integrity_check(1)").fetchone()[0] != "ok":
                raise CheckpointError("Backup database integrity check failed")
            if store.conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise CheckpointError("Backup database contains a broken foreign-key reference")
            schema_version = _schema_version(store)
            counts = {}
            for table in ("states", "snapshots", "blobs", "actions", "action_events"):
                count = store.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                if count > MAX_RECORDS:
                    raise CheckpointError(f"Backup {table} exceeds the {MAX_RECORDS}-record verification limit")
                counts[table] = count
            latest_state = load_state(store) if counts["states"] else None
            actions = list_actions(store)
            _check_time(deadline)
            if len(actions) != counts["actions"]:
                raise CheckpointError("Action verification count mismatch")
            for blob in store.conn.execute("SELECT sha256,size,data FROM blobs"):
                _check_time(deadline)
                if (type(blob["size"]) is not int or not 0 <= blob["size"] <= MAX_FILE_BYTES
                        or not isinstance(blob["data"], bytes)
                        or len(blob["data"]) != blob["size"] or digest(blob["data"]) != blob["sha256"]):
                    raise CheckpointError("Backup contains an invalid file blob")
            order = "seq" if schema_version >= 2 else "rowid"
            if store.conn.execute("SELECT 1 FROM action_events WHERE seq < 1 LIMIT 1").fetchone() is not None:
                raise CheckpointError("Action event sequence must be positive")
            snapshot_rows = store.conn.execute(f"SELECT id,{order} AS sequence FROM snapshots ORDER BY {order}").fetchall()
            if any(type(row["sequence"]) is not int or row["sequence"] < 1 for row in snapshot_rows):
                raise CheckpointError("Snapshot sequence must be positive")
            snapshot_ids = [row[0] for row in snapshot_rows]
            for snapshot_id in snapshot_ids:
                _check_time(deadline)
                verify_snapshot(store, snapshot_id)
            identity = store.conn.execute("SELECT value FROM meta WHERE key='store_id'").fetchone()
            store_id = identity[0] if identity else None
            if schema_version >= 2 and (not isinstance(store_id, str) or re.fullmatch(r"[0-9a-f]{32}", store_id) is None):
                raise CheckpointError("Version 2 backup store identity is missing or invalid")
            high_water_marks = {
                "snapshot_seq": snapshot_rows[-1]["sequence"] if snapshot_rows else 0,
                "state_revision": latest_state["revision"] if latest_state else 0,
                "action_event_seq": store.conn.execute("SELECT COALESCE(MAX(seq),0) FROM action_events").fetchone()[0],
            }
            # Bind maintenance to complete validated logical contents, rather
            # than counts alone or physical page bytes that VACUUM can change.
            logical = hashlib.sha256()
            queries = {
                "meta": "SELECT key,value FROM meta ORDER BY key",
                "states": "SELECT revision,created_utc,sha256 FROM states ORDER BY revision",
                "blobs": "SELECT sha256,size FROM blobs ORDER BY sha256",
                "snapshots": f"SELECT {order},id,created_utc,state_revision,manifest_sha256 FROM snapshots ORDER BY {order}",
                "actions": "SELECT key,created_utc,intent_sha256 FROM actions ORDER BY key",
                "action_events": "SELECT seq,action_key,kind,created_utc,receipt_sha256 FROM action_events ORDER BY seq",
            }
            for table, query in queries.items():
                logical.update((table + "\n").encode())
                for record in store.conn.execute(query):
                    _check_time(deadline)
                    logical.update(canonical(list(record)).encode("utf-8") + b"\n")
            return {"project": store.project, "schema_version": schema_version, "store_id": store_id,
                    "high_water_marks": high_water_marks, "logical_sha256": logical.hexdigest(), "counts": counts,
                    "latest_state_revision": latest_state["revision"] if latest_state else None,
                    "latest_snapshot_id": snapshot_ids[-1] if snapshot_ids else None}
        finally:
            store.conn.set_progress_handler(None, 0)


def _verify_store(path, deadline):
    with Store(path) as store:
        return _inspect_store(store, deadline)


def _copy_database(store, target, deadline, progress=None):
    if store.conn.in_transaction:
        raise CheckpointError("Finish the current store transaction before starting a backup")
    with _write_private(target):
        pass
    destination = sqlite3.connect(target, autocommit=True)
    try:
        destination.execute("PRAGMA synchronous=EXTRA")
        page_size = store.conn.execute("PRAGMA page_size").fetchone()[0]

        def report(status, remaining, total):
            _check_time(deadline)
            if total * page_size > MAX_DATABASE_BYTES:
                raise CheckpointError("Backup database exceeds the 512 MiB supported limit")
            if progress is not None:
                progress(status, remaining, total)

        store.conn.backup(destination, pages=256, progress=report, sleep=0.05)
    finally:
        destination.close()
    with _regular(target, maximum=MAX_DATABASE_BYTES) as (handle, _):
        os.fsync(handle.fileno())


def _archive(database, path, manifest):
    with _write_private(path) as handle:
        with zipfile.ZipFile(handle, "w", compression=zipfile.ZIP_STORED, allowZip64=False) as archive:
            archive.writestr("manifest.json", canonical(manifest).encode("utf-8"))
            archive.write(database, "store.sqlite3")
        _flush(handle)


def _encrypt(source, destination, key, deadline):
    Cipher, algorithms, modes, _ = _crypto()
    nonce = os.urandom(12)
    length = source.stat().st_size
    header = MAGIC + nonce + struct.pack(">Q", length)
    encryptor = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    encryptor.authenticate_additional_data(header)
    with _regular(source, maximum=MAX_ARCHIVE_BYTES) as (plain, _), _write_private(destination) as encrypted:
        encrypted.write(header)
        while chunk := plain.read(CHUNK):
            _check_time(deadline)
            encrypted.write(encryptor.update(chunk))
        encrypted.write(encryptor.finalize())
        encrypted.write(encryptor.tag)
        _flush(encrypted)


def _decrypt(handle, length, output, key, deadline):
    Cipher, algorithms, modes, InvalidTag = _crypto()
    header = handle.read(HEADER_SIZE)
    if len(header) != HEADER_SIZE or header[:len(MAGIC)] != MAGIC:
        raise CheckpointError("Unsupported encrypted backup header")
    plaintext_size = struct.unpack(">Q", header[-8:])[0]
    if not 0 < plaintext_size <= MAX_ARCHIVE_BYTES or length != HEADER_SIZE + plaintext_size + TAG_SIZE:
        raise CheckpointError("Encrypted backup length is invalid or truncated")
    nonce = header[len(MAGIC):len(MAGIC) + 12]
    decryptor = Cipher(algorithms.AES(key), modes.GCM(nonce)).decryptor()
    decryptor.authenticate_additional_data(header)
    remaining = plaintext_size
    try:
        while remaining:
            _check_time(deadline)
            chunk = handle.read(min(CHUNK, remaining))
            if not chunk:
                raise CheckpointError("Encrypted backup is truncated")
            output.write(decryptor.update(chunk))
            remaining -= len(chunk)
        tag = handle.read(TAG_SIZE)
        output.write(decryptor.finalize_with_tag(tag))
    except InvalidTag as exc:
        raise CheckpointError("Backup authentication failed: wrong key or changed ciphertext") from exc
    if handle.read(1):
        raise CheckpointError("Encrypted backup has unexpected trailing data")


class _DigestWriter:
    def __init__(self):
        self.checksum = hashlib.sha256()
        self.size = 0

    def write(self, data):
        self.checksum.update(data)
        self.size += len(data)


def _manifest(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise CheckpointError("Backup manifest has a duplicate JSON key")
            result[key] = value
        return result
    try:
        decoded = raw.decode("utf-8")
        manifest = json.loads(decoded, object_pairs_hook=pairs)
        if not isinstance(manifest, dict) or canonical(manifest) != decoded:
            raise CheckpointError("Backup manifest is not canonical JSON")
        if set(manifest) != {"format", "version", "created_utc", "database", "store"}:
            raise CheckpointError("Backup manifest fields are unsupported")
        if manifest["format"] != "continuity-checkpoint-backup" or type(manifest["version"]) is not int or manifest["version"] != 1:
            raise CheckpointError("Unsupported backup version")
        created = datetime.fromisoformat(manifest["created_utc"])
        if created.tzinfo is None or created.utcoffset() is None:
            raise CheckpointError("Backup manifest timestamp requires a timezone")
        database = manifest["database"]
        if not isinstance(database, dict) or set(database) != {"name", "bytes", "sha256"}:
            raise CheckpointError("Invalid backup database metadata")
        if (database["name"] != "store.sqlite3" or type(database["bytes"]) is not int
                or not 0 < database["bytes"] <= MAX_DATABASE_BYTES
                or not isinstance(database["sha256"], str) or not _HASH.fullmatch(database["sha256"])):
            raise CheckpointError("Invalid backup database size or checksum")
        if not isinstance(manifest["store"], dict):
            raise CheckpointError("Invalid backup store inventory")
        return manifest
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError) as exc:
        raise CheckpointError(f"Invalid backup manifest: {exc}") from exc


@contextmanager
def _archive_reader(archive_input):
    """Bound the central directory before ZipFile allocates entry structures."""
    @contextmanager
    def opened():
        if hasattr(archive_input, "read") and hasattr(archive_input, "seek"):
            yield archive_input
        else:
            with _regular(archive_input, maximum=MAX_ARCHIVE_BYTES) as (handle, _):
                yield handle

    with opened() as handle:
        handle.seek(0, os.SEEK_END)
        length = handle.tell()
        if not 22 <= length <= MAX_ARCHIVE_BYTES:
            raise CheckpointError("Backup ZIP size is outside the supported range")
        handle.seek(-22, os.SEEK_END)
        end = handle.read(22)
        signature, disk, start_disk, on_disk, total, central_size, central_offset, comment_size = struct.unpack("<4s4H2LH", end)
        if (signature != b"PK\x05\x06" or disk or start_disk or on_disk != 2 or total != 2
                or comment_size or not 92 <= central_size <= 4096
                or central_offset + central_size + 22 != length):
            raise CheckpointError("Backup ZIP requires exactly two bounded entries without comments or ZIP64")
        handle.seek(-42, os.SEEK_END)
        if handle.read(4) == b"PK\x06\x07":
            raise CheckpointError("ZIP64 backup containers are unsupported")
        handle.seek(0)
        if handle.read(4) != b"PK\x03\x04":
            raise CheckpointError("Backup ZIP must begin with its first local file header")
        handle.seek(0)
        yield handle


def _unpack(archive_input, database_target, deadline, *, expected_store=None):
    try:
        with _archive_reader(archive_input) as handle, zipfile.ZipFile(handle, "r") as archive:
            infos = archive.infolist()
            if len(infos) != 2 or {i.filename for i in infos} != {"manifest.json", "store.sqlite3"}:
                raise CheckpointError("Backup must contain exactly manifest.json and store.sqlite3")
            for info in infos:
                if (info.compress_type != zipfile.ZIP_STORED or info.flag_bits & 1 or info.is_dir()
                        or stat.S_ISLNK(info.external_attr >> 16) or info.compress_size != info.file_size
                        or info.extra or info.comment or info.extract_version >= 45):
                    raise CheckpointError("Backup contains an unsupported entry type or compression")
            if not 0 < archive.getinfo("manifest.json").file_size <= MAX_MANIFEST_BYTES:
                raise CheckpointError("Backup manifest size is invalid")
            manifest = _manifest(archive.read("manifest.json"))
            info = archive.getinfo("store.sqlite3")
            if info.file_size != manifest["database"]["bytes"]:
                raise CheckpointError("Backup database size differs from its manifest")
            checksum = hashlib.sha256()
            total = 0
            @contextmanager
            def destination_handle():
                if database_target is None:
                    if expected_store is None:
                        raise CheckpointError("Archive readback requires an expected store inventory")
                    yield _DigestWriter()
                else:
                    with _write_private(database_target) as handle:
                        yield handle

            with archive.open(info) as source, destination_handle() as destination:
                while chunk := source.read(CHUNK):
                    _check_time(deadline)
                    total += len(chunk)
                    if total > MAX_DATABASE_BYTES:
                        raise CheckpointError("Backup database exceeds its size limit")
                    checksum.update(chunk)
                    destination.write(chunk)
                if database_target is not None:
                    _flush(destination)
            if total != info.file_size or checksum.hexdigest() != manifest["database"]["sha256"]:
                raise CheckpointError("Backup database checksum mismatch")
            inventory = _verify_store(database_target, deadline) if database_target is not None else expected_store
            if inventory != manifest["store"]:
                raise CheckpointError("Backup store inventory differs from its manifest")
            return manifest
    except (zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, EOFError) as exc:
        raise CheckpointError(f"Invalid backup archive: {exc}") from exc


def _read_backup(path, work, key_path, deadline):
    key = _key(key_path) if key_path is not None else None
    with _regular(path, maximum=MAX_BACKUP_BYTES) as (source, info):
        backup_hash, backup_bytes = _hash_handle(source, deadline)
        source.seek(0)
        prefix = source.read(len(MAGIC))
        source.seek(0)
        encrypted = prefix == MAGIC
        if encrypted:
            if key is None:
                raise CheckpointError("Encrypted backup requires its separately retained key file")
            archive_path = work / "authenticated.zip"
            with _write_private(archive_path) as plain:
                _decrypt(source, info.st_size, plain, key, deadline)
                _flush(plain)
            # No parser or store access sees plaintext until GCM authenticates it.
            manifest = _unpack(archive_path, work / "store.sqlite3", deadline)
        else:
            if key is not None:
                raise CheckpointError("A key was supplied, but this backup is not encrypted")
            if prefix[:4] != b"PK\x03\x04":
                raise CheckpointError("Unsupported backup format")
            manifest = _unpack(source, work / "store.sqlite3", deadline)
        _check_time(deadline)
        return {"verified": True, "encrypted": encrypted, "backup_sha256": backup_hash,
                "backup_bytes": backup_bytes, "database_sha256": manifest["database"]["sha256"],
                "database_bytes": manifest["database"]["bytes"], "manifest": manifest,
                "store_id": manifest["store"]["store_id"],
                "logical_sha256": manifest["store"]["logical_sha256"],
                "high_water_marks": manifest["store"]["high_water_marks"]}


def generate_backup_key(path):
    """Create an exclusive 256-bit random key file; never return secret bytes."""
    try:
        with _staging(path) as (work, parent_fd, target):
            staged = work / "key"
            value = os.urandom(32)
            with _write_private(staged) as handle:
                handle.write(value)
                _flush(handle)
            _publish(staged, parent_fd, target)
            return {"created": True, "path": str(target), "algorithm": "AES-256-GCM",
                    "key_fingerprint": digest(value),
                    "requirement": "Retain this key separately from the backup; loss of the key prevents decryption."}
    except OSError as exc:
        raise CheckpointError(f"Cannot create backup key: {exc}") from exc


def export_backup(store, target, *, key_path=None, timeout=30.0, _progress=None):
    """Online-copy, verify, optionally encrypt and publish a complete new backup."""
    deadline = _deadline(timeout)
    try:
        key = _key(key_path) if key_path is not None else None
        with _staging(target) as (work, parent_fd, final):
            database = work / "store.sqlite3"
            _copy_database(store, database, deadline, _progress)
            inventory = _verify_store(database, deadline)
            database_hash, database_bytes = _hash_file(database, deadline)
            manifest = {"format": "continuity-checkpoint-backup", "version": 1,
                        "created_utc": utcnow(), "database": {"name": "store.sqlite3",
                        "bytes": database_bytes, "sha256": database_hash}, "store": inventory}
            archive = work / "archive.zip"
            _archive(database, archive, manifest)
            _unpack(archive, None, deadline, expected_store=inventory)
            archive_hash, archive_bytes = _hash_file(archive, deadline)
            if archive_bytes > MAX_ARCHIVE_BYTES:
                raise CheckpointError("Backup archive exceeds the supported size limit")
            ready = archive
            if key is not None:
                ready = work / "encrypted.ccbk"
                _encrypt(archive, ready, key, deadline)
                readback = _DigestWriter()
                with _regular(ready, maximum=MAX_BACKUP_BYTES) as (handle, info):
                    _decrypt(handle, info.st_size, readback, key, deadline)
                if readback.checksum.hexdigest() != archive_hash or readback.size != archive_bytes:
                    raise CheckpointError("Encrypted backup failed authenticated readback")
            backup_hash, backup_bytes = _hash_file(ready, deadline)
            _check_time(deadline)
            _publish(ready, parent_fd, final)
            return {"exported": True, "verified": True, "target": str(final), "encrypted": key is not None,
                    "backup_sha256": backup_hash, "backup_bytes": backup_bytes,
                    "database_sha256": database_hash, "database_bytes": database_bytes,
                    "manifest": manifest, "store_id": inventory["store_id"],
                    "logical_sha256": inventory["logical_sha256"],
                    "high_water_marks": inventory["high_water_marks"],
                    "failure_domain": "destination filesystem; off-host placement not established"}
    except (OSError, sqlite3.Error) as exc:
        raise CheckpointError(f"Backup export failed: {exc}") from exc


def verify_backup(path, *, key_path=None, timeout=30.0):
    """Authenticate/decode a backup and verify all store records without publishing."""
    deadline = _deadline(timeout)
    try:
        with tempfile.TemporaryDirectory(prefix="continuity-backup-check-") as directory:
            return _read_backup(path, Path(directory), key_path, deadline)
    except (OSError, sqlite3.Error) as exc:
        raise CheckpointError(f"Backup verification failed: {exc}") from exc


def import_backup(path, target, *, key_path=None, timeout=30.0):
    """Restore the complete backed-up store at a new path without overwriting."""
    deadline = _deadline(timeout)
    try:
        with _staging(target) as (work, parent_fd, final):
            receipt = _read_backup(path, work, key_path, deadline)
            _check_time(deadline)
            _publish(work / "store.sqlite3", parent_fd, final)
            return {**receipt, "imported": True, "target": str(final)}
    except (OSError, sqlite3.Error) as exc:
        raise CheckpointError(f"Backup import failed: {exc}") from exc
