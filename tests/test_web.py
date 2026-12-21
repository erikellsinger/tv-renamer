import base64
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

HAVE_FLASK = importlib.util.find_spec("flask") is not None

from app import config, db as db_module


def basic(user, password):
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


@unittest.skipUnless(HAVE_FLASK, "Flask is not installed")
class WebTestCase(unittest.TestCase):
    user = "review"
    password = "secret-value"
    allow_unauthenticated = False

    def setUp(self):
        from app import web

        self.web = web
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.incoming = self.root / "incoming"
        self.library = self.root / "library"
        self.state = self.root / "state"
        for path in (self.incoming, self.library, self.state):
            path.mkdir()
        self.cfg = config.Config(
            state_dir=self.state,
            db_path=self.state / "renamer.sqlite3",
            secret_key="test-secret",
            secure_cookies=False,
            allow_unauthenticated=self.allow_unauthenticated,
            user=self.user,
            password=self.password,
            proxy_fix=0,
        )
        self.db = db_module.Database(self.cfg.db_path)
        self.db.connect()
        self.db.save_settings(
            {
                "incoming_root": str(self.incoming),
                "library_root": str(self.library),
            }
        )
        self.app = web.create_app(self.cfg, database=self.db)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def auth(self):
        return basic(self.user, self.password)

    def csrf(self):
        with self.client.session_transaction() as session:
            token = session.get("csrf_token", "")
        if not token:
            self.get("/")
            with self.client.session_transaction() as session:
                token = session.get("csrf_token", "")
        return token

    def get(self, path, **kwargs):
        headers = dict(self.auth())
        headers.update(kwargs.pop("headers", {}))
        return self.client.get(path, headers=headers, **kwargs)

    def post(self, path, data=None, with_token=True, **kwargs):
        payload = dict(data or {})
        if with_token:
            payload.setdefault("csrf_token", self.csrf())
        headers = dict(self.auth())
        headers.update(kwargs.pop("headers", {}))
        return self.client.post(path, data=payload, headers=headers, **kwargs)

    def make_ready_job(self, season=1, episode=5):
        job = self.db.create_job(str(self.incoming / "Show" / "Disc1"), "fp")
        self.db.transition(job["id"], "new", "probing")
        snapshot = {
            "output_mode": "library",
            "library_root": str(self.library),
            "incoming_root": str(self.incoming),
            "show_folder_template": "{show} ({year})",
            "season_folder_template": "Season {season:02d}",
            "filename_template": "{show} S{season:02d}E{episode:02d} - {title}{ext}",
            "on_conflict": "skip",
            "create_season_folders": "1",
        }
        plan = {
            "show": "Show",
            "year": 2020,
            "season": season,
            "episodes": [{"number": episode, "title": "Pilot", "runtime": 46}],
            "entries": [
                {
                    "source": str(self.incoming / "Show" / "Disc1" / "Movie_t01.mkv"),
                    "status": "matched",
                    "episode": episode,
                    "episode_title": "Pilot",
                }
            ],
            "warnings": ["metadata declares season 0"],
            "matched": 1,
            "total_titles": 1,
            "confidence": 0.93,
            "confidence_level": "high",
            "metadata_source": "local",
        }
        self.assertTrue(self.db.save_matcher_result(job["id"], 1, plan, snapshot, "Show", 2020, season, 0.93))
        files = self.db.replace_files(
            job["id"],
            [
                {
                    "source_path": str(self.incoming / "Show" / "Disc1" / "Movie_t01.mkv"),
                    "filename": "Movie_t01.mkv",
                    "season": season,
                    "episode": episode,
                    "episode_title": "Pilot",
                    "target_path": str(
                        self.library / "Show (2020)" / f"Season {season:02d}" / f"Show S{season:02d}E{episode:02d} - Pilot.mkv"
                    ),
                    "status": "pending",
                }
            ],
        )
        return self.db.get_job(job["id"]), files[0]


