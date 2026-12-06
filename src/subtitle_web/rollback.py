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

Nothing else changes: operations, jobs, backups and their history are kept,
applied results stay applied, and analyses recorded by v1.3.x (no localized
result) keep the v1.3.x behaviour they were made under. Running it twice
changes nothing more. It refuses while an Auto Sync apply job is unfinished.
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
        rows = conn.execute(
            "SELECT analysis_id, method, result_json, candidate_name FROM sync_analyses "
            "WHERE status = ? AND outcome = 'candidate' AND method = 'audio'",
            (FINISHED,),
        ).fetchall()
        discarded: dict[str, list[str]] = {}
        names = []
        for row in rows:
            stored = json.loads(row["result_json"] or "{}").get("localized")
            if stored is None:
                continue  # recorded by v1.3.x: keeps the behaviour it was made under
            if local_check.tier("audio", stored) == local_check.ORDINARY:
                continue
            local = local_check.current("audio", stored) or {}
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
