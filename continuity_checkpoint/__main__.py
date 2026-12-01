"""Command-line interface. JSON output is designed to be saved as a handoff."""

import argparse
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys

from . import __version__
from .db import CheckpointError, Store, utcnow


def read_json(path):
    path = Path(path)
    limit = 1024 * 1024
    # NONBLOCK prevents a named pipe from hanging before we can reject it.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise CheckpointError("JSON input must be a regular file without a symlink")
        if info.st_size > limit:
            raise CheckpointError("JSON inputs are limited to 1 MiB")
        payload = handle.read(limit + 1)
        if len(payload) > limit:
            raise CheckpointError("JSON inputs are limited to 1 MiB")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise CheckpointError(f"Duplicate JSON key: {key}")
            result[key] = value
        return result

    def invalid_constant(value):
        raise CheckpointError(f"Invalid JSON numeric constant: {value}")

    return json.loads(payload.decode("utf-8"), object_pairs_hook=unique,
                      parse_constant=invalid_constant)


def resume_packet(store, snapshot_id=None):
    from .ledger import list_actions, load_state
    from .snapshots import verify_snapshot

    with store.read_transaction():
        verification = verify_snapshot(store, snapshot_id)
        manifest = verification["manifest"]
        snapshot_state = load_state(store, manifest["state_revision"])
        latest_state = load_state(store)
        actions = list_actions(store)
        stale = snapshot_state["revision"] != latest_state["revision"]
        instructions = [
            "Use latest_state for current requirements; read its unknowns before continuing.",
            "Restored bytes reflect snapshot_state, not proof that current requirements are implemented.",
            "Workspace freshness was not checked. A non-stale state revision does not prove later file edits were captured.",
            "Reconcile uncertain actions with the external service before any retry.",
            "Do not repeat confirmed actions under the same operation key.",
            "Receipts are caller-supplied; hashes verify integrity, not service authenticity.",
            "Run the project's own acceptance checks after restoring; this packet does not run them.",
        ]
        if stale:
            instructions.insert(0, "The file snapshot predates the latest saved state. Inspect the changed requirements before editing.")
        return {
            "format_version": 1,
            "tool_version": __version__,
            "project": store.project,
            "store_id": store.store_id,
            "schema_version": store.schema_version,
            "generated_utc": utcnow(),
            "verified_snapshot": verification,
            "snapshot_state": snapshot_state,
            "latest_state": latest_state,
            "snapshot_is_stale": stale,
            "workspace_freshness": "not_checked",
            "actions": actions,
            "instructions": instructions,
            "scope": "Local recovery records; no access to hosted ChatGPT internals or hidden conversation state.",
        }


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise CheckpointError(f"Command usage error: {message}")


