import json
import os
import stat
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from app import config, db as db_module, worker

FAKE_FFPROBE = textwrap.dedent(
    """
    #!/usr/bin/env python3
    import json
    import os
    import sys

    args = sys.argv[1:]
    mapping_path = os.environ.get("FAKE_FFPROBE_MAP")
    mapping = {}
    if mapping_path and os.path.exists(mapping_path):
        with open(mapping_path, encoding="utf-8") as handle:
            mapping = json.load(handle)
    path = args[-1]
    entry = mapping.get(os.path.basename(path))
    if entry is None:
        sys.stderr.write("no such input\\n")
        sys.exit(1)
    payload = {"format": {"duration": str(entry), "size": "1024"}, "streams": [], "chapters": []}
    print(json.dumps(payload))
    """
)


def make_fake_ffprobe(directory):
    path = Path(directory) / "fake_ffprobe.py"
    path.write_text(FAKE_FFPROBE.lstrip(), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


METADATA = {
    "show": "Show",
    "season": 1,
    "episodes": [
        {"number": 1, "title": "Pilot", "runtime": 46},
        {"number": 2, "title": "Second", "runtime": 45},
    ],
}


class WorkerTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.incoming = self.root / "incoming"
        self.library = self.root / "library"
        self.state = self.root / "state"
        for path in (self.incoming, self.library, self.state):
            path.mkdir()
        self.probe_bin = make_fake_ffprobe(self.root)
        self.map_path = self.root / "durations.json"
        self.durations = {}
        self.metadata_path = self.root / "metadata.json"
        self.metadata_path.write_text(json.dumps(METADATA), encoding="utf-8")
        self._env = mock.patch.dict(os.environ, {"FAKE_FFPROBE_MAP": str(self.map_path)})
        self._env.start()
        self.cfg = config.Config(
            state_dir=self.state,
            db_path=self.state / "renamer.sqlite3",
            secret_key="test-key",
        )
        self.db = db_module.Database(self.cfg.db_path)
        self.db.connect()
        self.db.save_settings(
            {
                "incoming_root": str(self.incoming),
                "library_root": str(self.library),
                "settle_seconds": "0",
                "stable_scans": "1",
                "scan_interval": "1",
                "probe_timeout": "10",
                "matcher_timeout": "120",
            }
        )

    def tearDown(self):
        self._env.stop()
        self.db.close()
        self._tmp.cleanup()

    def make_worker(self, extra=None, **kwargs):
        arguments = [
            "--probe-bin",
            self.probe_bin,
            "--metadata",
            str(self.metadata_path),
            "--show",
            "Show",
        ]
        arguments.extend(extra or [])
        return worker.Worker(
            self.cfg,
            database=self.db,
            matcher_command=[sys.executable, "-m", "app.matcher"],
            extra_matcher_args=arguments,
            sleep=lambda seconds: None,
            **kwargs,
        )

    def write_media(self, relative, minutes):
        path = self.incoming / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"media")
        self.durations[path.name] = minutes * 60
        self.map_path.write_text(json.dumps(self.durations), encoding="utf-8")
        return path

    def disc_one(self):
        self.write_media("Show/Disc1/Movie_t01.mkv", 46)
        self.write_media("Show/Disc1/Movie_t02.mkv", 45)

    def approve(self, job_id):
        self.assertTrue(self.db.transition(job_id, "ready", "approved"))