class AuthenticationTests(WebTestCase):
    def test_missing_credentials_fail_closed(self):
        cfg = config.Config(
            state_dir=self.state,
            db_path=self.db.path,
            secret_key="test",
            secure_cookies=False,
            proxy_fix=0,
        )
        app = self.web.create_app(cfg, database=self.db)
        client = app.test_client()
        response = client.get("/")
        self.assertEqual(response.status_code, 503)

    def test_healthz_is_the_only_unauthenticated_route(self):
        response = self.client.get("/healthz")
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertEqual(response.status_code, 503)
        self.assertIn(response.status_code, (200, 503))
        self.assertNotIn("WWW-Authenticate", response.headers)
        payload = json.loads(response.data)
        self.assertEqual(payload["status"], "ok")
        self.assertIn("worker", payload)

    def test_healthz_reports_a_live_worker(self):
        from app import worker

        worker.write_heartbeat(self.cfg.heartbeat_path, {"pid": 1234})
        response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)

    def test_missing_authorization_is_rejected(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 401)
        self.assertIn("Basic", response.headers["WWW-Authenticate"])

    def test_wrong_credentials_are_rejected(self):
        response = self.client.get("/", headers=basic(self.user, "wrong"))
        self.assertEqual(response.status_code, 401)

    def test_correct_credentials_are_accepted(self):
        response = self.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"TV Renamer", response.data)

    def test_all_pages_render(self):
        job, _file = self.make_ready_job()
        for path in ("/", "/jobs", f"/jobs/{job['id']}", "/history", "/settings"):
            response = self.get(path)
            self.assertEqual(response.status_code, 200, path)
            self.assertNotIn(b"arm-renamer", response.data)
        self.assertEqual(self.get("/jobs/9999").status_code, 404)


class CsrfTests(WebTestCase):
    def test_post_without_token_is_rejected(self):
        response = self.post("/settings", {"incoming_root": str(self.incoming), "library_root": str(self.library)}, with_token=False)
        self.assertEqual(response.status_code, 400)

    def test_post_with_wrong_token_is_rejected(self):
        response = self.post(
            "/settings",
            {"incoming_root": str(self.incoming), "library_root": str(self.library), "csrf_token": "nope"},
            with_token=False,
        )
        self.assertEqual(response.status_code, 400)

    def test_post_with_session_token_is_accepted(self):
        response = self.post(
            "/settings",
            {
                "incoming_root": str(self.incoming),
                "library_root": str(self.library),
                "output_mode": "library",
                "on_conflict": "skip",
                "show_folder_template": "{show} ({year})",
                "season_folder_template": "Season {season:02d}",
                "filename_template": "{show} S{season:02d}E{episode:02d} - {title}{ext}",
                "settle_seconds": "120",
                "stable_scans": "3",
                "scan_interval": "30",
                "probe_timeout": "60",
                "matcher_timeout": "1800",
                "metadata_cache_ttl": "86400",
                "max_cost": "6.0",
                "create_season_folders": "1",
            },
        )
        self.assertEqual(response.status_code, 302)


class OpenModeTests(WebTestCase):
    allow_unauthenticated = True

    def test_open_mode_skips_basic_auth(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)

    def test_open_mode_still_requires_csrf(self):
        response = self.client.post("/settings", data={"library_root": str(self.library)})
        self.assertEqual(response.status_code, 400)


class HeaderTests(WebTestCase):
    def test_security_headers_are_present(self):
        response = self.get("/")
        self.assertEqual(response.headers["Cache-Control"], "no-store, private")
        self.assertEqual(response.headers["Vary"], "Cookie")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        csp = response.headers["Content-Security-Policy"]
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("default-src 'none'", csp)
        self.assertNotIn("Strict-Transport-Security", response.headers)

    def test_hsts_only_on_secure_requests(self):
        response = self.get("/", headers={"X-Forwarded-Proto": "https"}, environ_overrides={"wsgi.url_scheme": "https"})
        self.assertIn("Strict-Transport-Security", response.headers)

    def test_oversized_body_is_rejected(self):
        response = self.post("/settings", {"library_root": "x" * (70 * 1024)})
        self.assertEqual(response.status_code, 413)


