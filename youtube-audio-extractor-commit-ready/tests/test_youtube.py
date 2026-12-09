"""Tests for downloader.youtube (network calls are mocked)."""

import unittest
from unittest.mock import MagicMock, patch

import yt_dlp

from downloader.youtube import (
    DownloadFailedError,
    VideoUnavailableError,
    _base_ydl_opts,
    get_video_info,
)


class TestGetVideoInfo(unittest.TestCase):
    def test_shared_yt_dlp_options_do_not_request_browser_cookies(self) -> None:
        options = _base_ydl_opts()
        self.assertNotIn("cookiesfrombrowser", options)
        self.assertNotIn("cookiefile", options)

    @patch("downloader.youtube.yt_dlp.YoutubeDL")
    def test_returns_expected_metadata(self, mock_ydl_class: MagicMock) -> None:
        mock_ydl = MagicMock()
        mock_ydl.extract_info.return_value = {
            "title": "Sample Title",
            "duration": 245,
            "uploader": "Sample Channel",
            "id": "abc12345678",
        }
        mock_ydl_class.return_value.__enter__.return_value = mock_ydl

        info = get_video_info("https://www.youtube.com/watch?v=abc12345678")

        self.assertEqual(info.title, "Sample Title")
        self.assertEqual(info.duration_seconds, 245)
        self.assertEqual(info.uploader, "Sample Channel")
        self.assertEqual(info.video_id, "abc12345678")

    @patch("downloader.youtube.yt_dlp.YoutubeDL")
    def test_private_video_raises_video_unavailable(self, mock_ydl_class: MagicMock) -> None:
        mock_ydl = MagicMock()
        mock_ydl.extract_info.side_effect = yt_dlp.utils.DownloadError(
            "ERROR: Private video. Sign in if you've been granted access."
        )
        mock_ydl_class.return_value.__enter__.return_value = mock_ydl

        with self.assertRaises(VideoUnavailableError):
            get_video_info("https://www.youtube.com/watch?v=privatevid1")

    @patch("downloader.youtube.yt_dlp.YoutubeDL")
    def test_generic_error_raises_download_failed(self, mock_ydl_class: MagicMock) -> None:
        mock_ydl = MagicMock()
        mock_ydl.extract_info.side_effect = yt_dlp.utils.DownloadError(
            "ERROR: Unable to download webpage: timed out"
        )
        mock_ydl_class.return_value.__enter__.return_value = mock_ydl

        with self.assertRaises(DownloadFailedError):
            get_video_info("https://www.youtube.com/watch?v=timeoutvid1")

    @patch("downloader.youtube.yt_dlp.YoutubeDL")
    def test_removed_video_raises_video_unavailable(self, mock_ydl_class: MagicMock) -> None:
        mock_ydl = MagicMock()
        mock_ydl.extract_info.side_effect = yt_dlp.utils.DownloadError(
            "ERROR: Video unavailable. This video has been removed by the uploader"
        )
        mock_ydl_class.return_value.__enter__.return_value = mock_ydl

        with self.assertRaises(VideoUnavailableError):
            get_video_info("https://www.youtube.com/watch?v=removedvid1")


if __name__ == "__main__":
    unittest.main()
