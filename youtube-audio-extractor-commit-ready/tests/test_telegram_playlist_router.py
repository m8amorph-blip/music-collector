import asyncio
import csv
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from database.state import StateDatabase
from services.csv_repository import CSVRepository, EXPECTED_HEADERS, RECORD_ID_HEADER
from services.telegram_playlist_router import TelegramPlaylistRouter, classify_playlist
from services.configuration import get_settings
from services.telegram_playlist_handlers import (
    playlistuploads_command, resolveupload_command, setplaylist_command,
)


class PlaylistRouterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.db = StateDatabase(root / "state.db")
        self.db.initialize()
        self.db.ensure_authorized_user(55, "family")
        self.csv_path = root / "songs.csv"
        self.headers = (*EXPECTED_HEADERS, RECORD_ID_HEADER)
        with self.csv_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=self.headers)
            writer.writeheader()
            writer.writerow({"Category": "Rock", "Song / Performance": "Blue Sky",
                             "Artist": "A Band", "Record ID": "record-1"})
        self.repo = CSVRepository(self.csv_path)
        self.file = root / "song.mp3"
        self.file.write_bytes(b"mp3")
        with self.db._connection() as connection:
            connection.execute("""INSERT INTO download_jobs
                (job_id,music_record_id,requesting_user_id,status,created_at,output_path)
                VALUES ('job-1','record-1','55','completed','2026-01-01T00:00:00+00:00',?)""",
                (str(self.file),))
        self.db.set_playlist_mapping("ROCK", -100123, 42)
        self.router = TelegramPlaylistRouter(self.db, self.repo)
        self.job = {"job_id": "job-1", "music_record_id": "record-1", "output_path": str(self.file)}

    def test_category_metadata_and_normalized_names(self):
        self.assertEqual(classify_playlist({"Category": " ROCK "}, self.db.list_playlist_mappings()), "rock")
        self.assertEqual(self.db.get_playlist_mapping("rOcK")["message_thread_id"], 42)

    def test_conflicting_title_cues_are_ambiguous_but_category_wins(self):
        self.db.set_playlist_mapping("classical", -100123, 44)
        mappings = self.db.list_playlist_mappings()
        conflicting = {"Song / Performance": "Rock Symphony", "Artist": "Someone"}
        self.assertEqual(classify_playlist(conflicting, mappings), "inbox")
        conflicting["Category"] = "Rock"
        self.assertEqual(classify_playlist(conflicting, mappings), "rock")

    def test_explicit_playlist_overrides_csv_category_and_is_persisted(self):
        self.db.set_playlist_mapping("Jazz", -100123, 43)
        with self.db._connection() as connection:
            connection.execute("""INSERT INTO youtube_discovery_items
                (selection_id,music_record_id,requesting_user_id,source,video_id,title,channel,
                 youtube_url,status,created_at,expires_at,explicit_playlist_name)
                VALUES ('selection-1','record-1','55','search','video1234567','Blue Sky','A Band',
                        'https://youtu.be/video1234567','added','2026-01-01','2027-01-01','Jazz')""")
        self.assertEqual(self.db.explicit_playlist_for_record("record-1"), "Jazz")
        bot = SimpleNamespace(send_audio=AsyncMock(return_value=SimpleNamespace(message_id=11)))
        self.assertEqual(asyncio.run(self.router.upload_job(bot, self.job)), "uploaded")
        self.assertEqual(bot.send_audio.await_args.kwargs["message_thread_id"], 43)

    def test_request_playlist_is_validated_persisted_and_optional(self):
        self.db.set_playlist_mapping("Jazz", -100123, 43)
        video = SimpleNamespace(video_id="valid-video1", title="Song", channel="Artist",
                                url="https://youtu.be/valid-video1", thumbnail_url="")
        chosen = self.db.create_youtube_selections(55, "search", [video], explicit_playlist_name="jazz")[0]
        self.assertEqual(self.db.explicit_playlist_for_record(chosen["music_record_id"]), "Jazz")
        defaulted = self.db.create_youtube_selections(55, "search", [video])[0]
        self.assertIsNone(self.db.explicit_playlist_for_record(defaulted["music_record_id"]))
        with self.assertRaisesRegex(ValueError, "not configured"):
            self.db.create_youtube_selections(55, "search", [video], explicit_playlist_name="unknown")

    def test_uncertain_route_uses_inbox_when_available(self):
        self.db.set_playlist_mapping("Inbox", -100123, 9)
        result = classify_playlist({"Song / Performance": "Untitled", "Artist": "Someone"},
                                   self.db.list_playlist_mappings())
        self.assertEqual(result, "inbox")

    def test_upload_uses_topic_and_prevents_duplicate_success(self):
        bot = SimpleNamespace(send_audio=AsyncMock(return_value=SimpleNamespace(message_id=808)))
        self.assertEqual(asyncio.run(self.router.upload_job(bot, self.job)), "uploaded")
        kwargs = bot.send_audio.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], -100123)
        self.assertEqual(kwargs["message_thread_id"], 42)
        self.assertEqual(Path(kwargs["audio"].name), self.file)
        self.assertEqual(self.db.pending_telegram_uploads(), [])
        self.assertEqual(asyncio.run(self.router.upload_job(bot, self.job)), "uploaded")
        bot.send_audio.assert_awaited_once()

    def test_failed_upload_is_recorded_and_retryable(self):
        bot = SimpleNamespace(send_audio=AsyncMock(side_effect=[RuntimeError("network"),
                                                                 SimpleNamespace(message_id=8)]))
        self.assertEqual(asyncio.run(self.router.upload_job(bot, self.job)), "failed")
        with self.db._connection() as connection:
            connection.execute("UPDATE telegram_uploads SET next_attempt_at=NULL WHERE job_id='job-1'")
        pending = self.db.pending_telegram_uploads()[0]
        self.assertEqual(pending["last_error"], "RuntimeError:network_error")
        self.assertEqual(asyncio.run(self.router.upload_job(bot, self.job)), "uploaded")

    def test_missing_audio_is_handled_without_api_call(self):
        self.file.unlink()
        bot = SimpleNamespace(send_audio=AsyncMock())
        self.assertEqual(asyncio.run(self.router.upload_job(bot, self.job)), "failed")
        bot.send_audio.assert_not_awaited()

    def test_inbox_absence_is_recorded_as_routing_failure(self):
        self.db.remove_playlist_mapping("rock")
        bot = SimpleNamespace(send_audio=AsyncMock(), send_message=AsyncMock())
        self.router.admin_ids = (123,)
        self.assertEqual(asyncio.run(self.router.upload_job(bot, self.job)), "no_mapping")
        self.assertEqual(asyncio.run(self.router.upload_job(bot, self.job)), "no_mapping")
        bot.send_audio.assert_not_awaited()
        bot.send_message.assert_awaited_once()

    def test_interrupted_upload_becomes_uncertain_and_is_not_resent(self):
        self.db.prepare_telegram_upload("job-1", "rock")
        self.db.update_telegram_upload("job-1", "uploading", playlist_name="rock",
                                       chat_id=-100123, thread_id=42)
        self.db.initialize()
        upload = self.db.uncertain_telegram_uploads()[0]
        self.assertEqual(upload["upload_status"], "uncertain")
        bot = SimpleNamespace(send_audio=AsyncMock(), send_message=AsyncMock())
        self.router.admin_ids = (123,)
        asyncio.run(self.router.process_pending(bot))
        bot.send_audio.assert_not_awaited()
        bot.send_message.assert_awaited_once()
        self.assertEqual(self.db.unnotified_uncertain_uploads(), [])

    def test_legacy_upload_table_migration_preserves_attempts_and_errors(self):
        with self.db._connection() as connection:
            connection.execute("DROP TABLE telegram_uploads")
            connection.execute("""CREATE TABLE telegram_uploads (
                job_id TEXT PRIMARY KEY REFERENCES download_jobs(job_id),
                playlist_name TEXT NOT NULL, chat_id INTEGER, message_thread_id INTEGER,
                upload_status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (upload_status IN ('pending','uploading','uploaded','failed','no_mapping')),
                telegram_message_id INTEGER, attempt_count INTEGER NOT NULL DEFAULT 0,
                last_error TEXT, next_attempt_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            )""")
            connection.execute("""INSERT INTO telegram_uploads
                (job_id,playlist_name,upload_status,attempt_count,last_error,created_at,updated_at)
                VALUES ('job-1','rock','failed',4,'RuntimeError:network_error','created','updated')""")
        self.db.initialize()
        with self.db._connection() as connection:
            row = connection.execute("SELECT * FROM telegram_uploads WHERE job_id='job-1'").fetchone()
            connection.execute("UPDATE telegram_uploads SET upload_status='uncertain' WHERE job_id='job-1'")
        self.assertEqual(row["attempt_count"], 4)
        self.assertEqual(row["last_error"], "RuntimeError:network_error")
        self.assertEqual(self.db.uncertain_telegram_uploads()[0]["job_id"], "job-1")

    def test_admin_can_inspect_uncertain_uploads(self):
        self.db.prepare_telegram_upload("job-1", "rock")
        self.db.update_telegram_upload("job-1", "uploading", playlist_name="rock",
                                       chat_id=-100123, thread_id=42)
        self.db.initialize()
        reply = AsyncMock()
        update = SimpleNamespace(effective_user=SimpleNamespace(id=101),
                                 effective_message=SimpleNamespace(reply_text=reply))
        settings = get_settings(env_file=Path("/tmp/no-playlists-env"),
                                environ={"TELEGRAM_ADMIN_IDS": "101"})
        context = SimpleNamespace(application=SimpleNamespace(bot_data={
            "telegram_settings": settings, "state_database": self.db}))
        asyncio.run(playlistuploads_command(update, context))
        self.assertIn("job-1", reply.await_args.args[0])
        self.assertIn("/resolveupload", reply.await_args.args[0])

    def test_admin_can_confirm_uncertain_upload_and_prevent_duplicate(self):
        self.db.prepare_telegram_upload("job-1", "rock")
        self.db.update_telegram_upload("job-1", "uploading", playlist_name="rock",
                                       chat_id=-100123, thread_id=42)
        self.db.initialize()
        reply = AsyncMock()
        message = SimpleNamespace(reply_text=reply)
        update = SimpleNamespace(effective_user=SimpleNamespace(id=101), effective_message=message)
        settings = get_settings(env_file=Path("/tmp/no-playlists-env"),
                                environ={"TELEGRAM_ADMIN_IDS": "101"})
        context = SimpleNamespace(application=SimpleNamespace(bot_data={
            "telegram_settings": settings, "state_database": self.db}), args=["job-1", "sent"])
        asyncio.run(resolveupload_command(update, context))
        bot = SimpleNamespace(send_audio=AsyncMock())
        self.assertEqual(asyncio.run(self.router.upload_job(bot, self.job)), "uploaded")
        bot.send_audio.assert_not_awaited()

    def test_repeated_failures_notify_admin_once_without_paths(self):
        bot = SimpleNamespace(send_audio=AsyncMock(side_effect=RuntimeError("network failure")),
                              send_message=AsyncMock())
        self.router.admin_ids = (123, 456)
        for _ in range(3):
            self.assertEqual(asyncio.run(self.router.upload_job(bot, self.job)), "failed")
            with self.db._connection() as connection:
                connection.execute("UPDATE telegram_uploads SET next_attempt_at=NULL WHERE job_id='job-1'")
        self.assertEqual(bot.send_message.await_count, 2)
        for call in bot.send_message.await_args_list:
            self.assertNotIn(str(self.file), call.kwargs["text"])

    def test_admin_configures_topic_and_mapping_survives_reopen(self):
        reply = AsyncMock()
        message = SimpleNamespace(chat=SimpleNamespace(id=-100123, type="supergroup"),
                                  message_thread_id=42, reply_text=reply)
        update = SimpleNamespace(effective_user=SimpleNamespace(id=101), effective_message=message)
        bot = SimpleNamespace(id=900, get_chat=AsyncMock(return_value=SimpleNamespace(permissions=None, is_forum=True)),
                              get_chat_member=AsyncMock(return_value=SimpleNamespace(status="administrator")))
        settings = get_settings(env_file=Path("/tmp/no-playlists-env"),
                                environ={"TELEGRAM_ADMIN_IDS": "101"})
        context = SimpleNamespace(application=SimpleNamespace(bot_data={
            "telegram_settings": settings, "state_database": self.db}), bot=bot, args=["Rock"])
        asyncio.run(setplaylist_command(update, context))
        reply.assert_awaited_with("Playlist 'Rock' successfully mapped to this topic.")
        reopened = StateDatabase(self.db.path)
        reopened.initialize()
        self.assertEqual(reopened.get_playlist_mapping("rock")["chat_id"], -100123)

    def test_non_admin_and_general_chat_configuration_are_rejected(self):
        reply = AsyncMock()
        message = SimpleNamespace(chat=SimpleNamespace(id=-100123, type="supergroup"),
                                  message_thread_id=None, reply_text=reply)
        update = SimpleNamespace(effective_user=SimpleNamespace(id=999), effective_message=message)
        settings = get_settings(env_file=Path("/tmp/no-playlists-env"),
                                environ={"TELEGRAM_ADMIN_IDS": "101"})
        context = SimpleNamespace(application=SimpleNamespace(bot_data={
            "telegram_settings": settings, "state_database": self.db}), args=["rock"])
        asyncio.run(setplaylist_command(update, context))
        reply.assert_awaited_with("Access denied.")
        update.effective_user.id = 101
        asyncio.run(setplaylist_command(update, context))
        reply.assert_awaited_with("Run /setplaylist inside a named Forum Topic, not the general conversation.")
        self.assertEqual(self.db.list_playlist_mappings(), [{
            "normalized_playlist_name": "rock", "playlist_name": "ROCK", "chat_id": -100123,
            "message_thread_id": 42, "created_at": self.db.list_playlist_mappings()[0]["created_at"],
            "updated_at": self.db.list_playlist_mappings()[0]["updated_at"],
        }])

    def test_private_group_and_non_forum_locations_are_rejected(self):
        reply = AsyncMock()
        settings = get_settings(env_file=Path("/tmp/no-playlists-env"),
                                environ={"TELEGRAM_ADMIN_IDS": "101"})
        update = SimpleNamespace(effective_user=SimpleNamespace(id=101), effective_message=None)
        for chat_type in ("private", "group"):
            update.effective_message = SimpleNamespace(
                chat=SimpleNamespace(id=-100123, type=chat_type), message_thread_id=42, reply_text=reply
            )
            bot = SimpleNamespace(get_chat=AsyncMock(), get_chat_member=AsyncMock())
            context = SimpleNamespace(application=SimpleNamespace(bot_data={
                "telegram_settings": settings, "state_database": self.db}), bot=bot, args=["Jazz"])
            asyncio.run(setplaylist_command(update, context))
            bot.get_chat.assert_not_awaited()
        update.effective_message = SimpleNamespace(
            chat=SimpleNamespace(id=-100123, type="supergroup"), message_thread_id=42, reply_text=reply
        )
        bot = SimpleNamespace(id=900, get_chat=AsyncMock(return_value=SimpleNamespace(is_forum=False)),
                              get_chat_member=AsyncMock())
        context.bot = bot
        asyncio.run(setplaylist_command(update, context))
        reply.assert_awaited_with("This supergroup does not have Forum Topics enabled.")
        bot.get_chat_member.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
