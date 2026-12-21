import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from app import matcher

FAKE_FFPROBE = textwrap.dedent(
    """
    #!/usr/bin/env python3
    import json
    import os
    import sys
    import time

    args = sys.argv[1:]
    log = os.environ.get("FAKE_FFPROBE_ARGS")
    if log:
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(args) + "\\n")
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
    if entry == "fail":
        sys.stderr.write("invalid data found\\n")
        sys.exit(1)
    if entry == "slow":
        time.sleep(30)
        sys.exit(0)
    if isinstance(entry, str) and entry.startswith("slow:"):
        time.sleep(float(entry.split(":", 1)[1]))
        sys.exit(0)
    payload = {
        "format": {"duration": str(entry), "size": "1024"},
        "streams": [{"codec_type": "video", "duration": str(entry)}],
        "chapters": [{"id": 0}, {"id": 1}],
    }
    print(json.dumps(payload))
    """
)


def make_fake_ffprobe(directory):
    path = Path(directory) / "fake_ffprobe.py"
    path.write_text(FAKE_FFPROBE.lstrip(), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


class MatcherTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.incoming = self.root / "incoming"
        self.library = self.root / "library"
        self.cache = self.root / "cache"
        self.incoming.mkdir()
        self.library.mkdir()
        self.probe_bin = make_fake_ffprobe(self.root)
        self.map_path = self.root / "duration-map.json"
        self.args_path = self.root / "args.log"
        self.durations = {}

    def tearDown(self):
        self._tmp.cleanup()

    def write_media(self, relative, minutes=None, probe=None):
        path = self.incoming / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"media")
        key = path.name
        self.durations[key] = probe if probe is not None else minutes * 60
        self.map_path.write_text(json.dumps(self.durations), encoding="utf-8")
        return path

    def write_metadata(self, payload):
        path = self.root / "metadata.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def env(self):
        return {
            "FAKE_FFPROBE_MAP": str(self.map_path),
            "FAKE_FFPROBE_ARGS": str(self.args_path),
        }

    def options(self, **overrides):
        base = {
            "input": str(self.incoming),
            "show": "Show",
            "season": 1,
            "arm_only": True,
            "output_mode": "library",
            "library_root": str(self.library),
            "metadata": None,
            "exclude_files": [],
            "probe_bin": self.probe_bin,
            "probe_timeout": 5,
            "cache_dir": str(self.cache),
            "max_cost": 6.0,
            "total_timeout": 0,
        }
        base.update(overrides)
        return base

    def two_episode_metadata(self):
        return self.write_metadata(
            {
                "show": "Show",
                "season": 1,
                "episodes": [
                    {"number": 1, "title": "Pilot", "runtime": 46},
                    {"number": 2, "title": "Second", "runtime": 45},
                ],
            }
        )


class ShowNameTests(unittest.TestCase):
    def test_filename_suffixes_are_stripped_iteratively(self):
        self.assertEqual(matcher.guess_show_name("The.Expanse.S01.Disc1_t03.mkv"), "The Expanse")
        self.assertEqual(matcher.guess_show_name("The Expanse (2015) Season 2_t01.mkv"), "The Expanse")
        self.assertEqual(matcher.guess_show_name("Some.Show.2020.S01E02_t04.mkv"), "Some Show")

    def test_parent_folders_are_used_when_the_filename_is_generic(self):
        self.assertEqual(
            matcher.guess_show_name("Movie_t01.mkv", ("The Expanse (2015)", "Season 01", "Disc 1")),
            "Movie",
        )
        self.assertEqual(
            matcher.guess_show_name("_t01.mkv", ("The Expanse (2015)", "Season 01", "Disc 1")),
            "The Expanse",
        )

    def test_parse_show_info_reads_disc_title_and_year(self):
        info = matcher.parse_show_info("Movie_t03.mkv", ("Show (2020)", "Season 02", "Disc 2"))
        self.assertEqual(info["title_index"], 3)
        self.assertEqual(info["season"], 2)
        self.assertEqual(info["disc"], 2)
        self.assertEqual(info["year"], 2020)
        self.assertEqual(info["show"], "Movie")

    def test_season_zero_in_a_name_is_kept(self):
        info = matcher.parse_show_info("Show S00E04_t01.mkv")
        self.assertEqual(info["season"], 0)

    def test_year_is_not_mistaken_for_a_runtime_suffix(self):
        info = matcher.parse_show_info("1923.S02_t01.mkv")
        self.assertEqual(info["season"], 2)
        self.assertEqual(info["year"], 1923)


