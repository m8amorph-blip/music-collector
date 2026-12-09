import csv
import multiprocessing
import tempfile
import threading
import unittest
from unittest.mock import patch
from pathlib import Path

from services.csv_repository import (
    CSVRepository, DuplicateRecordError, EXPECTED_HEADERS, RECORD_ID_HEADER,
)


def write_sample(path: Path, rows: list[dict[str, str]], headers=None):
    headers = headers or list(EXPECTED_HEADERS)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=headers)
        writer.writeheader()
        writer.writerows(rows)


def sample_row(title="東京, 'Idol'"):
    return {
        "Category": "Anime songs", "Search Keyword": "YOASOBI, live",
        "Song / Performance": title, "Artist": "YOASOBI",
        "YouTube Views": "123", "Video URL": "https://youtu.be/abcdefghijk",
        "Collection Status": "Completed", "YouTube Result Title": '「アイドル」, Official',
        "YouTube Channel": "YOASOBI", "Download Status": "Completed",
        "Audio File": "/music/東京.mp3",
    }


def _process_add_record(path: str, title: str, queue) -> None:
    try:
        CSVRepository(Path(path)).add_record(sample_row(title))
        queue.put(None)
    except Exception as exc:
        queue.put(repr(exc))


class CSVRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "master.csv"
        self.repo = CSVRepository(self.path)

    def test_header_whitespace_bom_unicode_and_quoted_commas(self):
        row = sample_row()
        headers = [f" {key} " for key in EXPECTED_HEADERS]
        write_sample(self.path, [{f" {k} ": v for k, v in row.items()}], headers)
        rows, normalized = self.repo.read()
        self.assertEqual(tuple(normalized), EXPECTED_HEADERS)
        self.assertEqual(rows[0]["Song / Performance"], "東京, 'Idol'")
        self.assertEqual(rows[0]["YouTube Result Title"], '「アイドル」, Official')

    def test_duplicate_detection_and_add_rejection(self):
        row = sample_row()
        write_sample(self.path, [row, dict(row, **{"Search Keyword": "another query"})])
        self.assertEqual(self.repo.duplicate_groups(), [[2, 3]])
        with self.assertRaises(DuplicateRecordError):
            self.repo.add_record(row)

    def test_stable_ids_and_original_csv_backup(self):
        write_sample(self.path, [sample_row(), sample_row("夜に駆ける")])
        original = self.path.read_bytes()
        generated, backup = self.repo.ensure_record_ids()
        self.assertEqual(generated, 2)
        self.assertIsNotNone(backup)
        self.assertEqual(backup.read_bytes(), original)
        first, headers = self.repo.read()
        ids = [row[RECORD_ID_HEADER] for row in first]
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(self.repo.ensure_record_ids(), (0, None))
        second, _ = self.repo.read()
        self.assertEqual([row[RECORD_ID_HEADER] for row in second], ids)

    def test_backup_sync_uses_writable_binary_file(self):
        write_sample(self.path, [sample_row()])
        original_open = Path.open
        backup_modes = []

        def recording_open(path, mode="r", *args, **kwargs):
            if path.suffix == ".bak":
                backup_modes.append(mode)
            return original_open(path, mode, *args, **kwargs)

        with patch.object(Path, "open", recording_open):
            backup = self.repo._backup_unlocked()

        self.assertEqual(backup_modes, ["rb+"])
        self.assertEqual(backup.read_bytes(), self.path.read_bytes())

    def test_windows_atomic_write_skips_unsupported_directory_fsync(self):
        with patch("services.csv_repository.os.name", "nt"):
            self.repo._save_unlocked([], list(EXPECTED_HEADERS), backup_first=False)

        self.assertTrue(self.path.is_file())
        rows, headers = self.repo.read()
        self.assertEqual(rows, [])
        self.assertEqual(headers, list(EXPECTED_HEADERS))

    def test_mutation_creates_backup_and_preserves_completed_file_fields(self):
        row = sample_row()
        row[RECORD_ID_HEADER] = "track-1"
        write_sample(self.path, [row], list(EXPECTED_HEADERS) + [RECORD_ID_HEADER])
        old_bytes = self.path.read_bytes()
        self.assertTrue(self.repo.update_record("track-1", {
            "Download Status": "Failed", "Audio File": "", "YouTube Views": "456"
        }))
        updated, _ = self.repo.read()
        self.assertEqual(updated[0]["Download Status"], "Completed")
        self.assertEqual(updated[0]["Audio File"], "/music/東京.mp3")
        self.assertEqual(updated[0]["YouTube Views"], "456")
        backups = list((Path(self.tmp.name) / "csv_backups").glob("*.bak"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), old_bytes)

    def test_threaded_adds_are_serialized(self):
        write_sample(self.path, [])
        errors = []
        def add(name):
            try:
                self.repo.add_record(sample_row(name))
            except Exception as exc:  # pragma: no cover - surfaced by assertion
                errors.append(exc)
        threads = [threading.Thread(target=add, args=(f"Song {i}",)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        rows, _ = self.repo.read()
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 8)

    def test_process_file_lock_prevents_lost_updates(self):
        write_sample(self.path, [])
        context = multiprocessing.get_context("spawn")
        queue = context.Queue()
        processes = [context.Process(target=_process_add_record,
                                     args=(str(self.path), f"Process song {i}", queue))
                     for i in range(2)]
        for process in processes:
            process.start()
        for process in processes:
            process.join(10)
        self.assertTrue(all(process.exitcode == 0 for process in processes))
        self.assertEqual([queue.get(timeout=2) for _ in processes], [None, None])
        rows, _ = self.repo.read()
        self.assertEqual(len(rows), 2)

    def test_snapshot_merge_preserves_other_writers_and_detects_same_cell_conflicts(self):
        row = sample_row()
        row[RECORD_ID_HEADER] = "track-1"
        write_sample(self.path, [row], list(EXPECTED_HEADERS) + [RECORD_ID_HEADER])
        original, headers = self.repo.read()
        self.repo.add_record(sample_row("Concurrent addition"))
        desired = [item.copy() for item in original]
        desired[0]["YouTube Views"] = "456"
        merged, _ = self.repo.merge_snapshot(original, desired, headers)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["YouTube Views"], "456")
        self.assertIn("Concurrent addition", [item["Song / Performance"] for item in merged])

        stale_original, stale_headers = self.repo.read()
        changed_by_other = [item.copy() for item in stale_original]
        changed_by_other[0]["YouTube Views"] = "789"
        self.repo.merge_snapshot(stale_original, changed_by_other, stale_headers)
        stale_desired = [item.copy() for item in stale_original]
        stale_desired[0]["YouTube Views"] = "999"
        from services.csv_repository import ConcurrentCSVUpdateError
        with self.assertRaises(ConcurrentCSVUpdateError):
            self.repo.merge_snapshot(stale_original, stale_desired, stale_headers)

    def test_atomic_replace_failure_leaves_original_and_backup(self):
        from unittest.mock import patch
        write_sample(self.path, [sample_row()])
        original = self.path.read_bytes()
        with patch("services.csv_repository.os.replace", side_effect=OSError("simulated")):
            with self.assertRaises(OSError):
                self.repo.mutate(lambda rows, _headers: rows[0].update({"YouTube Views": "9"}))
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(len(list((Path(self.tmp.name) / "csv_backups").glob("*.bak"))), 1)

    def test_existing_csv_clients_accept_additive_id_column(self):
        row = sample_row()
        row[RECORD_ID_HEADER] = "stable-id"
        write_sample(self.path, [row], list(EXPECTED_HEADERS) + [RECORD_ID_HEADER])
        from youtube_csv_batch_downloader_fixed import read_csv as read_batch
        from youtube_highest_views import read_csv as read_collector
        batch_rows, batch_headers = read_batch(self.path)
        collector_rows, collector_headers = read_collector(self.path)
        self.assertEqual(batch_rows[0][RECORD_ID_HEADER], "stable-id")
        self.assertIn(RECORD_ID_HEADER, batch_headers)
        self.assertEqual(collector_rows[0][RECORD_ID_HEADER], "stable-id")
        self.assertIn(RECORD_ID_HEADER, collector_headers)


if __name__ == "__main__":
    unittest.main()
