import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app import config
from app.db import Database, job_plan, job_snapshot


class DatabaseTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "renamer.sqlite3"
        self.db = Database(self.db_path)
        self.db.connect()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def new_job(self, source="/incoming/tv/Show/Disc1"):
        return self.db.create_job(source)["id"]

    def make_ready(self, source=None, run=1, plan=None, snapshot=None):
        job_id = self.db.create_job(source or "/incoming/tv/Show/Disc1")["id"]
        self.db.transition(job_id, "new", "probing")
        plan = plan or {"entries": [], "show": "Show", "season": 1}
        snapshot = snapshot or {"output_mode": "library", "library_root": "/library/tv"}
        self.assertTrue(self.db.save_matcher_result(job_id, run, plan, snapshot, "Show", 2020, 1, 0.92))
        return job_id


class SettingsTests(DatabaseTestCase):
    def test_defaults_come_from_config(self):
        self.assertEqual(self.db.get_settings(), config.DEFAULT_SETTINGS)

    def test_saved_values_override_defaults(self):
        settings = self.db.save_settings({"output_mode": "in_place", "stable_scans": "5"})
        self.assertEqual(settings["output_mode"], "in_place")
        self.assertEqual(settings["stable_scans"], "5")
        self.assertEqual(settings["incoming_root"], "/incoming/tv")


class JobTests(DatabaseTestCase):
    def test_create_job_is_idempotent_per_source(self):
        first = self.db.create_job("/incoming/tv/A")
        second = self.db.create_job("/incoming/tv/A")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(self.db.list_jobs()), 1)

    def test_plan_keeps_the_settings_snapshot(self):
        snapshot = {"output_mode": "in_place", "settle_seconds": "1"}
        job_id = self.make_ready(snapshot=snapshot)
        job = self.db.get_job(job_id)
        self.assertEqual(job_snapshot(job), snapshot)
        self.assertEqual(job_plan(job)["show"], "Show")
        self.db.save_settings({"output_mode": "library"})
        self.assertEqual(job_snapshot(self.db.get_job(job_id)), snapshot)

    def test_requeue_increments_run_and_clears_stale_fields(self):
        job_id = self.make_ready()
        self.db.replace_files(
            job_id,
            [
                {
                    "source_path": "/incoming/tv/Show/Disc1/Movie_t01.mkv",
                    "status": "moved",
                    "target_path": "/library/tv/x.mkv",
                }
            ],
        )
        self.db.add_exclusion(job_id, "/incoming/tv/Show/Disc1/Movie_t00.mkv")
        self.db.set_remaining_fingerprint(job_id, "abc")
        self.db.update_job(job_id, applied_at="2026-01-01T00:00:00Z", error="boom")

        self.assertTrue(self.db.requeue_job(job_id))
        job = self.db.get_job(job_id)
        self.assertEqual(job["status"], "new")
        self.assertEqual(job["run"], 2)
        for field in (
            "plan_json",
            "snapshot_json",
            "remaining_fingerprint",
            "show",
            "year",
            "season",
            "confidence",
            "error",
            "applied_at",
        ):
            self.assertIsNone(job[field], field)
        self.assertEqual(self.db.get_files(job_id), [])
        self.assertEqual(self.db.get_exclusions(job_id), ["/incoming/tv/Show/Disc1/Movie_t00.mkv"])

    def test_manual_reset_clears_exclusions(self):
        job_id = self.make_ready()
        self.db.add_exclusion(job_id, "/incoming/tv/Show/Disc1/Movie_t00.mkv")
        self.assertTrue(self.db.requeue_job(job_id, clear_exclusions=True))
        self.assertEqual(self.db.get_exclusions(job_id), [])

    def test_conditional_transition_requires_expected_state(self):
        job_id = self.new_job()
        self.assertFalse(self.db.transition(job_id, "ready", "approved"))
        self.assertEqual(self.db.get_job(job_id)["status"], "new")
        self.assertTrue(self.db.transition(job_id, "new", "probing"))
        self.assertFalse(self.db.transition(job_id, "new", "ignored"))
        self.assertTrue(self.db.transition(job_id, "probing", "ignored"))

    def test_transition_accepts_several_expected_states(self):
        job_id = self.make_ready()
        self.db.transition(job_id, "ready", "approved")
        self.assertTrue(self.db.transition(job_id, ("approved", "partial"), "ignored"))
        self.assertEqual(self.db.get_job(job_id)["status"], "ignored")

    def test_stale_matcher_completion_is_rejected(self):
        job_id = self.new_job()
        self.db.transition(job_id, "new", "probing")
        self.db.requeue_job(job_id)
        self.db.transition(job_id, "new", "probing")
        self.assertFalse(self.db.save_matcher_result(job_id, 1, {"stale": True}, {}, "Old", 1999, 9, 0.1))
        job = self.db.get_job(job_id)
        self.assertIsNone(job["plan_json"])
        self.assertEqual(job["status"], "probing")
        self.assertTrue(self.db.save_matcher_result(job_id, 2, {"fresh": True}, {}, "New", 2020, 1, 0.8))

    def test_failed_probe_records_error_conditionally(self):
        job_id = self.new_job()
        self.db.transition(job_id, "new", "probing")
        self.assertTrue(self.db.fail_probe(job_id, 1, "ffprobe exploded"))
        job = self.db.get_job(job_id)
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error"], "ffprobe exploded")
        self.assertFalse(self.db.fail_probe(job_id, 1, "again"))


