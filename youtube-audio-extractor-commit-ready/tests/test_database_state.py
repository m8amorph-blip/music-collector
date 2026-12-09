import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from database.state import StateDatabase


class StateDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.sqlite3"
        self.db = StateDatabase(self.path)

    def test_initialization_is_idempotent_and_durable(self):
        self.db.initialize()
        self.db.initialize()
        with closing(sqlite3.connect(self.path)) as connection:
            tables = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertTrue({"users", "approvals", "download_jobs", "activity_logs", "telegram_audio_cache"}.issubset(tables))
            self.assertEqual(mode.lower(), "wal")

    def test_unapproved_records_cannot_enter_download_queue(self):
        self.db.initialize()
        self.db.register_user(1001, "Family member")
        self.db.register_user(1001, "Updated name")
        first_approval = self.db.create_approval("record-1", 1001)
        self.assertEqual(self.db.create_approval("record-1", 1001), first_approval)
        with self.assertRaises(ValueError):
            self.db.create_download_job("record-1", 1001)
        self.db.record_activity("requested", user_id=1001, record_id="record-1")
        self.db.cache_telegram_audio("record-1", "navidrome-1", "tg-file-1")
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM users").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT count(*) FROM approvals").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT count(*) FROM download_jobs").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT display_name FROM users WHERE telegram_user_id=?", ("1001",)).fetchone()[0], "Updated name")

    def test_approval_and_job_transitions_persist(self):
        self.db.initialize()
        self.db.register_user(7, "admin", role="admin", authorized=True)
        approval = self.db.create_approval("song-a", 7)
        self.assertTrue(self.db.decide_approval(approval, 7, True))
        self.assertFalse(self.db.decide_approval(approval, 7, False))
        with self.assertRaises(ValueError):
            self.db.create_download_job("song-a", 7)
        with closing(sqlite3.connect(self.path)) as connection:
            count = connection.execute("SELECT count(*) FROM download_jobs").fetchone()[0]
            self.assertEqual(count, 0)

    def test_parameterized_values_are_stored_as_data(self):
        self.db.initialize()
        hostile_id = "1'); DROP TABLE users; --"
        self.db.register_user(hostile_id, "Name")
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM users").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