class MatchAndApplyTests(WorkerTestCase):
    def test_match_then_apply(self):
        self.disc_one()
        w = self.make_worker()
        w.run_once()
        job = self.db.list_jobs()[0]
        self.assertEqual(job["status"], "ready")
        self.assertEqual(job["show"], "Show")
        self.assertEqual(job["season"], 1)
        self.assertGreaterEqual(job["confidence"], 0.9)
        files = self.db.get_files(job["id"])
        self.assertEqual(len(files), 2)
        self.assertEqual(sorted(file["episode"] for file in files), [1, 2])
        self.assertTrue(all(file["status"] == "pending" for file in files))

        self.approve(job["id"])
        w.run_once()
        job = self.db.get_job(job["id"])
        self.assertEqual(job["status"], "done")
        self.assertIsNotNone(job["applied_at"])
        self.assertEqual(list((self.library / "Show" / "Season 01").iterdir()).__len__(), 2)
        self.assertTrue((self.library / "Show" / "Season 01" / "Show S01E01 - Pilot.mkv").exists())
        self.assertFalse((self.incoming / "Show" / "Disc1" / "Movie_t01.mkv").exists())
        actions = self.db.list_actions(job["id"])
        self.assertEqual({action["operation"] for action in actions}, {"apply"})
        self.assertTrue(all(action["status"] == "published" for action in actions))
        self.assertTrue(all(action["run"] == 1 for action in actions))
        self.assertTrue(all(action["target_path"].startswith(str(self.library)) for action in actions))

    def test_plan_keeps_a_settings_snapshot(self):
        self.disc_one()
        w = self.make_worker()
        w.run_once()
        job = self.db.list_jobs()[0]
        snapshot = db_module.job_snapshot(job)
        self.assertEqual(snapshot["library_root"], str(self.library))
        self.assertEqual(snapshot["output_mode"], "library")
        self.assertNotIn("cache_dir", snapshot)
        self.assertEqual(job["remaining_fingerprint"], None)

    def test_apply_uses_the_snapshot_not_later_global_settings(self):
        self.disc_one()
        w = self.make_worker()
        w.run_once()
        job = self.db.list_jobs()[0]
        self.db.save_settings({"on_conflict": "suffix", "library_root": str(self.root / "elsewhere")})
        target = self.library / "Show" / "Season 01" / "Show S01E01 - Pilot.mkv"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"original")
        self.approve(job["id"])
        w.run_once()
        self.assertEqual(target.read_bytes(), b"original")
        job = self.db.get_job(job["id"])
        self.assertEqual(job["status"], "partial")
        statuses = sorted(file["status"] for file in self.db.get_files(job["id"]))
        self.assertEqual(statuses, ["moved", "skipped"])
        self.assertTrue((self.incoming / "Show" / "Disc1" / "Movie_t01.mkv").exists())

    def test_per_file_failure_does_not_abort_the_rest(self):
        self.disc_one()
        w = self.make_worker()
        w.run_once()
        job = self.db.list_jobs()[0]
        self.approve(job["id"])
        real_move = worker.apply_module.move_file

        def flaky(source, target, **kwargs):
            if source.endswith("Movie_t01.mkv"):
                raise OSError("simulated failure")
            return real_move(source, target, **kwargs)

        with self.assertLogs("tv-renamer.worker", level="ERROR"), mock.patch.object(
            worker.apply_module, "move_file", side_effect=flaky
        ):
            w.run_once()
        files = self.db.get_files(job["id"])
        self.assertEqual(sorted(file["status"] for file in files), ["failed", "moved"])
        self.assertEqual(self.db.get_job(job["id"])["status"], "partial")
        failed = self.db.get_action(
            [action for action in self.db.list_actions(job["id"]) if action["status"] == "failed"][0]["id"]
        )
        self.assertIn("simulated failure", failed["message"])

    def test_skipped_and_failed_files_are_excluded_from_later_runs(self):
        self.disc_one()
        w = self.make_worker()
        w.run_once()
        job = self.db.list_jobs()[0]
        target = self.library / "Show" / "Season 01" / "Show S01E01 - Pilot.mkv"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"original")
        self.approve(job["id"])
        w.run_once()
        exclusions = self.db.get_exclusions(job["id"])
        self.assertEqual(len(exclusions), 1)
        self.assertIn("Movie_t01.mkv", exclusions[0])