class FileTests(DatabaseTestCase):
    def test_replace_files_inserts_complete_rows(self):
        job_id = self.make_ready()
        files = self.db.replace_files(
            job_id,
            [
                {
                    "source_path": "/incoming/tv/Show/Disc1/Movie_t01.mkv",
                    "filename": "Movie_t01.mkv",
                    "disc": 1,
                    "title_index": 1,
                    "duration": 1234.5,
                    "season": 1,
                    "episode": 2,
                    "episode_title": "Pilot",
                    "target_path": "/library/tv/Show (2020)/Season 01/Show S01E02 - Pilot.mkv",
                    "status": "pending",
                }
            ],
        )
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["episode"], 2)
        self.assertEqual(files[0]["disc"], 1)
        self.assertEqual(self.db.get_file(files[0]["id"])["episode_title"], "Pilot")

    def test_file_edits_are_ready_only(self):
        job_id = self.make_ready()
        file_id = self.db.replace_files(
            job_id, [{"source_path": "/incoming/tv/Show/Disc1/Movie_t01.mkv", "status": "pending"}]
        )[0]["id"]
        self.assertTrue(self.db.set_file_episode(file_id, 1, 3, "Third"))
        self.assertEqual(self.db.get_file(file_id)["episode"], 3)

        self.db.transition(job_id, "ready", "approved")
        self.assertFalse(self.db.set_file_episode(file_id, 1, 4, "Fourth"))
        self.assertEqual(self.db.get_file(file_id)["episode"], 3)

    def test_file_edits_fail_for_missing_files(self):
        self.assertFalse(self.db.set_file_episode(9999, 1, 1, "Nope"))

    def test_file_edits_revive_unmatched_files(self):
        job_id = self.make_ready()
        file_id = self.db.replace_files(
            job_id, [{"source_path": "/incoming/tv/Show/Disc1/Movie_t01.mkv", "status": "unmatched"}]
        )[0]["id"]
        target = "/library/tv/Show (2020)/Season 01/Show S01E05 - Pilot.mkv"
        self.assertTrue(self.db.set_file_episode(file_id, 1, 5, "Pilot", target))
        updated = self.db.get_file(file_id)
        self.assertEqual(updated["status"], "pending")
        self.assertEqual(updated["episode"], 5)
        self.assertEqual(updated["target_path"], target)

    def test_unmatched_flip_cannot_land_after_approval(self):
        job_id = self.make_ready()
        file_id = self.db.replace_files(
            job_id, [{"source_path": "/incoming/tv/Show/Disc1/Movie_t01.mkv", "status": "unmatched"}]
        )[0]["id"]
        self.db.transition(job_id, "ready", "approved")
        self.assertFalse(
            self.db.set_file_episode(file_id, 1, 5, "Pilot", "/library/tv/Show (2020)/Season 01/late.mkv")
        )
        updated = self.db.get_file(file_id)
        self.assertEqual(updated["status"], "unmatched")
        self.assertIsNone(updated["episode"])
        self.assertIsNone(updated["target_path"])

    def test_other_file_states_are_untouched_by_edits(self):
        job_id = self.make_ready()
        file_id = self.db.replace_files(
            job_id, [{"source_path": "/incoming/tv/Show/Disc1/Movie_t01.mkv", "status": "pending"}]
        )[0]["id"]
        self.assertTrue(self.db.set_file_episode(file_id, 1, 5, "Pilot"))
        self.assertEqual(self.db.get_file(file_id)["status"], "pending")


