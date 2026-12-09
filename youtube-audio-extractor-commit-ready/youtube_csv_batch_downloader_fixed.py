#!/usr/bin/env python3
"""
YouTube audio downloader with two modes:
  1. CSV batch mode: read Video URL values and process them sequentially.
  2. Manual mode: enter one URL interactively or pass --url.

Place this file beside the existing app.py and its config/, downloader/,
and utils/ packages. It reuses app.run() for downloading and MP3 conversion.

Only download audio you own or are authorized to download.
"""

import argparse
import csv
import sys
from pathlib import Path

from app import AppError, run
from config.settings import DEFAULT_BITRATE_KBPS, DOWNLOADS_DIR, MASTER_CSV_PATH, SUPPORTED_BITRATES
from services.csv_repository import CSVRepository, RECORD_ID_HEADER
from utils.filesystem import ensure_app_directories, is_ffmpeg_available, sanitize_filename
from utils.validator import is_valid_youtube_url

STATUS_COLUMN = "Download Status"
FILE_COLUMN = "Audio File"


def read_csv(csv_path):
    if csv_path.resolve() == MASTER_CSV_PATH.resolve():
        return CSVRepository(csv_path).read()
    # skipinitialspace=True is important: the source CSV has spaces after
    # delimiters and some quoted titles/paths contain commas.
    with csv_path.open("r", newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle, skipinitialspace=True)
        if not reader.fieldnames:
            raise ValueError("The CSV is empty or has no header row.")

        fields = [name.strip() for name in reader.fieldnames]
        rows = []
        for line_number, raw_row in enumerate(reader, start=2):
            if None in raw_row:
                raise ValueError(
                    f"Malformed CSV row near line {line_number}: "
                    "found more columns than the header."
                )
            row = {
                key.strip(): value.strip() if isinstance(value, str) else value
                for key, value in raw_row.items() if key is not None
            }
            rows.append(row)

    if "Video URL" not in fields:
        raise ValueError('The CSV must contain a "Video URL" column.')

    for column in (STATUS_COLUMN, FILE_COLUMN):
        if column not in fields:
            fields.append(column)
            for row in rows:
                row[column] = ""
    return rows, fields


def save_csv(csv_path, rows, fields, original_rows=None):
    if original_rows is not None and RECORD_ID_HEADER in fields:
        repository = CSVRepository(csv_path)
        merged, _ = repository.merge_snapshot(original_rows, rows, fields)
        return merged
    temp_path = csv_path.with_suffix(csv_path.suffix + ".tmp")
    with temp_path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    temp_path.replace(csv_path)
    return rows


def category_output_dir(base_dir, category):
    safe_category = sanitize_filename((category or "Uncategorized").strip())
    return base_dir / (safe_category or "Uncategorized")


def manual_download(url, args):
    url = (url or "").strip()
    if not is_valid_youtube_url(url):
        print("Invalid or unsupported YouTube video URL.", file=sys.stderr)
        return 2

    category = args.category or "Manual"
    destination = category_output_dir(args.output_dir, category)
    try:
        final_path = run(url, bitrate_kbps=args.bitrate, output_dir=destination)
    except AppError as exc:
        print(f"\nDownload failed: {exc}", file=sys.stderr)
        return 1

    print(f"\nSuccess! MP3 saved to: {final_path}")
    return 0


