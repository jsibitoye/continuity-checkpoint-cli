"""Verified, explicit-include snapshots for trusted Linux workspaces.

This is a byte-preservation prototype, not a concurrent-filesystem snapshot or
an authenticated archive format. See docs/snapshot_notes.md for boundaries.
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import uuid

from .db import CheckpointError, canonical, digest, utcnow
from .ledger import load_state


MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_TOTAL_BYTES = 256 * 1024 * 1024
MAX_ENTRIES = 10_000
_HASH = re.compile(r"[0-9a-f]{64}\Z")


class SnapshotChanged(CheckpointError):
    """The source changed during capture; retry after a quiet interval."""


def _linux():
    if not sys.platform.startswith("linux"):
        raise CheckpointError("Snapshot capture and restore require Linux in version 0.1.")


def _relative(value):
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        raise CheckpointError("Use nonempty, portable relative paths with '/' separators.")
    if any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value):
        raise CheckpointError("Control characters and invalid Unicode are not supported in paths.")
    parts = value.split("/")
    if any(p in ("", ".", "..") for p in parts) or PurePosixPath(value).is_absolute():
        raise CheckpointError(f"Unsafe or noncanonical relative path: {value!r}")
    if len(parts) > 64 or any(len(p.encode("utf-8")) > 255 for p in parts):
        raise CheckpointError("Paths exceed the prototype's 64-component/255-byte-name limit.")
    return value


def _absolute(value):
    try:
        return Path(os.path.abspath(os.fspath(value)))
    except (TypeError, ValueError) as exc:
        raise CheckpointError("Invalid filesystem path.") from exc


def _open_dir(root_fd, parts):
    """Open every component separately so an intermediate symlink is rejected."""
    fd = os.dup(root_fd)
    try:
        for part in parts:
            new_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = new_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_absolute_dir(path):
    root = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        return _open_dir(root, path.parts[1:])
    finally:
        os.close(root)


def _fingerprint(s):
    return (s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def _inventory(root_fd, includes, *, capture):
    records, contents = {}, {}
    total = 0

    def remember(path, s):
        records[path] = _fingerprint(s)
        if len(records) > MAX_ENTRIES:
            raise CheckpointError(f"Snapshot exceeds {MAX_ENTRIES} entries.")

    def visit(path):
        nonlocal total
        _relative(path)
        if path in records:
            return
        parts = path.split("/")
        parent_fd = _open_dir(root_fd, parts[:-1])
        try:
            before = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
            if stat.S_ISDIR(before.st_mode):
                fd = os.open(parts[-1], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                             dir_fd=parent_fd)
                try:
                    if _fingerprint(before) != _fingerprint(os.fstat(fd)):
                        raise SnapshotChanged(f"Directory changed during capture: {path}")
                    remember(path, before)
                    for name in sorted(os.listdir(fd)):
                        visit(path + "/" + name)
                    if _fingerprint(before) != _fingerprint(os.fstat(fd)):
                        raise SnapshotChanged(f"Directory changed during capture: {path}")
                finally:
                    os.close(fd)
            elif stat.S_ISREG(before.st_mode):
                if before.st_size > MAX_FILE_BYTES:
                    raise CheckpointError(f"File exceeds {MAX_FILE_BYTES} bytes: {path}")
                remember(path, before)
                if capture:
                    # NONBLOCK prevents a substituted FIFO from blocking before fstat.
                    fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                 dir_fd=parent_fd)
                    try:
                        opened = os.fstat(fd)
                        if not stat.S_ISREG(opened.st_mode) or _fingerprint(before) != _fingerprint(opened):
                            raise SnapshotChanged(f"File changed during capture: {path}")
                        chunks, count = [], 0
                        while True:
                            chunk = os.read(fd, 1024 * 1024)
                            if not chunk:
                                break
                            count += len(chunk)
                            if count > MAX_FILE_BYTES or total + count > MAX_TOTAL_BYTES:
                                raise CheckpointError("Snapshot byte limit exceeded.")
                            chunks.append(chunk)
                        if _fingerprint(before) != _fingerprint(os.fstat(fd)) or count != before.st_size:
                            raise SnapshotChanged(f"File changed during capture: {path}")
                        contents[path] = b"".join(chunks)
                        total += count
                    finally:
                        os.close(fd)
            else:
                raise CheckpointError(f"Symlinks and special files are unsupported: {path}")
        finally:
            os.close(parent_fd)

    # Descendant includes do not implicitly include their siblings. Capture only
    # parent metadata, then visit the selected roots (shortest first).
    for selected in sorted(set(includes), key=lambda p: (p.count("/"), p)):
        parts = selected.split("/")
        for length in range(1, len(parts)):
            parent = "/".join(parts[:length])
            if parent not in records:
                fd = _open_dir(root_fd, parts[:length])
                try:
                    remember(parent, os.fstat(fd))
                finally:
                    os.close(fd)
        visit(selected)
    return records, contents


def create_snapshot(store, workspace, includes, *, _fault=None, deduplicate=False):
    """Publish source bytes and a state reference in one SQLite transaction."""
    _linux()
    if not isinstance(includes, (list, tuple)) or not includes:
        raise CheckpointError("Provide at least one explicit --include path.")
    includes = [_relative(p) for p in includes]
    workspace = _absolute(workspace)
    if store.path == workspace or store.path.is_relative_to(workspace):
        raise CheckpointError("The checkpoint store must be outside the protected workspace.")
    try:
        root_fd = _open_absolute_dir(workspace)
        try:
            with store.transaction() as conn:
                row = load_state(store)
                records, contents = _inventory(root_fd, includes, capture=True)
                after, _ = _inventory(root_fd, includes, capture=False)
                if records != after:
                    raise SnapshotChanged("Workspace changed during capture; retry after stopping writers.")
                store_stat = store.path.stat()
                if any((fp[0], fp[1]) == (store_stat.st_dev, store_stat.st_ino) for fp in records.values()):
                    raise CheckpointError("A selected source file is a hard link to the checkpoint store.")
                files = []
                directories = []
                for path in sorted(records):
                    fp = records[path]
                    if stat.S_ISDIR(fp[2]):
                        directories.append(path)
                        continue
                    data = contents[path]
                    sha = digest(data)
                    old = conn.execute("SELECT size, data FROM blobs WHERE sha256=?", (sha,)).fetchone()
                    if old is not None:
                        if old["size"] != len(data) or bytes(old["data"]) != data:
                            raise CheckpointError("Existing content-addressed blob is inconsistent.")
                    else:
                        conn.execute("INSERT INTO blobs(sha256,size,data) VALUES(?,?,?)", (sha, len(data), data))
                    files.append({"path": path, "sha256": sha, "size": len(data), "mode": fp[2] & 0o777})
                if _fault:
                    _fault("after_blobs")
                manifest = {
                    "format_version": 1, "id": uuid.uuid4().hex, "project": store.project,
                    "store_id": store.store_id,
                    "created_utc": utcnow(), "state_revision": row["revision"],
                    "state_sha256": row["sha256"], "files": files, "directories": directories,
                    "includes": sorted(set(includes)),
                }
                if deduplicate and conn.execute("SELECT 1 FROM snapshots LIMIT 1").fetchone() is not None:
                    previous = verify_snapshot(store)["manifest"]
                    if all(previous[key] == manifest[key] for key in
                           ("project", "state_revision", "state_sha256", "files", "directories")):
                        return previous
                encoded = canonical(manifest)
                conn.execute("INSERT INTO snapshots(id,created_utc,state_revision,manifest_json,manifest_sha256) "
                             "VALUES(?,?,?,?,?)", (manifest["id"], manifest["created_utc"], row["revision"],
                                                   encoded, digest(encoded.encode("utf-8"))))
                if _fault:
                    _fault("before_commit")
            return manifest
        finally:
            os.close(root_fd)
    except OSError as exc:
        raise CheckpointError(f"Snapshot filesystem operation failed: {exc}") from exc


def _parents(path):
    parts = path.split("/")
    return ["/".join(parts[:n]) for n in range(1, len(parts))]


def _verified(store, snapshot_id):
    if snapshot_id is None:
        order = "seq" if store.schema_version >= 2 else "rowid"
        row = store.conn.execute(f"SELECT * FROM snapshots ORDER BY {order} DESC LIMIT 1").fetchone()
    else:
        row = store.conn.execute("SELECT * FROM snapshots WHERE id=?", (snapshot_id,)).fetchone()
    if row is None:
        raise CheckpointError("Snapshot not found.")
    encoded = row["manifest_json"]
    if not isinstance(encoded, str) or digest(encoded.encode("utf-8")) != row["manifest_sha256"]:
        raise CheckpointError("Snapshot manifest hash mismatch.")
    try:
        manifest = json.loads(encoded)
        if not isinstance(manifest, dict) or canonical(manifest) != encoded:
            raise ValueError("noncanonical manifest")
        if (type(manifest["format_version"]) is not int or manifest["format_version"] != 1
                or manifest["id"] != row["id"] or manifest["project"] != store.project
                or manifest["created_utc"] != row["created_utc"]
                or type(manifest["state_revision"]) is not int
                or manifest["state_revision"] != row["state_revision"]):
            raise ValueError("manifest identity/version mismatch")
        if "store_id" in manifest and manifest["store_id"] != store.store_id:
            raise ValueError("manifest belongs to a different store identity")
        if not isinstance(manifest["state_sha256"], str) or not _HASH.fullmatch(manifest["state_sha256"]):
            raise ValueError("invalid state hash")
        files, directories = manifest["files"], manifest["directories"]
        if not isinstance(files, list) or not isinstance(directories, list):
            raise ValueError("invalid file/directory list")
        if len(files) + len(directories) > MAX_ENTRIES:
            raise ValueError("entry limit exceeded")
        dir_set = set(_relative(p) for p in directories)
        if len(dir_set) != len(directories):
            raise ValueError("duplicate directories")
        file_set, contents, total = set(), {}, 0
        for entry in files:
            if not isinstance(entry, dict):
                raise ValueError("invalid file record")
            path = _relative(entry["path"])
            if path in file_set or path in dir_set:
                raise ValueError("duplicate or conflicting file path")
            file_set.add(path)
            size, mode, sha = entry["size"], entry["mode"], entry["sha256"]
            if type(size) is not int or not 0 <= size <= MAX_FILE_BYTES:
                raise ValueError("invalid file size")
            if type(mode) is not int or not 0 <= mode <= 0o777:
                raise ValueError("invalid file mode")
            if not isinstance(sha, str) or not _HASH.fullmatch(sha):
                raise ValueError("invalid file hash")
            total += size
            if total > MAX_TOTAL_BYTES:
                raise ValueError("byte limit exceeded")
            blob = store.conn.execute("SELECT size, data FROM blobs WHERE sha256=?", (sha,)).fetchone()
            if blob is None or not isinstance(blob["data"], bytes):
                raise ValueError("missing or invalid file blob")
            data = blob["data"]
            if len(data) != size or blob["size"] != size or digest(data) != sha:
                raise ValueError("file blob hash/size mismatch")
            contents[path] = data
        for path in file_set | dir_set:
            if any(parent not in dir_set for parent in _parents(path)):
                raise ValueError("missing directory or file/directory parent collision")
        state = load_state(store, manifest["state_revision"])
        if state["sha256"] != manifest["state_sha256"]:
            raise ValueError("mismatched state revision")
    except (KeyError, TypeError, ValueError, UnicodeError) as exc:
        raise CheckpointError(f"Invalid snapshot: {exc}") from exc
    return {"verified": True, "manifest": manifest, "file_count": len(files),
            "store_id": store.store_id,
            "snapshot_sequence": row["seq"] if "seq" in row.keys() else None,
            "byte_count": total, "manifest_sha256": row["manifest_sha256"]}, contents


def verify_snapshot(store, snapshot_id=None):
    """Check manifest, referenced state, all selected paths and all file bytes."""
    with store.read_transaction():
        receipt, _ = _verified(store, snapshot_id)
        return receipt


def _rename_noreplace(parent_fd, source, target):
    # os.rename() can replace an empty destination directory on Linux. There is
    # deliberately no unsafe check-then-rename fallback.
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        rename = libc.renameat2
    except (AttributeError, OSError) as exc:
        raise CheckpointError("Atomic no-overwrite restore needs libc renameat2 support.") from exc
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    result = rename(parent_fd, os.fsencode(source), parent_fd, os.fsencode(target), 1)  # RENAME_NOREPLACE
    if result != 0:
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise CheckpointError("Restore target already exists; nothing was overwritten.")
        raise CheckpointError(f"Atomic no-overwrite publication failed: {os.strerror(code)}")


def restore_snapshot(store, snapshot_id, target):
    """Restore only into a new directory; atomically publish verified staged files."""
    _linux()
    with store.read_transaction():
        receipt, contents = _verified(store, snapshot_id)
    target = _absolute(target)
    _relative(target.name)
    parent_fd = stage_fd = None
    stage_name = ".continuity-restore-" + uuid.uuid4().hex
    stage_created = published = False
    try:
        parent_fd = _open_absolute_dir(target.parent)
        try:
            os.stat(target.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise CheckpointError("Restore target already exists; choose a new path.")
        os.mkdir(stage_name, 0o700, dir_fd=parent_fd)
        stage_created = True
        stage_fd = os.open(stage_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        manifest = receipt["manifest"]
        for directory in sorted(manifest["directories"], key=lambda p: (p.count("/"), p)):
            parts = directory.split("/")
            fd = _open_dir(stage_fd, parts[:-1])
            try:
                os.mkdir(parts[-1], 0o700, dir_fd=fd)
            finally:
                os.close(fd)
        for entry in manifest["files"]:
            parts = entry["path"].split("/")
            fd = _open_dir(stage_fd, parts[:-1])
            try:
                file_fd = os.open(parts[-1], os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                  0o600, dir_fd=fd)
                with os.fdopen(file_fd, "w+b") as handle:
                    handle.write(contents[entry["path"]])
                    handle.flush()
                    os.fchmod(handle.fileno(), entry["mode"])
                    os.fsync(handle.fileno())
                    handle.seek(0)
                    written = handle.read()
                    if len(written) != entry["size"] or digest(written) != entry["sha256"]:
                        raise CheckpointError("Restored bytes failed readback verification.")
            finally:
                os.close(fd)
        for directory in sorted(manifest["directories"], key=lambda p: (-p.count("/"), p)):
            fd = _open_dir(stage_fd, directory.split("/"))
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        os.fsync(stage_fd)
        # This does not stop a hostile same-user process from renaming parents;
        # the documented operating model requires trusted parent directories.
        check_fd = _open_absolute_dir(target.parent)
        try:
            left, right = os.fstat(parent_fd), os.fstat(check_fd)
            if (left.st_dev, left.st_ino) != (right.st_dev, right.st_ino):
                raise CheckpointError("Restore parent changed before publication.")
        finally:
            os.close(check_fd)
        _rename_noreplace(parent_fd, stage_name, target.name)
        published = True
        try:
            os.fsync(parent_fd)
        except OSError as exc:
            raise CheckpointError("Restore directory was published, but parent directory sync failed; inspect target.") from exc
        return {"restored": True, "snapshot_id": manifest["id"], "target": str(target),
                "file_count": receipt["file_count"], "byte_count": receipt["byte_count"],
                "manifest_sha256": receipt["manifest_sha256"]}
    except OSError as exc:
        raise CheckpointError(f"Restore filesystem operation failed: {exc}") from exc
    finally:
        original_error = sys.exception()
        if stage_fd is not None:
            os.close(stage_fd)
        try:
            if stage_created and not published and parent_fd is not None:
                try:
                    shutil.rmtree(stage_name, dir_fd=parent_fd)
                except OSError as cleanup_error:
                    if original_error is not None:
                        original_error.add_note(f"Private staging directory cleanup also failed: {stage_name}: {cleanup_error}")
                    else:
                        raise CheckpointError(f"Private staging directory cleanup failed: {stage_name}") from cleanup_error
        finally:
            if parent_fd is not None:
                os.close(parent_fd)
