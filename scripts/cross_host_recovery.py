#!/usr/bin/env python3
"""Transfer a disposable encrypted recovery fixture between independent CI jobs.

Run with the tested distribution installed in an isolated environment and -I.
The key is generated for synthetic data only and is transported as a separate
short-lived CI artifact. This does not exercise real operational key custody.
"""

from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import time


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path, value):
    with path.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, sort_keys=True, allow_nan=False)
        handle.write("\n")


def read_json(path):
    require(path.is_file() and not path.is_symlink(), "Expected a regular JSON fixture file")
    require(path.stat().st_size <= 1024 * 1024, "Fixture JSON exceeds 1 MiB")
    return json.loads(path.read_text(encoding="utf-8"))


def identity():
    machine_id = Path("/etc/machine-id")
    return {
        "hostname": platform.node(),
        "machine_id_sha256": digest(machine_id) if machine_id.is_file() else None,
        "operating_system": platform.system(),
        "python": platform.python_version(),
        "github_actions": os.environ.get("GITHUB_ACTIONS") == "true",
        "runner_environment": os.environ.get("RUNNER_ENVIRONMENT"),
        "runner_name": os.environ.get("RUNNER_NAME"),
        "repository": os.environ.get("GITHUB_REPOSITORY"),
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "job": os.environ.get("GITHUB_JOB"),
        "commit": os.environ.get("GITHUB_SHA"),
    }


def separate_hosted_jobs(producer, consumer, expected_commit):
    """Check workflow/job binding; runner assignment needs external readback.

    Hostnames, machine IDs and runner names are observations, not unique runner
    identifiers. Release acceptance must also authenticate the actual GitHub
    job records and require distinct nonzero runner IDs for these jobs.
    """
    if not isinstance(producer, dict) or not isinstance(consumer, dict):
        return False
    for environment in (producer, consumer):
        if (environment.get("github_actions") is not True or
                environment.get("runner_environment") != "github-hosted"):
            return False
        if any(not isinstance(environment.get(key), str) or not environment[key]
               for key in ("repository", "run_id", "run_attempt", "job", "commit")):
            return False
    return (all(producer[key] == consumer[key] for key in ("repository", "run_id", "run_attempt", "commit"))
            and producer["commit"] == expected_commit
            and producer["job"] != consumer["job"])


def installed_identity():
    import continuity_checkpoint
    import cryptography

    module = Path(continuity_checkpoint.__file__).resolve()
    require(sys.prefix != sys.base_prefix, "Run this fixture in a dedicated virtual environment")
    require(module.is_relative_to(Path(sys.prefix).resolve()), "The package must load from the installed environment")
    version = importlib.metadata.version("continuity-checkpoint")
    require(version == continuity_checkpoint.__version__, "Installed package version mismatch")
    require(cryptography.__version__.split(".")[0] == "50", "This fixture requires cryptography 50.x")
    require(Path(cryptography.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()),
            "Encryption dependency must be installed in the dedicated environment")
    return {"version": version, "module_file": str(module),
            "cryptography": cryptography.__version__, "environment": identity()}


def state(revised=False):
    value = {
        "goal": "Recover this synthetic login project and preserve later decisions.",
        "requirements": [{"id": "R1", "text": "Keep the original horizontal login layout.",
                          "status": "active", "superseded_by": None}],
        "decisions": [{"id": "D1", "text": "Reconcile an uncertain effect before retrying."}],
        "next_steps": ["Run the restored fixture's acceptance check."],
        "unknowns": ["All files and external operations in this fixture are synthetic."],
    }
    if revised:
        value["requirements"][0].update(status="superseded", superseded_by="R2")
        value["requirements"].append({"id": "R2", "text": "Change the login layout to stacked after recovery.",
                                      "status": "active", "superseded_by": None})
        value["next_steps"] = ["Apply R2; the restored snapshot intentionally still implements R1."]
    return value


def fixture_content():
    return {
        "source/login.json": b'{"layout":"horizontal","label":"Email","input":"email"}\n',
        "source/binary.bin": bytes(range(256)) * 17,
        "source/run.sh": b"#!/bin/sh\nprintf '%s\\n' synthetic-only\n",
        "source/acceptance.py": (
            "import json\nfrom pathlib import Path\n"
            "value = json.loads(Path(__file__).with_name('login.json').read_text())\n"
            "assert value == {'layout': 'horizontal', 'label': 'Email', 'input': 'email'}\n"
            "print('synthetic application accepted')\n"
        ).encode(),
    }


