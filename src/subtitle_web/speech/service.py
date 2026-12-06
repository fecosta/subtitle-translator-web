"""Advanced Speech Verification (v1.4.1): eligibility, jobs, evidence and policy.

An optional, user-initiated check of one globally accepted audio candidate:
six 30 s samples of the analyzed audio stream are transcribed by whisper.cpp
in the separate speech worker, and the English words recognized there are
matched to the subtitle's lines (``matching.py``, research method E). It is a
third assessment, next to the global and the localized one, and it never
changes the candidate (offset, scale or content).

Supported: English audio with an English subtitle (``direct``), and English
audio with a PT-BR subtitle through an English reference subtitle of the same
media whose timing is the candidate's, cue for cue (``indirect``,
``relation.py``). Anything else is *unsupported* and says why.

Everything that decides about replacement is in ``policy.py``. Ordering with
the rest of the application: verification runs as a ``sync_verify`` job in
the single job worker, so it never runs at the same time as an analysis or an
apply job. Starting one is refused while an apply job for the same analysis
is unfinished; confirming an apply plan is refused while a verification of
one of its analyses is queued or running (both checks inside the job-creating
transaction). The apply job checks the policy again right before replacing.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..engine import autosync as engine
from ..engine.timing import TimingError
from ..paths import PathRejected, safe_join
from ..sanitize import safe_error, safe_message
from ..subtitles import read_library_file, sha256
from . import matching, policy, relation
from .matching import Entry
from .runtime import (
    EXTRACT_TIMEOUT_SECONDS,
    SpeechError,
    SpeechRuntime,
    SpeechStopped,
    extract_window,
)
from .sampling import WINDOW_SECONDS, ProfileError, decode_profile, select_windows

log = logging.getLogger(__name__)

ACTIVE_JOB_STATUSES = ("pending", "running", "paused", "interrupted")
RECORD_DAYS = 30  # attempts other than mismatches (those are kept for good)
EVIDENCE_LINES_PER_WINDOW = 6
EVIDENCE_TEXT_CHARS = 160
_ENGLISH = ("en", "eng")


def _english_tag(tag: Any) -> bool:
    return isinstance(tag, str) and tag.strip().lower().replace("_", "-").split("-")[0] in _ENGLISH


def _clip(text: str) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= EVIDENCE_TEXT_CHARS else text[: EVIDENCE_TEXT_CHARS - 1] + "…"


class SpeechService:
    def __init__(
        self,
        *,
        db: Any,
        config: Any,
        inventory: Any,
        planner: Any,
        store: Any,
        sync: Any,
        runtime: SpeechRuntime | None = None,
    ) -> None:
        self.db = db
        self.config = config
        self.inventory = inventory
        self.planner = planner
        self.store = store
        self.sync = sync
        self.runtime = runtime or SpeechRuntime(config.speech_spool_dir)
        self._relations: dict[tuple, tuple[relation.Relation, str]] = {}

    # ============================================================ availability
    def status(self) -> dict[str, Any]:
        if not self.config.speech.enabled:
            return {
                "enabled": False,
                "available": False,
                "state": "not_configured",
                "reason": "Advanced Speech Verification is not enabled on this server "
                "(ST_SPEECH_ENABLED)",
            }
        info = self.runtime.status()
        return {
            "enabled": True,
            **info,
            "state": "available" if info["available"] else "unavailable",
        }

    # ================================================================= policy
    def mismatch(self, row: dict[str, Any]) -> dict[str, Any] | None:
        """The textual mismatch that blocks this analysis's candidate, if any."""
        key = policy.candidate_key(row)
        if key is None:
            return None
        with self.db.connect() as conn:
            return policy.mismatch_record(conn, key)

    def _active_job(self, conn: Any, analysis_id: str | None = None) -> dict[str, Any] | None:
        sql = (
            "SELECT id, status, current_item, params_json FROM jobs WHERE type = 'sync_verify' "
            f"AND status IN ({','.join('?' * len(ACTIVE_JOB_STATUSES))})"
        )
        args: list[Any] = list(ACTIVE_JOB_STATUSES)
        if analysis_id is not None:
            sql += " AND json_extract(params_json, '$.job.analysis_id') = ?"
            args.append(analysis_id)
        row = conn.execute(sql + " ORDER BY id DESC LIMIT 1", args).fetchone()
        return dict(row) if row else None

    def active_verification(self, analysis_id: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            return self._active_job(conn, analysis_id)

    @staticmethod
    def _active_apply(conn: Any, analysis_id: str) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT j.id, j.status FROM jobs j JOIN job_items i ON i.job_id = j.id "
            "WHERE j.type = 'sync_apply' AND j.status IN (?, ?, ?, ?) "
            "AND json_extract(i.track_json, '$.sync.analysis_id') = ? LIMIT 1",
            (*ACTIVE_JOB_STATUSES, analysis_id),
        ).fetchone()
        return dict(row) if row else None

    def apply_guard(self, plan: dict[str, Any]) -> Callable[[Any], None]:
        """Checked inside the transaction that turns an apply plan into a job."""
        from ..jobs.store import JobError

        ids = [
            e["analysis_id"]
            for e in plan["body"].get("entries", [])
            if e.get("status") == "READY" and e.get("analysis_id")
        ]

        def guard(conn: Any) -> None:
            for analysis_id in ids:
                if self._active_job(conn, analysis_id) is not None:
                    raise JobError(
                        "Advanced speech verification of this result is queued or running; "
                        "confirm the replacement after it finishes",
                        status_code=409,
                    )
                row = conn.execute(
                    "SELECT status FROM sync_analyses WHERE analysis_id = ?", (analysis_id,)
                ).fetchone()
                if row is not None and row["status"] == policy.BLOCKED:
                    raise JobError(
                        "Advanced speech verification found a potential textual timing mismatch "
                        "in this result; it can no longer be applied",
                        status_code=409,
                    )

        return guard

    # =================================================================== state
    def _attempts(self, analysis_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM speech_verifications WHERE analysis_id = ? "
                "ORDER BY id DESC LIMIT 20",
                (analysis_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _attempt_view(attempt: dict[str, Any], *, evidence: bool) -> dict[str, Any]:
        summary = json.loads(attempt.get("summary_json") or "{}")
        inputs = json.loads(attempt.get("inputs_json") or "{}")
        status = attempt["status"]
        result = attempt.get("result") if status == "completed" else status
        view = {
            "verification_id": attempt["verification_id"],
            "job_id": attempt["job_id"],
            "status": status,
            "result": result,
            "label": policy.STATUSES.get(result or "", result),
            "summary": summary.get("summary") or attempt.get("message"),
            "message": attempt.get("message"),
            "scenario": attempt["scenario"],
            "created_at": attempt["created_at"],
            "finished_at": attempt["finished_at"],
            "algorithm_version": attempt["algorithm_version"],
            "model": attempt.get("model"),
            "runtime": attempt.get("runtime"),
            "counts": summary.get("counts"),
            "windows": summary.get("windows") or [],
            "reference": inputs.get("reference"),
            "overall_median_s": summary.get("overall_median_s"),
            "rules": summary.get("rules"),
            "performance": summary.get("performance"),
        }
        if evidence:
            try:
                view["evidence"] = json.loads(attempt.get("evidence_json") or "null")
            except ValueError:
                view["evidence"] = None
        return view

    def view(self, row: dict[str, Any], *, detail: bool) -> dict[str, Any]:
        """The Advanced Speech Verification section of an analysis view.

        ``detail`` (one result opened on its own) adds availability,
        eligibility (reads the subtitle files) and the dialogue evidence.
        """
        attempts = self._attempts(row["analysis_id"]) if row.get("method") == "audio" else []
        sticky = self.mismatch(row)
        completed = [a for a in attempts if a["status"] == "completed"]
        current = completed[0] if completed else None
        stale = self._stale(row, current) if current is not None and sticky is None else None
        effective = "not_evaluated"
        if sticky is not None:
            effective = "mismatch"
        elif current is not None and not stale:
            effective = current["result"]
        out: dict[str, Any] = {
            "result": effective,
            "label": policy.STATUSES[effective],
            "blocks": sticky is not None,
            "blocked_reason": policy.blocked_reason(sticky) if sticky else None,
            "inherited": bool(sticky) and sticky["analysis_id"] != row["analysis_id"],
            "latest": self._attempt_view(current, evidence=detail) if current else None,
            "last_attempt": self._attempt_view(attempts[0], evidence=False) if attempts else None,
            "stale_reason": stale,
        }
        if detail:
            with self.db.connect() as conn:
                job = self._active_job(conn, row["analysis_id"])
            out["active_job"] = (
                {"id": job["id"], "status": job["status"], "progress": job["current_item"]}
                if job
                else None
            )
            out["availability"] = self.status()
            out["eligibility"] = self.eligibility(row)
        return out

    def _stale(self, row: dict[str, Any], attempt: dict[str, Any] | None) -> str | None:
        """Why a completed (non-mismatch) result no longer describes this candidate."""
        if attempt is None:
            return None
        inputs = json.loads(attempt.get("inputs_json") or "{}")
        if inputs.get("candidate_sha256") != row.get("candidate_sha256"):
            return "The synchronized version changed since the verification"
        reference = inputs.get("reference") or {}
        if reference.get("rel"):
            try:
                root = self.config.root(row["library_key"])
                current = sha256(read_library_file(safe_join(root.path, reference["rel"])))
            except (OSError, PathRejected, TimingError, KeyError):
                return "The English reference is no longer readable"
            if current != reference.get("sha256"):
                return "The English reference changed since the verification; run it again"
        return None

    # ============================================================ eligibility
    def eligibility(self, row: dict[str, Any], *, reference: str | None = None) -> dict[str, Any]:
        """Whether this analysis can be verified, which way, and with which references."""
        out: dict[str, Any] = {
            "eligible": False,
            "state": "ineligible",
            "reason": None,
            "scenario": None,
            "references": [],
            "default_reference": None,
        }

        def stop(state: str, reason: str) -> dict[str, Any]:
            out.update(state=state, reason=reason)
            return out

        if row.get("method") != "audio":
            return stop(
                "unsupported",
                "Advanced speech verification checks video-audio analyses only; reference-"
                "subtitle synchronization is unchanged",
            )
        if row.get("outcome") != "candidate":
            return stop(
                "ineligible",
                "Only a globally accepted synchronization candidate can be verified; advanced "
                "verification never recovers a rejected result",
            )
        if row.get("status") == policy.BLOCKED:
            return stop("completed", "A potential textual timing mismatch was already found")
        if row.get("status") != "finished":
            return stop("ineligible", f"The analysis is {row.get('status')}")
        if float(row.get("expires_at") or 0) < time.time():
            return stop("ineligible", "The analysis has expired; analyze the subtitle again")
        result = json.loads(row.get("result_json") or "{}")
        if not result.get("speech_profile"):
            return stop(
                "ineligible",
                "This analysis was made before Advanced Speech Verification existed; analyze "
                "the subtitle again to use it",
            )
        reference_json = json.loads(row.get("reference_json") or "{}")
        stream = reference_json.get("stream") or {}
        language = stream.get("language")
        if not language or str(language).lower() in ("und", "unknown", "mis", "zxx", "mul"):
            return stop(
                "unsupported",
                "The language of the analyzed audio stream is not recorded in the video, so it "
                "cannot be established as English",
            )
        if not _english_tag(language):
            return stop(
                "unsupported",
                f"The analyzed audio stream is tagged “{language}”; speech verification supports "
                "English audio only (Portuguese speech recognition is not validated)",
            )
        if stream.get("title") and engine.descriptive_title(str(stream["title"])):
            return stop(
                "unsupported", "The analyzed audio stream is a commentary or description track"
            )
        item = self.inventory.item_by_key(row["library_key"], row["item_key"])
        if item is None:
            return stop("ineligible", "The media item is no longer in the library; rescan it")
        target = next(
            (s for s in item.get("external") or [] if s["filename"] == row["filename"]), None
        )
        if target is None:
            return stop("ineligible", "The subtitle is no longer listed for this item; rescan it")
        if target.get("is_english"):
            out["scenario"] = "direct"
        elif target.get("is_brazilian_portuguese"):
            out["scenario"] = "indirect"
            refs = self._references(row, item)
            out["references"] = [{k: v for k, v in r.items() if k != "_entries"} for r in refs]
            eligible = [r for r in refs if r["eligible"]]
            preferred = [r for r in eligible if r["translation_source"]]
            if len(preferred) == 1:
                out["default_reference"] = preferred[0]["filename"]
            elif len(eligible) == 1:
                out["default_reference"] = eligible[0]["filename"]
            if not eligible:
                return stop(
                    "needs_reference",
                    "No English subtitle of this media has the PT-BR subtitle's timing cue for "
                    "cue, so its words cannot stand in for the PT-BR timing"
                    if refs
                    else "PT-BR subtitles are verified through an English subtitle of the same "
                    "media with the same timing; this item has none",
                )
            if reference is not None and reference not in {r["filename"] for r in eligible}:
                return stop("needs_reference", "Choose one of the eligible English references")
        else:
            label = "Generic Portuguese" if target.get("is_generic_portuguese") else "this language"
            return stop(
                "unsupported",
                f"Speech verification supports English subtitles, and PT-BR subtitles through an "
                f"English reference; it does not support {label}",
            )
        out["eligible"] = True
        with self.db.connect() as conn:
            if self._active_job(conn, row["analysis_id"]) is not None:
                return stop("running", "Advanced verification of this result is queued or running")
        out["state"] = "available"
        return out

    def _references(self, row: dict[str, Any], item: dict[str, Any]) -> list[dict[str, Any]]:
        """English external subtitles of the item and their timing relation to the candidate."""
        try:
            _name, candidate = self.sync.candidate(row["analysis_id"])
            candidate_cues = relation.parse_cues(candidate)
        except Exception as exc:  # noqa: BLE001 - SyncError, TimingError
            return [
                {
                    "filename": None,
                    "eligible": False,
                    "reason": f"The synchronized copy cannot be read: {safe_error(exc)}",
                    "translation_source": False,
                }
            ]
        root = self.config.root(row["library_key"])
        source = self._translation_source(row, item)
        refs = []
        for sub in item.get("external") or []:
            name = sub["filename"]
            if name == row["filename"] or not sub.get("is_english"):
                continue
            if not name.lower().endswith(".srt"):
                continue
            rel = f"{item['rel_dir']}/{name}" if item["rel_dir"] else name
            attrs = {a.lower() for a in sub.get("attributes") or []}
            ref: dict[str, Any] = {
                "filename": name,
                "rel": rel,
                "variant": "forced"
                if "forced" in attrs
                else "sdh"
                if attrs & {"sdh", "hi", "cc"}
                else "standard",
                "eligible": False,
                "reason": None,
                "translation_source": False,
            }
            refs.append(ref)
            if ref["variant"] == "forced":
                ref["reason"] = "Forced subtitles cover only part of the dialogue"
                continue
            try:
                path = safe_join(root.path, rel, must_exist=False)
                st = os.stat(path)
                cache_key = (row["analysis_id"], rel, st.st_size, st.st_mtime_ns)
                cached = self._relations.get(cache_key)
                if cached is None:
                    data = read_library_file(path)
                    found = relation.relate(
                        relation.parse_cues(data),
                        candidate_cues,
                        analysis_offset_ms=int(row["offset_ms"]),
                        analysis_scale=float(row["scale"]),
                    )
                    cached = (found, sha256(data))
                    if len(self._relations) > 256:
                        self._relations.clear()
                    self._relations[cache_key] = cached
            except (OSError, PathRejected, TimingError) as exc:
                ref["reason"] = f"Not readable: {safe_error(exc)}"
                continue
            found, digest = cached
            ref.update(
                eligible=found.related,
                reason=found.reason,
                relation=found.to_dict(),
                sha256=digest,
                translation_source=source == (rel, digest),
                _entries=found.entries,
            )
        return refs

    def _translation_source(
        self, row: dict[str, Any], item: dict[str, Any]
    ) -> tuple[str, str] | None:
        """(rel, sha256) of the English file this application translated the target from."""
        try:
            root = self.config.root(row["library_key"])
            target = str(safe_join(root.path, row["subtitle_rel"], must_exist=False))
        except (PathRejected, KeyError):
            return None
        with self.db.connect() as conn:
            found = conn.execute(
                "SELECT i.source_path, i.source_sha256 FROM job_items i JOIN jobs j ON j.id = "
                "i.job_id WHERE j.type IN ('translate', 'batch_translate') AND i.status = 'done' "
                "AND i.output_path = ? ORDER BY i.id DESC LIMIT 1",
                (target,),
            ).fetchone()
        if found is None or not found["source_path"] or not found["source_sha256"]:
            return None
        source = Path(found["source_path"])
        try:
            rel = source.relative_to(root.path).as_posix()
        except ValueError:
            return None
        return rel, found["source_sha256"]

    # ================================================================ request
    def plan(self, analysis_id: str, reference: str | None) -> dict[str, Any]:
        """The (immediately confirmed) job plan of one verification."""
        from ..planning import PlanError

        status = self.status()
        if not status["enabled"]:
            raise PlanError(status["reason"])
        if not status["available"]:
            raise PlanError(f"Advanced Speech Verification is unavailable: {status.get('reason')}")
        from ..jobs.store import JobError

        row = self.sync.get_row(analysis_id)
        info = self.eligibility(row, reference=reference)
        if info["state"] == "running":
            raise JobError(info["reason"], status_code=409)
        if not info["eligible"] or info["state"] != "available":
            raise PlanError(info["reason"] or "This result cannot be verified")
        chosen: dict[str, Any] | None = None
        if info["scenario"] == "indirect":
            name = reference or info["default_reference"]
            if not name:
                raise PlanError("Choose the English reference subtitle")
            chosen = next(r for r in info["references"] if r["filename"] == name)
        elif reference is not None:
            raise PlanError("An English subtitle is verified directly, without a reference")
        repeat = self._repeat(row, chosen)
        if repeat:
            raise PlanError(repeat)
        label = f"{row['item_key']} · {row['filename']}"
        item = self.inventory.item_by_key(row["library_key"], row["item_key"])
        entry = {
            "seq": 0,
            "label": f"{item['rel_path']} · {row['filename']}" if item else label,
            "status": "VERIFY",
            "reason": "Ready to verify",
            "library": row["library_key"],
            "item_id": item["id"] if item else None,
            "item_key": row["item_key"],
            "source_kind": "library",
            "filename": row["filename"],
            "track": {
                "verify": {
                    "analysis_id": analysis_id,
                    "scenario": info["scenario"],
                    "reference": (
                        {
                            "filename": chosen["filename"],
                            "rel": chosen["rel"],
                            "sha256": chosen["sha256"],
                        }
                        if chosen
                        else None
                    ),
                }
            },
        }
        body = {
            "kind": "sync_verify",
            "library": row["library_key"],
            "subtitle": {"filename": row["filename"], "rel": row["subtitle_rel"]},
            "entries": [entry],
            "totals": {"verify": 1},
            "job_params": {"analysis_id": analysis_id, "scenario": info["scenario"]},
            "blockers": [],
            "warnings": [],
            "notes": [
                "Local processing: six 30-second audio samples are transcribed by whisper.cpp "
                "in the separate speech worker. No OpenAI or OpenSubtitles request is made.",
                "No library file is changed. Existing review and replacement rules stay in "
                "effect; a potential textual timing mismatch blocks replacement.",
            ],
            "executable": True,
        }
        return self.planner.store_plan("sync_verify", body)

    def _repeat(self, row: dict[str, Any], chosen: dict[str, Any] | None) -> str | None:
        """Why running again with the same inputs would only repeat a finished verification."""
        for attempt in self._attempts(row["analysis_id"]):
            if attempt["status"] != "completed" or attempt["result"] not in (
                "supported",
                "insufficient",
            ):
                continue
            if self._stale(row, attempt):
                continue
            ref = (json.loads(attempt["inputs_json"] or "{}").get("reference") or {}).get(
                "filename"
            )
            if ref == (chosen or {}).get("filename"):
                return "This result was already verified with these inputs"
        return None

    def guard(self, analysis_id: str) -> Callable[[Any], None]:
        """Checked inside the transaction that creates the verification job."""
        from ..jobs.store import JobError

        def check(conn: Any) -> None:
            other = self._active_job(conn)
            if other is not None:
                raise JobError(
                    f"Another advanced verification is queued or running (job #{other['id']}); "
                    "they run one at a time",
                    status_code=409,
                    job_id=other["id"],
                )
            apply = self._active_apply(conn, analysis_id)
            if apply is not None:
                raise JobError(
                    f"An apply job for this result is {apply['status']} (job #{apply['id']}); "
                    "let it finish or cancel it first",
                    status_code=409,
                    job_id=apply["id"],
                )
            row = conn.execute(
                "SELECT status FROM sync_analyses WHERE analysis_id = ?", (analysis_id,)
            ).fetchone()
            if row is None or row["status"] != "finished":
                raise JobError("This result can no longer be verified", status_code=409)

        return check

    # ==================================================================== run
    def _insert_attempt(self, **fields: Any) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                f"INSERT INTO speech_verifications({', '.join(fields)}) "
                f"VALUES ({','.join('?' * len(fields))})",
                list(fields.values()),
            )

    def _finish_attempt(self, verification_id: str, **fields: Any) -> None:
        for key in ("inputs_json", "summary_json", "evidence_json"):
            if key in fields and fields[key] is not None and not isinstance(fields[key], str):
                fields[key] = json.dumps(fields[key])
        if fields.get("message"):
            fields["message"] = safe_message(fields["message"], 1000)
        fields.setdefault("finished_at", time.time())
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE speech_verifications SET {', '.join(f'{k} = ?' for k in fields)} "
                "WHERE verification_id = ? AND status = 'running'",
                [*fields.values(), verification_id],
            )
            if fields.get("status") == "completed" and fields.get("result") == "mismatch":
                self._block(conn, verification_id)

    def _block(self, conn: Any, verification_id: str) -> None:
        """Give every finished analysis of the blocked candidate the ``blocked`` status."""
        found = conn.execute(
            "SELECT candidate_key, analysis_id FROM speech_verifications WHERE verification_id = ?",
            (verification_id,),
        ).fetchone()
        source = conn.execute(
            "SELECT library_key, candidate_sha256 FROM sync_analyses WHERE analysis_id = ?",
            (found["analysis_id"],),
        ).fetchone()
        if source is None:
            return
        rows = conn.execute(
            "SELECT * FROM sync_analyses WHERE library_key = ? AND candidate_sha256 = ? "
            "AND status = 'finished'",
            (source["library_key"], source["candidate_sha256"]),
        ).fetchall()
        for other in rows:
            if policy.candidate_key(dict(other)) == found["candidate_key"]:
                conn.execute(
                    "UPDATE sync_analyses SET status = ?, message = ? WHERE analysis_id = ? "
                    "AND status = 'finished'",
                    (
                        policy.BLOCKED,
                        "Potential textual timing mismatch (Advanced Speech Verification)",
                        other["analysis_id"],
                    ),
                )

    def run(self, ctx: Any, job_item: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
        """One verification (the job's only item). Raises ``JobStop`` after recording a stop."""
        from ..jobs import store as js

        track = json.loads(job_item["track_json"]) if job_item.get("track_json") else {}
        params = (track or {}).get("verify") or {}
        analysis_id = params.get("analysis_id")
        row = self.sync._row(analysis_id) if isinstance(analysis_id, str) else None
        if row is None:
            return js.ITEM_FAILED, "The analysis is no longer recorded", {}
        # The creation guards again: a retried or resumed job did not pass them.
        with self.db.connect() as conn:
            other = conn.execute(
                "SELECT id FROM jobs WHERE type = 'sync_verify' AND id != ? "
                f"AND status IN ({','.join('?' * len(ACTIVE_JOB_STATUSES))}) "
                "AND json_extract(params_json, '$.job.analysis_id') = ? LIMIT 1",
                (ctx.job_id, *ACTIVE_JOB_STATUSES, analysis_id),
            ).fetchone()
            applying = self._active_apply(conn, analysis_id)
        if other is not None:
            return js.ITEM_FAILED, "Another verification of this result is queued or running", {}
        if applying is not None:
            return js.ITEM_FAILED, "An apply job for this result is not finished", {}
        verification_id = uuid.uuid4().hex
        reference_json = json.loads(row["reference_json"] or "{}")
        inputs: dict[str, Any] = {
            "analysis_id": analysis_id,
            "target_sha256": row["target_sha256"],
            "candidate_sha256": row["candidate_sha256"],
            "offset_ms": row["offset_ms"],
            "scale": row["scale"],
            "video": reference_json.get("video"),
            "stream": reference_json.get("stream"),
            "reference": None,
            "algorithm_version": matching.ALGORITHM_VERSION,
            "rules": {
                "exclusive_words": matching.PRODUCT.exclusive_words,
                "strip_speaker_labels": matching.PRODUCT.strip_speaker_labels,
                "absolute_check": matching.PRODUCT.absolute_check,
            },
        }
        self._insert_attempt(
            verification_id=verification_id,
            analysis_id=analysis_id,
            job_id=ctx.job_id,
            library_key=row["library_key"],
            item_key=row["item_key"],
            subtitle_rel=row["subtitle_rel"],
            candidate_key=policy.candidate_key(row) or "",
            scenario=params.get("scenario") or "direct",
            status="running",
            inputs_json=json.dumps(inputs),
            algorithm_version=matching.ALGORITHM_VERSION,
            created_at=time.time(),
        )
        label = job_item["label"]

        def fail(message: str) -> tuple[str, str, dict[str, Any]]:
            self._finish_attempt(
                verification_id, status="failed", message=message, inputs_json=inputs
            )
            return js.ITEM_FAILED, message, {"verification_id": verification_id}

        def complete(result: str, summary: dict[str, Any], evidence: Any = None):
            self._finish_attempt(
                verification_id,
                status="completed",
                result=result,
                message=summary.get("summary"),
                inputs_json=inputs,
                summary_json=summary,
                evidence_json=evidence,
                model=summary.get("model"),
                runtime=summary.get("runtime"),
            )
            text = f"{policy.STATUSES[result]}: {summary.get('summary') or ''}".strip(": ")
            return js.ITEM_DONE, text, {"verification_id": verification_id, "result": result}

        request_id: str | None = None
        media_fd: int | None = None
        try:
            # ---- the analysis must still be the one the user asked about
            # (Any localized tier qualifies: a localized mismatch is verified for
            # diagnosis only and stays blocked whatever the result.)
            if row["status"] != "finished" or row["outcome"] != "candidate":
                return fail(f"The analysis is {row['status']}; it can no longer be verified")
            if float(row["expires_at"]) < time.time():
                return fail("The analysis has expired; analyze the subtitle again")
            why = self.sync._candidate_blocker(row)
            if why:
                return fail(why)
            current = self.sync._current_state(row)
            if current.get("changed") is not False:
                return fail(current.get("reason") or "The subtitle cannot be checked")
            why = self.sync._reference_changed(row["library_key"], reference_json)
            if why:
                return fail(why)
            info = self.eligibility(row, reference=(params.get("reference") or {}).get("filename"))
            if info["state"] == "unsupported" or info["state"] == "needs_reference":
                return complete(
                    "unsupported", {"summary": info["reason"], "scenario": info["scenario"]}
                )
            if not info["eligible"]:
                return fail(info["reason"] or "This result can no longer be verified")
            if not self.runtime.status()["available"]:
                return fail(
                    "Advanced Speech Verification is unavailable: "
                    + str(self.runtime.status().get("reason"))
                )

            # ---- the lines to listen for, on the candidate's timeline
            _name, candidate = self.sync.candidate(analysis_id)
            if params.get("scenario") == "indirect":
                wanted = params.get("reference") or {}
                refs = self._references(
                    row, self.inventory.item_by_key(row["library_key"], row["item_key"])
                )
                ref = next((r for r in refs if r.get("filename") == wanted.get("filename")), None)
                if ref is None or not ref.get("eligible"):
                    return complete(
                        "unsupported",
                        {
                            "summary": (ref or {}).get("reason")
                            or "The English reference is no longer available",
                            "scenario": "indirect",
                        },
                    )
                if ref["sha256"] != wanted.get("sha256"):
                    return fail("The English reference changed after the verification was started")
                inputs["reference"] = {
                    "filename": ref["filename"],
                    "rel": ref["rel"],
                    "sha256": ref["sha256"],
                    "relation": ref["relation"],
                    "translation_source": ref["translation_source"],
                }
                entries = ref["_entries"]
            else:
                entries = [
                    Entry(index=i + 1, start_ms=c.start, end_ms=c.end, text=c.text)
                    for i, c in enumerate(relation.parse_cues(candidate))
                    if c.text.strip()
                ]
            result = json.loads(row["result_json"] or "{}")
            try:
                speech = decode_profile(result.get("speech_profile"))
            except ProfileError as exc:
                return fail(f"{exc}; analyze the subtitle again")
            windows = select_windows(entries, speech)
            del speech
            if not windows:
                return complete(
                    "insufficient",
                    {
                        "summary": "No 30-second sample fits the subtitle's dialogue",
                        "scenario": params.get("scenario"),
                        "counts": {"windows": 0, "usable": 0, "matches": 0},
                    },
                )

            # ---- cut the samples (only these parts of the selected audio stream)
            root = self.config.root(row["library_key"])
            video = reference_json["video"]
            media_fd, st = engine.open_media(root.path, video["rel"])
            if not engine.same_file(video, st):
                return fail("The video changed since the analysis; analyze again")
            probed = engine.probe_media(media_fd)
            wanted_stream = reference_json["stream"]
            chosen = next(
                (a for a in probed["audio"] if a["index"] == wanted_stream["index"]), None
            )
            if chosen is None or any(
                chosen.get(k) != wanted_stream.get(k)
                for k in ("stream_index", "codec", "channels", "language")
            ):
                return fail("The audio stream differs from the analyzed one; analyze again")
            request = self.runtime.new_request()
            request_id = request.name
            files = []
            started = time.monotonic()
            # ST_SPEECH_TIMEOUT_SECONDS bounds the whole verification: cutting and recognition.
            deadline = started + self.config.speech.timeout_seconds
            wav_bytes = 0
            for number, window in enumerate(windows):
                ctx.check_control()
                left = deadline - time.monotonic()
                if left <= 1:
                    return fail("The verification ran out of time while cutting the audio samples")
                ctx.progress(
                    force=True,
                    current_item=f"{label} — cutting audio sample {number + 1} of {len(windows)}",
                )
                name = f"w{number}.wav"
                wav_bytes += extract_window(
                    media_fd,
                    int(wanted_stream["index"]),
                    window.start_ms,
                    window.duration_ms,
                    request / name,
                    should_stop=ctx.stopped,
                    timeout=min(EXTRACT_TIMEOUT_SECONDS, left),
                    env=engine._child_env(None),
                )
                files.append(name)
            os.close(media_fd)
            media_fd = None
            extract_seconds = round(time.monotonic() - started, 2)

            # ---- transcribe in the speech worker
            self.runtime.submit(request, files)
            remaining = deadline - time.monotonic()
            if remaining <= 1:
                return fail("The verification ran out of time while cutting the audio samples")
            where, done = self.runtime.wait(
                request_id,
                timeout=remaining,
                should_stop=ctx.stopped,
                on_progress=lambda current, total: ctx.progress(
                    force=True,
                    current_item=f"{label} — analyzing audio sample {current} of {total}",
                ),
            )
            if done.get("status") == "cancelled":
                raise SpeechStopped("The speech worker stopped the verification")
            if done.get("status") != "completed":
                return fail(safe_message(str(done.get("error") or "The speech worker failed"), 400))
            model = done.get("model") or {}
            if model.get("sha256") != policy_model_sha() or not model.get("verified"):
                return fail("The speech worker did not use the pinned, verified model")
            outcomes = done.get("windows") or []
            if len(outcomes) != len(windows) or any(o.get("status") != "ok" for o in outcomes):
                bad = next((o for o in outcomes if o.get("status") != "ok"), {})
                return fail(
                    "An audio sample could not be transcribed: "
                    + safe_message(str(bad.get("error") or "missing output"), 300)
                )

            # ---- match and judge
            per_window: list[list[matching.Match]] = []
            word_counts: list[int] = []
            for window, outcome in zip(windows, outcomes, strict=True):
                data = self.runtime.read_output(where, str(outcome.get("output")))
                try:
                    words = matching.words_from_json(data, base_ms=window.start_ms)
                except matching.TranscriptError as exc:
                    return fail(f"The transcript of an audio sample cannot be read: {exc}")
                word_counts.append(len(words))
                per_window.append(
                    matching.match_window(words, entries, window.start_ms, window.end_ms)
                )
            verdict = matching.judge(per_window)
            runtime = done.get("runtime") or {}
            summary = self._summary(
                verdict,
                windows,
                entries,
                word_counts,
                outcomes,
                scenario=params.get("scenario") or "direct",
            )
            summary["model"] = f"{model.get('name')} sha256:{model.get('sha256')}"
            summary["runtime"] = (
                f"whisper.cpp {runtime.get('version')} ({runtime.get('commit')}), "
                f"{runtime.get('threads')} threads, CPU"
            )
            summary["performance"] = {
                "extract_seconds": extract_seconds,
                "inference_seconds": done.get("seconds"),
                "audio_seconds": round(len(windows) * WINDOW_SECONDS, 1),
                "sample_bytes": wav_bytes,
            }
            return complete(verdict.status, summary, self._evidence(verdict, windows))
        except SpeechStopped:
            if not ctx.stopped():  # the worker stopped on its own (restarted, shut down)
                return fail("The speech worker stopped before the verification finished")
            self._finish_attempt(
                verification_id, status="cancelled", message="The verification was stopped"
            )
            ctx.check_control()  # raises the JobStop that stopped it
            raise
        except BaseException as exc:
            from ..engine.translation import JobStop

            if isinstance(exc, JobStop):
                self._finish_attempt(
                    verification_id, status="cancelled", message="The verification was stopped"
                )
                raise
            if isinstance(exc, (SpeechError, engine.MediaError, OSError, PathRejected)):
                return fail(
                    safe_error(exc) if isinstance(exc, OSError) else safe_message(str(exc), 400)
                )
            self._finish_attempt(
                verification_id, status="failed", message=f"Verification failed: {safe_error(exc)}"
            )
            raise
        finally:
            if media_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(media_fd)
            if request_id is not None:
                self.runtime.cancel(request_id)
                self.runtime.remove(request_id)

    @staticmethod
    def _summary(
        verdict: matching.Verdict,
        windows: list[Any],
        entries: list[Entry],
        word_counts: list[int],
        outcomes: list[dict[str, Any]],
        *,
        scenario: str,
    ) -> dict[str, Any]:
        rows = []
        for number, (window, result, words, outcome) in enumerate(
            zip(windows, verdict.windows, word_counts, outcomes, strict=True)
        ):
            lines = sum(
                1
                for e in entries
                if window.start_ms <= e.start_ms < window.end_ms and matching.matchable(e.text)
            )
            if result.usable and result.inconsistent:
                state, note = (
                    "mismatch",
                    (
                        f"Matched lines here are {abs(result.deviation_s or 0):.1f} s "
                        f"{'later' if (result.deviation_s or 0) > 0 else 'earlier'} than elsewhere"
                    ),
                )
            elif result.usable:
                state, note = "consistent", "Matched lines follow the subtitle's timing"
            elif words == 0:
                state, note = "insufficient", "No recognizable dialogue in this sample"
            elif lines < matching.MIN_WINDOW_MATCHES:
                state, note = "insufficient", "Too few subtitle lines to match in this sample"
            else:
                state, note = (
                    "insufficient",
                    (f"Only {len(result.matches)} of {lines} lines matched the recognized words"),
                )
            if not window.qualified and state != "mismatch":
                note += " (little detected speech near this point)"
            rows.append(
                {
                    "index": number + 1,
                    **window.to_dict(),
                    "state": state,
                    "note": note,
                    "lines_in_window": lines,
                    "matches": len(result.matches),
                    "exact": sum(1 for m in result.matches if m.exact),
                    "words": words,
                    "usable": result.usable,
                    "median_s": result.median_s,
                    "deviation_s": result.deviation_s,
                    "seconds": outcome.get("seconds"),
                }
            )
        return {
            "status": verdict.status,
            "label": policy.STATUSES[verdict.status],
            "summary": verdict.reason,
            "scenario": scenario,
            "counts": {
                "windows": len(windows),
                "usable": verdict.usable,
                "matches": verdict.matches,
                "mismatched_windows": sum(1 for r in rows if r["state"] == "mismatch"),
                "insufficient_windows": sum(1 for r in rows if r["state"] == "insufficient"),
            },
            "overall_median_s": None
            if verdict.overall_median_s is None
            else round(verdict.overall_median_s, 2),
            "windows": rows,
            "rules": {
                "min_similarity": matching.MIN_SIMILARITY,
                "horizon_seconds": matching.HORIZON_MS / 1000,
                "min_matches": matching.MIN_MATCHES,
                "min_usable": matching.MIN_USABLE,
                "min_usable_supported": matching.MIN_USABLE_SUPPORTED,
                "min_window_matches": matching.MIN_WINDOW_MATCHES,
                "max_deviation_seconds": matching.MAX_DEVIATION_S,
            },
        }

    @staticmethod
    def _evidence(verdict: matching.Verdict, windows: list[Any]) -> list[dict[str, Any]]:
        """A few matched lines per sample (bounded; removed with the analysis)."""
        out = []
        for number, (window, result) in enumerate(zip(windows, verdict.windows, strict=True)):
            lines = [
                {
                    "cue": m.entry.index,
                    "subtitle": _clip(m.entry.text),
                    "heard": _clip(m.heard),
                    "expected_ms": m.entry.start_ms,
                    "heard_ms": int(round(m.heard_ms)),
                    "diff_s": m.diff_s,
                    "similarity": m.ratio,
                }
                for m in result.matches[:EVIDENCE_LINES_PER_WINDOW]
            ]
            out.append({"index": number + 1, "start_ms": window.start_ms, "lines": lines})
        return out

    # ============================================================ maintenance
    def recover_after_restart(self) -> int:
        """Verifications left running by a stopped process never become results."""
        with self.db.transaction() as conn:
            count = conn.execute(
                "UPDATE speech_verifications SET status = 'failed', finished_at = ?, message = "
                "'The application stopped during the verification' WHERE status = 'running'",
                (time.time(),),
            ).rowcount
        with contextlib.suppress(OSError):
            self.runtime.reset()
        return count

    def cleanup(self) -> int:
        """Drop the dialogue evidence of analyses that were discarded, applied long ago or expired.

        The verdicts themselves (counts, timings, candidate identity; no
        dialogue) are kept: a mismatch keeps blocking its candidate.
        """
        now = time.time()
        with self.db.transaction() as conn:
            cleared = conn.execute(
                "UPDATE speech_verifications SET evidence_json = NULL WHERE evidence_json IS NOT "
                "NULL AND analysis_id NOT IN (SELECT analysis_id FROM sync_analyses WHERE status "
                "IN ('finished', 'blocked', 'applied', 'running') AND expires_at >= ?)",
                (now,),
            ).rowcount
            # Attempts that block nothing are history only: kept for RECORD_DAYS.
            conn.execute(
                "DELETE FROM speech_verifications WHERE NOT (status = 'completed' AND result = "
                "'mismatch') AND status != 'running' AND COALESCE(finished_at, created_at) < ? "
                "AND analysis_id NOT IN (SELECT analysis_id FROM sync_analyses WHERE status "
                "IN ('finished', 'blocked', 'applied', 'running') AND expires_at >= ?)",
                (now - RECORD_DAYS * 86400, now),
            )
        return cleared


def policy_model_sha() -> str:
    from .worker import MODEL_SHA256

    return MODEL_SHA256
