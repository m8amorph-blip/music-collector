import asyncio
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from services.navidrome_client import (
    Album, AlbumDetails, Artist, NavidromeAuthenticationError,
    NavidromeClient, SearchResults, Song,
)
from services.telegram_navidrome_handlers import (
    CallbackStore,
    album_command,
    albums_command,
    artists_command,
    navidrome_callback_handler,
    ndsearch_command,
)


class FakeButton:
    def __init__(self, text, callback_data):
        self.text = text
        self.callback_data = callback_data


class FakeMarkup:
    def __init__(self, inline_keyboard):
        self.inline_keyboard = inline_keyboard


class TelegramNavidromeHandlerTests(unittest.TestCase):
    def setUp(self):
        telegram = ModuleType("telegram")
        telegram.InlineKeyboardButton = FakeButton
        telegram.InlineKeyboardMarkup = FakeMarkup
        self.telegram_patch = patch.dict(sys.modules, {"telegram": telegram})
        self.telegram_patch.start()
        self.addCleanup(self.telegram_patch.stop)
        self.client = Mock()
        self.client.search.return_value = SearchResults(
            songs=tuple(Song(f"song{i}", f"<Song {i}>", "Artist", "Album", 61) for i in range(5)),
            artists=(Artist("artist1", "<Artist>", 3),),
            albums=(Album("album1", "<Album & One>", "Artist", 5),),
        )
        self.settings = SimpleNamespace(telegram_admin_ids=(100,), telegram_family_member_ids=(200,))
        self.context = SimpleNamespace(application=SimpleNamespace(bot_data={
            "telegram_settings": self.settings,
            "navidrome_client": self.client,
            "navidrome_callbacks": CallbackStore(),
            "navidrome_api_slots": asyncio.Semaphore(2),
        }))

    def update(self, user_id=200, args=None, callback_data=None):
        message = SimpleNamespace(reply_text=AsyncMock())
        user = SimpleNamespace(id=user_id)
        callback = SimpleNamespace(
            data=callback_data, from_user=user, answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        ) if callback_data is not None else None
        update = SimpleNamespace(
            effective_message=message, effective_user=user,
            callback_query=callback,
        )
        self.context.args = list(args or [])
        return update, message, callback

    def test_search_authorization_html_escape_and_navigation_buttons(self):
        update, message, _ = self.update(args=["anything"])
        asyncio.run(ndsearch_command(update, self.context))
        self.client.search.assert_called_once_with(
            "anything", song_count=5, artist_count=5, album_count=5
        )
        text = message.reply_text.await_args.args[0]
        self.assertIn("&lt;Song 0&gt;", text)
        self.assertIn("&lt;Artist&gt;", text)
        self.assertIn("&lt;Album &amp; One&gt;", text)
        markup = message.reply_text.await_args.kwargs["reply_markup"]
        self.assertIsInstance(markup, FakeMarkup)
        self.assertTrue(all(button.callback_data.startswith("nd:") for row in markup.inline_keyboard for button in row))

    def test_unauthorized_user_is_denied_without_api_call(self):
        update, message, _ = self.update(user_id=999, args=["secret query"])
        asyncio.run(ndsearch_command(update, self.context))
        message.reply_text.assert_awaited_once_with("Access denied.")
        self.client.search.assert_not_called()

    def test_album_pagination_and_album_detail_commands(self):
        self.client.get_albums.return_value = (Album("a2", "Album 2", "Artist", 1),)
        update, message, _ = self.update(args=["2"])
        asyncio.run(albums_command(update, self.context))
        self.client.get_albums.assert_called_once_with(5, 5)
        self.assertIn("Album 2", message.reply_text.await_args.args[0])

        self.client.get_album.return_value = AlbumDetails(
            Album("album-id", "<Details>", "Artist", 1),
            (Song("song-id", "Track", "Artist", "<Details>", 65),),
        )
        update, message, _ = self.update(args=["album-id"])
        asyncio.run(album_command(update, self.context))
        self.client.get_album.assert_called_once_with("album-id")
        rendered = message.reply_text.await_args.args[0]
        self.assertIn("&lt;Details&gt;", rendered)
        self.assertIn("1:05", rendered)

    def test_artist_pagination_uses_owner_bound_callback(self):
        self.client.get_artists.return_value = tuple(Artist(str(i), f"Artist {i}") for i in range(6))
        update, message, _ = self.update()
        asyncio.run(artists_command(update, self.context))
        markup = message.reply_text.await_args.kwargs["reply_markup"]
        callback_data = markup.inline_keyboard[0][0].callback_data
        update, _, callback = self.update(callback_data=callback_data)
        asyncio.run(navidrome_callback_handler(update, self.context))
        self.client.get_artists.assert_called_once()
        self.assertIn("Artist 5", callback.edit_message_text.await_args.args[0])
        callback.answer.assert_awaited_once()

    def test_album_callback_is_owner_bound_and_reads_only_indexed_album(self):
        update, message, _ = self.update(args=["query"])
        asyncio.run(ndsearch_command(update, self.context))
        markup = message.reply_text.await_args.kwargs["reply_markup"]
        album_button = next(button for row in markup.inline_keyboard for button in row
                            if button.callback_data.startswith("nd:album:"))
        self.client.get_album.return_value = AlbumDetails(
            Album("album1", "Title", "Artist", 0), ()
        )
        other_update, _, other_callback = self.update(user_id=100, callback_data=album_button.callback_data)
        asyncio.run(navidrome_callback_handler(other_update, self.context))
        other_callback.answer.assert_awaited_once_with("This Navidrome action is invalid or expired.", show_alert=True)
        self.client.get_album.assert_not_called()

        owner_update, _, owner_callback = self.update(user_id=200, callback_data=album_button.callback_data)
        asyncio.run(navidrome_callback_handler(owner_update, self.context))
        self.client.get_album.assert_called_once_with("album1")
        self.assertIn("Title", owner_callback.edit_message_text.await_args.args[0])

    def test_search_pagination_requests_next_offset(self):
        update, message, _ = self.update(args=["query"])
        asyncio.run(ndsearch_command(update, self.context))
        more_button = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.client.search.return_value = SearchResults(songs=(Song("s6", "Next song", "Artist"),))
        update, _, callback = self.update(callback_data=more_button.callback_data)
        asyncio.run(navidrome_callback_handler(update, self.context))
        self.assertEqual(self.client.search.call_count, 2)
        self.assertEqual(self.client.search.call_args.kwargs["song_offset"], 5)
        self.assertIn("Next song", callback.edit_message_text.await_args.args[0])

    def test_malformed_and_expired_callbacks_are_rejected(self):
        update, _, callback = self.update(callback_data="nd:album:bad")
        asyncio.run(navidrome_callback_handler(update, self.context))
        callback.answer.assert_awaited_once_with("Invalid or expired Navidrome action.", show_alert=True)

        expired = CallbackStore(ttl_seconds=0)
        token = expired.create(200, "album", {"album_id": "a1"})
        self.context.application.bot_data["navidrome_callbacks"] = expired
        update, _, callback = self.update(callback_data=f"nd:album:{token}")
        asyncio.run(navidrome_callback_handler(update, self.context))
        callback.answer.assert_awaited_once_with("This Navidrome action is invalid or expired.", show_alert=True)

    def test_authentication_failure_does_not_leak_credentials(self):
        self.client.search.side_effect = NavidromeAuthenticationError("private credential string")
        update, message, _ = self.update(args=["query"])
        asyncio.run(ndsearch_command(update, self.context))
        response = message.reply_text.await_args.args[0]
        self.assertIn("authentication failed", response)
        self.assertNotIn("private credential string", response)

    def test_missing_configuration_is_friendly_and_does_not_call_api(self):
        self.context.application.bot_data["navidrome_client"] = NavidromeClient(
            "http://127.0.0.1:4533", None, None
        )
        update, message, _ = self.update(args=["query"])
        asyncio.run(ndsearch_command(update, self.context))
        self.assertIn("NAVIDROME_USER", message.reply_text.await_args.args[0])
        self.assertIn("NAVIDROME_PASSWORD", message.reply_text.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
