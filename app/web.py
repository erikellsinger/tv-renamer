"""Flask review UI for TV Renamer.

Authentication fails closed: if Basic credentials are not configured and the
explicit unauthenticated opt-in is off, every route except ``/healthz`` returns
503. CSRF tokens are required for every state-changing request, including in
unauthenticated mode.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path

from flask import (
    Flask,
    Response,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from . import config as config_module
from . import db as db_module
from . import naming

MAX_BODY_BYTES = 64 * 1024

DIGITS_ONLY = re.compile(r"^[0-9]{1,4}$")

CSP = (
    "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; "
    "base-uri 'none'; frame-ancestors 'none'"
)

AUTH_REALM = 'Basic realm="TV Renamer", charset="UTF-8"'

SNAPSHOT_KEYS = (
    "output_mode",
    "incoming_root",
    "library_root",
    "show_folder_template",
    "season_folder_template",
    "filename_template",
    "on_conflict",
    "create_season_folders",
)

EDITABLE_STATUSES = ("ready",)

BUSY_JOB_STATUSES = ("probing", "applying", "undoing")

IGNORABLE_STATUSES = ("new", "probing", "ready", "approved", "failed", "partial", "done")


def create_app(cfg=None, database=None):
    cfg = cfg or config_module.build_config()
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=cfg.secret_key,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=cfg.secure_cookies,
        SESSION_COOKIE_NAME="tv-renamer-session",
        MAX_CONTENT_LENGTH=MAX_BODY_BYTES,
        PREFERRED_URL_SCHEME="https" if cfg.secure_cookies else "http",
    )
    app.config["RENAMER_CONFIG"] = cfg

    if cfg.proxy_fix:
        from werkzeug.middleware.proxy_fix import ProxyFix

        app.wsgi_app = ProxyFix(
            app.wsgi_app,
            x_for=cfg.proxy_fix,
            x_proto=cfg.proxy_fix,
            x_host=cfg.proxy_fix,
            x_port=cfg.proxy_fix,
        )

    database = database or db_module.Database(cfg.db_path)
    database.connect()
    app.config["RENAMER_DB"] = database

    @app.before_request
    def enforce_authentication():
        if request.endpoint == "health":
            return None
        if not cfg.auth_required:
            return None
        if not cfg.auth_configured:
            return (
                render_template("error.html", message="TV Renamer is not configured with credentials."),
                503,
            )
        auth = request.authorization
        if auth is None or (auth.type or "").lower() != "basic":
            return _unauthorized()
        if not (
            hmac.compare_digest(auth.username or "", cfg.user)
            and hmac.compare_digest(auth.password or "", cfg.password)
        ):
            return _unauthorized()
        return None

    @app.before_request
    def issue_csrf_token():
        if request.endpoint == "health":
            return None
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)
        return None

    @app.before_request
    def enforce_csrf():
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            expected = session.get("csrf_token")
            supplied = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token", "")
            if not expected or not supplied or not hmac.compare_digest(expected, supplied):
                abort(400, "invalid CSRF token")
        return None

    @app.after_request
    def security_headers(response):
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Vary"] = "Cookie"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = CSP
        if request.is_secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    @app.context_processor
    def template_globals():
        return {
            "csrf_token": session.get("csrf_token", ""),
            "brand": "TV Renamer",
            "auth_mode": "open" if not cfg.auth_required else "basic",
        }

    def store():
        return app.config["RENAMER_DB"]

    def load_job(job_id):
        job = store().get_job(job_id)
        if job is None:
            abort(404)
        return job

    @app.get("/")
    def index():
        jobs = store().list_jobs(limit=10)
        counts = store().status_counts()
        heartbeat = _heartbeat_summary(cfg, store().get_settings())
        return render_template(
            "index.html",
            jobs=jobs,
            counts=counts,
            heartbeat=heartbeat,
            settings=store().get_settings(),
        )

    @app.get("/jobs")
    def jobs():
        return render_template("jobs.html", jobs=store().list_jobs(limit=200))

    @app.get("/jobs/<int:job_id>")
    def job_detail(job_id):
        job = load_job(job_id)
        plan = db_module.job_plan(job)
        snapshot = db_module.job_snapshot(job)
        current = store().get_settings()
        mismatched = [
            key for key in SNAPSHOT_KEYS if key in snapshot and str(snapshot[key]) != str(current.get(key))
        ]
        files = store().get_files(job_id)
        actions = store().list_actions(job_id)
        entries = {entry.get("source"): entry for entry in plan.get("entries") or []}
        coverage = {
            "matched": plan.get("matched", 0),
            "expected": len(plan.get("episodes") or []),
            "titles": plan.get("total_titles", len(files)),
        }
        return render_template(
            "job.html",
            job=job,
            plan=plan,
            snapshot=snapshot,
            mismatched=mismatched,
            files=files,
            actions=actions,
            entries=entries,
            coverage=coverage,
            busy=job["status"] in BUSY_JOB_STATUSES,
            editable=job["status"] in EDITABLE_STATUSES,
        )

    @app.get("/history")
    def history():
        return render_template("history.html", actions=store().list_actions(limit=200))

    @app.get("/healthz")
    def health():
        heartbeat = _heartbeat_summary(cfg, store().get_settings())
        payload = {"status": "ok", "worker": heartbeat["status"], "heartbeat_age": heartbeat["age"]}
        return Response(
            _json(payload),
            status=200 if heartbeat["ok"] else 503,
            mimetype="application/json",
        )

    @app.get("/settings")
    def settings_view():
        return render_template(
            "settings.html",
            settings=store().get_settings(),
            errors=[],
        )

    @app.post("/settings")
    def settings_save():
        submitted = {key: (request.form.get(key) or "").strip() for key in config_module.DEFAULT_SETTINGS}
        submitted["create_season_folders"] = _normalise_checkbox(
            request.form.get("create_season_folders")
        )
        errors = validate_settings(submitted)
        if errors:
            return (
                render_template("settings.html", settings=submitted, errors=errors),
                400,
            )
        store().save_settings(submitted)
        flash("Settings saved. Rematch ready jobs so their snapshots use the new values.")
        return redirect(url_for("settings_view"))

    @app.post("/jobs/<int:job_id>/approve")
    def job_approve(job_id):
        job = load_job(job_id)
        if store().transition(job_id, "ready", "approved"):
            flash("Job approved; the worker will apply the plan.")
        else:
            flash(f"Job is {job['status']} and cannot be approved.")
        return redirect(url_for("job_detail", job_id=job_id))

    @app.post("/jobs/<int:job_id>/ignore")
    def job_ignore(job_id):
        job = load_job(job_id)
        if store().transition(job_id, IGNORABLE_STATUSES, "ignored"):
            flash("Job ignored; it will not be requeued automatically.")
        else:
            flash(f"Job is {job['status']} and cannot be ignored right now.")
        return redirect(url_for("job_detail", job_id=job_id))

    @app.post("/jobs/<int:job_id>/rescan")
    def job_rescan(job_id):
        job = load_job(job_id)
        if job["status"] in BUSY_JOB_STATUSES:
            flash(f"Job is {job['status']}; wait for it to finish before rescanning.")
            return redirect(url_for("job_detail", job_id=job_id))
        store().requeue_job(job_id, clear_exclusions=True)
        flash("Job queued for a new scan.")
        return redirect(url_for("job_detail", job_id=job_id))

    @app.post("/jobs/<int:job_id>/rematch")
    def job_rematch(job_id):
        job = load_job(job_id)
        if job["status"] in BUSY_JOB_STATUSES:
            flash(f"Job is {job['status']}; wait for it to finish before rematching.")
            return redirect(url_for("job_detail", job_id=job_id))
        store().requeue_job(job_id, clear_exclusions=True)
        flash("Job queued for a fresh match with current settings.")
        return redirect(url_for("job_detail", job_id=job_id))

    @app.post("/jobs/<int:job_id>/undo")
    def job_undo(job_id):
        job = load_job(job_id)
        if store().transition(job_id, ("done", "partial"), "undo_requested"):
            flash("Undo requested; the worker will restore the original paths.")
        else:
            flash(f"Job is {job['status']} and cannot be undone.")
        return redirect(url_for("job_detail", job_id=job_id))

    @app.post("/files/<int:file_id>/episode")
    def file_episode(file_id):
        record = store().get_file(file_id)
        if record is None:
            abort(404)
        job = load_job(record["job_id"])
        if job["status"] not in EDITABLE_STATUSES:
            flash("Episode edits are only allowed while the job is ready.")
            return redirect(url_for("job_detail", job_id=job["id"]))
        season_raw = (request.form.get("season") or "").strip()
        episode_raw = (request.form.get("episode") or "").strip()
        if not DIGITS_ONLY.match(season_raw) or not DIGITS_ONLY.match(episode_raw):
            flash("Season and episode must be whole numbers between 0 and 9999.")
            return redirect(url_for("job_detail", job_id=job["id"]))
        season = int(season_raw)
        episode = int(episode_raw)

        plan = db_module.job_plan(job)
        snapshot = db_module.job_snapshot(job) or store().get_settings()
        submitted_title = request.form.get("episode_title")
        title = (record["episode_title"] or "") if submitted_title is None else submitted_title
        try:
            target = str(
                naming.build_target(
                    snapshot,
                    {
                        "source": record["source_path"],
                        "show": plan.get("show") or job["show"],
                        "year": plan.get("year") or job["year"],
                        "season": season,
                        "episode": episode,
                        "episode_title": title,
                        "ext": Path(record["source_path"]).suffix,
                    },
                )
            )
        except naming.NamingError as exc:
            flash(f"Could not build a target from the job snapshot: {exc}")
            return redirect(url_for("job_detail", job_id=job["id"]))

        if store().set_file_episode(file_id, season, episode, title, target):
            if record["status"] == "unmatched":
                store().update_file(file_id, status="pending")
            flash("Episode updated.")
            duplicate = any(
                other.get("id") != file_id and other.get("target_path") == target
                for other in store().get_files(job["id"])
            )
            if duplicate:
                flash("Another file in this job now has the same target path; applying will skip the loser.")
        else:
            flash("Episode edit rejected; the job is no longer ready.")
        return redirect(url_for("job_detail", job_id=job["id"]))

    @app.errorhandler(404)
    def not_found(_error):
        return render_template("error.html", message="Not found."), 404

    @app.errorhandler(413)
    def too_large(_error):
        return render_template("error.html", message="Request body is too large."), 413

    return app


def _unauthorized():
    return Response(
        "Authentication required.",
        status=401,
        headers={"WWW-Authenticate": AUTH_REALM, "Content-Type": "text/plain; charset=utf-8"},
    )


def _normalise_checkbox(value):
    """Map an HTML checkbox to 0/1, leaving unknown values for validation."""

    if value in ("1", "on", "true", "yes"):
        return "1"
    if value in (None, "", "0", "false", "off", "no"):
        return "0"
    return str(value)


def _json(payload):
    return json.dumps(payload, sort_keys=True)


def _heartbeat_summary(cfg, settings):
    from . import worker

    path = Path(cfg.heartbeat_path)
    payload = worker.read_heartbeat(path)
    ok, message = worker.healthcheck(path, settings)
    age = None
    if payload:
        try:
            age = round(max(0.0, time.time() - float(payload.get("updated_at"))), 1)
        except (TypeError, ValueError):
            age = None
    return {"ok": ok, "message": message, "status": "ok" if ok else "stale", "age": age}


def validate_settings(submitted):
    """Validate settings without creating or touching media directories."""

    errors = []
    for path_key in config_module.PATH_SETTINGS:
        value = submitted.get(path_key, "")
        if not value:
            errors.append(f"{path_key} must not be empty")
            continue
        if not os.path.isabs(value):
            errors.append(f"{path_key} must be an absolute path")
            continue
        if not os.path.isdir(value):
            errors.append(f"{path_key} does not exist or is not a directory")
    for template_key in config_module.TEMPLATE_SETTINGS:
        kind = "filename" if template_key == "filename_template" else "folder"
        try:
            naming.validate_template(submitted.get(template_key, ""), kind=kind)
        except naming.NamingError as exc:
            errors.append(f"{template_key}: {exc}")
    if submitted.get("output_mode") not in config_module.OUTPUT_MODES:
        errors.append("output_mode must be library or in_place")
    if submitted.get("on_conflict") not in config_module.CONFLICT_POLICIES:
        errors.append("on_conflict must be skip or suffix")
    if submitted.get("create_season_folders") not in ("0", "1"):
        errors.append("create_season_folders must be 0 or 1")
    for key, (low, high) in config_module.NUMERIC_BOUNDS.items():
        raw = submitted.get(key, "")
        if "_" in raw:
            # float("1_0") parses as 10; reject digit separators outright.
            errors.append(f"{key} must be a number")
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            errors.append(f"{key} must be a number")
            continue
        if value != value or value in (float("inf"), float("-inf")):
            errors.append(f"{key} must be a finite number")
            continue
        if value < low or value > high:
            errors.append(f"{key} must be between {low:g} and {high:g}")
        if key in config_module.INTEGER_SETTINGS and float(value) != int(value):
            errors.append(f"{key} must be an integer")
    return errors
