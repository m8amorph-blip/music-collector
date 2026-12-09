import asyncio
import csv
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from database.state import StateDatabase
from services.configuration import get_settings
from services.csv_repository import CSVRepository, EXPECTED_HEADERS, RECORD_ID_HEADER
from services.telegram_manual_playlist_handlers import (
    addtoplaylist_callback_handler, addtoplaylist_command,
)
from services.telegram_playlist_router import TelegramPlaylistRouter


class ManualPlaylistUploadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = StateDatabase(self.root / "state.sqlite3")
        self.db.initialize()
        self.db.ensure_authorized_user(101, "admin")
        self.db.ensure_authorized_user(201, "family")
        self.csv_path = self.root / "songs.csv"
        self.headers = (*EXPECTED_HEADERS, RECORD_ID_HEADER)
        self.audio = self.root / "November Rain.mp3"
        self.audio.write_bytes(b"existing-mp3-content")
        self.row = self.make_row(
            "record-rain", "November Rain", "Guns N' Roses", self.audio,
            "https://youtu.be/video-rain-01", "Rock",
        )
        self.write_rows([self.row])
        self.repository = CSVRepository(self.csv_path)
        self.router = TelegramPlaylistRouter(self.db, self.repository)
        self.db.set_playlist_mapping("rock", -100123, 42)
        self.db.set_playlist_mapping("favorites", -100123, 43)

    def make_row(self, record_id, title, artist, audio, url, category=""):
        row = {header: "" for header in self.headers}
        row.update({
            "Song / Performance": title,
            "YouTube Result Title": title,
            "Artist": artist,
            "YouTube Channel": artist,
            "Video URL": url,
            "Download Status": "Completed",
            "Audio File": str(audio),
            "Category": category,
            RECORD_ID_HEADER: record_id,
        })
        return row

    def write_rows(self, rows):
        with self.csv_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=self.headers)
            writer.writeheader()
            writer.writerows(rows)

    def make_call(self, args, user_id=101, bot=None):
        reply = AsyncMock()
        message = SimpleNamespace(reply_text=reply)
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id), effective_message=message,
        )
        settings = get_settings(
            env_file=self.root / "missing.env",
            environ={"TELEGRAM_ADMIN_IDS": "101", "TELEGRAM_FAMILY_MEMBER_IDS": "201"},
            project_root=self.root,
        )
        bot = bot or SimpleNamespace(send_audio=AsyncMock(return_value=SimpleNamespace(message_id=1234)))
        context = SimpleNamespace(
            args=args,
            bot=bot,
            application=SimpleNamespace(bot_data={
                "telegram_settings": settings,
                "state_database": self.db,
                "csv_repository": self.repository,
                "playlist_router": self.router,
            }),
        )
        return update, context, reply, bot

    def call_command(self, args, user_id=101, bot=None):
        update, context, reply, bot = self.make_call(args, user_id, bot)
        asyncio.run(addtoplaylist_command(update, context))
        return reply, bot, update, context

    def test_add_downloaded_song_to_playlist_without_job_or_csv_change(self):
        original_csv = self.csv_path.read_bytes()
        reply, bot, _, _ = self.call_command(["November", "Rain", "rock"])
        bot.send_audio.assert_awaited_once()
        upload = bot.send_audio.await_args.kwargs
        self.assertEqual(upload["chat_id"], -100123)
        self.assertEqual(upload["message_thread_id"], 42)
        self.assertEqual(Path(upload["audio"].name), self.audio)
        self.assertIn("Added", reply.await_args.args[0])
        self.assertEqual(self.db.list_download_jobs(101), [])
        self.assertEqual(self.csv_path.read_bytes(), original_csv)
        with self.db._connection() as connection:
            rows = connection.execute("SELECT * FROM manual_telegram_uploads").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["upload_status"], "uploaded")
        self.assertEqual(rows[0]["telegram_message_id"], 1234)
        self.assertEqual(self.audio.read_bytes(), b"existing-mp3-content")

    def test_same_song_can_be_added_to_second_playlist_destination(self):
        self.call_command(["November", "Rain", "rock"])
        reply, bot, _, _ = self.call_command(["November", "Rain", "favorites"])
        bot.send_audio.assert_awaited_once()
        self.assertEqual(bot.send_audio.await_args.kwargs["message_thread_id"], 43)
        with self.db._connection() as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM manual_telegram_uploads WHERE music_record_id='record-rain'"
            ).fetchone()[0], 2)
            self.assertEqual(connection.execute("SELECT count(*) FROM download_jobs").fetchone()[0], 0)
        self.assertIn("Added", reply.await_args.args[0])

    def test_same_destination_upload_is_idempotent(self):
        self.call_command(["November", "Rain", "rock"])
        reply, bot, _, _ = self.call_command(["November", "Rain", "rock"])
        bot.send_audio.assert_not_awaited()
        self.assertIn("already uploaded", reply.await_args.args[0])

    def test_manual_success_prevents_later_automatic_router_duplicate(self):
        with self.db._connection() as connection:
            connection.execute("""INSERT INTO download_jobs
                (job_id,music_record_id,requesting_user_id,status,created_at,output_path)
                VALUES ('existing-job','record-rain','101','completed','2026-01-01',?)""",
                (str(self.audio),))
        bot = SimpleNamespace(send_audio=AsyncMock(return_value=SimpleNamespace(message_id=909)))
        self.call_command(["November", "Rain", "rock"], bot=bot)
        asyncio.run(self.router.process_pending(bot))
        bot.send_audio.assert_awaited_once()
        with self.db._connection() as connection:
            auto_upload = connection.execute(
                "SELECT upload_status,telegram_message_id FROM telegram_uploads WHERE job_id='existing-job'"
            ).fetchone()
        self.assertEqual(auto_upload["upload_status"], "uploaded")
        self.assertEqual(auto_upload["telegram_message_id"], 909)

    def test_prior_automatic_success_prevents_manual_duplicate(self):
        with self.db._connection() as connection:
            connection.execute("""INSERT INTO download_jobs
                (job_id,music_record_id,requesting_user_id,status,created_at,output_path)
                VALUES ('existing-job','record-rain','101','completed','2026-01-01',?)""",
                (str(self.audio),))
        bot = SimpleNamespace(send_audio=AsyncMock(return_value=SimpleNamespace(message_id=919)))
        job = {"job_id": "existing-job", "music_record_id": "record-rain", "output_path": str(self.audio)}
        self.assertEqual(asyncio.run(self.router.upload_job(bot, job)), "uploaded")
        reply, _, _, _ = self.call_command(["November", "Rain", "rock"], bot=bot)
        bot.send_audio.assert_awaited_once()
        self.assertIn("already uploaded", reply.await_args.args[0])
        with self.db._connection() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM download_jobs").fetchone()[0], 1)

    def test_missing_mp3_is_not_uploaded(self):
        self.audio.unlink()
        reply, bot, _, _ = self.call_command(["November", "Rain", "rock"])
        bot.send_audio.assert_not_awaited()
        self.assertIn("No matching downloaded song", reply.await_args.args[0])
        self.assertEqual(self.db.list_download_jobs(101), [])

    def test_unknown_playlist_shows_existing_mappings(self):
        reply, bot, _, _ = self.call_command(["November", "Rain", "unknown"])
        bot.send_audio.assert_not_awaited()
        self.assertIn("not configured", reply.await_args.args[0])
        self.assertIn("favorites", reply.await_args.args[0])
        self.assertIn("rock", reply.await_args.args[0])

    def test_ambiguous_song_selection_uploads_only_chosen_record(self):
        other_audio = self.root / "November Rain live.mp3"
        other_audio.write_bytes(b"other-mp3")
        other = self.make_row(
            "record-live", "November Rain (Live)", "Guns N' Roses", other_audio,
            "https://youtu.be/video-rain-02", "Live",
        )
        self.write_rows([self.row, other])
        update, context, reply, bot = self.make_call(["November", "Rain", "rock"])
        asyncio.run(addtoplaylist_command(update, context))
        markup = reply.await_args.kwargs["reply_markup"]
        self.assertEqual(len(markup.inline_keyboard), 2)
        bot.send_audio.assert_not_awaited()

        callback = AsyncMock()
        callback.data = markup.inline_keyboard[0][0].callback_data
        callback.from_user = SimpleNamespace(id=101)
        callback.message = SimpleNamespace(edit_text=AsyncMock())
        callback.edit_message_text = callback.message.edit_text
        callback.answer = AsyncMock()
        asyncio.run(addtoplaylist_callback_handler(SimpleNamespace(callback_query=callback), context))
        bot.send_audio.assert_awaited_once()
        self.assertEqual(Path(bot.send_audio.await_args.kwargs["audio"].name), self.audio)
        self.assertIn("Added", callback.edit_message_text.await_args.args[0])
        self.assertEqual(self.db.list_download_jobs(101), [])

    def test_failed_upload_can_be_retried_without_redownload(self):
        bot = SimpleNamespace(send_audio=AsyncMock(side_effect=[RuntimeError("network"),
                                                                  SimpleNamespace(message_id=88)]))
        first_reply, _, _, _ = self.call_command(["November", "Rain", "rock"], bot=bot)
        self.assertIn("failed", first_reply.await_args.args[0])
        second_reply, _, _, _ = self.call_command(["November", "Rain", "rock"], bot=bot)
        self.assertIn("Added", second_reply.await_args.args[0])
        self.assertEqual(bot.send_audio.await_count, 2)
        with self.db._connection() as connection:
            row = connection.execute("SELECT * FROM manual_telegram_uploads").fetchone()
        self.assertEqual(row["attempt_count"], 2)
        self.assertEqual(row["upload_status"], "uploaded")
        self.assertEqual(self.db.list_download_jobs(101), [])

    def test_uncertain_upload_is_not_retried_until_admin_resolution(self):
        mapping = self.db.get_playlist_mapping("rock")
        outcome, upload = self.db.claim_manual_telegram_upload("record-rain", "rock", mapping)
        self.assertEqual(outcome, "claimed")
        self.db.initialize()  # Startup recovery marks an interrupted transfer uncertain.
        bot = SimpleNamespace(send_audio=AsyncMock())
        reply, _, _, _ = self.call_command(["November", "Rain", "rock"], bot=bot)
        bot.send_audio.assert_not_awaited()
        self.assertIn("uncertain", reply.await_args.args[0])
        uncertain = self.db.uncertain_telegram_uploads()
        self.assertEqual(uncertain[0]["job_id"], f"manual:{upload['upload_id']}")
        self.assertTrue(self.db.resolve_uncertain_upload(f"manual:{upload['upload_id']}", "sent"))
        already, _, _, _ = self.call_command(["November", "Rain", "rock"], bot=bot)
        self.assertIn("already uploaded", already.await_args.args[0])
        bot.send_audio.assert_not_awaited()

    def test_non_admin_cannot_use_command(self):
        reply, bot, _, _ = self.call_command(["November", "Rain", "rock"], user_id=201)
        bot.send_audio.assert_not_awaited()
        reply.assert_awaited_once_with("Access denied.")
        self.assertEqual(self.db.list_download_jobs(101), [])

    def test_database_migration_adds_manual_tracking_without_losing_existing_mapping_or_upload(self):
        mapping = self.db.get_playlist_mapping("rock")
        with self.db._connection() as connection:
            connection.execute("""INSERT INTO download_jobs
                (job_id,music_record_id,requesting_user_id,status,created_at)
                VALUES ('existing-job','record-rain','101','completed','2026-01-01')""")
            connection.execute("""INSERT INTO telegram_uploads
                (job_id,playlist_name,upload_status,created_at,updated_at,chat_id,message_thread_id)
                VALUES ('existing-job','rock','uploaded','2026-01-01','2026-01-01',?,?)""",
                (mapping["chat_id"], mapping["message_thread_id"]))
            connection.execute("DROP TABLE manual_telegram_uploads")
            connection.execute("DROP TABLE playlist_upload_selections")
        self.db.initialize()
        with self.db._connection() as connection:
            old_upload = connection.execute(
                "SELECT upload_status FROM telegram_uploads WHERE job_id='existing-job'"
            ).fetchone()
            manual_table = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='manual_telegram_uploads'"
            ).fetchone()
        self.assertEqual(old_upload["upload_status"], "uploaded")
        self.assertIsNotNone(manual_table)
        self.assertEqual(self.db.get_playlist_mapping("rock")["message_thread_id"], 42)


if __name__ == "__main__":
    unittest.main()