def parser():
    p = JsonArgumentParser(description="Capture, back up, verify and restore local work (Linux, Python 3.12+).")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--store", help="SQLite file outside the protected workspace; config commands resolve their own store")
    subs = p.add_subparsers(dest="command", required=True)
    handoff = subs.add_parser("handoff-check", help="Check local files against supplied immutable Git identities; no remote authentication or upload")
    handoff.add_argument("--workspace", required=True)
    handoff.add_argument("--expected-commit", required=True, help="Full commit identity obtained through an authenticated provider")
    handoff.add_argument("--expected-tree", required=True, help="Full tree identity from that verified commit")
    handoff.add_argument("--require-path", action="append", help="Tracked handoff file to require; repeat for each path")
    session = subs.add_parser("session-prepare", help="Freeze a committed batch and record publication intent for the authenticated session bridge")
    for name in ("workspace", "batch-id", "repository", "branch", "expected-base", "directory"):
        session.add_argument("--" + name, required=True)
    session_recover = subs.add_parser("session-recover", help="Rebuild a batch plan from its restored store and immutable source snapshot")
    session_recover.add_argument("--batch-id", required=True)
    session_recover.add_argument("--directory", required=True)
    for command in ("session-status", "session-accept-source", "session-backup", "session-accept-backup"):
        session_op = subs.add_parser(command)
        session_op.add_argument("--plan", required=True)
        if command in {"session-accept-source", "session-accept-backup"}:
            session_op.add_argument("--observation", required=True,
                                    help="Normalized observation from the trusted authenticated bridge; JSON alone does not prove authentication")
        if command in {"session-backup", "session-accept-backup"}:
            if command == "session-backup":
                session_op.add_argument("--target", required=True)
                session_op.add_argument("--workspace", required=True,
                                        help="Current protected Git checkout; backup must be outside this project")
            session_op.add_argument("--key-file", required=True)
            session_op.add_argument("--timeout", type=float, default=30.0)
    init = subs.add_parser("init", help="Create a new store")
    init.add_argument("--project", required=True)
    state = subs.add_parser("state", help="Save a complete requirement/decision state")
    state.add_argument("--file", required=True)
    state.add_argument("--expected-revision", type=int, required=True)
    snap = subs.add_parser("snapshot", help="Capture only explicitly selected paths")
    snap.add_argument("--workspace", required=True)
    snap.add_argument("--include", action="append", required=True)
    for command in ("verify", "resume"):
        command_parser = subs.add_parser(command)
        command_parser.add_argument("--snapshot")
    restore = subs.add_parser("restore", help="Restore to a new, absent directory")
    restore.add_argument("--snapshot", required=True)
    restore.add_argument("--target", required=True)
    begin = subs.add_parser("action-begin", help="Record intent before an external operation")
    begin.add_argument("--key", required=True)
    begin.add_argument("--intent", required=True)
    confirm = subs.add_parser("action-confirm", help="Record a supplied response or service readback")
    confirm.add_argument("--key", required=True)
    confirm.add_argument("--receipt", required=True)
    subs.add_parser("actions")
    verify_all = subs.add_parser("verify-store", help="Verify every retained snapshot, state and action")
    verify_all.add_argument("--timeout", type=float, default=30.0)
    keygen = subs.add_parser("backup-keygen", help="Create a new private 32-byte backup encryption key")
    keygen.add_argument("--target", required=True)
    export = subs.add_parser("backup-export", help="Create a verified immutable complete-store backup")
    export.add_argument("--target", required=True)
    check_backup = subs.add_parser("backup-verify", help="Verify archive, complete store and optional encryption")
    check_backup.add_argument("--file", required=True)
    restore_db = subs.add_parser("backup-import", help="Recover a complete store to a new path")
    restore_db.add_argument("--file", required=True)
    restore_db.add_argument("--target", required=True)
    migrate = subs.add_parser("migrate", help="Upgrade a legacy store after a verified backup")
    migrate.add_argument("--backup", required=True, help="New pre-upgrade backup file")
    prune = subs.add_parser("prune", help="Plan snapshot retention; --apply requires a new backup")
    prune.add_argument("--keep-latest", type=int, required=True)
    prune.add_argument("--apply", action="store_true")
    prune.add_argument("--backup", help="New full backup file required when applying deletion")
    for command in (export, check_backup, restore_db, migrate, prune):
        command.add_argument("--key-file", help="Separate owner-only 32-byte encryption key; omission uses plaintext backups")
        command.add_argument("--timeout", type=float, default=30.0, help="Cooperative time budget in seconds")
    for command in ("capture", "watch", "status", "health"):
        op = subs.add_parser(command)
        op.add_argument("--config", required=True)
        if command == "watch":
            op.add_argument("--max-cycles", type=int)
        if command == "health":
            op.add_argument("--max-age", type=float)
            op.add_argument("--require-running", action="store_true")
            op.add_argument("--min-free-bytes", type=int,
                            help="Minimum available bytes on the store filesystem")
            op.add_argument("--max-database-bytes", type=int,
                            help="Database size at which health fails before the backup format limit")
            op.add_argument("--max-table-records", type=int,
                            help="Per-table record count at which health fails")
    for command in ("backup-cycle", "backup-status", "backup-health"):
        op = subs.add_parser(command)
        op.add_argument("--config", required=True, help="Separate complete-backup configuration")
        if command == "backup-health":
            op.add_argument("--max-age", type=float)
    return p


