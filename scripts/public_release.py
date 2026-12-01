#!/usr/bin/env python3
"""Assemble reviewed public artifacts; publish only after exact release readback.

The assemble command reads GitHub job metadata but does not publish.
The publish command never replaces an existing release asset.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tomllib
from urllib.parse import quote
import zipfile

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "jsibitoye/continuity-checkpoint-cli"
PUBLIC_ROOT = "b7be98f7440751a11165793f28b5ef8820aab401"
RELEASE_TAG = "v0.2.1-preview.1"
PYTHONS = ("3.12", "3.13", "3.14")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(*arguments):
    return subprocess.run(arguments, cwd=ROOT, check=True, capture_output=True,
                          text=True, timeout=180).stdout.strip()


def api(endpoint):
    return json.loads(run("gh", "api", "--method", "GET", "-H",
                          "X-GitHub-Api-Version: 2026-03-10", endpoint))


def read(path):
    require(path.is_file() and not path.is_symlink(), f"Expected regular file: {path.name}")
    return json.loads(path.read_text(encoding="utf-8"))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def json_bytes(value):
    return (json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()


def context():
    require(os.environ.get("GITHUB_REPOSITORY") == REPOSITORY, "Wrong public repository")
    commit = os.environ.get("GITHUB_SHA", "")
    require(re.fullmatch(r"[0-9a-f]{40}", commit), "Missing immutable source commit")
    require(run("git", "rev-parse", "HEAD") == commit, "Checkout differs from workflow commit")
    require(run("git", "rev-list", "--max-parents=0", "HEAD").splitlines() == [PUBLIC_ROOT],
            "Public source has unexpected root ancestry")
    return {"repository": REPOSITORY, "commit": commit,
            "tree": run("git", "rev-parse", "HEAD^{tree}"),
            "run_id": os.environ["GITHUB_RUN_ID"],
            "run_attempt": os.environ["GITHUB_RUN_ATTEMPT"]}


def gate_jobs(ctx):
    page = api(f"repos/{REPOSITORY}/actions/runs/{ctx['run_id']}/attempts/{ctx['run_attempt']}/jobs?per_page=100")
    jobs = page["jobs"]
    require(page["total_count"] == len(jobs) and len(jobs) < 100, "Incomplete job readback")
    names = [f"verify-python-{version}" for version in PYTHONS]
    names += ["cross-host-recovery", "pilot-producer", "pilot-recovery"]
    selected = {}
    for name in names:
        matches = [job for job in jobs if job["name"] == name]
        require(len(matches) == 1, f"Expected one job named {name}")
        job = matches[0]
        require(job["status"] == "completed" and job["conclusion"] == "success",
                f"Required job did not succeed: {name}")
        require(job["head_sha"] == ctx["commit"] and str(job["run_id"]) == ctx["run_id"],
                f"Job identity mismatch: {name}")
        require(type(job.get("runner_id")) is int and job["runner_id"] > 0,
                f"Missing assigned runner ID: {name}")
        selected[name] = {key: job.get(key) for key in
                          ("id", "name", "head_sha", "run_id", "conclusion",
                           "runner_id", "html_url", "started_at", "completed_at")}
    for first, second in (("verify-python-3.12", "cross-host-recovery"),
                          ("pilot-producer", "pilot-recovery")):
        require(selected[first]["runner_id"] != selected[second]["runner_id"],
                f"Distinct runners not corroborated: {first}, {second}")
    return {"passed": True, "basis": "Authenticated GitHub jobs API for this exact run attempt",
            **ctx, "jobs": selected,
            "synthetic_recovery_distinct_runners": True,
            "independent_project_pilot_distinct_runners": True}


def artifact_folder(inputs, base, attempt):
    matches = [path for path in inputs.iterdir()
               if path.name in (base, f"{base}-{attempt}") and path.is_dir()]
    require(len(matches) == 1, f"Expected one current-run artifact directory: {base}")
    return matches[0]


def source_inventory():
    paths = run("git", "ls-files", "-z").split("\0")
    require(paths and paths[-1] == "", "Expected terminated tracked-file inventory")
    inventory = {}
    for name in paths[:-1]:
        relative = PurePosixPath(name)
        require(not relative.is_absolute() and ".." not in relative.parts, "Invalid source path")
        path = ROOT / relative
        require(path.is_file() and not path.is_symlink(), f"Unsupported tracked source: {name}")
        inventory[name] = digest(path)
    return inventory


def assemble(args):
    ctx = context()
    require(os.environ.get("GITHUB_EVENT_NAME") != "pull_request",
            "Public release assembly requires a direct repository revision")
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    require(version == "0.2.1", "Update the public release contract for a new version")
    inputs = args.input.resolve()
    output = args.output.resolve()
    require(output != ROOT and not output.is_relative_to(ROOT), "Output must be outside source")
    output.mkdir(parents=True, exist_ok=False)
    hashes = source_inventory()
    runner_receipt = gate_jobs(ctx)
    evidence = {"runner_corroboration.json": json_bytes(runner_receipt)}
    matrix = {}
    chosen_wheel = None
    for python_version in PYTHONS:
        folder = artifact_folder(inputs, f"release-qa-python-{python_version}", ctx["run_attempt"])
        report = read(folder / "release_results.json")
        suite = read(folder / "test_results.json")
        require(report["passed"] is True and report["complete_release_gate"] is True,
                f"Incomplete release gate on Python {python_version}")
        require(report["source_hashes"] == hashes, f"Source inventory mismatch on {python_version}")
        identity = report["github_actions"]
        require(identity["GITHUB_REPOSITORY"] == REPOSITORY and
                identity["GITHUB_SHA"] == ctx["commit"] and
                str(identity["GITHUB_RUN_ID"]) == ctx["run_id"],
                f"Release result identity mismatch on {python_version}")
        require(str(identity["GITHUB_RUN_ATTEMPT"]) == ctx["run_attempt"], "Stale result attempt")
        require(suite["passed"] is True and suite["tests_run"] > 0 and
                all(suite[key] == 0 for key in ("failures", "errors", "skipped")),
                f"Source tests failed or skipped on {python_version}")
        require(report["tests"] and all(check["passed"] is True for check in report["tests"]),
                f"Installed release checks failed on {python_version}")
        bridge = next(check["detail"] for check in report["tests"]
                      if check["name"] == "authenticated_bridge_contract_and_interruption_suite")
        require(bridge["tests"] > 0 and bridge["pass"] == bridge["tests"] and
                all(bridge[key] == 0 for key in ("fail", "cancelled", "skipped", "todo")),
                f"Bridge tests failed or skipped on {python_version}")
        wheel_record = report["wheel"]
        require(Path(wheel_record["filename"]).name == wheel_record["filename"], "Invalid wheel name")
        wheel = folder / wheel_record["filename"]
        require(wheel.is_file() and not wheel.is_symlink() and
                digest(wheel) == wheel_record["sha256"] and wheel.stat().st_size == wheel_record["bytes"],
                f"Wheel integrity mismatch on {python_version}")
        if python_version == "3.12":
            chosen_wheel = wheel
        matrix[python_version] = {
            "source_tests": {key: suite[key] for key in ("tests_run", "failures", "errors", "skipped")},
            "bridge": bridge, "release_checks": len(report["tests"]),
            "environment": report["environment"], "build_tools": report["build_tools"],
            "wheel": wheel_record}
        evidence[f"python-{python_version}/release_results.json"] = json_bytes(report)
        evidence[f"python-{python_version}/test_results.json"] = json_bytes(suite)
    recovery_dir = artifact_folder(inputs, "cross-host-recovery-report", ctx["run_attempt"])
    recovery = read(recovery_dir / "consumer_report.json")
    require(recovery["passed"] is True and recovery["source_commit"] == ctx["commit"] and
            recovery["independent_github_job_observed"] is True, "Synthetic recovery evidence failed")
    pilot_producer_dir = artifact_folder(inputs, "independent-project-pilot-producer-report", ctx["run_attempt"])
    pilot_producer = read(pilot_producer_dir / "pilot_producer_report.json")
    require(pilot_producer["passed"] is True and pilot_producer["phase"] == "prepared" and
            pilot_producer["utility_source_commit"] == ctx["commit"], "Pilot preparation evidence failed")
    evidence["independent_project_pilot_preparation.json"] = json_bytes(pilot_producer)
    pilot_dir = artifact_folder(inputs, "independent-project-pilot-report", ctx["run_attempt"])
    pilot = read(pilot_dir / "pilot_consumer_report.json")
    require(pilot["passed"] is True and pilot["phase"] == "recovered" and
            pilot["utility_source_commit"] == ctx["commit"] and
            pilot["independent_github_job_observed"] is True, "Independent project pilot evidence failed")
    pilot_details = read(pilot_dir / "pilot_consumer_details.json")
    require(pilot_details["passed"] is True and pilot_details["phase"] == "recovered_details"
            and pilot_details["utility_source_commit"] == ctx["commit"],
            "Pilot per-file evidence identity mismatch")
    for role, job_name in (("producer_environment", "pilot-producer"),
                           ("consumer_environment", "pilot-recovery")):
        observed = pilot_details[role]
        require(observed["repository"] == REPOSITORY and observed["commit"] == ctx["commit"]
                and observed["run_id"] == ctx["run_id"]
                and observed["run_attempt"] == ctx["run_attempt"]
                and observed["job"] == job_name, "Pilot per-file evidence run mismatch")
    for version_name in ("baseline", "fixed"):
        detailed = pilot_details["recovered"][version_name]
        summary = pilot[version_name]
        require(detailed["snapshot_id"] == summary["snapshot_id"]
                and detailed["hashes_and_modes_match"] is True
                and len(detailed["files"]) == summary["file_count"]
                and sum(item["bytes"] for item in detailed["files"].values()) == summary["bytes"],
                "Pilot per-file evidence summary mismatch")
    evidence["independent_project_pilot_details.json"] = json_bytes(pilot_details)
    evidence["synthetic_recovery.json"] = json_bytes(recovery)
    evidence["independent_project_pilot.json"] = json_bytes(pilot)
    require(chosen_wheel is not None, "Missing selected wheel")
    shutil.copyfile(chosen_wheel, output / chosen_wheel.name)
    prefix = f"continuity-checkpoint-{RELEASE_TAG}"
    source_zip = output / f"{prefix}-source.zip"
    run("git", "archive", "--format=zip", "--prefix=continuity-checkpoint-cli/",
        f"--output={source_zip}", ctx["commit"])
    bundle = output / f"{prefix}-public-history.bundle"
    run("git", "bundle", "create", str(bundle), "HEAD")
    run("git", "bundle", "verify", str(bundle))
    require(run("git", "bundle", "list-heads", str(bundle), "HEAD") == f"{ctx['commit']} HEAD",
            "History bundle does not identify the expected commit")
    evidence_zip = output / f"{prefix}-evidence.zip"
    with zipfile.ZipFile(evidence_zip, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in sorted(evidence.items()):
            archive.writestr(name, content)
    with zipfile.ZipFile(evidence_zip) as archive:
        require(archive.testzip() is None and set(archive.namelist()) == set(evidence),
                "Evidence archive validation failed")
    assets = {path.name: {"sha256": digest(path), "bytes": path.stat().st_size}
              for path in sorted(output.iterdir())}
    manifest = {"format_version": 1, "passed": True, "release_tag": RELEASE_TAG,
                "package_version": version, "public_history_root": PUBLIC_ROOT, **ctx,
                "source_file_count": len(hashes), "source_hashes": hashes,
                "matrix": matrix, "runner_corroboration": runner_receipt, "assets": assets,
                "scope": "Public technical preview. Installed Linux CLI, synthetic recovery and independent project pilot.",
                "exclusions": ["Private repository history and operational state", "Real recovery keys",
                               "Pilot transfer backup and disposable key", "Original scheduler Git history"],
                "limitations": ["No actual ChatGPT workspace loss or external adoption was exercised.",
                                "Separate GitHub jobs do not establish independent account or key custody.",
                                "The raw pilot report and its pending-corroboration wording are preserved unchanged; the separate authenticated receipt supplies runner corroboration."]}
    (output / "PUBLIC_RELEASE_MANIFEST.json").write_bytes(json_bytes(manifest))
    checksum_lines = [f"{digest(path)}  {path.name}\n" for path in sorted(output.iterdir())]
    (output / "SHA256SUMS.txt").write_text("".join(checksum_lines), encoding="utf-8")
    summary = {key: manifest[key] for key in ("passed", "release_tag", "package_version", "repository",
                                                "commit", "tree", "run_id", "run_attempt",
                                                "source_file_count", "matrix", "runner_corroboration", "assets")}
    print("PUBLIC_RELEASE_BUNDLE " + json.dumps(summary, sort_keys=True))
    return manifest


def publish(args):
    ctx = context()
    require(os.environ.get("GITHUB_EVENT_NAME") == "release", "Publication requires a release event")
    event = read(Path(os.environ["GITHUB_EVENT_PATH"]))
    require(event.get("action") == "published", "Publication requires the published activity")
    release_id = event["release"]["id"]
    require(type(release_id) is int and release_id > 0, "Invalid release ID")
    directory = args.input.resolve()
    manifest = read(directory / "PUBLIC_RELEASE_MANIFEST.json")
    require(manifest["passed"] is True and manifest["release_tag"] == RELEASE_TAG and
            all(manifest[key] == value for key, value in ctx.items()), "Release manifest identity mismatch")
    expected = dict(manifest["assets"])
    manifest_path = directory / "PUBLIC_RELEASE_MANIFEST.json"
    expected[manifest_path.name] = {"sha256": digest(manifest_path), "bytes": manifest_path.stat().st_size}
    sums = directory / "SHA256SUMS.txt"
    require(sums.is_file() and not sums.is_symlink(), "Missing checksum file")
    wanted_sums = "".join(f"{record['sha256']}  {name}\n" for name, record in sorted(expected.items()))
    require(sums.read_text(encoding="utf-8") == wanted_sums, "Checksum inventory mismatch")
    expected[sums.name] = {"sha256": digest(sums), "bytes": sums.stat().st_size}
    prefix = f"continuity-checkpoint-{RELEASE_TAG}"
    allowlist = {f"continuity_checkpoint-{manifest['package_version']}-py3-none-any.whl",
                 f"{prefix}-source.zip", f"{prefix}-evidence.zip", f"{prefix}-public-history.bundle",
                 "PUBLIC_RELEASE_MANIFEST.json", "SHA256SUMS.txt"}
    require(set(expected) == allowlist and {path.name for path in directory.iterdir()} == allowlist,
            "Public asset inventory is not the explicit allowlist")
    for name, record in expected.items():
        path = directory / name
        require(path.is_file() and not path.is_symlink() and
                digest(path) == record["sha256"] and path.stat().st_size == record["bytes"],
                f"Local asset integrity mismatch: {name}")
    def readback_release():
        release = api(f"repos/{REPOSITORY}/releases/{release_id}")
        require(release["id"] == release_id and release["tag_name"] == RELEASE_TAG
                and release["draft"] is False and release["prerelease"] is True,
                "Wrong public preview destination")
        obj = api(f"repos/{REPOSITORY}/git/ref/tags/{quote(RELEASE_TAG, safe='')}")["object"]
        for unused in range(5):
            if obj["type"] == "commit":
                break
            require(obj["type"] == "tag", "Unexpected release reference object")
            obj = api(f"repos/{REPOSITORY}/git/tags/{obj['sha']}")["object"]
        require(obj["type"] == "commit" and obj["sha"] == ctx["commit"],
                "Current release tag differs from tested source")
        return release

    readback_release()

    def observed_assets():
        values = api(f"repos/{REPOSITORY}/releases/{release_id}/assets?per_page=100")
        require(len(values) < 100, "Release asset collection may be truncated")
        require(len({value["name"] for value in values}) == len(values), "Duplicate release asset names")
        require({value["name"] for value in values}.issubset(allowlist), "Unexpected existing release asset")
        return {value["name"]: value for value in values}

    def matches(asset, record):
        return (asset.get("state") == "uploaded" and asset.get("size") == record["bytes"] and
                asset.get("digest") == "sha256:" + record["sha256"])

    observed = observed_assets()
    for name, asset in observed.items():
        require(matches(asset, expected[name]), f"Existing asset differs; no overwrite allowed: {name}")
    missing = set(expected) - set(observed)
    require(not missing or ctx["run_attempt"] == "1",
            "A rerun has missing assets: reconcile the previous upload before any new publication")
    for name in sorted(missing):
        # No clobber, overwrite, deletion or automatic retry.
        run("gh", "release", "upload", RELEASE_TAG, str(directory / name), "--repo", REPOSITORY)
        observed = observed_assets()
        require(name in observed and matches(observed[name], expected[name]),
                f"Upload readback unconfirmed; stop without retry: {name}")
    observed = observed_assets()
    require(set(observed) == set(expected) and
            all(matches(observed[name], expected[name]) for name in expected), "Final release readback failed")
    release = readback_release()
    receipt = {"format_version": 1, "confirmed": True, **ctx, "release_id": release_id,
               "tag_commit": ctx["commit"], "prerelease": release["prerelease"],
               "release_tag": RELEASE_TAG, "release_url": release["html_url"],
               "assets": [{key: observed[name].get(key) for key in
                           ("id", "name", "size", "digest", "browser_download_url")}
                          for name in sorted(observed)],
               "disposition": "do_not_repeat"}
    args.receipt.write_bytes(json_bytes(receipt))
    print("PUBLIC_RELEASE_CONFIRMED " + json.dumps(receipt, sort_keys=True))
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    assembly = commands.add_parser("assemble")
    assembly.add_argument("--input", type=Path, required=True)
    assembly.add_argument("--output", type=Path, required=True)
    publication = commands.add_parser("publish")
    publication.add_argument("--input", type=Path, required=True)
    publication.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "assemble":
        assemble(args)
    else:
        publish(args)


if __name__ == "__main__":
    main()
