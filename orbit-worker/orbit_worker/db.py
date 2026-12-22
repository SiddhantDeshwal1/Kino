from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Dict, List, Optional


VALID_JOB_STATES = ("detected", "validating", "validated", "importing", "imported", "failed")


class StateStore:
    """SQLite state persistence for orbit-worker jobs, events, requests, and retention."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self.conn.execute("PRAGMA busy_timeout=15000;")
        self._init_schema()

    def close(self) -> None:
        self.conn.close()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                torrent_hash TEXT PRIMARY KEY,
                torrent_name TEXT NOT NULL,
                media_type TEXT NOT NULL CHECK(media_type IN ('movie', 'series')),
                category TEXT NOT NULL,
                request_id INTEGER,
                release_path TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('detected', 'validating', 'validated', 'importing', 'imported', 'failed')),
                size_signature TEXT,
                stable_polls INTEGER NOT NULL DEFAULT 0,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                next_retry_at REAL,
                arr_command_id INTEGER,
                arr_item_id INTEGER,
                imported_files_json TEXT,
                invalid_path TEXT,
                last_error TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(state);

            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                requester_id TEXT,
                media_id TEXT,
                media_type TEXT,
                request_id INTEGER,
                timestamp REAL NOT NULL,
                reason TEXT NOT NULL,
                details_json TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_events_type_ts ON events(event_type, timestamp);

            CREATE TABLE IF NOT EXISTS media_retention (
                file_path TEXT PRIMARY KEY,
                media_type TEXT NOT NULL CHECK(media_type IN ('movie', 'episode')),
                arr_item_id INTEGER NOT NULL,
                arr_file_id INTEGER,
                series_id INTEGER,
                title TEXT NOT NULL,
                imported_at REAL NOT NULL,
                last_activity_at REAL NOT NULL,
                enrolled INTEGER NOT NULL DEFAULT 1,
                deleted_at REAL
            );

            CREATE INDEX IF NOT EXISTS idx_retention_active ON media_retention(enrolled, deleted_at);

            CREATE TABLE IF NOT EXISTS request_tracking (
                request_id INTEGER PRIMARY KEY,
                media_type TEXT NOT NULL CHECK(media_type IN ('movie', 'tv')),
                tmdb_id INTEGER,
                tvdb_id INTEGER,
                requester_id TEXT,
                dispatched_at REAL NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending',
                arr_item_id INTEGER,
                stall_reported_at REAL,
                last_error TEXT,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS worker_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )

    # ------------------------------------------------------------------
    # Meta helpers
    # ------------------------------------------------------------------
    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.conn.execute(
            "SELECT value FROM worker_meta WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            """
            INSERT INTO worker_meta (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------
    def get_job(self, torrent_hash: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM jobs WHERE torrent_hash = ?", (torrent_hash.lower(),)
        ).fetchone()
        return dict(row) if row else None

    def list_jobs(self, states: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        if states:
            placeholders = ",".join("?" for _ in states)
            rows = self.conn.execute(
                f"SELECT * FROM jobs WHERE state IN ({placeholders}) ORDER BY created_at ASC",
                tuple(states),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM jobs ORDER BY created_at ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_detected_job(
        self,
        *,
        torrent_hash: str,
        torrent_name: str,
        media_type: str,
        category: str,
        release_path: str,
        size_signature: str,
        request_id: Optional[int] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else now
        thash = torrent_hash.lower()
        existing = self.get_job(thash)
        if existing is None:
            self.conn.execute(
                """
                INSERT INTO jobs (
                    torrent_hash, torrent_name, media_type, category, request_id,
                    release_path, state, size_signature, stable_polls,
                    attempt_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'detected', ?, 1, 0, ?, ?)
                """,
                (
                    thash,
                    torrent_name,
                    media_type,
                    category,
                    request_id,
                    release_path,
                    size_signature,
                    ts,
                    ts,
                ),
            )
            return self.get_job(thash)  # type: ignore[return-value]

        if existing["state"] == "detected":
            if (
                existing["size_signature"] == size_signature
                and existing["release_path"] == release_path
            ):
                stable_polls = int(existing["stable_polls"]) + 1
            else:
                stable_polls = 1
            self.conn.execute(
                """
                UPDATE jobs
                SET torrent_name = ?, release_path = ?, size_signature = ?,
                    stable_polls = ?, request_id = COALESCE(?, request_id),
                    updated_at = ?
                WHERE torrent_hash = ?
                """,
                (
                    torrent_name,
                    release_path,
                    size_signature,
                    stable_polls,
                    request_id,
                    ts,
                    thash,
                ),
            )
            return self.get_job(thash)  # type: ignore[return-value]

        return existing

    def update_job(
        self,
        torrent_hash: str,
        *,
        state: Optional[str] = None,
        attempt_count: Optional[int] = None,
        next_retry_at: Any = ...,
        arr_command_id: Any = ...,
        arr_item_id: Any = ...,
        imported_files: Any = ...,
        invalid_path: Any = ...,
        last_error: Any = ...,
        request_id: Any = ...,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else now
        thash = torrent_hash.lower()
        fields: List[str] = ["updated_at = ?"]
        values: List[Any] = [ts]

        if state is not None:
            if state not in VALID_JOB_STATES:
                raise ValueError(f"Invalid job state: {state}")
            fields.append("state = ?")
            values.append(state)
        if attempt_count is not None:
            fields.append("attempt_count = ?")
            values.append(attempt_count)
        if next_retry_at is not ...:
            fields.append("next_retry_at = ?")
            values.append(next_retry_at)
        if arr_command_id is not ...:
            fields.append("arr_command_id = ?")
            values.append(arr_command_id)
        if arr_item_id is not ...:
            fields.append("arr_item_id = ?")
            values.append(arr_item_id)
        if imported_files is not ...:
            fields.append("imported_files_json = ?")
            values.append(
                json.dumps(imported_files) if imported_files is not None else None
            )
        if invalid_path is not ...:
            fields.append("invalid_path = ?")
            values.append(invalid_path)
        if last_error is not ...:
            fields.append("last_error = ?")
            values.append(last_error)
        if request_id is not ...:
            fields.append("request_id = ?")
            values.append(request_id)

        values.append(thash)
        self.conn.execute(
            f"UPDATE jobs SET {', '.join(fields)} WHERE torrent_hash = ?",
            tuple(values),
        )
        updated = self.get_job(thash)
        if updated is None:
            raise KeyError(f"Job not found: {thash}")
        return updated

    # ------------------------------------------------------------------
    # Events (retained for future requester notifications)
    # ------------------------------------------------------------------
    def record_event(
        self,
        *,
        event_type: str,
        reason: str,
        requester_id: Optional[str] = None,
        media_id: Optional[str] = None,
        media_type: Optional[str] = None,
        request_id: Optional[int] = None,
        details: Optional[Dict[str, Any]] = None,
        now: Optional[float] = None,
    ) -> int:
        ts = time.time() if now is None else now
        cur = self.conn.execute(
            """
            INSERT INTO events (
                event_type, requester_id, media_id, media_type,
                request_id, timestamp, reason, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_type,
                requester_id,
                media_id,
                media_type,
                request_id,
                ts,
                reason,
                json.dumps(details, sort_keys=True) if details else None,
            ),
        )
        return int(cur.lastrowid)

    def list_events(self, event_type: Optional[str] = None) -> List[Dict[str, Any]]:
        if event_type:
            rows = self.conn.execute(
                "SELECT * FROM events WHERE event_type = ? ORDER BY id ASC",
                (event_type,),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM events ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Media retention tracking
    # ------------------------------------------------------------------
    def enroll_media_item(
        self,
        *,
        file_path: str,
        media_type: str,
        arr_item_id: int,
        title: str,
        arr_file_id: Optional[int] = None,
        series_id: Optional[int] = None,
        imported_at: Optional[float] = None,
        enrolled: bool = True,
    ) -> None:
        ts = time.time() if imported_at is None else imported_at
        self.conn.execute(
            """
            INSERT INTO media_retention (
                file_path, media_type, arr_item_id, arr_file_id, series_id,
                title, imported_at, last_activity_at, enrolled, deleted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            ON CONFLICT(file_path) DO UPDATE SET
                arr_item_id = excluded.arr_item_id,
                arr_file_id = COALESCE(excluded.arr_file_id, media_retention.arr_file_id),
                series_id = COALESCE(excluded.series_id, media_retention.series_id),
                title = excluded.title,
                enrolled = excluded.enrolled,
                deleted_at = NULL
            """,
            (
                file_path,
                media_type,
                arr_item_id,
                arr_file_id,
                series_id,
                title,
                ts,
                ts,
                1 if enrolled else 0,
            ),
        )

    def list_enrolled_media(self) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM media_retention
            WHERE enrolled = 1 AND deleted_at IS NULL
            ORDER BY imported_at ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def update_media_last_activity(self, file_path: str, last_activity_at: float) -> None:
        self.conn.execute(
            """
            UPDATE media_retention
            SET last_activity_at = MAX(last_activity_at, ?)
            WHERE file_path = ?
            """,
            (last_activity_at, file_path),
        )

    def mark_media_deleted(self, file_path: str, now: Optional[float] = None) -> None:
        ts = time.time() if now is None else now
        self.conn.execute(
            "UPDATE media_retention SET deleted_at = ? WHERE file_path = ?",
            (ts, file_path),
        )

    # ------------------------------------------------------------------
    # Request tracking (6-hour no-result window)
    # ------------------------------------------------------------------
    def get_tracked_request(self, request_id: int) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM request_tracking WHERE request_id = ?", (request_id,)
        ).fetchone()
        return dict(row) if row else None

    def upsert_tracked_request(
        self,
        *,
        request_id: int,
        media_type: str,
        tmdb_id: Optional[int],
        tvdb_id: Optional[int],
        requester_id: Optional[str],
        dispatched_at: float,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else now
        existing = self.get_tracked_request(request_id)
        if existing is None:
            self.conn.execute(
                """
                INSERT INTO request_tracking (
                    request_id, media_type, tmdb_id, tvdb_id, requester_id,
                    dispatched_at, state, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    request_id,
                    media_type,
                    tmdb_id,
                    tvdb_id,
                    requester_id,
                    dispatched_at,
                    ts,
                ),
            )
            return self.get_tracked_request(request_id)  # type: ignore[return-value]
        return existing

    def update_tracked_request(
        self,
        request_id: int,
        *,
        state: Optional[str] = None,
        arr_item_id: Any = ...,
        stall_reported_at: Any = ...,
        last_error: Any = ...,
        now: Optional[float] = None,
    ) -> None:
        ts = time.time() if now is None else now
        fields = ["updated_at = ?"]
        values: List[Any] = [ts]
        if state is not None:
            fields.append("state = ?")
            values.append(state)
        if arr_item_id is not ...:
            fields.append("arr_item_id = ?")
            values.append(arr_item_id)
        if stall_reported_at is not ...:
            fields.append("stall_reported_at = ?")
            values.append(stall_reported_at)
        if last_error is not ...:
            fields.append("last_error = ?")
            values.append(last_error)
        values.append(request_id)
        self.conn.execute(
            f"UPDATE request_tracking SET {', '.join(fields)} WHERE request_id = ?",
            tuple(values),
        )
