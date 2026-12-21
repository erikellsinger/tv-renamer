import tempfile
import unittest
from pathlib import Path

from app import apply as apply_module
from app import db as db_module
from app import worker


class RecoveryTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.db = db_module.Database(self.state / "renamer.sqlite3")
        self.db.connect()
        self.source_root = self.root / "incoming"
        self.library = self.root / "library"
        self.source_root.mkdir()
        self.library.mkdir()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def job(self, status="applying", run=1, source=None):
        job = self.db.create_job(str(source or self.source_root / "Show" / "Disc1"), "", )
        self.db.update_job(job["id"], status=status, run=run)
        return self.db.get_job(job["id"])

    def file_row(self, job_id, source):
        rows = self.db.replace_files(
            job_id,
            [{"source_path": str(source), "filename": Path(source).name, "status": "pending"}],
        )
        return rows[0]


class ApplyCrashTests(RecoveryTestCase):
    def test_published_target_is_recorded_and_job_returns_to_approved(self):
        job = self.job()
        source = self.source_root / "Movie_t01.mkv"
        target = self.library / "Show S01E01 - Pilot.mkv"
        target.write_bytes(b"moved")
        record = self.file_row(job["id"], source)
        action_id = self.db.journal_action(
            job["id"], "apply", source, target, file_id=record["id"], status="moving", run=1
        )

        notes = worker.recover(self.db)

        action = self.db.get_action(action_id)
        self.assertEqual(action["status"], "published")
        self.assertEqual(self.db.get_file(record["id"])["status"], "moved")
        self.assertEqual(self.db.get_job(job["id"])["status"], "approved")
        self.assertTrue(any(note[2] == "approved" for note in notes))

    def test_unpublished_operation_stays_retryable(self):
        job = self.job()
        source = self.source_root / "Movie_t01.mkv"
        source.write_bytes(b"still here")
        target = self.library / "Show S01E01 - Pilot.mkv"
        record = self.file_row(job["id"], source)
        action_id = self.db.journal_action(
            job["id"], "apply", source, target, file_id=record["id"], status="copying", run=1
        )

        worker.recover(self.db)

        self.assertEqual(self.db.get_action(action_id)["status"], "interrupted")
        self.assertEqual(self.db.get_job(job["id"])["status"], "approved")
        self.assertTrue(source.exists())
        self.assertFalse(target.exists())

    def test_both_paths_present_requires_review_and_deletes_nothing(self):
        job = self.job()
        source = self.source_root / "Movie_t01.mkv"
        source.write_bytes(b"source copy")
        target = self.library / "Show S01E01 - Pilot.mkv"
        target.write_bytes(b"target copy")
        record = self.file_row(job["id"], source)
        action_id = self.db.journal_action(
            job["id"], "apply", source, target, file_id=record["id"], status="moving", run=1
        )

        notes = worker.recover(self.db)

        self.assertEqual(self.db.get_action(action_id)["status"], "cleanup_failed")
        self.assertTrue(source.exists())
        self.assertTrue(target.exists())
        self.assertEqual(source.read_bytes(), b"source copy")
        self.assertEqual(target.read_bytes(), b"target copy")
        self.assertEqual(self.db.get_job(job["id"])["status"], "applying")
        self.assertTrue(any("needs review" in note[3] for note in notes))

    def test_missing_both_paths_marks_failed(self):
        job = self.job()
        source = self.source_root / "absent.mkv"
        target = self.library / "absent-target.mkv"
        record = self.file_row(job["id"], source)
        action_id = self.db.journal_action(
            job["id"], "apply", source, target, file_id=record["id"], status="moving", run=1
        )
        worker.recover(self.db)
        self.assertEqual(self.db.get_action(action_id)["status"], "failed")
        self.assertFalse(source.exists())
        self.assertFalse(target.exists())

    def test_probing_returns_to_new(self):
        job = self.job(status="probing")
        worker.recover(self.db)
        self.assertEqual(self.db.get_job(job["id"])["status"], "new")


