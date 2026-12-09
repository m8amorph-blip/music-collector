"""Tests for utils.validator."""

import unittest

from utils.validator import is_valid_youtube_url


class TestIsValidYoutubeUrl(unittest.TestCase):
    def test_standard_watch_url(self) -> None:
        self.assertTrue(is_valid_youtube_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ"))

    def test_watch_url_with_extra_params(self) -> None:
        self.assertTrue(
            is_valid_youtube_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=30s&list=PL1")
        )

    def test_short_url(self) -> None:
        self.assertTrue(is_valid_youtube_url("https://youtu.be/dQw4w9WgXcQ"))

    def test_mobile_url(self) -> None:
        self.assertTrue(is_valid_youtube_url("https://m.youtube.com/watch?v=dQw4w9WgXcQ"))

    def test_shorts_url(self) -> None:
        self.assertTrue(is_valid_youtube_url("https://www.youtube.com/shorts/dQw4w9WgXcQ"))

    def test_embed_url(self) -> None:
        self.assertTrue(is_valid_youtube_url("https://www.youtube.com/embed/dQw4w9WgXcQ"))

    def test_playlist_without_video_id_is_invalid(self) -> None:
        self.assertFalse(is_valid_youtube_url("https://www.youtube.com/playlist?list=PL123"))

    def test_non_youtube_host_is_invalid(self) -> None:
        self.assertFalse(is_valid_youtube_url("https://vimeo.com/12345"))

    def test_garbage_string_is_invalid(self) -> None:
        self.assertFalse(is_valid_youtube_url("this is not a url"))

    def test_empty_string_is_invalid(self) -> None:
        self.assertFalse(is_valid_youtube_url(""))

    def test_none_is_invalid(self) -> None:
        self.assertFalse(is_valid_youtube_url(None))  # type: ignore[arg-type]

    def test_wrong_length_video_id_is_invalid(self) -> None:
        self.assertFalse(is_valid_youtube_url("https://www.youtube.com/watch?v=short"))

    def test_http_scheme_is_accepted(self) -> None:
        self.assertTrue(is_valid_youtube_url("http://www.youtube.com/watch?v=dQw4w9WgXcQ"))

    def test_ftp_scheme_is_rejected(self) -> None:
        self.assertFalse(is_valid_youtube_url("ftp://www.youtube.com/watch?v=dQw4w9WgXcQ"))


if __name__ == "__main__":
    unittest.main()
