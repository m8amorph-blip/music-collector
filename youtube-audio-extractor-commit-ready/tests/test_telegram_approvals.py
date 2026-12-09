import asyncio
import csv
import sqlite3
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

from database.state import StateDatabase
from services.configuration import get_settings
from services.csv_repository import CSVRepository, EXPECTED_HEADERS, RECORD_ID_HEADER
from services.telegram_approval_handlers import _approval_keyboard, approval_callback_handler
from services.youtube_discovery import VideoResult


VIDEO = VideoResult(
    title="<A Song & More>",
    channel="Artist <Channel>",
    video_id="phase5-video-1",
    url="https://www.youtube.com/watch?v=phase5-video-1",
    thumbnail_url="https://i.ytimg.com/phase5-thumb.jpg",
)


@contextmanager
def db_connection(path):
    connection = sqlite3.connect(path)
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


class ApprovalWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "state.sqlite3"
        self.db = StateDatabase(self.db_path)
        self.db.initialize()
        self.db.ensure_authorized_user(101, "admin")
        self.db.ensure_authorized_user(202, "family")
        self.csv_path = self.root / "master.csv"
        self.headers = (*EXPECTED_HEADERS, RECORD_ID_HEADER)
        self.completed = {header: "" for header in self.headers}
        self.completed.update(
            {
                "Category": "Rock songs",
                "Search Keyword": "existing query",
                "Song / Performance": "Existing completed song",
                "Artist": "Existing artist",
                "Video URL": "https://youtu.be/existing-video",
                "YouTube Result Title": "Existing result",
                "YouTube Channel": "Existing channel",
                "Download Status": "Completed",
                "Audio File": "/music/existing.mp3",
                RECORD_ID_HEADER: "existing-record-id",
            }
        )
        self.write_csv([self.completed])
        self.repository = CSVRepository(self.csv_path)

    def write_csv(self, rows):
        with self.csv_path.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=self.headers)
            writer.writeheader()
            writer.writerows(rows)

    def create_selection(self, video=VIDEO, user_id=202, source="search"):
        selections = self.db.create_youtube_selections(user_id, source, [video])
        self.assertEqual(len(selections), 1)
        return selections[0]

    def select_and_approve(self, selection, user_id=202):
        selected = self.db.select_youtube_result(selection["selection_id"], user_id)
        self.assertEqual(selected.status, "pending")
        approved = self.db.approve_youtube_selection(selection["selection_id"], user_id)
        self.assertEqual(approved.status, "processing")
        return approved.item

    def csv_rows(self):
        rows, headers = self.repository.read()
        return rows, headers

    def test_selection_is_persisted_and_does_not_approve(self):
        selection = self.create_selection()
        selected = self.db.select_youtube_result(selection["selection_id"], 202)
        self.assertEqual(selected.status, "pending")
        with db_connection(self.db_path) as connection:
            approval_status = connection.execute(
                "SELECT status FROM approvals WHERE approval_id=?", (selection["selection_id"],)
            ).fetchone()[0]
            item_status = connection.execute(
                "SELECT status FROM youtube_discovery_items WHERE selection_id=?",
                (selection["selection_id"],),
            ).fetchone()[0]
        self.assertEqual(approval_status, "pending")
        self.assertEqual(item_status, "selected")
        self.assertEqual(len(self.csv_rows()[0]), 1)

    def test_selection_callback_retries_reuse_the_same_approval(self):
        selection = self.create_selection()
        first = self.db.select_youtube_result(selection["selection_id"], 202)
        second = self.db.select_youtube_result(selection["selection_id"], 202)
        self.assertEqual(first.item["selection_id"], second.item["selection_id"])
        with db_connection(self.db_path) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM approvals").fetchone()[0], 1)

    def test_only_owner_can_select_approve_or_cancel(self):
        selection = self.create_selection()
        self.assertEqual(self.db.select_youtube_result(selection["selection_id"], 101).status, "unauthorized")
        self.db.select_youtube_result(selection["selection_id"], 202)
        self.assertEqual(self.db.approve_youtube_selection(selection["selection_id"], 101).status, "unauthorized")
        self.assertEqual(self.db.cancel_youtube_selection(selection["selection_id"], 101).status, "unauthorized")

    def test_expired_result_and_expired_approval_are_rejected(self):
        selection = self.create_selection()
        with db_connection(self.db_path) as connection:
            connection.execute(
                "UPDATE youtube_discovery_items SET expires_at='2000-01-01T00:00:00+00:00' WHERE selection_id=?",
                (selection["selection_id"],),
            )
        self.assertEqual(self.db.select_youtube_result(selection["selection_id"], 202).status, "expired")

        selection = self.create_selection(video=VideoResult("Another", "Channel", "phase5-video-2", "https://youtu.be/phase5-video-2"))
        self.db.select_youtube_result(selection["selection_id"], 202)
        with db_connection(self.db_path) as connection:
            connection.execute(
                "UPDATE youtube_discovery_items SET expires_at='2000-01-01T00:00:00+00:00' WHERE selection_id=?",
                (selection["selection_id"],),
            )
        self.assertEqual(self.db.approve_youtube_selection(selection["selection_id"], 202).status, "expired")

    def test_cancellation_is_terminal_and_does_not_write_csv(self):
        selection = self.create_selection()
        self.db.select_youtube_result(selection["selection_id"], 202)
        self.assertEqual(self.db.cancel_youtube_selection(selection["selection_id"], 202).status, "cancelled")
        self.assertEqual(self.db.approve_youtube_selection(selection["selection_id"], 202).status, "cancelled")
        self.assertEqual(len(self.csv_rows()[0]), 1)

    def test_approval_inserts_only_reliable_fields_with_uuid_record_id(self):
        selection = self.create_selection()
        item = self.select_and_approve(selection)
        result = self.repository.add_youtube_record(
            item["music_record_id"], item["video_id"], item["title"], item["channel"], item["youtube_url"]
        )
        self.assertEqual(result.status, "inserted")
        UUID(result.record_id)
        rows, headers = self.csv_rows()
        self.assertEqual(headers, list(self.headers))
        inserted = rows[-1]
        self.assertEqual(inserted["Song / Performance"], VIDEO.title)
        self.assertEqual(inserted["YouTube Result Title"], VIDEO.title)
        self.assertEqual(inserted["YouTube Channel"], VIDEO.channel)
        self.assertEqual(inserted["Video URL"], VIDEO.url)
        self.assertEqual(inserted[RECORD_ID_HEADER], result.record_id)
        for unknown in ("Category", "Search Keyword", "Artist", "YouTube Views", "Collection Status", "Download Status", "Audio File"):
            self.assertEqual(inserted[unknown], "")
        self.assertEqual(rows[0], self.completed)

    def test_duplicate_video_id_and_url_are_not_inserted(self):
        selection = self.create_selection()
        item = self.select_and_approve(selection)
        duplicate_url_row = {header: "" for header in self.headers}
        duplicate_url_row.update(
            {
                "Song / Performance": "A previous title",
                "Video URL": "https://youtu.be/phase5-video-1",
                RECORD_ID_HEADER: "existing-video-record",
            }
        )
        self.write_csv([self.completed, duplicate_url_row])
        result = self.repository.add_youtube_record(
            item["music_record_id"], item["video_id"], item["title"], item["channel"], item["youtube_url"]
        )
        self.assertEqual(result.status, "duplicate")
        self.assertEqual(result.record_id, "existing-video-record")
        self.assertEqual(len(self.csv_rows()[0]), 2)

    def test_repeat_approval_and_crash_recovery_are_idempotent(self):
        selection = self.create_selection()
        item = self.select_and_approve(selection)
        first = self.repository.add_youtube_record(
            item["music_record_id"], item["video_id"], item["title"], item["channel"], item["youtube_url"]
        )
        self.assertEqual(first.status, "inserted")
        # Simulate process failure before SQLite records the successful CSV write.
        retry = self.db.approve_youtube_selection(selection["selection_id"], 202)
        self.assertEqual(retry.status, "processing")
        recovered = self.repository.add_youtube_record(
            retry.item["music_record_id"], retry.item["video_id"], retry.item["title"], retry.item["channel"], retry.item["youtube_url"]
        )
        self.assertEqual(recovered.status, "already_inserted")
        self.assertTrue(self.db.complete_youtube_csv_insertion(selection["selection_id"], 202, "added", recovered.record_id))
        self.assertEqual(self.db.approve_youtube_selection(selection["selection_id"], 202).status, "added")
        self.assertEqual(len(self.csv_rows()[0]), 2)

    def test_csv_write_failure_can_be_retried_without_duplicate_rows(self):
        selection = self.create_selection()
        item = self.select_and_approve(selection)
        with patch.object(self.repository, "_save_unlocked", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                self.repository.add_youtube_record(
                    item["music_record_id"], item["video_id"], item["title"], item["channel"], item["youtube_url"]
                )
        self.assertTrue(self.db.mark_youtube_csv_failure(selection["selection_id"], 202, "OSError"))
        self.assertEqual(self.db.approve_youtube_selection(selection["selection_id"], 202).status, "processing")
        retry = self.repository.add_youtube_record(
            item["music_record_id"], item["video_id"], item["title"], item["channel"], item["youtube_url"]
        )
        self.assertEqual(retry.status, "inserted")
        self.assertEqual(len(self.csv_rows()[0]), 2)

    def test_csv_write_failure_callback_offers_retry_and_recovers(self):
        selection = self.create_selection()
        self.db.select_youtube_result(selection["selection_id"], 202)
        context = self.callback_context()
        failed_query = self.make_query(202, f"app:{selection['selection_id']}")
        with patch.object(self.repository, "_save_unlocked", side_effect=OSError("private path detail")), \
             patch("services.telegram_approval_handlers._approval_keyboard", return_value="retry-keyboard"):
            asyncio.run(approval_callback_handler(SimpleNamespace(callback_query=failed_query), context))
        self.assertIn("CSV write failed", failed_query.answer.await_args.args[0])
        self.assertIn("retry the addition", failed_query.edit_message_text.await_args.args[0])
        self.assertEqual(failed_query.edit_message_text.await_args.kwargs["reply_markup"], "retry-keyboard")
        self.assertNotIn("private path detail", failed_query.edit_message_text.await_args.args[0])
        self.assertEqual(len(self.csv_rows()[0]), 1)

        retry_query = self.make_query(202, f"app:{selection['selection_id']}")
        asyncio.run(approval_callback_handler(SimpleNamespace(callback_query=retry_query), context))
        self.assertIn("Song added", retry_query.edit_message_text.await_args.args[0])
        self.assertEqual(len(self.csv_rows()[0]), 2)

    def test_telegram_callback_retry_after_csv_write_is_idempotent(self):
        selection = self.create_selection()
        self.db.select_youtube_result(selection["selection_id"], 202)
        context = self.callback_context()
        first_query = self.make_query(202, f"app:{selection['selection_id']}")
        with patch.object(self.db, "complete_youtube_csv_insertion", side_effect=sqlite3.OperationalError("private database path")), \
             patch("services.telegram_approval_handlers._approval_keyboard", return_value="retry-keyboard"):
            asyncio.run(approval_callback_handler(SimpleNamespace(callback_query=first_query), context))
        self.assertIn("CSV update succeeded", first_query.answer.await_args.args[0])
        self.assertEqual(len(self.csv_rows()[0]), 2)

        retry_query = self.make_query(202, f"app:{selection['selection_id']}")
        asyncio.run(approval_callback_handler(SimpleNamespace(callback_query=retry_query), context))
        self.assertIn("Song added", retry_query.edit_message_text.await_args.args[0])
        self.assertEqual(len(self.csv_rows()[0]), 2)

    def test_duplicate_is_reported_without_adding_another_record(self):
        selection = self.create_selection()
        item = self.select_and_approve(selection)
        prior = {header: "" for header in self.headers}
        prior.update({
            "Song / Performance": "A different title",
            "Video URL": "https://youtu.be/phase5-video-1",
            RECORD_ID_HEADER: "prior-video-row",
        })
        self.write_csv([self.completed, prior])
        result = self.repository.add_youtube_record(
            item["music_record_id"], item["video_id"], item["title"], item["channel"], item["youtube_url"]
        )
        self.assertEqual(result.status, "duplicate")
        self.assertEqual(len(self.csv_rows()[0]), 2)
        context = self.callback_context()
        query = self.make_query(202, f"app:{selection['selection_id']}")
        asyncio.run(approval_callback_handler(SimpleNamespace(callback_query=query), context))
        self.assertIn("already in the collection", query.edit_message_text.await_args.args[0])
        self.assertEqual(len(self.csv_rows()[0]), 2)
        job = self.db.get_download_job_for_record("prior-video-row")
        self.assertIsNotNone(job)
        self.assertEqual(job["video_id"], VIDEO.video_id)
        self.assertEqual(job["status"], "queued")

    def test_duplicate_approval_reuses_missing_job_and_requeues_failed_job(self):
        selection = self.create_selection()
        item = self.select_and_approve(selection)
        prior = {header: "" for header in self.headers}
        prior.update({"Song / Performance": "Prior", "Video URL": VIDEO.url,
                      RECORD_ID_HEADER: "prior-video-row", "Download Status": "Failed"})
        self.write_csv([self.completed, prior])
        context = self.callback_context()
        first = self.make_query(202, f"app:{selection['selection_id']}")
        asyncio.run(approval_callback_handler(SimpleNamespace(callback_query=first), context))
        job = self.db.get_download_job_for_record("prior-video-row")
        self.assertEqual(job["status"], "queued")
        with db_connection(self.db_path) as connection:
            connection.execute("UPDATE download_jobs SET status='failed',attempt_count=3 WHERE job_id=?", (job["job_id"],))
        retry = self.make_query(202, f"app:{selection['selection_id']}")
        asyncio.run(approval_callback_handler(SimpleNamespace(callback_query=retry), context))
        recovered = self.db.get_download_job_for_record("prior-video-row")
        self.assertEqual(recovered["job_id"], job["job_id"])
        self.assertEqual(recovered["status"], "queued")
        self.assertEqual(recovered["attempt_count"], 0)
        claimed = self.db.claim_download_job("duplicate-recovery-worker")
        self.assertEqual(claimed["music_record_id"], "prior-video-row")
        self.assertEqual(len(self.csv_rows()[0]), 2)

    def test_completed_duplicate_keeps_audio_unchanged_and_upload_recovery_is_idempotent(self):
        self.db.set_playlist_mapping("Jazz", -100123, 9)
        selection = self.db.create_youtube_selections(
            202, "search", [VIDEO], explicit_playlist_name="jazz"
        )[0]
        self.db.select_youtube_result(selection["selection_id"], 202)
        self.db.approve_youtube_selection(selection["selection_id"], 202)
        audio = self.root / "existing.mp3"
        audio.write_bytes(b"keep-this-mp3")
        prior = {header: "" for header in self.headers}
        prior.update({"Song / Performance": "Prior", "Video URL": VIDEO.url,
                      "Download Status": "Completed", "Audio File": str(audio),
                      RECORD_ID_HEADER: "prior-video-row"})
        self.write_csv([self.completed, prior])
        context = self.callback_context()
        query = self.make_query(202, f"app:{selection['selection_id']}")
        asyncio.run(approval_callback_handler(SimpleNamespace(callback_query=query), context))
        rows, _ = self.csv_rows()
        recovered_row = next(row for row in rows if row[RECORD_ID_HEADER] == "prior-video-row")
        self.assertEqual(recovered_row["Download Status"], "Completed")
        self.assertEqual(recovered_row["Audio File"], str(audio))
        self.assertEqual(audio.read_bytes(), b"keep-this-mp3")
        job = self.db.get_download_job_for_record("prior-video-row")
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["output_path"], str(audio))
        with db_connection(self.db_path) as connection:
            connection.execute("UPDATE download_jobs SET status='completed' WHERE job_id=?", (job["job_id"],))
            connection.execute("UPDATE download_jobs SET completion_time='2026-01-01' WHERE job_id=?", (job["job_id"],))
        from services.telegram_playlist_router import TelegramPlaylistRouter
        bot = SimpleNamespace(send_audio=AsyncMock(return_value=SimpleNamespace(message_id=55)))
        router = TelegramPlaylistRouter(self.db, self.repository)
        asyncio.run(router.process_pending(bot))
        asyncio.run(router.process_pending(bot))
        bot.send_audio.assert_awaited_once()
        self.assertEqual(bot.send_audio.await_args.kwargs["chat_id"], -100123)
        self.assertEqual(bot.send_audio.await_args.kwargs["message_thread_id"], 9)
        self.assertEqual(audio.read_bytes(), b"keep-this-mp3")

    def test_old_database_migrates_idempotently_without_losing_approvals(self):
        old_path = self.root / "old-state.sqlite3"
        with db_connection(old_path) as connection:
            connection.executescript(
                """CREATE TABLE users (telegram_user_id TEXT PRIMARY KEY, display_name TEXT NOT NULL DEFAULT '',
                     role TEXT NOT NULL DEFAULT 'family' CHECK(role IN ('admin','family')),
                     authorized INTEGER NOT NULL DEFAULT 0 CHECK(authorized IN (0,1)), created_at TEXT NOT NULL);
                   CREATE TABLE approvals (approval_id TEXT PRIMARY KEY,music_record_id TEXT NOT NULL,
                     requesting_user_id TEXT NOT NULL REFERENCES users(telegram_user_id),
                     approving_user_id TEXT REFERENCES users(telegram_user_id),
                     status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected','cancelled')),
                     created_at TEXT NOT NULL,approved_at TEXT);
                   INSERT INTO users VALUES ('77','existing','admin',1,'2025-01-01T00:00:00+00:00');
                   INSERT INTO approvals VALUES ('old-approval','old-record','77',NULL,'pending','2025-01-01T00:00:00+00:00',NULL);"""
            )
        migrated = StateDatabase(old_path)
        migrated.initialize()
        migrated.initialize()
        with db_connection(old_path) as connection:
            self.assertEqual(connection.execute("SELECT status FROM approvals WHERE approval_id='old-approval'").fetchone()[0], "pending")
            self.assertEqual(connection.execute("SELECT display_name FROM users WHERE telegram_user_id='77'").fetchone()[0], "existing")
            self.assertIn(
                "youtube_discovery_items",
                {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")},
            )

    def test_callback_selection_approval_and_html_escaping(self):
        selection = self.create_selection()
        context = self.callback_context()
        select_query = self.make_query(202, f"sel:{selection['selection_id']}")
        with patch("services.telegram_approval_handlers._approval_keyboard", return_value="mock-keyboard"):
            asyncio.run(approval_callback_handler(SimpleNamespace(callback_query=select_query), context))
        select_query.answer.assert_awaited_once()
        review_text = select_query.edit_message_text.await_args.args[0]
        self.assertIn("&lt;A Song &amp; More&gt;", review_text)
        self.assertIn("Artist &lt;Channel&gt;", review_text)
        self.assertNotIn("<A Song & More>", review_text)
        with db_connection(self.db_path) as connection:
            self.assertEqual(connection.execute("SELECT status FROM approvals WHERE approval_id=?", (selection["selection_id"],)).fetchone()[0], "pending")

        approve_query = self.make_query(202, f"app:{selection['selection_id']}")
        asyncio.run(approval_callback_handler(SimpleNamespace(callback_query=approve_query), context))
        self.assertIn("Song added", approve_query.edit_message_text.await_args.args[0])
        self.assertEqual(len(self.csv_rows()[0]), 2)

    def test_approval_buttons_are_explicit_and_bound_to_internal_id(self):
        class Button:
            def __init__(self, text, callback_data):
                self.text = text
                self.callback_data = callback_data

        class Markup:
            def __init__(self, inline_keyboard):
                self.inline_keyboard = inline_keyboard

        telegram = ModuleType("telegram")
        telegram.InlineKeyboardButton = Button
        telegram.InlineKeyboardMarkup = Markup
        selection_id = "24334cf1-d21a-4aee-843d-75ac1263fc39"
        with patch.dict(sys.modules, {"telegram": telegram}):
            keyboard = _approval_keyboard(selection_id)
            retry_keyboard = _approval_keyboard(selection_id, retry=True)
        self.assertEqual(
            [button.callback_data for button in keyboard.inline_keyboard[0]],
            [f"app:{selection_id}", f"can:{selection_id}"],
        )
        self.assertEqual(len(retry_keyboard.inline_keyboard[0]), 1)
        self.assertEqual(retry_keyboard.inline_keyboard[0][0].callback_data, f"app:{selection_id}")

    def test_unauthorized_and_wrong_owner_callbacks_do_not_write_csv(self):
        selection = self.create_selection()
        self.db.select_youtube_result(selection["selection_id"], 202)
        context = self.callback_context()
        unauthorized = self.make_query(999, f"app:{selection['selection_id']}")
        asyncio.run(approval_callback_handler(SimpleNamespace(callback_query=unauthorized), context))
        unauthorized.answer.assert_awaited_once_with("Access denied.", show_alert=True)
        other_owner = self.make_query(101, f"app:{selection['selection_id']}")
        asyncio.run(approval_callback_handler(SimpleNamespace(callback_query=other_owner), context))
        self.assertIn("initiating user", other_owner.answer.await_args.args[0])
        self.assertEqual(len(self.csv_rows()[0]), 1)

    def test_malformed_and_expired_callbacks_are_rejected(self):
        context = self.callback_context()
        malformed = self.make_query(202, "app:not-a-uuid")
        asyncio.run(approval_callback_handler(SimpleNamespace(callback_query=malformed), context))
        malformed.answer.assert_awaited_once_with("Invalid or expired selection.", show_alert=True)

        selection = self.create_selection()
        self.db.select_youtube_result(selection["selection_id"], 202)
        with db_connection(self.db_path) as connection:
            connection.execute(
                "UPDATE youtube_discovery_items SET expires_at='2000-01-01T00:00:00+00:00' WHERE selection_id=?",
                (selection["selection_id"],),
            )
        expired = self.make_query(202, f"app:{selection['selection_id']}")
        asyncio.run(approval_callback_handler(SimpleNamespace(callback_query=expired), context))
        expired.answer.assert_awaited_once_with("This approval has expired.", show_alert=True)
        self.assertEqual(len(self.csv_rows()[0]), 1)

    def callback_context(self):
        settings = get_settings(
            env_file=self.root / "missing.env",
            environ={"TELEGRAM_ADMIN_IDS": "101", "TELEGRAM_FAMILY_MEMBER_IDS": "202"},
            project_root=self.root,
        )
        return SimpleNamespace(
            application=SimpleNamespace(
                bot_data={
                    "telegram_settings": settings,
                    "state_database": self.db,
                    "csv_repository": self.repository,
                }
            )
        )

    @staticmethod
    def make_query(user_id, data):
        return SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=user_id),
            message=object(),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )


if __name__ == "__main__":
    unittest.main()
