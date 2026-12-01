"""Frozen session publication and recovery, with an explicit trusted bridge.

This module never authenticates or calls a provider. ``accept_*`` consumes
observations supplied by the authorized bridge; transport labels identify that
contract, not cryptographic proof of origin. Source bytes and restored backups
are independently checked. Provider effects and local acknowledgments cannot be
one transaction: unconfirmed intents must be reconciled before retrying.
"""

from contextlib import contextmanager
import base64
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time

from .backup import export_backup, import_backup, verify_backup
from .db import CheckpointError, Store, _checked_path, canonical, digest
from .handoff import _git, _object_hash, _oid, _text, _tree_hash, check_handoff
from .ledger import begin_action, confirm_action, list_actions, load_state, _timestamp, _unique_pairs
from .runner import _fsync_directory, _private_fd
from .snapshots import create_snapshot, verify_snapshot, _rename_noreplace


MAX_SOURCE_BYTES = 8 * 1024 * 1024
MAX_SOURCE_FILES = 2000
MAX_PAYLOAD_BYTES = 64 * 1024 * 1024
MAX_PLAN_BYTES = 64 * 1024
PLAN_FIELDS = {"format", "version", "batch_id", "project", "store_id", "repository", "branch",
               "expected_base", "local_commit", "source_tree", "commit_message", "snapshot_id",
               "snapshot_manifest_sha256", "state_revision", "state_sha256", "source_file_count",
               "source_bytes", "payload_sha256", "plan_sha256"}


def _batch(value):
    if type(value) is not str or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", value) is None:
        raise CheckpointError("Session batch ID must be a bounded filename-safe identifier")
    return value


def _keys(batch):
    _batch(batch)
    return "session:" + batch + ":source", "session:" + batch + ":backup"


def _destinations(repository, branch):
    if (type(repository) is not str or
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9][A-Za-z0-9._-]{0,99}", repository) is None):
        raise CheckpointError("Session repository must be an explicit owner/name")
    if (type(branch) is not str or not 1 <= len(branch) <= 200 or
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", branch) is None or
            ".." in branch or "//" in branch or branch.endswith(("/", ".")) or
            any(p.startswith(".") or p.endswith(".lock") for p in branch.split("/")) or
            branch in ("main", "master", "HEAD")):
        raise CheckpointError("Session publication requires an explicit non-default batch branch")


@contextmanager
def _lock(store):
    fd = _private_fd(Path(str(store.path) + ".session.lock"), os.O_RDWR | os.O_CREAT)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CheckpointError("Another session operation is active for this store") from exc
        yield
    finally:
        os.close(fd)


def _validate_plan(plan):
    if type(plan) is not dict or set(plan) != PLAN_FIELDS:
        raise CheckpointError("Unsupported or incomplete session plan")
    if plan["format"] != "continuity-session" or type(plan["version"]) is not int or plan["version"] != 1:
        raise CheckpointError("Unsupported session plan version")
    _batch(plan["batch_id"])
    _destinations(plan["repository"], plan["branch"])
    for key in ("expected_base", "local_commit", "source_tree"):
        if not _oid(plan[key], 40):
            raise CheckpointError("The GitHub session profile requires SHA-1 Git identities")
    for key in ("store_id", "snapshot_id"):
        if type(plan[key]) is not str or re.fullmatch(r"[0-9a-f]{32}", plan[key]) is None:
            raise CheckpointError("Session store and snapshot identities must be complete")
    for key in ("snapshot_manifest_sha256", "state_sha256", "payload_sha256", "plan_sha256"):
        if not _oid(plan[key], 64):
            raise CheckpointError("Session checksum is invalid")
    for key, low, high in (("state_revision", 1, 2**63 - 1),
                           ("source_file_count", 1, MAX_SOURCE_FILES),
                           ("source_bytes", 0, MAX_SOURCE_BYTES)):
        if type(plan[key]) is not int or not low <= plan[key] <= high:
            raise CheckpointError("Session counters exceed the supported bounds")
    if type(plan["project"]) is not str or not 1 <= len(plan["project"]) <= 200:
        raise CheckpointError("Session project identity is invalid")
    message = _message(plan["batch_id"], plan["source_tree"])
    if plan["commit_message"] != message:
        raise CheckpointError("Session commit message is not bound to its batch and tree")
    sealed = {k: v for k, v in plan.items() if k != "plan_sha256"}
    if digest(canonical(sealed).encode()) != plan["plan_sha256"]:
        raise CheckpointError("Session plan checksum mismatch")
    if len(canonical(plan).encode()) > MAX_PLAN_BYTES:
        raise CheckpointError("Session plan exceeds its bounded size")