def action_intent():
    return {"operation": "synthetic-publish", "resource": "fixture-only", "operation_id": "lost-ack-001"}


def prepare(args):
    from continuity_checkpoint.backup import export_backup, generate_backup_key, verify_backup
    from continuity_checkpoint.db import Store
    from continuity_checkpoint.ledger import begin_action, confirm_action, save_state
    from continuity_checkpoint.snapshots import create_snapshot

    installed = installed_identity()
    output, key_output, wheel = args.output.resolve(), args.key_output.resolve(), args.wheel.resolve()
    require(not key_output.is_relative_to(output) and not output.is_relative_to(key_output),
            "Synthetic key and fixture must have separate artifact directories")
    require(wheel.is_file() and wheel.suffix == ".whl", "Expected a built wheel")
    require(len(args.commit) in (40, 64) and all(c in "0123456789abcdef" for c in args.commit),
            "Expected a full lowercase source commit identity")
    output.mkdir(mode=0o700)
    key_output.mkdir(mode=0o700)
    key = key_output / "synthetic-fixture-key.bin"
    generate_backup_key(key)
    content = fixture_content()
    receipt = {"external_id": "synthetic-completed-001", "observed_at": datetime.now(timezone.utc).isoformat(),
               "verification": "service_readback", "result": {"synthetic": True, "completed": True}}
    with tempfile.TemporaryDirectory(prefix="continuity-cross-host-original-") as temp:
        original = Path(temp)
        workspace = original / "workspace"
        (workspace / "source/empty").mkdir(parents=True)
        (workspace / "source/empty").chmod(0o750)
        for name, data in content.items():
            target = workspace / name
            target.write_bytes(data)
            target.chmod(0o750 if name.endswith(".sh") else 0o640)
        with Store.initialize(original / "fixture.sqlite3", "synthetic-cross-host-recovery") as store:
            save_state(store, state(), expected_revision=0)
            snapshot = create_snapshot(store, workspace, ["source"])
            save_state(store, state(True), expected_revision=1)
            begin_action(store, "confirmed", {"operation": "synthetic-completed"})
            confirm_action(store, "confirmed", receipt)
            attempted = begin_action(store, "lost-ack", action_intent())
            require(attempted["new_attempt_recorded"], "Synthetic uncertain action was not recorded")
            exported = export_backup(store, output / "fixture.ccbackup", key_path=key)
            verified = verify_backup(output / "fixture.ccbackup", key_path=key)
            require(exported["backup_sha256"] == verified["backup_sha256"] and verified["encrypted"],
                    "Prepared encrypted backup failed readback")
            store_id = store.store_id
    require(not original.exists(), "Original synthetic workspace and store were not removed")
    shutil.copyfile(wheel, output / wheel.name)
    shutil.copyfile(Path(__file__).resolve(), output / "cross_host_recovery.py")
    external = {"synthetic": True, "operation_id": "lost-ack-001", "resource": "fixture-only",
                "external_id": "synthetic-lost-ack-effect-001", "effect_count": 1,
                "observed_at": datetime.now(timezone.utc).isoformat()}
    write_json(output / "synthetic-service-readback.json", external)
    manifest = {
        "format_version": 1, "synthetic_only": True, "source_commit": args.commit,
        "producer": installed, "wheel": {"name": wheel.name, "sha256": digest(wheel)},
        "store_id": store_id, "snapshot_id": snapshot["id"], "backup": exported,
        "snapshot_state": state(), "latest_state": state(True), "confirmed_receipt": receipt,
        "files": {name: {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
                         "mode": 0o750 if name.endswith(".sh") else 0o640} for name, data in content.items()},
        "empty_directory": {"path": "source/empty", "original_mode": 0o750, "restored_mode": 0o700},
        "original_fixture_removed": True,
    }
    write_json(output / "fixture.json", manifest)
    report = {"passed": True, "phase": "prepared", "synthetic_only": True,
              "source_commit": args.commit, "installed": installed, "store_id": store_id,
              "snapshot_id": snapshot["id"], "backup_sha256": exported["backup_sha256"],
              "original_fixture_removed": True, "cross_host_recovery_completed": False,
              "key_scope": "Disposable fixture only; stored in a distinct CI artifact, not independent custody."}
    write_json(output / "producer_report.json", report)
    with (output / "SHA256SUMS.txt").open("x", encoding="utf-8") as handle:
        for path in sorted(output.iterdir()):
            if path.name != "SHA256SUMS.txt":
                handle.write(digest(path) + "  " + path.name + "\n")
    return report