class MetadataTests(MatcherTestCase):
    def test_explicit_season_zero_is_not_replaced_by_an_override(self):
        metadata_path = self.write_metadata(
            {
                "show": "Show",
                "season": 0,
                "episodes": [{"number": 1, "title": "Special", "runtime": 30}],
            }
        )
        media = self.write_media("Show/Disc1/Movie_t01.mkv", 30)
        self.assertTrue(media.exists())
        os.environ.update(self.env())
        try:
            plan = matcher.build_plan(self.options(season=1, metadata=str(metadata_path)))
        finally:
            for key in ("FAKE_FFPROBE_MAP", "FAKE_FFPROBE_ARGS"):
                os.environ.pop(key, None)
        self.assertEqual(plan["season"], 0)
        self.assertTrue(any("metadata declares season 0" in warning for warning in plan["warnings"]))
        self.assertEqual(plan["entries"][0]["status"], "matched")
        self.assertEqual(plan["entries"][0]["episode"], 1)

    def test_missing_runtimes_fall_back_to_the_median(self):
        metadata = matcher.metadata_from_payload(
            {
                "show": "Show",
                "season": 1,
                "episodes": [
                    {"number": 1, "title": "A", "runtime": 40},
                    {"number": 2, "title": "B"},
                    {"number": 3, "title": "C", "runtime": 44},
                ],
            },
            1,
            "local",
        )
        warnings = []
        episodes, fallback = matcher.fill_missing_runtimes(metadata, metadata.episodes, warnings)
        self.assertEqual(fallback, 42.0)
        self.assertEqual(episodes[1].runtime, 42.0)
        self.assertTrue(any("missing runtimes" in warning for warning in warnings))

    def test_missing_runtimes_prefer_the_show_runtime(self):
        metadata = matcher.metadata_from_payload(
            {
                "show": "Show",
                "season": 1,
                "runtime": 55,
                "episodes": [{"number": 1, "title": "A"}],
            },
            1,
            "local",
        )
        warnings = []
        episodes, fallback = matcher.fill_missing_runtimes(metadata, metadata.episodes, warnings)
        self.assertEqual(fallback, 55.0)
        self.assertEqual(episodes[0].runtime, 55.0)
        self.assertTrue(any("show runtime" in warning for warning in warnings))

    def test_local_metadata_requires_valid_json(self):
        bad = self.root / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        with self.assertRaises(matcher.MatchError):
            matcher.load_local_metadata(bad)


