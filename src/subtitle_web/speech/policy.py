"""What Advanced Speech Verification may change about a candidate (v1.4.1).

Only one thing: a **potential textual timing mismatch** blocks replacement.
A supportive result never unblocks, promotes or makes batch-eligible
anything the global and localized assessments did not already allow;
insufficient, unsupported, failed or cancelled verifications change nothing.

A mismatch belongs to the synchronized version it was found on, not just
to the analysis row: the *candidate key* is the library subtitle (library and
relative path), its analyzed content (SHA-256), the synchronized content
(SHA-256) and the video file's identity (path, size, modification time). Any
analysis whose candidate has the same key is blocked too, so analyzing the
same subtitle again against the same video, with or without another audio
stream, cannot reopen it. A *genuinely fresh analysis* is one whose key
differs: the subtitle file changed, the video file changed, or the analysis
proposes another correction. Mismatch records are kept (without dialogue)
after their analysis expires or is discarded.

Older application versions cannot read these records, so a blocked analysis
is also given the ``sync_analyses`` status ``blocked``: every release since
v1.3.0 offers replacement only for ``finished`` analyses.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

BLOCKED = "blocked"  # sync_analyses.status of a candidate blocked by speech evidence

STATUSES = {
    "supported": "Supported by sampled dialogue",
    "mismatch": "Potential textual timing mismatch",
    "insufficient": "Insufficient evidence",
    "unsupported": "Unsupported",
    "not_evaluated": "Not evaluated",
    "failed": "Verification failed",
    "cancelled": "Verification cancelled",
    "queued": "Verification queued",
    "running": "Verification running",
}


def candidate_key(row: dict[str, Any]) -> str | None:
    """Identity of the synchronized version an audio analysis proposes (see module doc)."""
    if (
        row.get("method") != "audio"
        or not row.get("candidate_sha256")
        or not row.get("target_sha256")
    ):
        return None
    try:
        video = (json.loads(row.get("reference_json") or "{}").get("video")) or {}
    except ValueError:
        return None
    if not video.get("rel") or video.get("size") is None or video.get("mtime_ns") is None:
        return None
    material = json.dumps(
        [
            row["library_key"],
            row["subtitle_rel"],
            row["target_sha256"],
            row["candidate_sha256"],
            video["rel"],
            int(video["size"]),
            int(video["mtime_ns"]),
        ],
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode()).hexdigest()


def mismatch_record(conn: Any, key: str | None) -> dict[str, Any] | None:
    """The first completed mismatch found for this candidate key, if any."""
    if not key:
        return None
    row = conn.execute(
        "SELECT verification_id, analysis_id, finished_at, summary_json FROM speech_verifications "
        "WHERE candidate_key = ? AND status = 'completed' AND result = 'mismatch' "
        "ORDER BY id LIMIT 1",
        (key,),
    ).fetchone()
    return dict(row) if row else None


def blocked_reason(record: dict[str, Any] | None = None) -> str:
    detail = ""
    if record:
        try:
            summary = json.loads(record.get("summary_json") or "{}")
            detail = summary.get("summary") or ""
        except ValueError:
            detail = ""
    return (
        "Potential textual timing mismatch (Advanced Speech Verification): recognized dialogue "
        "does not follow this synchronized version in at least one sampled part."
        + (f" {detail}" if detail else "")
        + " Replacement is not offered for this version; analyze again after the subtitle or "
        "video changes, or adjust it manually"
    )
