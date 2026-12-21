"""No-overwrite publication, cross-device copies, undo, and reconciliation.

Every publication goes through an atomic no-overwrite hard link, so an
existing target is never replaced and a losing race simply moves on to the
conflict policy. Nothing in this module deletes an ambiguous duplicate: when
a source and target both exist, the evidence is reported instead.
"""

from __future__ import annotations

import errno
import hashlib
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

PUBLISHED = "published"
CLEANUP_FAILED = "cleanup_failed"
SKIPPED = "skipped"
FAILED = "failed"
ALREADY_RESTORED = "already_restored"
AMBIGUOUS = "ambiguous"

NOT_PUBLISHED = "not_published"

CONFLICT_POLICIES = ("skip", "suffix")

MAX_SUFFIX = 999

COPY_CHUNK = 1024 * 1024


class ApplyError(ValueError):
    """Raised for invalid move arguments such as an unknown conflict policy."""


@dataclass(frozen=True)
class MoveResult:
    status: str
    source: str
    target: str
    method: str = ""
    message: str = ""
    suffixed: bool = False

    @property
    def ok(self):
        return self.status in (PUBLISHED, SKIPPED, ALREADY_RESTORED)

    @property
    def needs_review(self):
        return self.status in (CLEANUP_FAILED, AMBIGUOUS, FAILED)


def reconcile_paths(source, target):
    """Report what the filesystem proves about one interrupted operation."""

    source_exists = _exists(source)
    target_exists = _exists(target)
    if source_exists and target_exists:
        return CLEANUP_FAILED
    if target_exists:
        return PUBLISHED
    if source_exists:
        return NOT_PUBLISHED
    return FAILED


def move_file(source, target, source_root=None, target_root=None, on_conflict="skip"):
    """Publish ``source`` as ``target`` without ever overwriting a target."""

    if on_conflict not in CONFLICT_POLICIES:
        raise ApplyError(f"on_conflict must be one of {CONFLICT_POLICIES}, got {on_conflict!r}")

    source_path = Path(source)
    target_path = Path(target)

    problem = _validate_source(source_path, source_root)
    if problem:
        return MoveResult(FAILED, str(source_path), str(target_path), message=problem)

    problem = _validate_target(target_path, target_root)
    if problem:
        return MoveResult(FAILED, str(source_path), str(target_path), message=problem)

    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return MoveResult(FAILED, str(source_path), str(target_path), message=f"cannot create parent: {exc}")

    if same_device(source_path, target_path.parent):
        return _publish_same_device(source_path, target_path, on_conflict)
    return _publish_copy(source_path, target_path, on_conflict)


def same_device(source, target_directory):
    try:
        return os.stat(source).st_dev == os.stat(target_directory).st_dev
    except OSError:
        return False


def _validate_source(source_path, source_root):
    if not source_path.exists():
        return "source does not exist"
    if source_path.is_symlink():
        return "source is a symlink"
    if not source_path.is_file():
        return "source is not a regular file"
    try:
        _ensure_within(source_root, source_path, "source")
    except ApplyError as exc:
        return str(exc)
    return ""


def _validate_target(target_path, target_root):
    if target_path.is_symlink():
        return "target is a symlink"
    if ".." in target_path.parts:
        return "target path must not contain '..'"
    try:
        _ensure_within(target_root, target_path, "target")
    except ApplyError as exc:
        return str(exc)
    return ""


def _ensure_within(root, path, label):
    if root is None:
        return
    root_resolved = Path(root).resolve(strict=False)
    path_resolved = Path(path).resolve(strict=False)
    if path_resolved == root_resolved:
        raise ApplyError(f"{label} must not be the root directory")
    if root_resolved not in path_resolved.parents:
        raise ApplyError(f"{label} {path_resolved} escapes root {root_resolved}")


def candidates(target_path, on_conflict):
    yield target_path
    if on_conflict != "suffix":
        return
    stem = target_path.stem
    suffix = target_path.suffix
    for index in range(1, MAX_SUFFIX + 1):
        yield target_path.with_name(f"{stem} ({index}){suffix}")


def _publish_same_device(source_path, target_path, on_conflict):
    for candidate in candidates(target_path, on_conflict):
        try:
            os.link(source_path, candidate)
        except FileExistsError:
            continue
        except OSError as exc:
            return MoveResult(
                FAILED, str(source_path), str(candidate), method="link", message=f"link failed: {exc}"
            )
        try:
            _unlink(source_path)
        except OSError as exc:
            return MoveResult(
                CLEANUP_FAILED,
                str(source_path),
                str(candidate),
                method="link",
                message=f"published but source unlink failed: {exc}",
                suffixed=candidate != target_path,
            )
        return MoveResult(
            PUBLISHED,
            str(source_path),
            str(candidate),
            method="link",
            suffixed=candidate != target_path,
        )
    return MoveResult(
        SKIPPED,
        str(source_path),
        str(target_path),
        method="link",
        message="target exists and conflict policy is skip",
    )


