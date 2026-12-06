"""Prepare the data for a rollback from v1.4.x to v1.3.x (``subtitle-web prepare-rollback``).

v1.3.x does not know the localized assessment (v1.4.0). It would treat an
audio candidate that v1.4.0 does not offer (potential mismatch) or keeps for an
individual review (ambiguous, insufficient) as an ordinary, batch-eligible
candidate, and it would confirm an apply plan without the review
acknowledgment that plan requires. Run this with the application **stopped**,
from the v1.4 image, before the older image starts:

* every finished audio candidate whose localized tier is not *ordinary* is
  discarded (its synchronized copy is removed, as the Discard action does);
* every Auto Sync apply plan that was not confirmed yet is expired.

Audio candidates recorded by v1.3.x (no localized result) are restricted in
v1.4 ("not evaluated"), so they are discarded too; so is a record that cannot
be read. Nothing else changes: operations, jobs, backups and their history
are kept and applied results stay applied. Running it twice changes nothing
more. It refuses while an Auto Sync apply job is unfinished or an Auto Sync
analysis is pending or running (which also means the application is still
working: stop it first).
"""

from __future__ import annotations

import contextlib
import json
import time
from pathlib import Path
from typing import Any

from .engine import localized as local_check

FINISHED, DISCARDED = "finished", "discarded"
UNFINISHED_JOBS = ("pending", "running", "paused", "interrupted")
ACTIVE_JOBS = ("pending", "running")


class RollbackRefused(RuntimeError):
    pass


def prepare_rollback(db: Any, sync_dir: Path, *, now: float | None = None) -> dict[str, Any]:
    """Discard results v1.3.x would treat as ordinary candidates and expire open plans."""
    now = time.time() if now is None else now
    with db.transaction() as conn:
        busy = conn.execute(
            "SELECT id, status FROM jobs WHERE type = 'sync_apply' AND status IN (?, ?, ?, ?)",
            UNFINISHED_JOBS,
        ).fetchall()
        if busy:
            raise RollbackRefused(
                "Auto Sync apply jobs are not finished ("
                + ", ".join(f"#{r['id']} {r['status']}" for r in busy)
                + "): let them finish or cancel them first"
            )
        working = conn.execute(
            "SELECT id, status FROM jobs WHERE type = 'sync_analyze' AND status IN (?, ?)",
            ACTIVE_JOBS,
        ).fetchall()
        if working:
            raise RollbackRefused(
                "Auto Sync analyses are not finished ("
                + ", ".join(f"#{r['id']} {r['status']}" for r in working)
                + "): let them finish or cancel them, then stop the application"
            )
        rows = conn.execute(
            "SELECT analysis_id, method, result_json, candidate_name FROM sync_analyses "
            "WHERE status = ? AND outcome = 'candidate' AND method = 'audio'",
            (FINISHED,),
        ).fetchall()
        discarded: dict[str, list[str]] = {}
        names = []
        for row in rows:
            stored = _localized(row["result_json"])  # None: recorded by v1.3.x
            if stored is not None and local_check.tier("audio", stored) == local_check.ORDINARY:
                continue
            local = (local_check.current("audio", stored) if stored else None) or {}
            discarded.setdefault(local.get("status", "not_evaluated"), []).append(
                row["analysis_id"]
            )
            conn.execute(
                "UPDATE sync_analyses SET status = ? WHERE analysis_id = ? AND status = ?",
                (DISCARDED, row["analysis_id"], FINISHED),
            )
            names.append(row["candidate_name"])
        expired = conn.execute(
            "UPDATE plans SET expires_at = ? WHERE kind = 'sync_apply' "
            "AND consumed_job_id IS NULL AND expires_at > ?",
            (now - 1, now),
        ).rowcount
    for name in names:
        if name and len(name) == 36 and "/" not in name:
            with contextlib.suppress(FileNotFoundError):
                (sync_dir / name).unlink()
    return {
        "discarded": {k: len(v) for k, v in sorted(discarded.items())},
        "discarded_ids": sorted(i for ids in discarded.values() for i in ids),
        "plans_expired": expired,
    }


def _localized(text: str | None) -> dict[str, Any] | None:
    """The stored localized result; None when absent or unreadable (both restricted)."""
    try:
        result = json.loads(text or "{}")
    except ValueError:
        return None
    stored = result.get("localized") if isinstance(result, dict) else None
    return stored if isinstance(stored, dict) else None
