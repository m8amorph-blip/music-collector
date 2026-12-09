import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import yt_dlp

from downloader.audio import AudioConversionError, convert_to_mp3
from downloader.youtube import DownloadFailedError, cleanup_download_source, download_audio_source


class DownloaderSafetyTests(unittest.TestCase):
    def test_failed_download_cleans_only_its_attempt_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_root = Path(tmp) / ".tmp"
            temp_root.mkdir()
            legacy_file = temp_root / "preexisting.webm"
            legacy_file.write_bytes(b"preserve")
            mock_ydl = MagicMock()
            with patch("downloader.youtube.TEMP_DIR", temp_root), patch(
                "downloader.youtube.yt_dlp.YoutubeDL"
            ) as ydl_class:
                def partial_then_fail(*_args, **_kwargs):
                    template = ydl_class.call_args.args[0]["outtmpl"]
                    partial = Path(template.replace("%(id)s", "abc123").replace("%(ext)s", "webm"))
                    partial.write_bytes(b"partial")
                    raise yt_dlp.utils.DownloadError("network failed")
                mock_ydl.extract_info.side_effect = partial_then_fail
                ydl_class.return_value.__enter__.return_value = mock_ydl
                with self.assertRaises(DownloadFailedError):
                    download_audio_source("https://youtu.be/abcdefghijk")
            self.assertEqual(legacy_file.read_bytes(), b"preserve")
            self.assertEqual(list(temp_root.iterdir()), [legacy_file])

    def test_cleanup_removes_only_returned_attempt_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".tmp"
            attempt = root / "download-test"
            attempt.mkdir(parents=True)
            source = attempt / "song.webm"
            source.write_bytes(b"source")
            untouched = root / "old.webm"
            untouched.write_bytes(b"old")
            with patch("downloader.youtube.TEMP_DIR", root):
                cleanup_download_source(source)
            self.assertFalse(attempt.exists())
            self.assertTrue(untouched.exists())

    def test_failed_ffmpeg_does_not_publish_partial_final_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.webm"
            source.write_bytes(b"source")
            output = root / "song.mp3"
            def fail(command, **_kwargs):
                Path(command[-1]).write_bytes(b"partial mp3")
                return SimpleNamespace(returncode=1, stderr="conversion failed")
            with patch("downloader.audio.subprocess.run", side_effect=fail):
                with self.assertRaises(AudioConversionError):
                    convert_to_mp3(source, output, 128)
            self.assertFalse(output.exists())
            self.assertEqual(list(root.glob(".*.tmp.mp3")), [])

    def test_existing_final_audio_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.webm"
            source.write_bytes(b"source")
            output = root / "song.mp3"
            output.write_bytes(b"original")
            with patch("downloader.audio.subprocess.run") as run:
                with self.assertRaises(AudioConversionError):
                    convert_to_mp3(source, output, 128)
            run.assert_not_called()
            self.assertEqual(output.read_bytes(), b"original")

    def test_existing_app_pipeline_remains_usable_with_mocked_dependencies(self):
        from downloader.youtube import VideoInfo
        import app
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = root / ".tmp" / "download-test"
            source_dir.mkdir(parents=True)
            source = source_dir / "source.webm"
            source.write_bytes(b"source")
            output_dir = root / "category"
            with patch("app.has_sufficient_disk_space", return_value=True), \
                 patch("app.get_video_info", return_value=VideoInfo("Song", 61, "Artist", "abc")), \
                 patch("app.download_audio_source", return_value=source), \
                 patch("app.convert_to_mp3", side_effect=lambda _src, dst, **_kw: dst.write_bytes(b"mp3") or dst), \
                 patch("app.tag_mp3") as tagger, \
                 patch("app.cleanup_download_source") as cleanup:
                result = app.run("https://youtu.be/abcdefghijk", 192, output_dir)
            self.assertEqual(result, output_dir / "Song.mp3")
            self.assertEqual(result.read_bytes(), b"mp3")
            cleanup.assert_called_once_with(source)
            tagger.assert_called_once()


if __name__ == "__main__":
    unittest.main()