class LeftoverTests(WorkerTestCase):
    def test_unchanged_leftovers_do_not_requeue(self):
        self.write_media("Show/Disc1/Movie_t01.mkv", 46)
        self.write_media("Show/Disc1/Movie_t02.mkv", 12)
        w = self.make_worker()
        w.run_once()
        job = self.db.list_jobs()[0]
        self.assertEqual(job["status"], "ready")
        self.approve(job["id"])
        w.run_once()
        job = self.db.get_job(job["id"])
        self.assertEqual(job["status"], "partial")
        run = job["run"]
        self.assertIsNotNone(job["remaining_fingerprint"])

        for _ in range(3):
            w.run_once()
        job = self.db.get_job(job["id"])
        self.assertEqual(job["status"], "partial")
        self.assertEqual(job["run"], run)

    def test_new_titles_in_a_matched_folder_requeue_the_job(self):
        self.disc_one()
        self.write_media("Show/Disc1/Movie_t03.mkv", 12)
        w = self.make_worker()
        w.run_once()
        job = self.db.list_jobs()[0]
        self.approve(job["id"])
        w.run_once()
        job = self.db.get_job(job["id"])
        self.assertEqual(job["status"], "partial")
        self.assertEqual(job["run"], 1)

        self.write_media("Show/Disc1/Movie_t04.mkv", 46)
        w.run_once()
        job = self.db.get_job(job["id"])
        self.assertEqual(job["run"], 2)
        self.assertEqual(job["status"], "ready")
        self.assertEqual(len(self.db.get_files(job["id"])), 2)
        self.assertEqual(len(self.db.get_exclusions(job["id"])), 1)

    def test_new_title_folder_gets_its_own_job(self):
        self.disc_one()
        w = self.make_worker()
        w.run_once()
        job = self.db.list_jobs()[0]
        self.approve(job["id"])
        w.run_once()
        self.assertEqual(self.db.get_job(job["id"])["status"], "done")

        self.write_media("Show/Disc2/Movie_t01.mkv", 46)
        w.run_once()
        jobs = self.db.list_jobs()
        self.assertEqual(len(jobs), 2)
        new_job = [item for item in jobs if item["id"] != job["id"]][0]
        self.assertEqual(new_job["status"], "ready")
        self.assertEqual(len(self.db.get_files(new_job["id"])), 1)

    def test_ignored_jobs_are_not_requeued(self):
        self.disc_one()
        w = self.make_worker()
        w.run_once()
        job = self.db.list_jobs()[0]
        self.db.transition(job["id"], "ready", "ignored")
        w.run_once()
        self.assertEqual(self.db.get_job(job["id"])["status"], "ignored")


class UndoTests(WorkerTestCase):
    def test_undo_restores_files_and_keeps_apply_history(self):
        self.disc_one()
        w = self.make_worker()
        w.run_once()
        job = self.db.list_jobs()[0]
        self.approve(job["id"])
        w.run_once()
        job = self.db.get_job(job["id"])
        self.assertEqual(job["status"], "done")
        apply_actions = [action for action in self.db.list_actions(job["id"]) if action["operation"] == "apply"]
        self.assertEqual(len(apply_actions), 2)

        self.assertTrue(self.db.transition(job["id"], "done", "undo_requested"))
        w.run_once()
        job = self.db.get_job(job["id"])
        self.assertEqual(job["status"], "undone")
        self.assertTrue((self.incoming / "Show" / "Disc1" / "Movie_t01.mkv").exists())
        self.assertFalse((self.library / "Show" / "Season 01" / "Show S01E01 - Pilot.mkv").exists())

        actions = self.db.list_actions(job["id"])
        undo_actions = [action for action in actions if action["operation"] == "undo"]
        self.assertEqual(len(undo_actions), 2)
        self.assertEqual(apply_actions[0]["status"], "published")
        for undo in undo_actions:
            parent = self.db.get_action(undo["parent_action_id"])
            self.assertEqual(parent["status"], "published")
            self.assertEqual(undo["source_path"], parent["target_path"])
            self.assertEqual(undo["target_path"], parent["source_path"])
        self.assertTrue(all(file["status"] == "undone" for file in self.db.get_files(job["id"])))

    def test_undo_with_duplicates_leaves_both_files(self):
        self.disc_one()
        w = self.make_worker()
        w.run_once()
        job = self.db.list_jobs()[0]
        self.approve(job["id"])
        w.run_once()
        job = self.db.get_job(job["id"])
        duplicate = self.incoming / "Show" / "Disc1" / "Movie_t01.mkv"
        duplicate.write_bytes(b"restored separately")
        self.durations["Movie_t01.mkv"] = 46 * 60
        self.db.transition(job["id"], "done", "undo_requested")
        w.run_once()
        job = self.db.get_job(job["id"])
        self.assertEqual(job["status"], "partial")
        self.assertTrue(duplicate.exists())
        self.assertTrue((self.library / "Show" / "Season 01" / "Show S01E01 - Pilot.mkv").exists())
        ambiguous = [action for action in self.db.list_actions(job["id"]) if action["status"] == "ambiguous"]
        self.assertEqual(len(ambiguous), 1)


