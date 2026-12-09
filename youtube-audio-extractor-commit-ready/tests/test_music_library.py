import asyncio
import csv
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from services.configuration import get_settings
from services.csv_repository import EXPECTED_HEADERS, RECORD_ID_HEADER
from services.music_library import MusicLibrary
from services.telegram_library_handlers import (
    count_command,
    info_command,
    library_command,
    recent_command,
    search_command,
)


class MusicLibraryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.music_dir = self.root / "music"
        self.music_dir.mkdir()
        self.csv_path = self.root / "master.csv"
        self.song_a = self.music_dir / "song-a.mp3"
        self.song_b = self.music_dir / "song-b.mp3"
        self.song_a.write_bytes(b"audio-a")
        self.song_b.write_bytes(b"audio-b")
        self.headers = (*EXPECTED_HEADERS, RECORD_ID_HEADER, "Date Added")
        self.rows = [
            {
                "Category": "Rock",
                "Search Keyword": "alpha",
                "Song / Performance": "<Alpha & Song>",
                "Artist": "Artist One",
                "YouTube Views": "10",
                "Video URL": "https://example.invalid/alpha",
                "Collection Status": "Collected",
                "YouTube Result Title": "Alpha",
                "YouTube Channel": "Channel One",
                "Download Status": "Completed",
                "Audio File": "song-a.mp3",
                RECORD_ID_HEADER: "record-a",
                "Date Added": "2025-01-01",
            },
            {
                "Category": "Jazz",
                "Search Keyword": "beta",
                "Song / Performance": "Beta",
                "Artist": "Artist Two",
                "YouTube Views": "20",
                "Video URL": "https://example.invalid/beta",
                "Collection Status": "Collected",
                "YouTube Result Title": "Beta",
                "YouTube Channel": "Channel Two",
                "Download Status": "Completed",
                "Audio File": "song-b.mp3",
                RECORD_ID_HEADER: "record-b",
                "Date Added": "2025-02-01T12:00:00Z",
            },
            {
                "Category": "Rock",
                "Search Keyword": "missing",
                "Song / Performance": "Missing File",
                "Artist": "Artist One",
                "YouTube Views": "0",
                "Video URL": "",
                "Collection Status": "Collected",
                "YouTube Result Title": "Missing",
                "YouTube Channel": "Channel One",
                "Download Status": "Completed",
                "Audio File": "does-not-exist.mp3",
                RECORD_ID_HEADER: "record-missing",
                "Date Added": "2025-03-01",
            },
        ]
        self.write_csv()
        self.settings = self.make_settings()
        self.library = MusicLibrary(self.settings)
        self.csv_before = self.csv_path.read_bytes()
        self.audio_before = (self.song_a.read_bytes(), self.song_b.read_bytes())

    def make_settings(self):
        return get_settings(
            env_file=self.root / "missing.env",
            environ={
                "MASTER_CSV_PATH": str(self.csv_path),
                "MUSIC_STORAGE_PATH": str(self.music_dir),
            },
            project_root=self.root,
        )

    def write_csv(self, include_date=True):
        headers = self.headers if include_date else self.headers[:-1]
        with self.csv_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=headers)
            writer.writeheader()
            for row in self.rows:
                writer.writerow({key: value for key, value in row.items() if key in headers})

    def make_handler_context(self, user_id=101, args=None):
        settings = get_settings(
            env_file=self.root / "missing.env",
            environ={
                "MASTER_CSV_PATH": str(self.csv_path),
                "MUSIC_STORAGE_PATH": str(self.music_dir),
                "TELEGRAM_ADMIN_IDS": "101",
                "TELEGRAM_FAMILY_MEMBER_IDS": "202",
            },
            project_root=self.root,
        )
        message = SimpleNamespace(reply_text=AsyncMock(return_value=SimpleNamespace(message_id=1)))
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id) if user_id is not None else None,
            effective_message=message,
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"telegram_settings": settings}),
            args=args or [],
        )
        return update, context, message

    def test_lists_only_existing_referenced_audio_files(self):
        page = self.library.list_tracks()
        self.assertEqual(page.total, 2)
        self.assertEqual([track.number for track in page.tracks], [1, 2])
        self.assertTrue(all(track.audio_path.is_file() for track in page.tracks))

    def test_relative_audio_paths_use_configured_music_directory(self):
        track = self.library.info(1)
        self.assertIsNotNone(track)
        self.assertEqual(track.audio_path, self.song_a)

    def test_search_matches_title_or_artist_case_insensitively(self):
        self.assertEqual(self.library.search("alpha").total, 1)
        self.assertEqual(self.library.search("ARTIST TWO").tracks[0].title, "Beta")

    def test_pagination_and_info_use_available_track_numbers(self):
        first_page = self.library.list_tracks(page=1, page_size=1)
        second_page = self.library.list_tracks(page=2, page_size=1)
        self.assertEqual(first_page.total_pages, 2)
        self.assertEqual(first_page.tracks[0].title, "<Alpha & Song>")
        self.assertEqual(second_page.tracks[0].number, 2)
        self.assertEqual(self.library.info(2).title, "Beta")
        self.assertIsNone(self.library.info(3))

    def test_recent_sorts_reliable_added_dates_descending(self):
        page = self.library.recent()
        self.assertEqual([track.title for track in page.tracks], ["Beta", "<Alpha & Song>"])

    def test_recent_returns_empty_when_csv_has_no_added_date_field(self):
        self.write_csv(include_date=False)
        self.assertEqual(self.library.recent().total, 0)

    def test_count_reports_master_rows_and_available_categories(self):
        counts = self.library.count()
        self.assertEqual(counts.total_tracks, 3)
        self.assertEqual(counts.available_tracks, 2)
        self.assertEqual(counts.categories, {"Jazz": 1, "Rock": 1})

    def test_queries_do_not_modify_master_csv_or_audio_files(self):
        self.library.list_tracks()
        self.library.search("artist")
        self.library.recent()
        self.library.count()
        self.library.info(1)
        self.assertEqual(self.csv_path.read_bytes(), self.csv_before)
        self.assertEqual((self.song_a.read_bytes(), self.song_b.read_bytes()), self.audio_before)

    def test_empty_library_is_handled_by_command(self):
        for row in self.rows:
            row["Audio File"] = "missing.mp3"
        self.write_csv()
        update, context, message = self.make_handler_context()
        asyncio.run(library_command(update, context))
        message.reply_text.assert_awaited_once_with(
            "No available tracks were found.", parse_mode="HTML"
        )

    def test_library_command_escapes_csv_text_and_authorizes_family_member(self):
        update, context, message = self.make_handler_context(user_id=202)
        asyncio.run(library_command(update, context))
        response = message.reply_text.await_args.args[0]
        self.assertIn("&lt;Alpha &amp; Song&gt;", response)
        self.assertNotIn("<Alpha & Song>", response)
        self.assertEqual(message.reply_text.await_args.kwargs, {"parse_mode": "HTML"})

    def test_out_of_range_page_suggests_valid_range(self):
        update, context, message = self.make_handler_context(args=["9"])
        asyncio.run(library_command(update, context))
        self.assertEqual(
            message.reply_text.await_args.args[0],
            "No tracks on that page. Choose a page from 1 to 1.",
        )

    def test_unauthorized_library_request_is_rejected(self):
        update, context, message = self.make_handler_context(user_id=999)
        asyncio.run(library_command(update, context))
        message.reply_text.assert_awaited_once_with("Access denied.")

    def test_search_and_info_commands_use_mocked_telegram_replies(self):
        update, context, message = self.make_handler_context(args=["Artist", "page=1"])
        asyncio.run(search_command(update, context))
        self.assertIn("Beta", message.reply_text.await_args.args[0])

        update, context, message = self.make_handler_context(args=["2"])
        asyncio.run(info_command(update, context))
        self.assertIn("Audio file: song-b.mp3", message.reply_text.await_args.args[0])

    def test_recent_command_reports_missing_date_data(self):
        self.write_csv(include_date=False)
        update, context, message = self.make_handler_context()
        asyncio.run(recent_command(update, context))
        self.assertIn("No reliable added-date information", message.reply_text.await_args.args[0])

    def test_count_command_reports_counts(self):
        update, context, message = self.make_handler_context()
        asyncio.run(count_command(update, context))
        response = message.reply_text.await_args.args[0]
        self.assertIn("Tracks in master CSV: 3", response)
        self.assertIn("Available audio files: 2", response)


if __name__ == "__main__":
    unittest.main()
