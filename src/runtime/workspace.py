"""Isolated repository snapshots and transactional, stale-checked patch delivery.

Only explicit patch application writes source files.  A workspace includes the
current checkout (including uncommitted files), not just the last Git commit.
This is filesystem isolation, not a security sandbox for executing project code.
"""
from __future__ import annotations

import base64
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import difflib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile
import threading
import time
from types import MappingProxyType
from typing import Any, Iterator, Mapping
import uuid


class WorkspaceError(RuntimeError):
    """The repository cannot safely be staged or a patch cannot be applied."""


class StalePatchError(WorkspaceError):
    """Source files have changed since this candidate was created."""


class CheckpointError(WorkspaceError):
    """A candidate checkpoint is missing, corrupt, or cannot be restored."""


class CheckpointConflict(CheckpointError):
    """The candidate changed outside this attempt before a restore."""

    def __init__(self, message: str, *, checkpoint_id: str,
                 expected_revision: str, actual_revision: str) -> None:
        super().__init__(message)
        self.checkpoint_id = checkpoint_id
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision

    def detail(self) -> dict[str, Any]:
        return {"checkpoint_id": self.checkpoint_id,
                "expected_revision": self.expected_revision,
                "actual_revision": self.actual_revision}


class CheckpointRestoreError(CheckpointError):
    """Restore did not reach the checkpoint and the actual state is known."""

    def __init__(self, message: str, *, checkpoint_id: str,
                 expected_revision: str, actual_revision: str | None,
                 cause: str | None = None) -> None:
        super().__init__(message)
        self.checkpoint_id = checkpoint_id
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        self.cause = cause

    def detail(self) -> dict[str, Any]:
        return {"checkpoint_id": self.checkpoint_id,
                "expected_revision": self.expected_revision,
                "actual_revision": self.actual_revision,
                "cause": self.cause}


@dataclass(frozen=True)
class WorkspaceCheckpoint:
    """An immutable, in-memory snapshot of the isolated candidate tree.

    The snapshot lives outside ``Workspace.root`` and has no tool path.  File
    bytes are copied at creation; the mappings are read-only proxies so a tool
    cannot mutate a checkpoint after it is recorded.
    """

    checkpoint_id: str
    revision: str
    files: Mapping[str, bytes]
    modes: Mapping[str, int]
    directories: tuple[str, ...]
    created_at: str

    def metadata(self) -> dict[str, Any]:
        return {"checkpoint_id": self.checkpoint_id,
                "revision": self.revision,
                "file_count": len(self.files),
                "directory_count": len(self.directories),
                "created_at": self.created_at}


_EXCLUDED_NAMES = {
    ".git", ".hg", ".svn", ".minidevagent", ".venv", "venv", "env",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
    ".nox", "node_modules", "build", "dist", "htmlcov", "coverage.xml",
    ".hypothesis", ".cache",
}
_DEVICE_NAMES = {"con", "prn", "aux", "nul", "clock$"} | {
    f"{prefix}{number}" for prefix in ("com", "lpt") for number in range(1, 10)
}
_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,95}$")
_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _excluded(name: str) -> bool:
    name = name.casefold()
    return (
        name in _EXCLUDED_NAMES
        or name.startswith((".env", ".tmp", ".coverage"))
        or name.endswith((".pyc", ".pyo", ".egg-info", ".log", ".bak", ".pem", ".key", ".p12", ".pfx"))
    )


def _validate_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _ID_PATTERN.fullmatch(value):
        raise WorkspaceError(f"Invalid {label}: expected a simple alphanumeric identifier.")
    return value