class JobActionTests(WebTestCase):
    def test_approve_ready_job(self):
        job, _file = self.make_ready_job()
        response = self.post(f"/jobs/{job['id']}/approve")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.db.get_job(job["id"])["status"], "approved")

    def test_approve_is_rejected_when_not_ready(self):
        job, _file = self.make_ready_job()
        self.db.transition(job["id"], "ready", "approved")
        self.post(f"/jobs/{job['id']}/approve")
        self.assertEqual(self.db.get_job(job["id"])["status"], "approved")

    def test_busy_jobs_cannot_be_reset(self):
        job, _file = self.make_ready_job()
        self.db.transition(job["id"], "ready", "approved")
        self.db.transition(job["id"], "approved", "applying")
        for action in ("rescan", "rematch"):
            response = self.post(f"/jobs/{job['id']}/{action}")
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.db.get_job(job["id"])["status"], "applying")
        page = self.get(f"/jobs/{job['id']}")
        self.assertNotIn(b"Approve plan", page.data)

    def test_busy_jobs_do_not_render_lifecycle_forms(self):
        job, _file = self.make_ready_job()
        self.db.transition(job["id"], "ready", "approved")
        self.db.transition(job["id"], "approved", "applying")
        page = self.get(f"/jobs/{job['id']}")
        self.assertIn(b"the worker is busy", page.data.lower())

    def test_ignore_and_rematch(self):
        job, _file = self.make_ready_job()
        self.post(f"/jobs/{job['id']}/ignore")
        self.assertEqual(self.db.get_job(job["id"])["status"], "ignored")
        self.post(f"/jobs/{job['id']}/rematch")
        refreshed = self.db.get_job(job["id"])
        self.assertEqual(refreshed["status"], "new")
        self.assertEqual(refreshed["run"], 2)

    def test_undo_only_from_done_or_partial(self):
        job, _file = self.make_ready_job()
        self.post(f"/jobs/{job['id']}/undo")
        self.assertEqual(self.db.get_job(job["id"])["status"], "ready")
        self.db.transition(job["id"], "ready", "approved")
        self.db.transition(job["id"], "approved", "applying")
        self.db.transition(job["id"], "applying", "done")
        self.post(f"/jobs/{job['id']}/undo")
        self.assertEqual(self.db.get_job(job["id"])["status"], "undo_requested")


