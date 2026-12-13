"""Persisted subtitle language verification (cache + safe file reading).

Detection itself lives in ``engine.language``. This module binds a verdict to
the file it was computed from and decides when a stored verdict may be reused.

Identity of a result: library key + relative path + the SHA-256 of the *whole*
file + detector/policy version. Size and ``mtime_ns`` are only a cheap
pre-check so that listing and scanning never read a subtitle: they say "probably
unchanged", they do not prove it. A sampled hash would not prove identity
either, so the whole file is hashed whenever the verdict matters (verify job,
paid translation, publication).

* unchanged size/mtime and version → the stored result is shown;
* size/mtime or version differ → ``not_checked`` (stale), never the old verdict;
* a renamed file has a different key and inherits nothing;
* a deleted file simply stops contributing (its row is inert);
* a restored file reuses a row only when the full-content hash still matches.

Nothing here writes to the library, and no subtitle text is stored or logged.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import AppConfig
from .db import Database
from .engine.language import (
    DETECTOR_VERSION,
    INCONCLUSIVE,
    NOT_CHECKED,
    Verdict,
    content_sha256,
    detect_language,
    language_name,
)
from .engine.timing import TimingError
from .paths import PathRejected, assert_regular_file, is_within, relative_to_root
from .subtitles import read_library_file

__all__ = ["CheckedFile", "VerificationError", "VerificationStore"]


class VerificationError(Exception):
    """The file could not be verified (never a language mismatch)."""


@dataclass(slots=True)
class CheckedFile:
    verdict: Verdict
    sha256: str
    size: int
    cached: bool  # the stored verdict for identical bytes was reused


class VerificationStore:
    def __init__(self, db: Database, config: AppConfig) -> None:
        self.db = db
        self.config = config

    # ---------------------------------------------------------------- helpers
    def locate(self, path: Path) -> tuple[str, str] | None:
        """``(library_key, relative path)`` of a library file, or ``None`` (e.g. an upload)."""
        for root in self.config.roots:
            if is_within(path, root.path):
                try:
                    return root.key, relative_to_root(path, root.path)
                except PathRejected:
                    return None
        return None

    @staticmethod
    def _view(row: Any, *, current: bool = True) -> dict[str, Any]:
        if not current:
            return {
                "status": NOT_CHECKED,
                "stale": True,
                "reason": "The file changed since its language was last verified",
                "declared": row["declared"],
                "detected": None,
                "detected_name": None,
                "confidence": None,
                "verified_at": row["verified_at"],
            }
        evidence = json.loads(row["evidence_json"] or "{}")
        return {
            "status": row["status"],
            "stale": False,
            "reason": row["reason"],
            "declared": row["declared"],
            "detected": row["detected"],
            "detected_name": language_name(row["detected"]) if row["detected"] else None,
            "confidence": row["confidence"],
            "verified_at": row["verified_at"],
            "detector_version": row["detector_version"],
            "windows": evidence.get("windows"),
            "letters": evidence.get("letters"),
            "share": evidence.get("share"),
        }

    def _row(self, library_key: str, rel: str) -> Any:
        with self.db.connect() as conn:
            return conn.execute(
                "SELECT * FROM subtitle_verifications WHERE library_key = ? AND subtitle_rel = ?",
                (library_key, rel),
            ).fetchone()

    # ----------------------------------------------------------------- lookup
    def lookup_path(self, path: Path, declared: str | None) -> dict[str, Any] | None:
        """The stored result if it is still current, a stale marker, or ``None``.

        Reads no subtitle content: only ``lstat`` (size and mtime) and one
        indexed row.
        """
        located = self.locate(path)
        if located is None:
            return None
        row = self._row(*located)
        if row is None:
            return None
        try:
            st = os.lstat(path)
        except OSError:
            return None
        current = (
            row["size"] == st.st_size
            and row["mtime_ns"] == st.st_mtime_ns
            and row["detector_version"] == DETECTOR_VERSION
            and (row["declared"] or None) == (declared or None)
        )
        return self._view(row, current=current)

    # ------------------------------------------------------------- operations
    def check_file(
        self, path: Path, declared: str | None, *, item_key: str | None = None
    ) -> CheckedFile:
        """Verify the *current bytes* of a library or upload file; persist for library files.

        Always reads and hashes the whole file. A stored verdict is reused only
        for identical content (hash), the same declared language and version.
        """
        try:
            before = assert_regular_file(path)
            data = read_library_file(path)
            after = os.lstat(path)
        except (OSError, PathRejected, TimingError) as exc:
            raise VerificationError(f"The subtitle could not be read: {exc}") from None
        if (before.st_size, before.st_mtime_ns, before.st_ino) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ino,
        ):
            raise VerificationError("The subtitle changed while it was being read")
        digest = content_sha256(data)
        located = self.locate(path)
        row = self._row(*located) if located else None
        if (
            row is not None
            and row["sha256"] == digest
            and row["detector_version"] == DETECTOR_VERSION
            and (row["declared"] or None) == (declared or None)
        ):
            verdict = _verdict_from_row(row)
            cached = True
        else:
            verdict = detect_language(data, declared)
            cached = False
        if located is not None:
            self._store(located, item_key, verdict, digest, after, cached=cached)
        return CheckedFile(verdict, digest, len(data), cached)

    def record_published(
        self, path: Path, data: bytes, verdict: Verdict, *, item_key: str | None = None
    ) -> None:
        """Remember the verdict of bytes this application has just published."""
        located = self.locate(path)
        if located is None:
            return
        try:
            st = os.lstat(path)
        except OSError:
            return
        if st.st_size != len(data):
            return
        self._store(located, item_key, verdict, content_sha256(data), st, cached=False)

    def _store(
        self,
        located: tuple[str, str],
        item_key: str | None,
        verdict: Verdict,
        digest: str,
        st: os.stat_result,
        *,
        cached: bool,
    ) -> None:
        library_key, rel = located
        now = time.time()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO subtitle_verifications(library_key, item_key, subtitle_rel, declared, "
                "detected, status, confidence, reason, evidence_json, size, mtime_ns, sha256, "
                "detector_version, verified_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(library_key, subtitle_rel) DO UPDATE SET "
                "item_key = excluded.item_key, "
                "declared = excluded.declared, detected = excluded.detected, "
                "status = excluded.status, confidence = excluded.confidence, "
                "reason = excluded.reason, evidence_json = excluded.evidence_json, "
                "size = excluded.size, mtime_ns = excluded.mtime_ns, sha256 = excluded.sha256, "
                "detector_version = excluded.detector_version, "
                "verified_at = CASE WHEN ? THEN subtitle_verifications.verified_at "
                "ELSE excluded.verified_at END",
                (
                    library_key,
                    item_key or "",
                    rel,
                    verdict.declared,
                    verdict.detected,
                    verdict.status,
                    verdict.confidence,
                    verdict.reason,
                    json.dumps(verdict.evidence, ensure_ascii=False),
                    st.st_size,
                    st.st_mtime_ns,
                    digest,
                    verdict.detector_version,
                    now,
                    int(cached),
                ),
            )

    def forget(self, library_key: str, subtitle_rel: str) -> int:
        """Drop the stored result of one subtitle (for a deletion or replacement)."""
        with self.db.transaction() as conn:
            return conn.execute(
                "DELETE FROM subtitle_verifications WHERE library_key = ? AND subtitle_rel = ?",
                (library_key, subtitle_rel),
            ).rowcount


def _verdict_from_row(row: Any) -> Verdict:
    return Verdict(
        status=row["status"],
        declared=row["declared"],
        detected=row["detected"],
        confidence=row["confidence"],
        reason=row["reason"] or "",
        evidence=json.loads(row["evidence_json"] or "{}"),
        detector_version=row["detector_version"],
    )


def unverifiable(declared: str | None, reason: str) -> Verdict:
    """The verdict for a file that could not be read: inconclusive, never a mismatch."""
    return Verdict(INCONCLUSIVE, declared, None, None, reason, {"error": "unreadable"})
