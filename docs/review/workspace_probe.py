#!/usr/bin/env python3
"""Disposable workspace continuity probe; not a hosted-product reproduction.

Copyright (c) 2026 Joshua Seyi Ibitoye (jsibitoye). All rights reserved.
Independent review aid developed with ChatGPT assistance. Python 3.9+;
standard library only. Seed/observe use no network, credentials, recursive
scan or deletion; self-tests modify only their disposable temporary fixtures.
Use only a disposable, single-writer workspace. Save seed output separately;
observe never restores or recreates anything. Do not infer storage identity
or a backend defect from paths, timestamps, hashes or this probe alone.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import unittest
import uuid

LIMIT = 4096
SCHEMA = "continuity-workspace-probe/v1"


def utc_now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical_json(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def validate(run_id, revision):
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("run-id must be 32 lowercase hexadecimal characters")
    if type(revision) is not int or revision not in (1, 2):
        raise ValueError("revision must be 1 or 2")


def expected_files(run_id, revision):
    validate(run_id, revision)
    return {
        "payload.txt": f"synthetic continuity canary {run_id}\n".encode(),
        "requirements.json": canonical_json({
            "run_id": run_id, "revision": revision,
            "objective": "Preserve this synthetic workspace and its latest requirements.",
            "supersedes": None if revision == 1 else 1,
            "constraint": "Use synthetic files only" if revision == 1 else "Use synthetic files only; do not recreate missing canaries",
        }),
        "pending.json": canonical_json({
            "run_id": run_id, "revision": revision,
            "pending": ["read-only verification of all three canaries"],
        }),
    }


def root_path(workspace):
    # Do not resolve a missing path or silently substitute a different root.
    return Path(os.path.abspath(os.fspath(workspace)))


def directory_state(path):
    try:
        s = path.lstat()
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        return "unreadable:" + type(exc).__name__
    if stat.S_ISLNK(s.st_mode):
        return "symlink_rejected"
    return "directory" if stat.S_ISDIR(s.st_mode) else "not_directory"


def marker_dir(root, run_id):
    validate(run_id, 1)
    return root / ("continuity-probe-" + run_id)


def inspect_file(path, expected):
    result = {"expected_bytes": len(expected), "expected_sha256": digest(expected)}
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            return {**result, "status": "nonregular_rejected"}
        if before.st_size > LIMIT:
            return {**result, "status": "oversize_rejected", "observed_bytes": before.st_size}
        # O_NOFOLLOW when supported; Windows and other platforms use the lstat
        # checks. This is a non-adversarial, single-writer diagnostic, not a sandbox.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                return {**result, "status": "changed_during_read"}
            data = handle.read(LIMIT + 1)
            after = os.fstat(handle.fileno())
        if (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns) or len(data) != after.st_size:
            return {**result, "status": "changed_during_read"}
        if len(data) > LIMIT:
            return {**result, "status": "oversize_rejected"}
        # A final pathname check detects ordinary replacement during reading.
        current = path.lstat()
        if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            return {**result, "status": "changed_during_read"}
        return {**result, "observed_bytes": len(data), "observed_sha256": digest(data),
                "status": "match" if data == expected else "mismatch"}
    except FileNotFoundError:
        return {**result, "status": "missing"}
    except OSError as exc:
        return {**result, "status": "unreadable", "error_type": type(exc).__name__}


def observe(workspace, run_id, revision, expected_workspace=None):
    expected = expected_files(run_id, revision)
    root = root_path(workspace)
    root_state = directory_state(root)
    marker = marker_dir(root, run_id)
    marker_state = directory_state(marker) if root_state == "directory" else "not_inspected"
    files = {name: inspect_file(marker / name, content) if marker_state == "directory" else
             {"status": "not_inspected", "expected_bytes": len(content), "expected_sha256": digest(content)}
             for name, content in expected.items()}
    matches = all(f["status"] == "match" for f in files.values())
    relation = "not_supplied" if expected_workspace is None else (
        "same_path_text" if os.path.normcase(str(root)) == os.path.normcase(str(root_path(expected_workspace))) else "different_path_text")
    return {"schema": SCHEMA, "observed_at_utc": utc_now(), "run_id": run_id,
            "expected_revision": revision, "workspace": str(root), "root_path_relation": relation,
            "workspace_state": root_state, "canary_directory_state": marker_state,
            "files": files, "all_expected_bytes_match": matches}


def seed(workspace, run_id, revision):
    expected = expected_files(run_id, revision)
    root = root_path(workspace)
    if directory_state(root) != "directory":
        raise ValueError("workspace must already exist as a non-symlink directory")
    marker = marker_dir(root, run_id)
    marker.mkdir(mode=0o700, exist_ok=False)
    for name, content in expected.items():
        with (marker / name).open("xb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    return observe(root, run_id, revision, str(root))


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "workspace"
        self.root.mkdir()
        self.run = uuid.uuid4().hex
        self.marker = marker_dir(self.root, self.run)

    def test_seed_and_exact_readback(self):
        first = seed(self.root, self.run, 1)
        second = observe(self.root, self.run, 1, self.root)
        self.assertTrue(first["all_expected_bytes_match"])
        self.assertTrue(second["all_expected_bytes_match"])
        self.assertEqual(second["root_path_relation"], "same_path_text")
        self.assertEqual(first["files"], second["files"])

    def test_observe_missing_does_not_create_workspace(self):
        missing = self.root / "absent"
        result = observe(missing, self.run, 1)
        self.assertEqual(result["workspace_state"], "missing")
        self.assertFalse(missing.exists())
        self.assertFalse(result["all_expected_bytes_match"])

    def test_observe_missing_canary_does_not_create_it(self):
        result = observe(self.root, self.run, 1)
        self.assertEqual(result["canary_directory_state"], "missing")
        self.assertFalse(self.marker.exists())

    def test_missing_file_is_not_restored(self):
        seed(self.root, self.run, 1)
        p = self.marker / "pending.json"
        p.unlink()
        result = observe(self.root, self.run, 1)
        self.assertEqual(result["files"]["pending.json"]["status"], "missing")
        self.assertFalse(p.exists())
        self.assertFalse(result["all_expected_bytes_match"])

    def test_modified_file_is_not_overwritten(self):
        seed(self.root, self.run, 1)
        p = self.marker / "payload.txt"
        p.write_bytes(b"changed synthetic content")
        result = observe(self.root, self.run, 1)
        self.assertEqual(result["files"]["payload.txt"]["status"], "mismatch")
        self.assertEqual(p.read_bytes(), b"changed synthetic content")

    def test_old_revision_same_payload_is_not_latest(self):
        seed(self.root, self.run, 1)
        result = observe(self.root, self.run, 2)
        self.assertEqual(result["files"]["payload.txt"]["status"], "match")
        self.assertEqual(result["files"]["requirements.json"]["status"], "mismatch")
        self.assertEqual(result["files"]["pending.json"]["status"], "mismatch")
        self.assertFalse(result["all_expected_bytes_match"])

    def test_latest_revision_control(self):
        seed(self.root, self.run, 2)
        self.assertTrue(observe(self.root, self.run, 2)["all_expected_bytes_match"])

    def test_different_root_is_reported_even_with_matching_bytes(self):
        other = self.root / "other"
        other.mkdir()
        seed(other, self.run, 2)
        result = observe(other, self.run, 2, self.root)
        self.assertTrue(result["all_expected_bytes_match"])
        self.assertEqual(result["root_path_relation"], "different_path_text")

    def test_seed_refuses_existing_directory(self):
        seed(self.root, self.run, 1)
        with self.assertRaises(FileExistsError):
            seed(self.root, self.run, 2)
        self.assertTrue(observe(self.root, self.run, 1)["all_expected_bytes_match"])

    def test_oversize_file_is_not_hashed(self):
        seed(self.root, self.run, 1)
        p = self.marker / "payload.txt"
        p.write_bytes(b"x" * (LIMIT + 1))
        item = observe(self.root, self.run, 1)["files"]["payload.txt"]
        self.assertEqual(item["status"], "oversize_rejected")
        self.assertNotIn("observed_sha256", item)

    def test_nonregular_path_rejected(self):
        seed(self.root, self.run, 1)
        p = self.marker / "payload.txt"
        p.unlink()
        p.mkdir()
        self.assertEqual(observe(self.root, self.run, 1)["files"]["payload.txt"]["status"], "nonregular_rejected")

    def test_invalid_id_and_revision(self):
        for run, rev in [("../bad", 1), (self.run, 0), (self.run, True)]:
            with self.subTest(run=run, revision=rev), self.assertRaises(ValueError):
                observe(self.root, run, rev)

    @unittest.skipUnless(hasattr(os, "symlink"), "symlink unsupported")
    def test_symlink_canary_not_read(self):
        seed(self.root, self.run, 1)
        target = self.root / "unrelated-synthetic.txt"
        target.write_bytes(b"not a canary")
        p = self.marker / "payload.txt"
        p.unlink()
        try:
            p.symlink_to(target)
        except OSError as exc:
            self.skipTest(str(exc))
        result = observe(self.root, self.run, 1)["files"]["payload.txt"]
        self.assertEqual(result["status"], "nonregular_rejected")
        self.assertNotIn("observed_sha256", result)

    @unittest.skipUnless(hasattr(os, "symlink"), "symlink unsupported")
    def test_symlink_marker_directory_rejected(self):
        target = self.root / "other"
        target.mkdir()
        try:
            self.marker.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))
        result = observe(self.root, self.run, 1)
        self.assertEqual(result["canary_directory_state"], "symlink_rejected")
        self.assertTrue(all(x["status"] == "not_inspected" for x in result["files"].values()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("seed", "observe"):
        p = sub.add_parser(name)
        p.add_argument("--workspace", required=True)
        p.add_argument("--run-id", required=(name == "observe"))
        p.add_argument("--revision", type=int, choices=(1, 2), required=True)
        if name == "observe":
            p.add_argument("--expected-workspace")
    sub.add_parser("self-test")
    args = parser.parse_args()
    if args.command == "self-test":
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(ProbeTests)
        return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1
    try:
        if args.command == "seed":
            result = seed(args.workspace, args.run_id or uuid.uuid4().hex, args.revision)
        else:
            result = observe(args.workspace, args.run_id, args.revision, args.expected_workspace)
    except (OSError, ValueError) as exc:
        print(json.dumps({"schema": SCHEMA, "error_type": type(exc).__name__, "error": str(exc)}))
        return 2
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0 if result["all_expected_bytes_match"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