class ActionTests(DatabaseTestCase):
    def test_apply_and_undo_are_separate_linked_rows(self):
        job_id = self.make_ready()
        apply_id = self.db.journal_action(
            job_id,
            "apply",
            "/incoming/tv/Show/Disc1/Movie_t01.mkv",
            "/library/tv/Show (2020)/Season 01/Show S01E01 - Pilot.mkv",
            status="moving",
            run=1,
        )
        self.db.finish_action(apply_id, "published")

        undo_id = self.db.journal_action(
            job_id,
            "undo",
            "/library/tv/Show (2020)/Season 01/Show S01E01 - Pilot.mkv",
            "/incoming/tv/Show/Disc1/Movie_t01.mkv",
            parent_action_id=apply_id,
            status="moving",
            run=1,
        )
        self.db.finish_action(undo_id, "published")

        apply_row = self.db.get_action(apply_id)
        undo_row = self.db.get_action(undo_id)
        self.assertEqual(apply_row["status"], "published")
        self.assertEqual(apply_row["source_path"], "/incoming/tv/Show/Disc1/Movie_t01.mkv")
        self.assertEqual(undo_row["parent_action_id"], apply_id)
        self.assertEqual(undo_row["source_path"], apply_row["target_path"])
        self.assertEqual(undo_row["target_path"], apply_row["source_path"])
        self.assertEqual([row["id"] for row in self.db.undo_children(apply_id)], [undo_id])

    def test_unknown_operation_and_status_are_rejected(self):
        job_id = self.make_ready()
        with self.assertRaises(ValueError):
            self.db.journal_action(job_id, "overwrite", "a", "b")
        action_id = self.db.journal_action(job_id, "apply", "a", "b")
        with self.assertRaises(ValueError):
            self.db.finish_action(action_id, "deleted")

    def test_interrupted_actions_are_listed_for_recovery(self):
        job_id = self.make_ready()
        first = self.db.journal_action(job_id, "apply", "a", "b", status="interrupted")
        second = self.db.journal_action(job_id, "apply", "c", "d", status="moving")
        third = self.db.journal_action(job_id, "apply", "e", "f", status="published")
        pending = {row["id"] for row in self.db.interrupted_actions()}
        self.assertEqual(pending, {first, second})
        self.assertNotIn(third, pending)

    def test_current_run_apply_actions_filter_by_run(self):
        job_id = self.make_ready()
        old = self.db.journal_action(job_id, "apply", "a", "b", status="published", run=1)
        self.db.requeue_job(job_id)
        fresh = self.db.journal_action(job_id, "apply", "c", "d", status="published", run=2)
        ids = [row["id"] for row in self.db.current_run_apply_actions(job_id, 2)]
        self.assertEqual(ids, [fresh])
        self.assertNotIn(old, ids)