def _relative_path(value: Any, *, internal: bool = False) -> str:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise WorkspaceError("Patch paths must be nonempty, relative POSIX paths.")
    path = PurePosixPath(value)
    if path.is_absolute() or value != path.as_posix():
        raise WorkspaceError(f"Non-canonical or absolute path: {value!r}")
    for part in path.parts:
        if (
            part in {".", ".."}
            or any(char in part for char in ':<>"|?*')
            or any(ord(char) < 32 for char in part)
            or part.endswith((".", " "))
            or part.split(".", 1)[0].casefold() in _DEVICE_NAMES
        ):
            raise WorkspaceError(f"Unsafe path component: {part!r}")
        if not internal and _excluded(part):
            raise WorkspaceError(f"Path is excluded from managed source files: {value!r}")
    return value


def _is_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    # Windows junctions and other reparse points must never be traversed.
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _safe_target(root: Path, relative: str, *, internal: bool = False) -> Path:
    relative = _relative_path(relative, internal=internal)
    if _is_link(root) or not root.is_dir():
        raise WorkspaceError(f"Workspace root is no longer a real directory: {root}")
    target = root
    parts = PurePosixPath(relative).parts
    for index, part in enumerate(parts):
        target = target / part
        if _is_link(target):
            raise WorkspaceError(f"Refusing symbolic link or junction: {target}")
        if target.exists() and index < len(parts) - 1 and not target.is_dir():
            raise WorkspaceError(f"Path parent is not a directory: {target}")
    if not target.resolve().is_relative_to(root.resolve()):
        raise WorkspaceError(f"Path escapes the workspace: {relative}")
    return target


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fingerprints(files: dict[str, bytes]) -> dict[str, str]:
    return {name: _hash(files[name]) for name in sorted(files)}


def _revision(fingerprints: dict[str, str]) -> str:
    data = json.dumps(fingerprints, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return _hash(data.encode("ascii"))


def project_fingerprints(project_root: str | Path) -> dict[str, str]:
    """Hash the current managed source snapshot without staging a workspace."""
    root = Path(project_root).absolute()
    if _is_link(root):
        raise WorkspaceError("Project root cannot be a symbolic link or junction.")
    root = root.resolve(strict=True)
    files, _ = Workspace._scan(root)
    return _fingerprints(files)


def project_revision(project_root: str | Path) -> str:
    return _revision(project_fingerprints(project_root))


def _preview(data: bytes | None) -> str | None:
    return None if data is None else data.decode("utf-8", errors="replace")


def _diff(name: str, old: bytes | None, new: bytes | None) -> str:
    if any(data is not None and (b"\0" in data or _preview(data).encode("utf-8") != data)
           for data in (old, new)):
        return f"Binary files a/{name} and b/{name} differ\n"
    lines = difflib.unified_diff(
        (_preview(old) or "").splitlines(keepends=True),
        (_preview(new) or "").splitlines(keepends=True),
        fromfile=f"a/{name}" if old is not None else "/dev/null",
        tofile=f"b/{name}" if new is not None else "/dev/null",
    )
    result = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines)
    if not result and old != new:
        return f"{'Create' if old is None else 'Delete'} empty file: {name}\n"
    return result


