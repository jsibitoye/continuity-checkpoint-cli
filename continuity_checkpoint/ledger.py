"""Versioned requirements and a conservative record of external-action status.

This module never calls an external service. A recorded receipt is evidence supplied
by the caller, not independent proof that the service performed an action. Local
hashes detect accidental payload changes; they are not signatures or access control.
"""

from __future__ import annotations

from datetime import datetime
import json
import math
from typing import Any

from .db import CheckpointError, Store, canonical, digest, utcnow


_STATE_FIELDS = {"goal", "requirements", "decisions", "next_steps", "unknowns"}
_REQUIREMENT_FIELDS = {"id", "text", "status", "superseded_by"}
_DECISION_FIELDS = {"id", "text"}
_MAX_PAYLOAD_BYTES = 2 * 1024 * 1024


def _text(value: Any, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise CheckpointError(f"{name} must be a nonempty string")


def _json_types(value: Any, *, depth: int = 0) -> None:
    """Reject Python-only values, non-string keys and non-finite numbers."""
    if depth > 64:
        raise CheckpointError("JSON payload exceeds the supported nesting depth")
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CheckpointError("JSON payload contains a non-finite number")
        return
    if isinstance(value, list):
        for item in value:
            _json_types(item, depth=depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise CheckpointError("JSON object keys must be strings")
            _json_types(item, depth=depth + 1)
        return
    raise CheckpointError(f"Unsupported JSON value type: {type(value).__name__}")


def _encode(value: Any) -> str:
    _json_types(value)
    try:
        encoded = canonical(value)
        size = len(encoded.encode("utf-8"))
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise CheckpointError(f"Invalid JSON payload: {exc}") from exc
    if size > _MAX_PAYLOAD_BYTES:
        raise CheckpointError("JSON payload exceeds the 2 MiB prototype limit")
    return encoded


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise CheckpointError(f"Stored JSON contains duplicate key {key!r}")
        obj[key] = value
    return obj


def _decode_checked(raw: Any, expected_hash: Any, name: str) -> Any:
    if not isinstance(raw, str) or not isinstance(expected_hash, str):
        raise CheckpointError(f"{name}: invalid stored payload or hash")
    try:
        payload = raw.encode("utf-8")
    except UnicodeError as exc:
        raise CheckpointError(f"{name}: invalid stored UTF-8 text") from exc
    if len(payload) > _MAX_PAYLOAD_BYTES:
        raise CheckpointError(f"{name}: stored payload exceeds the prototype limit")
    if digest(payload) != expected_hash:
        raise CheckpointError(f"{name}: payload hash mismatch")
    try:
        value = json.loads(raw, object_pairs_hook=_unique_pairs)
        normalized = _encode(value)
    except (ValueError, TypeError, RecursionError) as exc:
        raise CheckpointError(f"{name}: invalid stored JSON") from exc
    if normalized != raw:
        raise CheckpointError(f"{name}: stored JSON is not canonical")
    return value


def _timestamp(value: Any, name: str) -> None:
    _text(value, name)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise CheckpointError(f"{name} must be an ISO 8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise CheckpointError(f"{name} must include a timezone offset")


def _validate_state(state: Any, previous: dict[str, Any] | None = None) -> None:
    if not isinstance(state, dict) or set(state) != _STATE_FIELDS:
        raise CheckpointError(
            "State must contain exactly goal, requirements, decisions, next_steps and unknowns"
        )
    _text(state["goal"], "goal")
    requirements = state["requirements"]
    decisions = state["decisions"]
    if not isinstance(requirements, list) or not isinstance(decisions, list):
        raise CheckpointError("requirements and decisions must be lists")
    for name in ("next_steps", "unknowns"):
        if not isinstance(state[name], list):
            raise CheckpointError(f"{name} must be a list of strings")
        for item in state[name]:
            _text(item, name)

    by_id: dict[str, dict[str, Any]] = {}
    for req in requirements:
        if not isinstance(req, dict) or set(req) != _REQUIREMENT_FIELDS:
            raise CheckpointError(
                "Each requirement must contain exactly id, text, status and superseded_by"
            )
        _text(req["id"], "requirement.id")
        _text(req["text"], "requirement.text")
        if req["id"] in by_id:
            raise CheckpointError(f"Duplicate requirement id: {req['id']}")
        if req["status"] not in ("active", "superseded"):
            raise CheckpointError("Requirement status must be active or superseded")
        if req["status"] == "active":
            if req["superseded_by"] is not None:
                raise CheckpointError("An active requirement cannot have superseded_by")
        else:
            _text(req["superseded_by"], "requirement.superseded_by")
        by_id[req["id"]] = req

    for req_id, req in by_id.items():
        visited: set[str] = set()
        current = req_id
        while by_id[current]["status"] == "superseded":
            if current in visited:
                raise CheckpointError("Requirement supersession graph contains a cycle")
            visited.add(current)
            replacement = by_id[current]["superseded_by"]
            if replacement not in by_id:
                raise CheckpointError(f"Unknown replacement requirement: {replacement}")
            current = replacement

    decision_by_id: dict[str, dict[str, Any]] = {}
    for decision in decisions:
        if not isinstance(decision, dict) or set(decision) != _DECISION_FIELDS:
            raise CheckpointError("Each decision must contain exactly id and text")
        _text(decision["id"], "decision.id")
        _text(decision["text"], "decision.text")
        if decision["id"] in decision_by_id:
            raise CheckpointError(f"Duplicate decision id: {decision['id']}")
        decision_by_id[decision["id"]] = decision

    if previous is None:
        return
    for old in previous["requirements"]:
        current = by_id.get(old["id"])
        if current is None:
            raise CheckpointError(f"Cannot drop requirement {old['id']}; explicitly supersede it")
        if current["text"] != old["text"]:
            raise CheckpointError(f"Cannot rewrite requirement {old['id']}; add a new id")
        if old["status"] == "superseded" and current != old:
            raise CheckpointError(f"Cannot rewrite supersession history for {old['id']}")
    for old in previous["decisions"]:
        if decision_by_id.get(old["id"]) != old:
            raise CheckpointError(f"Cannot drop or rewrite decision {old['id']}")


def _history(store: Store) -> list[dict[str, Any]]:
    rows = store.conn.execute(
        "SELECT revision,created_utc,data_json,sha256 FROM states ORDER BY revision"
    ).fetchall()
    history: list[dict[str, Any]] = []
    previous = None
    for expected, row in enumerate(rows, start=1):
        if row["revision"] != expected:
            raise CheckpointError("State history has a missing or invalid revision")
        _timestamp(row["created_utc"], "state.created_utc")
        state = _decode_checked(row["data_json"], row["sha256"], f"State revision {expected}")
        _validate_state(state, previous)
        history.append({
            "revision": expected,
            "sha256": row["sha256"],
            "created_utc": row["created_utc"],
            "state": state,
        })
        previous = state
    return history


def save_state(store: Store, state: dict[str, Any], *, expected_revision: int) -> dict[str, Any]:
    """Append a state revision only if the caller has the latest revision."""
    if type(expected_revision) is not int or expected_revision < 0:
        raise CheckpointError("expected_revision must be a nonnegative integer")
    encoded = _encode(state)
    # Clone once: returned/state validation data cannot be mutated concurrently by
    # callers after it was encoded but before its history checks or commit.
    state = json.loads(encoded)
    with store.transaction() as conn:
        history = _history(store)
        actual = len(history)
        if actual != expected_revision:
            raise CheckpointError(
                f"Stale state revision: expected {expected_revision}, current {actual}; read latest first"
            )
        _validate_state(state, history[-1]["state"] if history else None)
        revision = actual + 1
        created = utcnow()
        checksum = digest(encoded.encode("utf-8"))
        conn.execute(
            "INSERT INTO states(revision,created_utc,data_json,sha256) VALUES(?,?,?,?)",
            (revision, created, encoded, checksum),
        )
    return {"revision": revision, "sha256": checksum, "created_utc": created, "state": state}


def load_state(store: Store, revision: int | None = None) -> dict[str, Any]:
    """Read a revision after checking payload hashes and logical history."""
    if revision is not None and (type(revision) is not int or revision < 1):
        raise CheckpointError("State revision must be a positive integer")
    history = _history(store)
    if not history:
        raise CheckpointError("No saved state; save requirements before taking a checkpoint")
    if revision is None:
        return history[-1]
    if revision > len(history):
        raise CheckpointError(f"Unknown state revision: {revision}")
    return history[revision - 1]


def _validate_intent(intent: Any) -> None:
    if not isinstance(intent, dict) or not intent:
        raise CheckpointError("Action intent must be a nonempty JSON object")


def _validate_receipt(receipt: Any) -> None:
    if not isinstance(receipt, dict):
        raise CheckpointError("Receipt must be a JSON object")
    required = {"external_id", "observed_at", "verification", "result"}
    if not required.issubset(receipt):
        raise CheckpointError("Receipt requires external_id, observed_at, verification and result")
    _text(receipt["external_id"], "receipt.external_id")
    _timestamp(receipt["observed_at"], "receipt.observed_at")
    if receipt["verification"] not in ("service_readback", "operation_response"):
        raise CheckpointError("Receipt verification must be service_readback or operation_response")
    if not isinstance(receipt["result"], dict):
        raise CheckpointError("receipt.result must be a JSON object")


def _action(store: Store, row: Any) -> dict[str, Any]:
    key = row["key"]
    _text(key, "action.key")
    _timestamp(row["created_utc"], "action.created_utc")
    intent = _decode_checked(row["intent_json"], row["intent_sha256"], f"Action {key} intent")
    _validate_intent(intent)
    events = store.conn.execute(
        "SELECT seq,kind,created_utc,receipt_json,receipt_sha256 "
        "FROM action_events WHERE action_key=? ORDER BY seq", (key,)
    ).fetchall()
    if len(events) not in (1, 2) or events[0]["kind"] != "attempted":
        raise CheckpointError(f"Action {key}: invalid event history")
    attempted = events[0]
    if (attempted["receipt_json"] is not None or attempted["receipt_sha256"] is not None
            or attempted["created_utc"] != row["created_utc"]):
        raise CheckpointError(f"Action {key}: invalid attempted event")
    _timestamp(attempted["created_utc"], "action.attempted_at")
    receipt = None
    confirmed_at = None
    if len(events) == 2:
        confirmed = events[1]
        if confirmed["kind"] != "confirmed":
            raise CheckpointError(f"Action {key}: invalid event order")
        _timestamp(confirmed["created_utc"], "action.confirmed_at")
        receipt = _decode_checked(
            confirmed["receipt_json"], confirmed["receipt_sha256"], f"Action {key} receipt"
        )
        _validate_receipt(receipt)
        confirmed_at = confirmed["created_utc"]
    return {
        "key": key,
        "status": "confirmed" if receipt is not None else "uncertain",
        "disposition": "do_not_repeat" if receipt is not None else "reconcile_before_retry",
        "intent": intent,
        "receipt": receipt,
        "event_count": len(events),
        "attempted_at": attempted["created_utc"],
        "confirmed_at": confirmed_at,
    }


def begin_action(store: Store, key: str, intent: dict[str, Any]) -> dict[str, Any]:
    """Record intent before mutation; a repeated key does not authorize retry."""
    _text(key, "action key")
    encoded = _encode(intent)
    _validate_intent(intent)
    checksum = digest(encoded.encode("utf-8"))
    with store.transaction() as conn:
        row = conn.execute("SELECT * FROM actions WHERE key=?", (key,)).fetchone()
        if row is not None:
            existing = _action(store, row)
            if row["intent_json"] != encoded:
                raise CheckpointError(f"Action key {key!r} is already bound to a different intent")
            return {**existing, "new_attempt_recorded": False}
        created = utcnow()
        conn.execute(
            "INSERT INTO actions(key,created_utc,intent_json,intent_sha256) VALUES(?,?,?,?)",
            (key, created, encoded, checksum),
        )
        conn.execute(
            "INSERT INTO action_events(action_key,kind,created_utc) VALUES(?,'attempted',?)",
            (key, created),
        )
        row = conn.execute("SELECT * FROM actions WHERE key=?", (key,)).fetchone()
        result = _action(store, row)
    return {**result, "new_attempt_recorded": True}


def confirm_action(store: Store, key: str, receipt: dict[str, Any]) -> dict[str, Any]:
    """Attach an immutable caller-supplied receipt to a previously attempted action."""
    _text(key, "action key")
    encoded = _encode(receipt)
    receipt = json.loads(encoded)
    _validate_receipt(receipt)
    checksum = digest(encoded.encode("utf-8"))
    with store.transaction() as conn:
        row = conn.execute("SELECT * FROM actions WHERE key=?", (key,)).fetchone()
        if row is None:
            raise CheckpointError(f"Action {key!r} was not recorded as attempted")
        current = _action(store, row)
        if current["status"] == "confirmed":
            if _encode(current["receipt"]) != encoded:
                raise CheckpointError(f"Action {key!r} already has a different confirmation receipt")
            return current
        conn.execute(
            "INSERT INTO action_events(action_key,kind,created_utc,receipt_json,receipt_sha256) "
            "VALUES(?,'confirmed',?,?,?)", (key, utcnow(), encoded, checksum),
        )
        result = _action(store, row)
    return result


def list_actions(store: Store) -> list[dict[str, Any]]:
    """Return current action statuses, never historical statuses from a snapshot."""
    with store.read_transaction():
        orphan = store.conn.execute(
            "SELECT 1 FROM action_events AS e LEFT JOIN actions AS a ON e.action_key=a.key "
            "WHERE a.key IS NULL LIMIT 1"
        ).fetchone()
        if orphan is not None:
            raise CheckpointError("Action ledger contains an event without an action")
        rows = store.conn.execute("SELECT * FROM actions ORDER BY key").fetchall()
        return [_action(store, row) for row in rows]
