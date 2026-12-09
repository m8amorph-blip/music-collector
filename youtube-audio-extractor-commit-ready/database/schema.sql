PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    telegram_user_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'family' CHECK (role IN ('admin', 'family')),
    authorized INTEGER NOT NULL DEFAULT 0 CHECK (authorized IN (0, 1)),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    music_record_id TEXT NOT NULL,
    requesting_user_id TEXT NOT NULL REFERENCES users(telegram_user_id),
    approving_user_id TEXT REFERENCES users(telegram_user_id),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'rejected', 'cancelled')),
    created_at TEXT NOT NULL,
    approved_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_approval_per_record
    ON approvals(music_record_id) WHERE status = 'pending';

-- Video result metadata and callback state are kept separately from the
-- existing approval rows so older approval records and constraints stay intact.
CREATE TABLE IF NOT EXISTS youtube_discovery_items (
    selection_id TEXT PRIMARY KEY,
    music_record_id TEXT NOT NULL UNIQUE,
    requesting_user_id TEXT NOT NULL REFERENCES users(telegram_user_id),
    source TEXT NOT NULL CHECK (source IN ('search', 'charts')),
    video_id TEXT NOT NULL,
    title TEXT NOT NULL,
    channel TEXT NOT NULL,
    youtube_url TEXT NOT NULL,
    thumbnail_url TEXT NOT NULL DEFAULT '',
    explicit_playlist_name TEXT,
    status TEXT NOT NULL DEFAULT 'selectable'
        CHECK (status IN ('selectable', 'selected', 'expired', 'processing', 'added', 'duplicate', 'csv_failed', 'cancelled')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    selected_at TEXT,
    processed_at TEXT,
    csv_record_id TEXT,
    error_code TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS youtube_discovery_owner_expiry
    ON youtube_discovery_items(requesting_user_id, expires_at, status);

CREATE TABLE IF NOT EXISTS download_jobs (
    job_id TEXT PRIMARY KEY,
    music_record_id TEXT NOT NULL,
    requesting_user_id TEXT NOT NULL REFERENCES users(telegram_user_id),
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'completed', 'failed', 'cancelled')),
    created_at TEXT NOT NULL,
    start_time TEXT,
    completion_time TEXT,
    error_information TEXT,
    video_id TEXT,
    video_url TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    last_error_category TEXT,
    output_path TEXT,
    lease_owner TEXT,
    lease_expires_at TEXT,
    notification_status TEXT NOT NULL DEFAULT 'not_required'
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_job_per_record
    ON download_jobs(music_record_id) WHERE status IN ('queued', 'running');

CREATE TABLE IF NOT EXISTS activity_logs (
    activity_id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_user_id TEXT REFERENCES users(telegram_user_id),
    action TEXT NOT NULL,
    related_record_id TEXT,
    related_job_id TEXT REFERENCES download_jobs(job_id),
    timestamp TEXT NOT NULL,
    result TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS telegram_audio_cache (
    music_record_id TEXT PRIMARY KEY,
    navidrome_track_id TEXT NOT NULL,
    telegram_file_id TEXT NOT NULL,
    upload_timestamp TEXT NOT NULL,
    UNIQUE (navidrome_track_id)
);

CREATE TABLE IF NOT EXISTS telegram_playlist_mappings (
    normalized_playlist_name TEXT PRIMARY KEY,
    playlist_name TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    message_thread_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(chat_id, message_thread_id)
);

CREATE TABLE IF NOT EXISTS telegram_uploads (
    job_id TEXT PRIMARY KEY REFERENCES download_jobs(job_id),
    playlist_name TEXT NOT NULL,
    chat_id INTEGER,
    message_thread_id INTEGER,
    upload_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (upload_status IN ('pending','uploading','uploaded','failed','no_mapping','uncertain')),
    telegram_message_id INTEGER,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    admin_no_mapping_notified INTEGER NOT NULL DEFAULT 0 CHECK (admin_no_mapping_notified IN (0,1)),
    admin_failure_notified INTEGER NOT NULL DEFAULT 0 CHECK (admin_failure_notified IN (0,1)),
    admin_uncertain_notified INTEGER NOT NULL DEFAULT 0 CHECK (admin_uncertain_notified IN (0,1)),
    next_attempt_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS telegram_upload_retry
    ON telegram_uploads(upload_status, next_attempt_at);

-- Manual uploads have no download job and are tracked independently per
-- existing catalogue record and Forum Topic destination.
CREATE TABLE IF NOT EXISTS manual_telegram_uploads (
    upload_id TEXT PRIMARY KEY,
    music_record_id TEXT NOT NULL,
    playlist_name TEXT NOT NULL,
    normalized_playlist_name TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    message_thread_id INTEGER NOT NULL,
    upload_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (upload_status IN ('pending','uploading','uploaded','failed','no_mapping','uncertain')),
    telegram_message_id INTEGER,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    next_attempt_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(music_record_id,chat_id,message_thread_id)
);
CREATE INDEX IF NOT EXISTS manual_telegram_upload_retry
    ON manual_telegram_uploads(upload_status,next_attempt_at);

CREATE TABLE IF NOT EXISTS playlist_upload_selections (
    request_id TEXT PRIMARY KEY,
    requesting_user_id TEXT NOT NULL REFERENCES users(telegram_user_id),
    music_record_id TEXT NOT NULL,
    playlist_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','used','expired')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS playlist_upload_selection_expiry
    ON playlist_upload_selections(requesting_user_id,expires_at,status);