class UndoGuardTests(WorkerTestCase):
    def test_undone_job_does_not_requeue_while_sources_are_unchanged(self):
        self.disc_one()
        w = self.make_worker()
        w.run_once()
        job = self.db.list_jobs()[0]
        self.approve(job["id"])
        w.run_once()
        self.assertEqual(self.db.get_job(job["id"])["status"], "done")
        self.assertTrue(self.db.transition(job["id"], "done", "undo_requested"))
        w.run_once()
        undone = self.db.get_job(job["id"])
        self.assertEqual(undone["status"], "undone")
        self.assertTrue(undone["remaining_fingerprint"])
        w.run_once()
        after = self.db.get_job(job["id"])
        self.assertEqual(after["status"], "undone")
        self.assertEqual(after["run"], undone["run"])

    def test_a_new_title_after_undo_still_requeues(self):
        self.disc_one()
        w = self.make_worker()
        w.run_once()
        job = self.db.list_jobs()[0]
        self.approve(job["id"])
        w.run_once()
        self.assertTrue(self.db.transition(job["id"], "done", "undo_requested"))
        w.run_once()
        self.assertEqual(self.db.get_job(job["id"])["status"], "undone")
        self.write_media("Show/Disc1/Movie_t03.mkv", 45)
        w.run_once()
        self.assertEqual(self.db.get_job(job["id"])["run"], 2)

    def test_undo_refuses_a_renamed_file_that_changed_size(self):
        self.disc_one()
        w = self.make_worker()
        w.run_once()
        job = self.db.list_jobs()[0]
        self.approve(job["id"])
        w.run_once()
        self.assertEqual(self.db.get_job(job["id"])["status"], "done")
        replaced = self.library / "Show" / "Season 01" / "Show S01E01 - Pilot.mkv"
        replaced.write_bytes(b"a different, much longer payload")
        self.assertTrue(self.db.transition(job["id"], "done", "undo_requested"))
        w.run_once()
        job = self.db.get_job(job["id"])
        self.assertEqual(job["status"], "partial")
        self.assertTrue(replaced.exists())
        self.assertFalse((self.incoming / "Show" / "Disc1" / "Movie_t01.mkv").exists())
        undos = [
            action
            for action in self.db.list_actions(job["id"])
            if action["operation"] == "undo" and action["status"] == "ambiguous"
        ]
        self.assertEqual(len(undos), 1)
        self.assertIn("changed size", undos[0]["message"])


class MatcherArgumentTests(unittest.TestCase):
    def test_command_contains_every_documented_flag(self):
        settings = dict(config.DEFAULT_SETTINGS, cache_dir="/state/metadata-cache")
        command = worker.build_matcher_command(
            settings,
            "/incoming/tv/Show/Disc1",
            "/state/plans/plan.json",
            base_command=[sys.executable, "-m", "app.matcher"],
            extra_arguments=["--probe-bin", "/usr/bin/ffprobe"],
            exclusions=["/incoming/tv/Show/Disc1/Movie_t99.mkv"],
            overrides={"metadata": "/incoming/tv/Show/metadata.json", "show": "Show", "season": 2},
        )
        for flag in (
            "--input",
            "--output",
            "--arm-only",
            "--probe-timeout",
            "--total-timeout",
            "--cache-dir",
            "--metadata",
            "--exclude-file",
            "--show",
            "--season",
            "--on-conflict",
            "--library-root",
            "--output-mode",
            "--filename-template",
        ):
            self.assertIn(flag, command, flag)
        self.assertIn("1800", command)
        self.assertEqual(command[command.index("--exclude-file") + 1], "/incoming/tv/Show/Disc1/Movie_t99.mkv")
        self.assertEqual(command[command.index("--metadata") + 1], "/incoming/tv/Show/metadata.json")
        self.assertEqual(command[command.index("--show") + 1], "Show")

    def test_command_passes_the_path_context_between_root_and_job(self):
        settings = dict(
            config.DEFAULT_SETTINGS,
            incoming_root="/incoming/tv",
            cache_dir="/state/metadata-cache",
        )
        nested = worker.build_matcher_command(
            settings, "/incoming/tv/Show (2020)/Season 02", "/out.json", base_command=["matcher"]
        )
        self.assertEqual(nested[nested.index("--path-context") + 1], "Show (2020)")
        self.assertEqual(nested.count("--path-context"), 1)
        shallow = worker.build_matcher_command(
            settings, "/incoming/tv/Show (2020)", "/out.json", base_command=["matcher"]
        )
        self.assertNotIn("--path-context", shallow)
        unrelated = worker.build_matcher_command(
            settings, "/elsewhere/Show (2020)", "/out.json", base_command=["matcher"]
        )
        self.assertNotIn("--path-context", unrelated)

    def test_command_omits_missing_overrides(self):
        command = worker.build_matcher_command(
            dict(config.DEFAULT_SETTINGS), "/in", "/out.json", base_command=["matcher"]
        )
        self.assertNotIn("--metadata", command)
        self.assertNotIn("--exclude-file", command)
        self.assertNotIn("--season", command)
        self.assertEqual(command[0], "matcher")


