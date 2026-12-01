"""Explicit local project configuration and conservative automatic file selection."""

from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import json
import math
import os
from pathlib import Path
import stat

from .db import CheckpointError, _checked_path, canonical, digest
from .snapshots import MAX_ENTRIES, _fingerprint, _open_absolute_dir, _open_dir, _relative


CONFIG_VERSION = 1
MAX_CONFIG_BYTES = 64 * 1024
MAX_WALK_ENTRIES = 50_000
MAX_REPORTED_EXCLUSIONS = 1000
MAX_REPORTED_EXCLUSION_BYTES = 256 * 1024
_DENIED_NAMES = {
    ".git", ".hg", ".svn", ".ssh", ".aws", ".azure", ".gnupg", ".config",
    "node_modules", "__pycache__", ".venv", "venv", ".env", ".envrc",
    ".npmrc", ".pypirc", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
}
_DENIED_PATTERNS = (".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "credentials*.json", "secrets*.json")


class WorkspaceChanged(CheckpointError):
    """A project selection changed while it was being enumerated."""


@dataclass(frozen=True)
class ProjectConfig:
    path: Path
    project: str
    workspace: Path
    store: Path
    include: tuple[str, ...]
    exclude: tuple[str, ...]
    interval_seconds: float
    quiet_seconds: float
    sha256: str


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise CheckpointError(f"Duplicate project configuration key: {key}")
        value[key] = item
    return value


def _number(value, field, low, high):
    if type(value) not in (int, float) or not low <= value <= high or not math.isfinite(value):
        raise CheckpointError(f"{field} must be a finite number from {low} to {high}")
    return float(value)


def _path(value, base, field):
    if (type(value) is not str or not value.strip()
            or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        raise CheckpointError(f"{field} must be a nonempty filesystem path")
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = base / candidate
    return _checked_path(candidate)


def load_project(path):
    """Resolve relative locations against the config file, never the current cwd."""
    path = _checked_path(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise CheckpointError("Project configuration must be a regular file")
            payload = handle.read(MAX_CONFIG_BYTES + 1)
        if len(payload) > MAX_CONFIG_BYTES:
            raise CheckpointError("Project configuration exceeds 64 KiB")
        value = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique)
    except (OSError, ValueError, RecursionError) as exc:
        raise CheckpointError(f"Cannot read project configuration: {exc}") from exc
    required = {"format_version", "project", "workspace", "store", "include"}
    optional = {"exclude", "interval_seconds", "quiet_seconds"}
    if type(value) is not dict or not required.issubset(value) or set(value) - required - optional:
        raise CheckpointError("Configuration requires format_version, project, workspace, store and include; optional fields are exclude, interval_seconds and quiet_seconds")
    if type(value["format_version"]) is not int or value["format_version"] != CONFIG_VERSION:
        raise CheckpointError("Unsupported project configuration version")
    project = value["project"]
    if type(project) is not str or not project.strip() or len(project) > 200:
        raise CheckpointError("Project name must be a nonempty string of at most 200 characters")
    workspace = _path(value["workspace"], path.parent, "workspace")
    store = _path(value["store"], path.parent, "store")
    if not workspace.is_dir():
        raise CheckpointError("Configured workspace does not exist or is not a directory")
    if store == workspace or store.is_relative_to(workspace):
        raise CheckpointError("Configured store must be outside the protected workspace")
    if not store.parent.is_dir():
        raise CheckpointError("Configured store parent must already exist")
    includes, excludes = value["include"], value.get("exclude", [])
    if type(includes) is not list or not includes or len(includes) > MAX_ENTRIES:
        raise CheckpointError("include must be a nonempty list of explicit relative paths")
    include = tuple(sorted(set(_relative(item) for item in includes)))
    if type(excludes) is not list or len(excludes) > 256:
        raise CheckpointError("exclude must be a list of at most 256 relative path patterns")
    for pattern in excludes:
        if (type(pattern) is not str or not pattern or len(pattern) > 1024
                or pattern.startswith("/") or "\\" in pattern
                or any(part in ("", ".", "..") for part in pattern.split("/"))
                or any(ord(c) < 32 for c in pattern)):
            raise CheckpointError("Exclude patterns must be nonempty relative '/' paths without traversal")
    exclude = tuple(sorted(set(excludes)))
    interval = _number(value.get("interval_seconds", 60), "interval_seconds", 1, 86400)
    quiet = _number(value.get("quiet_seconds", 1), "quiet_seconds", 0, 60)
    normalized = {"format_version": 1, "project": project, "workspace": str(workspace),
                  "store": str(store), "include": list(include), "exclude": list(exclude),
                  "interval_seconds": interval, "quiet_seconds": quiet}
    return ProjectConfig(path, project, workspace, store, include, exclude, interval, quiet,
                         digest(canonical(normalized).encode("utf-8")))


def _exclusion(path, patterns):
    for part in path.split("/"):
        lowered = part.lower()
        if lowered in _DENIED_NAMES or any(fnmatch.fnmatchcase(lowered, p) for p in _DENIED_PATTERNS):
            return "default_sensitive_or_generated_path"
    for pattern in patterns:
        if fnmatch.fnmatchcase(path, pattern):
            return "configured_exclusion"
    return None


def select_files(config):
    """Expand roots into exact regular-file paths; never return recursive roots.

    Default filename exclusions reduce accidental credential capture; they do not
    inspect content and cannot recognize all secrets. Empty directories without a
    selected file are not retained by automatic capture.
    """
    files, records, excluded = set(), {}, {}
    visited = set()
    count = 0
    root_fd = None
    try:
        root_fd = _open_absolute_dir(config.workspace)
        root_identity = _fingerprint(os.fstat(root_fd))

        def visit(path):
            nonlocal count
            _relative(path)
            if path in visited:
                return
            visited.add(path)
            count += 1
            if count > MAX_WALK_ENTRIES:
                raise CheckpointError("Project selection exceeds 50,000 visited entries")
            reason = _exclusion(path, config.exclude)
            if reason:
                excluded[path] = reason
                return
            parts = path.split("/")
            parent_fd = _open_dir(root_fd, parts[:-1])
            try:
                before = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
                if stat.S_ISDIR(before.st_mode):
                    fd = os.open(parts[-1], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
                    try:
                        if _fingerprint(before) != _fingerprint(os.fstat(fd)):
                            raise WorkspaceChanged(f"Selected directory changed: {path}")
                        records[path] = _fingerprint(before)
                        for name in sorted(os.listdir(fd)):
                            visit(path + "/" + name)
                        if _fingerprint(before) != _fingerprint(os.fstat(fd)):
                            raise WorkspaceChanged(f"Selected directory changed: {path}")
                    finally:
                        os.close(fd)
                elif stat.S_ISREG(before.st_mode):
                    files.add(path)
                    records[path] = _fingerprint(before)
                    if len(files) > MAX_ENTRIES:
                        raise CheckpointError("Project selection exceeds 10,000 regular files")
                else:
                    raise CheckpointError(f"Selected symlink or special file is unsupported: {path}")
            finally:
                os.close(parent_fd)

        for selected in sorted(config.include, key=lambda p: (p.count("/"), p)):
            # Check all ancestors against exclusion rules before opening one.
            parts = selected.split("/")
            blocked = next(("/".join(parts[:n]) for n in range(1, len(parts) + 1)
                            if _exclusion("/".join(parts[:n]), config.exclude)), None)
            if blocked:
                excluded[blocked] = _exclusion(blocked, config.exclude)
                continue
            visit(selected)
        if not files:
            raise CheckpointError("No regular files remain after explicit selection and exclusions")
        reported = []
        reported_bytes = 0
        for path in sorted(excluded):
            item = {"path": path, "reason": excluded[path]}
            size = len(canonical(item).encode("utf-8"))
            if len(reported) >= MAX_REPORTED_EXCLUSIONS or reported_bytes + size > MAX_REPORTED_EXCLUSION_BYTES:
                break
            reported.append(item)
            reported_bytes += size
        return {"files": sorted(files), "fingerprint": records, "root_identity": root_identity[:2],
                "excluded_count": len(excluded),
                "excluded_paths": reported,
                "excluded_paths_truncated": len(reported) != len(excluded)}
    except OSError as exc:
        raise CheckpointError(f"Project selection failed: {exc}") from exc
    finally:
        if root_fd is not None:
            os.close(root_fd)


def selection_receipt(selection):
    return {"included_files": len(selection["files"]), "excluded_count": selection["excluded_count"],
            "excluded_paths": selection["excluded_paths"],
            "excluded_paths_truncated": selection["excluded_paths_truncated"],
            "exclusion_count_scope": "Matched files or pruned directory entries; descendants of pruned directories were not enumerated.",
            "secret_detection": "Filename policy only; file contents are not scanned for secrets.",
            "empty_directories": "Directories without selected regular files are not captured automatically."}
