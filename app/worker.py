"""Worker loop: scan, match, apply, undo, recover, and heartbeat.

The worker is the only process with write access to the media mounts. It holds
a single nonblocking state-directory lock, runs crash recovery before touching
any queue, and reports its liveness through an atomic heartbeat file.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import apply as apply_module
from . import config as config_module
from . import db as db_module
from . import scanner

LOGGER_NAME = "tv-renamer.worker"
logger = logging.getLogger(LOGGER_NAME)

MATCHER_MODULE = "app.matcher"

HEARTBEAT_INTERVAL_MARGIN = 30

PROBE_FAILED_FILE_STATUS = "failed"
PLAN_TO_FILE_STATUS = {
    "matched": "pending",
    "unmatched": "unmatched",
    "extra": "unmatched",
    "probe_failed": "failed",
    "excluded": "excluded",
    "out_of_scope": "unmatched",
}

BUSY_STATUSES = ("probing", "applying", "undoing")
TERMINAL_STATUSES = ("done", "partial", "failed", "undone")


def sanitize_settings(settings):
    """Coerce settings into documented ranges, falling back on garbage."""

    settings = dict(settings or {})
    result = {}
    for key, default in config_module.DEFAULT_SETTINGS.items():
        raw = settings.get(key, default)
        if key in config_module.NUMERIC_BOUNDS:
            low, high = config_module.NUMERIC_BOUNDS[key]
            integer = key in config_module.INTEGER_SETTINGS
            value = _coerce_number(raw, default, integer)
            value = min(high, max(low, value))
            result[key] = str(int(value)) if integer else str(value)
        elif key in config_module.BOOLEAN_SETTINGS:
            result[key] = "1" if _truthy(raw) else "0"
        elif key == "on_conflict":
            result[key] = raw if raw in apply_module.CONFLICT_POLICIES else "skip"
        elif key == "output_mode":
            result[key] = raw if raw in config_module.OUTPUT_MODES else "library"
        elif raw is None or str(raw).strip() == "":
            result[key] = default
        else:
            result[key] = str(raw)
    return result


def _coerce_number(raw, default, integer):
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError, AttributeError):
        try:
            value = float(str(default).strip())
        except (TypeError, ValueError):
            value = 0.0
    if value != value or value in (float("inf"), float("-inf")):
        value = float(str(default))
    return int(value) if integer else value


def _truthy(value):
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def setting_int(settings, key):
    return int(sanitize_settings(settings)[key])


def setting_float(settings, key):
    return float(sanitize_settings(settings)[key])


def heartbeat_tolerance(settings):
    """Seconds of allowed silence, including a full matcher run."""

    clean = sanitize_settings(settings)
    return (
        int(clean["matcher_timeout"])
        + 4 * int(clean["scan_interval"])
        + HEARTBEAT_INTERVAL_MARGIN
    )


def path_context(incoming_root, source_path):
    """Return the folder names between the incoming root and a job root, outermost first."""

    if not incoming_root or not source_path:
        return ()
    try:
        relative = Path(source_path).relative_to(Path(incoming_root))
    except ValueError:
        return ()
    return relative.parts[:-1]


def build_matcher_command(
    settings,
    source_path,
    output_path,
    base_command=None,
    extra_arguments=None,
    exclusions=None,
    overrides=None,
):
    """Build the matcher subprocess argument vector."""

    clean = sanitize_settings(settings)
    overrides = overrides or {}
    command = list(base_command or [sys.executable, "-m", MATCHER_MODULE])
    command += [
        "--input",
        str(source_path),
        "--output",
        str(output_path),
        "--arm-only",
        "--output-mode",
        clean["output_mode"],
        "--library-root",
        clean["library_root"],
        "--show-folder-template",
        clean["show_folder_template"],
        "--season-folder-template",
        clean["season_folder_template"],
        "--filename-template",
        clean["filename_template"],
        "--create-season-folders",
        clean["create_season_folders"],
        "--on-conflict",
        clean["on_conflict"],
        "--probe-timeout",
        clean["probe_timeout"],
        "--total-timeout",
        clean["matcher_timeout"],
        "--max-cost",
        clean["max_cost"],
    ]
    if clean.get("metadata_cache_ttl") is not None:
        command += ["--cache-ttl", clean["metadata_cache_ttl"]]
    if settings and settings.get("cache_dir"):
        command += ["--cache-dir", str(settings["cache_dir"])]
    if settings and settings.get("probe_bin"):
        command += ["--probe-bin", str(settings["probe_bin"])]
    for part in path_context(clean.get("incoming_root"), source_path):
        command += ["--path-context", str(part)]
    metadata = overrides.get("metadata") or (settings or {}).get("metadata_path")
    if metadata:
        command += ["--metadata", str(metadata)]
    if overrides.get("show"):
        command += ["--show", str(overrides["show"])]
    if overrides.get("season") not in (None, ""):
        command += ["--season", str(overrides["season"])]
    if overrides.get("year") not in (None, ""):
        command += ["--year", str(overrides["year"])]
    for path in exclusions or []:
        command += ["--exclude-file", str(path)]
    for argument in extra_arguments or []:
        command.append(str(argument))
    return command


def _size_or_none(path):
    try:
        return Path(path).stat().st_size
    except OSError:
        return None


def _target_replaced(action):
    """Return a message when the renamed file no longer looks like the one that was applied."""

    expected = action.get("size")
    if expected is None:
        return None
    actual = _size_or_none(action.get("target_path") or "")
    if actual is None:
        return None
    if int(actual) != int(expected):
        return f"renamed file changed size since apply ({expected} -> {actual} bytes); review before undoing"
    return None


def write_heartbeat(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    document = dict(payload)
    document.setdefault("updated_at", time.time())
    fd, tmp_name = tempfile.mkstemp(prefix=".heartbeat-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(document, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
    return path


def read_heartbeat(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def healthcheck(path, settings, now=None):
    """Return ``(ok, message)`` for the worker heartbeat."""

    heartbeat_path = Path(path)
    payload = read_heartbeat(heartbeat_path)
    tolerance = heartbeat_tolerance(settings)
    current = time.time() if now is None else now
    if payload is None:
        return False, f"no readable heartbeat at {heartbeat_path}"
    try:
        updated = float(payload.get("updated_at"))
    except (TypeError, ValueError):
        return False, "heartbeat has no timestamp"
    age = current - updated
    if age > tolerance:
        return False, f"heartbeat is {age:.0f}s old (tolerance {tolerance}s)"
    return True, f"heartbeat {age:.0f}s old (tolerance {tolerance}s)"


class StateLock:
    """Single nonblocking lock on the state directory."""

    def __init__(self, path):
        self.path = Path(path)
        self._handle = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        self._handle = handle
        return True

    def release(self):
        if self._handle is None:
            return
        try:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._handle.close()
            self._handle = None

    def __enter__(self):
        if not self.acquire():
            raise RuntimeError(f"state directory is locked: {self.path}")
        return self

    def __exit__(self, *_exc):
        self.release()


def recover(database, reconciler=None):
    """Reconcile interrupted actions, then return interrupted jobs to queues."""

    reconciler = reconciler or apply_module.reconcile_paths
    notes = []
    for action in database.interrupted_actions():
        evidence = reconciler(action["source_path"], action["target_path"])
        operation = action.get("operation") or "apply"
        if evidence == apply_module.PUBLISHED:
            status = "published"
        elif evidence == apply_module.CLEANUP_FAILED:
            status = "cleanup_failed"
        elif evidence == apply_module.NOT_PUBLISHED:
            status = "interrupted"
        else:
            status = "failed"
        message = f"recovered from {action.get('status')} with evidence {evidence}"
        database.finish_action(action["id"], status, message=message)
        if action.get("file_id"):
            if operation == "apply" and status == "published":
                database.update_file(action["file_id"], status="moved", target_path=action["target_path"])
            elif operation == "undo" and status == "published":
                database.update_file(action["file_id"], status="undone")
        notes.append((action["id"], operation, status, evidence))

    for job in database.jobs_with_status(["probing"]):
        if database.transition(job["id"], "probing", "new"):
            notes.append((job["id"], "job", "new", "interrupted probing"))

    for job in database.jobs_with_status(["applying"]):
        unresolved = [
            action
            for action in database.list_actions(job["id"])
            if action.get("status") in ("cleanup_failed", "ambiguous")
        ]
        if unresolved:
            notes.append((job["id"], "job", "applying", "cleanup_failed evidence needs review"))
            continue
        if database.transition(job["id"], "applying", "approved"):
            notes.append((job["id"], "job", "approved", "interrupted applying"))

    for job in database.jobs_with_status(["undoing"]):
        if database.transition(job["id"], "undoing", "undo_requested"):
            notes.append((job["id"], "job", "undo_requested", "interrupted undoing"))

    return notes


class Worker:
    def __init__(self, cfg, database=None, matcher_command=None, sleep=None, extra_matcher_args=None):
        self.cfg = cfg
        self.db = database or db_module.Database(cfg.db_path)
        self.db.connect()
        self.scan_tracker = scanner.StabilityTracker()
        self.matcher_command = list(matcher_command or [sys.executable, "-m", MATCHER_MODULE])
        self.extra_matcher_args = list(extra_matcher_args or [])
        self.sleep = sleep or time.sleep
        self._recovered = False
        self._bootstrap_settings()

    def _bootstrap_settings(self):
        stored = self.db.stored_settings()
        if not stored and self.cfg.output_mode != config_module.DEFAULT_SETTINGS["output_mode"]:
            self.db.save_settings({"output_mode": self.cfg.output_mode})

    def settings(self):
        return sanitize_settings(self.db.get_settings())

    def heartbeat(self, status="idle"):
        return write_heartbeat(
            self.cfg.heartbeat_path,
            {"pid": os.getpid(), "status": status, "started_at": getattr(self, "_started_at", time.time())},
        )

    def run_once(self):
        if not self._recovered:
            notes = recover(self.db)
            if notes:
                logger.info("recovered %d interrupted item(s)", len(notes))
            self._recovered = True
        settings = self.settings()
        self.heartbeat("scanning")
        self.scan(settings)
        self.heartbeat("applying")
        self.apply_approved(settings)
        self.undo_requested(settings)
        self.heartbeat("idle")

    # -- scanning ---------------------------------------------------------

    def scan(self, settings):
        incoming = Path(settings["incoming_root"])
        if not incoming.is_dir():
            logger.warning("incoming root %s is not available", incoming)
            return
        clean = dict(settings)
        now = time.time()
        settle = int(settings["settle_seconds"])
        stable_scans = int(settings["stable_scans"])
        for candidate in scanner.title_roots(incoming):
            snapshot = scanner.scan(candidate)
            if not snapshot.has_titles:
                self.scan_tracker.forget(candidate)
                continue
            job = self.db.get_job_by_source(str(candidate))
            if job is None:
                job = self.db.create_job(str(candidate), snapshot.fingerprint)
            status = job["status"]
            if status in BUSY_STATUSES:
                continue
            if status == "ready":
                self.db.set_fingerprint(job["id"], snapshot.fingerprint)
                continue
            if status == "ignored":
                continue
            if status in TERMINAL_STATUSES:
                if job["remaining_fingerprint"] == snapshot.fingerprint:
                    continue
                if job["fingerprint"] == snapshot.fingerprint and job["remaining_fingerprint"] is None:
                    continue
                self.db.requeue_job(job["id"])
                job = self.db.get_job(job["id"])
            if job["status"] != "new":
                continue
            if not self.scan_tracker.observe(candidate, snapshot, settle, stable_scans, now):
                continue
            self.db.set_fingerprint(job["id"], snapshot.fingerprint)
            self.match(clean, job)

    # -- matching ---------------------------------------------------------

    def match(self, settings, job):
        if not self.db.transition(job["id"], "new", "probing"):
            return False
        job = self.db.get_job(job["id"])
        exclusions = self.db.get_exclusions(job["id"])
        plan_path = self.cfg.state_dir / "plans" / f"job-{job['id']}-run-{job['run']}.json"
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        snapshot = dict(settings)
        snapshot["cache_dir"] = str(self.cfg.cache_dir)
        snapshot["probe_bin"] = settings.get("probe_bin") or ""
        overrides = db_module.loads(job.get("overrides_json"), {}) or {}
        command = build_matcher_command(
            snapshot,
            job["source_path"],
            plan_path,
            base_command=self.matcher_command,
            extra_arguments=self.extra_matcher_args,
            exclusions=exclusions,
            overrides=overrides,
        )
        timeout = int(settings["matcher_timeout"]) + 60
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            self.db.fail_probe(job["id"], job["run"], f"matcher exceeded {timeout}s")
            self.scan_tracker.forget(job["source_path"])
            return False
        except OSError as exc:
            self.db.fail_probe(job["id"], job["run"], f"cannot start matcher: {exc}")
            return False

        if completed.returncode != 0:
            error = (completed.stderr or "").strip()[-2000:] or f"matcher exited {completed.returncode}"
            self.db.fail_probe(job["id"], job["run"], error)
            self.scan_tracker.forget(job["source_path"])
            return False

        try:
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self.db.fail_probe(job["id"], job["run"], f"unreadable plan: {exc}")
            return False

        saved_snapshot = dict(settings)
        saved_snapshot.pop("cache_dir", None)
        saved_snapshot.pop("probe_bin", None)
        stored = self.db.save_matcher_result(
            job["id"],
            job["run"],
            plan,
            saved_snapshot,
            plan.get("show"),
            plan.get("year"),
            plan.get("season"),
            plan.get("confidence"),
        )
        if not stored:
            logger.info("job %s run %s is stale; discarding plan", job["id"], job["run"])
            return False
        self.db.replace_files(job["id"], self.file_rows(job, plan))
        self.scan_tracker.forget(job["source_path"])
        logger.info(
            "job %s ready: %s of %s titles matched (confidence %s)",
            job["id"],
            plan.get("matched"),
            plan.get("total_titles"),
            plan.get("confidence"),
        )
        return True

    def file_rows(self, job, plan):
        rows = []
        for entry in plan.get("entries") or []:
            rows.append(
                {
                    "source_path": entry.get("source"),
                    "filename": entry.get("filename") or Path(entry.get("source") or "").name,
                    "disc": entry.get("disc"),
                    "title_index": entry.get("title_index"),
                    "duration": entry.get("duration"),
                    "season": plan.get("season") if entry.get("status") == "matched" else None,
                    "episode": entry.get("episode"),
                    "episode_title": entry.get("episode_title"),
                    "target_path": entry.get("target"),
                    "status": PLAN_TO_FILE_STATUS.get(entry.get("status"), "unmatched"),
                    "message": entry.get("message") or "",
                }
            )
        return rows

    # -- apply ------------------------------------------------------------

    def apply_approved(self, settings):
        for job in self.db.jobs_with_status(["approved"]):
            self.apply_job(job)

    def apply_job(self, job):
        snapshot = sanitize_settings(db_module.job_snapshot(job) or self.db.get_settings())
        if not self.db.transition(job["id"], "approved", "applying"):
            return False
        job = self.db.get_job(job["id"])
        files = self.db.get_files(job["id"])
        source_root = job["source_path"]
        target_root = snapshot["library_root"] if snapshot["output_mode"] == "library" else None
        moved = 0
        problems = 0
        for record in files:
            if record["status"] in ("moved", "copied", "skipped", "excluded"):
                if record["status"] in ("moved", "copied"):
                    moved += 1
                continue
            if record["status"] != "pending" or not record["target_path"]:
                problems += 1
                continue
            action_id = None
            try:
                same_device = apply_module.same_device(record["source_path"], Path(record["target_path"]).parent)
                action_id = self.db.journal_action(
                    job["id"],
                    "apply",
                    record["source_path"],
                    record["target_path"],
                    file_id=record["id"],
                    status="moving" if same_device else "copying",
                    run=job["run"],
                    filename=record["filename"],
                    size=_size_or_none(record["source_path"]),
                )
                self.db.update_file(
                    record["id"], status="moving" if same_device else "copying", message="in progress"
                )
                result = apply_module.move_file(
                    record["source_path"],
                    record["target_path"],
                    source_root=source_root,
                    target_root=target_root,
                    on_conflict=snapshot["on_conflict"],
                )
            except Exception as exc:  # noqa: BLE001 - one bad file must not stop the rest
                logger.exception("file %s failed", record["id"])
                if action_id is not None:
                    self.db.finish_action(action_id, "failed", message=str(exc))
                self.db.update_file(record["id"], status="failed", message=str(exc))
                problems += 1
                continue

            if result.status == apply_module.PUBLISHED:
                file_status = "moved" if result.method == "link" else "copied"
                self.db.update_file(record["id"], status=file_status, target_path=result.target, message="")
                self.db.finish_action(action_id, "published", target_path=result.target)
                moved += 1
            elif result.status == apply_module.SKIPPED:
                self.db.update_file(record["id"], status="skipped", message=result.message)
                self.db.finish_action(action_id, "skipped", message=result.message)
                problems += 1
            elif result.status == apply_module.CLEANUP_FAILED:
                self.db.update_file(record["id"], status="cleanup_failed", message=result.message)
                self.db.finish_action(
                    action_id, "cleanup_failed", message=result.message, target_path=result.target
                )
                problems += 1
            else:
                self.db.update_file(record["id"], status="failed", message=result.message)
                self.db.finish_action(action_id, "failed", message=result.message)
                problems += 1

        for record in self.db.get_files(job["id"]):
            if record["status"] in ("moved", "copied"):
                continue
            self.db.add_exclusion(job["id"], record["source_path"])

        remaining = scanner.fingerprint(job["source_path"])
        if moved and not problems:
            status = "done"
        elif moved:
            status = "partial"
        else:
            status = "failed"
        self.db.transition(job["id"], "applying", status, remaining_fingerprint=remaining, applied_at=db_module.utcnow())
        self.scan_tracker.forget(job["source_path"])
        logger.info("job %s %s: %s moved, %s problem(s)", job["id"], status, moved, problems)
        return True

    # -- undo -------------------------------------------------------------

    def undo_requested(self, settings):
        for job in self.db.jobs_with_status(["undo_requested"]):
            self.undo_job(job)

    def undo_job(self, job):
        if not self.db.transition(job["id"], "undo_requested", "undoing"):
            return False
        job = self.db.get_job(job["id"])
        actions = self.db.current_run_apply_actions(job["id"], job["run"])
        undone = 0
        problems = 0
        for action in reversed(actions):
            children = self.db.undo_children(action["id"])
            if any(child["status"] in ("published", "cleanup_failed", "ambiguous") for child in children):
                continue
            undo_id = None
            try:
                undo_id = self.db.journal_action(
                    job["id"],
                    "undo",
                    action["target_path"],
                    action["source_path"],
                    file_id=action["file_id"],
                    parent_action_id=action["id"],
                    status="moving",
                    run=job["run"],
                    filename=action.get("filename"),
                    size=action.get("size"),
                )
                if action["file_id"]:
                    self.db.update_file(action["file_id"], status="moving", message="undo in progress")
                replaced = _target_replaced(action)
                if replaced:
                    self.db.finish_action(undo_id, "ambiguous", message=replaced)
                    if action["file_id"]:
                        self.db.update_file(action["file_id"], status="cleanup_failed", message=replaced)
                    problems += 1
                    continue
                result = apply_module.undo_move(
                    action["source_path"], action["target_path"], target_root=job["source_path"]
                )
            except Exception as exc:  # noqa: BLE001 - isolate per-file failures
                logger.exception("undo for action %s failed", action["id"])
                if undo_id is not None:
                    self.db.finish_action(undo_id, "failed", message=str(exc))
                if action["file_id"]:
                    self.db.update_file(action["file_id"], status="failed", message=str(exc))
                problems += 1
                continue

            if result.status in (apply_module.PUBLISHED, apply_module.ALREADY_RESTORED):
                self.db.finish_action(
                    undo_id,
                    "published",
                    message=result.message or "restored",
                    target_path=action["source_path"],
                )
                if action["file_id"]:
                    self.db.update_file(action["file_id"], status="undone", message=result.message)
                undone += 1
            elif result.status == apply_module.AMBIGUOUS:
                self.db.finish_action(undo_id, "ambiguous", message=result.message)
                if action["file_id"]:
                    self.db.update_file(action["file_id"], status="cleanup_failed", message=result.message)
                problems += 1
            else:
                self.db.finish_action(undo_id, "failed", message=result.message)
                if action["file_id"]:
                    self.db.update_file(action["file_id"], status="failed", message=result.message)
                problems += 1

        status = "undone" if undone and not problems else ("partial" if undone else "failed")
        if not actions:
            status = "undone"
        self.db.transition(
            job["id"],
            "undoing",
            status,
            remaining_fingerprint=scanner.fingerprint(job["source_path"]),
        )
        logger.info("job %s undo %s: %s restored, %s problem(s)", job["id"], status, undone, problems)
        return True

    # -- loop -------------------------------------------------------------

    def loop(self, once=False):
        self._started_at = time.time()
        with StateLock(self.cfg.lock_path):
            logger.info("worker started with pid %s", os.getpid())
            self.heartbeat("starting")
            while True:
                try:
                    self.run_once()
                except Exception:  # noqa: BLE001 - keep the loop alive
                    logger.exception("worker pass failed")
                if once:
                    return
                self.sleep(int(self.settings()["scan_interval"]))


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(prog="tv-renamer-worker", description="TV Renamer worker")
    parser.add_argument("--once", action="store_true", help="run a single pass and exit")
    parser.add_argument("--healthcheck", action="store_true", help="check the heartbeat and exit")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )

    cfg = config_module.build_config()
    database = db_module.Database(cfg.db_path)
    settings = sanitize_settings(database.get_settings())

    if args.healthcheck:
        ok, message = healthcheck(cfg.heartbeat_path, settings)
        print(message)
        return 0 if ok else 1

    config_module.apply_umask(cfg.umask)
    worker = Worker(cfg, database=database)
    try:
        worker.loop(once=args.once)
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
