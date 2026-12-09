import asyncio
import csv
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from database.state import StateDatabase
from downloader.youtube import DownloadFailedError, VideoInfo, VideoUnavailableError
from services.configuration import get_settings
from services.csv_repository import CSVRepository, EXPECTED_HEADERS, RECORD_ID_HEADER
from services.download_worker import DownloadWorker
from services.telegram_download_handlers import downloads_command, downloadstatus_command
from services.youtube_discovery import VideoResult


VIDEO_ID = "ph6video001"
VIDEO_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"
VIDEO = VideoResult("Worker Song", "Worker Artist", VIDEO_ID, VIDEO_URL)


class DownloadWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "state.sqlite3"
        self.db = StateDatabase(self.db_path)
        self.db.initialize()
        self.db.ensure_authorized_user(77, "family")
        self.csv_path = self.root / "master.csv"
        self.headers = (*EXPECTED_HEADERS, RECORD_ID_HEADER)
        with self.csv_path.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=self.headers)
            writer.writeheader()
        self.repo = CSVRepository(self.csv_path)
        self.record_id = self._approved_record()
        self.settings = get_settings(
            env_file=self.root / "missing.env", environ={}, project_root=self.root
        )
        self.worker = DownloadWorker(
            self.settings, self.db, self.repo, poll_interval=0.01,
            retry_base_seconds=0, worker_id="worker-a",
        )

    def _approved_record(self):
        selection = self.db.create_youtube_selections(77, "search", [VIDEO])[0]
        self.assertEqual(self.db.select_youtube_result(selection["selection_id"], 77).status, "pending")
        self.assertEqual(self.db.approve_youtube_selection(selection["selection_id"], 77).status, "processing")
        inserted = self.repo.add_youtube_record(
            selection["music_record_id"], VIDEO_ID, VIDEO.title, VIDEO.channel, VIDEO_URL
        )
        self.assertEqual(inserted.status, "inserted")
        self.assertTrue(self.db.complete_youtube_csv_insertion(
            selection["selection_id"], 77, "added", inserted.record_id
        ))
        return selection["music_record_id"]

    def _job(self):
        job = self.db.get_download_job_for_record(self.record_id)
        self.assertIsNotNone(job)
        return job

    def _write_fake_mp3(self, _url, **kwargs):
        output = kwargs["output_path"]
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"mock-mp3")
        return output

    def test_only_explicitly_approved_record_creates_a_job(self):
        selection = self.db.create_youtube_selections(77, "search", [
            VideoResult("Unselected", "Artist", "ph6video002", "https://youtu.be/ph6video002")
        ])[0]
        with self.assertRaises(ValueError):
            self.db.create_approved_download_job(
                selection["music_record_id"], "ph6video002", "https://youtu.be/ph6video002", 77
            )
        self.assertIsNone(self.db.get_download_job_for_record(selection["music_record_id"]))

    def test_approval_creates_one_job_and_video_duplicates_are_rejected(self):
        job = self._job()
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["video_id"], VIDEO_ID)
        self.assertEqual(job["requesting_user_id"], "77")
        duplicate = self.db.create_approved_download_job(
            self.record_id, VIDEO_ID, VIDEO_URL, 77
        )
        self.assertEqual(duplicate, job["job_id"])
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM download_jobs").fetchone()[0], 1)

    def test_claim_is_transactional_and_only_one_worker_owns_job(self):
        first = self.db.claim_download_job("worker-one")
        self.assertIsNotNone(first)
        self.assertEqual(first["attempt_count"], 1)
        self.assertIsNone(self.db.claim_download_job("worker-two"))
        self.assertFalse(self.db.renew_download_lease(first["job_id"], "worker-two"))
        self.assertTrue(self.db.renew_download_lease(first["job_id"], "worker-one"))

    def test_worker_processes_one_job_per_call_and_updates_csv(self):
        with patch("services.download_worker.get_video_info", return_value=VideoInfo(
            VIDEO.title, 120, VIDEO.channel, VIDEO_ID
        )), patch("services.download_worker.run_download", side_effect=self._write_fake_mp3) as run:
            self.assertTrue(asyncio.run(self.worker.process_one()))
            self.assertEqual(run.call_count, 1)
        rows, _ = self.repo.read()
        row = next(r for r in rows if r[RECORD_ID_HEADER] == self.record_id)
        self.assertEqual(row["Download Status"], "Completed")
        self.assertTrue(Path(row["Audio File"]).is_file())
        self.assertEqual(self.db.get_download_job_for_record(self.record_id)["status"], "completed")
        self._approved_record_for_second()
        with patch("services.download_worker.get_video_info", return_value=VideoInfo(
            "Second Song", 120, "Artist", "ph6video002"
        )), patch("services.download_worker.run_download", side_effect=self._write_fake_mp3) as second_run:
            self.assertTrue(asyncio.run(self.worker.process_one()))
            self.assertEqual(second_run.call_count, 1)
        self.assertEqual(self.db.download_job_summary()["completed"], 2)

    def test_telegram_upload_failure_does_not_fail_completed_download(self):
        self.db.set_playlist_mapping("inbox", -100123, 7)
        bot = SimpleNamespace(send_audio=AsyncMock(side_effect=RuntimeError("network failure")))
        self.worker._bot = bot
        with patch("services.download_worker.get_video_info", return_value=VideoInfo(
            VIDEO.title, 120, VIDEO.channel, VIDEO_ID
        )), patch("services.download_worker.run_download", side_effect=self._write_fake_mp3):
            self.assertTrue(asyncio.run(self.worker.process_one()))
        self.assertEqual(self._job()["status"], "completed")
        rows, _ = self.repo.read()
        row = next(r for r in rows if r[RECORD_ID_HEADER] == self.record_id)
        self.assertEqual(row["Download Status"], "Completed")
        with self.db._connection() as connection:
            upload = connection.execute(
                "SELECT upload_status,next_attempt_at FROM telegram_uploads WHERE job_id=?",
                (self._job()["job_id"],),
            ).fetchone()
        self.assertEqual(upload["upload_status"], "failed")
        self.assertIsNotNone(upload["next_attempt_at"])
        bot.send_audio.assert_awaited_once()

    def _approved_record_for_second(self):
        second_video = VideoResult("Second Song", "Artist", "ph6video002", "https://youtu.be/ph6video002")
        selection = self.db.create_youtube_selections(77, "charts", [second_video])[0]
        self.db.select_youtube_result(selection["selection_id"], 77)
        self.db.approve_youtube_selection(selection["selection_id"], 77)
        inserted = self.repo.add_youtube_record(
            selection["music_record_id"], "ph6video002", second_video.title,
            second_video.channel, second_video.url,
        )
        self.db.complete_youtube_csv_insertion(selection["selection_id"], 77, "added", inserted.record_id)

    def test_transient_failure_retries_with_backoff_then_fails_terminally(self):
        self.worker.retry_base_seconds = 60
        with patch("services.download_worker.get_video_info", return_value=VideoInfo(
            VIDEO.title, 120, VIDEO.channel, VIDEO_ID
        )), patch("services.download_worker.run_download", side_effect=DownloadFailedError("timeout")):
            asyncio.run(self.worker.process_one())
            job = self._job()
            self.assertEqual(job["status"], "queued")
            self.assertEqual(job["last_error_category"], "NETWORK_OR_DOWNLOAD")
            self.assertIsNotNone(job["next_retry_at"])
            with closing(sqlite3.connect(self.db_path)) as connection:
                connection.execute("UPDATE download_jobs SET next_retry_at='2000-01-01T00:00:00+00:00'")
                connection.commit()
            asyncio.run(self.worker.process_one())
            with closing(sqlite3.connect(self.db_path)) as connection:
                connection.execute("UPDATE download_jobs SET next_retry_at='2000-01-01T00:00:00+00:00'")
                connection.commit()
            asyncio.run(self.worker.process_one())
        job = self._job()
        self.assertEqual(job["status"], "failed")
        rows, _ = self.repo.read()
        row = next(r for r in rows if r[RECORD_ID_HEADER] == self.record_id)
        self.assertEqual(row["Download Status"], "Failed")

    def test_permanent_video_failure_does_not_retry_and_notifies_owner(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        self.worker._bot = bot
        with patch("services.download_worker.get_video_info", side_effect=VideoUnavailableError("private")):
            asyncio.run(self.worker.process_one())
        job = self._job()
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["last_error_category"], "VIDEO_UNAVAILABLE")
        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.await_args.kwargs["chat_id"], 77)
        self.assertNotIn("private", bot.send_message.await_args.kwargs["text"])

    def test_csv_failure_after_publish_recovers_without_downloading_again(self):
        with patch("services.download_worker.get_video_info", return_value=VideoInfo(
            VIDEO.title, 120, VIDEO.channel, VIDEO_ID
        )), patch("services.download_worker.run_download", side_effect=self._write_fake_mp3) as run, \
             patch.object(self.repo, "update_download_result", side_effect=[OSError("temporary write"), "updated"]), \
             patch("services.download_worker.tag_mp3"):
            asyncio.run(self.worker.process_one())
            self.assertEqual(self._job()["status"], "queued")
            asyncio.run(self.worker.process_one())
        self.assertEqual(run.call_count, 1)
        self.assertEqual(self._job()["status"], "completed")

    def test_interrupted_job_reclaims_lease_and_recovers_published_mp3(self):
        claimed = self.db.claim_download_job("crashed-worker")
        output = self.settings.music_storage_path / "Worker Song.mp3"
        output.parent.mkdir(parents=True, exist_ok=True)
        reserved = self.db.assign_download_output_path(
            claimed["job_id"], "crashed-worker", str(output)
        )
        self.assertEqual(reserved, str(output))
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"already-published")
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                "UPDATE download_jobs SET lease_expires_at='2000-01-01T00:00:00+00:00' WHERE job_id=?",
                (claimed["job_id"],),
            )
            connection.commit()
        with patch("services.download_worker.tag_mp3") as tag, patch("services.download_worker.run_download") as run:
            asyncio.run(self.worker.process_one())
        tag.assert_called_once()
        run.assert_not_called()
        self.assertEqual(self._job()["status"], "completed")

    def test_existing_output_is_not_overwritten(self):
        existing = self.settings.music_storage_path / "Worker Song.mp3"
        existing.parent.mkdir(parents=True, exist_ok=True)
        existing.write_bytes(b"keep-me")
        with patch("services.download_worker.get_video_info", return_value=VideoInfo(
            VIDEO.title, 120, VIDEO.channel, VIDEO_ID
        )), patch("services.download_worker.run_download", side_effect=self._write_fake_mp3):
            asyncio.run(self.worker.process_one())
        self.assertEqual(existing.read_bytes(), b"keep-me")
        rows, _ = self.repo.read()
        row = next(r for r in rows if r[RECORD_ID_HEADER] == self.record_id)
        self.assertNotEqual(row["Audio File"], str(existing))

    def test_completed_csv_record_and_audio_reference_are_left_unchanged(self):
        completed_audio = self.root / "existing completed.mp3"
        completed_audio.write_bytes(b"keep-existing")
        before, _ = self.repo.read()
        expected = before[0].copy()
        expected["Download Status"] = "Completed"
        expected["Audio File"] = str(completed_audio)
        self.assertEqual(self.repo.update_download_result(self.record_id, "Completed", str(completed_audio)), "updated")
        with patch("services.download_worker.run_download") as run:
            self.assertTrue(asyncio.run(self.worker.process_one()))
        run.assert_not_called()
        after, _ = self.repo.read()
        actual = next(row for row in after if row[RECORD_ID_HEADER] == self.record_id)
        self.assertEqual(actual, expected)
        self.assertEqual(completed_audio.read_bytes(), b"keep-existing")
        self.assertEqual(self._job()["status"], "completed")

    def test_queued_url_must_match_the_exact_approved_csv_url(self):
        job = self._job()
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                "UPDATE download_jobs SET video_url=? WHERE job_id=?",
                (f"https://youtu.be/{VIDEO_ID}", job["job_id"]),
            )
            connection.commit()
        with patch("services.download_worker.run_download") as run:
            self.assertFalse(asyncio.run(self.worker.process_one()))
        run.assert_not_called()
        self.assertEqual(self._job()["status"], "queued")

    def test_notification_failure_does_not_change_job_result(self):
        job = self.db.claim_download_job("worker-a")
        self.db.transition_download_job(job["job_id"], "worker-a", "completed")
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("blocked")))
        self.worker._bot = bot
        asyncio.run(self.worker._deliver_notifications())
        self.assertEqual(self._job()["status"], "completed")
        self.assertEqual(self._job()["notification_status"], "failed")

    def test_worker_start_stop_is_idempotent(self):
        async def exercise():
            bot = SimpleNamespace(send_message=AsyncMock())
            with patch.object(self.worker, "process_one", new=AsyncMock(return_value=False)):
                await self.worker.start(bot)
                task = self.worker._task
                await self.worker.start(bot)
                self.assertIs(self.worker._task, task)
                await self.worker.stop()
            self.assertIsNone(self.worker._task)
        asyncio.run(exercise())

    def test_download_commands_authorize_users_and_escape_titles(self):
        message = SimpleNamespace(reply_text=AsyncMock())
        user = SimpleNamespace(id=77)
        context = SimpleNamespace(application=SimpleNamespace(bot_data={
            "telegram_settings": SimpleNamespace(telegram_admin_ids=(), telegram_family_member_ids=(77,)),
            "state_database": self.db,
        }))
        self.db.claim_download_job("worker-a")
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                "UPDATE youtube_discovery_items SET title='<b>Worker & Song</b>' WHERE music_record_id=?",
                (self.record_id,),
            )
            connection.commit()
        asyncio.run(downloads_command(SimpleNamespace(effective_message=message, effective_user=user), context))
        self.assertIn("&lt;b&gt;Worker &amp; Song&lt;/b&gt;", message.reply_text.await_args.args[0])
        asyncio.run(downloadstatus_command(SimpleNamespace(effective_message=message, effective_user=user), context))
        self.assertIn("Processing: 1", message.reply_text.await_args.args[0])

    def test_download_commands_reject_unauthorized_users(self):
        message = SimpleNamespace(reply_text=AsyncMock())
        context = SimpleNamespace(application=SimpleNamespace(bot_data={
            "telegram_settings": SimpleNamespace(telegram_admin_ids=(), telegram_family_member_ids=(77,)),
            "state_database": self.db,
        }))
        asyncio.run(downloads_command(
            SimpleNamespace(effective_message=message, effective_user=SimpleNamespace(id=88)), context
        ))
        message.reply_text.assert_awaited_once_with("Access denied.")

    def test_old_download_jobs_table_migrates_safely(self):
        legacy = self.root / "legacy.sqlite3"
        with closing(sqlite3.connect(legacy)) as connection:
            connection.executescript("""
                CREATE TABLE download_jobs (
                    job_id TEXT PRIMARY KEY, music_record_id TEXT NOT NULL,
                    requesting_user_id TEXT NOT NULL, status TEXT NOT NULL,
                    created_at TEXT NOT NULL, start_time TEXT, completion_time TEXT,
                    error_information TEXT
                );
                INSERT INTO download_jobs VALUES ('old-job','old-record','77','completed','2020',NULL,'2020',NULL);
            """)
            connection.commit()
        StateDatabase(legacy).initialize()
        with closing(sqlite3.connect(legacy)) as connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(download_jobs)")}
            self.assertTrue({"video_id", "attempt_count", "next_retry_at", "lease_owner", "output_path"}.issubset(columns))
            self.assertEqual(connection.execute("SELECT status FROM download_jobs WHERE job_id='old-job'").fetchone()[0], "completed")


if __name__ == "__main__":
    unittest.main()
