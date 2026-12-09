import hashlib
import json
import logging
import unittest
from io import BytesIO
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from services.navidrome_client import (
    Album,
    NavidromeAuthenticationError,
    NavidromeClient,
    NavidromeConfigurationError,
    NavidromeNotFoundError,
    NavidromeResponseError,
    NavidromeUnavailableError,
)


SECRET_PASSWORD = "private-passphrase"
SECRET_USERNAME = "private-user"


class FakeResponse:
    def __init__(self, data):
        self.data = json.dumps(data).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit=-1):
        return self.data


class NavidromeClientTests(unittest.TestCase):
    def client(self, payload=None, opener=None):
        if opener is None:
            opener = lambda _request, timeout: FakeResponse(payload or {
                "subsonic-response": {"status": "ok", "version": "1.16.1"}
            })
        return NavidromeClient(
            "http://127.0.0.1:4533", SECRET_USERNAME, SECRET_PASSWORD,
            timeout_seconds=3, opener=opener,
        )

    def test_ping_uses_subsonic_token_auth_and_json(self):
        captured = {}

        def opener(request, timeout):
            captured["url"] = request.full_url
            captured["timeout"] = timeout
            captured["headers"] = dict(request.header_items())
            return FakeResponse({"subsonic-response": {"status": "ok"}})

        self.assertTrue(self.client(opener=opener).verify_authentication())
        params = parse_qs(urlsplit(captured["url"]).query)
        salt = params["s"][0]
        self.assertEqual(params["u"][0], SECRET_USERNAME)
        self.assertEqual(params["t"][0], hashlib.md5(
            (SECRET_PASSWORD + salt).encode(), usedforsecurity=False
        ).hexdigest())
        self.assertEqual(params["f"], ["json"])
        self.assertEqual(params["c"], ["youtube-audio-extractor"])
        self.assertEqual(captured["timeout"], 3)

    def test_authentication_failure_is_safe(self):
        client = self.client({"subsonic-response": {
            "status": "failed", "error": {"code": 40, "message": "private response detail"}
        }})
        with self.assertRaises(NavidromeAuthenticationError) as caught:
            client.ping()
        self.assertNotIn(SECRET_PASSWORD, str(caught.exception))
        self.assertNotIn("private response detail", str(caught.exception))

    def test_http_auth_failure_and_server_unavailable(self):
        def unauthorized(_request, timeout):
            raise HTTPError("http://local", 401, "unauthorized", {}, None)
        with self.assertRaises(NavidromeAuthenticationError):
            self.client(opener=unauthorized).ping()

        def unavailable(_request, timeout):
            raise TimeoutError("private timeout detail")
        with self.assertRaises(NavidromeUnavailableError):
            self.client(opener=unavailable).ping()

        def connection_error(_request, timeout):
            raise URLError("connection refused")
        with self.assertRaises(NavidromeUnavailableError):
            self.client(opener=connection_error).ping()

    def test_missing_configuration_fails_before_network(self):
        client = NavidromeClient(None, SECRET_USERNAME, SECRET_PASSWORD, opener=lambda *_a, **_k: self.fail("called"))
        with self.assertRaises(NavidromeConfigurationError):
            client.ping()

    def test_invalid_server_url_is_rejected_without_credentials_in_error(self):
        client = NavidromeClient(
            "http://user:pass@127.0.0.1:bad", SECRET_USERNAME, SECRET_PASSWORD,
            opener=lambda *_a, **_k: self.fail("called"),
        )
        with self.assertRaises(NavidromeConfigurationError) as caught:
            client.ping()
        self.assertNotIn(SECRET_PASSWORD, str(caught.exception))

    def test_search_songs_artists_and_albums(self):
        payload = {"subsonic-response": {"status": "ok", "searchResult3": {
            "song": [{"id": "s1", "title": "<Track>", "artist": "<Artist>", "album": "Album", "duration": 97}],
            "artist": [{"id": "a1", "name": "Artist", "albumCount": 2}],
            "album": [{"id": "al1", "name": "Record", "artist": "Artist", "songCount": 8}],
        }}}
        client = self.client(payload)
        result = client.search("track")
        self.assertEqual(result.songs[0].title, "<Track>")
        self.assertEqual(result.songs[0].duration_seconds, 97)
        self.assertEqual(result.artists[0].album_count, 2)
        self.assertEqual(result.albums[0], Album("al1", "Record", "Artist", 8))

    def test_search_pagination_and_category_helpers(self):
        calls = []
        def opener(request, timeout):
            calls.append(parse_qs(urlsplit(request.full_url).query))
            return FakeResponse({"subsonic-response": {"status": "ok", "searchResult3": {"song": []}}})
        client = self.client(opener=opener)
        self.assertEqual(client.search_songs("query", offset=10, size=5), ())
        self.assertEqual(calls[0]["songOffset"], ["10"])
        self.assertEqual(calls[0]["artistCount"], ["0"])

    def test_get_artists_handles_index_groups_and_empty_lists(self):
        payload = {"subsonic-response": {"status": "ok", "artists": {"index": [
            {"name": "A", "artist": [{"id": "1", "name": "Artist A"}]},
            {"name": "B", "artist": [{"id": "2", "name": "Artist B"}]},
        ]}}}
        self.assertEqual([item.name for item in self.client(payload).get_artists()], ["Artist A", "Artist B"])
        empty = self.client({"subsonic-response": {"status": "ok", "artists": {"index": []}}})
        self.assertEqual(empty.get_artists(), ())

    def test_album_lists_details_song_duration_and_missing_tracks(self):
        calls = []
        payloads = [
            {"subsonic-response": {"status": "ok", "albumList2": {"album": [
                {"id": "al1", "name": "Album", "artist": "Artist", "songCount": 1}
            ]}}},
            {"subsonic-response": {"status": "ok", "album": {
                "id": "al1", "name": "Album", "artist": "Artist",
                "song": [{"id": "s1", "title": "Song", "duration": 61}],
            }}},
            {"subsonic-response": {"status": "ok", "song": {
                "id": "s1", "title": "Song", "artist": "Artist", "duration": 61,
            }}},
        ]
        def opener(request, timeout):
            calls.append(parse_qs(urlsplit(request.full_url).query))
            return FakeResponse(payloads.pop(0))
        client = self.client(opener=opener)
        self.assertEqual(client.get_albums(offset=5, size=5)[0].name, "Album")
        self.assertEqual(calls[0]["offset"], ["5"])
        details = client.get_album("al1")
        self.assertEqual(details.songs[0].duration_seconds, 61)
        self.assertEqual(client.get_song("s1").title, "Song")

        missing = self.client({"subsonic-response": {"status": "failed", "error": {"code": 70}}})
        with self.assertRaises(NavidromeNotFoundError):
            missing.get_song("missing")

    def test_empty_search_and_invalid_response(self):
        with self.assertRaises(ValueError):
            self.client().search(" ")
        self.assertEqual(self.client().search("no matches").songs, ())
        self.assertEqual(self.client().search("no matches").artists, ())
        with self.assertRaises(NavidromeResponseError):
            self.client({"unexpected": {}}).ping()
        with self.assertRaises(NavidromeResponseError):
            self.client({"subsonic-response": {"status": "ok", "searchResult3": {"song": "bad"}}}).search("x")

    def test_credentials_and_response_details_are_not_logged(self):
        client = self.client(opener=lambda *_a, **_k: (_ for _ in ()).throw(TimeoutError(SECRET_PASSWORD)))
        with self.assertLogs("services.navidrome_client", level=logging.WARNING) as captured:
            with self.assertRaises(NavidromeUnavailableError):
                client.ping()
        self.assertNotIn(SECRET_PASSWORD, captured.output[0])
        self.assertNotIn(SECRET_USERNAME, captured.output[0])


if __name__ == "__main__":
    unittest.main()
