"""SQLite-backed persistent job queue."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator

import aiosqlite


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_type TEXT NOT NULL CHECK(media_type IN ('movie', 'episode')),
    media_path TEXT NOT NULL,
    source_type TEXT NOT NULL CHECK(source_type IN ('external', 'embedded')),
    source_path TEXT,
    source_stream_index INTEGER,
    output_path TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('QUEUED', 'RUNNING', 'COMPLETED', 'FAILED', 'INTERRUPTED')),
    progress_current INTEGER NOT NULL DEFAULT 0,
    progress_total INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    process_id TEXT,
    title TEXT NOT NULL DEFAULT '',
    library_type TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_media ON jobs(media_path);

-- Only one active job per output path. This prevents duplicate queued/running
-- jobs for the same subtitle across concurrent web requests or processes.
CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_active_output
ON jobs(output_path) WHERE status IN ('QUEUED', 'RUNNING');

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Process heartbeats enforce the single-process worker topology and let
-- startup recovery distinguish crashed workers from active ones.
CREATE TABLE IF NOT EXISTS worker_heartbeats (
    process_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    last_heartbeat TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_worker_heartbeats_last
ON worker_heartbeats(last_heartbeat);
"""


class JobQueueError(Exception):
    """Raised for job queue errors."""


@dataclass(frozen=True, slots=True)
class Job:
    id: int
    media_type: str
    media_path: str
    source_type: str
    source_path: str | None
    source_stream_index: int | None
    output_path: str
    status: str
    progress_current: int
    progress_total: int
    error_message: str | None
    created_at: str
    started_at: str | None
    completed_at: str | None
    process_id: str | None
    title: str
    library_type: str

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "media_type": self.media_type,
            "media_path": self.media_path,
            "source_type": self.source_type,
            "source_path": self.source_path,
            "source_stream_index": self.source_stream_index,
            "output_path": self.output_path,
            "status": self.status,
            "progress_current": self.progress_current,
            "progress_total": self.progress_total,
            "error_message": self.error_message,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "process_id": self.process_id,
            "title": self.title,
            "library_type": self.library_type,
        }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _process_id() -> str:
    return f"{os.getpid()}@{datetime.now(timezone.utc).isoformat()}"


def _heartbeat_cutoff(threshold_seconds: int) -> str:
    from datetime import timedelta

    return (datetime.now(timezone.utc) - timedelta(seconds=threshold_seconds)).isoformat()


def _row_to_job(row: sqlite3.Row) -> Job:
    return Job(
        id=row["id"],
        media_type=row["media_type"],
        media_path=row["media_path"],
        source_type=row["source_type"],
        source_path=row["source_path"],
        source_stream_index=row["source_stream_index"],
        output_path=row["output_path"],
        status=row["status"],
        progress_current=row["progress_current"],
        progress_total=row["progress_total"],
        error_message=row["error_message"],
        created_at=row["created_at"],
        started_at=row["started_at"],
        completed_at=row["completed_at"],
        process_id=row["process_id"],
        title=row["title"],
        library_type=row["library_type"],
    )