def _publish_copy(source_path, target_path, on_conflict):
    try:
        before = os.stat(source_path)
        source_hash = _sha256_file(source_path)
        tmp_path = _temp_path(target_path)
        _copy_bytes(source_path, tmp_path)
        copied_hash = _sha256_file(tmp_path)
        after = os.stat(source_path)
    except OSError as exc:
        return MoveResult(FAILED, str(source_path), str(target_path), method="copy", message=f"copy failed: {exc}")

    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        _discard(tmp_path)
        return MoveResult(
            FAILED,
            str(source_path),
            str(target_path),
            method="copy",
            message="source changed during copy",
        )
    if source_hash != copied_hash:
        _discard(tmp_path)
        return MoveResult(
            FAILED,
            str(source_path),
            str(target_path),
            method="copy",
            message="checksum mismatch after copy",
        )

    for candidate in candidates(target_path, on_conflict):
        if candidate.exists():
            continue
        try:
            os.link(tmp_path, candidate)
        except FileExistsError:
            continue
        except OSError as exc:
            _discard(tmp_path)
            return MoveResult(
                FAILED, str(source_path), str(candidate), method="copy", message=f"publish failed: {exc}"
            )
        try:
            _fsync_directory(candidate.parent)
        except OSError:
            pass
        try:
            _unlink(tmp_path)
        except OSError as exc:
            return MoveResult(
                CLEANUP_FAILED,
                str(source_path),
                str(candidate),
                method="copy",
                message=f"published but temporary cleanup failed: {exc}",
                suffixed=candidate != target_path,
            )
        try:
            _unlink(source_path)
        except OSError as exc:
            return MoveResult(
                CLEANUP_FAILED,
                str(source_path),
                str(candidate),
                method="copy",
                message=f"published but source unlink failed: {exc}",
                suffixed=candidate != target_path,
            )
        return MoveResult(
            PUBLISHED, str(source_path), str(candidate), method="copy", suffixed=candidate != target_path
        )

    _discard(tmp_path)
    return MoveResult(
        SKIPPED,
        str(source_path),
        str(target_path),
        method="copy",
        message="target exists and conflict policy is skip",
    )


def _copy_bytes(source_path, tmp_path):
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    with os.fdopen(fd, "wb") as destination, open(source_path, "rb") as source:
        while True:
            chunk = source.read(COPY_CHUNK)
            if not chunk:
                break
            destination.write(chunk)
        destination.flush()
        os.fsync(destination.fileno())


def _temp_path(target_path):
    token = secrets.token_hex(8)
    return target_path.parent / f".{target_path.name}.{token}.tmp"


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(COPY_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EBADF):
            raise
    finally:
        os.close(fd)


def _unlink(path):
    os.unlink(path)


def _discard(path):
    try:
        _unlink(path)
    except OSError:
        pass


def _exists(path):
    try:
        return Path(path).exists()
    except OSError:
        return False


def undo_move(original, current, target_root=None):
    """Restore ``current`` to ``original`` without overwriting anything."""

    original_path = Path(original)
    current_path = Path(current)

    if original_path.is_symlink() or current_path.is_symlink():
        return MoveResult(FAILED, str(current_path), str(original_path), message="symlink involved in undo")

    original_exists = original_path.exists()
    current_exists = current_path.exists()

    if original_exists and current_exists:
        return MoveResult(
            AMBIGUOUS,
            str(current_path),
            str(original_path),
            message="both the original and the renamed file exist; resolve manually",
        )
    if original_exists and not current_exists:
        return MoveResult(
            ALREADY_RESTORED,
            str(current_path),
            str(original_path),
            message="original already restored",
        )
    if not original_exists and not current_exists:
        return MoveResult(
            FAILED,
            str(current_path),
            str(original_path),
            message="neither the original nor the renamed file exists",
        )

    result = move_file(current_path, original_path, target_root=target_root, on_conflict="skip")
    if result.status == SKIPPED:
        return MoveResult(
            AMBIGUOUS,
            str(current_path),
            str(original_path),
            method=result.method,
            message="original reappeared during undo",
        )
    return result
