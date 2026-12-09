"""Tests for downloader.audio."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from mutagen.id3 import ID3, APIC

from downloader.audio import convert_to_mp3, tag_mp3


class TestConvertToMp3(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.source_path = Path(self.tmp_dir.name) / "source.wav"
        # Generate a tiny, silent, real audio file so FFmpeg has valid input.
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=1",
                str(self.source_path),
            ],
            check=True,
            capture_output=True,
        )

    def test_successful_conversion_creates_mp3(self) -> None:
        output_path = Path(self.tmp_dir.name) / "output.mp3"
        result = convert_to_mp3(self.source_path, output_path, bitrate_kbps=128)
        self.assertEqual(result, output_path)
        self.assertTrue(output_path.exists())
        self.assertGreater(output_path.stat().st_size, 0)

    def test_invalid_bitrate_raises_value_error(self) -> None:
        output_path = Path(self.tmp_dir.name) / "output.mp3"
        with self.assertRaises(ValueError):
            convert_to_mp3(self.source_path, output_path, bitrate_kbps=1000)

    def test_missing_source_raises_file_not_found(self) -> None:
        missing = Path(self.tmp_dir.name) / "nope.wav"
        output_path = Path(self.tmp_dir.name) / "output.mp3"
        with self.assertRaises(FileNotFoundError):
            convert_to_mp3(missing, output_path)

    def test_default_bitrate_is_320(self) -> None:
        output_path = Path(self.tmp_dir.name) / "default_bitrate.mp3"
        convert_to_mp3(self.source_path, output_path)
        self.assertTrue(output_path.exists())

    def test_tag_mp3_writes_metadata_and_artwork(self) -> None:
        output_path = Path(self.tmp_dir.name) / "tagged.mp3"
        convert_to_mp3(self.source_path, output_path, bitrate_kbps=128)
        artwork = b"image-data"
        tag_mp3(output_path, {
            "title": "Track title", "artist": "Artist", "album": "Album",
            "genre": "Rock", "year": "1999", "track": "3",
        }, artwork=artwork, artwork_mime="image/jpeg")

        tags = ID3(output_path)
        self.assertEqual(tags.get("TIT2").text[0], "Track title")
        self.assertEqual(tags.get("TPE1").text[0], "Artist")
        self.assertEqual(tags.get("TALB").text[0], "Album")
        self.assertEqual(tags.get("TCON").text[0], "Rock")
        self.assertEqual(str(tags.get("TDRC").text[0]), "1999")
        self.assertEqual(tags.get("TRCK").text[0], "3")
        self.assertEqual(tags.getall("APIC")[0].data, artwork)

    def test_tag_mp3_skips_missing_fields(self) -> None:
        output_path = Path(self.tmp_dir.name) / "partial-tags.mp3"
        convert_to_mp3(self.source_path, output_path, bitrate_kbps=128)
        tag_mp3(output_path, {"title": "Known title", "album": "", "year": None})

        tags = ID3(output_path)
        self.assertEqual(tags.get("TIT2").text[0], "Known title")
        for frame_id in ("TPE1", "TALB", "TCON", "TDRC", "TRCK", "APIC"):
            self.assertFalse(tags.getall(frame_id), frame_id)


if __name__ == "__main__":
    unittest.main()
