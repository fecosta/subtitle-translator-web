"""SQLite persistence (stdlib ``sqlite3``, WAL mode, one connection per unit of work)."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

_MIGRATIONS: dict[int, str] = {
    1: """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    csrf_token TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_seen REAL NOT NULL
);

CREATE TABLE scans (
    id INTEGER PRIMARY KEY,
    library_key TEXT NOT NULL,
    job_id INTEGER,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL,
    directories INTEGER NOT NULL DEFAULT 0,
    videos INTEGER NOT NULL DEFAULT 0,
    items INTEGER NOT NULL DEFAULT 0,
    probed INTEGER NOT NULL DEFAULT 0,
    errors_json TEXT NOT NULL DEFAULT '[]',
    message TEXT
);
CREATE INDEX scans_library ON scans(library_key, id);

CREATE TABLE media_items (
    id INTEGER PRIMARY KEY,
    library_key TEXT NOT NULL,
    item_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    rel_dir TEXT NOT NULL,
    display_name TEXT NOT NULL,
    title TEXT NOT NULL,
    show_name TEXT,
    season INTEGER,
    episode INTEGER,
    episode_code TEXT,
    video_files_json TEXT NOT NULL,
    category TEXT NOT NULL,
    ambiguous_json TEXT NOT NULL,
    external_json TEXT NOT NULL,
    embedded_json TEXT,
    probe_status TEXT NOT NULL,
    probe_error TEXT,
    probed_at REAL,
    eligible_tracks INTEGER NOT NULL DEFAULT 0,
    translate_status TEXT,
    translate_reason TEXT,
    extract_status TEXT,
    extract_reason TEXT,
    scan_id INTEGER NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(library_key, item_key)
);
CREATE INDEX media_items_category ON media_items(library_key, category);
CREATE INDEX media_items_title ON media_items(library_key, title, display_name);
CREATE INDEX media_items_show ON media_items(library_key, show_name, season, episode);

CREATE TABLE probe_cache (
    path TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    streams_json TEXT NOT NULL,
    error TEXT,
    probed_at REAL NOT NULL
);

CREATE TABLE plans (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    plan_hash TEXT NOT NULL,
    body_json TEXT NOT NULL,
    consumed_job_id INTEGER
);

