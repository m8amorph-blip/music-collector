# YouTube Audio Extractor

A clean, modular, production-ready command-line tool that downloads a
YouTube video's audio track and converts it to MP3.

```
YouTube URL -> yt-dlp (best audio stream) -> FFmpeg (MP3 conversion) -> downloads/
```

## Features

- Validates YouTube URLs before doing any work (standard, `youtu.be`,
  shorts, and embed links).
- Fetches and displays video metadata (title, uploader, duration) before
  downloading.
- Downloads the best available audio stream via `yt-dlp`, with live
  progress output.
- Converts to MP3 via FFmpeg at a configurable bitrate (default 320 kbps).
- Writes available ID3v2.4 title, artist, album, genre, year, and track tags
  with Mutagen, and embeds the YouTube thumbnail as front-cover artwork when
  available. Missing CSV fields are left unset; artwork fetch failures are
  logged and do not block the download.
- Automatically cleans up temporary files, on both success and failure.
- Structured logging to `logs/app.log` (start/end of each phase, errors,
  total execution time) plus console output.
- Friendly, specific error messages for invalid URLs, private/unavailable
  videos, missing FFmpeg, network failures, permission errors, existing
  filenames, and low disk space.

## Project Structure

```text
youtube-audio-extractor/
│
├── app.py                  # CLI entry point / orchestration
├── requirements.txt
├── README.md
│
├── config/
│   └── settings.py         # Paths, defaults, tunables
│
├── downloader/
│   ├── youtube.py          # Metadata retrieval + download (yt-dlp)
│   └── audio.py            # MP3 conversion (FFmpeg)
│
├── utils/
│   ├── logger.py           # Logging configuration
│   ├── validator.py        # YouTube URL validation
│   └── filesystem.py       # Directories, FFmpeg check, disk space, naming
│
├── downloads/               # Final MP3 output (created automatically)
├── logs/                    # app.log (created automatically)
└── tests/                   # Unit tests
```

## Requirements