class FileEditTests(WebTestCase):
    def test_episode_edit_while_ready(self):
        job, file = self.make_ready_job()
        response = self.post(f"/files/{file['id']}/episode", {"season": "1", "episode": "7", "episode_title": "Seventh"})
        self.assertEqual(response.status_code, 302)
        updated = self.db.get_file(file["id"])
        self.assertEqual(updated["episode"], 7)
        self.assertEqual(updated["episode_title"], "Seventh")
        self.assertTrue(updated["target_path"].endswith("Show S01E07 - Seventh.mkv"))

    def test_episode_edit_warns_about_duplicate_targets(self):
        job, file = self.make_ready_job()
        second_target = str(self.library / "Show (2020)" / "Season 01" / "Show S01E06 - Sixth.mkv")
        rows = [
            {
                "source_path": file["source_path"],
                "filename": file["filename"],
                "season": 1,
                "episode": 5,
                "episode_title": "Pilot",
                "target_path": file["target_path"],
                "status": "pending",
            },
            {
                "source_path": str(self.incoming / "Show" / "Disc1" / "Movie_t02.mkv"),
                "filename": "Movie_t02.mkv",
                "season": 1,
                "episode": 6,
                "episode_title": "Sixth",
                "target_path": second_target,
                "status": "pending",
            },
        ]
        self.db.replace_files(job["id"], rows)
        files = self.db.get_files(job["id"])
        first = next(record for record in files if record["filename"] == "Movie_t01.mkv")
        response = self.post(
            f"/files/{first['id']}/episode",
            {"season": "1", "episode": "6", "episode_title": "Sixth"},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"same target path", response.data)

    def test_episode_edit_assigns_an_unmatched_file(self):
        job, _file = self.make_ready_job()
        self.db.replace_files(
            job["id"],
            [
                {
                    "source_path": str(self.incoming / "Show" / "Disc1" / "Movie_t03.mkv"),
                    "filename": "Movie_t03.mkv",
                    "season": 1,
                    "episode": None,
                    "episode_title": None,
                    "target_path": None,
                    "status": "unmatched",
                }
            ],
        )
        record = self.db.get_files(job["id"])[0]
        page = self.get(f"/jobs/{job['id']}")
        self.assertIn(b"Update episode", page.data)
        response = self.post(
            f"/files/{record['id']}/episode", {"season": "1", "episode": "4", "episode_title": "Fourth"}
        )
        self.assertEqual(response.status_code, 302)
        updated = self.db.get_file(record["id"])
        self.assertEqual(updated["status"], "pending")
        self.assertEqual(updated["episode"], 4)
        self.assertTrue(updated["target_path"].endswith("Show S01E04 - Fourth.mkv"))

    def test_episode_edit_can_clear_the_title(self):
        job, file = self.make_ready_job()
        response = self.post(f"/files/{file['id']}/episode", {"season": "1", "episode": "5", "episode_title": ""})
        self.assertEqual(response.status_code, 302)
        updated = self.db.get_file(file["id"])
        self.assertEqual(updated["episode_title"], "")
        self.assertTrue(updated["target_path"].endswith("Show S01E05.mkv"))

    def test_episode_edit_is_rejected_after_approval(self):
        job, file = self.make_ready_job()
        self.db.transition(job["id"], "ready", "approved")
        response = self.post(f"/files/{file['id']}/episode", {"season": "1", "episode": "9"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.db.get_file(file["id"])["episode"], 5)

    def test_episode_edit_shows_no_form_when_not_ready(self):
        job, file = self.make_ready_job()
        ready_page = self.get(f"/jobs/{job['id']}")
        self.assertIn(b"Update episode", ready_page.data)
        self.db.transition(job["id"], "ready", "approved")
        approved_page = self.get(f"/jobs/{job['id']}")
        self.assertNotIn(b"Update episode", approved_page.data)

    def test_invalid_episode_values_are_rejected(self):
        job, file = self.make_ready_job()
        self.post(f"/files/{file['id']}/episode", {"season": "-1", "episode": "2"})
        self.assertEqual(self.db.get_file(file["id"])["episode"], 5)
        self.post(f"/files/{file['id']}/episode", {"season": "abc", "episode": "2"})
        self.assertEqual(self.db.get_file(file["id"])["episode"], 5)

    def test_episode_values_with_digit_separators_are_rejected(self):
        job, file = self.make_ready_job()
        response = self.post(f"/files/{file['id']}/episode", {"season": "1_0", "episode": "2"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.db.get_file(file["id"])["episode"], 5)

    def test_episode_values_beyond_four_digits_are_rejected(self):
        job, file = self.make_ready_job()
        for value in ("99999999999999999999", "9" * 5000):
            response = self.post(f"/files/{file['id']}/episode", {"season": value, "episode": "2"})
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.db.get_file(file["id"])["episode"], 5)

    def test_signed_and_non_ascii_digits_are_rejected(self):
        job, file = self.make_ready_job()
        for value in ("+7", "١٢", "７"):
            response = self.post(f"/files/{file['id']}/episode", {"season": value, "episode": "2"})
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.db.get_file(file["id"])["season"], 1)

    def test_leading_zeros_are_accepted(self):
        job, file = self.make_ready_job()
        response = self.post(f"/files/{file['id']}/episode", {"season": "0007", "episode": "08"})
        self.assertEqual(response.status_code, 302)
        updated = self.db.get_file(file["id"])
        self.assertEqual((updated["season"], updated["episode"]), (7, 8))

    def test_missing_file_is_404(self):
        self.assertEqual(self.post("/files/9999/episode", {"season": "1", "episode": "1"}).status_code, 404)


class SeasonZeroTests(WebTestCase):
    def test_season_zero_is_rendered(self):
        job, _file = self.make_ready_job(season=0, episode=5)
        page = self.get(f"/jobs/{job['id']}")
        self.assertIn(b"S00E05", page.data)
        self.assertIn(b"Season 00", page.data)

    def test_season_zero_survives_an_edit(self):
        job, file = self.make_ready_job(season=0, episode=5)
        self.post(f"/files/{file['id']}/episode", {"season": "0", "episode": "6"})
        updated = self.db.get_file(file["id"])
        self.assertEqual(updated["season"], 0)
        self.assertEqual(updated["episode"], 6)
        self.assertIn("Season 00", updated["target_path"])