CREATE TABLE jobs (
    id INTEGER PRIMARY KEY,
    type TEXT NOT NULL,
    status TEXT NOT NULL,
    title TEXT NOT NULL,
    params_json TEXT NOT NULL,
    plan_id INTEGER REFERENCES plans(id),
    paid INTEGER NOT NULL DEFAULT 0,
    requires_storage INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    updated_at REAL NOT NULL,
    run_seconds REAL NOT NULL DEFAULT 0,
    run_started_at REAL,
    control TEXT,
    total_items INTEGER NOT NULL DEFAULT 0,
    processed_items INTEGER NOT NULL DEFAULT 0,
    current_item TEXT,
    batches_total INTEGER NOT NULL DEFAULT 0,
    batches_done INTEGER NOT NULL DEFAULT 0,
    budget_usd REAL,
    uncertain_requests INTEGER NOT NULL DEFAULT 0,
    needs_uncertain_ack INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    summary_json TEXT NOT NULL DEFAULT '{}',
    attempt INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX jobs_status ON jobs(status, id);

CREATE TABLE job_items (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    seq INTEGER NOT NULL,
    label TEXT NOT NULL,
    library_key TEXT,
    item_key TEXT,
    source_kind TEXT NOT NULL DEFAULT 'library',
    source_path TEXT,
    source_sha256 TEXT,
    video_path TEXT,
    track_json TEXT,
    output_path TEXT,
    output_mode TEXT NOT NULL DEFAULT 'alongside',
    status TEXT NOT NULL,
    reason TEXT,
    est_input_tokens INTEGER NOT NULL DEFAULT 0,
    est_output_tokens INTEGER NOT NULL DEFAULT 0,
    est_cost_usd REAL,
    batches_total INTEGER NOT NULL DEFAULT 0,
    batches_done INTEGER NOT NULL DEFAULT 0,
    entries_total INTEGER NOT NULL DEFAULT 0,
    validation TEXT,
    started_at REAL,
    finished_at REAL,
    UNIQUE(job_id, seq)
);
CREATE INDEX job_items_job ON job_items(job_id, seq);

CREATE TABLE active_destinations (
    path TEXT PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES jobs(id)
);

CREATE TABLE idempotency_keys (
    key TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    created_at REAL NOT NULL
);

CREATE TABLE usage_events (
    id INTEGER PRIMARY KEY,
    job_id INTEGER REFERENCES jobs(id),
    item_id INTEGER,
    ts REAL NOT NULL,
    model TEXT NOT NULL,
    kind TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL,
    estimated_cost_usd REAL,
    note TEXT
);
CREATE INDEX usage_events_ts ON usage_events(ts);
CREATE INDEX usage_events_job ON usage_events(job_id);

CREATE TABLE inflight_requests (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    item_id INTEGER,
    model TEXT NOT NULL,
    started_at REAL NOT NULL,
    estimated_cost_usd REAL
);

CREATE TABLE job_events (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    ts REAL NOT NULL,
    level TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX job_events_job ON job_events(job_id, id);

CREATE TABLE temp_journal (
    path TEXT PRIMARY KEY,
    job_id INTEGER,
    created_at REAL NOT NULL
);

CREATE TABLE uploads (
    id TEXT PRIMARY KEY,
    original_name TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    entries INTEGER NOT NULL,
    created_at REAL NOT NULL
);
""",
}


# Additive columns, applied idempotently after the versioned migrations.
# They deliberately do not bump SCHEMA_VERSION: the previous release refuses a
# database whose schema version is newer than its own, while it reads and
# writes tables with extra (nullable or defaulted) columns without noticing.
# Rolling back the image therefore needs no database restore.
_ADDITIVE_COLUMNS: list[tuple[str, str, str]] = [
    ("media_items", "coverage_status", "TEXT"),
    ("media_items", "coverage_action", "TEXT"),
    ("media_items", "ptbr_external", "INTEGER NOT NULL DEFAULT 0"),
    ("media_items", "ptbr_embedded", "INTEGER NOT NULL DEFAULT 0"),
    ("media_items", "generic_pt", "INTEGER NOT NULL DEFAULT 0"),
    ("media_items", "coverage_json", "TEXT"),
    # v1.3 Auto Sync: which job item an operation belongs to (batch application)
    # and the synchronization metadata of the operation.
    ("subtitle_operations", "job_item_id", "INTEGER"),
    ("subtitle_operations", "details_json", "TEXT"),
]
_ADDITIVE_INDEXES = [
    "CREATE INDEX IF NOT EXISTS media_items_coverage ON media_items(library_key, coverage_status)",
]

# Additive tables (v1.1, v1.3, v1.4.1), created idempotently for the same reason: the
# previous release never reads them, so rolling the image back stays possible.
# Media items are referenced by (library_key, item_key) because inventory row
# ids change on every rescan.
_ADDITIVE_TABLES = """
CREATE TABLE IF NOT EXISTS subtitle_operations (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    library_key TEXT NOT NULL,
    item_key TEXT NOT NULL,
    subtitle_rel TEXT NOT NULL,
    filename TEXT NOT NULL,
    offset_ms INTEGER,
    expected_sha256 TEXT,
    result_sha256 TEXT,
    backup_id TEXT,
    source_backup_id TEXT,
    job_id INTEGER,
    plan_id INTEGER,
    message TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS subtitle_operations_subtitle
    ON subtitle_operations(library_key, subtitle_rel, id);
CREATE UNIQUE INDEX IF NOT EXISTS subtitle_operations_active
    ON subtitle_operations(library_key, subtitle_rel)
    WHERE status IN ('pending', 'backing_up', 'publishing');

CREATE TABLE IF NOT EXISTS subtitle_backups (
    id INTEGER PRIMARY KEY,
    backup_id TEXT NOT NULL UNIQUE,
    library_key TEXT NOT NULL,
    item_key TEXT NOT NULL,
    subtitle_rel TEXT NOT NULL,
    filename TEXT NOT NULL,
    stored_name TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    reason TEXT NOT NULL,
    operation_id INTEGER,
    verified_at REAL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS subtitle_backups_subtitle
    ON subtitle_backups(library_key, subtitle_rel, id);

CREATE TABLE IF NOT EXISTS provider_searches (
    id INTEGER PRIMARY KEY,
    provider TEXT NOT NULL,
    library_key TEXT NOT NULL,
    item_key TEXT NOT NULL,
    language TEXT NOT NULL,
    status TEXT NOT NULL,
    outcome TEXT,
    error TEXT,
    query_json TEXT NOT NULL DEFAULT '{}',
    results_json TEXT NOT NULL DEFAULT '[]',
    recommended_file_id INTEGER,
    video_fingerprint TEXT,
    job_id INTEGER,
    searched_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    UNIQUE(provider, library_key, item_key, language)
);
CREATE INDEX IF NOT EXISTS provider_searches_outcome
    ON provider_searches(library_key, language, outcome);

CREATE TABLE IF NOT EXISTS provider_downloads (
    id INTEGER PRIMARY KEY,
    provider TEXT NOT NULL,
    job_id INTEGER,
    job_item_id INTEGER,
    library_key TEXT,
    item_key TEXT,
    file_id INTEGER NOT NULL,
    language TEXT NOT NULL,
    variant TEXT NOT NULL DEFAULT 'standard',
    release_name TEXT,
    destination TEXT,
    status TEXT NOT NULL,
    link TEXT,
    link_expires_at REAL,
    remaining INTEGER,
    content_sha256 TEXT,
    message TEXT,
    authorized_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS provider_downloads_job ON provider_downloads(job_id, job_item_id);
CREATE INDEX IF NOT EXISTS provider_downloads_file ON provider_downloads(provider, file_id, status);

CREATE TABLE IF NOT EXISTS sync_analyses (
    id INTEGER PRIMARY KEY,
    analysis_id TEXT NOT NULL UNIQUE,
    job_id INTEGER,
    job_item_id INTEGER,
    library_key TEXT NOT NULL,
    item_key TEXT NOT NULL,
    subtitle_rel TEXT NOT NULL,
    filename TEXT NOT NULL,
    method TEXT NOT NULL,
    reference_json TEXT NOT NULL DEFAULT '{}',
    target_sha256 TEXT,
    target_size INTEGER,
    status TEXT NOT NULL,
    outcome TEXT,
    engine TEXT,
    engine_version TEXT,
    offset_ms INTEGER,
    scale REAL,
    score REAL,
    result_json TEXT NOT NULL DEFAULT '{}',
    candidate_name TEXT,
    candidate_sha256 TEXT,
    candidate_size INTEGER,
    message TEXT,
    applied_operation_id INTEGER,
    created_at REAL NOT NULL,
    finished_at REAL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sync_analyses_subtitle ON sync_analyses(library_key, subtitle_rel, id);
CREATE INDEX IF NOT EXISTS sync_analyses_item ON sync_analyses(library_key, item_key, id);
CREATE INDEX IF NOT EXISTS sync_analyses_job ON sync_analyses(job_id, job_item_id);

CREATE TABLE IF NOT EXISTS speech_verifications (
    id INTEGER PRIMARY KEY,
    verification_id TEXT NOT NULL UNIQUE,
    analysis_id TEXT NOT NULL,
    job_id INTEGER,
    library_key TEXT NOT NULL,
    item_key TEXT NOT NULL,
    subtitle_rel TEXT NOT NULL,
    candidate_key TEXT NOT NULL,
    scenario TEXT NOT NULL,
    status TEXT NOT NULL,
    result TEXT,
    inputs_json TEXT NOT NULL DEFAULT '{}',
    summary_json TEXT NOT NULL DEFAULT '{}',
    evidence_json TEXT,
    algorithm_version INTEGER NOT NULL,
    model TEXT,
    runtime TEXT,
    message TEXT,
    created_at REAL NOT NULL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS speech_verifications_analysis ON speech_verifications(analysis_id, id);
CREATE INDEX IF NOT EXISTS speech_verifications_candidate
    ON speech_verifications(candidate_key, status, result);

-- v1.5 subtitle content language verification (engine.language). One current
-- result per external subtitle, trusted only while size, mtime and the
-- detector/policy version still match. No subtitle text is stored.
CREATE TABLE IF NOT EXISTS subtitle_verifications (
    id INTEGER PRIMARY KEY,
    library_key TEXT NOT NULL,
    item_key TEXT NOT NULL,
    subtitle_rel TEXT NOT NULL,
    declared TEXT,
    detected TEXT,
    status TEXT NOT NULL,
    confidence REAL,
    reason TEXT,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    detector_version TEXT NOT NULL,
    verified_at REAL NOT NULL,
    UNIQUE(library_key, subtitle_rel)
);
"""


class Database:
    """Small helper around sqlite3 with explicit, short-lived transactions."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            self._migrate(conn)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA synchronous=NORMAL")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """``BEGIN IMMEDIATE`` transaction: takes the write lock up front."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    def _migrate(self, conn: sqlite3.Connection) -> None:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
            row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
            current = row["v"] or 0
            if current > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Database schema {current} is newer than this application ({SCHEMA_VERSION})"
                )
            for version in range(current + 1, SCHEMA_VERSION + 1):
                for statement in _split_sql(_MIGRATIONS[version]):
                    conn.execute(statement)
                conn.execute("INSERT INTO schema_version(version) VALUES (?)", (version,))
            self._add_columns(conn)
            for statement in _ADDITIVE_INDEXES:
                conn.execute(statement)
            for statement in _split_sql(_ADDITIVE_TABLES):
                conn.execute(statement)
            # Columns added later to the additive tables themselves (v1.3).
            self._add_columns(conn)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _add_columns(conn: sqlite3.Connection) -> None:
        """Add missing ``_ADDITIVE_COLUMNS`` to the tables that exist (idempotent)."""
        for table, column, declaration in _ADDITIVE_COLUMNS:
            existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            if existing and column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    # -- settings ----------------------------------------------------------
    def get_setting(self, key: str, default: Any = None) -> Any:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set_settings(self, values: dict[str, Any]) -> None:
        with self.transaction() as conn:
            for key, value in values.items():
                conn.execute(
                    "INSERT INTO settings(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, json.dumps(value)),
                )

    def all_settings(self) -> dict[str, Any]:
        with self.connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        return {row["key"]: json.loads(row["value"]) for row in rows}

    def backup_to(self, destination: Path) -> None:
        """Consistent online backup using the SQLite backup API."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as source:
            target = sqlite3.connect(destination)
            try:
                source.backup(target)
            finally:
                target.close()


def _split_sql(script: str) -> list[str]:
    return [part.strip() for part in script.split(";") if part.strip()]


def now() -> float:
    return time.time()


def row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None
