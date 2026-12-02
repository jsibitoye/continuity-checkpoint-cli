"""Pinned pilot downloads must not forward their optional API credential."""

import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.request


spec = importlib.util.spec_from_file_location(
    "independent_project_pilot",
    Path(__file__).resolve().parents[1] / "scripts/independent_project_pilot.py")
pilot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pilot)

TOKEN_ENV = "CONTINUITY_PILOT_GITHUB_TOKEN"
TOKEN = "synthetic-pilot-test-token"
API = "https://api.github.com/repos/" + pilot.PROJECT
COMMIT_URL = API + "/git/commits/" + pilot.SOURCE_COMMIT
TREE_URL = API + "/git/trees/" + pilot.SOURCE_TREE + "?recursive=1"
RAW_URL = (
    "https://raw.githubusercontent.com/" + pilot.PROJECT + "/"
    + pilot.SOURCE_COMMIT + "/can_place_MLA_task.py"
)


class PilotSourceFetchTests(unittest.TestCase):
    def request_for(self, url, token=None):
        with patch.object(
                pilot.urllib.request, "urlopen",
                return_value=io.BytesIO(b"ok")) as opened:
            self.assertEqual(
                pilot.fetch_bytes(url, github_token=token), b"ok")
        return opened.call_args.args[0]

    def test_token_is_limited_to_the_exact_two_pinned_api_urls(self):
        cases = (
            (COMMIT_URL, True),
            (TREE_URL, True),
            (RAW_URL, False),
            (COMMIT_URL.replace("https://", "http://", 1), False),
            (COMMIT_URL.replace("api.github.com", "api.github.com.example"), False),
            (COMMIT_URL.replace("api.github.com", "api.github.com@other.example"), False),
            (COMMIT_URL + "?extra=1", False),
            (API + "/git/commits/" + "0" * 40, False),
            ("https://other.example/?source=api.github.com", False),
        )
        for url, authenticated in cases:
            with self.subTest(url=url):
                request = self.request_for(url, TOKEN)
                self.assertEqual(
                    request.get_header("Authorization"),
                    "Bearer " + TOKEN if authenticated else None)
                self.assertNotIn("Authorization", request.headers)

    def test_public_reads_remain_available_without_a_token(self):
        for url in (COMMIT_URL, TREE_URL, RAW_URL):
            with self.subTest(url=url):
                request = self.request_for(url)
                self.assertFalse(request.has_header("Authorization"))

    def test_default_redirects_do_not_forward_the_token(self):
        request = self.request_for(COMMIT_URL, TOKEN)
        self.assertEqual(
            request.get_header("Authorization"), "Bearer " + TOKEN)
        handler = urllib.request.HTTPRedirectHandler()
        targets = (
            TREE_URL,
            RAW_URL,
            "https://other.example/redirect-target",
        )
        for code in (301, 302, 303, 307, 308):
            for target in targets:
                with self.subTest(code=code, target=target):
                    redirected = handler.redirect_request(
                        request, None, code, "redirect", {}, target)
                    self.assertIsNotNone(redirected)
                    self.assertFalse(redirected.has_header("Authorization"))
                    self.assertNotIn(
                        TOKEN, [value for _, value in redirected.header_items()])

    def test_acquisition_consumes_environment_token_before_source_use(self):
        contents = b"pass\n"
        filename = "fixture.py"
        blob = pilot.git_blob(contents)
        selected = {filename: (blob, len(contents))}
        manifest = {
            "format_version": 1,
            "repository": pilot.PROJECT,
            "commit": pilot.SOURCE_COMMIT,
            "tree": pilot.SOURCE_TREE,
            "files": [{
                "path": filename, "git_mode": "100644",
                "git_blob": blob, "bytes": len(contents),
            }],
        }
        raw_url = (
            "https://raw.githubusercontent.com/" + pilot.PROJECT + "/"
            + pilot.SOURCE_COMMIT + "/" + filename
        )
        observed = []

        def fetched(url, limit=2 * 1024 * 1024, *, github_token=None):
            self.assertNotIn(TOKEN_ENV, pilot.os.environ)
            observed.append((url, github_token))
            if url == COMMIT_URL:
                return json.dumps({
                    "sha": pilot.SOURCE_COMMIT,
                    "tree": {"sha": pilot.SOURCE_TREE},
                }).encode()
            if url == TREE_URL:
                return json.dumps({
                    "sha": pilot.SOURCE_TREE, "truncated": False,
                    "tree": [{
                        "path": filename, "type": "blob", "mode": "100644",
                        "sha": blob, "size": len(contents),
                    }],
                }).encode()
            self.assertEqual(url, raw_url)
            return contents

        with tempfile.TemporaryDirectory(prefix="pilot-source-test-") as directory:
            workspace = Path(directory)
            with patch.dict(pilot.os.environ, {TOKEN_ENV: TOKEN}, clear=True), \
                    patch.object(pilot, "SOURCE_FILES", selected), \
                    patch.object(pilot, "fetch_bytes", side_effect=fetched):
                result = pilot.acquire_source(manifest, workspace)
                self.assertNotIn(TOKEN_ENV, pilot.os.environ)
            self.assertEqual((workspace / filename).read_bytes(), contents)
        self.assertTrue(result["selection_verified_against_git_tree"])
        self.assertEqual(observed, [
            (COMMIT_URL, TOKEN), (TREE_URL, TOKEN), (raw_url, None),
        ])

    def test_response_size_bound_is_preserved_with_authentication(self):
        with patch.object(
                pilot.urllib.request, "urlopen",
                return_value=io.BytesIO(b"four")):
            with self.assertRaisesRegex(
                    RuntimeError, "Pinned source response exceeds the pilot limit"):
                pilot.fetch_bytes(COMMIT_URL, limit=3, github_token=TOKEN)


if __name__ == "__main__":
    unittest.main()
