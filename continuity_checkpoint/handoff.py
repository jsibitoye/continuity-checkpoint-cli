"""Read-only comparison of a local worktree with supplied immutable Git IDs.

The caller must authenticate those IDs separately. This observes raw tracked
file bytes and Git's owner-executable bit, not ignored data, complete POSIX
permissions, private checkpoint stores, remote storage, or future changes.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import selectors
import signal
import stat
import subprocess
import sys
import time

from .db import CheckpointError, _checked_path, canonical, utcnow
from .snapshots import (
    MAX_ENTRIES, MAX_FILE_BYTES, MAX_TOTAL_BYTES, _fingerprint,
    _open_absolute_dir, _open_dir, _relative,
)


DEFAULT_REQUIRED_PATHS = ("AGENTS.md", "CONTINUE_HERE.md", "CONTINUATION_STATE.json")
MAX_GIT_OUTPUT_BYTES = 16 * 1024 * 1024
MAX_REPORT_BYTES = 8 * 1024 * 1024
MAX_COMMIT_BYTES = 1024 * 1024
MAX_FINDINGS = 200
TIMEOUT_SECONDS = 30.0


def _oid(value, length=None):
    return (type(value) is str and len(value) in ((length,) if length else (40, 64))
            and re.fullmatch(r"[0-9a-f]+", value) is not None)


def _path(value):
    if type(value) is not str:
        raise CheckpointError("Handoff paths must be relative UTF-8 file names")
    _relative(value)
    if len(value.encode("utf-8")) > 4096 or any(p.casefold() == ".git" for p in value.split("/")):
        raise CheckpointError("Unsupported handoff path")
    return value


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CheckpointError("Handoff observation exceeded its cooperative time limit")
    return remaining


def _git(workspace, args, deadline, *, limit=MAX_GIT_OUTPUT_BYTES):
    """Bound pipes and runtime; never refresh indexes, run filters or fetch."""
    environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    environment.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1",
                       GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
                       GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    command = ["git", "--no-optional-locks", "--no-replace-objects",
               "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
               "-C", str(workspace), *args]
    process = None
    try:
        _remaining(deadline)
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=environment, start_new_session=True)
        output, consumed = bytearray(), 0
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, True)
            selector.register(process.stderr, selectors.EVENT_READ, False)
            while selector.get_map():
                for key, _ in selector.select(min(_remaining(deadline), 0.25)):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    consumed += len(chunk)
                    if consumed > limit:
                        raise CheckpointError("Git handoff metadata exceeds its bounded output limit")
                    if key.data:
                        output.extend(chunk)
        if process.wait(timeout=_remaining(deadline)):
            # Git diagnostics may contain configured remote URLs. Do not expose
            # them; the operation and failure are enough to fail this guard.
            raise CheckpointError(f"Cannot read required local Git data using {args[0]}")
        return bytes(output)
    except FileNotFoundError as exc:
        raise CheckpointError("Handoff checking requires the Git executable") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckpointError("Git handoff observation could not complete") from exc
    finally:
        if process is not None:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
            process.stdout.close()
            process.stderr.close()


def _text(payload):
    try:
        return payload.decode("utf-8").rstrip("\n")
    except UnicodeError as exc:
        raise CheckpointError("Git handoff metadata must use valid UTF-8") from exc


def _records(payload):
    if payload and not payload.endswith(b"\0"):
        raise CheckpointError("Git handoff record is truncated")
    records = payload[:-1].split(b"\0") if payload else []
    if len(records) > MAX_ENTRIES:
        raise CheckpointError(f"Handoff exceeds {MAX_ENTRIES} entries")
    return records


def _tree_entries(payload, oid_length):
    entries, total = {}, 0
    for raw in _records(payload):
        try:
            header, raw_path = raw.split(b"\t", 1)
            mode, kind, oid, size = header.decode("ascii").split()
            path = _path(raw_path.decode("utf-8"))
            if mode not in ("100644", "100755") or kind != "blob":
                raise CheckpointError("Handoff supports regular Git files only; no symlinks or submodules")
            size = int(size)
        except (ValueError, UnicodeError) as exc:
            raise CheckpointError("Git tree contains unsupported or missing data") from exc
        if path in entries or not _oid(oid, oid_length) or not 0 <= size <= MAX_FILE_BYTES:
            raise CheckpointError("Git tree has duplicate paths, invalid objects or an oversized file")
        total += size
        if total > MAX_TOTAL_BYTES:
            raise CheckpointError("Tracked handoff data exceeds the supported total size")
        entries[path] = {"git_mode": mode, "git_blob": oid, "bytes": size}
    return entries


def _index_entries(payload, oid_length):
    entries, unmerged = {}, set()
    for raw in _records(payload):
        try:
            header, raw_path = raw.split(b"\t", 1)
            mode, oid, stage = header.decode("ascii").split()
            path = _path(raw_path.decode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise CheckpointError("Git index contains unsupported data") from exc
        if mode not in ("100644", "100755") or not _oid(oid, oid_length) or stage not in ("0", "1", "2", "3"):
            raise CheckpointError("Git index has an unsupported mode, object or stage")
        if stage != "0":
            unmerged.add(path)
        elif path in entries:
            raise CheckpointError("Git index contains duplicate stage-zero paths")
        else:
            entries[path] = (mode, oid)
    return entries, unmerged


def _object_hash(kind, payload, algorithm):
    return hashlib.new(algorithm, kind.encode("ascii") + b" " +
                       str(len(payload)).encode("ascii") + b"\0" + payload).hexdigest()


def _tree_hash(entries, algorithm):
    """Rebuild the tree ID, so coherent but misnamed Git trees cannot pass."""
    root = {}
    for path, entry in entries.items():
        node = root
        parts = path.split("/")
        for part in parts[:-1]:
            child = node.setdefault(part, {})
            if not isinstance(child, dict):
                raise CheckpointError("Git tree has conflicting file and directory paths")
            node = child
        if parts[-1] in node:
            raise CheckpointError("Git tree contains conflicting paths")
        node[parts[-1]] = (entry["git_mode"], entry["git_blob"])

    def encode(node):
        output = bytearray()
        for name, value in sorted(node.items(), key=lambda item:
                                  item[0].encode("utf-8") + (b"/" if isinstance(item[1], dict) else b"")):
            mode, oid = ("40000", encode(value)) if isinstance(value, dict) else value
            output.extend(mode.encode("ascii") + b" " + name.encode("utf-8") + b"\0" + bytes.fromhex(oid))
        return _object_hash("tree", bytes(output), algorithm)
    return encode(root)


def _file(root_fd, path, algorithm, deadline):
    parts = path.split("/")
    parent = _open_dir(root_fd, parts[:-1])
    fd = None
    try:
        before = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode):
            raise CheckpointError(f"Tracked handoff path must be a regular file: {path}")
        if not 0 <= before.st_size <= MAX_FILE_BYTES:
            raise CheckpointError("Tracked handoff file exceeds the supported size")
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        if _fingerprint(before) != _fingerprint(os.fstat(fd)):
            raise CheckpointError("Tracked file changed before handoff observation")
        sha256 = hashlib.sha256()
        blob = hashlib.new(algorithm, b"blob " + str(before.st_size).encode("ascii") + b"\0")
        size = 0
        while True:
            _remaining(deadline)
            chunk = os.read(fd, min(1024 * 1024, MAX_FILE_BYTES + 1 - size))
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_FILE_BYTES:
                raise CheckpointError("Tracked handoff file grew beyond the supported size")
            sha256.update(chunk)
            blob.update(chunk)
        if (size != before.st_size or _fingerprint(before) != _fingerprint(os.fstat(fd))
                or _fingerprint(before) != _fingerprint(os.stat(parts[-1], dir_fd=parent, follow_symlinks=False))):
            raise CheckpointError("Tracked file changed during handoff observation")
        return {"path": path, "git_mode": "100755" if before.st_mode & stat.S_IXUSR else "100644",
                "git_blob": blob.hexdigest(), "bytes": size, "sha256": sha256.hexdigest()}, _fingerprint(before)
    finally:
        if fd is not None:
            os.close(fd)
        os.close(parent)


def check_handoff(workspace, expected_commit, expected_tree, required_paths=None):
    """Compare raw local files/index/HEAD; supplied IDs are not authenticated.

    Ordinary mismatches return passed=False. Unsupported/malformed data, missing
    Git objects, read failures and exceeded bounds raise CheckpointError. Writers
    are not frozen: before/after checks detect observed changes, not future ones.
    """
    if not sys.platform.startswith("linux"):
        raise CheckpointError("Handoff checking supports Linux local worktrees")
    if not _oid(expected_commit) or not _oid(expected_tree) or len(expected_commit) != len(expected_tree):
        raise CheckpointError("Expected commit and tree must be full lowercase Git object IDs")
    required = list(DEFAULT_REQUIRED_PATHS) if required_paths is None else required_paths
    if type(required) not in (list, tuple) or len(required) > 100:
        raise CheckpointError("Required handoff paths must be a list of at most 100 file names")
    required = sorted(set(_path(value) for value in required))
    try:
        workspace = _checked_path(workspace)
        if any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in str(workspace)):
            raise CheckpointError("Workspace path contains unsupported characters")
        root_fd = _open_absolute_dir(workspace)
    except (OSError, TypeError, ValueError) as exc:
        raise CheckpointError("Handoff workspace must be an existing directory without symlinks") from exc
    deadline = time.monotonic() + TIMEOUT_SECONDS
    findings, finding_count = [], 0

    def finding(code, path=None):
        nonlocal finding_count
        finding_count += 1
        if len(findings) < MAX_FINDINGS:
            findings.append({"code": code, **({"path": path} if path is not None else {})})

    def metadata():
        head = _text(_git(workspace, ["rev-parse", "--verify", "HEAD"], deadline))
        index = _git(workspace, ["ls-files", "--stage", "--full-name", "-z"], deadline)
        others = _git(workspace, ["ls-files", "--others", "--exclude-standard", "--full-name", "-z"], deadline)
        return head, index, others

    try:
        root_identity = os.fstat(root_fd)
        top = _text(_git(workspace, ["rev-parse", "--show-toplevel"], deadline))
        if top != str(workspace):
            raise CheckpointError("Handoff workspace must be the Git worktree root")
        algorithm = _text(_git(workspace, ["rev-parse", "--show-object-format"], deadline))
        if algorithm not in ("sha1", "sha256") or len(expected_commit) != (40 if algorithm == "sha1" else 64):
            raise CheckpointError("Supplied object IDs do not match the repository object format")
        before = metadata()
        head, index_raw, others_raw = before
        if not _oid(head, len(expected_commit)):
            raise CheckpointError("Git HEAD does not identify a supported commit")
        actual_tree = _text(_git(workspace, ["rev-parse", "--verify", "HEAD^{tree}"], deadline))
        commit = _git(workspace, ["cat-file", "commit", expected_commit], deadline, limit=MAX_COMMIT_BYTES)
        if _object_hash("commit", commit, algorithm) != expected_commit:
            raise CheckpointError("Git commit contents do not match the supplied immutable ID")
        first = commit.split(b"\n", 1)[0]
        if not first.startswith(b"tree ") or not _oid(_text(first[5:]), len(expected_tree)):
            raise CheckpointError("Expected Git commit has an invalid tree header")
        commit_tree = _text(first[5:])
        if head != expected_commit:
            finding("head_commit_mismatch")
        if commit_tree != expected_tree:
            finding("expected_commit_tree_mismatch")
        if actual_tree != expected_tree:
            finding("head_tree_mismatch")
        entries = _tree_entries(_git(workspace, ["ls-tree", "-r", "-l", "-z", "--full-tree", expected_tree], deadline), len(expected_tree))
        if _tree_hash(entries, algorithm) != expected_tree:
            raise CheckpointError("Git tree contents do not match the supplied ID or use unsupported empty trees")
        index, unmerged = _index_entries(index_raw, len(expected_tree))
        expected_index = {path: (entry["git_mode"], entry["git_blob"]) for path, entry in entries.items()}
        index_matches = not unmerged and index == expected_index
        for path in sorted(unmerged):
            finding("unmerged_index", path)
        for path in sorted(index.keys() | expected_index.keys()):
            if index.get(path) != expected_index.get(path):
                finding("index_entry_mismatch", path)
        untracked = sorted(_path(raw.decode("utf-8")) for raw in _records(others_raw))
        for path in untracked:
            finding("nonignored_untracked_path", path)
        for path in required:
            if path not in entries:
                finding("required_path_not_in_commit", path)
        files, fingerprints, total = [], {}, 0
        for path, expected in sorted(entries.items()):
            try:
                observed, fingerprint = _file(root_fd, path, algorithm, deadline)
            except FileNotFoundError:
                finding("tracked_file_missing", path)
                continue
            total += observed["bytes"]
            if total > MAX_TOTAL_BYTES:
                raise CheckpointError("Observed handoff data exceeds the supported total size")
            if observed["git_blob"] != expected["git_blob"] or observed["bytes"] != expected["bytes"]:
                finding("tracked_content_mismatch", path)
            if observed["git_mode"] != expected["git_mode"]:
                finding("tracked_executable_mode_mismatch", path)
            observed["matches_expected"] = all(observed[key] == expected[key] for key in ("git_blob", "git_mode", "bytes"))
            files.append(observed)
            fingerprints[path] = fingerprint
        if metadata() != before:
            finding("repository_changed_during_check")
        current_root = os.stat(workspace, follow_symlinks=False)
        if (current_root.st_dev, current_root.st_ino) != (root_identity.st_dev, root_identity.st_ino):
            finding("workspace_replaced_during_check")
        for path, fingerprint in fingerprints.items():
            parts = path.split("/")
            try:
                parent = _open_dir(root_fd, parts[:-1])
                try:
                    current = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                finally:
                    os.close(parent)
                if _fingerprint(current) != fingerprint:
                    finding("tracked_file_changed_during_check", path)
            except FileNotFoundError:
                finding("tracked_file_changed_during_check", path)
        result = {
            "format_version": 1, "observed_utc": utcnow(), "workspace": str(workspace),
            "passed": finding_count == 0,
            "local_worktree_matches_supplied_git_identity": finding_count == 0,
            "expected": {"commit": expected_commit, "tree": expected_tree},
            "observed": {"head_commit": head, "head_tree": actual_tree, "object_format": algorithm},
            "index_matches_expected_tree": index_matches, "required_paths": required,
            "findings": findings, "finding_count": finding_count,
            "findings_truncated": finding_count > len(findings),
            "source_manifest": {"files": files, "file_count": len(entries),
                                "observed_file_count": len(files), "total_bytes": total,
                                "complete": len(files) == len(entries),
                                "sha256": hashlib.sha256(canonical(files).encode("utf-8")).hexdigest()},
            "nonignored_untracked_count": len(untracked), "ignored_files_checked": False,
            "remote_verification_performed": False, "private_store_state_checked": False,
            "limits": {"files": MAX_ENTRIES, "file_bytes": MAX_FILE_BYTES,
                       "total_bytes": MAX_TOTAL_BYTES, "cooperative_timeout_seconds": TIMEOUT_SECONDS},
            "scope": "Raw tracked bytes, Git owner-executable mode, HEAD and index observed locally. "
                     "Caller-supplied IDs are not authenticated here. Ignored files, arbitrary POSIX "
                     "permissions, private/latest external state and remote durability are outside this check. "
                     "Writers are not frozen; changes after observation remain possible.",
        }
        if len(canonical(result).encode("utf-8")) > MAX_REPORT_BYTES:
            raise CheckpointError("Handoff report exceeds its supported size")
        _remaining(deadline)
        return result
    except (OSError, UnicodeError, ValueError) as exc:
        raise CheckpointError("Handoff filesystem or Git data is unsupported or unreadable") from exc
    finally:
        os.close(root_fd)
