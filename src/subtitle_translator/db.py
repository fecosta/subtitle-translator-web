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

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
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

    async def reset_running_jobs(self) -> int:
        async with self._lock, aiosqlite.connect(self.database_url) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                UPDATE jobs
                SET status = 'INTERRUPTED', process_id = NULL
                WHERE status = 'RUNNING'
                RETURNING id
                """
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
            cursor = await db.execute(
                """
                SELECT id, status FROM jobs
                WHERE output_path = ? AND status IN ('QUEUED', 'RUNNING')
                LIMIT 1
                """,
                (output_path,),
            )
            existing = await cursor.fetchone()
            if existing:
                raise JobQueueError(
                    f"An active job already exists for this output (id={existing['id']})."
                )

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

    async def claim_next_job(self) -> Job | None:
        async with self._lock, aiosqlite.connect(self.database_url) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT * FROM jobs
                WHERE status = 'QUEUED'
                ORDER BY created_at ASC
                LIMIT 1
                """
            )
            row = await cursor.fetchone()
            if not row:
                return None

            job_id = row["id"]
            process_id = _process_id()
            now = _now()
            await db.execute(
                """
                UPDATE jobs
                SET status = 'RUNNING', process_id = ?, started_at = ?
                WHERE id = ?
                """,
                (process_id, now, job_id),
            )
            await db.commit()

            cursor = await db.execute(
                "SELECT * FROM jobs WHERE id = ?", (job_id,)
            )
            row = await cursor.fetchone()
            assert row is not None
            return _row_to_job(row)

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