class RecoveryStateTests(DatabaseTestCase):
    def test_recovery_transitions_are_conditional(self):
        probing = self.new_job("/incoming/tv/A")
        self.db.transition(probing, "new", "probing")
        self.assertTrue(self.db.transition(probing, "probing", "new"))

        applying = self.make_ready("/incoming/tv/B")
        self.db.transition(applying, "ready", "approved")
        self.db.transition(applying, "approved", "applying")
        self.assertTrue(self.db.transition(applying, "applying", "approved"))

        undoing = self.make_ready("/incoming/tv/C")
        self.db.transition(undoing, "ready", "approved")
        self.db.transition(undoing, "approved", "applying")
        self.db.transition(undoing, "applying", "done")
        self.db.transition(undoing, "done", "undo_requested")
        self.db.transition(undoing, "undo_requested", "undoing")
        self.assertTrue(self.db.transition(undoing, "undoing", "undo_requested"))

    def test_stale_recovery_does_not_overwrite_new_state(self):
        job_id = self.make_ready()
        self.assertFalse(self.db.transition(job_id, "probing", "new"))
        self.assertEqual(self.db.get_job(job_id)["status"], "ready")

    def test_jobs_with_status_lists_work_queues(self):
        ready = self.make_ready("/incoming/tv/A")
        approved = self.make_ready("/incoming/tv/B")
        self.db.transition(approved, "ready", "approved")
        self.assertEqual([job["id"] for job in self.db.jobs_with_status(["ready"])], [ready])
        self.assertEqual([job["id"] for job in self.db.jobs_with_status(["approved"])], [approved])
        self.assertEqual(self.db.jobs_with_status(["ignored"]), [])

    def test_status_counts_group_by_status(self):
        self.make_ready("/incoming/tv/A")
        approved = self.make_ready("/incoming/tv/B")
        self.db.transition(approved, "ready", "approved")
        ignored = self.make_ready("/incoming/tv/C")
        self.db.transition(ignored, "ready", "ignored")
        self.assertEqual(self.db.status_counts(), {"ready": 1, "approved": 1, "ignored": 1})
        empty = Database(Path(self._tmp.name) / "empty.sqlite3")
        self.assertEqual(empty.status_counts(), {})
        empty.close()


class ExclusionsTests(DatabaseTestCase):
    def test_exclusions_are_unique_per_job(self):
        job_id = self.new_job()
        self.db.add_exclusion(job_id, "/incoming/tv/Show/Disc1/Movie_t00.mkv")
        self.db.add_exclusion(job_id, "/incoming/tv/Show/Disc1/Movie_t00.mkv")
        self.db.add_exclusion(job_id, "/incoming/tv/Show/Disc1/Movie_t05.mkv")
        self.assertEqual(
            self.db.get_exclusions(job_id),
            ["/incoming/tv/Show/Disc1/Movie_t00.mkv", "/incoming/tv/Show/Disc1/Movie_t05.mkv"],
        )
        self.assertEqual(self.db.clear_exclusions(job_id), 2)


class SchemaTests(DatabaseTestCase):
    def test_wal_mode_and_indexes_exist(self):
        conn = self.db.connect()
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")
        indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        self.assertIn("idx_files_job_status", indexes)
        self.assertIn("idx_actions_parent", indexes)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertTrue({"settings", "jobs", "files", "actions", "exclusions"} <= tables)

    def test_journal_action_records_the_file_and_size(self):
        job_id = self.make_ready()
        action_id = self.db.journal_action(
            job_id,
            "apply",
            "/incoming/tv/Show/Disc1/Movie_t01.mkv",
            "/library/tv/Show (2020)/Season 01/Show S01E01 - Pilot.mkv",
            status="moving",
            filename="Movie_t01.mkv",
            size=4096,
        )
        action = self.db.get_action(action_id)
        self.assertEqual(action["filename"], "Movie_t01.mkv")
        self.assertEqual(action["size"], 4096)

    def test_legacy_actions_table_gains_the_new_columns(self):
        legacy = Path(self._tmp.name) / "legacy.sqlite3"
        conn = sqlite3.connect(legacy)
        conn.executescript(
            """
            CREATE TABLE actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                file_id INTEGER,
                parent_action_id INTEGER,
                operation TEXT NOT NULL,
                source_path TEXT NOT NULL,
                target_path TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'interrupted',
                message TEXT,
                run INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        conn.commit()
        conn.close()
        database = Database(legacy)
        columns = {row["name"] for row in database.connect().execute("PRAGMA table_info(actions)")}
        self.assertTrue({"filename", "size"} <= columns, columns)
        database.close()

    def test_plan_json_round_trips(self):
        job_id = self.make_ready(plan={"entries": [{"source": "x", "status": "matched"}]})
        plan = json.loads(self.db.get_job(job_id)["plan_json"])
        self.assertEqual(plan["entries"][0]["status"], "matched")


if __name__ == "__main__":
    unittest.main()