class CacheTests(MatcherTestCase):
    def payload(self):
        return {
            "name": "Show",
            "_embedded": {
                "episodes": [
                    {"number": 1, "season": 1, "name": "Pilot", "runtime": 46},
                    {"number": 2, "season": 1, "name": "Second", "runtime": 45},
                ]
            },
        }

    def test_embedded_episodes_are_normalized(self):
        payload, source, _warnings = matcher.fetch_tvmaze(
            "Show", self.cache, ttl=3600, http_get=lambda url, timeout: self.payload(), now=1_000_000
        )
        self.assertEqual(source, "tvmaze")
        metadata = matcher.metadata_from_payload(
            matcher.tvmaze_payload_to_metadata(payload, 1, "Show"), 1, "tvmaze"
        )
        self.assertEqual([episode.number for episode in metadata.episodes], [1, 2])
        self.assertEqual(metadata.show, "Show")

    def test_fresh_cache_avoids_the_network(self):
        calls = []

        def http_get(url, timeout):
            calls.append(url)
            return self.payload()

        first, source, warnings = matcher.fetch_tvmaze(
            "Show", self.cache, ttl=3600, http_get=http_get, now=1_000_000
        )
        self.assertEqual(source, "tvmaze")
        self.assertEqual(warnings, [])
        self.assertEqual(len(calls), 1)

        calls.clear()
        second, source, warnings = matcher.fetch_tvmaze(
            "Show", self.cache, ttl=3600, http_get=http_get, now=1_000_100
        )
        self.assertEqual(source, "cache")
        self.assertEqual(calls, [])
        self.assertEqual(second, first)

    def test_stale_cache_is_used_only_when_the_network_fails(self):
        matcher.fetch_tvmaze("Show", self.cache, ttl=10, http_get=lambda url, timeout: self.payload(), now=1_000_000)

        def failing(url, timeout):
            raise OSError("network down")

        payload, source, warnings = matcher.fetch_tvmaze(
            "Show", self.cache, ttl=10, http_get=failing, now=1_000_500
        )
        self.assertEqual(source, "stale-cache")
        self.assertTrue(any("stale cache" in warning for warning in warnings))
        self.assertEqual(payload["name"], "Show")

    def test_show_name_is_fully_quoted_in_the_url(self):
        calls = []

        def http_get(url, timeout):
            calls.append(url)
            return self.payload()

        matcher.fetch_tvmaze("a/b?c#d", self.cache, ttl=3600, http_get=http_get, now=1_000_000)
        self.assertEqual(len(calls), 1)
        query = calls[0].split("q=", 1)[1].split("&", 1)[0]
        self.assertEqual(query, "a%2Fb%3Fc%23d")

    def test_missing_cache_and_dead_network_raises(self):
        def failing(url, timeout):
            raise OSError("network down")

        with self.assertRaises(matcher.MatchError):
            matcher.fetch_tvmaze("Unknown", self.cache, ttl=10, http_get=failing, now=1_000_000)

    def test_unreadable_response_is_treated_as_unreachable(self):
        def unreadable(url, timeout):
            return {"unexpected": True}

        payload, source, warnings = matcher.fetch_tvmaze(
            "Show", self.cache, ttl=3600, http_get=lambda url, timeout: self.payload(), now=1_000_000
        )
        self.assertEqual(source, "tvmaze")
        with self.assertRaises(matcher.MatchError):
            matcher.fetch_tvmaze("Other", self.cache, ttl=3600, http_get=unreadable, now=1_000_001)


class ProbeTests(MatcherTestCase):
    def test_ffprobe_arguments_are_local_only(self):
        media = self.write_media("Movie_t01.mkv", 46)
        original = os.environ.copy()
        os.environ.update(self.env())
        try:
            result = matcher.probe_file(media, probe_bin=self.probe_bin, timeout=10)
        finally:
            os.environ.clear()
            os.environ.update(original)
        self.assertTrue(result.ok, result.error)
        self.assertAlmostEqual(result.duration, 46 * 60)
        self.assertEqual(result.chapters, 2)

        logged = [json.loads(line) for line in self.args_path.read_text(encoding="utf-8").splitlines()]
        args = logged[-1]
        self.assertIn("-protocol_whitelist", args)
        self.assertEqual(args[args.index("-protocol_whitelist") + 1], "file,pipe")
        self.assertIn("-show_chapters", args)
        self.assertEqual(args[args.index("-print_format") + 1], "json")
        self.assertEqual(args[-1], str(media))

    def test_ffprobe_timeout_is_enforced(self):
        media = self.write_media("Movie_t01.mkv", probe="slow")
        original = os.environ.copy()
        os.environ.update(self.env())
        try:
            result = matcher.probe_file(media, probe_bin=self.probe_bin, timeout=1)
        finally:
            os.environ.clear()
            os.environ.update(original)
        self.assertFalse(result.ok)
        self.assertIn("timed out", result.error)

    def test_ffprobe_failure_is_reported(self):
        media = self.write_media("Movie_t01.mkv", probe="fail")
        original = os.environ.copy()
        os.environ.update(self.env())
        try:
            result = matcher.probe_file(media, probe_bin=self.probe_bin, timeout=10)
        finally:
            os.environ.clear()
            os.environ.update(original)
        self.assertFalse(result.ok)
        self.assertIn("ffprobe exited", result.error)

    def test_missing_probe_binary_is_reported(self):
        media = self.write_media("Movie_t01.mkv", 46)
        result = matcher.probe_file(media, probe_bin=str(self.root / "no-such-ffprobe"), timeout=5)
        self.assertFalse(result.ok)
        self.assertIn("cannot start ffprobe", result.error)


