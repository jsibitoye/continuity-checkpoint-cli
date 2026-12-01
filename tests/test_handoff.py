"""Handoff checks use only disposable Git repositories and synthetic files."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zlib

from continuity_checkpoint.db import CheckpointError
from continuity_checkpoint.handoff import check_handoff


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="continuity-handoff-test-")
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name) / "work"
        self.workspace.mkdir()
        self.git("init", "--initial-branch=main", "--template=")
        self.files = {
            "AGENTS.md": b"Read the continuation before editing.\n",
            "CONTINUE_HERE.md": b"Keep the approved login layout.\n",
            "CONTINUATION_STATE.json": b'{"goal":"Preserve approved layout"}\n',
            "src/login.txt": b"approved layout\n",
            "src/run.sh": b"#!/bin/sh\nexit 0\n",
            "src.txt": b"Sorting puts this before the src directory.\n",
            ".gitignore": b"*.cache\n",
        }
        for name, payload in self.files.items():
            path = self.workspace / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
        (self.workspace / "src/run.sh").chmod(0o755)
        self.commit()

    def git(self, *args, input=None, expected=0):
        environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
             "-c", "user.name=Continuity Fixture", "-c", "user.email=fixture@example.invalid", *args],
            cwd=self.workspace, env=environment, input=input, capture_output=True, timeout=5,
        )
        self.assertEqual(result.returncode, expected, result.stderr.decode("utf-8", "replace"))
        return result.stdout.decode("utf-8").strip()

    def commit(self):
        self.git("add", "--all")
        self.git("commit", "-m", "Synthetic handoff")
        self.head = self.git("rev-parse", "HEAD")
        self.tree = self.git("rev-parse", "HEAD^{tree}")

    def check(self, **kwargs):
        return check_handoff(self.workspace, self.head, self.tree, **kwargs)

    def codes(self, result):
        return {item["code"] for item in result["findings"]}

    def test_exact_bytes_modes_and_manifest_without_writes_or_remote_claim(self):
        index = self.workspace / ".git/index"
        before = index.read_bytes()
        result = self.check()
        self.assertTrue(result["passed"], result)
        self.assertTrue(result["local_worktree_matches_supplied_git_identity"])
        self.assertTrue(result["index_matches_expected_tree"])
        self.assertFalse(result["remote_verification_performed"])
        self.assertFalse(result["private_store_state_checked"])
        self.assertEqual(result["source_manifest"]["file_count"], len(self.files))
        manifest = {item["path"]: item for item in result["source_manifest"]["files"]}
        for name, payload in self.files.items():
            self.assertEqual(manifest[name]["sha256"], hashlib.sha256(payload).hexdigest())
            self.assertEqual(manifest[name]["bytes"], len(payload))
            self.assertTrue(manifest[name]["matches_expected"])
        self.assertEqual(manifest["src/run.sh"]["git_mode"], "100755")
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(self.git("status", "--porcelain"), "")
        json.dumps(result, allow_nan=False)

    def test_stale_commit_wrong_tree_and_newer_continuation_are_rejected(self):
        previous_head, previous_tree = self.head, self.tree
        (self.workspace / "CONTINUATION_STATE.json").write_text('{"goal":"New requirement"}\n')
        dirty = self.check()
        self.assertIn("tracked_content_mismatch", self.codes(dirty))
        self.assertFalse(dirty["passed"])
        self.commit()
        stale = check_handoff(self.workspace, previous_head, previous_tree)
        self.assertFalse(stale["passed"])
        self.assertIn("head_commit_mismatch", self.codes(stale))
        wrong_tree = check_handoff(self.workspace, self.head, previous_tree)
        self.assertIn("expected_commit_tree_mismatch", self.codes(wrong_tree))

    def test_staged_changes_detected_even_when_working_bytes_match_commit(self):
        path = self.workspace / "src/login.txt"
        path.write_text("staged unpublished layout\n")
        self.git("add", "src/login.txt")
        path.write_bytes(self.files["src/login.txt"])
        result = self.check()
        self.assertFalse(result["passed"])
        self.assertFalse(result["index_matches_expected_tree"])
        self.assertIn("index_entry_mismatch", self.codes(result))
        self.assertNotIn("tracked_content_mismatch", self.codes(result))

    def test_untracked_is_rejected_and_ignored_scope_is_explicit(self):
        (self.workspace / "generated.cache").write_text("Ignored, not preserved by this check")
        ignored = self.check()
        self.assertTrue(ignored["passed"])
        self.assertFalse(ignored["ignored_files_checked"])
        (self.workspace / "unpublished.txt").write_text("Work not in the supplied commit")
        result = self.check()
        self.assertFalse(result["passed"])
        self.assertIn("nonignored_untracked_path", self.codes(result))
        self.assertEqual(result["nonignored_untracked_count"], 1)

    def test_owner_executable_bit_checked_even_when_git_filemode_is_disabled(self):
        self.git("config", "core.filemode", "false")
        (self.workspace / "src/run.sh").chmod(0o644)
        self.assertEqual(self.git("status", "--porcelain"), "")
        result = self.check()
        self.assertFalse(result["passed"])
        self.assertIn("tracked_executable_mode_mismatch", self.codes(result))

    def test_required_files_must_be_committed_and_present(self):
        self.git("rm", "CONTINUE_HERE.md")
        self.commit()
        result = self.check()
        self.assertIn("required_path_not_in_commit", self.codes(result))
        self.assertTrue(self.check(required_paths=[])["passed"])
        (self.workspace / "required.cache").write_text("Present but ignored")
        self.assertIn("required_path_not_in_commit", self.codes(self.check(required_paths=["required.cache"])))
        (self.workspace / "AGENTS.md").unlink()
        missing = self.check()
        self.assertIn("tracked_file_missing", self.codes(missing))
        self.assertFalse(missing["source_manifest"]["complete"])

    def test_skip_worktree_and_assume_unchanged_cannot_hide_modified_bytes(self):
        path = self.workspace / "src/login.txt"
        for flag, undo in (("--skip-worktree", "--no-skip-worktree"),
                           ("--assume-unchanged", "--no-assume-unchanged")):
            with self.subTest(flag=flag):
                self.git("update-index", flag, "src/login.txt")
                path.write_text("hidden unpublished layout\n")
                self.assertEqual(self.git("status", "--porcelain"), "")
                result = self.check()
                self.assertFalse(result["passed"])
                self.assertIn("tracked_content_mismatch", self.codes(result))
                path.write_bytes(self.files["src/login.txt"])
                self.git("update-index", undo, "src/login.txt")

    def test_raw_line_endings_are_not_hidden_by_clean_filters(self):
        (self.workspace / ".gitattributes").write_text("src/login.txt text eol=lf\n")
        self.commit()
        (self.workspace / "src/login.txt").write_bytes(b"approved layout\r\n")
        self.assertEqual(self.git("diff", "--", "src/login.txt"), "")
        self.assertIn("tracked_content_mismatch", self.codes(self.check()))

    def test_tracked_symlink_parent_symlink_and_gitlink_fail_closed(self):
        path = self.workspace / "src/login.txt"
        path.unlink()
        path.symlink_to(self.workspace / "CONTINUE_HERE.md")
        with self.assertRaises(CheckpointError):
            self.check()
        self.git("add", "src/login.txt")
        self.git("commit", "-m", "Unsupported symlink fixture")
        linked_head, linked_tree = self.git("rev-parse", "HEAD"), self.git("rev-parse", "HEAD^{tree}")
        with self.assertRaises(CheckpointError):
            check_handoff(self.workspace, linked_head, linked_tree)
        self.git("reset", "--hard", self.head)  # This disposable fixture only.
        outside = self.workspace.parent / "retained-src"
        (self.workspace / "src").rename(outside)
        (self.workspace / "src").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(CheckpointError):
            self.check()
        (self.workspace / "src").unlink()
        outside.rename(self.workspace / "src")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.head},submodule")
        with self.assertRaises(CheckpointError):
            self.check()

    def test_unmerged_index_never_passes(self):
        oid = self.git("rev-parse", "HEAD:src/login.txt")
        self.git("update-index", "--index-info", input=(
            f"0 {'0' * 40}\tsrc/login.txt\n"
            f"100644 {oid} 1\tsrc/login.txt\n"
            f"100644 {oid} 2\tsrc/login.txt\n"
            f"100644 {oid} 3\tsrc/login.txt\n"
        ).encode())
        result = self.check()
        self.assertFalse(result["passed"])
        self.assertIn("unmerged_index", self.codes(result))

    def test_replacement_refs_and_inherited_git_redirection_do_not_change_identity(self):
        old_head, old_tree = self.head, self.tree
        (self.workspace / "src/login.txt").write_text("replacement commit content\n")
        self.commit()
        replacement = self.head
        self.git("reset", "--hard", old_head)
        self.git("replace", old_head, replacement)
        self.assertNotEqual(self.git("rev-parse", "HEAD^{tree}"), old_tree)
        with patch.dict(os.environ, {"GIT_DIR": "/does-not-exist", "GIT_INDEX_FILE": "/does-not-exist", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.worktree", "GIT_CONFIG_VALUE_0": "/does-not-exist"}):
            result = check_handoff(self.workspace, old_head, old_tree)
        self.assertTrue(result["passed"], result)

    def test_misnamed_loose_commit_contents_are_not_accepted(self):
        path = self.workspace / ".git/objects" / self.head[:2] / self.head[2:]
        payload = zlib.decompress(path.read_bytes())
        self.assertIn(b"Synthetic handoff", payload)
        path.chmod(0o600)
        path.write_bytes(zlib.compress(payload.replace(b"Synthetic handoff", b"Different handoff")))
        # Git versions may themselves reject the corrupt commit before the
        # guard's explicit rehash; either failure must remain fail-closed.
        with self.assertRaises(CheckpointError):
            self.check()

    def test_invalid_inputs_missing_git_objects_and_bounds_fail_cleanly(self):
        for commit, tree in (("main", self.tree), (self.head[:8], self.tree), (True, self.tree), (self.head, "HEAD^{tree}")):
            with self.subTest(commit=commit, tree=tree), self.assertRaises(CheckpointError):
                check_handoff(self.workspace, commit, tree)
        for required in ("AGENTS.md", ["../outside"], [".git/config"], [None], ["bad\nname"]):
            with self.subTest(required=required), self.assertRaises(CheckpointError):
                self.check(required_paths=required)
        with self.assertRaises(CheckpointError):
            check_handoff(self.workspace, "0" * 40, self.tree)
        with patch("continuity_checkpoint.handoff.MAX_FILE_BYTES", 8), self.assertRaises(CheckpointError):
            self.check()
        with patch("continuity_checkpoint.handoff.MAX_ENTRIES", 2), self.assertRaises(CheckpointError):
            self.check()
        with patch("continuity_checkpoint.handoff.TIMEOUT_SECONDS", 0), self.assertRaises(CheckpointError):
            self.check()
        with patch("continuity_checkpoint.handoff.subprocess.Popen", side_effect=FileNotFoundError), self.assertRaisesRegex(CheckpointError, "Git executable"):
            self.check()


if __name__ == "__main__":
    unittest.main()