- Python 3.12+
- [FFmpeg](https://ffmpeg.org/download.html) installed and available on
  your system `PATH`.

## Setup

1. **Clone / copy the project**, then move into it:

   ```bash
   cd youtube-audio-extractor
   ```

2. **Create and activate a virtual environment:**

   ```bash
   python3 -m venv venv
   source venv/bin/activate        # Windows: venv\Scripts\activate
   ```

3. **Install dependencies:**

   ```bash
   pip install -r requirements.txt
   ```

4. **Verify FFmpeg is installed:**

   ```bash
   ffmpeg -version
   ```

   If this fails, install FFmpeg first:
   - macOS: `brew install ffmpeg`
   - Ubuntu/Debian: `sudo apt install ffmpeg`
   - Windows: download a build from ffmpeg.org and add it to your `PATH`.

## Usage

**Interactive mode** (prompts for a URL):

```bash
python app.py
```

**Direct URL:**

```bash
python app.py "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
```

**Custom bitrate** (choices: 128, 192, 256, 320 kbps):

```bash
python app.py "https://youtu.be/dQw4w9WgXcQ" --bitrate 192
```

**Custom output directory:**

```bash
python app.py "https://youtu.be/dQw4w9WgXcQ" --output-dir /path/to/music
```

**Full CLI reference:**

```bash
python app.py --help
```

### Example session

```text
$ python app.py "https://www.youtube.com/watch?v=dQw4w9WgXcQ" --bitrate 256
Title:    Rick Astley - Never Gonna Give You Up
Uploader: Rick Astley
Duration: 3m 33s
  Downloading... 100% at 4.2MiB/s, ETA 00:00
  Download complete. Processing...
Converting to MP3...

Success! MP3 saved to: downloads/Rick Astley - Never Gonna Give You Up.mp3
```

If a file with the same name already exists, the tool automatically
saves the new one as `Title (1).mp3`, `Title (2).mp3`, and so on.

## Error Handling

The tool gives clear, actionable messages instead of raw stack traces for:

| Situation                     | Behavior                                                        |
|--------------------------------|------------------------------------------------------------------|
| Invalid / unsupported URL      | Rejected before any network call, with a clear message.          |
| Private or unavailable video   | Reported as "video unavailable" without a scary traceback.       |
| Missing FFmpeg                 | Detected at startup; tells you where to install it.              |
| Network failure                | Reported as a download failure with a retry suggestion.          |
| Permission errors              | Reported with the exact directory that couldn't be written to.   |
| Existing filenames             | Automatically resolved via `(1)`, `(2)`, ... suffixes.           |
| Insufficient disk space        | Checked before downloading; aborts early with a clear message.   |

All errors and key lifecycle events (start/end of download, start/end of
conversion, total execution time) are logged to `logs/app.log`.

## Running Tests

```bash
python -m unittest discover -s tests -v
```

Tests cover URL validation, filesystem helpers (filename sanitization,
unique path resolution, disk space checks), FFmpeg-based audio conversion
(using a synthetically generated test tone, so no network access is
needed), and YouTube metadata retrieval (with `yt-dlp` network calls
mocked).

## Notes on Design Decisions

- The downloader fetches the **best available audio-only stream**
  (`bestaudio/best`) rather than a full video stream, since only the
  audio is ever used. This keeps downloads fast and avoids wasting
  bandwidth on video data that would immediately be discarded.
- Temporary source files are written to `downloads/.tmp/` and are always
  removed after the pipeline finishes, whether it succeeds or fails.
- Configuration (paths, default bitrate, disk space threshold, etc.) is
  centralized in `config/settings.py`, kept separate from business logic.

## Foundation Configuration and Persistent State

The downloader continues to work without Telegram or Navidrome credentials.
Copy `.env.example` to `.env` only when you are ready to configure local
secrets. The configuration loader reads `.env` without requiring a third-party
package, while process environment variables take precedence. `.env` files and
SQLite database files are excluded by `.gitignore`.

The master collection defaults to `youtube_music_collection_fixed.csv`; its
path, music storage path, SQLite database path, and logging settings can be
overridden through the environment variables listed in `.env.example`.

`services/csv_repository.py` provides locked, atomic, backed-up CSV updates.
Its stable `Record ID` field is additive and is read by the existing batch and
collector scripts. Every repository mutation creates a timestamped copy under
`csv_backups/` before replacing the master CSV. Existing completed download
status and file path values are protected from accidental clearing.

The operational SQLite database is separate from the music catalogue and is
initialized with:

```bash
python -m database
```

This command creates the configured database and schema; it does not modify
the CSV or start a bot.

### Telegram playlist topics

Add the bot to the target supergroup and allow it to send messages and audio.
In each Forum Topic, an administrator listed in `TELEGRAM_ADMIN_IDS` runs
`/setplaylist rock` (replace `rock` with the playlist name). Run
`/playlists` to view mappings, `/setplaylist <name>` again from a different
topic to update one, or `/removeplaylist <name>` to remove it. Commands in the
general group conversation are rejected. Configure an `inbox` topic for songs
whose catalogue category is missing or unclear.

After an approved download and its CSV update complete, the worker uploads the
finished MP3 to the mapped topic. A request can pin an individual song to a
configured playlist with `/ytsearch <query> --playlist <name>` or
`/charts [country] --playlist <name>`. Requests without the option keep using
CSV category metadata, conservative title/album cues, and then the `inbox`
fallback.

Upload state and Telegram message IDs are stored in SQLite; network and
rate-limit failures retry in the background without changing a completed
download. If the process restarts while an upload is marked `uploading`, its
outcome is marked uncertain and it is not resent automatically. Administrators
can inspect these with `/playlistuploads`, then use
`/resolveupload <job_id> sent` after confirming the audio is present in the
topic, or `... retry` to retry when it is absent. Telegram and SQLite cannot
commit atomically, so choosing retry may create a duplicate if Telegram had
accepted the first upload before the interruption.

If the key-looking value that was present in an earlier commented command in
`youtube_highest_views.py` was a real API key, rotate it in the Google Cloud
Console. Removing it from source does not revoke it. Keep real credentials in
the local environment or an untracked `.env` file.

Each yt-dlp attempt now uses an isolated subdirectory under `downloads/.tmp/`,
so a failed attempt only removes files it created. Existing temporary files
are left untouched. FFmpeg converts to a unique temporary MP3 and only
publishes the finished output when conversion succeeds; publication refuses
to overwrite an existing destination.