class AssignmentTests(unittest.TestCase):
    def test_hungarian_finds_the_minimum(self):
        cost = [
            [0.0, 5.0, 9.0],
            [5.0, 0.0, 6.0],
            [1.0, 2.0, 0.0],
        ]
        self.assertEqual(sorted(matcher.hungarian(cost)), [(0, 0), (1, 1), (2, 2)])

    def test_hungarian_handles_rectangular_matrices(self):
        cost = [[3.0, 0.5, 7.0]]
        self.assertEqual(matcher.hungarian(cost), [(0, 1)])
        cost = [[3.0], [0.5], [7.0]]
        self.assertEqual(matcher.hungarian(cost), [(1, 0)])

    def test_chapter_bonus_lowers_cost(self):
        without = matcher.duration_cost(50.0, 46.0, chapters=0)
        with_chapters = matcher.duration_cost(50.0, 46.0, chapters=2)
        self.assertLess(with_chapters, without)
        self.assertEqual(with_chapters, 3.5)

    def test_disc_dp_prefers_contiguous_order(self):
        episodes = [matcher.Episode(number=1, runtime=46), matcher.Episode(number=2, runtime=45)]
        assignments, gaps, unmatched = matcher.dp_assign([46.0, 45.0], [0, 0], episodes, 6.0)
        self.assertEqual(assignments, {0: 0, 1: 1})
        self.assertEqual(gaps, [])
        self.assertEqual(unmatched, [])

    def test_disc_dp_reports_gaps(self):
        episodes = [
            matcher.Episode(number=1, runtime=46),
            matcher.Episode(number=2, runtime=45),
            matcher.Episode(number=3, runtime=44),
        ]
        assignments, gaps, unmatched = matcher.dp_assign([46.0, 44.0], [0, 0], episodes, 6.0)
        self.assertEqual(assignments, {0: 0, 1: 2})
        self.assertEqual(gaps, [1])
        self.assertEqual(unmatched, [])