class Database:
    def __init__(self, database_url: str):
        self.database_url = database_url
        self._lock = asyncio.Lock()
        self._process_id = _process_id()

    @property
    def process_id(self) -> str:
        return self._process_id

    @property
    def _db_path(self) -> Path:
        if self.database_url.startswith("sqlite:///"):
            return Path(self.database_url[len("sqlite:///") :])
        return Path(self.database_url)

    async def migrate(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.database_url) as db:
            await db.executescript(SCHEMA)
            await db.commit()

    async def reset_running_jobs(self, heartbeat_threshold_seconds: int = 30) -> int:
        """Mark RUNNING jobs as INTERRUPTED when their owning process is gone.

        Jobs owned by processes that still send heartbeats are left untouched.
        Callers must ensure no other active process exists before invoking this.
        """
        cutoff = _heartbeat_cutoff(threshold_seconds=heartbeat_threshold_seconds)
        async with self._lock, aiosqlite.connect(self.database_url) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                UPDATE jobs
                SET status = 'INTERRUPTED', process_id = NULL
                WHERE status = 'RUNNING'
                  AND process_id NOT IN (
                      SELECT process_id FROM worker_heartbeats
                      WHERE last_heartbeat > ?
                  )
                RETURNING id
                """,
                (cutoff,),
            )
            rows = await cursor.fetchall()
            await db.commit()
            return len(rows)

    async def create_job(
        self,
        *,
        media_type: str,
        media_path: str,
        source_type: str,
        source_path: str | None,
        source_stream_index: int | None,
        output_path: str,
        title: str,
        library_type: str,
    ) -> Job:
        async with self._lock, aiosqlite.connect(self.database_url) as db:
            db.row_factory = aiosqlite.Row
            try:
                cursor = await db.execute(
                    """
                    INSERT INTO jobs (
                        media_type, media_path, source_type, source_path,
                        source_stream_index, output_path, status, created_at,
                        title, library_type
                    ) VALUES (?, ?, ?, ?, ?, ?, 'QUEUED', ?, ?, ?)
                    RETURNING *
                    """,
                    (
                        media_type,
                        media_path,
                        source_type,
                        source_path,
                        source_stream_index,
                        output_path,
                        _now(),
                        title,
                        library_type,
                    ),
                )
                row = await cursor.fetchone()
                await db.commit()
                return _row_to_job(row)
            except sqlite3.IntegrityError as exc:
                await db.rollback()
                raise JobQueueError(
                    f"An active job already exists for output: {output_path}"
                ) from exc

    async def claim_next_job(self) -> Job | None:
        """Atomically claim the oldest queued job.

        SQLite serializes concurrent UPDATE statements, so only one caller will
        receive the returned row even across multiple processes.
        """
        now = _now()
        async with aiosqlite.connect(self.database_url) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                UPDATE jobs
                SET status = 'RUNNING', process_id = ?, started_at = ?
                WHERE id = (
                    SELECT id FROM jobs
                    WHERE status = 'QUEUED'
                    ORDER BY created_at ASC
                    LIMIT 1
                )
                RETURNING *
                """,
                (self._process_id, now),
            )
            row = await cursor.fetchone()
            await db.commit()
            return _row_to_job(row) if row else None

    async def active_processes(self, threshold_seconds: int = 30) -> list[str]:
        """Return process IDs with recent heartbeats."""
        cutoff = _heartbeat_cutoff(threshold_seconds=threshold_seconds)
        async with aiosqlite.connect(self.database_url) as db:
            cursor = await db.execute(
                "SELECT process_id FROM worker_heartbeats WHERE last_heartbeat > ?",
                (cutoff,),
            )
            rows = await cursor.fetchall()
            return [row[0] for row in rows]

    async def acquire_ownership(self, heartbeat_threshold_seconds: int = 30) -> None:
        """Atomically claim single-process ownership of this database.

        The operation is one SQL statement, so concurrent startup attempts are
        serialized by SQLite. If another process has a fresh heartbeat, this
        call raises ``JobQueueError``.
        """
        cutoff = _heartbeat_cutoff(threshold_seconds=heartbeat_threshold_seconds)
        now = _now()
        async with aiosqlite.connect(self.database_url) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                INSERT INTO worker_heartbeats (process_id, started_at, last_heartbeat)
                SELECT ?, ?, ?
                WHERE NOT EXISTS (
                    SELECT 1 FROM worker_heartbeats
                    WHERE last_heartbeat > ? AND process_id != ?
                )
                ON CONFLICT(process_id) DO UPDATE SET
                    started_at = excluded.started_at,
                    last_heartbeat = excluded.last_heartbeat
                RETURNING process_id
                """,
                (self._process_id, now, now, cutoff, self._process_id),
            )
            row = await cursor.fetchone()
            await db.commit()
            if row is None:
                cursor = await db.execute(
                    "SELECT process_id FROM worker_heartbeats "
                    "WHERE last_heartbeat > ? AND process_id != ?",
                    (cutoff, self._process_id),
                )
                rows = await cursor.fetchall()
                raise JobQueueError(
                    "Another process is already running (single-process topology). "
                    f"Active heartbeats: {[r[0] for r in rows]}"
                )

    async def update_heartbeat(self) -> None:
        now = _now()
        async with aiosqlite.connect(self.database_url) as db:
            await db.execute(
                "UPDATE worker_heartbeats SET last_heartbeat = ? WHERE process_id = ?",
                (now, self._process_id),
            )
            await db.commit()

    async def unregister_heartbeat(self) -> None:
        async with aiosqlite.connect(self.database_url) as db:
            await db.execute(
                "DELETE FROM worker_heartbeats WHERE process_id = ?",
                (self._process_id,),
            )
            await db.commit()

    async def get_job(self, job_id: int) -> Job | None:
        async with aiosqlite.connect(self.database_url) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT * FROM jobs WHERE id = ?", (job_id,)
            )
            row = await cursor.fetchone()
            return _row_to_job(row) if row else None

    async def list_jobs(
        self,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Job]:
        async with aiosqlite.connect(self.database_url) as db:
            db.row_factory = aiosqlite.Row
            if status:
                cursor = await db.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status = ?
                    ORDER BY created_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    (status, limit, offset),
                )
            else:
                cursor = await db.execute(
                    """
                    SELECT * FROM jobs
                    ORDER BY created_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    (limit, offset),
                )
            rows = await cursor.fetchall()
            return [_row_to_job(row) for row in rows]

    async def update_progress(
        self,
        job_id: int,
        current: int,
        total: int,
    ) -> None:
        async with aiosqlite.connect(self.database_url) as db:
            await db.execute(
                """
                UPDATE jobs
                SET progress_current = ?, progress_total = ?
                WHERE id = ?
                """,
                (current, total, job_id),
            )
            await db.commit()

    async def mark_completed(self, job_id: int) -> None:
        async with aiosqlite.connect(self.database_url) as db:
            await db.execute(
                """
                UPDATE jobs
                SET status = 'COMPLETED', completed_at = ?, progress_current = progress_total
                WHERE id = ?
                """,
                (_now(), job_id),
            )
            await db.commit()

    async def mark_failed(self, job_id: int, error_message: str) -> None:
        async with aiosqlite.connect(self.database_url) as db:
            await db.execute(
                """
                UPDATE jobs
                SET status = 'FAILED', completed_at = ?, error_message = ?
                WHERE id = ?
                """,
                (_now(), error_message, job_id),
            )
            await db.commit()

    async def retry_job(self, job_id: int) -> Job:
        async with self._lock, aiosqlite.connect(self.database_url) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT * FROM jobs
                WHERE id = ? AND status IN ('FAILED', 'INTERRUPTED')
                """,
                (job_id,),
            )
            row = await cursor.fetchone()
            if not row:
                raise JobQueueError("Job cannot be retried.")

            await db.execute(
                """
                UPDATE jobs
                SET status = 'QUEUED', error_message = NULL, completed_at = NULL,
                    process_id = NULL, progress_current = 0
                WHERE id = ?
                """,
                (job_id,),
            )
            await db.commit()

            cursor = await db.execute(
                "SELECT * FROM jobs WHERE id = ?", (job_id,)
            )
            row = await cursor.fetchone()
            assert row is not None
            return _row_to_job(row)

    async def job_counts(self) -> dict[str, int]:
        async with aiosqlite.connect(self.database_url) as db:
            cursor = await db.execute(
                """
                SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status
                """
            )
            rows = await cursor.fetchall()
            counts = {
                "QUEUED": 0,
                "RUNNING": 0,
                "COMPLETED": 0,
                "FAILED": 0,
                "INTERRUPTED": 0,
            }
            for status, cnt in rows:
                counts[status] = cnt
            return counts

    async def get_setting(self, key: str, default: str | None = None) -> str | None:
        async with aiosqlite.connect(self.database_url) as db:
            cursor = await db.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            )
            row = await cursor.fetchone()
            return row[0] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        async with aiosqlite.connect(self.database_url) as db:
            await db.execute(
                """
                INSERT INTO settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )
            await db.commit()
