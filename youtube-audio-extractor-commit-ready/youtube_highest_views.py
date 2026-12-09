#!/usr/bin/env python3
"""
YouTube Music Collector
For each CSV row:
  1. Search YouTube using "song title + artist".
  2. Fetch view counts for up to five search results in one batch.
  3. Keep results where the artist name appears in the video title or channel.
  4. Save the highest-viewed matching result.

Uses Python standard library only.
"""

import argparse
import csv
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from config.settings import MASTER_CSV_PATH
from services.configuration import get_settings
from services.csv_repository import CSVRepository, RECORD_ID_HEADER
API_BASE = "https://www.googleapis.com/youtube/v3"

class YouTubeAPIError(Exception):
    pass


def api_get(endpoint, params, api_key):
    params = dict(params)
    params["key"] = api_key
    url = f"{API_BASE}/{endpoint}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(
        url, headers={"User-Agent": "YouTubeMusicCollector/2.0"}
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            message = json.loads(body).get("error", {}).get("message", body)
        except json.JSONDecodeError:
            message = body
        raise YouTubeAPIError(f"HTTP {exc.code}: {message}") from exc
    except urllib.error.URLError as exc:
        raise YouTubeAPIError(f"Network error: {exc.reason}") from exc

    if "error" in data:
        raise YouTubeAPIError(data["error"].get("message", "Unknown API error"))
    return data


def normalize(text):
    """Normalize punctuation/case so names such as R.E.M. can be compared."""
    return re.sub(r"[^a-z0-9]+", " ", (text or "").casefold()).strip()


def artist_matches(artist, video_title, channel_title):
    """
    Accept an artist match when the normalized full artist name appears in
    either the video title or channel name. Also accept all meaningful
    artist-name words appearing in either field (helps with punctuation).
    """
    artist_norm = normalize(artist)
    if not artist_norm:
        return False

    title_norm = normalize(video_title)
    channel_norm = normalize(channel_title)

    if artist_norm in title_norm or artist_norm in channel_norm:
        return True

    # Ignore very short tokens such as initials when checking word coverage.
    artist_words = [word for word in artist_norm.split() if len(word) > 1]
    if not artist_words:
        return False

    for candidate in (title_norm, channel_norm):
        candidate_words = set(candidate.split())
        if all(word in candidate_words for word in artist_words):
            return True

    return False


def find_highest_viewed(song, artist, api_key, max_results=5, region_code=None):
    query = f"{song} {artist}".strip()
    params = {
        "part": "snippet",
        "q": query,
        "type": "video",
        "maxResults": max_results,
        "order": "relevance",
    }
    if region_code:
        params["regionCode"] = region_code

    search_data = api_get("search", params, api_key)
    video_ids = [
        item.get("id", {}).get("videoId")
        for item in search_data.get("items", [])
        if item.get("id", {}).get("videoId")
    ]
    if not video_ids:
        return None, "No search results"

    # One videos.list request retrieves statistics for all candidate IDs.
    video_data = api_get(
        "videos",
        {
            "part": "snippet,statistics",
            "id": ",".join(video_ids),
            "maxResults": len(video_ids),
        },
        api_key,
    )

    candidates = []
    for item in video_data.get("items", []):
        snippet = item.get("snippet", {})
        stats = item.get("statistics", {})
        views = stats.get("viewCount")
        if views is None:
            continue

        title = snippet.get("title", "")
        channel = snippet.get("channelTitle", "")

        if artist_matches(artist, title, channel):
            candidates.append({
                "title": title,
                "channel": channel,
                "views": int(views),
                "url": f"https://www.youtube.com/watch?v={item['id']}",
            })

    if not candidates:
        return None, "Review: no result matched artist name"

    winner = max(candidates, key=lambda item: item["views"])
    return winner, "Completed"


def read_csv(path):
    if path.resolve() == MASTER_CSV_PATH.resolve():
        return CSVRepository(path).read()
    with path.open("r", newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)
        if not reader.fieldnames:
            raise ValueError("CSV is empty or has no header row.")
        rows = list(reader)
        fields = list(reader.fieldnames)

    required = ["Song / Performance", "Artist"]
    missing = [field for field in required if field not in fields]
    if missing:
        raise ValueError("Missing required CSV column(s): " + ", ".join(missing))

    for field in [
        "YouTube Result Title",
        "YouTube Channel",
        "YouTube Views",
        "Video URL",
        "Collection Status",
    ]:
        if field not in fields:
            fields.append(field)
            for row in rows:
                row[field] = ""
    return rows, fields


