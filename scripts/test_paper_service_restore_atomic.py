"""Offline recovery publication checks using disposable SQLite files."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from scripts import run_paper_service_dr_exercise as dr


class AtomicRestoreTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.backup = Path(root) / "backup.sqlite3"
        self.target = Path(root) / "restored.sqlite3"
        with closing(sqlite3.connect(self.backup)) as connection:
            connection.execute("CREATE TABLE sample (id INTEGER)")
        self.digest = dr.digest(self.backup)

    def test_short_copy_is_not_published(self):
        def short_copy(source, destination):
            destination.write(source.read(100))

        with patch.object(dr.shutil, "copyfileobj", side_effect=short_copy):
            with self.assertRaisesRegex(ValueError, "restore_copy_digest_mismatch"):
                dr.restore_backup(self.backup, self.target, self.digest)
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.target.parent.iterdir()), [self.backup])

    def test_interrupted_copy_is_not_published(self):
        def interrupted_copy(source, destination):
            destination.write(source.read(100))
            raise OSError("simulated disk failure")

        with patch.object(dr.shutil, "copyfileobj", side_effect=interrupted_copy):
            with self.assertRaisesRegex(OSError, "simulated disk failure"):
                dr.restore_backup(self.backup, self.target, self.digest)
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.target.parent.iterdir()), [self.backup])

    def test_valid_copy_is_published_only_after_validation_and_cannot_overwrite(self):
        dr.restore_backup(self.backup, self.target, self.digest)
        self.assertEqual(dr.digest(self.target), self.digest)
        self.assertEqual(set(self.target.parent.iterdir()), {self.backup, self.target})
        with self.assertRaises(FileExistsError):
            dr.restore_backup(self.backup, self.target, self.digest)
        self.assertEqual(dr.digest(self.target), self.digest)


if __name__ == "__main__":
    unittest.main()