class JobDetailTests(WebTestCase):
    def test_snapshot_warning_and_warnings_are_shown(self):
        job, _file = self.make_ready_job()
        self.db.save_settings({"library_root": str(self.root / "other")})
        page = self.get(f"/jobs/{job['id']}")
        self.assertIn(b"settings snapshot", page.data)
        self.assertIn(b"metadata declares season 0", page.data)

    def test_actions_show_operation_and_parent_links(self):
        job, file = self.make_ready_job()
        apply_id = self.db.journal_action(
            job["id"], "apply", file["source_path"], file["target_path"], file_id=file["id"], status="published"
        )
        self.db.journal_action(
            job["id"],
            "undo",
            file["target_path"],
            file["source_path"],
            file_id=file["id"],
            parent_action_id=apply_id,
            status="published",
        )
        page = self.get(f"/jobs/{job['id']}")
        self.assertIn(b"apply", page.data)
        self.assertIn(b"undo", page.data)
        self.assertIn(f'#action-{apply_id}'.encode(), page.data)
        history = self.get("/history")
        self.assertIn(b"Operation history", history.data)


class SettingsValidationTests(WebTestCase):
    def base_form(self):
        return {
            "incoming_root": str(self.incoming),
            "library_root": str(self.library),
            "output_mode": "library",
            "on_conflict": "skip",
            "show_folder_template": "{show} ({year})",
            "season_folder_template": "Season {season:02d}",
            "filename_template": "{show} S{season:02d}E{episode:02d} - {title}{ext}",
            "settle_seconds": "120",
            "stable_scans": "3",
            "scan_interval": "30",
            "probe_timeout": "60",
            "matcher_timeout": "1800",
            "metadata_cache_ttl": "86400",
            "max_cost": "6.0",
            "create_season_folders": "1",
        }

    def test_valid_settings_are_saved(self):
        form = self.base_form()
        form["output_mode"] = "in_place"
        response = self.post("/settings", form)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.db.get_settings()["output_mode"], "in_place")

    def test_relative_and_missing_paths_are_rejected(self):
        for key, value in (("incoming_root", "relative/path"), ("library_root", str(self.root / "missing"))):
            form = self.base_form()
            form[key] = value
            response = self.post("/settings", form)
            self.assertEqual(response.status_code, 400, key)
            self.assertIn(b"absolute path" if value.startswith("relative") else b"does not exist", response.data)

    def test_invalid_template_is_rejected(self):
        form = self.base_form()
        form["filename_template"] = "{show} {bogus}"
        response = self.post("/settings", form)
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"unsupported field", response.data)

    def test_out_of_range_numbers_are_rejected(self):
        for key, value in (("settle_seconds", "-1"), ("stable_scans", "1000"), ("probe_timeout", "abc"), ("max_cost", "5000")):
            form = self.base_form()
            form[key] = value
            response = self.post("/settings", form)
            self.assertEqual(response.status_code, 400, key)

    def test_invalid_enums_are_rejected(self):
        for key, value in (("output_mode", "overwrite"), ("on_conflict", "overwrite"), ("create_season_folders", "2")):
            form = self.base_form()
            form[key] = value
            response = self.post("/settings", form)
            self.assertEqual(response.status_code, 400, key)

    def test_rejected_settings_leave_storage_untouched(self):
        before = self.db.get_settings()
        form = self.base_form()
        form["library_root"] = "/does/not/exist"
        self.post("/settings", form)
        self.assertEqual(self.db.get_settings(), before)

    def test_unchecked_season_folders_checkbox_saves_zero(self):
        form = self.base_form()
        del form["create_season_folders"]
        response = self.post("/settings", form)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.db.get_settings()["create_season_folders"], "0")

    def test_empty_season_folders_field_saves_zero(self):
        form = self.base_form()
        form["create_season_folders"] = ""
        response = self.post("/settings", form)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.db.get_settings()["create_season_folders"], "0")

    def test_checked_season_folders_is_stored_as_one(self):
        form = self.base_form()
        form["create_season_folders"] = "1"
        self.post("/settings", form)
        self.assertEqual(self.db.get_settings()["create_season_folders"], "1")

    def test_digit_separator_numbers_are_rejected(self):
        form = self.base_form()
        form["max_cost"] = "1_0"
        response = self.post("/settings", form)
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"max_cost must be a number", response.data)


if __name__ == "__main__":
    unittest.main()
