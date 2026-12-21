import os
import tempfile
import unittest
from pathlib import Path

from app import scanner


def write(path, content=b"data", mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


class TitlePatternTests(unittest.TestCase):
    def test_matches_arm_suffixes_case_insensitively(self):
        for name in (
            "Movie_t00.mkv",
            "Movie_t1.mkv",
            "Movie_t01.MKV",
            "Movie_t999.mp4",
            "Movie_t12.m4v",
            "Movie_t7.ts",
            "Show.Name.2020_t02.mkv",
        ):
            self.assertTrue(scanner.is_arm_title(name), name)

    def test_rejects_partial_and_foreign_suffixes(self):
        for name in (
            "Movie_t01.mkv.part",
            "Movie_t01.mkv.tmp",
            "Movie_t1000.mkv",
            "Movie_t01.avi",
            "Movie_t01",
            "Movie_txx.mkv",
            "notes.txt",
        ):
            self.assertFalse(scanner.is_arm_title(name), name)

    def test_pattern_text_is_shared_contract(self):
        self.assertEqual(scanner.ARM_TITLE_PATTERN.pattern, r"_t\d{1,3}\.(?:mkv|mp4|m4v|ts)$")
        self.assertTrue(scanner.ARM_TITLE_PATTERN.flags & 2)


class ScanTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_fingerprint_is_recursive_and_tracks_size_and_mtime(self):
        write(self.root / "Disc1" / "Movie_t01.mkv", b"one")
        write(self.root / "Disc1" / "Movie_t02.mkv", b"two")
        first = scanner.scan(self.root)
        self.assertEqual(len(first.titles), 2)
        self.assertTrue(all(entry.relative_path.startswith("Disc1/") for entry in first.titles))
        self.assertEqual(
            set(first.title_directories), {str(self.root / "Disc1")}
        )

        write(self.root / "Disc1" / "Movie_t02.mkv", b"two-changed")
        second = scanner.scan(self.root)
        self.assertNotEqual(first.fingerprint, second.fingerprint)

        os.utime(self.root / "Disc1" / "Movie_t02.mkv", (1_000_000, 1_000_000))
        third = scanner.scan(self.root)
        self.assertNotEqual(second.fingerprint, third.fingerprint)

    def test_ignored_directories_and_symlinks_are_skipped(self):
        write(self.root / "Disc1" / "Movie_t01.mkv")
        write(self.root / ".Trash" / "Movie_t02.mkv")
        write(self.root / "@eaDir" / "Movie_t03.mkv")
        write(self.root / "#recycle" / "Movie_t04.mkv")
        write(self.root / "lost+found" / "Movie_t05.mkv")
        write(self.root / ".hidden" / "Movie_t06.mkv")
        write(self.root / "notes.txt")
        outside = Path(self._tmp.name).parent / f"outside-{os.getpid()}"
        outside.mkdir(exist_ok=True)
        try:
            write(outside / "Movie_t09.mkv")
            os.symlink(outside, self.root / "linked")
            os.symlink(outside / "Movie_t09.mkv", self.root / "Movie_t10.mkv")
            snapshot = scanner.scan(self.root)
            names = [Path(entry.relative_path).name for entry in snapshot.titles]
            self.assertEqual(names, ["Movie_t01.mkv"])
        finally:
            for item in outside.iterdir():
                item.unlink()
            outside.rmdir()

    def test_settle_time_uses_newest_recursive_title(self):
        old = write(self.root / "Disc1" / "Movie_t01.mkv")
        os.utime(old, (1_000, 1_000))
        nested = write(self.root / "Disc1" / "Extras" / "Movie_t02.mkv")
        os.utime(nested, (2_000, 2_000))
        snapshot = scanner.scan(self.root)
        self.assertEqual(snapshot.newest_mtime_ns, nested.stat().st_mtime_ns)
        self.assertGreater(snapshot.newest_mtime_ns, old.stat().st_mtime_ns)

    def test_title_roots_stop_at_highest_title_directory(self):
        write(self.root / "Show" / "Disc1" / "Movie_t01.mkv")
        write(self.root / "Show" / "Disc1" / "Sub" / "Movie_t02.mkv")
        write(self.root / "Show" / "Disc2" / "Movie_t01.mkv")
        write(self.root / "Empty" / "notes.txt")
        roots = scanner.title_roots(self.root)
        self.assertEqual(
            roots,
            [self.root / "Show" / "Disc1", self.root / "Show" / "Disc2"],
        )
        self.assertNotIn(self.root / "Show" / "Disc1" / "Sub", roots)

    def test_title_root_can_be_the_scanned_root(self):
        write(self.root / "Movie_t01.mkv")
        self.assertEqual(scanner.title_roots(self.root), [self.root])

    def test_fingerprint_includes_files_that_would_fail_probing(self):
        broken = write(self.root / "Movie_t01.mkv", b"")
        self.assertEqual(broken.stat().st_size, 0)
        snapshot = scanner.scan(self.root)
        self.assertEqual(len(snapshot.titles), 1)
        self.assertNotEqual(snapshot.fingerprint, "")

    def test_scan_of_missing_directory_is_empty(self):
        snapshot = scanner.scan(self.root / "absent")
        self.assertFalse(snapshot.has_titles)
        self.assertEqual(snapshot.titles, ())
        self.assertEqual(snapshot.newest_mtime_ns, 0)


class StabilityTrackerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.tracker = scanner.StabilityTracker()

    def tearDown(self):
        self._tmp.cleanup()

    def test_requires_settle_window_and_consecutive_scans(self):
        path = write(self.root / "Movie_t01.mkv")
        mtime = path.stat().st_mtime
        snapshot = scanner.scan(self.root)

        self.assertFalse(self.tracker.observe(self.root, snapshot, 120, 3, now=mtime + 500))
        self.assertEqual(self.tracker.count(self.root), 1)
        self.assertFalse(self.tracker.observe(self.root, snapshot, 120, 3, now=mtime + 501))
        self.assertEqual(self.tracker.count(self.root), 2)
        self.assertTrue(self.tracker.observe(self.root, snapshot, 120, 3, now=mtime + 502))
        self.assertEqual(self.tracker.count(self.root), 3)

    def test_settle_window_is_enforced_even_after_enough_scans(self):
        path = write(self.root / "Movie_t01.mkv")
        mtime = path.stat().st_mtime
        snapshot = scanner.scan(self.root)
        for _ in range(5):
            self.assertFalse(self.tracker.observe(self.root, snapshot, 600, 1, now=mtime + 10))
        self.assertTrue(self.tracker.observe(self.root, snapshot, 600, 1, now=mtime + 700))

    def test_changed_fingerprint_restarts_the_count(self):
        path = write(self.root / "Movie_t01.mkv")
        mtime = path.stat().st_mtime
        first = scanner.scan(self.root)
        for _ in range(3):
            self.tracker.observe(self.root, first, 0, 3, now=mtime + 100)
        self.assertEqual(self.tracker.count(self.root), 3)

        write(self.root / "Movie_t02.mkv")
        second = scanner.scan(self.root)
        self.assertFalse(self.tracker.observe(self.root, second, 0, 3, now=mtime + 200))
        self.assertEqual(self.tracker.count(self.root), 1)

    def test_loops_keep_state_between_observations(self):
        path = write(self.root / "Movie_t01.mkv")
        mtime = path.stat().st_mtime
        snapshot = scanner.scan(self.root)
        for expected in (1, 2):
            self.tracker.observe(self.root, snapshot, 0, 5, now=mtime)
            self.assertEqual(self.tracker.count(self.root), expected)
        self.tracker.reset()
        self.assertEqual(self.tracker.count(self.root), 0)

    def test_empty_snapshot_never_settles(self):
        snapshot = scanner.scan(self.root)
        self.assertFalse(self.tracker.observe(self.root, snapshot, 0, 1, now=10 ** 9))
        self.assertEqual(self.tracker.count(self.root), 0)

    def test_forget_clears_one_root(self):
        write(self.root / "Movie_t01.mkv")
        snapshot = scanner.scan(self.root)
        self.tracker.observe(self.root, snapshot, 0, 1, now=0)
        self.tracker.forget(self.root)
        self.assertEqual(self.tracker.count(self.root), 0)


if __name__ == "__main__":
    unittest.main()
