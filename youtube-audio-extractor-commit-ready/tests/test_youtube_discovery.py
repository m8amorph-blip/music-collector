import asyncio
import io
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from services.configuration import get_settings
from services.telegram_discovery_handlers import _selection_keyboard, charts_command, ytsearch_command
from services.youtube_discovery import (
    BoundedTTLCache,
    ChartDiscoveryService,
    ChartResult,
    Country,
    InvalidSearchQueryError,
    MissingAPIKeyError,
    SUPPORTED_COUNTRIES,
    UnsupportedCountryError,
    VideoResult,
    YouTubeDataAPIClient,
    YouTubeNetworkError,
    YouTubeQuotaExceededError,
    YouTubeSearchService,
)


class FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit=-1):
        return self._body


class YouTubeDiscoveryTests(unittest.TestCase):
    def test_chart_provider_uses_regional_popular_music_endpoint(self):
        response = FakeResponse(
            {
                "items": [
                    {
                        "id": "video-1",
                        "snippet": {
                            "title": "Song",
                            "channelTitle": "Artist Channel",
                            "thumbnails": {"high": {"url": "https://i.ytimg.com/thumb.jpg"}},
                        },
                    }
                ]
            }
        )
        service = ChartDiscoveryService("unit-test-placeholder")
        with patch("services.youtube_discovery.urllib.request.urlopen", return_value=response) as mock_open:
            chart = service.popular_music("in")

        self.assertEqual(chart.country, SUPPORTED_COUNTRIES["IN"])
        self.assertEqual(chart.provider_name, "youtube_popular_music")
        self.assertEqual(len(chart.videos), 1)
        self.assertEqual(chart.videos[0].url, "https://www.youtube.com/watch?v=video-1")
        self.assertEqual(chart.videos[0].thumbnail_url, "https://i.ytimg.com/thumb.jpg")
        request = mock_open.call_args.args[0]
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
        self.assertEqual(urllib.parse.urlsplit(request.full_url).path, "/youtube/v3/videos")
        self.assertEqual(params["chart"], ["mostPopular"])
        self.assertEqual(params["videoCategoryId"], ["10"])
        self.assertEqual(params["regionCode"], ["IN"])
        self.assertEqual(params["maxResults"], ["5"])

    def test_country_selection_and_unsupported_country(self):
        service = ChartDiscoveryService("unit-test-placeholder")
        with patch(
            "services.youtube_discovery.urllib.request.urlopen",
            side_effect=[FakeResponse({"items": []}), FakeResponse({"items": []})],
        ):
            self.assertEqual(service.popular_music().country.name, "India")
            self.assertEqual(service.popular_music("gb").country.name, "United Kingdom")
        with self.assertRaises(UnsupportedCountryError):
            service.popular_music("ZZ")

    def test_search_returns_video_fields_and_requests_video_only_five(self):
        response = FakeResponse(
            {
                "items": [
                    {
                        "id": {"kind": "youtube#video", "videoId": "search-1"},
                        "snippet": {
                            "title": "Search Song",
                            "channelTitle": "Search Artist",
                            "thumbnails": {"medium": {"url": "https://i.ytimg.com/search.jpg"}},
                        },
                    }
                ]
            }
        )
        service = YouTubeSearchService("unit-test-placeholder")
        with patch("services.youtube_discovery.urllib.request.urlopen", return_value=response) as mock_open:
            results = service.search("  Search Song Artist  ")

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].title, "Search Song")
        self.assertEqual(results[0].channel, "Search Artist")
        self.assertEqual(results[0].video_id, "search-1")
        self.assertEqual(results[0].url, "https://www.youtube.com/watch?v=search-1")
        self.assertEqual(results[0].thumbnail_url, "https://i.ytimg.com/search.jpg")
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(mock_open.call_args.args[0].full_url).query)
        self.assertEqual(params["type"], ["video"])
        self.assertEqual(params["maxResults"], ["5"])
        self.assertEqual(params["q"], ["Search Song Artist"])

    def test_empty_overlong_and_control_character_queries_are_rejected(self):
        service = YouTubeSearchService("unit-test-placeholder")
        for query in ("", "  ", "x" * 201, "song\nartist"):
            with self.subTest(query_length=len(query)), self.assertRaises(InvalidSearchQueryError):
                service.search(query)

    def test_missing_api_key_fails_without_network_access(self):
        with patch("services.youtube_discovery.urllib.request.urlopen") as mock_open:
            with self.assertRaises(MissingAPIKeyError):
                YouTubeSearchService(None).search("a song")
            with self.assertRaises(MissingAPIKeyError):
                ChartDiscoveryService("").popular_music("IN")
        mock_open.assert_not_called()

    def test_quota_error_is_classified_without_exposing_api_response(self):
        body = json.dumps(
            {"error": {"errors": [{"reason": "quotaExceeded"}], "message": "private detail"}}
        ).encode()
        failure = urllib.error.HTTPError(
            "https://www.googleapis.com/youtube/v3/search", 403, "Forbidden", {}, io.BytesIO(body)
        )
        client = YouTubeDataAPIClient("unit-test-placeholder")
        with patch("services.youtube_discovery.urllib.request.urlopen", side_effect=failure):
            with self.assertRaises(YouTubeQuotaExceededError) as caught:
                client.get("search", {"q": "song"})
        self.assertNotIn("private detail", str(caught.exception))

    def test_network_error_is_classified_without_echoing_request(self):
        client = YouTubeDataAPIClient("unit-test-placeholder")
        with patch(
            "services.youtube_discovery.urllib.request.urlopen",
            side_effect=urllib.error.URLError("offline"),
        ):
            with self.assertRaises(YouTubeNetworkError) as caught:
                client.get("search", {"q": "song"})
        self.assertNotIn("unit-test-placeholder", str(caught.exception))

    def test_identical_requests_are_cached_until_expiry(self):
        now = [0.0]
        cache = BoundedTTLCache(ttl_seconds=30, max_entries=4, clock=lambda: now[0])
        service = YouTubeSearchService("unit-test-placeholder", cache=cache)
        response = FakeResponse({"items": []})
        with patch("services.youtube_discovery.urllib.request.urlopen", return_value=response) as mock_open:
            service.search("Same Query")
            service.search("same query")
            self.assertEqual(mock_open.call_count, 1)
            now[0] = 31.0
            service.search("same query")
            self.assertEqual(mock_open.call_count, 2)

    def test_cache_is_bounded_and_does_not_cache_failures(self):
        cache = BoundedTTLCache(ttl_seconds=30, max_entries=2)
        loads = []

        def loader(value):
            def load():
                loads.append(value)
                return value
            return load

        cache.get_or_load("a", loader("a"))
        cache.get_or_load("b", loader("b"))
        cache.get_or_load("c", loader("c"))
        self.assertEqual(len(cache._entries), 2)
        with self.assertRaises(RuntimeError):
            cache.get_or_load("failure", lambda: (_ for _ in ()).throw(RuntimeError("fail")))
        self.assertNotIn("failure", cache._entries)


class TelegramDiscoveryHandlerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        settings = get_settings(
            env_file=root / "missing.env",
            environ={"TELEGRAM_ADMIN_IDS": "101", "TELEGRAM_FAMILY_MEMBER_IDS": "202"},
            project_root=root,
        )
        self.chart_service = Mock()
        self.search_service = Mock()
        self.chart_service.supported_countries = tuple(SUPPORTED_COUNTRIES.values())
        self.state_database = Mock()

        def make_selections(user_id, source, videos, explicit_playlist_name=None):
            return [
                {
                    "selection_id": f"selection-{index}",
                    "video_id": video.video_id,
                    "title": video.title,
                    "channel": video.channel,
                }
                for index, video in enumerate(videos, start=1)
            ]

        self.state_database.create_youtube_selections.side_effect = make_selections
        self.context_base = {
            "telegram_settings": settings,
            "chart_discovery": self.chart_service,
            "youtube_search": self.search_service,
            "state_database": self.state_database,
        }

    def request(self, user_id=202, args=None):
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id) if user_id is not None else None,
            effective_message=message,
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data=self.context_base),
            args=args or [],
        )
        return update, context, message

    def test_unauthorized_users_cannot_call_discovery_commands(self):
        update, context, message = self.request(user_id=999, args=["song"])
        asyncio.run(ytsearch_command(update, context))
        message.reply_text.assert_awaited_once_with("Access denied.")
        self.search_service.search.assert_not_called()

        update, context, message = self.request(user_id=999)
        asyncio.run(charts_command(update, context))
        message.reply_text.assert_awaited_once_with("Access denied.")
        self.chart_service.popular_music.assert_not_called()

    def test_charts_uses_selected_region_and_escapes_result_html(self):
        self.chart_service.popular_music.return_value = ChartResult(
            Country("GB", "United Kingdom"),
            (VideoResult("<Song & Title>", "<Official Channel>", "video-1", "https://www.youtube.com/watch?v=video-1"),),
            "youtube_popular_music",
        )
        update, context, message = self.request(args=["gb"])
        with patch("services.telegram_discovery_handlers._selection_keyboard", return_value="keyboard"):
            asyncio.run(charts_command(update, context))
        self.chart_service.popular_music.assert_called_once_with("gb")
        response = message.reply_text.await_args.args[0]
        self.assertIn("YouTube popular music videos", response)
        self.assertIn("not official industry chart rankings", response)
        self.assertIn("&lt;Song &amp; Title&gt;", response)
        self.assertNotIn("<Song & Title>", response)
        self.assertEqual(
            message.reply_text.await_args.kwargs,
            {"parse_mode": "HTML", "reply_markup": "keyboard"},
        )
        self.state_database.create_youtube_selections.assert_called_once_with(
            202, "charts", self.chart_service.popular_music.return_value.videos
        )

    def test_empty_chart_and_unsupported_country_are_friendly(self):
        self.chart_service.popular_music.return_value = ChartResult(
            SUPPORTED_COUNTRIES["IN"], (), "youtube_popular_music"
        )
        update, context, message = self.request()
        asyncio.run(charts_command(update, context))
        self.assertIn("No popular music videos", message.reply_text.await_args.args[0])

        self.chart_service.popular_music.side_effect = UnsupportedCountryError("unsupported")
        update, context, message = self.request(args=["ZZ"])
        asyncio.run(charts_command(update, context))
        self.assertIn("IN (India)", message.reply_text.await_args.args[0])

    def test_chart_api_errors_are_handled_without_detail_leak(self):
        self.chart_service.popular_music.side_effect = MissingAPIKeyError("do not leak")
        update, context, message = self.request()
        asyncio.run(charts_command(update, context))
        response = message.reply_text.await_args.args[0]
        self.assertIn("YOUTUBE_API_KEY", response)
        self.assertNotIn("do not leak", response)

        self.chart_service.popular_music.side_effect = YouTubeQuotaExceededError("secret detail")
        update, context, message = self.request()
        asyncio.run(charts_command(update, context))
        self.assertIn("quota is exhausted", message.reply_text.await_args.args[0])

    def test_search_command_escapes_query_and_shows_video_and_thumbnail(self):
        self.search_service.search.return_value = (
            VideoResult(
                "<Song & Title>",
                "Artist <Channel>",
                "video-2",
                "https://www.youtube.com/watch?v=video-2",
                "https://i.ytimg.com/thumb.jpg?x=1&y=2",
            ),
        )
        update, context, message = self.request(args=["<Song", "&", "Artist>"])
        with patch("services.telegram_discovery_handlers._selection_keyboard", return_value="keyboard"):
            asyncio.run(ytsearch_command(update, context))
        self.search_service.search.assert_called_once_with("<Song & Artist>")
        response = message.reply_text.await_args.args[0]
        self.assertIn("&lt;Song &amp; Title&gt;", response)
        self.assertIn("Artist &lt;Channel&gt;", response)
        self.assertIn("https://i.ytimg.com/thumb.jpg?x=1&amp;y=2", response)
        self.assertNotIn("<Song & Title>", response)
        self.state_database.create_youtube_selections.assert_called_once_with(
            202, "search", self.search_service.search.return_value
        )

    def test_search_accepts_only_configured_explicit_playlist(self):
        self.search_service.search.return_value = (
            VideoResult("Song", "Artist", "video-2", "https://youtu.be/video-2"),
        )
        self.state_database.get_playlist_mapping.return_value = {"playlist_name": "Rock"}
        self.state_database.list_playlist_mappings.return_value = [{"playlist_name": "Rock"}]
        update, context, message = self.request(args=["song", "--playlist", "Rock"])
        asyncio.run(ytsearch_command(update, context))
        self.state_database.create_youtube_selections.assert_called_once_with(
            202, "search", self.search_service.search.return_value, explicit_playlist_name="Rock"
        )

        self.search_service.search.reset_mock()
        self.state_database.create_youtube_selections.reset_mock()
        self.state_database.get_playlist_mapping.return_value = None
        update, context, message = self.request(args=["song", "--playlist", "missing"])
        asyncio.run(ytsearch_command(update, context))
        self.assertIn("not configured", message.reply_text.await_args.args[0])
        self.search_service.search.assert_not_called()
        self.state_database.create_youtube_selections.assert_not_called()

    def test_inline_selection_button_uses_internal_uuid_callback_data(self):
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
            markup = _selection_keyboard(
                [{"selection_id": selection_id, "title": "Song", "video_id": "stable-id"}]
            )
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, f"sel:{selection_id}")

    def test_invalid_search_and_network_error_are_handled(self):
        self.search_service.search.side_effect = InvalidSearchQueryError("Enter a search term.")
        update, context, message = self.request(args=[])
        asyncio.run(ytsearch_command(update, context))
        self.assertIn("Enter a search term", message.reply_text.await_args.args[0])

        self.search_service.search.side_effect = YouTubeNetworkError("do not leak details")
        update, context, message = self.request(args=["song"])
        asyncio.run(ytsearch_command(update, context))
        response = message.reply_text.await_args.args[0]
        self.assertIn("could not be reached", response)
        self.assertNotIn("do not leak", response)


if __name__ == "__main__":
    unittest.main()