def _message(batch, tree):
    return f"Continuity checkpoint batch {batch}\n\nContinuity-Session: {batch}\nContinuity-Tree: {tree}"


def _action(store, key):
    return next((a for a in list_actions(store) if a["key"] == key), None)


def _bound(store, plan):
    _validate_plan(plan)
    if store.store_id != plan["store_id"] or store.project != plan["project"]:
        raise CheckpointError("Session plan belongs to a different store")
    action = _action(store, _keys(plan["batch_id"])[0])
    if action is None or action["intent"] != {"operation": "session_source_publication", "plan": plan}:
        raise CheckpointError("Session plan does not match its immutable source intent")
    verified = verify_snapshot(store, plan["snapshot_id"])
    if (verified["manifest_sha256"] != plan["snapshot_manifest_sha256"] or
            verified["manifest"]["state_revision"] != plan["state_revision"] or
            verified["manifest"]["state_sha256"] != plan["state_sha256"]):
        raise CheckpointError("Session snapshot/state binding is invalid")
    return action


def _payload(store, snapshot_id):
    with store.read_transaction():
        return _payload_in_transaction(store, snapshot_id)


def _payload_in_transaction(store, snapshot_id):
    verified = verify_snapshot(store, snapshot_id)
    files = verified["manifest"]["files"]
    if len(files) > MAX_SOURCE_FILES or sum(f["size"] for f in files) > MAX_SOURCE_BYTES:
        raise CheckpointError("Session source exceeds its bounded transfer profile")
    entries, blobs, identity = [], {}, {}
    for item in files:
        data = bytes(store.conn.execute("SELECT data FROM blobs WHERE sha256=?", (item["sha256"],)).fetchone()[0])
        oid = _object_hash("blob", data, "sha1")
        mode = "100755" if item["mode"] & stat.S_IXUSR else "100644"
        entry = {"path": item["path"], "mode": mode, "type": "blob"}
        try:
            entry["content"] = data.decode("utf-8")
        except UnicodeDecodeError:
            entry["sha"] = oid
            blobs[oid] = {"sha": oid, "content": base64.b64encode(data).decode("ascii"), "encoding": "base64"}
        entries.append(entry)
        identity[item["path"]] = {"git_mode": mode, "git_blob": oid}
    payload = {"tree_elements": entries, "blobs": [blobs[key] for key in sorted(blobs)]}
    encoded = (canonical(payload) + "\n").encode("utf-8")
    if len(encoded) > MAX_PAYLOAD_BYTES:
        raise CheckpointError("Session payload exceeds its bounded size")
    return encoded, _tree_hash(identity, "sha1"), verified


def _read_private(path, maximum):
    path = _checked_path(path)
    fd = _private_fd(path, os.O_RDONLY)
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(maximum + 1)
    if len(data) > maximum:
        raise CheckpointError("Session file exceeds its bounded size")
    return data