class SettingsTests(unittest.TestCase):
    def test_invalid_numbers_fall_back_and_clamp(self):
        clean = worker.sanitize_settings(
            {
                "settle_seconds": "abc",
                "stable_scans": "9999",
                "scan_interval": "0",
                "probe_timeout": "-5",
                "matcher_timeout": "not-a-number",
                "metadata_cache_ttl": "1e99",
                "max_cost": "nan",
                "on_conflict": "overwrite",
                "output_mode": "sideways",
            }
        )
        self.assertEqual(clean["settle_seconds"], "120")
        self.assertEqual(clean["stable_scans"], "100")
        self.assertEqual(clean["scan_interval"], "1")
        self.assertEqual(clean["probe_timeout"], "1")
        self.assertEqual(clean["matcher_timeout"], "1800")
        self.assertEqual(clean["metadata_cache_ttl"], "2592000")
        self.assertEqual(clean["max_cost"], "6.0")
        self.assertEqual(clean["on_conflict"], "skip")
        self.assertEqual(clean["output_mode"], "library")

    def test_valid_values_survive(self):
        clean = worker.sanitize_settings({"settle_seconds": "0", "max_cost": "2.5", "create_season_folders": "0"})
        self.assertEqual(clean["settle_seconds"], "0")
        self.assertEqual(clean["max_cost"], "2.5")
        self.assertEqual(clean["create_season_folders"], "0")

    def test_unknown_keys_are_dropped(self):
        clean = worker.sanitize_settings({"unknown": "x", "probe_bin": "/usr/bin/ffprobe"})
        self.assertNotIn("unknown", clean)
        self.assertNotIn("probe_bin", clean)


class HeartbeatTests(WorkerTestCase):
    def test_heartbeat_is_written_and_healthy(self):
        w = self.make_worker()
        w.run_once()
        payload = worker.read_heartbeat(self.cfg.heartbeat_path)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["pid"], os.getpid())
        ok, message = worker.healthcheck(self.cfg.heartbeat_path, self.db.get_settings())
        self.assertTrue(ok, message)
        self.assertEqual(stat.S_IMODE(self.cfg.heartbeat_path.stat().st_mode), 0o600)

    def test_stale_heartbeat_fails(self):
        w = self.make_worker()
        w.run_once()
        payload = worker.read_heartbeat(self.cfg.heartbeat_path)
        settings = self.db.get_settings()
        tolerance = worker.heartbeat_tolerance(settings)
        ok, message = worker.healthcheck(
            self.cfg.heartbeat_path, settings, now=float(payload["updated_at"]) + tolerance + 5
        )
        self.assertFalse(ok)
        self.assertIn("old", message)

    def test_missing_heartbeat_fails(self):
        ok, message = worker.healthcheck(self.state / "absent", self.db.get_settings())
        self.assertFalse(ok)
        self.assertIn("no readable heartbeat", message)

    def test_tolerance_includes_the_matcher_timeout(self):
        tolerance = worker.heartbeat_tolerance(
            {"matcher_timeout": "1800", "scan_interval": "30"}
        )
        self.assertGreaterEqual(tolerance, 1800 + 4 * 30)

    def test_corrupt_heartbeat_fails(self):
        self.cfg.heartbeat_path.write_text("{not json", encoding="utf-8")
        ok, message = worker.healthcheck(self.cfg.heartbeat_path, self.db.get_settings())
        self.assertFalse(ok)


class LockTests(unittest.TestCase):
    def test_lock_is_exclusive_and_released(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "worker.lock"
            first = worker.StateLock(lock_path)
            self.assertTrue(first.acquire())
            second = worker.StateLock(lock_path)
            self.assertFalse(second.acquire())
            first.release()
            self.assertTrue(second.acquire())
            second.release()

    def test_context_manager_releases(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "worker.lock"
            with worker.StateLock(lock_path):
                pass
            with worker.StateLock(lock_path):
                pass


if __name__ == "__main__":
    unittest.main()
