"""SQLite state store for jobs, plans, actions, and settings.

Every state change that a web request, a matcher subprocess, or a worker pass
can race on is expressed as a conditional UPDATE. Apply and undo keep separate
action rows: undo links to its apply row through ``parent_action_id`` and never
rewrites apply history.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import sqlite3
from pathlib import Path

from . import config

JOB_STATUSES = (
    "new",
    "probing",
    "ready",
    "approved",
    "applying",
    "done",
    "partial",
    "failed",
    "ignored",
    "undo_requested",
    "undoing",
    "undone",
)

FILE_STATUSES = (
    "pending",
    "moving",
    "copying",
    "moved",
    "copied",
    "skipped",
    "failed",
    "cleanup_failed",
    "unmatched",
    "excluded",
    "undone",
)

ACTION_STATUSES = (
    "interrupted",
    "moving",
    "copying",
    "published",
    "cleanup_failed",
    "failed",
    "skipped",
    "ambiguous",
    "already_restored",
    "undone",
)

ACTION_OPERATIONS = ("apply", "undo")

READY_ONLY_FILE_FIELDS = ("season", "episode", "episode_title", "target_path")

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_path TEXT NOT NULL UNIQUE,
    fingerprint TEXT NOT NULL DEFAULT '',
    remaining_fingerprint TEXT,
    show TEXT,
    year INTEGER,
    season INTEGER,
    confidence REAL,
    status TEXT NOT NULL DEFAULT 'new',
    run INTEGER NOT NULL DEFAULT 1,
    plan_json TEXT,
    snapshot_json TEXT,
    error TEXT,
    overrides_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    applied_at TEXT
);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    source_path TEXT NOT NULL,
    filename TEXT NOT NULL DEFAULT '',
    disc INTEGER,
    title_index INTEGER,
    duration REAL,
    season INTEGER,
    episode INTEGER,
    episode_title TEXT,
    target_path TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
    parent_action_id INTEGER REFERENCES actions(id) ON DELETE SET NULL,
    operation TEXT NOT NULL,
    source_path TEXT NOT NULL,
    target_path TEXT NOT NULL,
    filename TEXT,
    size INTEGER,
    status TEXT NOT NULL DEFAULT 'interrupted',
    message TEXT,
    run INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exclusions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    source_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (job_id, source_path)
);

CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_files_job ON files(job_id);
CREATE INDEX IF NOT EXISTS idx_files_job_status ON files(job_id, status);
CREATE INDEX IF NOT EXISTS idx_actions_job ON actions(job_id);
CREATE INDEX IF NOT EXISTS idx_actions_operation_status ON actions(operation, status);
CREATE INDEX IF NOT EXISTS idx_actions_parent ON actions(parent_action_id);
CREATE INDEX IF NOT EXISTS idx_exclusions_job ON exclusions(job_id);
"""


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Database:
    """Thread-tolerant SQLite access for the web, worker, and matcher."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = None

    def connect(self):
        if self._conn is None:
            conn = sqlite3.connect(
                str(self.path),
                timeout=30.0,
                isolation_level=None,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.executescript(SCHEMA)
            _add_missing_action_columns(conn)
            self._conn = conn
        return self._conn

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    @contextlib.contextmanager
    def transaction(self):
        conn = self.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    # -- settings ---------------------------------------------------------

    def get_settings(self):
        conn = self.connect()
        settings = dict(config.DEFAULT_SETTINGS)
        for row in conn.execute("SELECT key, value FROM settings"):
            settings[row["key"]] = row["value"]
        return settings

    def stored_settings(self):
        rows = self.connect().execute("SELECT key, value FROM settings")
        return {row["key"]: row["value"] for row in rows}

    def save_settings(self, values):
        with self.transaction() as conn:
            for key, value in values.items():
                conn.execute(
                    "INSERT INTO settings(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, str(value)),
                )
        return self.get_settings()

    # -- jobs -------------------------------------------------------------

    def create_job(self, source_path, fingerprint="", overrides=None):
        stamp = utcnow()
        conn = self.connect()
        conn.execute(
            "INSERT INTO jobs(source_path, fingerprint, status, run, created_at, updated_at, overrides_json) "
            "VALUES(?, ?, 'new', 1, ?, ?, ?) "
            "ON CONFLICT(source_path) DO NOTHING",
            (str(source_path), fingerprint, stamp, stamp, _dumps(overrides) if overrides else None),
        )
        row = conn.execute("SELECT * FROM jobs WHERE source_path = ?", (str(source_path),)).fetchone()
        return dict(row)

    def get_job(self, job_id):
        row = self.connect().execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None

    def get_job_by_source(self, source_path):
        row = self.connect().execute("SELECT * FROM jobs WHERE source_path = ?", (str(source_path),)).fetchone()
        return dict(row) if row else None

    def list_jobs(self, statuses=None, limit=200):
        conn = self.connect()
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            rows = conn.execute(
                f"SELECT * FROM jobs WHERE status IN ({placeholders}) ORDER BY id DESC LIMIT ?",
                (*statuses, limit),
            )
        else:
            rows = conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(row) for row in rows]

    def status_counts(self):
        rows = self.connect().execute("SELECT status, COUNT(*) AS count FROM jobs GROUP BY status")
        return {row["status"]: row["count"] for row in rows}

    def jobs_with_status(self, statuses, order="id"):
        conn = self.connect()
        placeholders = ",".join("?" for _ in statuses)
        rows = conn.execute(
            f"SELECT * FROM jobs WHERE status IN ({placeholders}) ORDER BY {order}", tuple(statuses)
        )
        return [dict(row) for row in rows]

    def update_job(self, job_id, **fields):
        if not fields:
            return False
        fields["updated_at"] = utcnow()
        assignments = ", ".join(f"{key} = ?" for key in fields)
        params = [*fields.values(), job_id]
        cursor = self.connect().execute(f"UPDATE jobs SET {assignments} WHERE id = ?", params)
        return cursor.rowcount > 0

    def transition(self, job_id, expected, new, expected_run=None, **fields):
        """Conditionally move a job between states."""

        if new not in JOB_STATUSES:
            raise ValueError(f"unknown job status {new!r}")
        expected_values = (expected,) if isinstance(expected, str) else tuple(expected)
        if not expected_values:
            raise ValueError("expected status is required")
        fields = dict(fields)
        fields["status"] = new
        fields["updated_at"] = utcnow()
        assignments = ", ".join(f"{key} = ?" for key in fields)
        placeholders = ",".join("?" for _ in expected_values)
        sql = f"UPDATE jobs SET {assignments} WHERE id = ? AND status IN ({placeholders})"
        params = [*fields.values(), job_id, *expected_values]
        if expected_run is not None:
            sql += " AND run = ?"
            params.append(int(expected_run))
        cursor = self.connect().execute(sql, params)
        return cursor.rowcount > 0

    def save_matcher_result(self, job_id, run, plan, snapshot, show=None, year=None, season=None, confidence=None):
        """Store a completed plan, but only for the run that asked for it."""

        now = utcnow()
        cursor = self.connect().execute(
            "UPDATE jobs SET status = 'ready', plan_json = ?, snapshot_json = ?, show = ?, year = ?, "
            "season = ?, confidence = ?, error = NULL, updated_at = ? "
            "WHERE id = ? AND status = 'probing' AND run = ?",
            (
                _dumps(plan),
                _dumps(snapshot),
                show,
                year,
                season,
                confidence,
                now,
                job_id,
                int(run),
            ),
        )
        return cursor.rowcount > 0

    def fail_probe(self, job_id, run, message):
        cursor = self.connect().execute(
            "UPDATE jobs SET status = 'failed', error = ?, updated_at = ? "
            "WHERE id = ? AND status = 'probing' AND run = ?",
            (str(message), utcnow(), job_id, int(run)),
        )
        return cursor.rowcount > 0

    def requeue_job(self, job_id, clear_exclusions=False):
        """Automatic requeue: new run, no stale plan, exclusions preserved."""

        now = utcnow()
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                return False
            run = int(row["run"]) + 1
            conn.execute("DELETE FROM files WHERE job_id = ?", (job_id,))
            conn.execute(
                "UPDATE jobs SET status = 'new', run = ?, plan_json = NULL, snapshot_json = NULL, "
                "remaining_fingerprint = NULL, show = NULL, year = NULL, season = NULL, "
                "confidence = NULL, error = NULL, applied_at = NULL, updated_at = ? WHERE id = ?",
                (run, now, job_id),
            )
            if clear_exclusions:
                conn.execute("DELETE FROM exclusions WHERE job_id = ?", (job_id,))
        return True

    def set_fingerprint(self, job_id, fingerprint_value):
        return self.update_job(job_id, fingerprint=fingerprint_value)

    def set_remaining_fingerprint(self, job_id, fingerprint_value):
        return self.update_job(job_id, remaining_fingerprint=fingerprint_value)

    # -- files ------------------------------------------------------------

    def replace_files(self, job_id, entries):
        now = utcnow()
        with self.transaction() as conn:
            conn.execute("DELETE FROM files WHERE job_id = ?", (job_id,))
            for entry in entries:
                conn.execute(
                    "INSERT INTO files(job_id, source_path, filename, disc, title_index, duration, season, "
                    "episode, episode_title, target_path, status, message, created_at, updated_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        job_id,
                        str(entry.get("source_path") or entry.get("source") or ""),
                        entry.get("filename", ""),
                        entry.get("disc"),
                        entry.get("title_index"),
                        entry.get("duration"),
                        entry.get("season"),
                        entry.get("episode"),
                        entry.get("episode_title"),
                        entry.get("target_path") or entry.get("target"),
                        entry.get("status", "pending"),
                        entry.get("message"),
                        now,
                        now,
                    ),
                )
        return self.get_files(job_id)

    def get_files(self, job_id):
        rows = self.connect().execute(
            "SELECT * FROM files WHERE job_id = ? ORDER BY id", (job_id,)
        )
        return [dict(row) for row in rows]

    def get_file(self, file_id):
        row = self.connect().execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
        return dict(row) if row else None

    def update_file(self, file_id, **fields):
        if not fields:
            return False
        fields["updated_at"] = utcnow()
        assignments = ", ".join(f"{key} = ?" for key in fields)
        cursor = self.connect().execute(
            f"UPDATE files SET {assignments} WHERE id = ?", [*fields.values(), file_id]
        )
        return cursor.rowcount > 0

    def set_file_episode(self, file_id, season, episode, episode_title=None, target_path=None):
        """Edit an episode only while the parent job is ready.

        A manually assigned file leaves ``unmatched`` for ``pending`` in the same guarded statement, so the
        flip cannot land after the job left ``ready``.
        """

        now = utcnow()
        cursor = self.connect().execute(
            "UPDATE files SET season = ?, episode = ?, episode_title = COALESCE(?, episode_title), "
            "target_path = COALESCE(?, target_path), updated_at = ?, "
            "status = CASE WHEN status = 'unmatched' THEN 'pending' ELSE status END "
            "WHERE id = ? AND job_id IN (SELECT id FROM jobs WHERE status = 'ready')",
            (season, episode, episode_title, target_path, now, file_id),
        )
        return cursor.rowcount > 0

    # -- actions ----------------------------------------------------------

    def journal_action(
        self,
        job_id,
        operation,
        source_path,
        target_path,
        file_id=None,
        parent_action_id=None,
        status="interrupted",
        run=1,
        filename=None,
        size=None,
    ):
        if operation not in ACTION_OPERATIONS:
            raise ValueError(f"unknown operation {operation!r}")
        now = utcnow()
        cursor = self.connect().execute(
            "INSERT INTO actions(job_id, file_id, parent_action_id, operation, source_path, target_path, "
            "filename, size, status, run, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                job_id,
                file_id,
                parent_action_id,
                operation,
                str(source_path),
                str(target_path),
                filename,
                None if size is None else int(size),
                status,
                int(run),
                now,
                now,
            ),
        )
        return cursor.lastrowid

    def finish_action(self, action_id, status, message=None, target_path=None):
        if status not in ACTION_STATUSES:
            raise ValueError(f"unknown action status {status!r}")
        cursor = self.connect().execute(
            "UPDATE actions SET status = ?, message = COALESCE(?, message), "
            "target_path = COALESCE(?, target_path), updated_at = ? WHERE id = ?",
            (status, message, target_path, utcnow(), action_id),
        )
        return cursor.rowcount > 0

    def get_action(self, action_id):
        row = self.connect().execute("SELECT * FROM actions WHERE id = ?", (action_id,)).fetchone()
        return dict(row) if row else None

    def list_actions(self, job_id=None, limit=200):
        conn = self.connect()
        if job_id is None:
            rows = conn.execute(
                "SELECT * FROM actions ORDER BY id DESC LIMIT ?", (limit,)
            )
        else:
            rows = conn.execute(
                "SELECT * FROM actions WHERE job_id = ? ORDER BY id DESC LIMIT ?", (job_id, limit)
            )
        return [dict(row) for row in rows]

    def interrupted_actions(self):
        rows = self.connect().execute(
            "SELECT * FROM actions WHERE status IN ('interrupted', 'moving', 'copying') ORDER BY id"
        )
        return [dict(row) for row in rows]

    def undo_children(self, action_id):
        rows = self.connect().execute(
            "SELECT * FROM actions WHERE parent_action_id = ? AND operation = 'undo' ORDER BY id", (action_id,)
        )
        return [dict(row) for row in rows]

    def current_run_apply_actions(self, job_id, run):
        rows = self.connect().execute(
            "SELECT * FROM actions WHERE job_id = ? AND operation = 'apply' AND run = ? "
            "AND status IN ('published', 'cleanup_failed') ORDER BY id",
            (job_id, int(run)),
        )
        return [dict(row) for row in rows]

    # -- exclusions -------------------------------------------------------

    def add_exclusion(self, job_id, source_path):
        self.connect().execute(
            "INSERT INTO exclusions(job_id, source_path, created_at) VALUES(?, ?, ?) "
            "ON CONFLICT(job_id, source_path) DO NOTHING",
            (job_id, str(source_path), utcnow()),
        )

    def get_exclusions(self, job_id):
        rows = self.connect().execute(
            "SELECT source_path FROM exclusions WHERE job_id = ? ORDER BY source_path", (job_id,)
        )
        return [row["source_path"] for row in rows]

    def clear_exclusions(self, job_id):
        cursor = self.connect().execute("DELETE FROM exclusions WHERE job_id = ?", (job_id,))
        return cursor.rowcount


ACTION_COLUMN_MIGRATIONS = ("filename TEXT", "size INTEGER")


def _add_missing_action_columns(conn):
    """Add journal columns that a database created by an older release lacks."""

    existing = {row["name"] for row in conn.execute("PRAGMA table_info(actions)")}
    for definition in ACTION_COLUMN_MIGRATIONS:
        name = definition.split()[0]
        if name not in existing:
            conn.execute(f"ALTER TABLE actions ADD COLUMN {definition}")


def _dumps(value):
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def loads(value, default=None):
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def job_snapshot(job):
    return loads(job.get("snapshot_json"), {}) or {}


def job_plan(job):
    return loads(job.get("plan_json"), {}) or {}
