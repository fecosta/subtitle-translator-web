"""Job persistence with explicit state transitions and duplicate-execution guards."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..db import Database
from ..engine.decisions import ExtractionStatus, ScanStatus
from ..engine.pricing import calculate_cost
from ..sanitize import safe_message

PENDING = "pending"
RUNNING = "running"
PAUSED = "paused"
COMPLETED = "completed"
PARTIAL = "partially_completed"
FAILED = "failed"
CANCELLED = "cancelled"
INTERRUPTED = "interrupted"

ALL_STATUSES = (PENDING, RUNNING, PAUSED, COMPLETED, PARTIAL, FAILED, CANCELLED, INTERRUPTED)
TERMINAL = frozenset({COMPLETED, PARTIAL, FAILED, CANCELLED})
ACTIVE = frozenset({PENDING, RUNNING, PAUSED, INTERRUPTED})

TRANSITIONS: dict[str, frozenset[str]] = {
    PENDING: frozenset({RUNNING, CANCELLED, PAUSED}),
    RUNNING: frozenset({COMPLETED, PARTIAL, FAILED, CANCELLED, PAUSED, INTERRUPTED}),
    PAUSED: frozenset({PENDING, CANCELLED}),
    INTERRUPTED: frozenset({PENDING, CANCELLED}),
    FAILED: frozenset({PENDING}),
    PARTIAL: frozenset({PENDING}),
    COMPLETED: frozenset(),
    CANCELLED: frozenset(),
}

JOB_TYPES = (
    "library_scan",
    "coverage_scan",
    "extract",
    "translate",
    "batch_translate",
    "timing_adjust",
    "subtitle_restore",
    "subtitle_delete",
    "provider_search",
    "provider_download",
    "sync_analyze",
    "sync_apply",
    "sync_verify",
    "verify_language",
)
PAID_TYPES = frozenset({"translate", "batch_translate"})
# Provider download authorizations count against the OpenSubtitles allowance
# (never against OpenAI spending).
QUOTA_TYPES = frozenset({"provider_download"})

# What a job can affect, shown on every job.
JOB_CATEGORIES: dict[str, str] = {
    "library_scan": "read_only",
    "coverage_scan": "read_only",
    "provider_search": "read_only",
    "extract": "local_write",
    "timing_adjust": "local_write",
    "subtitle_restore": "local_write",
    "subtitle_delete": "local_write",
    "sync_apply": "local_write",
    # Auto Sync analysis: reads media, writes only application storage.
    "sync_analyze": "local_processing",
    # v1.4.1 Advanced Speech Verification: six audio samples, local inference.
    "sync_verify": "local_processing",
    # Subtitle language verification: reads subtitles, writes only application storage.
    "verify_language": "local_processing",
    "provider_download": "provider_quota",
    "translate": "openai_paid",
    "batch_translate": "openai_paid",
}

# Runnable plan entry statuses per plan kind.
_RUNNABLE: dict[str, frozenset[str]] = {
    "extract": frozenset({ExtractionStatus.WOULD_EXTRACT}),
    "batch_translate": frozenset({ScanStatus.TRANSLATE}),
    "translate": frozenset({ScanStatus.TRANSLATE}),
    "timing_adjust": frozenset({"READY"}),
    "subtitle_restore": frozenset({"READY"}),
    "subtitle_delete": frozenset({"READY"}),
    "sync_analyze": frozenset({"ANALYZE"}),
    "sync_apply": frozenset({"READY"}),
    "sync_verify": frozenset({"VERIFY"}),
    "verify_language": frozenset({"VERIFY_LANGUAGE"}),
    "provider_search": frozenset({"SEARCH"}),
    "provider_download": frozenset({"DOWNLOAD"}),
}

MAX_SCOPED_SCAN_ITEMS = 5000

# Item statuses
ITEM_PENDING = "pending"
ITEM_RUNNING = "running"
ITEM_DONE = "done"
ITEM_SKIPPED = "skipped"
ITEM_FAILED = "failed"
ITEM_BUDGET = "budget_exceeded"
ITEM_CANCELLED = "cancelled"
ITEM_INTERRUPTED = "interrupted"
ITEM_RESUMABLE = frozenset({ITEM_PENDING, ITEM_RUNNING, ITEM_INTERRUPTED})


# Reason prefix of items skipped by the effective-coverage policy (no OpenAI request).
COVERAGE_SKIP = "COVERAGE"
# Reason prefix of items skipped because the subtitle's text is not in its declared language.
LANGUAGE_SKIP = "LANGUAGE"


def _skip_reason(entry: dict[str, Any]) -> str:
    prefix = entry["status"]
    if entry.get("policy_skip"):
        prefix = COVERAGE_SKIP
    elif entry.get("language_skip"):
        prefix = LANGUAGE_SKIP
    return f"{prefix}: {entry['reason']}"


class JobError(Exception):
    """A request against the job store is not valid in the current state."""

    def __init__(self, message: str, *, status_code: int = 409, job_id: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.job_id = job_id


class InvalidTransition(JobError):
    pass


@dataclass(slots=True)
class CreatedJob:
    job_id: int
    created: bool


def _now() -> float:
    return time.time()


def uncertain_message(job_type: str, count: int) -> str:
    if job_type in QUOTA_TYPES:
        return (
            f"{count} OpenSubtitles download authorization(s) may have been accepted (and "
            "counted against the download allowance) without a recorded link. Resuming "
            "requests a new authorization, which may use allowance again. Confirm "
            "acknowledgment to continue."
        )
    return (
        f"{count} OpenAI request(s) may have completed (and been billed) without a recorded "
        "result. Resuming may repeat that work. Confirm acknowledgment to continue."
    )


class JobStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ---------------------------------------------------------------- reads
    def get(self, job_id: int) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._job_dict(row) if row else None

    def _job_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["params"] = json.loads(data.pop("params_json"))
        data["summary"] = json.loads(data.pop("summary_json") or "{}")
        data["paid"] = bool(data["paid"])
        data["requires_storage"] = bool(data["requires_storage"])
        data["needs_uncertain_ack"] = bool(data["needs_uncertain_ack"])
        data.update(self.cost(row["id"]))
        duration = data["run_seconds"]
        if data["status"] == RUNNING and data["run_started_at"]:
            duration += _now() - data["run_started_at"]
        data["duration_seconds"] = duration
        return data

    def list(
        self,
        *,
        statuses: list[str] | None = None,
        types: list[str] | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        args: list[Any] = []
        if statuses:
            clauses.append(f"status IN ({','.join('?' * len(statuses))})")
            args += statuses
        if types:
            clauses.append(f"type IN ({','.join('?' * len(types))})")
            args += types
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.db.connect() as conn:
            total = conn.execute(f"SELECT COUNT(*) AS n FROM jobs {where}", args).fetchone()["n"]
            rows = conn.execute(
                f"SELECT * FROM jobs {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                [*args, limit, offset],
            ).fetchall()
        return {"jobs": [self._job_dict(row) for row in rows], "total": total}

    def items(self, job_id: int, *, limit: int = 500, offset: int = 0) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM job_items WHERE job_id = ? ORDER BY seq LIMIT ? OFFSET ?",
                (job_id, limit, offset),
            ).fetchall()
            usage = conn.execute(
                "SELECT item_id, kind, SUM(input_tokens) AS i, SUM(output_tokens) AS o, "
                "SUM(cost_usd) AS c, SUM(estimated_cost_usd) AS e, COUNT(*) AS n, "
                "SUM(cost_usd IS NULL AND kind IN ('response','response_no_usage')) AS unpriced "
                "FROM usage_events WHERE job_id = ? GROUP BY item_id, kind",
                (job_id,),
            ).fetchall()
        per_item: dict[int, dict[str, Any]] = {}
        for row in usage:
            slot = per_item.setdefault(
                row["item_id"],
                {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cost_usd": 0.0,
                    "requests": 0,
                    "uncertain_requests": 0,
                    "cost_unknown": False,
                },
            )
            slot["requests"] += row["n"]
            if row["kind"] in ("response", "response_no_usage"):
                slot["input_tokens"] += row["i"] or 0
                slot["output_tokens"] += row["o"] or 0
                slot["cost_usd"] += row["c"] or 0.0
                if row["unpriced"]:
                    slot["cost_unknown"] = True
            elif row["kind"] == "uncertain":
                slot["uncertain_requests"] += row["n"]
        result = []
        for row in rows:
            data = dict(row)
            data["track"] = json.loads(data.pop("track_json")) if data.get("track_json") else None
            data["validation"] = json.loads(data["validation"]) if data.get("validation") else None
            data.update(
                per_item.get(
                    row["id"],
                    {
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "cost_usd": 0.0,
                        "requests": 0,
                        "uncertain_requests": 0,
                        "cost_unknown": False,
                    },
                )
            )
            result.append(data)
        return result

    def item_usage(self, item_id: int) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(input_tokens), 0) AS i, COALESCE(SUM(output_tokens), 0) AS o, "
                "COALESCE(SUM(cost_usd), 0) AS c FROM usage_events WHERE item_id = ? AND "
                "kind IN ('response','response_no_usage')",
                (item_id,),
            ).fetchone()
        return {"input_tokens": row["i"], "output_tokens": row["o"], "cost_usd": row["c"]}

    def item(self, job_id: int, item_id: int) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM job_items WHERE job_id = ? AND id = ?", (job_id, item_id)
            ).fetchone()
        return dict(row) if row else None

    def events(self, job_id: int, *, limit: int = 300) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT ts, level, message FROM job_events WHERE job_id = ? "
                "ORDER BY id DESC LIMIT ?",
                (job_id, limit),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def cost(self, job_id: int) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(CASE WHEN kind IN ('response','response_no_usage') "
                "THEN input_tokens END), 0) AS input_tokens, "
                "COALESCE(SUM(CASE WHEN kind IN ('response','response_no_usage') "
                "THEN output_tokens END), 0) AS output_tokens, "
                "COALESCE(SUM(CASE WHEN kind = 'response' THEN cost_usd END), 0) AS cost_usd, "
                "SUM(CASE WHEN kind IN ('response','response_no_usage') AND cost_usd IS NULL "
                "THEN 1 ELSE 0 END) AS unpriced, "
                "SUM(CASE WHEN kind = 'response_no_usage' THEN 1 ELSE 0 END) AS no_usage, "
                "COALESCE(SUM(CASE WHEN kind = 'uncertain' THEN estimated_cost_usd END), 0) "
                "AS uncertain_estimate, "
                "COUNT(*) AS requests FROM usage_events WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        return {
            "input_tokens": row["input_tokens"],
            "output_tokens": row["output_tokens"],
            "cost_usd": round(row["cost_usd"], 6),
            "cost_unknown": bool(row["unpriced"]) or bool(row["no_usage"]),
            "uncertain_cost_estimate_usd": round(row["uncertain_estimate"], 6),
            "requests": row["requests"],
        }

    # Known cost of priced responses, plus the request estimate wherever the real
    # cost is unknown: requests with an uncertain outcome (possibly billed) and
    # responses that came back without usage data.
    _BUDGET_SPENT_SQL = (
        "SELECT COALESCE(SUM(CASE WHEN kind = 'response' THEN cost_usd "
        "WHEN kind IN ('uncertain','response_no_usage') THEN estimated_cost_usd END), 0) "
        "AS spent FROM usage_events WHERE "
    )

    def spent_for_budget(self, job_id: int) -> float:
        """Spend counted against the job's ceiling (conservative where cost is unknown)."""
        with self.db.connect() as conn:
            row = conn.execute(self._BUDGET_SPENT_SQL + "job_id = ?", (job_id,)).fetchone()
        return float(row["spent"])

    def item_spent_for_budget(self, item_id: int) -> float:
        """The part of ``spent_for_budget`` incurred by one item (e.g. checkpointed batches)."""
        with self.db.connect() as conn:
            row = conn.execute(self._BUDGET_SPENT_SQL + "item_id = ?", (item_id,)).fetchone()
        return float(row["spent"])

    # ------------------------------------------------------------ creation
    def create_scan_job(
        self,
        *,
        kind: str,
        libraries: list[str],
        reprobe: bool,
        scope: dict[str, Any] | None = None,
        scoped_items: list[tuple[str, str]] | None = None,
    ) -> CreatedJob:
        """Library scan / coverage discovery.

        With ``scope`` (coverage discovery only) the job inspects exactly the
        listed ``(item_key, label)`` items of one library instead of the whole
        library: one job item per media item.
        """
        job_type = "coverage_scan" if kind == "coverage" else "library_scan"
        title = ("Coverage discovery" if kind == "coverage" else "Library scan") + (
            ": " + ", ".join(libraries)
        )
        if scope is not None:
            if kind != "coverage" or len(libraries) != 1 or not scoped_items:
                raise JobError(
                    "A scoped scan needs one library and at least one item", status_code=400
                )
            if len(scoped_items) > MAX_SCOPED_SCAN_ITEMS:
                raise JobError(
                    f"Scoped discovery is limited to {MAX_SCOPED_SCAN_ITEMS} items; narrow the "
                    "scope or discover the whole library",
                    status_code=400,
                )
            title = (
                f"Coverage discovery: {scope.get('label') or libraries[0]} ({len(scoped_items)})"
            )
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT id, params_json FROM jobs WHERE type IN ('library_scan','coverage_scan') "
                "AND status IN ('pending','running')"
            ).fetchall()
            for row in rows:
                active = set(json.loads(row["params_json"]).get("libraries", []))
                if active & set(libraries):
                    return CreatedJob(row["id"], False)
            params: dict[str, Any] = {"libraries": libraries, "reprobe": bool(reprobe)}
            if scope is not None:
                params["scope"] = scope
            job_id = self._insert_job(
                conn,
                job_type=job_type,
                title=title[:300],
                params=params,
                plan_id=None,
                paid=False,
                requires_storage=True,
                budget=None,
            )
            if scope is not None and scoped_items:
                for seq, (item_key, label) in enumerate(scoped_items):
                    conn.execute(
                        "INSERT INTO job_items(job_id, seq, label, library_key, item_key, "
                        "source_kind, status) VALUES (?, ?, ?, ?, ?, 'library', 'pending')",
                        (job_id, seq, label[:500], libraries[0], item_key),
                    )
                total_items = len(scoped_items)
            else:
                for seq, key in enumerate(libraries):
                    conn.execute(
                        "INSERT INTO job_items(job_id, seq, label, library_key, source_kind, "
                        "status) VALUES (?, ?, ?, ?, 'library', 'pending')",
                        (job_id, seq, key, key),
                    )
                total_items = len(libraries)
            conn.execute("UPDATE jobs SET total_items = ? WHERE id = ?", (total_items, job_id))
            self._event(conn, job_id, "info", f"Job created: {title}")
        return CreatedJob(job_id, True)

    def _insert_job(
        self,
        conn: sqlite3.Connection,
        *,
        job_type: str,
        title: str,
        params: dict[str, Any],
        plan_id: int | None,
        paid: bool,
        requires_storage: bool,
        budget: float | None,
    ) -> int:
        now = _now()
        return conn.execute(
            "INSERT INTO jobs(type, status, title, params_json, plan_id, paid, requires_storage, "
            "created_at, updated_at, budget_usd) VALUES (?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                job_type,
                title,
                json.dumps(params),
                plan_id,
                int(paid),
                int(requires_storage),
                now,
                now,
                budget,
            ),
        ).lastrowid

    def create_from_plan(
        self,
        plan: dict[str, Any],
        *,
        plan_hash: str,
        idempotency_key: str,
        openai_configured: bool,
        override_confirmed: bool = False,
        request_hash: str | None = None,
        review_acknowledged: bool = False,
        language_acknowledged: bool = False,
        guard: Callable[[sqlite3.Connection], None] | None = None,
    ) -> CreatedJob:
        # What the key stands for: by default the confirmed plan. A request that
        # builds its plan itself (Auto Sync analysis) passes the hash of what it
        # asked for, so repeating it finds the same job and changing it is refused.
        request_hash = (
            request_hash or hashlib.sha256(f"{plan['id']}:{plan_hash}".encode()).hexdigest()
        )
        body = plan["body"]
        kind = plan["kind"]
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT job_id, request_hash FROM idempotency_keys WHERE key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise JobError(
                        "Idempotency key was already used for a different request", status_code=422
                    )
                return CreatedJob(existing["job_id"], False)

            row = conn.execute(
                "SELECT consumed_job_id, plan_hash, expires_at FROM plans WHERE id = ?",
                (plan["id"],),
            ).fetchone()
            if row is None:
                raise JobError("Plan not found", status_code=404)
            if row["consumed_job_id"] is not None:
                # The same approved plan never runs twice.
                return CreatedJob(row["consumed_job_id"], False)
            if row["plan_hash"] != plan_hash:
                raise JobError(
                    "Plan hash mismatch; refresh the plan and confirm again", status_code=422
                )
            if row["expires_at"] < _now():
                raise JobError("Plan expired; refresh the plan and confirm again")
            if not body.get("executable"):
                raise JobError("Plan is not executable: " + "; ".join(body.get("blockers", [])))
            paid = kind in PAID_TYPES
            if paid and int(body.get("version", 1)) < 2:
                # Created before the effective-coverage policy: never executable.
                raise JobError(
                    "This plan was created before existing-subtitle checks were added; "
                    "create a new plan"
                )
            if body.get("override") and not override_confirmed:
                raise JobError(
                    "This plan retranslates although target-language subtitles exist; "
                    "confirm the override explicitly",
                    status_code=409,
                )
            if body.get("language_review") and not language_acknowledged:
                raise JobError(
                    "The language of a subtitle to translate could not be confirmed; "
                    "acknowledge the language warning explicitly",
                    status_code=409,
                )
            review = body.get("review") if kind == "sync_apply" else None
            if review and not review_acknowledged:
                # v1.4.0: a result whose localized synchronization could not be
                # verified is replaced only after an explicit, individual
                # acknowledgment (never as part of a batch).
                raise JobError(
                    "This result needs individual review: acknowledge that its localized "
                    "synchronization could not be verified",
                    status_code=409,
                )
            if paid and not openai_configured:
                raise JobError("OpenAI API key is not configured on the server")
            if guard is not None:
                # Checks that must hold at the moment the job exists (same
                # transaction as the insert, so concurrent requests serialize).
                guard(conn)

            entries = body["entries"]
            if kind not in _RUNNABLE:
                raise JobError(f"Unknown plan kind {kind}", status_code=400)
            runnable = _RUNNABLE[kind]
            if kind == "extract":
                which = "PT-BR" if body.get("language") == "pt-BR" else "English"
                title = (
                    f"Extract embedded {which} subtitles "
                    f"({body['totals']['would_extract']} track(s))"
                )
            elif kind == "batch_translate":
                title = f"Batch translation ({body['totals']['eligible']} file(s))"
            elif kind == "timing_adjust":
                title = f"Adjust timing: {body['subtitle']['filename']} ({body['offset_text']})"
            elif kind == "subtitle_restore":
                title = f"Restore subtitle: {body['subtitle']['filename']}"
            elif kind == "subtitle_delete":
                title = f"Delete subtitle: {body['subtitle']['filename']}"
            elif kind == "sync_analyze":
                runnable_count = body["totals"]["analyze"]
                title = (
                    f"Auto Sync analysis ({runnable_count} subtitle(s), {body['method_label']})"
                    if body.get("batch")
                    else f"Auto Sync analysis: {body['subtitle']['filename']} "
                    f"({body['method_label']})"
                )
            elif kind == "sync_apply":
                count = body["totals"]["apply"]
                ready = [e for e in entries if e["status"] == "READY"]
                if count == 1 and ready:
                    first = ready[0]
                    change = f"{first['offset_ms'] / 1000:+.3f} s"
                    if first.get("scale") and abs(first["scale"] - 1) > 1e-12:
                        change += f", speed ×{first['scale']:.6f}"
                    title = f"Apply Auto Sync: {first['filename']} ({change})"
                else:
                    title = f"Apply Auto Sync ({count} subtitle(s))"
            elif kind == "verify_language":
                title = f"Verify subtitle languages ({body['totals']['verify']} file(s))"
            elif kind == "sync_verify":
                title = f"Advanced speech verification: {body['subtitle']['filename']}"
            elif kind == "provider_search":
                title = (
                    f"OpenSubtitles search ({body['totals']['search']} item(s), "
                    f"{body.get('language_label') or body.get('language')})"
                )
            elif kind == "provider_download":
                count = body["totals"]["download"]
                title = (
                    f"OpenSubtitles download: {entries[0]['label']}"
                    if len(entries) == 1
                    else f"OpenSubtitles download ({count} file(s))"
                )
            else:
                title = f"Translate {entries[0]['label']}"

            requires_storage = any(
                e.get("source_kind", "library") == "library" or e.get("output_mode") == "alongside"
                for e in entries
            )
            job_id = self._insert_job(
                conn,
                job_type=kind,
                title=title[:300],
                params={
                    "settings": body.get("settings"),
                    "library": body.get("library"),
                    "destination": body.get("destination"),
                    "language": body.get("language"),
                    "override": (
                        {
                            "reason": body["override"]["reason"],
                            "evidence_keys": body["override"]["evidence_keys"],
                        }
                        if body.get("override")
                        else None
                    ),
                    "scope": body.get("scope"),
                    "language_ack": bool(body.get("language_review")),
                    "job": body.get("job_params"),
                    "review": (
                        {
                            "analysis_id": review["analysis_id"],
                            "status": review["status"],
                            "policy": review["policy"],
                            "acknowledged": True,
                            "acknowledged_at": _now(),
                        }
                        if review
                        else None
                    ),
                },
                plan_id=plan["id"],
                paid=paid,
                requires_storage=requires_storage,
                budget=body.get("budget_usd"),
            )
            total = 0
            for entry in entries:
                status = ITEM_PENDING if entry["status"] in runnable else ITEM_SKIPPED
                total += status == ITEM_PENDING
                track = entry.get("track") or entry.get("provider")
                conn.execute(
                    "INSERT INTO job_items(job_id, seq, label, library_key, item_key, source_kind, "
                    "source_path, source_sha256, video_path, track_json, output_path, output_mode, "
                    "status, reason, est_input_tokens, est_output_tokens, est_cost_usd, "
                    "batches_total, entries_total) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        job_id,
                        entry["seq"],
                        entry["label"][:500],
                        entry.get("library"),
                        entry.get("item_key"),
                        entry.get("source_kind", "library"),
                        entry.get("source_path"),
                        entry.get("source_sha256"),
                        entry.get("video_path"),
                        json.dumps(track) if track else None,
                        entry.get("output_path"),
                        entry.get("output_mode", "alongside"),
                        status,
                        None if status == ITEM_PENDING else _skip_reason(entry),
                        entry.get("est_input_tokens", 0),
                        entry.get("est_output_tokens", 0),
                        entry.get("est_cost_usd"),
                        entry.get("batches", 0),
                        entry.get("entries", 0),
                    ),
                )
                if status == ITEM_PENDING and entry.get("output_path"):
                    try:
                        conn.execute(
                            "INSERT INTO active_destinations(path, job_id) VALUES (?, ?)",
                            (entry["output_path"], job_id),
                        )
                    except sqlite3.IntegrityError:
                        other = conn.execute(
                            "SELECT job_id FROM active_destinations WHERE path = ?",
                            (entry["output_path"],),
                        ).fetchone()
                        raise JobError(
                            f"Destination {entry.get('output_name') or entry['label']} is already "
                            f"reserved by job #{other['job_id']}",
                            job_id=other["job_id"],
                        ) from None
            conn.execute("UPDATE jobs SET total_items = ? WHERE id = ?", (total, job_id))
            conn.execute("UPDATE plans SET consumed_job_id = ? WHERE id = ?", (job_id, plan["id"]))
            conn.execute(
                "INSERT INTO idempotency_keys(key, request_hash, job_id, created_at) "
                "VALUES (?, ?, ?, ?)",
                (idempotency_key, request_hash, job_id, _now()),
            )
            self._event(conn, job_id, "info", f"Job created from plan #{plan['id']}: {title}")
            if body.get("override"):
                self._event(
                    conn,
                    job_id,
                    "warning",
                    "Retranslation override confirmed despite existing target-language "
                    f"subtitles: {body['override']['reason']}",
                )
            if body.get("language_review"):
                self._event(
                    conn,
                    job_id,
                    "warning",
                    f"Language warning acknowledged for {body['language_review']['count']} "
                    "subtitle(s) whose language could not be confirmed",
                )
            if review:
                self._event(
                    conn,
                    job_id,
                    "warning",
                    f"Individual review acknowledged ({review['label'].lower()}): "
                    f"{review['statement']}",
                )
            if body.get("budget_usd") is not None:
                self._event(
                    conn,
                    job_id,
                    "info",
                    f"Authorized estimated budget: ${body['budget_usd']:.4f} (local estimate, "
                    "not a provider billing cap)",
                )
        return CreatedJob(job_id, True)

    # ---------------------------------------------------------- transitions
    def transition(
        self,
        job_id: int,
        to: str,
        *,
        conn: sqlite3.Connection | None = None,
        **fields: Any,
    ) -> None:
        if conn is None:
            with self.db.transaction() as own:
                self._transition(own, job_id, to, fields)
        else:
            self._transition(conn, job_id, to, fields)

    def _transition(self, conn: sqlite3.Connection, job_id: int, to: str, fields: dict) -> None:
        row = conn.execute(
            "SELECT status, run_started_at FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        if row is None:
            raise JobError("Job not found", status_code=404)
        current = row["status"]
        if to not in TRANSITIONS[current]:
            raise InvalidTransition(f"Cannot change job from {current} to {to}")
        now = _now()
        updates = {"status": to, "updated_at": now, **fields}
        if "summary" in updates:
            updates["summary_json"] = json.dumps(updates.pop("summary"))
        if updates.get("error") is not None:
            updates["error"] = safe_message(updates["error"], 2000)
        if current == RUNNING and to != RUNNING and row["run_started_at"]:
            conn.execute(
                "UPDATE jobs SET run_seconds = run_seconds + ?, run_started_at = NULL WHERE id = ?",
                (max(0.0, now - row["run_started_at"]), job_id),
            )
        if to in (PAUSED, INTERRUPTED):
            updates["control"] = None
        if to in TERMINAL:
            updates.setdefault("finished_at", now)
            updates["control"] = None
            conn.execute("DELETE FROM active_destinations WHERE job_id = ?", (job_id,))
            # A timing/restore/delete operation that never reached the replacement or
            # removal step left the subtitle untouched; one stopped while publishing
            # needs a manual check.
            conn.execute(
                "UPDATE subtitle_operations SET status = CASE WHEN status = 'publishing' "
                "THEN 'recovery_needed' ELSE 'cancelled' END, updated_at = ?, finished_at = ?, "
                "message = CASE WHEN status = 'publishing' THEN 'Stopped while changing the "
                "subtitle; compare the current file with the backup before acting' ELSE "
                "'Stopped before the subtitle was changed' END WHERE job_id = ? AND status IN "
                "('pending','backing_up','publishing')",
                (now, now, job_id),
            )
        assignments = ", ".join(f"{key} = ?" for key in updates)
        cursor = conn.execute(
            f"UPDATE jobs SET {assignments} WHERE id = ? AND status = ?",
            [*updates.values(), job_id, current],
        )
        if cursor.rowcount != 1:
            raise InvalidTransition("Job state changed concurrently")
        self._event(conn, job_id, "info", f"Status: {current} → {to}")

    def claim_next(self) -> dict[str, Any] | None:
        """Atomically move the oldest pending job to running."""
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT id FROM jobs WHERE status = 'pending' ORDER BY id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            now = _now()
            cursor = conn.execute(
                "UPDATE jobs SET status = 'running', started_at = COALESCE(started_at, ?), "
                "run_started_at = ?, updated_at = ?, finished_at = NULL WHERE id = ? "
                "AND status = 'pending'",
                (now, now, now, row["id"]),
            )
            if cursor.rowcount != 1:
                return None
            self._event(conn, row["id"], "info", "Status: pending → running")
        return self.get(row["id"])

    def request_control(self, job_id: int, action: str) -> dict[str, Any]:
        """Pause or cancel. Running jobs stop cooperatively at the next safe point."""
        if action not in ("pause", "cancel"):
            raise JobError("Unknown action", status_code=400)
        with self.db.transaction() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise JobError("Job not found", status_code=404)
            status = row["status"]
            if status == RUNNING:
                conn.execute(
                    "UPDATE jobs SET control = ?, updated_at = ? WHERE id = ?",
                    (action, _now(), job_id),
                )
                self._event(
                    conn,
                    job_id,
                    "info",
                    f"{action.title()} requested; stopping at the next safe point",
                )
            elif action == "cancel" and status in (PENDING, PAUSED, INTERRUPTED):
                self._transition(conn, job_id, CANCELLED, {})
                conn.execute(
                    "UPDATE job_items SET status = 'cancelled', reason = 'Cancelled by user' "
                    "WHERE job_id = ? AND status IN ('pending','running','interrupted')",
                    (job_id,),
                )
            elif action == "pause" and status == PENDING:
                self._transition(conn, job_id, PAUSED, {})
            else:
                raise InvalidTransition(f"Cannot {action} a job that is {status}")
        return self.get(job_id)  # type: ignore[return-value]

    def resume(self, job_id: int, *, acknowledge_uncertain: bool, retry: bool = False) -> None:
        """paused/interrupted → pending (``retry`` also allows failed/partial)."""
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise JobError("Job not found", status_code=404)
            allowed = {PAUSED, INTERRUPTED} | ({FAILED, PARTIAL} if retry else set())
            if row["status"] not in allowed:
                raise InvalidTransition(
                    f"Cannot {'retry' if retry else 'resume'} a job that is {row['status']}"
                )
            if row["needs_uncertain_ack"] and not acknowledge_uncertain:
                raise JobError(
                    uncertain_message(row["type"], row["uncertain_requests"]), status_code=409
                )
            item_statuses = ["interrupted", "running", "pending"]
            if retry:
                item_statuses.append("failed")
            if row["status"] in (FAILED, PARTIAL):
                # Destinations were released when the job ended; reserve again.
                items = conn.execute(
                    f"SELECT output_path FROM job_items WHERE job_id = ? AND status IN "
                    f"({','.join('?' * len(item_statuses))}) AND output_path IS NOT NULL",
                    [job_id, *item_statuses],
                ).fetchall()
                for item in items:
                    try:
                        conn.execute(
                            "INSERT INTO active_destinations(path, job_id) VALUES (?, ?)",
                            (item["output_path"], job_id),
                        )
                    except sqlite3.IntegrityError:
                        raise JobError(
                            "A destination of this job is now reserved by another job"
                        ) from None
            conn.execute(
                f"UPDATE job_items SET status = 'pending', reason = NULL WHERE job_id = ? AND "
                f"status IN ({','.join('?' * len(item_statuses))})",
                [job_id, *item_statuses],
            )
            pending = conn.execute(
                "SELECT COUNT(*) AS n FROM job_items WHERE job_id = ? AND status = 'pending'",
                (job_id,),
            ).fetchone()["n"]
            if pending == 0:
                raise JobError("Nothing left to resume")
            self._transition(
                conn,
                job_id,
                PENDING,
                {
                    "control": None,
                    "error": None,
                    "needs_uncertain_ack": 0,
                    "attempt": row["attempt"] + 1,
                    "finished_at": None,
                },
            )
            if row["needs_uncertain_ack"]:
                self._event(
                    conn,
                    job_id,
                    "warning",
                    "User acknowledged possible repeated download authorizations before resuming"
                    if row["type"] in QUOTA_TYPES
                    else "User acknowledged possible repeated paid work before resuming",
                )
            self._event(conn, job_id, "info", "Resume requested (explicit user action)")

    # -------------------------------------------------------------- updates
    def control_of(self, job_id: int) -> str | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT control FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return row["control"] if row else None

    def update(self, job_id: int, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = _now()
        if "summary" in fields:
            fields["summary_json"] = json.dumps(fields.pop("summary"))
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE jobs SET {assignments} WHERE id = ?",
                [*fields.values(), job_id],
            )

    def update_item(self, item_id: int, **fields: Any) -> None:
        if "validation" in fields and isinstance(fields["validation"], dict):
            fields["validation"] = json.dumps(fields["validation"])
        if "reason" in fields and fields["reason"] is not None:
            fields["reason"] = safe_message(fields["reason"], 1500)
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE job_items SET {assignments} WHERE id = ?",
                [*fields.values(), item_id],
            )

    def pending_items(self, job_id: int) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM job_items WHERE job_id = ? AND status = 'pending' ORDER BY seq",
                (job_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def coverage_skips(self, job_id: int) -> int:
        """Items not translated because of existing (or unverifiable) subtitle coverage."""
        with self.db.connect() as conn:
            return conn.execute(
                "SELECT COUNT(*) AS n FROM job_items WHERE job_id = ? AND status = ? "
                "AND reason LIKE ?",
                (job_id, ITEM_SKIPPED, f"{COVERAGE_SKIP}:%"),
            ).fetchone()["n"]

    def item_counts(self, job_id: int) -> dict[str, int]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM job_items WHERE job_id = ? GROUP BY status",
                (job_id,),
            ).fetchall()
        return {row["status"]: row["n"] for row in rows}

    def mark_items(self, job_id: int, from_statuses: list[str], to: str, reason: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE job_items SET status = ?, reason = ? WHERE job_id = ? AND status IN "
                f"({','.join('?' * len(from_statuses))})",
                [to, reason, job_id, *from_statuses],
            )

    def event(self, job_id: int, level: str, message: str) -> None:
        with self.db.transaction() as conn:
            self._event(conn, job_id, level, message)

    @staticmethod
    def _event(conn: sqlite3.Connection, job_id: int, level: str, message: str) -> None:
        conn.execute(
            "INSERT INTO job_events(job_id, ts, level, message) VALUES (?, ?, ?, ?)",
            (job_id, _now(), level, safe_message(message)),
        )

    # ------------------------------------------------------- usage metering
    def begin_request(
        self, job_id: int, item_id: int | None, model: str, estimated_cost: float | None
    ) -> int:
        with self.db.transaction() as conn:
            return conn.execute(
                "INSERT INTO inflight_requests(job_id, item_id, model, started_at, "
                "estimated_cost_usd) VALUES (?, ?, ?, ?, ?)",
                (job_id, item_id, model, _now(), estimated_cost),
            ).lastrowid

    def finish_request(
        self,
        token: int,
        *,
        job_id: int,
        item_id: int | None,
        model: str,
        outcome: str,
        input_tokens: int,
        output_tokens: int,
        estimated_cost: float | None,
        note: str | None,
    ) -> None:
        cost = (
            calculate_cost(model, input_tokens, output_tokens)
            if outcome in ("response", "response_no_usage")
            else None
        )
        if outcome == "response_no_usage":
            cost = None
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM inflight_requests WHERE id = ?", (token,))
            conn.execute(
                "INSERT INTO usage_events(job_id, item_id, ts, model, kind, input_tokens, "
                "output_tokens, cost_usd, estimated_cost_usd, note) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    job_id,
                    item_id,
                    _now(),
                    model,
                    outcome,
                    input_tokens,
                    output_tokens,
                    cost,
                    estimated_cost if outcome in ("uncertain", "response_no_usage") else None,
                    safe_message(note, 500) if note else None,
                ),
            )
            if outcome == "uncertain":
                conn.execute(
                    "UPDATE jobs SET uncertain_requests = uncertain_requests + 1 WHERE id = ?",
                    (job_id,),
                )

    # ------------------------------------------------------------- recovery
    def recover_after_restart(self) -> list[int]:
        """Mark abandoned jobs interrupted; convert lost in-flight requests to uncertain."""
        recovered: list[int] = []
        with self.db.transaction() as conn:
            inflight = conn.execute(
                "SELECT job_id, item_id, model, estimated_cost_usd FROM inflight_requests"
            ).fetchall()
            per_job: dict[int, int] = {}
            for row in inflight:
                per_job[row["job_id"]] = per_job.get(row["job_id"], 0) + 1
                conn.execute(
                    "INSERT INTO usage_events(job_id, item_id, ts, model, kind, cost_usd, "
                    "estimated_cost_usd, note) VALUES (?, ?, ?, ?, 'uncertain', NULL, ?, ?)",
                    (
                        row["job_id"],
                        row["item_id"],
                        _now(),
                        row["model"],
                        row["estimated_cost_usd"],
                        "Request was in flight when the application stopped",
                    ),
                )
            conn.execute("DELETE FROM inflight_requests")
            # Download authorizations in flight may have consumed allowance.
            lost = conn.execute(
                "SELECT job_id, COUNT(*) AS n FROM provider_downloads WHERE status = "
                "'authorizing' AND job_id IS NOT NULL GROUP BY job_id"
            ).fetchall()
            conn.execute(
                "UPDATE provider_downloads SET status = 'uncertain', updated_at = ?, message = "
                "'Authorization was in progress when the application stopped' WHERE status = "
                "'authorizing'",
                (_now(),),
            )
            for row in lost:
                per_job[row["job_id"]] = per_job.get(row["job_id"], 0) + row["n"]
            running = conn.execute("SELECT id FROM jobs WHERE status = 'running'").fetchall()
            for row in running:
                job_id = row["id"]
                self._transition(
                    conn,
                    job_id,
                    INTERRUPTED,
                    {
                        "error": "The application stopped while this job was running. "
                        "Resume it explicitly after checking its state.",
                        "control": None,
                    },
                )
                conn.execute(
                    "UPDATE job_items SET status = 'interrupted', reason = 'Application restarted' "
                    "WHERE job_id = ? AND status = 'running'",
                    (job_id,),
                )
                recovered.append(job_id)
            for job_id, count in per_job.items():
                conn.execute(
                    "UPDATE jobs SET uncertain_requests = uncertain_requests + ?, "
                    "needs_uncertain_ack = 1 WHERE id = ?",
                    (count, job_id),
                )
                job_type = conn.execute("SELECT type FROM jobs WHERE id = ?", (job_id,)).fetchone()
                quota = job_type is not None and job_type["type"] in QUOTA_TYPES
                self._event(
                    conn,
                    job_id,
                    "warning",
                    f"{count} OpenSubtitles download authorization(s) were in progress when the "
                    "application stopped. They may have used download allowance; no link was "
                    "recorded. Resuming requires explicit acknowledgment."
                    if quota
                    else f"{count} OpenAI request(s) were in flight when the application stopped. "
                    "They may have completed and been billed; their results were not recorded. "
                    "Resuming requires explicit acknowledgment.",
                )
        return recovered
