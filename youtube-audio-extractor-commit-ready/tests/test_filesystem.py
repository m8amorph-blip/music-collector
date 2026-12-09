"""Tests for utils.filesystem."""

import tempfile
import unittest
from pathlib import Path

from utils.filesystem import (
    get_unique_path,
    has_sufficient_disk_space,
    remove_file_if_exists,
    sanitize_filename,
)


class TestSanitizeFilename(unittest.TestCase):
    def test_removes_illegal_characters(self) -> None:
        self.assertEqual(sanitize_filename('My:Video<Test>?"|'), "MyVideoTest")

    def test_collapses_whitespace(self) -> None:
        self.assertEqual(sanitize_filename("Too    many   spaces"), "Too many spaces")

    def test_empty_input_gets_fallback(self) -> None:
        self.assertEqual(sanitize_filename('???"""'), "audio_download")

    def test_truncates_long_names(self) -> None:
        long_name = "a" * 300
        self.assertEqual(len(sanitize_filename(long_name, max_length=50)), 50)

    def test_normal_title_is_unchanged(self) -> None:
        self.assertEqual(sanitize_filename("Great Song Live 2024"), "Great Song Live 2024")


class TestGetUniquePath(unittest.TestCase):
    def test_returns_same_path_when_free(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            result = get_unique_path(directory, "song.mp3")
            self.assertEqual(result, directory / "song.mp3")

    def test_appends_counter_on_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "song.mp3").touch()
            result = get_unique_path(directory, "song.mp3")
            self.assertEqual(result, directory / "song (1).mp3")

    def test_increments_past_multiple_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "song.mp3").touch()
            (directory / "song (1).mp3").touch()
            result = get_unique_path(directory, "song.mp3")
            self.assertEqual(result, directory / "song (2).mp3")


class TestDiskSpace(unittest.TestCase):
    def test_zero_bytes_required_always_true(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(has_sufficient_disk_space(Path(tmp), required_bytes=0))

    def test_absurd_requirement_returns_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            huge = 10**18  # an exabyte; no test machine has this free
            self.assertFalse(has_sufficient_disk_space(Path(tmp), required_bytes=huge))


class TestRemoveFileIfExists(unittest.TestCase):
    def test_removes_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            file_path = Path(tmp) / "temp.tmp"
            file_path.touch()
            remove_file_if_exists(file_path)
            self.assertFalse(file_path.exists())

    def test_missing_file_does_not_raise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            file_path = Path(tmp) / "does_not_exist.tmp"
            remove_file_if_exists(file_path)  # should not raise


if __name__ == "__main__":
    unittest.main()