def batch_download(args):
    csv_path = Path(args.input).expanduser()
    if not csv_path.is_file():
        print(f"CSV not found: {csv_path}", file=sys.stderr)
        return 2

    try:
        rows, fields = read_csv(csv_path)
    except (OSError, ValueError, csv.Error) as exc:
        print(f"Could not read CSV: {exc}", file=sys.stderr)
        return 2

    original_rows = [row.copy() for row in rows]

    pending = []
    for i, row in enumerate(rows):
        url = (row.get("Video URL") or "").strip()
        status = (row.get(STATUS_COLUMN) or "").strip()
        if not url:
            if not status:
                row[STATUS_COLUMN] = "Skipped: no video URL"
            continue
        if status == "Completed":
            continue
        # This status was written when the URL was empty. If a URL has since
        # been added, treat the row as pending rather than silently skipping it.
        stale_missing_url_status = status.lower().startswith("skipped: no video url")
        if status and not stale_missing_url_status and not args.retry_failed:
            continue
        pending.append(i)

    if args.limit is not None:
        pending = pending[:max(0, args.limit)]

    if not pending:
        save_csv(csv_path, rows, fields, original_rows)
        print("No pending downloads found.")
        return 0

    print(f"Found {len(pending)} pending download(s). Processing one at a time.")
    completed = failed = 0

    try:
        for count, index in enumerate(pending, start=1):
            row = rows[index]
            url = (row.get("Video URL") or "").strip()
            song = (row.get("Song / Performance")
                    or row.get("YouTube Result Title") or url).strip()
            artist = (row.get("Artist") or "").strip()
            destination = category_output_dir(
                args.output_dir, row.get("Category") or "Uncategorized"
            )

            print(f"\n[{count}/{len(pending)}] {song}" +
                  (f" — {artist}" if artist else ""))

            if not is_valid_youtube_url(url):
                row[STATUS_COLUMN] = "Invalid URL"
                row[FILE_COLUMN] = ""
                failed += 1
                print("  Skipped: invalid or unsupported YouTube URL.")
            else:
                try:
                    final_path = run(
                        url,
                        bitrate_kbps=args.bitrate,
                        output_dir=destination,
                        metadata={
                            "title": row.get("Song / Performance"),
                            "artist": row.get("Artist"),
                            "album": row.get("Album"),
                            "genre": row.get("Genre"),
                            "year": row.get("Year"),
                            "track": row.get("Track number") or row.get("Track"),
                        },
                    )
                    row[STATUS_COLUMN] = "Completed"
                    row[FILE_COLUMN] = str(final_path)
                    completed += 1
                    print(f"  Saved: {final_path}")
                except AppError as exc:
                    row[STATUS_COLUMN] = f"Failed: {exc}"
                    row[FILE_COLUMN] = ""
                    failed += 1
                    print(f"  Failed: {exc}", file=sys.stderr)

            rows = save_csv(csv_path, rows, fields, original_rows)
            original_rows = [row.copy() for row in rows]

    except KeyboardInterrupt:
        rows = save_csv(csv_path, rows, fields, original_rows)
        original_rows = [row.copy() for row in rows]
        print("\nStopped. Progress has been saved.")
        return 130

    print("\nBatch finished.")
    print(f"Completed: {completed} | Failed/invalid: {failed}")
    print(f"Updated CSV: {csv_path}")
    print(f"Audio output: {args.output_dir}")
    return 0 if failed == 0 else 1


def parse_args():
    parser = argparse.ArgumentParser(
        description="Download audio from CSV links or a manually entered YouTube URL."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--manual", action="store_true",
        help="Prompt for one YouTube URL and download it."
    )
    mode.add_argument(
        "--url", help="Download one manually supplied YouTube URL."
    )
    parser.add_argument(
        "--input", default=str(MASTER_CSV_PATH),
        help=f"CSV file for batch mode (default: {MASTER_CSV_PATH.name})."
    )
    parser.add_argument("--output-dir", type=Path, default=DOWNLOADS_DIR)
    parser.add_argument(
        "--bitrate", type=int, default=DEFAULT_BITRATE_KBPS,
        choices=SUPPORTED_BITRATES
    )
    parser.add_argument("--limit", type=int, default=None,
                        help="Batch mode: process only the first N pending rows.")
    parser.add_argument("--retry-failed", action="store_true",
                        help="Batch mode: retry rows previously marked Failed or Invalid URL.")
    parser.add_argument(
        "--category", default="Manual",
        help="Manual mode: subfolder name for the downloaded MP3 (default: Manual)."
    )
    return parser.parse_args()


def main():
    args = parse_args()
    ensure_app_directories()
    if not is_ffmpeg_available():
        print("FFmpeg is not installed. Install with: sudo apt install ffmpeg",
              file=sys.stderr)
        return 2

    if args.manual:
        try:
            url = input("Enter a YouTube video URL: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled.")
            return 130
        if not url:
            print("No URL entered.")
            return 2
        return manual_download(url, args)

    if args.url:
        return manual_download(args.url, args)

    return batch_download(args)


if __name__ == "__main__":
    raise SystemExit(main())
