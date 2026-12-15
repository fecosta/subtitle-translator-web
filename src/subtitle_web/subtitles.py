"""Subtitle timing adjustment, verified backups and restoration.

Replacing an existing subtitle is the one, narrowly scoped exception to the
application's no-overwrite rule. It is only reachable through a confirmed
``timing_adjust`` or ``subtitle_restore`` plan and always follows the same
transaction:

1. the subtitle is re-read through a directory handle opened without
   following symlinks, and its SHA-256 must still be the one that was shown;
2. the version being replaced is copied to application storage (outside every
   media root), fsynced, read back and verified *before* anything on the NAS
   changes;
3. the new content is written to a journaled temporary file in the same
   directory, fsynced and read back;
4. storage identity and the directory are verified again and the current file
   is re-checked (inode, size, mtime and hash) immediately before
   ``rename(2)`` replaces it; the result is read back and verified.

If any step before the rename fails, the active subtitle is untouched. If the
process stops after the rename, resuming the job reconciles by content hash.
Every replaced version stays recoverable from its backup.

Deleting an external subtitle (``subtitle_delete``) reuses the same pieces: the
exact approved file (inode, size, mtime, SHA-256) is re-read through the
no-follow directory handle, copied to a verified backup, re-checked, and only
then removed with ``unlink`` relative to that handle. Nothing is removed without
a verified backup; a deleted subtitle is restored from History (no-clobber).
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import sqlite3
import stat
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

from .config import AppConfig
from .db import Database
from .engine.coverage import Effective
from .engine.decisions import item_coverage
from .engine.library import probe_item_videos, read_directory
from .engine.timing import MAX_SUBTITLE_BYTES, TimingError, format_ms, shift_srt, validate_offset
from .paths import PathRejected, assert_regular_file, relative_to_root, safe_join
from .sanitize import safe_message
from .storage import (
    StorageMonitor,
    TempJournal,
    publish_bytes,
    publish_no_clobber,
    read_back,
    temp_name_for,
)

ACTIVE_OP_STATUSES = ("pending", "backing_up", "publishing")


class SubtitleChanged(Exception):
    """The subtitle on disk is not the version that was previewed."""


class ReplaceFailed(Exception):
    """Publishing the new version failed; see the message for the state."""


class BackupError(Exception):
    """A backup could not be created or verified."""


class ConflictingOperation(Exception):
    """Another timing/restore/delete operation is active for the same subtitle."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def identity(st: os.stat_result) -> tuple[int, int, int]:
    """(inode, size, mtime_ns): what must not change between approval and action.

    ``st_dev`` is only recorded as plan evidence: it can change when the NAS is remounted.
    """
    return st.st_ino, st.st_size, st.st_mtime_ns


DELETE_REASON = "before deletion"
ONLY_PTBR_WARNING = (
    "This is the only available Brazilian Portuguese subtitle. Deleting it will change the "
    "episode's subtitle coverage."
)
_ACTIVE_JOBS = "('pending','running','paused','interrupted')"
_OPEN_ITEMS = "('pending','running','interrupted')"


def busy_jobs(conn: sqlite3.Connection, path: str) -> list[tuple[int, str]]:
    """Unfinished jobs that still read or write ``path`` (source or destination)."""
    rows = conn.execute(
        "SELECT DISTINCT j.id, j.type FROM job_items i JOIN jobs j ON j.id = i.job_id "
        f"WHERE j.status IN {_ACTIVE_JOBS} AND i.status IN {_OPEN_ITEMS} "
        "AND (i.source_path = ? OR i.output_path = ?) ORDER BY j.id",
        (path, path),
    ).fetchall()
    return [(row["id"], row["type"]) for row in rows]


# ---------------------------------------------------------------------------
# Reading a library subtitle
# ---------------------------------------------------------------------------


def read_library_file(path: Path, *, limit: int = MAX_SUBTITLE_BYTES) -> bytes:
    """Read a regular file without following a symlink, bounded in size."""
    st = assert_regular_file(path)
    if st.st_size > limit:
        raise TimingError("Subtitle file is too large to adjust")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise TimingError("Subtitle file is too large to adjust")
    return data