def main(argv=None):
    try:
        args = parser().parse_args(argv)
        from .ledger import begin_action, confirm_action, list_actions, save_state
        from .snapshots import create_snapshot, restore_snapshot, verify_snapshot
        exit_code = 0
        stream = False
        detached = {"handoff-check", "backup-keygen", "backup-verify", "backup-import", "capture", "watch", "status", "health",
                    "backup-cycle", "backup-status", "backup-health"}
        if args.command in detached:
            if args.store:
                raise CheckpointError("This command resolves its own inputs; do not also pass --store")
            from .backup import generate_backup_key, verify_backup, import_backup
            if args.command == "handoff-check":
                from .handoff import check_handoff
                result = check_handoff(args.workspace, args.expected_commit, args.expected_tree,
                                       required_paths=args.require_path)
                exit_code = 0 if result["passed"] else 3
            elif args.command == "backup-keygen":
                result = generate_backup_key(args.target)
            elif args.command == "backup-verify":
                result = verify_backup(args.file, key_path=args.key_file, timeout=args.timeout)
            elif args.command == "backup-import":
                result = import_backup(args.file, args.target, key_path=args.key_file, timeout=args.timeout)
            elif args.command in {"backup-cycle", "backup-status", "backup-health"}:
                from .backup_runner import load_backup_config, run_backup_cycle, backup_status, assess_backup_health
                config = load_backup_config(args.config)
                if args.command == "backup-cycle":
                    result = run_backup_cycle(config)
                elif args.command == "backup-status":
                    result = backup_status(config)
                else:
                    result = assess_backup_health(config, max_age=args.max_age)
                    exit_code = 0 if result["healthy"] else 3
            else:
                from .project import load_project
                from .runner import run_once, watch, runner_status
                from .health import assess_health
                config = load_project(args.config)
                if args.command == "capture":
                    result = run_once(config)
                    exit_code = 0 if result["ok"] else 3
                elif args.command == "status":
                    result = runner_status(config)
                elif args.command == "health":
                    result = assess_health(config, max_age=args.max_age, require_running=args.require_running,
                                           min_free_bytes=args.min_free_bytes,
                                           max_database_bytes=args.max_database_bytes,
                                           max_table_records=args.max_table_records)
                    exit_code = 0 if result["healthy"] else 3
                else:
                    stream = True
                    result = watch(config, max_cycles=args.max_cycles, on_result=lambda event: print(
                        json.dumps({"event": "capture", **event}, ensure_ascii=False, allow_nan=False), flush=True))
                    result = {"event": "watch_stopped", **result}
                    if not result.get("stop_requested") and not result.get("last_cycle_verified"):
                        exit_code = 3
        elif not args.store:
            raise CheckpointError("This command requires --store before the command name")
        elif args.command == "init":
            with Store.initialize(args.store, args.project) as store:
                result = {"created": True, "project": store.project, "store": str(store.path),
                          "store_id": store.store_id, "schema_version": store.schema_version,
                          "warning": "Keep this store on persistent storage; losing workspace and store loses the checkpoint."}
        else:
            with Store(args.store) as store:
                match args.command:
                    case "session-prepare":
                        from .session import prepare_session
                        result = prepare_session(store, workspace=args.workspace, batch_id=args.batch_id,
                                                 repository=args.repository, branch=args.branch,
                                                 expected_base=args.expected_base, directory=args.directory)
                    case "session-recover":
                        from .session import recover_session
                        result = recover_session(store, batch_id=args.batch_id, directory=args.directory)
                    case "session-status" | "session-accept-source" | "session-backup" | "session-accept-backup":
                        from .session import read_session, session_status, accept_source, prepare_session_backup, accept_backup
                        plan = read_session(args.plan)
                        if args.command == "session-status":
                            result = session_status(store, plan)
                        elif args.command == "session-accept-source":
                            result = accept_source(store, plan, read_json(args.observation))
                        elif args.command == "session-backup":
                            result = prepare_session_backup(store, plan, target=args.target,
                                                            workspace=args.workspace, key_file=args.key_file,
                                                            timeout=args.timeout)
                        else:
                            result = accept_backup(store, plan, read_json(args.observation),
                                                   key_file=args.key_file, timeout=args.timeout)
                    case "state":
                        result = save_state(store, read_json(args.file), expected_revision=args.expected_revision)
                    case "snapshot":
                        result = create_snapshot(store, args.workspace, args.include)
                    case "verify":
                        result = verify_snapshot(store, args.snapshot)
                    case "restore":
                        result = restore_snapshot(store, args.snapshot, args.target)
                    case "resume":
                        result = resume_packet(store, args.snapshot)
                    case "action-begin":
                        result = begin_action(store, args.key, read_json(args.intent))
                    case "action-confirm":
                        result = confirm_action(store, args.key, read_json(args.receipt))
                    case "actions":
                        result = list_actions(store)
                    case "verify-store":
                        from .maintenance import verify_store
                        result = verify_store(store, timeout=args.timeout)
                    case "backup-export":
                        from .backup import export_backup
                        result = export_backup(store, args.target, key_path=args.key_file, timeout=args.timeout)
                    case "migrate":
                        from .maintenance import migrate_store
                        result = migrate_store(store, args.backup, key_path=args.key_file, timeout=args.timeout)
                    case "prune":
                        from .maintenance import prune_snapshots
                        result = prune_snapshots(store, args.keep_latest, backup_path=args.backup,
                                                key_path=args.key_file, apply=args.apply, timeout=args.timeout)
        print(json.dumps(result, ensure_ascii=False, indent=None if stream else 2, allow_nan=False), flush=True)
        return exit_code
    except (CheckpointError, OSError, sqlite3.Error, ValueError, TypeError, KeyError, RecursionError) as exc:
        print(json.dumps({"ok": False, "error": str(exc), "type": type(exc).__name__}), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(json.dumps({"ok": False, "error": "Interrupted; inspect the last committed checkpoint before resuming."}), file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