def _write_once(path, data):
    """Publish a private file atomically; retries can only reuse identical bytes."""
    if path.exists() or path.is_symlink():
        if _read_private(path, max(len(data), MAX_PLAN_BYTES)) != data:
            raise CheckpointError("Existing session artifact differs; preserve it and reconcile")
        return
    fd, temporary = tempfile.mkstemp(prefix=".session-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _rename_noreplace(parent_fd, Path(temporary).name, path.name)
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _materialize(store, plan, directory, *, workspace=None):
    directory = _checked_path(directory)
    if workspace is not None and (directory == workspace or directory.is_relative_to(workspace)):
        raise CheckpointError("Session artifacts must be outside the protected workspace")
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.stat()
    if not directory.is_dir() or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise CheckpointError("Session directory must be owner-private")
    payload, tree, _ = _payload(store, plan["snapshot_id"])
    if tree != plan["source_tree"] or digest(payload) != plan["payload_sha256"]:
        raise CheckpointError("Frozen session payload no longer matches its immutable plan")
    _write_once(directory / "source-payload.json", payload)
    _write_once(directory / "plan.json", (canonical(plan) + "\n").encode())
    _fsync_directory(directory.parent)
    return {"prepared": True, "plan": plan, "plan_path": str(directory / "plan.json"),
            "payload_path": str(directory / "source-payload.json")}


def read_session(path):
    try:
        plan = json.loads(_read_private(path, MAX_PLAN_BYTES), object_pairs_hook=_unique_pairs)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise CheckpointError("Session plan is not bounded valid JSON") from exc
    _validate_plan(plan)
    return plan


def prepare_session(store, *, workspace, batch_id, repository, branch, expected_base, directory):
    """Freeze one clean local single-parent commit and record publication intent.

    The local commit is a provenance identity. GitHub's connector assigns its
    own author/date, so the remote commit can differ while tree/parent match.
    """
    _batch(batch_id)
    _destinations(repository, branch)
    if not _oid(expected_base, 40):
        raise CheckpointError("Expected base must be a complete GitHub commit identity")
    workspace = _checked_path(workspace)
    destination = _checked_path(directory)
    if destination == workspace or destination.is_relative_to(workspace):
        raise CheckpointError("Session artifacts must be outside the protected workspace")
    with _lock(store):
        deadline = time.monotonic() + 30.0
        head = _text(_git(workspace, ["rev-parse", "--verify", "HEAD"], deadline))
        tree = _text(_git(workspace, ["rev-parse", "--verify", "HEAD^{tree}"], deadline))
        parents = _text(_git(workspace, ["rev-list", "--parents", "-n", "1", "HEAD"], deadline)).split()[1:]
        if parents != [expected_base]:
            raise CheckpointError("Session source must be one committed batch directly above its expected base")
        checked = check_handoff(workspace, head, tree)
        if not checked["passed"]:
            raise CheckpointError("Session preparation requires an exact clean committed workspace")
        files = checked["source_manifest"]["files"]
        if len(files) > MAX_SOURCE_FILES or sum(f["bytes"] for f in files) > MAX_SOURCE_BYTES:
            raise CheckpointError("Session source exceeds its bounded transfer profile")
        existing = _action(store, _keys(batch_id)[0])
        if existing is not None:
            plan = existing["intent"].get("plan")
            _bound(store, plan)
            if any(plan[k] != value for k, value in (("repository", repository), ("branch", branch),
                   ("expected_base", expected_base), ("local_commit", head), ("source_tree", tree))):
                raise CheckpointError("Session batch ID is already bound to different source or destination")
            return _materialize(store, plan, directory, workspace=workspace)
        snapshot = create_snapshot(store, workspace, [f["path"] for f in files], deduplicate=True)
        payload, captured_tree, verified = _payload(store, snapshot["id"])
        if captured_tree != tree or not check_handoff(workspace, head, tree)["passed"]:
            raise CheckpointError("Workspace changed while freezing the session")
        plan = {"format": "continuity-session", "version": 1, "batch_id": batch_id,
                "project": store.project, "store_id": store.store_id, "repository": repository,
                "branch": branch, "expected_base": expected_base, "local_commit": head,
                "source_tree": tree, "commit_message": _message(batch_id, tree),
                "snapshot_id": snapshot["id"], "snapshot_manifest_sha256": verified["manifest_sha256"],
                "state_revision": snapshot["state_revision"], "state_sha256": snapshot["state_sha256"],
                "source_file_count": len(files), "source_bytes": sum(f["bytes"] for f in files),
                "payload_sha256": digest(payload)}
        plan["plan_sha256"] = digest(canonical(plan).encode())
        _validate_plan(plan)
        begin_action(store, _keys(batch_id)[0], {"operation": "session_source_publication", "plan": plan})
        return _materialize(store, plan, directory, workspace=workspace)


def recover_session(store, *, batch_id, directory):
    """Rebuild the frozen plan/payload from a complete recovered store."""
    with _lock(store):
        action = _action(store, _keys(batch_id)[0])
        if action is None:
            raise CheckpointError("No session publication intent exists for that batch")
        plan = action["intent"].get("plan")
        _bound(store, plan)
        return _materialize(store, plan, directory)


def session_status(store, plan):
    with store.read_transaction():
        source = _bound(store, plan)
        backup = _action(store, _keys(plan["batch_id"])[1])
        source_done = source["status"] == "confirmed"
        backup_done = backup is not None and backup["status"] == "confirmed"
        phase = "complete" if backup_done else "backup_uncertain" if backup else "source_confirmed" if source_done else "source_unconfirmed"
        cutoff = backup["receipt"]["result"]["high_water_marks"] if backup_done else None
        latest_revision = load_state(store)["revision"]
        latest_snapshot = store.conn.execute("SELECT COALESCE(MAX(seq),0) FROM snapshots").fetchone()[0]
        latest_event = store.conn.execute("SELECT COALESCE(MAX(seq),0) FROM action_events").fetchone()[0]
        newer_events = None if cutoff is None else store.conn.execute(
            "SELECT COUNT(*) FROM action_events WHERE seq>? AND NOT(action_key=? AND kind='confirmed')",
            (cutoff["action_event_seq"], _keys(plan["batch_id"])[1])).fetchone()[0]
        newer_state = None if cutoff is None else latest_revision > cutoff["state_revision"]
        newer_snapshots = None if cutoff is None else latest_snapshot > cutoff["snapshot_seq"]
        return {"batch_id": plan["batch_id"], "phase": phase, "source_confirmed": source_done,
                "backup_confirmed": backup_done, "source_action": source, "backup_action": backup,
                "latest_state_revision": latest_revision,
                "backup_state_revision": None if cutoff is None else cutoff["state_revision"],
                "newer_state_not_in_saved_backup": newer_state,
                "latest_snapshot_sequence": latest_snapshot,
                "backup_snapshot_sequence": None if cutoff is None else cutoff["snapshot_seq"],
                "newer_snapshots_not_in_saved_backup": newer_snapshots,
                "latest_action_event_sequence": latest_event,
                "backup_action_event_sequence": None if cutoff is None else cutoff["action_event_seq"],
                "newer_action_events_not_in_saved_backup": newer_events,
                "current_state_fully_backed_up": bool(cutoff is not None and not newer_state and
                                                       not newer_snapshots and newer_events == 0),
                "coverage_excludes_own_backup_confirmation": True,
                "workspace_freshness": "not_checked; coverage describes recorded store state only",
                "authentication_scope": "Provider observations are supplied by the trusted session bridge",
                "remote_receipt_preservation": "The final upload receipt requires a separate durable sidecar"}


def _confirm(store, key, external_id, observed_at, result):
    _timestamp(observed_at, "observation.observed_at")
    current = _action(store, key)
    if current is not None and current["status"] == "confirmed":
        old = current["receipt"]
        if old["external_id"] != external_id or old["result"] != result:
            raise CheckpointError("Session action already has a different confirmed effect")
        return current
    return confirm_action(store, key, {"external_id": external_id, "observed_at": observed_at,
                                      "verification": "service_readback", "result": result})


def accept_source(store, plan, observation):
    """Validate a bridge-supplied authenticated branch/commit readback."""
    with _lock(store):
        _bound(store, plan)
        if type(observation) is not dict or observation.get("transport") != "authenticated_github_connector":
            raise CheckpointError("Source observation must come through the trusted GitHub bridge")
        for key in ("repository", "branch"):
            if observation.get(key) != plan[key]:
                raise CheckpointError("Observed source destination differs from the frozen plan")
        if (not _oid(observation.get("commit"), 40) or observation.get("tree") != plan["source_tree"] or
                observation.get("parents") != [plan["expected_base"]] or
                observation.get("message") != plan["commit_message"]):
            raise CheckpointError("Observed commit/tree/parent/operation marker does not match the session")
        result = {k: observation[k] for k in ("repository", "branch", "commit", "tree", "parents", "message", "transport")}
        result["plan_sha256"] = plan["plan_sha256"]
        return _confirm(store, _keys(plan["batch_id"])[0], observation["commit"], observation.get("observed_at"), result)


def _backup_intent(plan, source):
    return {"operation": "session_complete_backup", "batch_id": plan["batch_id"],
            "plan_sha256": plan["plan_sha256"], "store_id": plan["store_id"],
            "source_commit": source["receipt"]["result"]["commit"], "source_tree": plan["source_tree"],
            "snapshot_id": plan["snapshot_id"], "state_revision": plan["state_revision"],
            "artifact_name": "Continuity-" + plan["batch_id"] + ".ccbackup"}


def _check_backup(store, plan, path, key_file, timeout):
    """Require the frozen source and both intents, not merely a matching store ID."""
    if key_file is None:
        raise CheckpointError("The session profile requires a separate backup encryption key")
    if not isinstance(path, (str, os.PathLike)):
        raise CheckpointError("Backup verification requires an actual retrieved file path")
    source = _bound(store, plan)
    if source["status"] != "confirmed":
        raise CheckpointError("Source must be confirmed before preparing a complete session backup")
    expected_intent = _backup_intent(plan, source)
    with tempfile.TemporaryDirectory(prefix="continuity-session-restore-") as folder:
        receipt = import_backup(path, Path(folder) / "recovered.sqlite3", key_path=key_file, timeout=timeout)
        if receipt["encrypted"] is not True:
            raise CheckpointError("The session profile requires an encrypted complete backup")
        with Store(Path(folder) / "recovered.sqlite3") as recovered:
            recovered_source = _bound(recovered, plan)
            recovered_backup = _action(recovered, _keys(plan["batch_id"])[1])
            if (recovered_source["receipt"] != source["receipt"] or recovered_backup is None or
                    recovered_backup["intent"] != expected_intent):
                raise CheckpointError("Backup does not contain this session's confirmed source and transfer intent")
        # Temporary paths are never retained as provider evidence.
        receipt.pop("target", None)
        receipt.pop("imported", None)
        return receipt


def prepare_session_backup(store, plan, *, workspace, target, key_file=None, timeout=30.0):
    """Record transfer intent, export once, verify/reuse the exact existing file.

    The transfer intent cannot contain its own archive digest without creating a
    circular dependency. The later provider receipt binds the immutable digest.
    The protected checkout is resolved from current invocation configuration;
    its absolute path is deliberately not embedded in the portable plan.
    """
    if key_file is None:
        raise CheckpointError("The session profile requires a separate backup encryption key")
    with _lock(store):
        source = _bound(store, plan)
        if source["status"] != "confirmed":
            raise CheckpointError("Confirm authenticated source publication before preparing its backup")
        target = _checked_path(target)
        intent = _backup_intent(plan, source)
        if target.name != intent["artifact_name"]:
            raise CheckpointError("Backup filename must match the session's deterministic artifact name")
        workspace = _checked_path(workspace)
        deadline = time.monotonic() + 30.0
        top = _text(_git(workspace, ["rev-parse", "--show-toplevel"], deadline))
        if top != str(workspace):
            raise CheckpointError("Protected workspace must be the exact current Git checkout root")
        tree = _git(workspace, ["cat-file", "tree", plan["source_tree"]], deadline)
        if _object_hash("tree", tree, "sha1") != plan["source_tree"]:
            raise CheckpointError("Protected checkout does not contain the frozen session source tree")
        if target == workspace or target.is_relative_to(workspace):
            raise CheckpointError("Session backups must be outside the protected workspace")
        action = begin_action(store, _keys(plan["batch_id"])[1], intent)
        if action["status"] == "confirmed" and not target.exists():
            raise CheckpointError("Backup transfer is already confirmed; retrieve its exact saved version instead of exporting again")
        if target.exists() or target.is_symlink():
            exported = verify_backup(target, key_path=key_file, timeout=timeout)
        else:
            exported = export_backup(store, target, key_path=key_file, timeout=timeout)
        receipt = _check_backup(store, plan, target, key_file, timeout)
        if any(receipt[k] != exported[k] for k in ("backup_sha256", "backup_bytes", "store_id")):
            raise CheckpointError("Session backup changed between export and verification")
        if action["status"] == "confirmed" and any(receipt[k] != action["receipt"]["result"][k] for k in ("backup_sha256", "backup_bytes")):
            raise CheckpointError("Existing backup differs from the confirmed saved artifact")
        return {"prepared": True, "action_key": action["key"], "backup": {**receipt, "target": str(target)},
                "transfer_state": action["status"], "retry_requires_provider_reconciliation": True}


def accept_backup(store, plan, observation, *, key_file=None, timeout=30.0):
    """Verify exact retrieved bytes and acknowledge the bridge's provider locator."""
    if key_file is None:
        raise CheckpointError("The session profile requires a separate backup encryption key")
    with _lock(store):
        source = _bound(store, plan)
        action = _action(store, _keys(plan["batch_id"])[1])
        if (source["status"] != "confirmed" or action is None or
                action["intent"] != _backup_intent(plan, source)):
            raise CheckpointError("Backup transfer was not recorded for this confirmed source")
        if type(observation) is not dict or observation.get("transport") != "authenticated_library_connector":
            raise CheckpointError("Backup observation must come through the trusted Library bridge")
        for key, prefix in (("library_file_id", "libfile_"), ("file_id", "file_")):
            value = observation.get(key)
            if type(value) is not str or not value.startswith(prefix) or len(value) > 250 or re.fullmatch(r"[A-Za-z0-9_-]+", value) is None:
                raise CheckpointError("Backup observation must include exact provider file identities")
        if type(observation.get("version")) is not int or observation["version"] < 0:
            raise CheckpointError("Backup observation must include its exact nonnegative version")
        if not _oid(observation.get("backup_sha256"), 64) or type(observation.get("backup_bytes")) is not int:
            raise CheckpointError("Backup observation must include its exact checksum and size")
        receipt = _check_backup(store, plan, observation.get("retrieved_path"), key_file, timeout)
        if any(receipt[key] != observation[key] for key in ("backup_sha256", "backup_bytes")):
            raise CheckpointError("Retrieved backup bytes do not match the provider observation")
        result = {k: observation[k] for k in ("transport", "library_file_id", "file_id", "version", "backup_sha256", "backup_bytes")}
        result.update(plan_sha256=plan["plan_sha256"], store_id=plan["store_id"],
                      snapshot_id=plan["snapshot_id"], high_water_marks=receipt["high_water_marks"],
                      encrypted=receipt["encrypted"], retrieved_backup_verified=True)
        return _confirm(store, action["key"], observation["file_id"], observation.get("observed_at"), result)