def recover(args):
    from continuity_checkpoint.__main__ import resume_packet
    from continuity_checkpoint.backup import import_backup, verify_backup
    from continuity_checkpoint.db import Store
    from continuity_checkpoint.ledger import begin_action, confirm_action, list_actions
    from continuity_checkpoint.maintenance import verify_store
    from continuity_checkpoint.snapshots import restore_snapshot

    started = time.perf_counter()
    installed = installed_identity()
    input_dir, output, key = args.input.resolve(), args.output.resolve(), args.key_file.resolve()
    require(not output.is_relative_to(input_dir), "Recovered state must be outside the transferred fixture")
    output.mkdir(mode=0o700)
    manifest = read_json(input_dir / "fixture.json")
    require(manifest["format_version"] == 1 and manifest["synthetic_only"] is True,
            "Only this synthetic fixture format is supported")
    require(manifest["source_commit"] == args.expected_commit, "Transferred fixture source commit mismatch")
    require(installed["version"] == manifest["producer"]["version"], "Consumer installed a different package version")
    producer_env, consumer_env = manifest["producer"]["environment"], installed["environment"]
    separate_jobs = separate_hosted_jobs(producer_env, consumer_env, args.expected_commit)
    if args.require_separate_job:
        require(separate_jobs, "Distinct GitHub-hosted jobs with matching workflow identities are required")
    checked = []
    for line in (input_dir / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines():
        checksum, name = line.split("  ", 1)
        require(Path(name).name == name and name not in (".", ".."), "Invalid transferred fixture filename")
        require(digest(input_dir / name) == checksum, "Transferred fixture hash mismatch: " + name)
        checked.append(name)
    require(set(checked) == {"fixture.ccbackup", "fixture.json", "producer_report.json",
                             "synthetic-service-readback.json", "cross_host_recovery.py", manifest["wheel"]["name"]},
            "Transferred fixture inventory mismatch")
    require(digest(input_dir / manifest["wheel"]["name"]) == manifest["wheel"]["sha256"], "Wheel digest mismatch")
    require(digest(Path(__file__).resolve()) == digest(input_dir / "cross_host_recovery.py"), "Recovery script differs from producer")
    require(key.is_file() and not key.is_symlink() and key.stat().st_size == 32, "Expected the separate synthetic key")
    # GitHub artifact extraction normalizes permissions; reinstate the key's
    # owner-only mode before the installed library's key validation.
    key.chmod(0o600)
    backup = input_dir / "fixture.ccbackup"
    verified = verify_backup(backup, key_path=key)
    require(verified["backup_sha256"] == manifest["backup"]["backup_sha256"], "Backup digest mismatch")
    database = output / "recovered.sqlite3"
    imported = import_backup(backup, database, key_path=key)
    require(imported["database_sha256"] == manifest["backup"]["database_sha256"], "Imported database bytes changed")
    target = output / "restored"
    with Store(database) as store:
        require(verify_store(store)["verified"], "Imported store failed complete verification")
        packet = resume_packet(store, manifest["snapshot_id"])
        require(packet["store_id"] == manifest["store_id"], "Store identity changed")
        require(packet["snapshot_state"]["revision"] == 1 and packet["latest_state"]["revision"] == 2
                and packet["snapshot_state"]["state"] == state()
                and packet["latest_state"]["state"] == state(True)
                and packet["snapshot_is_stale"], "State supersession or snapshot freshness was lost")
        actions = {action["key"]: action for action in packet["actions"]}
        require(actions["confirmed"]["receipt"] == manifest["confirmed_receipt"]
                and actions["confirmed"]["disposition"] == "do_not_repeat"
                and actions["lost-ack"]["disposition"] == "reconcile_before_retry", "Action history changed")
        restore_snapshot(store, manifest["snapshot_id"], target)
        before = begin_action(store, "lost-ack", action_intent())
        require(not before["new_attempt_recorded"] and before["disposition"] == "reconcile_before_retry",
                "Lost acknowledgment incorrectly authorized a retry")
        external = read_json(input_dir / "synthetic-service-readback.json")
        require(external["synthetic"] is True and external["effect_count"] == 1
                and external["operation_id"] == action_intent()["operation_id"]
                and external["resource"] == action_intent()["resource"], "Synthetic readback does not match intent")
        confirmation = {"external_id": external["external_id"], "observed_at": external["observed_at"],
                        "verification": "service_readback", "result": copy.deepcopy(external)}
        confirm_action(store, "lost-ack", confirmation)
        after = begin_action(store, "lost-ack", action_intent())
        require(not after["new_attempt_recorded"] and after["disposition"] == "do_not_repeat"
                and after["event_count"] == 2, "Reconciled operation was not retained")
        require(sum(action["event_count"] for action in list_actions(store)) == 4,
                "Reconciliation created an extra action event")
        require(verify_store(store)["verified"], "Post-reconciliation store failed verification")
    inventory = {}
    for name, expected in manifest["files"].items():
        path = target / name
        observed = {"sha256": digest(path), "bytes": path.stat().st_size, "mode": stat.S_IMODE(path.stat().st_mode)}
        require(observed == expected, "Restored bytes or mode mismatch: " + name)
        inventory[name] = observed
    empty = target / manifest["empty_directory"]["path"]
    require(empty.is_dir() and not list(empty.iterdir())
            and stat.S_IMODE(empty.stat().st_mode) == manifest["empty_directory"]["restored_mode"],
            "Empty directory was not restored with the documented private permissions")
    application = subprocess.run([sys.executable, "-I", str(target / "source/acceptance.py")],
                                 cwd=target, capture_output=True, text=True, timeout=15)
    require(application.returncode == 0 and application.stdout.strip() == "synthetic application accepted",
            "Restored synthetic application failed acceptance")
    report = {"passed": True, "phase": "recovered", "synthetic_only": True,
              "source_commit": args.expected_commit, "producer": manifest["producer"], "consumer": installed,
              "independent_github_job_observed": separate_jobs, "original_fixture_removed": manifest["original_fixture_removed"],
              "external_runner_corroboration_required": True,
              "runner_identity_basis": "Workflow-bound distinct GitHub-hosted jobs; authenticate job runner IDs separately before independent-host acceptance.",
              "backup_sha256": verified["backup_sha256"], "database_sha256": imported["database_sha256"],
              "store_id": manifest["store_id"], "snapshot_id": manifest["snapshot_id"],
              "files": inventory, "empty_directory": manifest["empty_directory"],
              "snapshot_state_revision": 1, "latest_state_revision": 2,
              "snapshot_staleness_preserved": True, "uncertain_action_reconciled_without_reexecution": True,
              "synthetic_effect_count": 1, "action_events_after_reconciliation": 4,
              "application_acceptance": application.stdout.strip(),
              "elapsed_after_download_seconds": round(time.perf_counter() - started, 6),
              "limitations": ["Synthetic fixture only; no actual operational database or encryption key was transferred.",
                              "Separate artifacts in one GitHub account do not establish independent key custody or account-loss recovery.",
                              "Hostnames, machine IDs and runner names are not uniqueness proofs; actual assigned runner IDs require authenticated GitHub job readback.",
                              "The lost-ack readback is a synthetic service record, not authenticated external-service evidence.",
                              "No actual ChatGPT expiration, power loss, unattended service or recovery-time guarantee was exercised."]}
    write_json(output / "consumer_report.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    producer = commands.add_parser("prepare")
    producer.add_argument("--wheel", type=Path, required=True)
    producer.add_argument("--output", type=Path, required=True)
    producer.add_argument("--key-output", type=Path, required=True)
    producer.add_argument("--commit", required=True)
    consumer = commands.add_parser("recover")
    consumer.add_argument("--input", type=Path, required=True)
    consumer.add_argument("--key-file", type=Path, required=True)
    consumer.add_argument("--output", type=Path, required=True)
    consumer.add_argument("--expected-commit", required=True)
    consumer.add_argument("--require-separate-job", action="store_true")
    args = parser.parse_args()
    try:
        result = prepare(args) if args.command == "prepare" else recover(args)
        print(json.dumps(result, indent=2, sort_keys=True))
    except Exception as exc:
        failure = {"passed": False, "phase": args.command, "error_type": type(exc).__name__, "error": str(exc)[:1000]}
        observed = identity()
        failure["producer_environment"] = observed if args.command == "prepare" else None
        failure["consumer_environment"] = observed if args.command == "recover" else None
        if args.command == "recover":
            try:
                source = read_json(args.input / "fixture.json")["producer"]["environment"]
                if isinstance(source, dict):
                    failure["producer_environment"] = {key: source.get(key) for key in observed}
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                # Preserve the original error and explicitly unavailable evidence.
                pass
        if args.output.is_dir() and not (args.output / "failure_report.json").exists():
            write_json(args.output / "failure_report.json", failure)
        print(json.dumps(failure), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
