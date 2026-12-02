#!/usr/bin/env python3
"""Preserve two versions of a separate, pinned public scheduler project.

The transfer contains already-public source plus synthetic requirements. Its
separate disposable encryption key is public test material, not an operational
secret. No original Git history, user data, or real recovery key is copied.
Run from an installed wheel in a dedicated Linux virtual environment with -I -B.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path, PurePosixPath
import platform
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile

PROJECT = "jsibitoye/HeursticBinPackaging"
SOURCE_COMMIT = "98c781f1b579b3606be784b69e817a36c9b22270"
SOURCE_TREE = "71395699e83b74f2e284d714a7348774b224d91a"
PACKAGE_VERSION = "0.2.1"
SOURCE_FILES = {
    "can_place_MLA_task.py": ("2ea064ef66f5d206c4c929ee2c1ffdbe6399e070", 592),
    "conflict_MLA_table.py": ("81911b5cb694d60bdbea44cfb5a1d258a49f1d46", 1304),
    "main_MLA_Tasks.py": ("0931b173a7a0054ac0e2fffc2de86cfe9e0a98d8", 1466),
    "print_Generated_conflicts.py": ("b6c1aad5beee6ae69cb5f1706133c56fc5bd5c52", 701),
    "schedule_MLA_measurment_taks.py": ("183cbc3824ee25d6fd087fad5ea821597ff1f074", 925),
    "task_MLA_Table.py": ("6aa670dc844d197bcaecc7a86563e29cf87a5126", 599),
}
SCHEDULER = "schedule_MLA_measurment_taks.py"
TRANSFER_NAMES = {
    "pilot.ccbackup", "pilot_manifest.json", "pilot_producer_report.json",
    "independent_project_pilot.py",
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def file_sha256(path):
    return sha256(Path(path).read_bytes())


def git_blob(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()


def write_json(path, value):
    with Path(path).open("x", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, sort_keys=True, allow_nan=False)
        handle.write("\n")


def read_json(path):
    path = Path(path)
    require(path.is_file() and not path.is_symlink(), "Expected a regular JSON file")
    require(path.stat().st_size <= 2 * 1024 * 1024, "JSON input exceeds the pilot limit")
    return json.loads(path.read_text(encoding="utf-8"))


def copy_new(source, destination, mode=0o644):
    source, destination = Path(source), Path(destination)
    require(source.is_file() and not source.is_symlink(), "Expected a regular source file")
    with destination.open("xb") as handle:
        handle.write(source.read_bytes())
    destination.chmod(mode)


def elapsed(started):
    return round(time.perf_counter() - started, 6)


def identity():
    return {
        "github_actions": os.environ.get("GITHUB_ACTIONS") == "true",
        "runner_environment": os.environ.get("RUNNER_ENVIRONMENT"),
        "repository": os.environ.get("GITHUB_REPOSITORY"),
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "job": os.environ.get("GITHUB_JOB"),
        "commit": os.environ.get("GITHUB_SHA"),
    }


def separate_jobs(producer, consumer, expected_commit):
    keys = ("repository", "run_id", "run_attempt", "job", "commit")
    for observed in (producer, consumer):
        if (not isinstance(observed, dict)
                or observed.get("github_actions") is not True
                or observed.get("runner_environment") != "github-hosted"
                or any(not isinstance(observed.get(key), str) or not observed[key] for key in keys)):
            return False
    return (
        all(producer[key] == consumer[key]
            for key in ("repository", "run_id", "run_attempt", "commit"))
        and producer["commit"] == expected_commit
        and producer["job"] != consumer["job"]
    )


def installed_identity(wheel):
    import continuity_checkpoint
    import cryptography

    wheel = Path(wheel)
    require(platform.system() == "Linux", "The utility's supported pilot platform is Linux")
    require(sys.prefix != sys.base_prefix, "Use a dedicated virtual environment")
    package_root = Path(continuity_checkpoint.__file__).resolve().parent
    require(package_root.is_relative_to(Path(sys.prefix).resolve()),
            "The utility must load from the installed environment")
    version = importlib.metadata.version("continuity-checkpoint")
    require(version == continuity_checkpoint.__version__ == PACKAGE_VERSION,
            "Unexpected installed utility version")
    require(cryptography.__version__ == "50.0.0", "Use the qualified cryptography 50.0.0 dependency")
    require(Path(cryptography.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()),
            "Install the encryption dependency in the dedicated environment")
    require(wheel.is_file() and not wheel.is_symlink() and wheel.suffix == ".whl",
            "Expected the exact transferred wheel")
    require(wheel.stat().st_size <= 16 * 1024 * 1024, "Wheel exceeds the pilot limit")
    checked = []
    with zipfile.ZipFile(wheel) as archive:
        for member in archive.infolist():
            if not member.filename.startswith("continuity_checkpoint/") or member.is_dir():
                continue
            parts = PurePosixPath(member.filename).parts
            require(".." not in parts and len(parts) >= 2, "Unsafe wheel package path")
            target = package_root.joinpath(*parts[1:])
            require(target.is_file() and not target.is_symlink(),
                    "Installed package file is missing")
            require(sha256(archive.read(member)) == file_sha256(target),
                    "Installed package differs from the exact wheel: " + member.filename)
            checked.append(member.filename)
    require("continuity_checkpoint/__init__.py" in checked
            and "continuity_checkpoint/__main__.py" in checked,
            "Wheel did not contain the expected package")
    return {
        "package": "continuity-checkpoint", "version": version,
        "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
        "operating_system": platform.system(), "cryptography": cryptography.__version__,
        "wheel_sha256": file_sha256(wheel), "package_files_verified": len(checked),
        "environment": identity(),
    }


def public_runtime(installed):
    return {key: value for key, value in installed.items() if key != "environment"}


def fetch_bytes(url, limit=2 * 1024 * 1024, *, github_token=None):
    api = "https://api.github.com/repos/" + PROJECT
    is_pinned_api = url in (
        api + "/git/commits/" + SOURCE_COMMIT,
        api + "/git/trees/" + SOURCE_TREE + "?recursive=1",
    )
    request = urllib.request.Request(url, headers={
        "User-Agent": "continuity-checkpoint-independent-project-pilot",
        "Accept": "application/vnd.github+json" if is_pinned_api else "text/plain",
    })
    if is_pinned_api and github_token:
        # urllib does not copy this header into redirected requests.
        request.add_unredirected_header("Authorization", "Bearer " + github_token)
    with urllib.request.urlopen(request, timeout=30) as response:
        data = response.read(limit + 1)
    require(len(data) <= limit, "Pinned source response exceeds the pilot limit")
    return data


def validate_source_manifest(manifest):
    require(manifest.get("format_version") == 1
            and manifest.get("repository") == PROJECT
            and manifest.get("commit") == SOURCE_COMMIT
            and manifest.get("tree") == SOURCE_TREE,
            "Unexpected independent-project source identity")
    entries = manifest.get("files")
    require(isinstance(entries, list) and len(entries) == len(SOURCE_FILES),
            "Unexpected selected-source inventory")
    actual = {}
    for item in entries:
        name = item["path"]
        require(name not in actual and name in SOURCE_FILES and item["git_mode"] == "100644",
                "Unexpected or duplicate selected source path")
        actual[name] = (item["git_blob"], item["bytes"])
    require(actual == SOURCE_FILES, "Selected source blob manifest changed")


def acquire_source(manifest, workspace):
    validate_source_manifest(manifest)
    # Consume the explicit credential before any selected project subprocess runs.
    github_token = os.environ.pop("CONTINUITY_PILOT_GITHUB_TOKEN", None)
    api = "https://api.github.com/repos/" + PROJECT
    commit = json.loads(fetch_bytes(
        api + "/git/commits/" + SOURCE_COMMIT, github_token=github_token))
    require(commit.get("sha") == SOURCE_COMMIT
            and commit.get("tree", {}).get("sha") == SOURCE_TREE,
            "GitHub source commit/tree readback did not match")
    tree = json.loads(fetch_bytes(
        api + "/git/trees/" + SOURCE_TREE + "?recursive=1",
        github_token=github_token))
    require(tree.get("sha") == SOURCE_TREE and tree.get("truncated") is False,
            "GitHub source tree readback is incomplete")
    remote = {entry["path"]: entry for entry in tree["tree"]}
    for name, (expected_blob, expected_bytes) in SOURCE_FILES.items():
        entry = remote.get(name, {})
        require(entry.get("type") == "blob" and entry.get("mode") == "100644"
                and entry.get("sha") == expected_blob and entry.get("size") == expected_bytes,
                "Pinned tree entry mismatch: " + name)
        data = fetch_bytes("https://raw.githubusercontent.com/" + PROJECT + "/"
                           + SOURCE_COMMIT + "/" + name, limit=128 * 1024)
        require(len(data) == expected_bytes and git_blob(data) == expected_blob,
                "Pinned source blob mismatch: " + name)
        target = workspace / name
        with target.open("xb") as handle:
            handle.write(data)
        target.chmod(0o644)
    return {
        "repository": PROJECT, "commit": SOURCE_COMMIT, "tree": SOURCE_TREE,
        "selected_files": len(SOURCE_FILES),
        "selected_bytes": sum(value[1] for value in SOURCE_FILES.values()),
        "selection_verified_against_git_tree": True,
        "source_acquisition": "Public HTTPS GitHub readback plus exact Git blob verification",
        "git_history_copied": False, "tracked_bytecode_copied": False,
    }


def inventory(workspace):
    result = {}
    for path in sorted(Path(workspace).iterdir()):
        require(path.is_file() and not path.is_symlink(),
                "Pilot workspace must contain only selected regular files")
        data = path.read_bytes()
        result[path.name] = {
            "bytes": len(data), "sha256": sha256(data), "git_blob": git_blob(data),
            "mode": stat.S_IMODE(path.stat().st_mode),
        }
    return result


def verify_source_files(observed):
    for name, (expected_blob, expected_bytes) in SOURCE_FILES.items():
        require(observed[name]["git_blob"] == expected_blob
                and observed[name]["bytes"] == expected_bytes
                and observed[name]["mode"] == 0o644,
                "Restored baseline differs from pinned public source: " + name)


def patched_scheduler(original):
    anchor = b"def schedule_measurement_tasks(tasks, conflicts, bin_capacity):\n"
    guard = (
        b"    tasks = list(tasks)\n"
        b"    if any(task['duration'] > bin_capacity for task in tasks):\n"
        b"        raise ValueError('task duration exceeds bin capacity')\n"
    )
    require(original.count(anchor) == 1 and guard not in original,
            "Pinned scheduler patch precondition failed")
    return original.replace(anchor, anchor + guard, 1)


def run_acceptance(workspace, mode):
    started = time.perf_counter()
    completed = subprocess.run(
        [sys.executable, "-I", "-B", str(workspace / "acceptance.py"),
         "--workspace", str(workspace), "--mode", mode],
        cwd=workspace, capture_output=True, text=True, timeout=30,
    )
    try:
        report = json.loads(completed.stdout)
    except (ValueError, TypeError) as exc:
        raise RuntimeError("Application acceptance did not produce JSON; stderr: "
                           + completed.stderr[-1000:]) from exc
    require(completed.returncode == 0 and report.get("passed") is True
            and report.get("tests_run") == 4
            and report.get("failures") == report.get("errors") == report.get("skipped") == 0
            and report.get("mode") == mode,
            "Application acceptance failed: " + json.dumps(report, sort_keys=True)[-2000:])
    report["elapsed_seconds"] = elapsed(started)
    return report


def acceptance_summary(report):
    return {key: value for key, value in report.items() if key != "test_log"}


def packet_summary(packet, snapshot_id):
    return {
        "snapshot_id": snapshot_id,
        "snapshot_state_revision": packet["snapshot_state"]["revision"],
        "latest_state_revision": packet["latest_state"]["revision"],
        "snapshot_is_stale": packet["snapshot_is_stale"],
        "workspace_freshness": packet["workspace_freshness"],
        "action_count": len(packet["actions"]),
    }


def assert_packet(packet, source_state, latest_state, source_revision, stale):
    require(packet["snapshot_state"]["revision"] == source_revision
            and packet["latest_state"]["revision"] == 2
            and packet["snapshot_state"]["state"] == source_state
            and packet["latest_state"]["state"] == latest_state
            and packet["snapshot_is_stale"] is stale
            and packet["workspace_freshness"] == "not_checked"
            and packet["actions"] == [],
            "Restored source/requirement relationship changed")


def transfer_checksums(directory, expected_names):
    paths = list(directory.iterdir())
    require(all(path.is_file() and not path.is_symlink() for path in paths),
            "Transfer must contain only regular files")
    require({path.name for path in paths} == set(expected_names) | {"SHA256SUMS.txt"},
            "Transfer inventory contains missing or unexpected files")
    checked = {}
    for line in (directory / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines():
        checksum, name = line.split("  ", 1)
        require(name in expected_names and name not in checked and len(checksum) == 64
                and all(char in "0123456789abcdef" for char in checksum),
                "Invalid transfer checksum entry")
        require(file_sha256(directory / name) == checksum,
                "Transferred file checksum mismatch: " + name)
        checked[name] = checksum
    require(set(checked) == set(expected_names), "Incomplete transfer checksum manifest")
    return checked


def prepare(args):
    from continuity_checkpoint.__main__ import resume_packet
    from continuity_checkpoint.backup import export_backup, generate_backup_key, verify_backup
    from continuity_checkpoint.db import Store
    from continuity_checkpoint.ledger import save_state
    from continuity_checkpoint.maintenance import verify_store
    from continuity_checkpoint.snapshots import create_snapshot

    started = time.perf_counter()
    wheel = args.wheel.resolve(strict=True)
    installed = installed_identity(wheel)
    require(len(args.commit) == 40 and all(char in "0123456789abcdef" for char in args.commit),
            "Expected the full utility source commit")
    require(not installed["environment"]["github_actions"]
            or installed["environment"]["commit"] == args.commit,
            "Producer workflow commit mismatch")
    output, key_output = args.output.resolve(), args.key_output.resolve()
    require(not output.is_relative_to(key_output) and not key_output.is_relative_to(output),
            "Transfer and disposable key require separate artifact directories")
    output.mkdir(mode=0o700)
    key_output.mkdir(mode=0o700)
    key = key_output / "pilot-disposable-key.bin"
    generate_backup_key(key)
    assets = args.assets_dir.resolve(strict=True)
    source_manifest = read_json(assets / "source_manifest.json")
    validate_source_manifest(source_manifest)
    state_one = read_json(assets / "state_v1.json")
    state_two = read_json(assets / "state_v2.json")
    timings = {}
    with tempfile.TemporaryDirectory(prefix="continuity-independent-project-") as temporary:
        original = Path(temporary)
        workspace = original / "workspace"
        workspace.mkdir(mode=0o700)
        stage = time.perf_counter()
        source = acquire_source(source_manifest, workspace)
        timings["source_acquisition_seconds"] = elapsed(stage)
        copy_new(assets / "acceptance.py", workspace / "acceptance.py", mode=0o755)
        write_json(workspace / "PILOT_SOURCE.json", source_manifest)
        (workspace / "PILOT_SOURCE.json").chmod(0o644)
        source_manifest_sha256 = file_sha256(workspace / "PILOT_SOURCE.json")
        baseline_acceptance = run_acceptance(workspace, "baseline")
        baseline_files = inventory(workspace)
        verify_source_files(baseline_files)
        require(len(baseline_files) == 8, "Unexpected baseline workspace inventory")
        with Store.initialize(original / "pilot.sqlite3", "independent-heuristic-scheduler-pilot") as store:
            save_state(store, state_one, expected_revision=0)
            stage = time.perf_counter()
            baseline = create_snapshot(store, workspace, sorted(baseline_files))
            timings["baseline_capture_seconds"] = elapsed(stage)
            save_state(store, state_two, expected_revision=1)
            stale_packet = resume_packet(store, baseline["id"])
            assert_packet(stale_packet, state_one, state_two, 1, True)
            scheduler = workspace / SCHEDULER
            scheduler.write_bytes(patched_scheduler(scheduler.read_bytes()))
            fixed_acceptance = run_acceptance(workspace, "fixed")
            fixed_files = inventory(workspace)
            require(set(fixed_files) == set(baseline_files)
                    and {name for name in fixed_files
                         if fixed_files[name] != baseline_files[name]} == {SCHEDULER},
                    "Pilot-only modification changed unexpected files")
            stage = time.perf_counter()
            fixed = create_snapshot(store, workspace, sorted(fixed_files))
            timings["fixed_capture_seconds"] = elapsed(stage)
            require(fixed["id"] != baseline["id"], "Changed project did not create a new snapshot")
            fixed_packet = resume_packet(store, fixed["id"])
            assert_packet(fixed_packet, state_two, state_two, 2, False)
            require(verify_store(store)["verified"], "Producer store failed complete verification")
            stage = time.perf_counter()
            exported = export_backup(store, output / "pilot.ccbackup", key_path=key)
            timings["backup_export_seconds"] = elapsed(stage)
            stage = time.perf_counter()
            verified = verify_backup(output / "pilot.ccbackup", key_path=key)
            timings["backup_readback_seconds"] = elapsed(stage)
            require(exported["backup_sha256"] == verified["backup_sha256"]
                    and verified["encrypted"], "Encrypted pilot backup readback failed")
            store_id = store.store_id
    require(not original.exists(), "Disposable original workspace/store was not removed")
    copy_new(wheel, output / wheel.name)
    copy_new(Path(__file__).resolve(), output / "independent_project_pilot.py")
    manifest = {
        "format_version": 1, "utility_source_commit": args.commit,
        "scope": "Already-public project source and synthetic requirements; controlled technical pilot",
        "public_test_material_only": True,
        "upstream_source_relicensed": False,
        "source": source, "source_manifest": source_manifest,
        "producer": installed,
        "wheel": {"name": wheel.name, "sha256": file_sha256(wheel)},
        "store_id": store_id, "backup": exported,
        "states": {"1": state_one, "2": state_two},
        "snapshots": {
            "baseline": {"id": baseline["id"], "state_revision": 1, "files": baseline_files,
                         "acceptance": baseline_acceptance},
            "fixed": {"id": fixed["id"], "state_revision": 2, "files": fixed_files,
                      "acceptance": fixed_acceptance},
        },
        "original_workspace_and_store_removed": True,
        "key_scope": "Disposable public test key; separate transfer is not independent custody",
    }
    write_json(output / "pilot_manifest.json", manifest)
    timings["total_prepare_seconds"] = elapsed(started)
    report = {
        "format_version": 1, "passed": True, "phase": "prepared",
        "utility_source_commit": args.commit, "source": source,
        "runtime": public_runtime(installed),
        "producer_environment": installed["environment"],
        "source_manifest_sha256": source_manifest_sha256,
        "snapshot_count": 2, "state_revision_count": 2, "store_id": store_id,
        "baseline": {"files": len(baseline_files),
                     "bytes": sum(entry["bytes"] for entry in baseline_files.values()),
                     "resume": packet_summary(stale_packet, baseline["id"]),
                     "acceptance": acceptance_summary(baseline_acceptance)},
        "fixed": {"files": len(fixed_files),
                  "bytes": sum(entry["bytes"] for entry in fixed_files.values()),
                  "resume": packet_summary(fixed_packet, fixed["id"]),
                  "acceptance": acceptance_summary(fixed_acceptance)},
        "backup_sha256": exported["backup_sha256"],
        "backup_bytes": (output / "pilot.ccbackup").stat().st_size,
        "original_workspace_and_store_removed": True,
        "recovery_completed": False, "timings": timings,
        "timing_scope": "Preparation invocation only; excludes wheel build and dependency installation",
        "public_test_material_only": True,
        "key_scope": manifest["key_scope"],
    }
    write_json(output / "pilot_producer_report.json", report)
    expected = TRANSFER_NAMES | {wheel.name}
    require({path.name for path in output.iterdir()} == expected, "Unexpected producer transfer output")
    with (output / "SHA256SUMS.txt").open("x", encoding="utf-8") as handle:
        for name in sorted(expected):
            handle.write(file_sha256(output / name) + "  " + name + "\n")
    transfer_checksums(output, expected)
    return report


def recover(args):
    from continuity_checkpoint.__main__ import resume_packet
    from continuity_checkpoint.backup import import_backup, verify_backup
    from continuity_checkpoint.db import Store
    from continuity_checkpoint.maintenance import verify_store
    from continuity_checkpoint.snapshots import restore_snapshot

    started = time.perf_counter()
    input_dir = args.input.resolve(strict=True)
    output, key = args.output.resolve(), args.key_file.resolve(strict=True)
    require(not output.is_relative_to(input_dir) and not input_dir.is_relative_to(output),
            "Recovery output must be separate from the transferred input")
    manifest = read_json(input_dir / "pilot_manifest.json")
    require(manifest.get("format_version") == 1 and manifest.get("public_test_material_only") is True
            and manifest.get("utility_source_commit") == args.expected_commit,
            "Transferred pilot identity mismatch")
    validate_source_manifest(manifest["source_manifest"])
    wheel_name = manifest["wheel"]["name"]
    require(Path(wheel_name).name == wheel_name and wheel_name.endswith(".whl"),
            "Unsafe transferred wheel name")
    checked = transfer_checksums(input_dir, TRANSFER_NAMES | {wheel_name})
    require(file_sha256(Path(__file__).resolve())
            == checked["independent_project_pilot.py"], "Consumer harness differs from the producer")
    wheel = input_dir / wheel_name
    require(file_sha256(wheel) == manifest["wheel"]["sha256"], "Transferred wheel hash mismatch")
    installed = installed_identity(wheel)
    require(installed["wheel_sha256"] == manifest["producer"]["wheel_sha256"],
            "Consumer installed a different wheel")
    independent_jobs = separate_jobs(
        manifest["producer"]["environment"], installed["environment"], args.expected_commit)
    if args.require_separate_job:
        require(independent_jobs, "Expected distinct GitHub-hosted jobs in the same run/attempt/commit")
    source_checkout_on_recovery_host = None
    if installed["environment"]["github_actions"]:
        runner_workspace = os.environ.get("GITHUB_WORKSPACE")
        require(isinstance(runner_workspace, str) and Path(runner_workspace).is_absolute(),
                "Recovery job did not expose its checkout workspace")
        checkout_root = Path(runner_workspace).resolve(strict=True)
        require(checkout_root.is_dir() and not any(checkout_root.iterdir()),
                "Recovery job's checkout workspace is not empty")
        source_checkout_on_recovery_host = False
    require(key.is_file() and not key.is_symlink() and key.stat().st_size == 32,
            "Expected the separate disposable pilot key")
    key.chmod(0o600)
    output.mkdir(mode=0o700)
    timings = {}
    stage = time.perf_counter()
    verified = verify_backup(input_dir / "pilot.ccbackup", key_path=key)
    timings["backup_verification_seconds"] = elapsed(stage)
    require(verified["encrypted"]
            and verified["backup_sha256"] == manifest["backup"]["backup_sha256"],
            "Recovered backup identity mismatch")
    database = output / "recovered.sqlite3"
    stage = time.perf_counter()
    imported = import_backup(input_dir / "pilot.ccbackup", database, key_path=key)
    timings["backup_import_seconds"] = elapsed(stage)
    require(imported["database_sha256"] == manifest["backup"]["database_sha256"],
            "Imported complete-store bytes changed")
    state_one, state_two = manifest["states"]["1"], manifest["states"]["2"]
    recovered = {}
    with Store(database) as store:
        require(store.store_id == manifest["store_id"], "Store identity changed")
        require(verify_store(store)["verified"], "Imported store failed complete verification")
        for name, source_state, revision, stale in (
                ("baseline", state_one, 1, True), ("fixed", state_two, 2, False)):
            saved = manifest["snapshots"][name]
            packet = resume_packet(store, saved["id"])
            assert_packet(packet, source_state, state_two, revision, stale)
            target = output / ("restored-" + name)
            stage = time.perf_counter()
            restore_snapshot(store, saved["id"], target)
            timings[name + "_restore_seconds"] = elapsed(stage)
            observed = inventory(target)
            require(observed == saved["files"], "Restored file bytes/modes changed: " + name)
            if name == "baseline":
                verify_source_files(observed)
            acceptance = run_acceptance(target, name)
            require(inventory(target) == observed, "Application acceptance changed captured files")
            original_acceptance = saved["acceptance"]
            for field in ("mode", "tests_run", "failures", "errors", "skipped",
                          "scheduler_sha256", "capacity_contract_satisfied", "observations"):
                require(acceptance[field] == original_acceptance[field],
                        "Application behavior changed after restoration: " + name + "/" + field)
            recovered[name] = {
                "snapshot_id": saved["id"],
                "file_count": len(observed),
                "bytes": sum(entry["bytes"] for entry in observed.values()),
                "hashes_and_modes_match": True,
                "resume": packet_summary(packet, saved["id"]),
                "acceptance": acceptance_summary(acceptance),
                "files": observed,
            }
        require(verify_store(store)["verified"], "Recovered store changed during acceptance")
    baseline_dir, fixed_dir = output / "restored-baseline", output / "restored-fixed"
    require((fixed_dir / SCHEDULER).read_bytes()
            == patched_scheduler((baseline_dir / SCHEDULER).read_bytes()),
            "Recovered fixed scheduler is not the exact scoped capacity change")
    require(manifest["original_workspace_and_store_removed"] is True,
            "Producer did not establish removal of its disposable working state")
    timings["total_recovery_after_download_and_install_seconds"] = elapsed(started)
    report = {
        "format_version": 1, "passed": True, "phase": "recovered",
        "utility_source_commit": args.expected_commit,
        "source": manifest["source"], "runtime": public_runtime(installed),
        "producer_runtime": public_runtime(manifest["producer"]),
        "independent_github_job_observed": independent_jobs,
        "external_runner_corroboration_required": True,
        "independent_host_acceptance": "pending_authenticated_job_readback",
        "source_checkout_on_recovery_host": source_checkout_on_recovery_host,
        "github_checkout_workspace_verified_empty": source_checkout_on_recovery_host is False,
        "recovery_inputs": "Transferred installed wheel, harness, complete backup and disposable key only",
        "original_workspace_and_store_removed": True,
        "backup_sha256": verified["backup_sha256"],
        "backup_bytes": (input_dir / "pilot.ccbackup").stat().st_size,
        "database_sha256": imported["database_sha256"],
        "wheel_sha256": installed["wheel_sha256"],
        "store_id": manifest["store_id"], "snapshots_recovered": 2,
        "state_revisions_recovered": 2,
        "baseline": {key: value for key, value in recovered["baseline"].items() if key != "files"},
        "fixed": {key: value for key, value in recovered["fixed"].items() if key != "files"},
        "timings": timings,
        "timing_scope": "Recovery invocation only; excludes artifact download and dependency installation",
        "public_test_material_only": True, "upstream_source_relicensed": False,
        "limitations": [
            "Controlled technical pilot on an isolated copy of an existing project; no user adoption or production deployment.",
            "The baseline check characterizes and reproduces its known oversized-task limit; the isolated change rejects that input.",
            "Only six selected public source files, an acceptance script and source manifest are captured; no Git history or bytecode.",
            "The original project repository is not changed and its source is not relicensed by this pilot.",
            "Distinct job environment values need authenticated GitHub job/runner readback before independent-host acceptance.",
            "The disposable key and backup are public test material in the same account; independent key custody and account-loss recovery are not established.",
            "No actual ChatGPT workspace loss, uncaptured-edit recovery, unattended operation or recovery-time guarantee is exercised.",
        ],
    }
    details = {
        "format_version": 1, "passed": True, "phase": "recovered_details",
        "utility_source_commit": args.expected_commit,
        "producer_environment": manifest["producer"]["environment"],
        "consumer_environment": installed["environment"],
        "verified_transfer_checksums": checked, "recovered": recovered,
    }
    write_json(output / "pilot_consumer_details.json", details)
    write_json(output / "pilot_consumer_report.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    producer = commands.add_parser("prepare")
    producer.add_argument("--assets-dir", required=True, type=Path)
    producer.add_argument("--wheel", required=True, type=Path)
    producer.add_argument("--output", required=True, type=Path)
    producer.add_argument("--key-output", required=True, type=Path)
    producer.add_argument("--commit", required=True)
    consumer = commands.add_parser("recover")
    consumer.add_argument("--input", required=True, type=Path)
    consumer.add_argument("--key-file", required=True, type=Path)
    consumer.add_argument("--output", required=True, type=Path)
    consumer.add_argument("--expected-commit", required=True)
    consumer.add_argument("--require-separate-job", action="store_true")
    args = parser.parse_args()
    try:
        result = prepare(args) if args.command == "prepare" else recover(args)
        print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    except Exception as exc:
        failure = {
            "format_version": 1, "passed": False, "phase": args.command,
            "error_type": type(exc).__name__, "error": str(exc)[:2000],
            "environment": identity(),
        }
        if args.output.is_dir() and not (args.output / "pilot_failure_report.json").exists():
            write_json(args.output / "pilot_failure_report.json", failure)
        print(json.dumps(failure, sort_keys=True), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
