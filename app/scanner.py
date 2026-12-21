"""Stable recursive scanning of ARM makeMKV title files."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

ARM_TITLE_PATTERN = re.compile(r"_t\d{1,3}\.(?:mkv|mp4|m4v|ts)$", re.IGNORECASE)

IGNORED_DIRECTORY_NAMES = frozenset({".Trash", ".trash", "@eaDir", "#recycle", "lost+found"})

TITLE_EXTENSIONS = (".mkv", ".mp4", ".m4v", ".ts")


def is_arm_title(filename):
    """True for ARM title files such as ``Movie_t01.mkv`` (case-insensitive)."""

    return bool(ARM_TITLE_PATTERN.search(filename or ""))


def is_ignored_directory(name):
    if not name:
        return False
    if name.startswith("."):
        return True
    return name in IGNORED_DIRECTORY_NAMES


@dataclass(frozen=True)
class TitleEntry:
    relative_path: str
    size: int
    mtime_ns: int


@dataclass
class Snapshot:
    root: str
    fingerprint: str
    newest_mtime_ns: int
    titles: tuple = ()
    title_directories: tuple = ()

    @property
    def has_titles(self):
        return bool(self.titles)


def _walk(root):
    """Yield ``(directory, title_filenames)`` skipping ignored entries."""

    root_path = Path(root)
    for current, dirnames, filenames in os.walk(root_path, topdown=True, followlinks=False):
        current_path = Path(current)
        kept = []
        for name in dirnames:
            if is_ignored_directory(name):
                continue
            if (current_path / name).is_symlink():
                continue
            kept.append(name)
        dirnames[:] = sorted(kept)
        titles = []
        for name in sorted(filenames):
            if not is_arm_title(name):
                continue
            candidate = current_path / name
            try:
                if candidate.is_symlink() or not candidate.is_file():
                    continue
            except OSError:
                continue
            titles.append(name)
        yield current_path, titles


def scan(root):
    """Scan ``root`` recursively and return a :class:`Snapshot`."""

    root_path = Path(root)
    entries = []
    title_directories = set()
    newest = 0
    for directory, titles in _walk(root_path):
        if not titles:
            continue
        title_directories.add(str(directory))
        for name in titles:
            path = directory / name
            try:
                info = path.stat()
            except OSError:
                continue
            entries.append(
                TitleEntry(
                    relative_path=str(path.relative_to(root_path)),
                    size=info.st_size,
                    mtime_ns=info.st_mtime_ns,
                )
            )
            newest = max(newest, info.st_mtime_ns)
    entries.sort(key=lambda item: item.relative_path)
    return Snapshot(
        root=str(root_path),
        fingerprint=_fingerprint(entries),
        newest_mtime_ns=newest,
        titles=tuple(entries),
        title_directories=tuple(sorted(title_directories)),
    )


def _fingerprint(entries):
    payload = [[entry.relative_path, entry.size, entry.mtime_ns] for entry in entries]
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def fingerprint(root):
    return scan(root).fingerprint


def title_roots(root):
    """Return the highest title-containing directories below ``root``.

    Descent stops at the first directory holding a title, so job roots never
    overlap.
    """

    root_path = Path(root)
    found = []
    for current, dirnames, filenames in os.walk(root_path, topdown=True, followlinks=False):
        current_path = Path(current)
        kept = []
        for name in dirnames:
            if is_ignored_directory(name):
                continue
            if (current_path / name).is_symlink():
                continue
            kept.append(name)
        dirnames[:] = sorted(kept)
        if any(is_arm_title(name) for name in filenames):
            found.append(current_path)
            dirnames[:] = []
    return found


class StabilityTracker:
    """Track identical recursive fingerprints across worker loops."""

    def __init__(self):
        self._state = {}

    def observe(self, root, snapshot, settle_seconds, stable_scans, now):
        key = str(root)
        state = self._state.get(key)
        if state is None or state["fingerprint"] != snapshot.fingerprint:
            state = {"fingerprint": snapshot.fingerprint, "count": 1}
            self._state[key] = state
        else:
            state["count"] += 1
        if not snapshot.has_titles:
            state["count"] = 0
            return False
        if state["count"] < max(1, int(stable_scans)):
            return False
        settled_for = now - (snapshot.newest_mtime_ns / 1_000_000_000)
        return settled_for >= max(0, float(settle_seconds))

    def forget(self, root):
        self._state.pop(str(root), None)

    def reset(self):
        self._state.clear()

    def count(self, root):
        state = self._state.get(str(root))
        return 0 if state is None else state["count"]