class PlanTests(MatcherTestCase):
    def test_complete_plan_keeps_every_discovered_title(self):
        self.write_media("Show/Disc1/Movie_t01.mkv", 46)
        self.write_media("Show/Disc1/Movie_t02.mkv", 45)
        self.write_media("Show/Disc1/Movie_t03.mkv", probe="fail")
        self.write_media("Show/Disc1/Movie_t04.mkv", 12)
        excluded = self.write_media("Show/Disc1/Movie_t05.mkv", 46)
        self.write_media("Show/Season 02/Movie_t01.mkv", 46)
        metadata = self.two_episode_metadata()

        os.environ.update(self.env())
        try:
            plan = matcher.build_plan(
                self.options(metadata=str(metadata), exclude_files=[str(excluded)])
            )
        finally:
            for key in ("FAKE_FFPROBE_MAP", "FAKE_FFPROBE_ARGS"):
                os.environ.pop(key, None)

        statuses = {Path(entry["filename"]).name: entry["status"] for entry in plan["entries"]}
        by_source = {Path(entry["source"]).name: entry for entry in plan["entries"]}
        season_two = [
            entry for entry in plan["entries"] if "Season 02" in entry["source"]
        ][0]
        self.assertEqual(season_two["status"], "out_of_scope")
        self.assertEqual(by_source["Movie_t03.mkv"]["status"], "probe_failed")
        self.assertEqual(by_source["Movie_t05.mkv"]["status"], "excluded")
        self.assertEqual(by_source["Movie_t04.mkv"]["status"], "extra")
        matched = [entry for entry in plan["entries"] if entry["status"] == "matched"]
        self.assertEqual(len(matched), 2)
        self.assertEqual(plan["total_titles"], 6)
        self.assertEqual(statuses["Movie_t01.mkv"], "matched")
        self.assertEqual(len(plan["entries"]), 6)
        self.assertTrue(plan["warnings"])
        json.dumps(plan)

    def test_matched_targets_follow_the_library_layout(self):
        self.write_media("Show/Disc1/Movie_t01.mkv", 46)
        self.write_media("Show/Disc1/Movie_t02.mkv", 45)
        os.environ.update(self.env())
        try:
            plan = matcher.build_plan(self.options(metadata=str(self.two_episode_metadata())))
        finally:
            for key in ("FAKE_FFPROBE_MAP", "FAKE_FFPROBE_ARGS"):
                os.environ.pop(key, None)
        targets = sorted(entry["target"] for entry in plan["entries"] if entry["status"] == "matched")
        self.assertEqual(
            targets,
            [
                str(self.library / "Show" / "Season 01" / "Show S01E01 - Pilot.mkv"),
                str(self.library / "Show" / "Season 01" / "Show S01E02 - Second.mkv"),
            ],
        )

    def test_explicit_disc_layout_is_used(self):
        self.write_media("Show/Disc1/Movie_t01.mkv", 46)
        self.write_media("Show/Disc1/Movie_t02.mkv", 45)
        metadata = self.write_metadata(
            {
                "show": "Show",
                "season": 1,
                "episodes": [
                    {"number": 1, "title": "Pilot", "runtime": 46},
                    {"number": 2, "title": "Second", "runtime": 45},
                ],
                "discs": {"1": [1, 2]},
            }
        )
        os.environ.update(self.env())
        try:
            plan = matcher.build_plan(self.options(metadata=str(metadata)))
        finally:
            for key in ("FAKE_FFPROBE_MAP", "FAKE_FFPROBE_ARGS"):
                os.environ.pop(key, None)
        episodes = {entry["filename"]: entry["episode"] for entry in plan["entries"]}
        self.assertEqual(episodes, {"Movie_t01.mkv": 1, "Movie_t02.mkv": 2})
        self.assertEqual(plan["gaps"], [])

    def test_confidence_reflects_coverage(self):
        self.write_media("Show/Disc1/Movie_t01.mkv", 46)
        self.write_media("Show/Disc1/Movie_t02.mkv", 45)
        os.environ.update(self.env())
        try:
            full = matcher.build_plan(self.options(metadata=str(self.two_episode_metadata())))
        finally:
            for key in ("FAKE_FFPROBE_MAP", "FAKE_FFPROBE_ARGS"):
                os.environ.pop(key, None)
        self.assertEqual(full["confidence_level"], "high")
        self.assertGreaterEqual(full["confidence"], 0.9)

        metadata = self.write_metadata(
            {
                "show": "Show",
                "season": 1,
                "episodes": [
                    {"number": 1, "title": "Pilot", "runtime": 46},
                    {"number": 2, "title": "Second", "runtime": 45},
                    {"number": 3, "title": "Third", "runtime": 44},
                    {"number": 4, "title": "Fourth", "runtime": 43},
                ],
            }
        )
        os.environ.update(self.env())
        try:
            partial = matcher.build_plan(self.options(metadata=str(metadata)))
        finally:
            for key in ("FAKE_FFPROBE_MAP", "FAKE_FFPROBE_ARGS"):
                os.environ.pop(key, None)
        self.assertNotEqual(partial["confidence_level"], "high")
        self.assertLess(partial["confidence"], full["confidence"])
        self.assertEqual(partial["unassigned_episodes"], [3, 4])

    def test_probe_failures_and_gaps_prevent_high_confidence(self):
        self.write_media("Show/Disc1/Movie_t01.mkv", 46)
        self.write_media("Show/Disc1/Movie_t02.mkv", 45)
        self.write_media("Show/Disc1/Movie_t03.mkv", probe="fail")
        os.environ.update(self.env())
        try:
            plan = matcher.build_plan(self.options(metadata=str(self.two_episode_metadata())))
        finally:
            for key in ("FAKE_FFPROBE_MAP", "FAKE_FFPROBE_ARGS"):
                os.environ.pop(key, None)
        self.assertNotEqual(plan["confidence_level"], "high")

    def test_nan_and_infinity_are_rejected(self):
        with self.assertRaises(matcher.MatchError):
            matcher._assert_finite({"a": float("nan")})
        with self.assertRaises(matcher.MatchError):
            matcher._assert_finite([{"a": float("inf")}])

    def test_write_plan_is_atomic_and_valid_json(self):
        output = self.root / "plans" / "plan.json"
        matcher.write_plan({"version": 1, "entries": []}, output)
        self.assertEqual(json.loads(output.read_text(encoding="utf-8")), {"version": 1, "entries": []})
        self.assertEqual([p.name for p in output.parent.iterdir()], ["plan.json"])

    def test_missing_input_directory_is_an_error(self):
        with self.assertRaises(matcher.MatchError):
            matcher.build_plan(self.options(input=str(self.root / "absent")))

    def test_exclusions_never_participate_in_assignment(self):
        first = self.write_media("Show/Disc1/Movie_t01.mkv", 46)
        self.write_media("Show/Disc1/Movie_t02.mkv", 45)
        os.environ.update(self.env())
        try:
            plan = matcher.build_plan(
                self.options(metadata=str(self.two_episode_metadata()), exclude_files=[str(first)])
            )
        finally:
            for key in ("FAKE_FFPROBE_MAP", "FAKE_FFPROBE_ARGS"):
                os.environ.pop(key, None)
        excluded_entry = [entry for entry in plan["entries"] if entry["source"] == str(first)][0]
        self.assertEqual(excluded_entry["status"], "excluded")
        self.assertIsNone(excluded_entry["episode"])
        self.assertEqual(plan["entries"][1]["status"], "matched")
        self.assertEqual(plan["entries"][1]["episode"], 2)