class Workspace:
    MAX_FILES = 20_000
    MAX_BYTES = 256 * 1024 * 1024
    MAX_FILE_BYTES = 16 * 1024 * 1024
    MAX_DIRECTORIES = 40_000

    def __init__(self, project_root: str, run_id: str | None = None) -> None:
        supplied_root = Path(project_root).absolute()
        if _is_link(supplied_root):
            raise WorkspaceError("Project root cannot be a symbolic link or junction.")
        self.project_root = supplied_root.resolve(strict=True)
        if not self.project_root.is_dir():
            raise WorkspaceError("Project root must be a directory.")
        self.run_id = _validate_id(run_id or uuid.uuid4().hex, "run_id")
        self._temporary = tempfile.TemporaryDirectory(prefix=f"minidevagent-{self.run_id}-")
        self._temporary_path = Path(self._temporary.name).absolute()
        self.root = self._temporary_path / "repo"
        self._closed = False
        self._checkpoint_lock = threading.RLock()
        self._checkpoints: dict[str, WorkspaceCheckpoint] = {}
        try:
            if self._temporary_path.resolve().is_relative_to(self.project_root):
                raise WorkspaceError("Temporary staging directory must be outside the project.")
            self.root.mkdir()
            self._baseline, directories = self._scan(self.project_root)
            self._modes: dict[str, int] = {}
            for relative in directories:
                _safe_target(self.root, relative).mkdir(parents=True, exist_ok=True)
            for relative, data in self._baseline.items():
                source = _safe_target(self.project_root, relative)
                mode = stat.S_IMODE(source.stat().st_mode)
                target = _safe_target(self.root, relative)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                shutil.copystat(source, target, follow_symlinks=False)
                self._modes[relative] = mode
            current, _ = self._scan(self.project_root)
            if _fingerprints(current) != _fingerprints(self._baseline):
                raise WorkspaceError("Project changed while taking the snapshot; retry staging.")
        except BaseException:
            self.close()
            raise

    @classmethod
    def _scan(cls, root: Path, *, reject_links: bool = False) -> tuple[dict[str, bytes], list[str]]:
        if _is_link(root) or not root.is_dir():
            raise WorkspaceError(f"Invalid workspace root: {root}")
        files: dict[str, bytes] = {}
        directories: list[str] = []
        total_bytes = 0
        canonical_names: set[str] = set()

        def walk(directory: Path) -> None:
            nonlocal total_bytes
            try:
                entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
                for entry in entries:
                    path = Path(entry.path)
                    if _is_link(path) and reject_links:
                        raise WorkspaceError(f"Link introduced in candidate: {path.relative_to(root)}")
                    if _excluded(entry.name) or _is_link(path):
                        continue
                    relative = path.relative_to(root).as_posix()
                    _safe_target(root, relative)
                    if relative.casefold() in canonical_names:
                        raise WorkspaceError(f"Case-colliding source paths: {relative}")
                    canonical_names.add(relative.casefold())
                    info = path.lstat()
                    if stat.S_ISDIR(info.st_mode):
                        directories.append(relative)
                        if len(directories) > cls.MAX_DIRECTORIES:
                            raise WorkspaceError("Repository exceeds workspace directory limit.")
                        walk(path)
                    elif stat.S_ISREG(info.st_mode):
                        if len(files) >= cls.MAX_FILES:
                            raise WorkspaceError("Repository exceeds workspace file limit.")
                        if info.st_size > cls.MAX_FILE_BYTES:
                            raise WorkspaceError(f"Source file exceeds workspace size limit: {relative}")
                        with path.open("rb") as handle:
                            data = handle.read(cls.MAX_FILE_BYTES + 1)
                        after = path.lstat()
                        if (info.st_size, info.st_mtime_ns, info.st_ino) != (
                            after.st_size, after.st_mtime_ns, after.st_ino
                        ) or _is_link(path):
                            raise WorkspaceError(f"File changed while reading snapshot: {relative}")
                        total_bytes += len(data)
                        if len(data) > cls.MAX_FILE_BYTES or total_bytes > cls.MAX_BYTES:
                            raise WorkspaceError("Repository exceeds workspace byte limit.")
                        files[relative] = data
                    else:
                        raise WorkspaceError(f"Unsupported filesystem entry: {relative}")
            except OSError as exc:
                raise WorkspaceError(f"Cannot snapshot {directory}: {exc}") from exc

        walk(root)
        return files, directories

    def _candidate(self) -> dict[str, bytes]:
        if self._closed:
            raise WorkspaceError("Workspace has been closed.")
        return self._scan(self.root, reject_links=True)[0]

    def revision(self) -> str:
        return _revision(_fingerprints(self._candidate()))

    def _changes(self, candidate: dict[str, bytes]) -> list[dict[str, Any]]:
        result = []
        for relative in sorted(self._baseline.keys() | candidate.keys()):
            old, new = self._baseline.get(relative), candidate.get(relative)
            if old == new:
                continue
            result.append({
                "file": relative,
                "old_code": _preview(old),
                "new_code": _preview(new),
                "old_bytes": None if old is None else base64.b64encode(old).decode("ascii"),
                "new_bytes": None if new is None else base64.b64encode(new).decode("ascii"),
                "old_sha256": None if old is None else _hash(old),
                "new_sha256": None if new is None else _hash(new),
                "mode": self._modes.get(relative, 0o644),
                "diff": _diff(relative, old, new),
            })
        return result

    def changes(self) -> list[dict[str, Any]]:
        return self._changes(self._candidate())

    # ------------------------------------------------------------- checkpoints
    def create_checkpoint(self) -> WorkspaceCheckpoint:
        """Snapshot the current candidate for one repair attempt.

        The checkpoint is intentionally not written under ``self.root``: it can
        therefore never appear in ``changes()``, ``export_patch()`` or a human
        patch.  Only the runtime can obtain its identifier.
        """
        with self._checkpoint_lock:
            files, directories = self._scan(self.root, reject_links=True)
            modes = {}
            for relative in files:
                target = _safe_target(self.root, relative)
                modes[relative] = stat.S_IMODE(target.stat().st_mode)
            checkpoint = WorkspaceCheckpoint(
                checkpoint_id=f"cp-{uuid.uuid4().hex}",
                revision=_revision(_fingerprints(files)),
                files=MappingProxyType(dict(files)),
                modes=MappingProxyType(dict(modes)),
                directories=tuple(sorted(directories)),
                created_at=datetime.now(timezone.utc).isoformat(),
            )
            self._checkpoints[checkpoint.checkpoint_id] = checkpoint
            return checkpoint

    def _checkpoint(self, checkpoint_id: str) -> WorkspaceCheckpoint:
        if not isinstance(checkpoint_id, str) or not checkpoint_id:
            raise CheckpointError("A checkpoint identifier is required")
        checkpoint = self._checkpoints.get(checkpoint_id)
        if checkpoint is None:
            raise CheckpointError(f"Unknown checkpoint: {checkpoint_id}")
        if _revision(_fingerprints(dict(checkpoint.files))) != checkpoint.revision:
            raise CheckpointError(f"Checkpoint integrity check failed: {checkpoint_id}")
        return checkpoint

    def checkpoint_metadata(self, checkpoint_id: str) -> dict[str, Any]:
        return self._checkpoint(checkpoint_id).metadata()

    def checkpoint_diff(self, checkpoint_id: str, *, max_chars: int = 12000) -> dict[str, Any]:
        """Return the attempt-local diff and a stable digest.

        This is a diff against the attempt checkpoint, not against the original
        project baseline.  It is kept in runtime state so a rolled-back attempt
        still has an auditable record of what it tried to change.
        """
        with self._checkpoint_lock:
            checkpoint = self._checkpoint(checkpoint_id)
            current, _ = self._scan(self.root, reject_links=True)
            changes = []
            digest_entries = []
            for relative in sorted(checkpoint.files.keys() | current.keys()):
                old, new = checkpoint.files.get(relative), current.get(relative)
                if old == new:
                    continue
                changes.append({"file": relative,
                                "old_sha256": None if old is None else _hash(old),
                                "new_sha256": None if new is None else _hash(new),
                                "diff": _diff(relative, old, new)})
                digest_entries.append({
                    "file": relative,
                    "old_sha256": None if old is None else _hash(old),
                    "new_sha256": None if new is None else _hash(new),
                })
            full_diff = "\n".join(change["diff"] for change in changes)
            digest = _hash(json.dumps(digest_entries, sort_keys=True, separators=(",", ":"),
                                      ensure_ascii=True).encode("ascii"))
            return {
                "checkpoint_id": checkpoint_id,
                "base_revision": checkpoint.revision,
                "candidate_revision": _revision(_fingerprints(current)),
                "files": [change["file"] for change in changes],
                "patch_digest": digest,
                "diff": full_diff[:max_chars],
                "diff_truncated": len(full_diff) > max_chars,
            }

    def _restore_preflight(self, checkpoint: WorkspaceCheckpoint,
                           current_files: Mapping[str, bytes],
                           current_directories: list[str]) -> None:
        for relative in checkpoint.directories:
            target = _safe_target(self.root, relative)
            if target.exists() and not target.is_dir():
                raise CheckpointConflict(
                    f"Checkpoint directory is occupied by a file: {relative}",
                    checkpoint_id=checkpoint.checkpoint_id,
                    expected_revision=checkpoint.revision,
                    actual_revision=_revision(_fingerprints(dict(current_files))))
        for relative in checkpoint.files:
            target = _safe_target(self.root, relative)
            if target.exists() and not target.is_file():
                raise CheckpointConflict(
                    f"Checkpoint file is occupied by a directory: {relative}",
                    checkpoint_id=checkpoint.checkpoint_id,
                    expected_revision=checkpoint.revision,
                    actual_revision=_revision(_fingerprints(dict(current_files))))

    def _actual_revision(self) -> str | None:
        try:
            return _revision(_fingerprints(self._candidate()))
        except (OSError, WorkspaceError, ValueError):
            return None

    def restore_checkpoint(self, checkpoint_id: str,
                           expected_revision: str | None = None) -> dict[str, Any]:
        """Restore the candidate to an attempt checkpoint.

        ``expected_revision`` is the caller's view of the candidate *before*
        restore.  A mismatch means another writer changed the candidate and is
        rejected without touching any file.  The result is verified after the
        restore; a failed verification raises instead of returning success.
        """
        with self._checkpoint_lock:
            checkpoint = self._checkpoint(checkpoint_id)
            current, current_directories = self._scan(self.root, reject_links=True)
            actual = _revision(_fingerprints(current))
            if expected_revision is not None and actual != expected_revision:
                raise CheckpointConflict(
                    "Candidate changed outside this repair attempt; refusing to overwrite it",
                    checkpoint_id=checkpoint_id,
                    expected_revision=expected_revision,
                    actual_revision=actual,
                )
            self._restore_preflight(checkpoint, current, current_directories)
            restored_files: list[str] = []
            removed_files: list[str] = []
            created_directories: list[str] = []
            removed_directories: list[str] = []
            try:
                # Delete files that did not exist in the checkpoint.
                for relative in sorted(current.keys() - checkpoint.files.keys()):
                    target = _safe_target(self.root, relative)
                    if target.is_file():
                        target.unlink()
                        removed_files.append(relative)

                # Recreate the checkpoint's directory skeleton.
                for relative in checkpoint.directories:
                    target = _safe_target(self.root, relative)
                    if not target.exists():
                        target.mkdir(parents=True)
                        created_directories.append(relative)

                # Restore every checkpoint file with its original permissions.
                for relative, data in checkpoint.files.items():
                    target = _safe_target(self.root, relative)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    exists = target.is_file()
                    if not exists or target.read_bytes() != data:
                        self._write_atomic(target, data, checkpoint.modes.get(relative, 0o644))
                        restored_files.append(relative)
                    else:
                        mode = checkpoint.modes.get(relative)
                        if mode is not None and stat.S_IMODE(target.stat().st_mode) != mode:
                            target.chmod(mode)

                # Empty directories created after the checkpoint are not part
                # of the candidate's source state.  Never remove non-empty ones.
                for relative in sorted(set(current_directories) - set(checkpoint.directories),
                                       key=lambda value: value.count("/"), reverse=True):
                    target = _safe_target(self.root, relative)
                    try:
                        target.rmdir()
                        removed_directories.append(relative)
                    except OSError:
                        pass

                after, _ = self._scan(self.root, reject_links=True)
                after_revision = _revision(_fingerprints(after))
            except CheckpointError:
                raise
            except Exception as exc:
                raise CheckpointRestoreError(
                    f"Checkpoint restore failed: {type(exc).__name__}: {exc}",
                    checkpoint_id=checkpoint_id,
                    expected_revision=checkpoint.revision,
                    actual_revision=self._actual_revision(),
                    cause=f"{type(exc).__name__}: {exc}",
                ) from exc
            if after_revision != checkpoint.revision:
                raise CheckpointRestoreError(
                    "Checkpoint restore verification failed; candidate is not at the checkpoint revision",
                    checkpoint_id=checkpoint_id,
                    expected_revision=checkpoint.revision,
                    actual_revision=after_revision,
                )
            return {
                "status": "restored",
                "checkpoint_id": checkpoint_id,
                "revision": after_revision,
                "restored_files": restored_files,
                "removed_files": removed_files,
                "created_directories": created_directories,
                "removed_directories": removed_directories,
                "files_restored": len(restored_files),
                "files_removed": len(removed_files),
            }

    def export_patch(self, summary: str = "") -> dict[str, Any]:
        candidate = self._candidate()
        changes = self._changes(candidate)
        return {
            "version": 2,
            "patch_id": uuid.uuid4().hex,
            "run_id": self.run_id,
            "project_root": str(self.project_root),
            "summary": summary,
            "changes": changes,
            "diff": "\n".join(change["diff"] for change in changes),
            "source_fingerprints": _fingerprints(self._baseline),
            "candidate_revision": _revision(_fingerprints(candidate)),
        }

    @classmethod
    def _decode_change(cls, change: dict[str, Any], side: str) -> bytes | None:
        encoded, code = change.get(f"{side}_bytes"), change.get(f"{side}_code")
        if f"{side}_bytes" not in change or f"{side}_code" not in change:
            raise WorkspaceError("Patch is missing lossless content fields.")
        if encoded is None:
            if code is not None or change.get(f"{side}_sha256") is not None:
                raise WorkspaceError("Inconsistent missing-file content in patch.")
            return None
        if not isinstance(encoded, str) or len(encoded) > (cls.MAX_FILE_BYTES + 2) // 3 * 4:
            raise WorkspaceError("Invalid or oversized patch file content.")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError) as exc:
            raise WorkspaceError("Invalid base64 patch file content.") from exc
        if len(data) > cls.MAX_FILE_BYTES or code != _preview(data) or change.get(f"{side}_sha256") != _hash(data):
            raise WorkspaceError("Patch content, preview, and fingerprint disagree.")
        return data

    @classmethod
    def _validate_patch(cls, root: Path, patch: dict[str, Any]) -> tuple[str, list[tuple[str, bytes | None, bytes | None, int]]]:
        if not isinstance(patch, dict) or patch.get("version") != 2:
            raise WorkspaceError("Expected a version 2 workspace patch.")
        patch_id = _validate_id(patch.get("patch_id"), "patch_id")
        _validate_id(patch.get("run_id"), "run_id")
        if patch.get("project_root") != str(root):
            raise WorkspaceError("Patch was generated for a different project root.")
        fingerprints = patch.get("source_fingerprints")
        changes = patch.get("changes")
        if not isinstance(fingerprints, dict) or len(fingerprints) > cls.MAX_FILES or not isinstance(changes, list):
            raise WorkspaceError("Patch must include a complete source snapshot and changes list.")
        if len(changes) > cls.MAX_FILES:
            raise WorkspaceError("Patch exceeds workspace file limit.")
        for name, fingerprint in fingerprints.items():
            _relative_path(name)
            if not isinstance(fingerprint, str) or not _HASH_PATTERN.fullmatch(fingerprint):
                raise WorkspaceError("Invalid source fingerprint.")
        expected = dict(fingerprints)
        decoded = []
        seen = set()
        total_bytes = 0
        for change in changes:
            if not isinstance(change, dict):
                raise WorkspaceError("Invalid patch change entry.")
            name = _relative_path(change.get("file"))
            if name.casefold() in seen:
                raise WorkspaceError(f"Duplicate patch target: {name}")
            seen.add(name.casefold())
            target = _safe_target(root, name)
            if target.exists() and not target.is_file():
                raise WorkspaceError(f"Patch target is not a regular file: {name}")
            old = cls._decode_change(change, "old")
            new = cls._decode_change(change, "new")
            if old == new:
                raise WorkspaceError(f"Patch entry has no change: {name}")
            if change.get("diff") != _diff(name, old, new):
                raise WorkspaceError("Patch diff does not match its contents.")
            if fingerprints.get(name) != (None if old is None else _hash(old)):
                raise WorkspaceError(f"Patch preimage disagrees with source snapshot: {name}")
            if new is None:
                expected.pop(name, None)
            else:
                expected[name] = _hash(new)
            total_bytes += len(old or b"") + len(new or b"")
            if total_bytes > cls.MAX_BYTES * 2:
                raise WorkspaceError("Patch exceeds workspace byte limit.")
            mode = change.get("mode", 0o644)
            if not isinstance(mode, int) or mode < 0 or mode & ~0o777:
                raise WorkspaceError("Patch contains invalid permission bits.")
            decoded.append((name, old, new, mode))
        if patch.get("candidate_revision") != _revision(expected):
            raise WorkspaceError("Patch contents do not match the candidate revision.")
        if patch.get("diff") != "\n".join(change["diff"] for change in changes):
            raise WorkspaceError("Combined patch diff does not match its changes.")
        current, _ = cls._scan(root)
        if _fingerprints(current) != fingerprints:
            raise StalePatchError("Source snapshot changed after staging; regenerate and verify the patch.")
        return patch_id, decoded

    @staticmethod
    def _write_atomic(target: Path, data: bytes, mode: int) -> None:
        descriptor, name = tempfile.mkstemp(prefix=".tmp-mda-", dir=target.parent)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.chmod(mode)
            os.replace(temporary, target)
        finally:
            if temporary.exists():
                temporary.unlink()

    @classmethod
    def apply(cls, project_root: str, patch: dict[str, Any]) -> dict[str, Any]:
        supplied_root = Path(project_root).absolute()
        if _is_link(supplied_root):
            raise WorkspaceError("Project root cannot be a symbolic link or junction.")
        root = supplied_root.resolve(strict=True)
        with _apply_lock(root):
            patch_id, changes = cls._validate_patch(root, patch)
            if not changes:
                return {"applied": False, "status": "no_changes", "files": [], "patch_id": patch_id}
            backup = _safe_target(root, f".minidevagent/backups/{patch_id}", internal=True)
            backup.mkdir(parents=True, exist_ok=False)
            originals: dict[str, tuple[bytes | None, int]] = {}
            created_directories: list[Path] = []
            changed: list[str] = []
            for name, old, _, _ in changes:
                target = _safe_target(root, name)
                original_mode = stat.S_IMODE(target.stat().st_mode) if old is not None else 0o644
                originals[name] = (old, original_mode)
                if old is not None:
                    saved = _safe_target(backup, f"files/{name}", internal=True)
                    saved.parent.mkdir(parents=True, exist_ok=True)
                    saved.write_bytes(old)
            manifest = {"patch_id": patch_id, "run_id": patch["run_id"], "summary": patch.get("summary", ""),
                        "files": [{"file": name, "existed": old is not None, "mode": originals[name][1]}
                                  for name, old, _, _ in changes]}
            (backup / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=True, indent=2), encoding="utf-8")
            # Catch edits made while backing up, before touching any source file.
            cls._validate_patch(root, patch)
            try:
                for name, old, new, mode in changes:
                    target = _safe_target(root, name)
                    if (target.read_bytes() if target.exists() else None) != old:
                        raise StalePatchError(f"Source file changed during apply: {name}")
                    missing = []
                    parent = target.parent
                    while parent != root and not parent.exists():
                        missing.append(parent)
                        parent = parent.parent
                    for directory in reversed(missing):
                        _safe_target(root, directory.relative_to(root).as_posix())
                        directory.mkdir()
                        created_directories.append(directory)
                    changed.append(name)
                    if new is None:
                        target.unlink()
                    else:
                        cls._write_atomic(target, new, mode)
                current, _ = cls._scan(root)
                if _revision(_fingerprints(current)) != patch["candidate_revision"]:
                    raise WorkspaceError("Source changed during application; rolling back this patch.")
            except BaseException as exc:
                rollback_errors = []
                proposed = {name: new for name, _, new, _ in changes}
                for name in reversed(changed):
                    try:
                        target = _safe_target(root, name)
                        old, mode = originals[name]
                        current_bytes = target.read_bytes() if target.exists() else None
                        if current_bytes not in (old, proposed[name]):
                            raise WorkspaceError("Concurrent user edit detected during rollback; leaving it untouched")
                        if current_bytes == old:
                            continue
                        if old is None:
                            target.unlink(missing_ok=True)
                        else:
                            # A separate restore primitive permits recovery when a write helper fails.
                            _restore_atomic(target, old, mode)
                    except OSError as restore_error:
                        rollback_errors.append(f"{name}: {restore_error}")
                    except WorkspaceError as restore_error:
                        rollback_errors.append(f"{name}: {restore_error}")
                for directory in reversed(created_directories):
                    try:
                        directory.rmdir()
                    except OSError:
                        pass  # A concurrent external file must not be deleted.
                if rollback_errors:
                    raise WorkspaceError(f"Apply failed and rollback was incomplete; backups: {backup}; "
                                         + "; ".join(rollback_errors)) from exc
                raise WorkspaceError(f"Apply failed; source changes rolled back: {exc}") from exc
            return {"applied": True, "status": "applied", "patch_id": patch_id,
                    "files": changed, "backup_dir": str(backup), "candidate_revision": patch["candidate_revision"]}

    def close(self) -> None:
        if self._closed:
            return
        # Cleanup only the exact temporary directory created by this instance.
        if Path(self._temporary.name).absolute() != self._temporary_path or _is_link(self._temporary_path):
            raise WorkspaceError("Temporary workspace identity changed; refusing cleanup.")
        with self._checkpoint_lock:
            self._checkpoints.clear()
        self._temporary.cleanup()
        self._closed = True

    def __enter__(self) -> Workspace:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def _restore_atomic(target: Path, data: bytes, mode: int) -> None:
    """Independent recovery path; preserve source bytes and permissions."""
    descriptor, name = tempfile.mkstemp(prefix=".tmp-mda-restore-", dir=target.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(mode)
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()


@contextlib.contextmanager
def _apply_lock(root: Path) -> Iterator[None]:
    """Serialize cooperating thread/process apply operations for this root."""
    key = os.path.normcase(str(root))
    with _LOCKS_GUARD:
        mutex = _LOCKS.setdefault(key, threading.Lock())
    if not mutex.acquire(timeout=30):
        raise WorkspaceError("Timed out waiting for another patch application.")
    handle = None
    locked = False
    try:
        metadata = _safe_target(root, ".minidevagent", internal=True)
        metadata.mkdir(exist_ok=True)
        lock_path = _safe_target(root, ".minidevagent/apply.lock", internal=True)
        handle = lock_path.open("a+b")
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b"\0")
            handle.flush()
        deadline = time.monotonic() + 30
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise WorkspaceError("Timed out waiting for another patch application.") from exc
                time.sleep(0.05)
        yield
    finally:
        try:
            if handle is not None:
                try:
                    if locked:
                        handle.seek(0)
                        if os.name == "nt":
                            import msvcrt
                            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                finally:
                    handle.close()
        finally:
            mutex.release()