class UndoCrashTests(RecoveryTestCase):
    def test_restored_original_is_published(self):
        job = self.job(status="undoing")
        original = self.source_root / "Movie_t01.mkv"
        original.write_bytes(b"restored")
        current = self.library / "Show S01E01 - Pilot.mkv"
        record = self.file_row(job["id"], original)
        action_id = self.db.journal_action(
            job["id"], "undo", current, original, file_id=record["id"], status="moving", run=1
        )

        worker.recover(self.db)

        self.assertEqual(self.db.get_action(action_id)["status"], "published")
        self.assertEqual(self.db.get_file(record["id"])["status"], "undone")
        self.assertEqual(self.db.get_job(job["id"])["status"], "undo_requested")

    def test_pending_undo_is_reinterrupted(self):
        job = self.job(status="undoing")
        original = self.source_root / "Movie_t01.mkv"
        current = self.library / "Show S01E01 - Pilot.mkv"
        current.write_bytes(b"renamed")
        record = self.file_row(job["id"], original)
        action_id = self.db.journal_action(
            job["id"], "undo", current, original, file_id=record["id"], status="moving", run=1
        )

        worker.recover(self.db)

        self.assertEqual(self.db.get_action(action_id)["status"], "interrupted")
        self.assertTrue(current.exists())
        self.assertFalse(original.exists())
        self.assertEqual(self.db.get_job(job["id"])["status"], "undo_requested")

    def test_ambiguous_undo_keeps_both_files(self):
        job = self.job(status="undoing")
        original = self.source_root / "Movie_t01.mkv"
        original.write_bytes(b"original")
        current = self.library / "Show S01E01 - Pilot.mkv"
        current.write_bytes(b"renamed")
        self.file_row(job["id"], original)
        worker.recover(self.db)
        self.assertTrue(original.exists())
        self.assertTrue(current.exists())


class LegacyRowTests(RecoveryTestCase):
    def test_job_without_actions_returns_to_approved(self):
        job = self.job(status="applying")
        worker.recover(self.db)
        self.assertEqual(self.db.get_job(job["id"])["status"], "approved")

    def test_legacy_row_with_identical_paths_is_never_deleted(self):
        job = self.job()
        source = self.source_root / "Movie_t01.mkv"
        source.write_bytes(b"payload")
        action_id = self.db.journal_action(job["id"], "apply", source, source, status="moving")
        notes = worker.recover(self.db)
        self.assertEqual(self.db.get_action(action_id)["status"], "cleanup_failed")
        self.assertTrue(source.exists())
        self.assertEqual(source.read_bytes(), b"payload")
        self.assertTrue(any(note[0] == action_id for note in notes))

    def test_unknown_statuses_are_left_alone(self):
        job = self.job(status="legacy-state")
        worker.recover(self.db)
        self.assertEqual(self.db.get_job(job["id"])["status"], "legacy-state")

    def test_completed_action_is_not_reconciled_again(self):
        job = self.job(status="approved")
        source = self.source_root / "Movie_t01.mkv"
        target = self.library / "Show S01E01 - Pilot.mkv"
        target.write_bytes(b"published")
        action_id = self.db.journal_action(job["id"], "apply", source, target, status="published")
        worker.recover(self.db)
        action = self.db.get_action(action_id)
        self.assertEqual(action["status"], "published")
        self.assertIsNone(action["message"])

    def test_recovery_is_idempotent(self):
        job = self.job()
        source = self.source_root / "Movie_t01.mkv"
        target = self.library / "Show S01E01 - Pilot.mkv"
        target.write_bytes(b"published")
        self.db.journal_action(job["id"], "apply", source, target, status="moving")
        worker.recover(self.db)
        first = self.db.get_job(job["id"])["status"]
        worker.recover(self.db)
        self.assertEqual(self.db.get_job(job["id"])["status"], first)


class ReconcileEvidenceTests(RecoveryTestCase):
    def test_evidence_matrix(self):
        source = self.root / "a.mkv"
        target = self.root / "b.mkv"
        source.write_bytes(b"a")
        self.assertEqual(apply_module.reconcile_paths(source, target), "not_published")
        target.write_bytes(b"b")
        self.assertEqual(apply_module.reconcile_paths(source, target), "cleanup_failed")
        source.unlink()
        self.assertEqual(apply_module.reconcile_paths(source, target), "published")
        target.unlink()
        self.assertEqual(apply_module.reconcile_paths(source, target), "failed")


if __name__ == "__main__":
    unittest.main()