class CliTests(MatcherTestCase):
    def run_cli(self, *args, expect=0):
        command = [sys.executable, "-m", "app.matcher", *args]
        env = os.environ.copy()
        env.update(self.env())
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
        completed = subprocess.run(
            command,
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )
        self.assertEqual(completed.returncode, expect, completed.stderr)
        return completed

    def test_real_cli_subprocess_with_fake_ffprobe(self):
        self.write_media("Show/Disc1/Movie_t01.mkv", 46)
        self.write_media("Show/Disc1/Movie_t02.mkv", 45)
        metadata = self.two_episode_metadata()
        output = self.root / "plan.json"
        completed = self.run_cli(
            "--input",
            str(self.incoming),
            "--output",
            str(output),
            "--metadata",
            str(metadata),
            "--show",
            "Show",
            "--arm-only",
            "--library-root",
            str(self.library),
            "--probe-bin",
            self.probe_bin,
            "--probe-timeout",
            "10",
        )
        summary = json.loads(completed.stdout)
        self.assertEqual(summary["matched"], 2)
        plan = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(plan["season"], 1)
        self.assertEqual(len(plan["entries"]), 2)

    def test_cli_apply_never_overwrites(self):
        self.write_media("Show/Disc1/Movie_t01.mkv", 46)
        self.write_media("Show/Disc1/Movie_t02.mkv", 45)
        metadata = self.two_episode_metadata()
        existing = self.library / "Show" / "Season 01" / "Show S01E01 - Pilot.mkv"
        existing.parent.mkdir(parents=True, exist_ok=True)
        existing.write_bytes(b"do-not-touch")
        output = self.root / "plan-apply.json"
        self.run_cli(
            "--input",
            str(self.incoming),
            "--output",
            str(output),
            "--metadata",
            str(metadata),
            "--arm-only",
            "--library-root",
            str(self.library),
            "--probe-bin",
            self.probe_bin,
            "--probe-timeout",
            "10",
            "--show",
            "Show",
            "--apply",
        )
        self.assertEqual(existing.read_bytes(), b"do-not-touch")
        plan = json.loads(output.read_text(encoding="utf-8"))
        statuses = {Path(result["source"]).name: result["status"] for result in plan["apply_results"]}
        self.assertEqual(statuses["Movie_t01.mkv"], "skipped")
        self.assertEqual(statuses["Movie_t02.mkv"], "published")
        self.assertTrue((self.incoming / "Show" / "Disc1" / "Movie_t01.mkv").exists())

    def test_cli_apply_suffix_policy(self):
        self.write_media("Show/Disc1/Movie_t01.mkv", 46)
        self.write_media("Show/Disc1/Movie_t02.mkv", 45)
        metadata = self.two_episode_metadata()
        existing = self.library / "Show" / "Season 01" / "Show S01E01 - Pilot.mkv"
        existing.parent.mkdir(parents=True, exist_ok=True)
        existing.write_bytes(b"do-not-touch")
        output = self.root / "plan-suffix.json"
        self.run_cli(
            "--input",
            str(self.incoming),
            "--output",
            str(output),
            "--metadata",
            str(metadata),
            "--arm-only",
            "--library-root",
            str(self.library),
            "--probe-bin",
            self.probe_bin,
            "--probe-timeout",
            "10",
            "--show",
            "Show",
            "--apply",
            "--on-conflict",
            "suffix",
        )
        self.assertEqual(existing.read_bytes(), b"do-not-touch")
        self.assertTrue((self.library / "Show" / "Season 01" / "Show S01E01 - Pilot (1).mkv").exists())

    def test_cli_reports_errors(self):
        completed = self.run_cli(
            "--input", str(self.root / "absent"), "--output", str(self.root / "x.json"), expect=2
        )
        self.assertIn("matcher failed", completed.stderr)

    def test_cli_total_timeout_exit_code(self):
        self.write_media("Show/Disc1/Movie_t01.mkv", probe="slow:2")
        completed = self.run_cli(
            "--input",
            str(self.incoming),
            "--output",
            str(self.root / "timeout.json"),
            "--metadata",
            str(self.two_episode_metadata()),
            "--probe-bin",
            self.probe_bin,
            "--total-timeout",
            "0.001",
            expect=3,
        )
        self.assertIn("timed out", completed.stderr)

    def test_path_context_supplies_the_season_and_year(self):
        season_two = self.incoming / "Show (2020)" / "Season 02"
        media = self.write_media("Show (2020)/Season 02/Movie_t01.mkv", 46)
        metadata = self.write_metadata(
            {
                "show": "Show",
                "episodes": [
                    {"number": 1, "title": "Pilot", "runtime": 46},
                    {"number": 2, "title": "Second", "runtime": 45},
                ],
            }
        )
        os.environ.update(self.env())
        try:
            plan = matcher.build_plan(
                self.options(
                    input=str(season_two),
                    season=None,
                    metadata=str(metadata),
                    path_context=["Show (2020)"],
                )
            )
        finally:
            for key in ("FAKE_FFPROBE_MAP", "FAKE_FFPROBE_ARGS"):
                os.environ.pop(key, None)
        self.assertEqual(plan["season"], 2)
        self.assertEqual(plan["year"], 2020)
        self.assertFalse(any("planning season 1" in warning for warning in plan["warnings"]))
        target = Path(plan["entries"][0]["target"])
        self.assertEqual(target.parent, self.library / "Show (2020)" / "Season 02")
        self.assertEqual(plan["entries"][0]["status"], "matched")
        self.assertEqual(plan["entries"][0]["episode"], 1)
        self.assertEqual(media.name, "Movie_t01.mkv")

    def test_input_root_name_supplies_the_year(self):
        show_folder = self.incoming / "Show (2020)"
        self.write_media("Show (2020)/Movie_t01.mkv", 46)
        os.environ.update(self.env())
        try:
            plan = matcher.build_plan(
                self.options(input=str(show_folder), season=None, metadata=str(self.two_episode_metadata()))
            )
        finally:
            for key in ("FAKE_FFPROBE_MAP", "FAKE_FFPROBE_ARGS"):
                os.environ.pop(key, None)
        self.assertEqual(plan["year"], 2020)
        self.assertEqual(Path(plan["entries"][0]["target"]).parent.parent.name, "Show (2020)")

    def test_metadata_year_fills_in_a_missing_path_year(self):
        self.write_media("Show/Disc1/Movie_t01.mkv", 46)
        metadata = self.write_metadata(
            {
                "show": "Show",
                "season": 1,
                "year": 1999,
                "episodes": [{"number": 1, "title": "Pilot", "runtime": 46}],
            }
        )
        os.environ.update(self.env())
        try:
            plan = matcher.build_plan(self.options(metadata=str(metadata), year=None))
        finally:
            for key in ("FAKE_FFPROBE_MAP", "FAKE_FFPROBE_ARGS"):
                os.environ.pop(key, None)
        self.assertEqual(plan["year"], 1999)
        self.assertEqual(Path(plan["entries"][0]["target"]).parent.parent.name, "Show (1999)")

    def test_tvmaze_year_comes_from_the_premiered_date(self):
        payload = {
            "name": "Show",
            "premiered": "2019-05-06",
            "_embedded": {"episodes": [{"number": 1, "season": 1, "name": "Pilot", "runtime": 46}]},
        }
        converted = matcher.tvmaze_payload_to_metadata(payload, 1, "Show")
        self.assertEqual(converted["year"], 2019)
        self.assertEqual(matcher.metadata_from_payload(converted, 1, "tvmaze").year, 2019)

    def test_defaulting_the_season_warns(self):
        self.write_media("Show/Disc1/Movie_t01.mkv", 46)
        metadata = self.write_metadata(
            {
                "show": "Show",
                "episodes": [{"number": 1, "title": "Pilot", "runtime": 46}],
            }
        )
        os.environ.update(self.env())
        try:
            plan = matcher.build_plan(self.options(season=None, metadata=str(metadata)))
        finally:
            for key in ("FAKE_FFPROBE_MAP", "FAKE_FFPROBE_ARGS"):
                os.environ.pop(key, None)
        self.assertEqual(plan["season"], 1)
        self.assertTrue(any("planning season 1" in warning for warning in plan["warnings"]))

    def test_in_place_mode_renames_beside_the_source(self):
        media = self.write_media("Show/Disc1/Movie_t01.mkv", 46)
        metadata = self.two_episode_metadata()
        output = self.root / "plan-in-place.json"
        self.run_cli(
            "--input",
            str(self.incoming),
            "--output",
            str(output),
            "--metadata",
            str(metadata),
            "--arm-only",
            "--show",
            "Show",
            "--probe-bin",
            self.probe_bin,
            "--output-mode",
            "in_place",
        )
        plan = json.loads(output.read_text(encoding="utf-8"))
        target = Path(plan["entries"][0]["target"])
        self.assertEqual(target.parent, media.parent)
        self.assertEqual(target.name, "Show S01E01 - Pilot.mkv")


if __name__ == "__main__":
    unittest.main()