def _read_at(name: str, dir_fd: int) -> tuple[bytes, os.stat_result]:
    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if not stat.S_ISREG(st.st_mode):
        raise PathRejected("Subtitle is not a regular file")
    if st.st_size > MAX_SUBTITLE_BYTES:
        raise SubtitleChanged("Subtitle grew beyond the supported size")
    return read_back(name, dir_fd), st


# ---------------------------------------------------------------------------
# Backups (application storage, never inside a media root)
# ---------------------------------------------------------------------------


class BackupStore:
    def __init__(self, db: Database, config: AppConfig, journal: TempJournal) -> None:
        self.db = db
        self.config = config
        self.journal = journal

    @property
    def directory(self) -> Path:
        return self.config.backups_dir

    def create(
        self,
        data: bytes,
        *,
        library_key: str,
        item_key: str,
        subtitle_rel: str,
        reason: str,
        operation_id: int | None,
    ) -> dict[str, Any]:
        """Write, fsync, read back and verify a backup; then record it."""
        self.directory.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(self.directory, 0o700)
        backup_id = uuid.uuid4().hex
        stored = self.directory / f"{backup_id}.srt"
        digest = sha256(data)
        try:
            publish_bytes(data, stored, journal=self.journal, job_id=None)
            dir_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                os.fsync(dir_fd)
                if sha256(read_back(stored.name, dir_fd)) != digest:
                    raise BackupError("Backup verification failed (content differs)")
            finally:
                os.close(dir_fd)
        except BackupError:
            with contextlib.suppress(OSError):
                stored.unlink()
            raise
        except OSError as exc:
            with contextlib.suppress(OSError):
                stored.unlink()
            raise BackupError(f"Backup could not be written: {exc.strerror or exc}") from exc
        now = time.time()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO subtitle_backups(backup_id, library_key, item_key, subtitle_rel, "
                "filename, stored_name, sha256, size, reason, operation_id, verified_at, "
                "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    backup_id,
                    library_key,
                    item_key,
                    subtitle_rel,
                    PurePosixPath(subtitle_rel).name,
                    stored.name,
                    digest,
                    len(data),
                    reason,
                    operation_id,
                    now,
                    now,
                ),
            )
        return self.get(backup_id)  # type: ignore[return-value]

    def get(self, backup_id: str) -> dict[str, Any] | None:
        if not isinstance(backup_id, str) or len(backup_id) != 32 or not backup_id.isalnum():
            return None
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM subtitle_backups WHERE backup_id = ?", (backup_id,)
            ).fetchone()
        return dict(row) if row else None

    def read(self, backup: dict[str, Any]) -> bytes:
        """The verified content of a recorded backup (never a browser-supplied path)."""
        name = backup["stored_name"]
        if name != f"{backup['backup_id']}.srt":
            raise BackupError("Backup record is inconsistent")
        dir_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            data = read_back(name, dir_fd)
        except FileNotFoundError:
            raise BackupError("Backup file is missing from application storage") from None
        except OSError as exc:
            raise BackupError(f"Backup cannot be read: {exc.strerror or exc}") from exc
        finally:
            os.close(dir_fd)
        if sha256(data) != backup["sha256"]:
            raise BackupError("Backup file does not match its recorded checksum")
        return data

    def for_subtitle(self, library_key: str, subtitle_rel: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM subtitle_backups WHERE library_key = ? AND subtitle_rel = ? "
                "ORDER BY id DESC",
                (library_key, subtitle_rel),
            ).fetchall()
        return [dict(row) for row in rows]

    def for_item(self, library_key: str, item_key: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM subtitle_backups WHERE library_key = ? AND item_key = ? "
                "ORDER BY id DESC",
                (library_key, item_key),
            ).fetchall()
        return [dict(row) for row in rows]

    def usage(self) -> dict[str, int]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS bytes FROM subtitle_backups"
            ).fetchone()
        return {"count": row["n"], "bytes": row["bytes"]}


def verified_backup(
    backups: BackupStore, backup_id: str | None, expected_sha256: str
) -> dict[str, Any] | None:
    """The recorded backup if its stored bytes still hash to ``expected_sha256``."""
    backup = backups.get(backup_id or "")
    if backup is None or backup["sha256"] != expected_sha256:
        return None
    try:
        backups.read(backup)
    except BackupError:
        return None
    return backup


# ---------------------------------------------------------------------------
# Operation records
# ---------------------------------------------------------------------------


