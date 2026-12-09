"""Durable SQLite operational state; the CSV remains the music catalogue."""

from __future__ import annotations

import sqlite3
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class WorkflowResult:
    status: str
    item: dict[str, Any] | None = None


class StateDatabase:
    def __init__(self, path: Path):
        self.path = Path(path).expanduser()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=30, isolation_level="IMMEDIATE")
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA synchronous = FULL")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(self) -> None:
        """Create the schema idempotently and enable WAL durability."""
        schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=30)) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = FULL")
            connection.execute("PRAGMA foreign_keys = ON")
            connection.executescript(schema)
            self._migrate_download_jobs(connection)
            self._migrate_playlist_state(connection)
            # Telegram may have accepted a file immediately before the process
            # died. Preserve that ambiguity for an administrator to resolve.
            connection.execute(
                "UPDATE telegram_uploads SET upload_status='uncertain',"
                "last_error=COALESCE(last_error,'Process stopped during upload; delivery outcome is unknown.'),"
                "admin_uncertain_notified=0 WHERE upload_status='uploading'"
            )
            connection.execute(
                "UPDATE manual_telegram_uploads SET upload_status='uncertain',"
                "last_error=COALESCE(last_error,'Process stopped during upload; delivery outcome is unknown.'),"
                "updated_at=? WHERE upload_status='uploading'",
                (_now(),),
            )
            connection.commit()

    @staticmethod
    def _migrate_playlist_state(connection: sqlite3.Connection) -> None:
        discovery_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(youtube_discovery_items)")
        }
        if "explicit_playlist_name" not in discovery_columns:
            connection.execute(
                "ALTER TABLE youtube_discovery_items ADD COLUMN explicit_playlist_name TEXT"
            )

        upload_sql_row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='telegram_uploads'"
        ).fetchone()
        upload_sql = (upload_sql_row[0] or "") if upload_sql_row else ""
        upload_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(telegram_uploads)")
        }
        if ("uncertain" not in upload_sql or "admin_failure_notified" not in upload_columns
                or "admin_no_mapping_notified" not in upload_columns):
            connection.execute("""CREATE TABLE telegram_uploads_new (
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
            )""")
            common = (
                "job_id,playlist_name,chat_id,message_thread_id,upload_status,telegram_message_id,"
                "attempt_count,last_error,next_attempt_at,created_at,updated_at"
            )
            no_mapping_notified = "admin_no_mapping_notified" if "admin_no_mapping_notified" in upload_columns else "0"
            failure_notified = "admin_failure_notified" if "admin_failure_notified" in upload_columns else "0"
            uncertain_notified = "admin_uncertain_notified" if "admin_uncertain_notified" in upload_columns else "0"
            if upload_columns:
                connection.execute(
                    f"INSERT INTO telegram_uploads_new ({common},admin_no_mapping_notified,admin_failure_notified,admin_uncertain_notified) "
                    f"SELECT {common},{no_mapping_notified},{failure_notified},{uncertain_notified} FROM telegram_uploads"
                )
                connection.execute("DROP TABLE telegram_uploads")
            connection.execute("ALTER TABLE telegram_uploads_new RENAME TO telegram_uploads")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS telegram_upload_retry ON telegram_uploads(upload_status,next_attempt_at)"
        )
        connection.executescript("""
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
        """)

    @staticmethod
    def _migrate_download_jobs(connection: sqlite3.Connection) -> None:
        """Add worker fields to existing databases without rebuilding job history."""
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(download_jobs)")
        }
        additions = {
            "video_id": "TEXT",
            "video_url": "TEXT",
            "attempt_count": "INTEGER NOT NULL DEFAULT 0",
            "next_retry_at": "TEXT",
            "last_error_category": "TEXT",
            "output_path": "TEXT",
            "lease_owner": "TEXT",
            "lease_expires_at": "TEXT",
            "notification_status": "TEXT NOT NULL DEFAULT 'not_required'",
        }
        for name, declaration in additions.items():
            if name not in columns:
                connection.execute(f"ALTER TABLE download_jobs ADD COLUMN {name} {declaration}")
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS one_download_job_per_video "
            "ON download_jobs(video_id) WHERE video_id IS NOT NULL AND video_id <> ''"
        )

    def register_user(self, telegram_user_id: int | str, display_name: str = "",
                      role: str = "family", authorized: bool = False) -> None:
        with self._connection() as db:
            db.execute(
                """INSERT INTO users(telegram_user_id, display_name, role, authorized, created_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(telegram_user_id) DO UPDATE SET
                     display_name=excluded.display_name, role=excluded.role,
                     authorized=excluded.authorized""",
                (str(telegram_user_id), display_name, role, int(authorized), _now()),
            )

    def ensure_authorized_user(self, telegram_user_id: int | str, role: str) -> None:
        """Persist allowlisted identity without replacing an existing display name."""
        if role not in {"admin", "family"}:
            raise ValueError("Unsupported Telegram role.")
        with self._connection() as db:
            db.execute(
                """INSERT INTO users(telegram_user_id,display_name,role,authorized,created_at)
                   VALUES (?, '', ?, 1, ?)
                   ON CONFLICT(telegram_user_id) DO UPDATE SET
                     role=excluded.role, authorized=1""",
                (str(telegram_user_id), role, _now()),
            )

    @staticmethod
    def _workflow_item(db: sqlite3.Connection, selection_id: str) -> dict[str, Any] | None:
        row = db.execute(
            """SELECT item.*, approval.status AS approval_status
               FROM youtube_discovery_items AS item
               LEFT JOIN approvals AS approval ON approval.approval_id=item.selection_id
               WHERE item.selection_id=?""",
            (selection_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def _is_expired(expires_at: str) -> bool:
        expiry = datetime.fromisoformat(expires_at)
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        return expiry <= datetime.now(timezone.utc)

    @staticmethod
    def _activity(
        db: sqlite3.Connection,
        user_id: int | str,
        action: str,
        selection_id: str,
        result: str = "",
    ) -> None:
        db.execute(
            """INSERT INTO activity_logs(telegram_user_id,action,related_record_id,timestamp,result)
               VALUES (?,?,?,?,?)""",
            (str(user_id), action, selection_id, _now(), result),
        )

    def create_youtube_selections(
        self,
        requesting_user_id: int | str,
        source: str,
        videos: Sequence[Any],
        ttl_seconds: int = 900,
        explicit_playlist_name: str | None = None,
    ) -> list[dict[str, str]]:
        """Persist at most five selectable results; callback IDs are opaque UUIDs."""
        if source not in {"search", "charts"}:
            raise ValueError("Unsupported YouTube discovery source.")
        if ttl_seconds < 1:
            raise ValueError("Selection lifetime must be positive.")
        created_at = _now()
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat(
            timespec="seconds"
        )
        selections: list[dict[str, str]] = []
        seen_video_ids: set[str] = set()
        for video in videos[:5]:
            video_id = str(getattr(video, "video_id", "")).strip()
            title = str(getattr(video, "title", "")).strip()
            channel = str(getattr(video, "channel", "")).strip()
            youtube_url = str(getattr(video, "url", "")).strip()
            thumbnail_url = str(getattr(video, "thumbnail_url", None) or "").strip()
            if not video_id or not title or not channel or not youtube_url:
                continue
            if video_id in seen_video_ids:
                continue
            seen_video_ids.add(video_id)
            selection_id = str(uuid.uuid4())
            music_record_id = str(uuid.uuid4())
            selections.append(
                {
                    "selection_id": selection_id,
                    "music_record_id": music_record_id,
                    "video_id": video_id,
                    "title": title,
                    "channel": channel,
                    "youtube_url": youtube_url,
                    "thumbnail_url": thumbnail_url,
                }
            )

        with self._connection() as db:
            explicit_playlist = None
            if explicit_playlist_name:
                explicit_playlist = db.execute(
                    "SELECT playlist_name FROM telegram_playlist_mappings WHERE normalized_playlist_name=?",
                    (self.normalize_playlist_name(explicit_playlist_name),),
                ).fetchone()
                if explicit_playlist is None:
                    raise ValueError("The selected playlist is not configured.")
                explicit_playlist_name = explicit_playlist["playlist_name"]
            for item in selections:
                db.execute(
                    """INSERT INTO youtube_discovery_items(
                           selection_id,music_record_id,requesting_user_id,source,video_id,
                           title,channel,youtube_url,thumbnail_url,explicit_playlist_name,status,created_at,expires_at
                       ) VALUES (?,?,?,?,?,?,?,?,?,?,'selectable',?,?)""",
                    (
                        item["selection_id"], item["music_record_id"], str(requesting_user_id),
                        source, item["video_id"], item["title"], item["channel"],
                        item["youtube_url"], item["thumbnail_url"], explicit_playlist_name, created_at, expires_at,
                    ),
                )
            if selections:
                self._activity(db, requesting_user_id, "youtube_results_created", selections[0]["selection_id"], source)
        return selections

    def explicit_playlist_for_record(self, music_record_id: str) -> str | None:
        with self._connection() as db:
            row = db.execute(
                "SELECT explicit_playlist_name FROM youtube_discovery_items WHERE music_record_id=? OR csv_record_id=? ORDER BY CASE WHEN csv_record_id=? THEN 0 ELSE 1 END LIMIT 1",
                (music_record_id, music_record_id, music_record_id),
            ).fetchone()
            return row[0] if row else None

    def select_youtube_result(
        self, selection_id: str, requesting_user_id: int | str
    ) -> WorkflowResult:
        """Select a result without approving it; repeat callbacks return its same approval."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            item = self._workflow_item(db, selection_id)
            if item is None:
                return WorkflowResult("not_found")
            if item["requesting_user_id"] != str(requesting_user_id):
                return WorkflowResult("unauthorized")
            if item["status"] == "selectable":
                if self._is_expired(item["expires_at"]):
                    db.execute(
                        "UPDATE youtube_discovery_items SET status='expired',processed_at=? WHERE selection_id=? AND status='selectable'",
                        (_now(), selection_id),
                    )
                    self._activity(db, requesting_user_id, "youtube_selection_expired", selection_id)
                    return WorkflowResult("expired", item)
                now = _now()
                db.execute(
                    """INSERT INTO approvals(
                           approval_id,music_record_id,requesting_user_id,status,created_at
                       ) VALUES (?,?,?,'pending',?)""",
                    (selection_id, item["music_record_id"], str(requesting_user_id), now),
                )
                db.execute(
                    "UPDATE youtube_discovery_items SET status='selected',selected_at=? WHERE selection_id=? AND status='selectable'",
                    (now, selection_id),
                )
                self._activity(db, requesting_user_id, "youtube_result_selected", selection_id)
                item = self._workflow_item(db, selection_id)
                return WorkflowResult("pending", item)
            if item["status"] == "selected" and item["approval_status"] == "pending":
                if self._is_expired(item["expires_at"]):
                    db.execute(
                        "UPDATE approvals SET status='cancelled' WHERE approval_id=? AND status='pending'",
                        (selection_id,),
                    )
                    db.execute(
                        "UPDATE youtube_discovery_items SET status='expired',processed_at=? WHERE selection_id=?",
                        (_now(), selection_id),
                    )
                    self._activity(db, requesting_user_id, "youtube_selection_expired", selection_id)
                    return WorkflowResult("expired", item)
                return WorkflowResult("pending", item)
            return WorkflowResult(item["status"], item)

    def approve_youtube_selection(
        self, selection_id: str, approving_user_id: int | str
    ) -> WorkflowResult:
        """Record explicit approval or resume an idempotent CSV insertion."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            item = self._workflow_item(db, selection_id)
            if item is None:
                return WorkflowResult("not_found")
            if item["requesting_user_id"] != str(approving_user_id):
                return WorkflowResult("unauthorized")
            if item["status"] == "selected" and item["approval_status"] == "pending":
                if self._is_expired(item["expires_at"]):
                    db.execute(
                        "UPDATE approvals SET status='cancelled' WHERE approval_id=? AND status='pending'",
                        (selection_id,),
                    )
                    db.execute(
                        "UPDATE youtube_discovery_items SET status='expired',processed_at=? WHERE selection_id=?",
                        (_now(), selection_id),
                    )
                    self._activity(db, approving_user_id, "youtube_approval_expired", selection_id)
                    return WorkflowResult("expired", item)
                now = _now()
                db.execute(
                    """UPDATE approvals SET approving_user_id=?,status='approved',approved_at=?
                       WHERE approval_id=? AND requesting_user_id=? AND status='pending'""",
                    (str(approving_user_id), now, selection_id, str(approving_user_id)),
                )
                db.execute(
                    "UPDATE youtube_discovery_items SET status='processing' WHERE selection_id=?",
                    (selection_id,),
                )
                self._activity(db, approving_user_id, "youtube_approval_granted", selection_id)
                return WorkflowResult("processing", self._workflow_item(db, selection_id))
            if item["approval_status"] == "approved" and item["status"] in {"processing", "csv_failed"}:
                db.execute(
                    "UPDATE youtube_discovery_items SET status='processing',error_code='' WHERE selection_id=?",
                    (selection_id,),
                )
                return WorkflowResult("processing", self._workflow_item(db, selection_id))
            if item["approval_status"] == "pending":
                return WorkflowResult("not_selected", item)
            if item["approval_status"] == "cancelled":
                return WorkflowResult("cancelled", item)
            return WorkflowResult(item["status"], item)

    def cancel_youtube_selection(
        self, selection_id: str, requesting_user_id: int | str
    ) -> WorkflowResult:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            item = self._workflow_item(db, selection_id)
            if item is None:
                return WorkflowResult("not_found")
            if item["requesting_user_id"] != str(requesting_user_id):
                return WorkflowResult("unauthorized")
            if item["status"] == "selectable":
                if self._is_expired(item["expires_at"]):
                    db.execute(
                        "UPDATE youtube_discovery_items SET status='expired',processed_at=? WHERE selection_id=?",
                        (_now(), selection_id),
                    )
                    return WorkflowResult("expired", item)
                db.execute(
                    "UPDATE youtube_discovery_items SET status='cancelled',processed_at=? WHERE selection_id=?",
                    (_now(), selection_id),
                )
                self._activity(db, requesting_user_id, "youtube_selection_cancelled", selection_id)
                return WorkflowResult("cancelled", self._workflow_item(db, selection_id))
            if item["status"] == "selected" and item["approval_status"] == "pending":
                if self._is_expired(item["expires_at"]):
                    db.execute(
                        "UPDATE approvals SET status='cancelled' WHERE approval_id=? AND status='pending'",
                        (selection_id,),
                    )
                    db.execute(
                        "UPDATE youtube_discovery_items SET status='expired',processed_at=? WHERE selection_id=?",
                        (_now(), selection_id),
                    )
                    return WorkflowResult("expired", item)
                db.execute(
                    "UPDATE approvals SET status='cancelled' WHERE approval_id=? AND requesting_user_id=? AND status='pending'",
                    (selection_id, str(requesting_user_id)),
                )
                db.execute(
                    "UPDATE youtube_discovery_items SET status='cancelled',processed_at=? WHERE selection_id=?",
                    (_now(), selection_id),
                )
                self._activity(db, requesting_user_id, "youtube_approval_cancelled", selection_id)
                return WorkflowResult("cancelled", self._workflow_item(db, selection_id))
            if item["status"] == "expired":
                return WorkflowResult("expired", item)
            if item["status"] == "cancelled":
                return WorkflowResult("cancelled", item)
            return WorkflowResult("already_processed", item)

    def complete_youtube_csv_insertion(
        self,
        selection_id: str,
        approving_user_id: int | str,
        outcome: str,
        csv_record_id: str | None = None,
    ) -> bool:
        if outcome not in {"added", "duplicate"}:
            raise ValueError("Unsupported CSV insertion outcome.")
        with self._connection() as db:
            cursor = db.execute(
                """UPDATE youtube_discovery_items SET status=?,csv_record_id=?,processed_at=?,error_code=''
                   WHERE selection_id=? AND requesting_user_id=? AND status='processing'""",
                (outcome, csv_record_id, _now(), selection_id, str(approving_user_id)),
            )
            if cursor.rowcount:
                self._activity(db, approving_user_id, f"youtube_{outcome}", selection_id)
                if outcome == "added":
                    item = self._workflow_item(db, selection_id)
                    approval = db.execute(
                        "SELECT status FROM approvals WHERE approval_id=? AND requesting_user_id=?",
                        (selection_id, str(approving_user_id)),
                    ).fetchone()
                    if item is None or approval is None or approval["status"] != "approved":
                        raise ValueError("Only an approved YouTube record may be queued.")
                    self._create_approved_download_job(
                        db, item["music_record_id"], item["video_id"],
                        item["youtube_url"], approving_user_id,
                    )
            return cursor.rowcount == 1

    @staticmethod
    def _create_approved_download_job(
        db: sqlite3.Connection,
        music_record_id: str,
        video_id: str,
        video_url: str,
        requesting_user_id: int | str,
    ) -> str:
        existing = db.execute(
            "SELECT job_id,video_id FROM download_jobs WHERE music_record_id=? OR video_id=? LIMIT 1",
            (music_record_id, video_id),
        ).fetchone()
        if existing:
            if existing["video_id"] not in (None, "", video_id):
                raise ValueError("Existing download job has conflicting video identity.")
            return str(existing["job_id"])
        job_id = str(uuid.uuid4())
        db.execute(
            """INSERT INTO download_jobs(
                   job_id,music_record_id,requesting_user_id,status,created_at,
                   video_id,video_url,attempt_count
               ) VALUES (?,?,?,'queued',?,?,?,0)""",
            (job_id, music_record_id, str(requesting_user_id), _now(), video_id, video_url),
        )
        db.execute(
            "INSERT INTO activity_logs(telegram_user_id,action,related_record_id,related_job_id,timestamp,result) "
            "VALUES (?,?,?,?,?,?)",
            (str(requesting_user_id), "approved_download_queued", music_record_id, job_id, _now(), "queued"),
        )
        return job_id

    def create_approved_download_job(
        self, music_record_id: str, video_id: str, video_url: str,
        requesting_user_id: int | str,
    ) -> str:
        """Create a job only for a record whose Phase 5 approval is explicit."""
        with self._connection() as db:
            allowed = db.execute(
                """SELECT 1 FROM youtube_discovery_items item
                   JOIN approvals approval ON approval.approval_id=item.selection_id
                   WHERE item.music_record_id=? AND item.video_id=? AND item.youtube_url=?
                     AND item.requesting_user_id=? AND item.status='added'
                     AND approval.status='approved'""",
                (music_record_id, video_id, video_url, str(requesting_user_id)),
            ).fetchone()
            if not allowed:
                raise ValueError("Only an approved YouTube record may be queued.")
            return self._create_approved_download_job(
                db, music_record_id, video_id, video_url, requesting_user_id
            )

    def recover_duplicate_download_job(
        self, selection_id: str, requesting_user_id: int | str, csv_record_id: str,
        video_id: str, video_url: str, output_path: str | None = None,
    ) -> str:
        """Queue/reuse work for an approved discovery result matching an existing CSV row."""
        with self._connection() as db:
            item = db.execute(
                """SELECT item.*,approval.status AS approval_status FROM youtube_discovery_items item
                   JOIN approvals approval ON approval.approval_id=item.selection_id
                   WHERE item.selection_id=? AND item.requesting_user_id=?""",
                (selection_id, str(requesting_user_id)),
            ).fetchone()
            if (item is None or item["approval_status"] != "approved"
                    or item["status"] not in {"duplicate", "added"}
                    or item["video_id"] != video_id or item["youtube_url"] != video_url):
                raise ValueError("Duplicate recovery requires a matching approved discovery entry.")
            db.execute("UPDATE youtube_discovery_items SET csv_record_id=? WHERE selection_id=?",
                       (csv_record_id, selection_id))
            existing = db.execute(
                "SELECT * FROM download_jobs WHERE video_id=? OR music_record_id=? LIMIT 1",
                (video_id, csv_record_id),
            ).fetchone()
            if existing:
                if existing["music_record_id"] != csv_record_id or existing["video_id"] != video_id:
                    raise ValueError("Existing download job has conflicting record identity.")
                job_id = str(existing["job_id"])
                if existing["status"] == "failed":
                    db.execute(
                        """UPDATE download_jobs SET status='queued',attempt_count=0,next_retry_at=NULL,
                           last_error_category=NULL,error_information=NULL,completion_time=NULL,
                           output_path=COALESCE(output_path,?),lease_owner=NULL,lease_expires_at=NULL
                           WHERE job_id=? AND status='failed'""",
                        (output_path, job_id),
                    )
                return job_id
            job_id = self._create_approved_download_job(
                db, csv_record_id, video_id, video_url, requesting_user_id
            )
            if output_path:
                db.execute("UPDATE download_jobs SET output_path=? WHERE job_id=?", (output_path, job_id))
            return job_id

    def claim_download_job(
        self, worker_id: str, lease_seconds: int = 180, max_attempts: int = 3
    ) -> dict[str, Any] | None:
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat(timespec="seconds")
        with self._connection() as db:
            db.execute(
                """UPDATE download_jobs SET
                       status='queued',
                       last_error_category=CASE WHEN attempt_count>=? THEN 'INTERRUPTED_MAX_ATTEMPTS' ELSE last_error_category END,
                       lease_owner=NULL,lease_expires_at=NULL
                   WHERE status='running' AND lease_expires_at IS NOT NULL AND lease_expires_at<=?""",
                (max_attempts, now),
            )
            row = db.execute(
                """SELECT job.* FROM download_jobs job
                   JOIN youtube_discovery_items item ON item.video_id=job.video_id
                       AND item.youtube_url=job.video_url AND item.status IN ('added','duplicate')
                       AND (item.music_record_id=job.music_record_id OR item.csv_record_id=job.music_record_id)
                       AND item.requesting_user_id=job.requesting_user_id
                   JOIN approvals approval ON approval.approval_id=item.selection_id
                       AND approval.requesting_user_id=item.requesting_user_id AND approval.status='approved'
                   WHERE job.status='queued' AND (job.next_retry_at IS NULL OR job.next_retry_at<=?)
                   ORDER BY job.created_at,job.job_id LIMIT 1""",
                (now,),
            ).fetchone()
            if row is None:
                return None
            expires = (now_dt + timedelta(seconds=lease_seconds)).isoformat(timespec="seconds")
            updated = db.execute(
                """UPDATE download_jobs SET status='running',start_time=COALESCE(start_time,?),
                       attempt_count=attempt_count+1,lease_owner=?,lease_expires_at=?,next_retry_at=NULL
                   WHERE job_id=? AND status='queued'""",
                (now, worker_id, expires, row["job_id"]),
            )
            if updated.rowcount != 1:
                return None
            claimed = db.execute("SELECT * FROM download_jobs WHERE job_id=?", (row["job_id"],)).fetchone()
            return dict(claimed)

    @staticmethod
    def normalize_playlist_name(name: str) -> str:
        return " ".join(str(name).casefold().split())

    def set_playlist_mapping(self, playlist_name: str, chat_id: int, thread_id: int) -> None:
        normalized = self.normalize_playlist_name(playlist_name)
        if not normalized or len(normalized) > 64 or thread_id <= 0:
            raise ValueError("Playlist name and topic are invalid.")
        now = _now()
        with self._connection() as db:
            db.execute(
                """INSERT INTO telegram_playlist_mappings
                   (normalized_playlist_name,playlist_name,chat_id,message_thread_id,created_at,updated_at)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(normalized_playlist_name) DO UPDATE SET
                     playlist_name=excluded.playlist_name,chat_id=excluded.chat_id,
                     message_thread_id=excluded.message_thread_id,updated_at=excluded.updated_at""",
                (normalized, " ".join(playlist_name.split()), int(chat_id), int(thread_id), now, now),
            )

    def remove_playlist_mapping(self, playlist_name: str) -> bool:
        with self._connection() as db:
            cursor = db.execute("DELETE FROM telegram_playlist_mappings WHERE normalized_playlist_name=?",
                                (self.normalize_playlist_name(playlist_name),))
            return cursor.rowcount > 0

    def list_playlist_mappings(self) -> list[dict[str, Any]]:
        with self._connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM telegram_playlist_mappings ORDER BY normalized_playlist_name")]

    def get_playlist_mapping(self, playlist_name: str) -> dict[str, Any] | None:
        with self._connection() as db:
            row = db.execute("SELECT * FROM telegram_playlist_mappings WHERE normalized_playlist_name=?",
                             (self.normalize_playlist_name(playlist_name),)).fetchone()
            return dict(row) if row else None

    def prepare_telegram_upload(self, job_id: str, playlist_name: str) -> dict[str, Any] | None:
        now = _now()
        with self._connection() as db:
            db.execute("""INSERT OR IGNORE INTO telegram_uploads
                (job_id,playlist_name,upload_status,telegram_message_id,attempt_count,last_error,
                 chat_id,message_thread_id,created_at,updated_at)
                SELECT job.job_id,?,COALESCE(manual.upload_status,'pending'),manual.telegram_message_id,
                       COALESCE(manual.attempt_count,0),manual.last_error,mapping.chat_id,
                       mapping.message_thread_id,?,?
                FROM download_jobs job
                LEFT JOIN telegram_playlist_mappings mapping
                  ON mapping.normalized_playlist_name=?
                LEFT JOIN manual_telegram_uploads manual ON manual.music_record_id=job.music_record_id
                  AND manual.chat_id=mapping.chat_id AND manual.message_thread_id=mapping.message_thread_id
                WHERE job.job_id=? AND job.status='completed'""",
                (playlist_name, now, now, self.normalize_playlist_name(playlist_name), job_id))
            row = db.execute("SELECT * FROM telegram_uploads WHERE job_id=?", (job_id,)).fetchone()
            return dict(row) if row else None

    def update_telegram_upload(self, job_id: str, status: str, *, playlist_name: str,
                               chat_id: int | None = None, thread_id: int | None = None,
                               message_id: int | None = None, error: str | None = None,
                               retry_at: str | None = None) -> None:
        now = _now()
        with self._connection() as db:
            db.execute("""UPDATE telegram_uploads SET playlist_name=?,chat_id=?,message_thread_id=?,
                upload_status=?,telegram_message_id=COALESCE(?,telegram_message_id),
                attempt_count=attempt_count+CASE WHEN ?='uploading' THEN 1 ELSE 0 END,
                last_error=COALESCE(?,last_error),next_attempt_at=?,updated_at=? WHERE job_id=?""",
                (playlist_name, chat_id, thread_id, status, message_id, status, error, retry_at, now, job_id))
            job = db.execute(
                """SELECT music_record_id FROM download_jobs WHERE job_id=?""", (job_id,)
            ).fetchone()
            if job and chat_id is not None and thread_id is not None:
                db.execute(
                    """UPDATE manual_telegram_uploads SET upload_status=?,
                       telegram_message_id=COALESCE(?,telegram_message_id),
                       last_error=CASE WHEN ?='uploaded' THEN NULL WHEN ? IS NOT NULL THEN ? ELSE last_error END,
                       next_attempt_at=?,updated_at=? WHERE music_record_id=? AND chat_id=?
                       AND message_thread_id=?""",
                    (status, message_id, status, error, error, retry_at, now,
                     job["music_record_id"], chat_id, thread_id),
                )

    def create_playlist_upload_selections(
        self, requesting_user_id: int | str, playlist_name: str, music_record_ids: Sequence[str],
        ttl_seconds: int = 600,
    ) -> list[str]:
        if ttl_seconds < 1:
            raise ValueError("Selection lifetime must be positive.")
        now_dt = datetime.now(timezone.utc)
        created = now_dt.isoformat(timespec="seconds")
        expires = (now_dt + timedelta(seconds=ttl_seconds)).isoformat(timespec="seconds")
        requests = [(str(uuid.uuid4()), record_id) for record_id in dict.fromkeys(music_record_ids)]
        with self._connection() as db:
            db.executemany(
                """INSERT INTO playlist_upload_selections
                   (request_id,requesting_user_id,music_record_id,playlist_name,status,created_at,expires_at)
                   VALUES (?,?,?,?,'pending',?,?)""",
                [(request_id, str(requesting_user_id), record_id, playlist_name, created, expires)
                 for request_id, record_id in requests],
            )
        return [request_id for request_id, _ in requests]

    def consume_playlist_upload_selection(
        self, request_id: str, requesting_user_id: int | str
    ) -> dict[str, Any] | None:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM playlist_upload_selections WHERE request_id=? AND requesting_user_id=?",
                (request_id, str(requesting_user_id)),
            ).fetchone()
            if row is None or row["status"] != "pending":
                return None
            if StateDatabase._is_expired(row["expires_at"]):
                db.execute("UPDATE playlist_upload_selections SET status='expired' WHERE request_id=?",
                           (request_id,))
                return None
            db.execute("UPDATE playlist_upload_selections SET status='used' WHERE request_id=?",
                       (request_id,))
            return dict(row)

    def claim_manual_telegram_upload(
        self, music_record_id: str, playlist_name: str, mapping: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        """Atomically claim one manual upload for a song/topic destination."""
        normalized = self.normalize_playlist_name(playlist_name)
        now = _now()
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing_auto = [dict(row) for row in db.execute(
                """SELECT upload.* FROM telegram_uploads upload
                   JOIN download_jobs job USING(job_id)
                   WHERE job.music_record_id=? AND upload.chat_id=? AND upload.message_thread_id=?
                   ORDER BY CASE upload.upload_status WHEN 'uploaded' THEN 0 WHEN 'uncertain' THEN 1
                       WHEN 'uploading' THEN 2 ELSE 3 END""",
                (music_record_id, int(mapping["chat_id"]), int(mapping["message_thread_id"])),
            )]
            db.execute(
                """INSERT OR IGNORE INTO manual_telegram_uploads
                   (upload_id,music_record_id,playlist_name,normalized_playlist_name,chat_id,
                    message_thread_id,upload_status,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,'pending',?,?)""",
                (str(uuid.uuid4()), music_record_id, playlist_name, normalized,
                 int(mapping["chat_id"]), int(mapping["message_thread_id"]), now, now),
            )
            row = db.execute(
                """SELECT * FROM manual_telegram_uploads
                   WHERE music_record_id=? AND chat_id=? AND message_thread_id=?""",
                (music_record_id, int(mapping["chat_id"]), int(mapping["message_thread_id"])),
            ).fetchone()
            upload = dict(row)
            if upload["upload_status"] == "uploaded":
                return "already_uploaded", upload
            if upload["upload_status"] == "uncertain":
                return "uncertain", upload
            if upload["upload_status"] == "uploading":
                return "in_progress", upload

            auto_status = next((item for item in existing_auto
                                if item["upload_status"] in {"uploaded", "uncertain", "uploading"}), None)
            if auto_status is not None:
                status = auto_status["upload_status"]
                db.execute(
                    """UPDATE manual_telegram_uploads SET upload_status=?,telegram_message_id=?,
                       updated_at=? WHERE upload_id=?""",
                    (status, auto_status.get("telegram_message_id"), now, upload["upload_id"]),
                )
                upload["upload_status"] = status
                upload["telegram_message_id"] = auto_status.get("telegram_message_id")
                return ("already_uploaded" if status == "uploaded" else
                        "uncertain" if status == "uncertain" else "in_progress"), upload

            db.execute(
                """UPDATE manual_telegram_uploads SET playlist_name=?,normalized_playlist_name=?,
                   upload_status='uploading',attempt_count=attempt_count+1,last_error=NULL,
                   next_attempt_at=NULL,updated_at=? WHERE upload_id=?""",
                (playlist_name, normalized, now, upload["upload_id"]),
            )
            # Coordinate with automatic job uploads for the same record and topic:
            # neither path can send while the other owns the destination.
            db.execute(
                """UPDATE telegram_uploads SET upload_status='uploading',attempt_count=attempt_count+1,
                   next_attempt_at=NULL,updated_at=? WHERE job_id IN
                     (SELECT job.job_id FROM download_jobs job WHERE job.music_record_id=?)
                   AND chat_id=? AND message_thread_id=? AND upload_status IN ('pending','failed','no_mapping')""",
                (now, music_record_id, int(mapping["chat_id"]), int(mapping["message_thread_id"])),
            )
            upload = dict(db.execute(
                "SELECT * FROM manual_telegram_uploads WHERE upload_id=?", (upload["upload_id"],)
            ).fetchone())
            return "claimed", upload

    def update_manual_telegram_upload(
        self, upload_id: str, status: str, *, message_id: int | None = None,
        error: str | None = None, retry_at: str | None = None,
    ) -> bool:
        if status not in {"pending", "uploading", "uploaded", "failed", "no_mapping", "uncertain"}:
            raise ValueError("Unsupported manual upload status.")
        now = _now()
        with self._connection() as db:
            row = db.execute("SELECT * FROM manual_telegram_uploads WHERE upload_id=?", (upload_id,)).fetchone()
            if row is None:
                return False
            db.execute(
                """UPDATE manual_telegram_uploads SET upload_status=?,
                   telegram_message_id=COALESCE(?,telegram_message_id),
                   last_error=CASE WHEN ?='uploaded' THEN NULL WHEN ? IS NOT NULL THEN ? ELSE last_error END,
                   next_attempt_at=?,updated_at=? WHERE upload_id=?""",
                (status, message_id, status, error, error, retry_at, now, upload_id),
            )
            # Keep a job-backed upload row in sync so the background router
            # cannot later resend a song manually delivered to this destination.
            db.execute(
                """UPDATE telegram_uploads SET upload_status=?,
                   telegram_message_id=COALESCE(?,telegram_message_id),
                   last_error=CASE WHEN ?='uploaded' THEN NULL WHEN ? IS NOT NULL THEN ? ELSE last_error END,
                   next_attempt_at=?,updated_at=? WHERE job_id IN
                     (SELECT job.job_id FROM download_jobs job WHERE job.music_record_id=?)
                   AND chat_id=? AND message_thread_id=?""",
                (status, message_id, status, error, error, retry_at, now,
                 row["music_record_id"], row["chat_id"], row["message_thread_id"]),
            )
            return True

    def pending_telegram_uploads(self, limit: int = 10) -> list[dict[str, Any]]:
        now = _now()
        with self._connection() as db:
            return [dict(row) for row in db.execute("""SELECT upload.*,job.music_record_id,job.output_path
                FROM telegram_uploads upload JOIN download_jobs job USING(job_id)
                WHERE job.status='completed' AND upload.upload_status IN ('pending','failed')
                  AND (upload.next_attempt_at IS NULL OR upload.next_attempt_at<=?)
                ORDER BY upload.created_at LIMIT ?""", (now, max(1, min(limit, 50))))]

    def completed_jobs_without_upload(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connection() as db:
            return [dict(row) for row in db.execute("""SELECT job_id,music_record_id FROM download_jobs
                WHERE status='completed' AND job_id NOT IN (SELECT job_id FROM telegram_uploads)
                ORDER BY completion_time LIMIT ?""", (max(1, min(limit, 200)),))]

    def retry_playlist_uploads(self, playlist_name: str) -> None:
        # Any new mapping can make an earlier no_mapping decision resolvable
        # (including a newly added Inbox destination).
        with self._connection() as db:
            db.execute("""UPDATE telegram_uploads SET upload_status='pending',next_attempt_at=NULL,
                updated_at=? WHERE upload_status='no_mapping'""", (_now(),))

    def uncertain_telegram_uploads(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connection() as db:
            job_uploads = [dict(row) for row in db.execute(
                """SELECT upload.*,job.music_record_id FROM telegram_uploads upload
                   JOIN download_jobs job USING(job_id) WHERE upload.upload_status='uncertain'
                   AND NOT EXISTS (SELECT 1 FROM manual_telegram_uploads manual
                     WHERE manual.music_record_id=job.music_record_id
                       AND manual.chat_id=upload.chat_id
                       AND manual.message_thread_id=upload.message_thread_id
                       AND manual.upload_status='uncertain')
                   ORDER BY upload.updated_at LIMIT ?""", (max(1, min(limit, 200)),)
            )]
            manual_uploads = [dict(row) for row in db.execute(
                """SELECT 'manual:'||upload_id AS job_id,playlist_name,chat_id,
                          message_thread_id,upload_status,telegram_message_id,attempt_count,
                          last_error,music_record_id,created_at,updated_at
                   FROM manual_telegram_uploads WHERE upload_status='uncertain'
                   ORDER BY updated_at LIMIT ?""", (max(1, min(limit, 200)),)
            )]
            return (job_uploads + manual_uploads)[:max(1, min(limit, 200))]

    def unnotified_uncertain_uploads(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connection() as db:
            return [dict(row) for row in db.execute(
                """SELECT upload.*,job.music_record_id FROM telegram_uploads upload
                   JOIN download_jobs job USING(job_id) WHERE upload.upload_status='uncertain'
                   AND upload.admin_uncertain_notified=0 ORDER BY upload.updated_at LIMIT ?""",
                (max(1, min(limit, 200)),)
            )]

    def mark_upload_admin_notified(self, job_id: str, kind: str) -> None:
        column = {
            "no_mapping": "admin_no_mapping_notified",
            "failure": "admin_failure_notified",
            "uncertain": "admin_uncertain_notified",
        }.get(kind)
        if column is None:
            raise ValueError("Unsupported upload notification kind.")
        with self._connection() as db:
            db.execute(f"UPDATE telegram_uploads SET {column}=1,updated_at=? WHERE job_id=?", (_now(), job_id))

    def resolve_uncertain_upload(self, job_id: str, resolution: str) -> bool:
        if resolution not in {"sent", "retry"}:
            raise ValueError("Resolution must be sent or retry.")
        status = "uploaded" if resolution == "sent" else "pending"
        if job_id.startswith("manual:"):
            return self._resolve_manual_uncertain_upload(job_id.removeprefix("manual:"), status)
        with self._connection() as db:
            cursor = db.execute(
                """UPDATE telegram_uploads SET upload_status=?,next_attempt_at=NULL,updated_at=?
                   WHERE job_id=? AND upload_status='uncertain'""", (status, _now(), job_id)
            )
            if cursor.rowcount:
                row = db.execute(
                    """SELECT job.music_record_id,upload.chat_id,upload.message_thread_id
                       FROM telegram_uploads upload JOIN download_jobs job USING(job_id)
                       WHERE upload.job_id=?""", (job_id,)
                ).fetchone()
                if row:
                    db.execute(
                        """UPDATE manual_telegram_uploads SET upload_status=?,next_attempt_at=NULL,
                           last_error=NULL,updated_at=? WHERE music_record_id=? AND chat_id=?
                           AND message_thread_id=? AND upload_status='uncertain'""",
                        (status, _now(), row["music_record_id"], row["chat_id"], row["message_thread_id"]),
                    )
            return cursor.rowcount == 1

    def _resolve_manual_uncertain_upload(self, upload_id: str, status: str) -> bool:
        now = _now()
        with self._connection() as db:
            row = db.execute("SELECT * FROM manual_telegram_uploads WHERE upload_id=? AND upload_status='uncertain'",
                             (upload_id,)).fetchone()
            if row is None:
                return False
            db.execute(
                """UPDATE manual_telegram_uploads SET upload_status=?,next_attempt_at=NULL,
                   last_error=NULL,updated_at=? WHERE upload_id=?""",
                (status, now, upload_id),
            )
            db.execute(
                """UPDATE telegram_uploads SET upload_status=?,next_attempt_at=NULL,last_error=NULL,updated_at=?
                   WHERE job_id IN (SELECT job_id FROM download_jobs WHERE music_record_id=?)
                   AND chat_id=? AND message_thread_id=?""",
                (status, now, row["music_record_id"], row["chat_id"], row["message_thread_id"]),
            )
            return True

    def renew_download_lease(self, job_id: str, worker_id: str, lease_seconds: int = 180) -> bool:
        expires = (datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)).isoformat(timespec="seconds")
        with self._connection() as db:
            cursor = db.execute(
                "UPDATE download_jobs SET lease_expires_at=? WHERE job_id=? AND status='running' AND lease_owner=?",
                (expires, job_id, worker_id),
            )
            return cursor.rowcount == 1

    def assign_download_output_path(
        self, job_id: str, worker_id: str, proposed_path: str
    ) -> str | None:
        """Persist a collision-free path before any download or conversion starts."""
        base = Path(proposed_path)
        with self._connection() as db:
            row = db.execute(
                "SELECT output_path FROM download_jobs WHERE job_id=? AND status='running' AND lease_owner=?",
                (job_id, worker_id),
            ).fetchone()
            if row is None:
                return None
            if row["output_path"]:
                return str(row["output_path"])
            reserved = {
                str(item[0]) for item in db.execute(
                    "SELECT output_path FROM download_jobs WHERE output_path IS NOT NULL"
                )
            }
            counter = 0
            while True:
                candidate = base if counter == 0 else base.with_name(f"{base.stem} ({counter}){base.suffix}")
                if str(candidate) not in reserved and not candidate.exists():
                    break
                counter += 1
            db.execute(
                "UPDATE download_jobs SET output_path=? WHERE job_id=? AND status='running' AND lease_owner=?",
                (str(candidate), job_id, worker_id),
            )
            return str(candidate)

    def transition_download_job(
        self, job_id: str, worker_id: str, status: str, *,
        error_category: str | None = None, next_retry_at: str | None = None,
    ) -> bool:
        if status not in {"queued", "completed", "failed", "cancelled"}:
            raise ValueError("Unsupported download job transition.")
        now = _now()
        with self._connection() as db:
            cursor = db.execute(
                """UPDATE download_jobs SET status=?,completion_time=CASE WHEN ? IN ('completed','failed','cancelled') THEN ? ELSE completion_time END,
                       error_information=?,last_error_category=?,next_retry_at=?,lease_owner=NULL,lease_expires_at=NULL,
                       notification_status=CASE WHEN ? IN ('completed','failed') THEN 'pending' ELSE notification_status END
                   WHERE job_id=? AND status='running' AND lease_owner=?""",
                (status, status, now, error_category, error_category, next_retry_at, status, job_id, worker_id),
            )
            return cursor.rowcount == 1

    def get_download_job(self, job_id: str) -> dict[str, Any] | None:
        with self._connection() as db:
            row = db.execute("SELECT * FROM download_jobs WHERE job_id=?", (job_id,)).fetchone()
            return dict(row) if row else None

    def get_download_job_for_record(self, record_id: str) -> dict[str, Any] | None:
        with self._connection() as db:
            row = db.execute(
                "SELECT * FROM download_jobs WHERE music_record_id=? ORDER BY created_at DESC LIMIT 1",
                (record_id,),
            ).fetchone()
            return dict(row) if row else None

    def pending_download_notifications(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._connection() as db:
            rows = db.execute(
                """SELECT job_id,music_record_id,requesting_user_id,status,last_error_category
                   FROM download_jobs WHERE notification_status='pending'
                   ORDER BY completion_time,created_at LIMIT ?""",
                (max(1, min(limit, 50)),),
            ).fetchall()
            return [dict(row) for row in rows]

    def mark_download_notification(self, job_id: str, sent: bool) -> bool:
        with self._connection() as db:
            cursor = db.execute(
                "UPDATE download_jobs SET notification_status=? WHERE job_id=? AND notification_status='pending'",
                ("sent" if sent else "failed", job_id),
            )
            return cursor.rowcount == 1

    def list_download_jobs(self, requesting_user_id: int | str, limit: int = 10) -> list[dict[str, Any]]:
        with self._connection() as db:
            rows = db.execute(
                """SELECT job.job_id,job.music_record_id,job.status,job.created_at,job.start_time,job.completion_time,
                          job.attempt_count,job.last_error_category,item.title
                   FROM download_jobs job LEFT JOIN youtube_discovery_items item
                     ON item.music_record_id=job.music_record_id
                   WHERE job.requesting_user_id=? ORDER BY job.created_at DESC LIMIT ?""",
                (str(requesting_user_id), max(1, min(limit, 20))),
            ).fetchall()
            return [dict(row) for row in rows]

    def download_job_summary(self) -> dict[str, int]:
        with self._connection() as db:
            counts = {status: 0 for status in ("queued", "running", "completed", "failed", "cancelled")}
            for row in db.execute("SELECT status,count(*) AS total FROM download_jobs GROUP BY status"):
                counts[row["status"]] = int(row["total"])
            return counts

    def mark_youtube_csv_failure(
        self, selection_id: str, approving_user_id: int | str, error_code: str
    ) -> bool:
        safe_code = "".join(char for char in error_code if char.isalnum() or char == "_")[:80]
        with self._connection() as db:
            cursor = db.execute(
                """UPDATE youtube_discovery_items SET status='csv_failed',error_code=?,processed_at=?
                   WHERE selection_id=? AND requesting_user_id=? AND status='processing'""",
                (safe_code, _now(), selection_id, str(approving_user_id)),
            )
            if cursor.rowcount:
                self._activity(db, approving_user_id, "youtube_csv_failed", selection_id, safe_code)
            return cursor.rowcount == 1

    def create_approval(self, music_record_id: str, requesting_user_id: int | str) -> str:
        with self._connection() as db:
            existing = db.execute(
                "SELECT approval_id FROM approvals WHERE music_record_id=? AND status='pending'",
                (music_record_id,),
            ).fetchone()
            if existing:
                return str(existing["approval_id"])
            approval_id = str(uuid.uuid4())
            db.execute(
                "INSERT INTO approvals(approval_id,music_record_id,requesting_user_id,status,created_at) VALUES (?,?,?,'pending',?)",
                (approval_id, music_record_id, str(requesting_user_id), _now()),
            )
            return approval_id

    def decide_approval(self, approval_id: str, approving_user_id: int | str,
                        approved: bool) -> bool:
        status = "approved" if approved else "rejected"
        with self._connection() as db:
            cursor = db.execute(
                """UPDATE approvals SET approving_user_id=?, status=?, approved_at=?
                   WHERE approval_id=? AND status='pending'""",
                (str(approving_user_id), status, _now(), approval_id),
            )
            return cursor.rowcount == 1

    def create_download_job(self, music_record_id: str, requesting_user_id: int | str) -> str:
        with self._connection() as db:
            item = db.execute(
                """SELECT item.video_id,item.youtube_url FROM youtube_discovery_items item
                   JOIN approvals approval ON approval.approval_id=item.selection_id
                   WHERE item.music_record_id=? AND item.requesting_user_id=?
                     AND item.status='added' AND approval.status='approved'""",
                (music_record_id, str(requesting_user_id)),
            ).fetchone()
            if item is None:
                raise ValueError("Only explicitly approved YouTube records may enter the download queue.")
            return self._create_approved_download_job(
                db, music_record_id, item["video_id"], item["youtube_url"], requesting_user_id
            )

    def update_job(self, job_id: str, status: str, error_information: str | None = None) -> bool:
        now = _now()
        with self._connection() as db:
            cursor = db.execute(
                """UPDATE download_jobs SET status=?,
                   start_time=CASE WHEN ?='running' AND start_time IS NULL THEN ? ELSE start_time END,
                   completion_time=CASE WHEN ? IN ('completed','failed','cancelled') THEN ? ELSE completion_time END,
                   error_information=? WHERE job_id=?""",
                (status, status, now, status, now, error_information, job_id),
            )
            return cursor.rowcount == 1

    def record_activity(self, action: str, result: str = "", user_id: int | str | None = None,
                        record_id: str | None = None, job_id: str | None = None) -> None:
        with self._connection() as db:
            db.execute(
                "INSERT INTO activity_logs(telegram_user_id,action,related_record_id,related_job_id,timestamp,result) VALUES (?,?,?,?,?,?)",
                (str(user_id) if user_id is not None else None, action, record_id, job_id, _now(), result),
            )

    def cache_telegram_audio(self, music_record_id: str, navidrome_track_id: str,
                             telegram_file_id: str) -> None:
        with self._connection() as db:
            db.execute(
                """INSERT INTO telegram_audio_cache(music_record_id,navidrome_track_id,telegram_file_id,upload_timestamp)
                   VALUES (?,?,?,?) ON CONFLICT(music_record_id) DO UPDATE SET
                   navidrome_track_id=excluded.navidrome_track_id,
                   telegram_file_id=excluded.telegram_file_id,
                   upload_timestamp=excluded.upload_timestamp""",
                (music_record_id, navidrome_track_id, telegram_file_id, _now()),
            )