def save_csv(path, rows, fields, original_rows=None):
    if original_rows is not None and RECORD_ID_HEADER in fields:
        merged, _ = CSVRepository(path).merge_snapshot(original_rows, rows, fields)
        return merged
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    temp.replace(path)
    return rows


def main():
    parser = argparse.ArgumentParser(
        description="Find the highest-viewed YouTube result matching each song's artist."
    )
    parser.add_argument(
        "--input", default=str(MASTER_CSV_PATH),
        help=f"Input CSV (default: {MASTER_CSV_PATH.name})"
    )
    parser.add_argument(
        "--output", default=None,
        help="Output CSV (default: update input CSV in place)"
    )
    parser.add_argument(
        "--results", type=int, choices=range(1, 6), default=5,
        metavar="1-5", help="Search results to compare (default: 5)"
    )
    parser.add_argument(
        "--region", default=None,
        help="Optional two-letter YouTube region code, e.g. IN"
    )
    parser.add_argument(
        "--delay", type=float, default=0.2,
        help="Pause between searches in seconds (default: 0.2)"
    )
    parser.add_argument(
        "--limit", type=int, default=None,
        help="Process only the first N pending rows (useful for testing)"
    )
    parser.add_argument(
        "--overwrite", action="store_true",
        help="Re-process rows that already have a video URL"
    )
    args = parser.parse_args()

    api_key = get_settings().youtube_api_key
    if not api_key:
        print("ERROR: Set YOUTUBE_API_KEY in your terminal first.", file=sys.stderr)
        return 2

    input_path = Path(args.input).expanduser()
    output_path = Path(args.output).expanduser() if args.output else input_path
    if not input_path.is_file():
        print(f"ERROR: CSV not found: {input_path}", file=sys.stderr)
        return 2

    try:
        rows, fields = read_csv(input_path)
    except (OSError, ValueError, csv.Error) as exc:
        print(f"ERROR reading CSV: {exc}", file=sys.stderr)
        return 2

    original_rows = [row.copy() for row in rows]

    pending = []
    for index, row in enumerate(rows):
        song = (row.get("Song / Performance") or "").strip()
        artist = (row.get("Artist") or "").strip()
        if not song or not artist:
            row["Collection Status"] = "Skipped: missing song or artist"
        elif row.get("Video URL", "").strip() and not args.overwrite:
            continue
        else:
            pending.append(index)

    if args.limit is not None:
        pending = pending[:max(0, args.limit)]

    if not pending:
        save_csv(output_path, rows, fields,
                 original_rows if output_path == input_path else None)
        print("No pending rows. Existing results were left unchanged.")
        return 0

    print(f"Processing {len(pending)} song(s); comparing up to {args.results} results each.")
    print("Artist match is checked against the video title OR channel name.")

    for count, index in enumerate(pending, start=1):
        row = rows[index]
        song = row["Song / Performance"].strip()
        artist = row["Artist"].strip()
        print(f"[{count}/{len(pending)}] {song} — {artist}", flush=True)

        try:
            winner, status = find_highest_viewed(
                song, artist, api_key,
                max_results=args.results,
                region_code=args.region,
            )
            row["Collection Status"] = status
            if winner:
                row["YouTube Result Title"] = winner["title"]
                row["YouTube Channel"] = winner["channel"]
                row["YouTube Views"] = str(winner["views"])
                row["Video URL"] = winner["url"]
                print(
                    f"  Winner: {winner['views']:,} views | "
                    f"{winner['title']} | {winner['channel']}"
                )
            else:
                # Do not put an unverified/artist-mismatched link in the CSV.
                row["YouTube Result Title"] = ""
                row["YouTube Channel"] = ""
                row["YouTube Views"] = ""
                row["Video URL"] = ""
                print(f"  {status}")
        except YouTubeAPIError as exc:
            row["Collection Status"] = f"API error: {exc}"
            rows = save_csv(output_path, rows, fields,
                            original_rows if output_path == input_path else None)
            original_rows = [row.copy() for row in rows]
            print(f"  API error: {exc}", file=sys.stderr)
            print("Progress saved. Fix the issue and run again.")
            return 1

        rows = save_csv(output_path, rows, fields,
                        original_rows if output_path == input_path else None)
        original_rows = [row.copy() for row in rows]
        if count < len(pending) and args.delay > 0:
            time.sleep(args.delay)

    print(f"\nFinished. Results saved to: {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