class SubtitleOps:
    def __init__(self, db: Database) -> None:
        self.db = db

    def start(self, **fields: Any) -> int:
        now = time.time()
        fields.setdefault("status", "pending")
        fields.update(created_at=now, updated_at=now)
        columns = ", ".join(fields)
        try:
            with self.db.transaction() as conn:
                return conn.execute(
                    f"INSERT INTO subtitle_operations({columns}) VALUES "
                    f"({','.join('?' * len(fields))})",
                    list(fields.values()),
                ).lastrowid
        except sqlite3.IntegrityError:
            raise ConflictingOperation(
                "Another timing, restore, Auto Sync or delete operation is in progress "
                "for this subtitle"
            ) from None

    def update(self, op_id: int, **fields: Any) -> None:
        fields["updated_at"] = time.time()
        if fields.get("status") in ("completed", "failed", "cancelled", "recovery_needed"):
            fields.setdefault("finished_at", fields["updated_at"])
        if fields.get("message"):
            fields["message"] = safe_message(fields["message"], 1000)
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE subtitle_operations SET {assignments} WHERE id = ?",
                [*fields.values(), op_id],
            )

    def get(self, op_id: int) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM subtitle_operations WHERE id = ?", (op_id,)
            ).fetchone()
        return dict(row) if row else None

    def for_job(self, job_id: int) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM subtitle_operations WHERE job_id = ? ORDER BY id DESC LIMIT 1",
                (job_id,),
            ).fetchone()
        return dict(row) if row else None

    def for_job_item(self, job_id: int, job_item_id: int) -> dict[str, Any] | None:
        """The latest operation of one item of a multi-item job (Auto Sync apply)."""
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM subtitle_operations WHERE job_id = ? AND job_item_id = ? "
                "ORDER BY id DESC LIMIT 1",
                (job_id, job_item_id),
            ).fetchone()
        return dict(row) if row else None

    def active_for(self, library_key: str, subtitle_rel: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT o.*, j.status AS job_status FROM subtitle_operations o "
                "LEFT JOIN jobs j ON j.id = o.job_id WHERE o.library_key = ? AND "
                f"o.subtitle_rel = ? AND o.status IN ({','.join('?' * len(ACTIVE_OP_STATUSES))})",
                (library_key, subtitle_rel, *ACTIVE_OP_STATUSES),
            ).fetchone()
        return dict(row) if row else None

    def history(self, library_key: str, item_key: str, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM subtitle_operations WHERE library_key = ? AND item_key = ? "
                "ORDER BY id DESC LIMIT ?",
                (library_key, item_key, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def recent(self, limit: int = 8) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT id, kind, status, filename, offset_ms, job_id, created_at, finished_at "
                "FROM subtitle_operations ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# Replacement (the narrowly scoped overwrite)
# ---------------------------------------------------------------------------


def replace_subtitle(
    *,
    storage: StorageMonitor,
    journal: TempJournal,
    path: Path,
    data: bytes,
    expected_sha256: str | None,
    job_id: int | None,
) -> str:
    """Replace ``path`` with ``data`` iff it still holds ``expected_sha256``.

    ``expected_sha256=None`` means the subtitle must not exist (restoring a
    deleted file): it is then created with the no-clobber publisher.
    Raises ``SubtitleChanged`` (nothing written), ``ReplaceFailed`` or
    ``PathRejected``/``StorageUnavailable`` (both before any change).
    """
    dir_fd = storage.open_destination_dir(path)
    name = path.name
    try:
        if expected_sha256 is None:
            if _exists_at(name, dir_fd):
                raise SubtitleChanged("A subtitle with this name now exists")
            tmp = temp_name_for(path)
            journal.add(tmp, job_id)
            try:
                _write_verified(tmp.name, dir_fd, data)
                storage.verify_destination_dir(path, dir_fd)
                method = publish_no_clobber(tmp, path, dir_fd=dir_fd)
            except FileExistsError:
                raise SubtitleChanged("A subtitle with this name now exists") from None
            finally:
                with contextlib.suppress(OSError):
                    os.unlink(tmp.name, dir_fd=dir_fd)
                journal.remove(tmp)
        else:
            try:
                current, before = _read_at(name, dir_fd)
            except FileNotFoundError:
                raise SubtitleChanged("The subtitle no longer exists") from None
            if sha256(current) != expected_sha256:
                raise SubtitleChanged("The subtitle changed since the preview")
            tmp = temp_name_for(path)
            journal.add(tmp, job_id)
            try:
                _write_verified(tmp.name, dir_fd, data)
                storage.verify_destination_dir(path, dir_fd)
                # Last check immediately before the rename: same file, same content.
                try:
                    again, now = _read_at(name, dir_fd)
                except FileNotFoundError:
                    raise SubtitleChanged("The subtitle disappeared before replacement") from None
                if (now.st_ino, now.st_size, now.st_mtime_ns) != (
                    before.st_ino,
                    before.st_size,
                    before.st_mtime_ns,
                ) or sha256(again) != expected_sha256:
                    raise SubtitleChanged("The subtitle was modified during the operation")
                try:
                    os.replace(tmp.name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                except OSError as exc:
                    raise ReplaceFailed(
                        "The NAS refused to replace the subtitle "
                        f"({errno.errorcode.get(exc.errno or 0, 'error')}: {exc.strerror}); "
                        "the original is unchanged"
                    ) from exc
                method = "rename-replace"
            finally:
                with contextlib.suppress(OSError):
                    os.unlink(tmp.name, dir_fd=dir_fd)
                journal.remove(tmp)
        try:
            landed = read_back(name, dir_fd)
        except OSError as exc:
            raise ReplaceFailed(
                f"The new version could not be read back ({exc.strerror or exc})"
            ) from exc
        if landed != data:
            raise ReplaceFailed("The new version could not be read back intact")
        with contextlib.suppress(OSError):
            os.fsync(dir_fd)
        return method
    finally:
        os.close(dir_fd)


def _exists_at(name: str, dir_fd: int) -> bool:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _write_verified(name: str, dir_fd: int, data: bytes) -> None:
    fd = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o664,
        dir_fd=dir_fd,
    )
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    if read_back(name, dir_fd) != data:
        raise ReplaceFailed("Temporary file verification failed; the original is unchanged")


def current_state(path: Path) -> tuple[str | None, int | None]:
    """(sha256, size) of the subtitle now, or (None, None) when it does not exist."""
    try:
        data = read_library_file(path)
    except FileNotFoundError:
        return None, None
    return sha256(data), len(data)


# ---------------------------------------------------------------------------
# Plans (read-only previews)
# ---------------------------------------------------------------------------


class SubtitlePlanner:
    """Builds ``timing_adjust``, ``subtitle_restore`` and ``subtitle_delete`` plans."""

    def __init__(self, planner: Any, backups: BackupStore, ops: SubtitleOps) -> None:
        self.planner = planner
        self.config = planner.config
        self.inventory = planner.inventory
        self.storage = planner.storage
        self.backups = backups
        self.ops = ops

    # --------------------------------------------------------------- lookup
    def locate(
        self, item_id: Any, filename: Any, *, allow_backed_up: bool = False
    ) -> tuple[dict[str, Any], Path, str]:
        """The item, the subtitle path and its root-relative path (validated)."""
        from .planning import PlanError

        try:
            item_id = int(item_id)
        except (TypeError, ValueError) as exc:
            raise PlanError("item_id is required") from exc
        item = self.inventory.get_item(item_id)
        if item is None:
            raise PlanError("Media item not found; rescan the library")
        filename = str(filename or "")
        if not filename or "/" in filename or filename in (".", ".."):
            raise PlanError("Invalid subtitle file name")
        rel = f"{item['rel_dir']}/{filename}" if item["rel_dir"] else filename
        associated = filename in {s["filename"] for s in item["external"]}
        if not associated:
            known = allow_backed_up and any(
                b["subtitle_rel"] == rel
                for b in self.backups.for_item(item["library"], item["item_key"])
            )
            if not known:
                raise PlanError("Subtitle is not associated with this media item")
        if not filename.lower().endswith(".srt"):
            raise PlanError("Only external SRT subtitles are supported")
        root = self.config.root(item["library"])
        try:
            path = safe_join(root.path, rel, must_exist=False)
        except PathRejected as exc:
            raise PlanError(f"Subtitle path rejected: {exc}") from exc
        return item, path, relative_to_root(path, root.path)

    def _require_storage(self) -> None:
        from .planning import PlanError

        status = self.storage.check(force=True)
        if not status.ok:
            raise PlanError(f"Media storage is unavailable: {status.message}")

    def _read(self, path: Path) -> bytes:
        from .planning import PlanError

        try:
            return read_library_file(path)
        except FileNotFoundError:
            raise PlanError("The subtitle file no longer exists; rescan the library") from None
        except TimingError as exc:
            raise PlanError(str(exc)) from exc
        except (OSError, PathRejected) as exc:
            raise PlanError(f"Subtitle is not accessible: {safe_message(str(exc), 300)}") from exc

    # -------------------------------------------------------------- preview
    def preview(self, item_id: Any, filename: Any, offset_ms: Any) -> dict[str, Any]:
        """Read-only preview (nothing is stored or written)."""
        from .planning import PlanError

        self._require_storage()
        item, path, rel = self.locate(item_id, filename)
        data = self._read(path)
        try:
            result = shift_srt(data, validate_offset(offset_ms))
        except TimingError as exc:
            raise PlanError(str(exc)) from exc
        return {
            "item_id": item["id"],
            "filename": path.name,
            "subtitle_rel": rel,
            "language": _subtitle_language(item, path.name),
            **result.to_dict(),
            "offset_text": offset_text(result.offset_ms),
            "active_operation": self._active_view(item["library"], rel),
        }

    def adjusted_bytes(self, item_id: Any, filename: Any, offset_ms: Any) -> tuple[str, bytes]:
        """The adjusted subtitle for a browser download (the original is not modified)."""
        from .planning import PlanError

        self._require_storage()
        _item, path, _rel = self.locate(item_id, filename)
        data = self._read(path)
        try:
            result = shift_srt(data, validate_offset(offset_ms))
        except TimingError as exc:
            raise PlanError(str(exc)) from exc
        if not result.ok:
            raise PlanError(result.blocked or "The subtitle cannot be adjusted safely")
        return path.name, result.data  # type: ignore[return-value]

    def _active_view(self, library_key: str, rel: str) -> dict[str, Any] | None:
        active = self.ops.active_for(library_key, rel)
        if active is None:
            return None
        return {
            "id": active["id"],
            "kind": active["kind"],
            "status": active["status"],
            "job_id": active["job_id"],
            "job_status": active.get("job_status"),
        }

    # ---------------------------------------------------------------- plans
    def timing_plan(self, item_id: Any, filename: Any, offset_ms: Any) -> dict[str, Any]:
        from .planning import PlanError

        self._require_storage()
        item, path, rel = self.locate(item_id, filename)
        data = self._read(path)
        try:
            result = shift_srt(data, validate_offset(offset_ms))
        except TimingError as exc:
            raise PlanError(str(exc)) from exc
        blockers: list[str] = []
        if result.offset_ms == 0:
            blockers.append("The offset is zero: there is nothing to change.")
        elif not result.ok:
            blockers.append(result.blocked or "The subtitle cannot be adjusted safely.")
        active = self._active_view(item["library"], rel)
        if active is not None:
            blockers.append(
                f"Another operation on this subtitle is still {active['status']} "
                f"(job #{active['job_id']}); finish or cancel it first."
            )
        warnings: list[str] = []
        if result.clamped:
            warnings.append(
                f"{result.clamped} entr{'y starts' if result.clamped == 1 else 'ies start'} "
                "before 00:00:00,000 after the adjustment and will start at 00:00:00,000 "
                "(its end time is kept)."
            )
        label = f"{item['rel_path']} · {path.name}"
        entry = {
            "seq": 0,
            "label": label,
            "status": "READY" if not blockers else "SKIP",
            "reason": "Ready to adjust" if not blockers else blockers[0],
            "library": item["library"],
            "item_id": item["id"],
            "item_key": item["item_key"],
            "source_kind": "library",
            "source_path": str(path),
            "source_sha256": result.original_sha256,
            "output_path": str(path),
            "output_name": path.name,
            "output_mode": "replace",
        }
        body = {
            "kind": "timing_adjust",
            "library": item["library"],
            "subtitle": {
                "filename": path.name,
                "rel": rel,
                "language": _subtitle_language(item, path.name),
            },
            "offset_ms": result.offset_ms,
            "offset_text": offset_text(result.offset_ms),
            "direction": result.to_dict()["direction"],
            "timing": {k: v for k, v in result.to_dict().items() if k not in ("data",)},
            "entries": [entry],
            "totals": {
                "entries": result.entries,
                "clamped": result.clamped,
                "before_zero": result.before_zero,
            },
            "job_params": {
                "library": item["library"],
                "item_key": item["item_key"],
                "subtitle_rel": rel,
                "offset_ms": result.offset_ms,
                "original_sha256": result.original_sha256,
                "result_sha256": result.result_sha256,
            },
            "backup": {
                "location": "application storage (outside the media library)",
                "size": len(data),
            },
            "blockers": blockers,
            "warnings": warnings,
            "notes": [
                "The current file is backed up and verified before it is replaced. "
                "No OpenAI requests are made."
            ],
            "executable": not blockers,
        }
        return self.planner.store_plan("timing_adjust", body)

    def restore_plan(self, item_id: Any, filename: Any, backup_id: Any) -> dict[str, Any]:
        from .planning import PlanError

        self._require_storage()
        item, path, rel = self.locate(item_id, filename, allow_backed_up=True)
        backup = self.backups.get(str(backup_id or ""))
        if (
            backup is None
            or backup["library_key"] != item["library"]
            or backup["subtitle_rel"] != rel
        ):
            raise PlanError("Backup not found for this subtitle")
        try:
            content = self.backups.read(backup)
        except BackupError as exc:
            raise PlanError(str(exc)) from exc
        try:
            current = read_library_file(path)
        except FileNotFoundError:
            current = None
        except (OSError, PathRejected, TimingError) as exc:
            raise PlanError(f"Subtitle is not accessible: {safe_message(str(exc), 300)}") from exc
        current_sha = sha256(current) if current is not None else None
        blockers: list[str] = []
        if current_sha == backup["sha256"]:
            blockers.append("The subtitle already has exactly this content.")
        source_op = self.ops.get(backup["operation_id"]) if backup["operation_id"] else None
        if (
            source_op is not None
            and source_op["kind"] == "subtitle_delete"
            and current is not None
            and current_sha != backup["sha256"]
        ):
            # ponytail: reject instead of an extra override confirmation; delete that file first.
            blockers.append(
                "A different subtitle with this name now exists. Restoring a deleted subtitle "
                "never overwrites it; delete that file first."
            )
        active = self._active_view(item["library"], rel)
        if active is not None:
            blockers.append(
                f"Another operation on this subtitle is still {active['status']} "
                f"(job #{active['job_id']}); finish or cancel it first."
            )
        warnings: list[str] = []
        if current is None:
            warnings.append("The subtitle file no longer exists; it will be recreated.")
        entry = {
            "seq": 0,
            "label": f"{item['rel_path']} · {path.name}",
            "status": "READY" if not blockers else "SKIP",
            "reason": "Ready to restore" if not blockers else blockers[0],
            "library": item["library"],
            "item_id": item["id"],
            "item_key": item["item_key"],
            "source_kind": "library",
            "source_path": str(path),
            "source_sha256": current_sha,
            "output_path": str(path),
            "output_name": path.name,
            "output_mode": "replace",
        }
        body = {
            "kind": "subtitle_restore",
            "library": item["library"],
            "subtitle": {"filename": path.name, "rel": rel},
            "backup": {
                "backup_id": backup["backup_id"],
                "created_at": backup["created_at"],
                "reason": backup["reason"],
                "size": backup["size"],
                "sha256": backup["sha256"],
            },
            "current": {
                "exists": current is not None,
                "size": len(current) if current is not None else None,
                "sha256": current_sha,
            },
            "entries": [entry],
            "totals": {},
            "job_params": {
                "library": item["library"],
                "item_key": item["item_key"],
                "subtitle_rel": rel,
                "backup_id": backup["backup_id"],
                "expected_sha256": current_sha,
                "result_sha256": backup["sha256"],
            },
            "blockers": blockers,
            "warnings": warnings,
            "notes": [
                "The current version is backed up and verified before it is replaced, so "
                "the restoration itself can be undone."
            ],
            "executable": not blockers,
        }
        _ = content  # verified above; the job reads and verifies it again
        return self.planner.store_plan("subtitle_restore", body)

    def _snapshot(self, path: Path) -> tuple[bytes, os.stat_result]:
        """Content and identity of the subtitle, read without following symlinks."""
        from .planning import PlanError

        try:
            before = assert_regular_file(path)
            data = read_library_file(path)
            after = assert_regular_file(path)
        except FileNotFoundError:
            raise PlanError("The subtitle file no longer exists; rescan the library") from None
        except TimingError as exc:
            raise PlanError(str(exc)) from exc
        except (OSError, PathRejected) as exc:
            raise PlanError(f"Subtitle is not accessible: {safe_message(str(exc), 300)}") from exc
        if identity(before) != identity(after) or len(data) != after.st_size:
            raise PlanError("The subtitle changed while it was being read; try again")
        return data, after

    def _coverage(self, item: dict[str, Any], path: Path, *, without: bool) -> dict[str, Any]:
        """Coverage from a fresh directory read (cached probes), optionally minus ``path``."""
        from .planning import PlanError

        try:
            with os.scandir(path.parent) as entries:
                names = [
                    e.name
                    for e in entries
                    if (e.is_symlink() or e.is_file(follow_symlinks=False))
                    and not (without and e.name == path.name)
                ]
            state = read_directory(path.parent, names)
        except OSError as exc:
            raise PlanError(
                f"Coverage could not be evaluated: {safe_message(str(exc), 200)}"
            ) from exc
        stem = item["item_key"].rpartition("/")[2]
        if stem not in state.videos:
            raise PlanError("The media item is no longer present; rescan the library")
        probes = probe_item_videos(
            state.videos[stem], self.inventory.probe_cache, allow_probe=False
        )
        return item_coverage(state, stem, probes, self.inventory.verifications)

    def delete_plan(self, item_id: Any, filename: Any) -> dict[str, Any]:
        """Read-only plan to delete ONE external SRT (backup first; never a video)."""
        self._require_storage()
        item, path, rel = self.locate(item_id, filename)
        data, st = self._snapshot(path)
        digest = sha256(data)
        blockers: list[str] = []
        active = self._active_view(item["library"], rel)
        if active is not None:
            blockers.append(
                f"Another operation on this subtitle is still {active['status']} "
                f"(job #{active['job_id']}); finish or cancel it first."
            )
        with self.ops.db.connect() as conn:
            for job_id, kind in busy_jobs(conn, str(path)):
                blockers.append(
                    f"Job #{job_id} ({kind}) still uses this subtitle; finish or cancel it first."
                )
        declared = next(
            (s.get("language_tag") for s in item["external"] if s["filename"] == path.name), None
        )
        stored = self.inventory.verifications.lookup_path(path, declared)
        verification = (
            {
                k: stored.get(k)
                for k in (
                    "status",
                    "reason",
                    "declared",
                    "detected",
                    "detected_name",
                    "verified_at",
                )
            }
            if stored and not stored.get("stale")
            else None
        )
        before = self._coverage(item, path, without=False)
        after = self._coverage(item, path, without=True)
        only_ptbr = before["status"] == Effective.PT_BR and after["status"] != Effective.PT_BR
        warnings = [ONLY_PTBR_WARNING] if only_ptbr else []
        entry = {
            "seq": 0,
            "label": f"{item['rel_path']} · {path.name}",
            "status": "READY" if not blockers else "SKIP",
            "reason": "Ready to delete" if not blockers else blockers[0],
            "library": item["library"],
            "item_id": item["id"],
            "item_key": item["item_key"],
            "source_kind": "library",
            "source_path": str(path),
            "source_sha256": digest,
            "output_path": str(path),
            "output_name": path.name,
            "output_mode": "delete",
        }
        body = {
            "kind": "subtitle_delete",
            "library": item["library"],
            "item": {
                "id": item["id"],
                "kind": item["kind"],
                "label": item["rel_path"],
                "video_files": item["video_files"],
            },
            "subtitle": {
                "filename": path.name,
                "rel": rel,
                "size": len(data),
                "sha256": digest,
                "language": _subtitle_language(item, path.name),
                "verification": verification,
            },
            "identity": {
                "device": st.st_dev,
                "inode": st.st_ino,
                "size": st.st_size,
                "mtime_ns": st.st_mtime_ns,
            },
            "coverage": {
                "before": {"status": before["status"], "reason": before["reason"]},
                "after": {"status": after["status"], "reason": after["reason"]},
                "only_ptbr": only_ptbr,
            },
            "backup": {
                "location": "application storage (outside the media library)",
                "size": len(data),
                "restore": "Restore from the item's History; the restored file is byte-identical.",
            },
            "entries": [entry],
            "totals": {},
            "job_params": {
                "library": item["library"],
                "item_key": item["item_key"],
                "subtitle_rel": rel,
                "expected_sha256": digest,
                "device": st.st_dev,
                "inode": st.st_ino,
                "size": st.st_size,
                "mtime_ns": st.st_mtime_ns,
            },
            "blockers": blockers,
            "warnings": warnings,
            "notes": [
                "The subtitle is backed up and verified before it is removed. "
                "No video files are modified; nothing else is deleted."
            ],
            "executable": not blockers,
        }
        return self.planner.store_plan("subtitle_delete", body)

    def delete_guard(self, plan: dict[str, Any]) -> Any:
        """Checked inside the transaction that turns a delete plan into a job."""

        def guard(conn: sqlite3.Connection) -> None:
            from .jobs.store import JobError

            entry = plan["body"]["entries"][0]
            params = plan["body"]["job_params"]
            if busy_jobs(conn, entry["source_path"]):
                raise JobError(
                    "Another job still uses this subtitle; finish or cancel it first",
                    status_code=409,
                )
            row = conn.execute(
                "SELECT 1 FROM subtitle_operations WHERE library_key = ? AND subtitle_rel = ? "
                f"AND status IN ({','.join('?' * len(ACTIVE_OP_STATUSES))})",
                (params["library"], params["subtitle_rel"], *ACTIVE_OP_STATUSES),
            ).fetchone()
            if row is not None:
                raise JobError("Another operation on this subtitle is in progress", status_code=409)

        return guard

    # -------------------------------------------------------------- history
    def history(self, item_id: Any) -> dict[str, Any]:
        from .planning import PlanError

        try:
            item = self.inventory.get_item(int(item_id))
        except (TypeError, ValueError):
            item = None
        if item is None:
            raise PlanError("Media item not found; rescan the library")
        backups = self.backups.for_item(item["library"], item["item_key"])
        ops = self.ops.history(item["library"], item["item_key"])
        verified_ids = {b["backup_id"] for b in backups if b["verified_at"]}
        return {
            "item_id": item["id"],
            "operations": [
                {
                    key: op[key]
                    for key in (
                        "id",
                        "kind",
                        "status",
                        "filename",
                        "offset_ms",
                        "backup_id",
                        "source_backup_id",
                        "job_id",
                        "message",
                        "created_at",
                        "finished_at",
                    )
                }
                | {
                    "offset_text": offset_text(op["offset_ms"]) if op["offset_ms"] else None,
                    "details": _details(op.get("details_json")),
                    "backup_available": op["backup_id"] in verified_ids,
                }
                for op in ops
            ],
            "backups": [
                {
                    key: b[key]
                    for key in ("backup_id", "filename", "size", "reason", "created_at", "sha256")
                }
                | {"verified": bool(b["verified_at"])}
                for b in backups
            ],
        }


def _details(raw: str | None) -> dict[str, Any] | None:
    """Auto Sync metadata of an operation (scale, method, reference label)."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    return {k: data.get(k) for k in ("scale", "method", "reference", "engine")}


def offset_text(offset_ms: int) -> str:
    if offset_ms == 0:
        return "no change"
    seconds = abs(offset_ms) / 1000
    verb = "delay" if offset_ms > 0 else "advance"
    return f"{verb} by {seconds:.3f} s ({'+' if offset_ms > 0 else '-'}{format_ms(abs(offset_ms))})"


def _subtitle_language(item: dict[str, Any], filename: str) -> dict[str, Any]:
    for sub in item.get("external") or []:
        if sub["filename"] == filename:
            return {
                "tag": sub.get("language_tag"),
                "attributes": sub.get("attributes") or [],
                "label": "PT-BR"
                if sub.get("is_brazilian_portuguese")
                else "Generic PT"
                if sub.get("is_generic_portuguese")
                else "English"
                if sub.get("is_english")
                else "Unlabeled"
                if sub.get("is_unlabeled")
                else "Other",
            }
    return {"tag": None, "attributes": [], "label": "Unknown"}
