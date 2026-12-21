import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import apply


def write(path, content=b"payload"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


class MoveTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.incoming = self.root / "incoming"
        self.library = self.root / "library"
        self.incoming.mkdir()
        self.library.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_move_publishes_and_removes_source(self):
        source = write(self.incoming / "Movie_t01.mkv", b"episode")
        target = self.library / "Show" / "Season 01" / "Show S01E01 - Pilot.mkv"
        result = apply.move_file(source, target, source_root=self.incoming, target_root=self.library)
        self.assertEqual(result.status, apply.PUBLISHED)
        self.assertEqual(target.read_bytes(), b"episode")
        self.assertFalse(source.exists())
        self.assertEqual(result.target, str(target))

    def test_existing_target_is_never_overwritten(self):
        source = write(self.incoming / "Movie_t01.mkv", b"new")
        target = write(self.library / "Show S01E01 - Pilot.mkv", b"original")
        result = apply.move_file(source, target, on_conflict="skip")
        self.assertEqual(result.status, apply.SKIPPED)
        self.assertEqual(target.read_bytes(), b"original")
        self.assertTrue(source.exists())
        self.assertEqual(source.read_bytes(), b"new")

    def test_suffix_policy_allocates_a_free_name(self):
        source = write(self.incoming / "Movie_t01.mkv", b"new")
        target = write(self.library / "Show S01E01 - Pilot.mkv", b"original")
        write(self.library / "Show S01E01 - Pilot (1).mkv", b"first")
        result = apply.move_file(source, target, on_conflict="suffix")
        self.assertEqual(result.status, apply.PUBLISHED)
        self.assertTrue(result.suffixed)
        self.assertEqual(Path(result.target).name, "Show S01E01 - Pilot (2).mkv")
        self.assertEqual(target.read_bytes(), b"original")
        self.assertEqual(Path(result.target).read_bytes(), b"new")
        self.assertFalse(source.exists())

    def test_unknown_conflict_policy_is_rejected(self):
        source = write(self.incoming / "Movie_t01.mkv")
        with self.assertRaises(apply.ApplyError):
            apply.move_file(source, self.library / "x.mkv", on_conflict="overwrite")

    def test_source_symlink_is_rejected(self):
        real = write(self.incoming / "real.mkv", b"data")
        link = self.incoming / "Movie_t01.mkv"
        os.symlink(real, link)
        result = apply.move_file(link, self.library / "Show S01E01.mkv")
        self.assertEqual(result.status, apply.FAILED)
        self.assertIn("symlink", result.message)
        self.assertTrue(real.exists())

    def test_target_symlink_is_rejected(self):
        source = write(self.incoming / "Movie_t01.mkv", b"data")
        outside = write(self.root / "outside.mkv", b"keep")
        link = self.library / "Show S01E01.mkv"
        os.symlink(outside, link)
        result = apply.move_file(source, link)
        self.assertEqual(result.status, apply.FAILED)
        self.assertEqual(outside.read_bytes(), b"keep")
        self.assertTrue(source.exists())

    def test_source_root_is_enforced(self):
        outside = write(self.root / "elsewhere" / "Movie_t01.mkv")
        result = apply.move_file(outside, self.library / "x.mkv", source_root=self.incoming)
        self.assertEqual(result.status, apply.FAILED)
        self.assertIn("escapes root", result.message)
        self.assertTrue(outside.exists())

    def test_target_root_is_enforced(self):
        source = write(self.incoming / "Movie_t01.mkv")
        result = apply.move_file(source, self.root / "outside" / "x.mkv", target_root=self.library)
        self.assertEqual(result.status, apply.FAILED)
        self.assertTrue(source.exists())

    def test_target_root_escape_through_symlink_is_rejected(self):
        source = write(self.incoming / "Movie_t01.mkv")
        outside = self.root / "outside"
        outside.mkdir()
        os.symlink(outside, self.library / "alias")
        result = apply.move_file(source, self.library / "alias" / "x.mkv", target_root=self.library)
        self.assertEqual(result.status, apply.FAILED)
        self.assertFalse((outside / "x.mkv").exists())

    def test_missing_source_fails(self):
        result = apply.move_file(self.incoming / "absent_t01.mkv", self.library / "x.mkv")
        self.assertEqual(result.status, apply.FAILED)

    def test_cleanup_failure_keeps_evidence(self):
        source = write(self.incoming / "Movie_t01.mkv", b"episode")
        target = self.library / "Show S01E01 - Pilot.mkv"
        real_unlink = apply._unlink

        def failing_unlink(path):
            if Path(path) == source:
                raise OSError("simulated unlink failure")
            return real_unlink(path)

        with mock.patch.object(apply, "_unlink", side_effect=failing_unlink):
            result = apply.move_file(source, target)
        self.assertEqual(result.status, apply.CLEANUP_FAILED)
        self.assertTrue(source.exists())
        self.assertEqual(target.read_bytes(), b"episode")
        self.assertTrue(result.needs_review)
        self.assertEqual(apply.reconcile_paths(source, target), apply.CLEANUP_FAILED)


class CopyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.incoming = self.root / "incoming"
        self.incoming.mkdir()
        shm = Path("/dev/shm")
        self.cross_tmp = None
        if shm.is_dir() and os.access(shm, os.W_OK) and shm.stat().st_dev != self.incoming.stat().st_dev:
            self.cross_tmp = tempfile.TemporaryDirectory(dir=shm)
            self.library = Path(self.cross_tmp.name) / "library"
        else:
            self.library = self.root / "library"
        self.library.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()
        if self.cross_tmp is not None:
            self.cross_tmp.cleanup()

    def test_hash_mismatch_aborts_without_publishing(self):
        source = write(self.incoming / "Movie_t01.mkv", b"episode")
        target = self.library / "Show S01E01 - Pilot.mkv"
        calls = {"count": 0}

        def flaky_sha256(path):
            calls["count"] += 1
            return "a" * 64 if calls["count"] == 1 else "b" * 64

        with mock.patch.object(apply, "same_device", return_value=False), mock.patch.object(
            apply, "_sha256_file", side_effect=flaky_sha256
        ):
            result = apply.move_file(source, target)
        self.assertEqual(result.status, apply.FAILED)
        self.assertIn("checksum mismatch", result.message)
        self.assertTrue(source.exists())
        self.assertFalse(target.exists())
        self.assertEqual([p.name for p in self.library.iterdir()], [])

    def test_source_change_during_copy_aborts(self):
        source = write(self.incoming / "Movie_t01.mkv", b"episode")
        target = self.library / "Show S01E01 - Pilot.mkv"

        real_copy = apply._copy_bytes

        def copy_then_touch(src, tmp):
            real_copy(src, tmp)
            os.utime(src, (1, 1))

        with mock.patch.object(apply, "same_device", return_value=False), mock.patch.object(
            apply, "_copy_bytes", side_effect=copy_then_touch
        ):
            result = apply.move_file(source, target)
        self.assertEqual(result.status, apply.FAILED)
        self.assertIn("source changed", result.message)
        self.assertFalse(target.exists())

    def test_cross_device_copy_verifies_hash(self):
        if self.cross_tmp is None:
            self.skipTest("no second filesystem available for a cross-device copy")
        source = write(self.incoming / "Movie_t01.mkv", b"episode" * 4096)
        target = self.library / "Show" / "Season 01" / "Show S01E01 - Pilot.mkv"
        result = apply.move_file(source, target)
        self.assertEqual(result.status, apply.PUBLISHED)
        self.assertEqual(result.method, "copy")
        self.assertEqual(target.read_bytes(), b"episode" * 4096)
        self.assertFalse(source.exists())
        leftovers = [p.name for p in target.parent.iterdir() if p.name.startswith(".")]
        self.assertEqual(leftovers, [])


class UndoTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_undo_restores_original_path(self):
        original = self.root / "incoming" / "Movie_t01.mkv"
        current = write(self.root / "library" / "Show S01E01 - Pilot.mkv", b"episode")
        result = apply.undo_move(original, current)
        self.assertEqual(result.status, apply.PUBLISHED)
        self.assertEqual(original.read_bytes(), b"episode")
        self.assertFalse(current.exists())

    def test_undo_is_idempotent_when_already_restored(self):
        original = write(self.root / "incoming" / "Movie_t01.mkv", b"episode")
        current = self.root / "library" / "Show S01E01 - Pilot.mkv"
        result = apply.undo_move(original, current)
        self.assertEqual(result.status, apply.ALREADY_RESTORED)
        self.assertTrue(result.ok)
        self.assertTrue(original.exists())

    def test_undo_never_removes_duplicates(self):
        original = write(self.root / "incoming" / "Movie_t01.mkv", b"original")
        current = write(self.root / "library" / "Show S01E01 - Pilot.mkv", b"renamed")
        result = apply.undo_move(original, current)
        self.assertEqual(result.status, apply.AMBIGUOUS)
        self.assertTrue(original.exists())
        self.assertTrue(current.exists())
        self.assertEqual(original.read_bytes(), b"original")
        self.assertEqual(current.read_bytes(), b"renamed")

    def test_undo_with_nothing_left_fails(self):
        result = apply.undo_move(self.root / "a.mkv", self.root / "b.mkv")
        self.assertEqual(result.status, apply.FAILED)


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_published(self):
        write(self.root / "target.mkv")
        self.assertEqual(apply.reconcile_paths(self.root / "source.mkv", self.root / "target.mkv"), apply.PUBLISHED)

    def test_not_published(self):
        write(self.root / "source.mkv")
        self.assertEqual(
            apply.reconcile_paths(self.root / "source.mkv", self.root / "target.mkv"), apply.NOT_PUBLISHED
        )

    def test_cleanup_failed(self):
        write(self.root / "source.mkv")
        write(self.root / "target.mkv")
        self.assertEqual(
            apply.reconcile_paths(self.root / "source.mkv", self.root / "target.mkv"), apply.CLEANUP_FAILED
        )

    def test_failed(self):
        self.assertEqual(apply.reconcile_paths(self.root / "source.mkv", self.root / "target.mkv"), apply.FAILED)


if __name__ == "__main__":
    unittest.main()
