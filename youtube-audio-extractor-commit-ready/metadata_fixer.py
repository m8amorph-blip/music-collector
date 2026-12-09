#!/usr/bin/env python3
"""Repair title and artist ID3 tags from the collection CSV.

This utility never downloads, converts, renames, moves, or deletes audio files.
It leaves embedded artwork and metadata without a corresponding CSV value alone.
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    from mutagen.id3 import ID3, ID3NoHeaderError, TIT2, TPE1
except ImportError as exc:  # pragma: no cover - depends on local installation
    raise SystemExit("Mutagen is required. Install project dependencies with: pip install -r requirements.txt") from exc


DEFAULT_CSV = Path(__file__).with_name("youtube_music_collection_fixed.csv")
MUSIC_DIR = Path("/home/sam/Music")
REPORT_FIELDS = ("File path", "Previous metadata", "Updated metadata", "Status", "Errors")
TAG_FRAMES = {"Song / Performance": "TIT2", "Artist": "TPE1"}
FRAME_TYPES = {"TIT2": TIT2, "TPE1": TPE1}


def _text(frame: Any) -> str:
    if frame is None:
        return ""
    values = getattr(frame, "text", ())
    return "; ".join(str(value) for value in values)


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, skipinitialspace=True)
        if not reader.fieldnames:
            raise ValueError("Master CSV is empty or has no header row.")
        headers = [header.strip() for header in reader.fieldnames if header]
        required = {"Audio File", "Song / Performance", "Artist"}
        missing = sorted(required - set(headers))
        if missing:
            raise ValueError("Master CSV is missing required columns: " + ", ".join(missing))
        records = []
        for row in reader:
            records.append({(key or "").strip(): (value or "").strip()
                            for key, value in row.items() if key is not None})
        return records


def _inside_music_dir(path: Path, music_dir: Path) -> Path:
    """Resolve a path and reject anything outside the configured music tree."""
    resolved = path.resolve(strict=True)
    root = music_dir.resolve(strict=True)
    if not resolved.is_relative_to(root):
        raise ValueError(f"Refusing path outside configured music directory: {resolved}")
    if resolved.suffix.casefold() != ".mp3" or not resolved.is_file():
        raise ValueError(f"Not an MP3 file inside configured music directory: {resolved}")
    return resolved


def _index_audio(music_dir: Path) -> dict[str, list[Path]]:
    """Index MP3 basenames only beneath the configured music directory."""
    found: dict[str, list[Path]] = defaultdict(list)
    if not music_dir.is_dir():
        return found
    for path in music_dir.rglob("*"):
        if path.is_file() and path.suffix.casefold() == ".mp3":
            try:
                found[path.name.casefold()].append(_inside_music_dir(path, music_dir))
            except (OSError, ValueError):
                # Symlinks or other entries resolving outside the music tree are ignored.
                continue
    return found


def _backup_file(path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S_%f")
    backup = path.with_name(f"{path.name}.{stamp}.bak")
    shutil.copy2(path, backup)
    return backup


def _metadata(tags: ID3) -> dict[str, str]:
    return {name: _text(tags.get(frame_id)) for name, frame_id in TAG_FRAMES.items()}


def _report_row(path: str, before: dict[str, str] | None,
                after: dict[str, str] | None, status: str, error: str = "") -> dict[str, str]:
    return {
        "File path": path,
        "Previous metadata": json.dumps(before or {}, ensure_ascii=False),
        "Updated metadata": json.dumps(after or {}, ensure_ascii=False),
        "Status": status,
        "Errors": error,
    }


def fix_one(path: Path, record: dict[str, str], music_dir: Path,
            dry_run: bool, backup: bool) -> dict[str, str]:
    before: dict[str, str] = {}
    try:
        path = _inside_music_dir(path, music_dir)
        if not path.is_file():
            raise FileNotFoundError("Audio file does not exist.")
        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            tags = ID3()
        before = _metadata(tags)
        wanted = {
            "Song / Performance": record.get("Song / Performance", "").strip(),
            "Artist": record.get("Artist", "").strip(),
        }
        after = dict(before)
        changed: list[str] = []
        for name, frame_id in TAG_FRAMES.items():
            value = wanted[name]
            if not value:  # Never create metadata when the CSV has no value.
                continue
            if before[name].strip() != value:
                after[name] = value
                changed.append(frame_id)
        if not changed:
            return _report_row(str(path), before, after, "unchanged")
        if dry_run:
            return _report_row(str(path), before, after, "would_update")
        if backup:
            _backup_file(path)
        for frame_id in changed:
            name = next(key for key, value in TAG_FRAMES.items() if value == frame_id)
            tags.delall(frame_id)
            tags.add(FRAME_TYPES[frame_id](encoding=3, text=wanted[name]))
        tags.save(path, v2_version=4)
        return _report_row(str(path), before, after, "updated")
    except Exception as exc:
        return _report_row(str(path), before, before, "error", f"{type(exc).__name__}: {exc}")


def run(args: argparse.Namespace) -> int:
    records = _read_csv(args.csv.expanduser())
    music_dir = MUSIC_DIR
    music_exists = music_dir.is_dir()
    audio_index = _index_audio(music_dir)

    # Match by saved basename only inside the configured Desktop music tree.
    csv_by_name: dict[str, list[dict[str, str]]] = defaultdict(list)
    for record in records:
        saved = record.get("Audio File", "").strip()
        if saved:
            csv_by_name[Path(saved).name.casefold()].append(record)

    report: list[dict[str, str]] = []
    seen_paths: set[Path] = set()
    for record in records:
        saved = record.get("Audio File", "").strip()
        if not saved:
            report.append(_report_row("", None, None, "unmatched",
                                      "Master CSV Audio File is blank; no reliable filename or path to match."))
            continue
        path = Path(saved).expanduser()
        key = path.name.casefold()
        matches = audio_index.get(key, [])
        if len(csv_by_name[key]) > 1:
            report.append(_report_row(str(music_dir / path.name), None, None, "duplicate_filename",
                                      "Multiple master CSV records use this filename; skipped."))
            continue
        if len(matches) > 1:
            report.append(_report_row(str(music_dir / path.name), None, None, "duplicate_filename",
                                      "Multiple MP3 files in configured music directory use this filename; skipped."))
            continue
        if not matches:
            why = (f"Configured music directory does not exist: {music_dir}"
                   if not music_exists else
                   "Saved filename has no match inside the configured music directory.")
            report.append(_report_row(str(music_dir / path.name), None, None, "unmatched", why))
            continue
        resolved = matches[0]
        if resolved in seen_paths:
            report.append(_report_row(str(resolved), None, None, "duplicate_filename",
                                      "Multiple CSV records resolve to this audio file; skipped."))
            continue
        seen_paths.add(resolved)
        report.append(fix_one(resolved, record, music_dir, args.dry_run, args.backup))

    report_path = args.report.expanduser()
    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=REPORT_FIELDS)
        writer.writeheader()
        writer.writerows(report)
    counts: dict[str, int] = defaultdict(int)
    for row in report:
        counts[row["Status"]] += 1
    print(f"Report: {report_path}")
    print(f"Music directory: {music_dir}")
    print("Results: " + ", ".join(f"{status}={count}" for status, count in sorted(counts.items())))
    return 1 if counts["error"] else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV,
                        help=f"master CSV (default: {DEFAULT_CSV})")
    parser.add_argument("--report", type=Path, default=Path(__file__).with_name("metadata_fixer_report.csv"),
                        help="CSV report path")
    parser.add_argument("--dry-run", dest="dry_run", action="store_true", default=True,
                        help="report proposed changes without writing ID3 tags (default)")
    parser.add_argument("--apply", dest="dry_run", action="store_false",
                        help="write ID3 changes to matched files inside the configured music directory")
    parser.add_argument("--backup", action="store_true", help="copy each MP3 to a timestamped .bak file before editing")
    return parser


if __name__ == "__main__":
    try:
        raise SystemExit(run(build_parser().parse_args()))
    except (OSError, ValueError, csv.Error) as exc:
        print(f"metadata_fixer: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(2)
