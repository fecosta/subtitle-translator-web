"""Read-only execution plans for translation and extraction.

A plan is computed from a fresh read of every affected directory (not from
the possibly stale inventory), uses the CLI's dry-run estimates and naming,
and is stored immutably with a content hash. Executing a plan requires the
client to echo that hash, so what runs is exactly what was shown.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Any

from subtranslate.checkpoint import compute_source_hash
from subtranslate.exceptions import SubtitleError
from subtranslate.naming import default_output_path

from .config import AppConfig
from .db import Database
from .engine import pricing
from .engine.coverage import DISCOVERY_STATUSES, REVIEW_STATUSES, Effective, is_brazilian_target
from .engine.decisions import (
    EXTRACTION_LANGUAGES,
    ExtractionStatus,
    ScanStatus,
    extraction_decisions_for,
    item_coverage,
    policy_decision,
    translation_decision,
)
from .engine.language import INCONCLUSIVE, MISMATCH, language_name
from .engine.library import ProbeCache, embedded_to_dict, probe_item_videos, read_directory
from .engine.translation import dry_run, make_settings
from .inventory import Inventory
from .paths import PathRejected, assert_regular_file, relative_to_root, safe_join
from .sanitize import safe_message
from .storage import StorageMonitor
from .verification import VerificationError

# Version 2: translation plans carry the effective-coverage policy. Paid plans
# of an earlier version are refused at confirmation time.
PLAN_VERSION = 2
_ABSOLUTE_KEYS = ("source_path", "output_path", "video_path")
# Fresh ffprobe runs allowed while building one batch plan; items beyond it
# are reported as "discovery incomplete" instead of being probed in-request.
PLAN_PROBE_LIMIT = 25


def _coverage_view(coverage: dict[str, Any], *, full: bool) -> dict[str, Any]:
    keys = ["status", "action", "reason"]
    if full:
        keys += [
            "pt_br_external",
            "pt_br_embedded",
            "pt_br_specialized",
            "generic_pt",
            "en_external",
            "en_embedded",
            "evidence",
            "notes",
            "videos",
        ]
    return {key: coverage[key] for key in keys}


class PlanError(Exception):
    """A plan cannot be built from the request (client error)."""


def _canonical(body: dict[str, Any]) -> str:
    return json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def budget_verdict(total_cost: float | None, budget: float | None) -> str | None:
    """CLI batch ceiling semantics; returns a blocker message or ``None``."""
    if budget is None:
        return None
    if total_cost is None:
        return "Cost ceiling requested but model pricing is unknown."
    if total_cost > budget:
        return f"Estimated cost ${total_cost:.4f} exceeds ceiling ${budget:.4f}."
    return None


def public_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Plan view for the browser (no absolute container paths)."""
    body = json.loads(json.dumps(plan["body"]))
    for entry in body.get("entries", []):
        for key in _ABSOLUTE_KEYS:
            entry.pop(key, None)
    return {
        "id": plan["id"],
        "kind": plan["kind"],
        "plan_hash": plan["plan_hash"],
        "created_at": plan["created_at"],
        "expires_at": plan["expires_at"],
        "expired": plan["expires_at"] < time.time(),
        "consumed_job_id": plan["consumed_job_id"],
        **body,
    }


class Planner:
    def __init__(
        self,
        db: Database,
        config: AppConfig,
        storage: StorageMonitor,
        inventory: Inventory,
        probe_cache: ProbeCache,
    ) -> None:
        self.db = db
        self.config = config
        self.storage = storage
        self.inventory = inventory
        self.probe_cache = probe_cache

    # ---------------------------------------------------------------- storage
    def _store(self, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        body = {"version": PLAN_VERSION, **body}
        plan_hash = hashlib.sha256(_canonical(body).encode()).hexdigest()
        created = time.time()
        expires = created + self.config.plan_ttl_seconds
        with self.db.transaction() as conn:
            plan_id = conn.execute(
                "INSERT INTO plans(kind, created_at, expires_at, plan_hash, body_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (kind, created, expires, plan_hash, _canonical(body)),
            ).lastrowid
        return self.get(plan_id)  # type: ignore[return-value]

    def store_plan(self, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        """Store an immutable plan built by another planner (timing, restore, provider)."""
        return self._store(kind, body)

    def get(self, plan_id: int) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "kind": row["kind"],
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "plan_hash": row["plan_hash"],
            "consumed_job_id": row["consumed_job_id"],
            "body": json.loads(row["body_json"]),
        }

    # --------------------------------------------------------------- helpers
    def _settings(self, model: str, source_lang: str, target_lang: str, batch_size: int):
        if not pricing.model_allowed(model, self.config.extra_models):
            raise PlanError(f"Model is not supported: {model}")
        try:
            source_lang = pricing.validate_language(source_lang)
            target_lang = pricing.validate_language(target_lang)
        except ValueError as exc:
            raise PlanError(str(exc)) from exc
        if not 1 <= int(batch_size) <= pricing.MAX_BATCH_SIZE:
            raise PlanError(f"Batch size must be between 1 and {pricing.MAX_BATCH_SIZE}")
        return make_settings(
            model=model,
            source_lang=source_lang,
            target_lang=target_lang,
            batch_size=int(batch_size),
        )

    @staticmethod
    def _budget(value: Any) -> float | None:
        if value is None or value == "":
            return None
        try:
            budget = float(value)
        except (TypeError, ValueError) as exc:
            raise PlanError("Budget must be a number") from exc
        if budget <= 0 or budget > 10_000:
            raise PlanError("Budget must be greater than 0 and at most 10000 USD")
        return round(budget, 4)

    def _dry_run_entry(self, entry: dict[str, Any], source: Path, settings: Any) -> None:
        try:
            info = dry_run(source, settings)
        except (SubtitleError, OSError) as exc:
            entry["status"] = ScanStatus.ERROR
            entry["reason"] = safe_message(f"Invalid SRT: {exc}", 500)
            return
        entry.update(
            entries=info.total_entries,
            batches=info.batch_count,
            est_input_tokens=info.estimated_input_tokens,
            est_output_tokens=info.estimated_output_tokens,
            est_cost_usd=info.estimated_cost_usd,
            source_sha256=compute_source_hash(source),
        )

    @staticmethod
    def _totals(entries: list[dict[str, Any]]) -> dict[str, Any]:
        eligible = [e for e in entries if e["status"] == ScanStatus.TRANSLATE]
        cost: float | None = 0.0
        for entry in eligible:
            if entry.get("est_cost_usd") is None:
                cost = None
                break
            cost += entry["est_cost_usd"]  # type: ignore[operator]
        skipped = [e for e in entries if e["status"] == ScanStatus.SKIP]

        def coverage_in(statuses: Any) -> int:
            return sum(1 for e in skipped if (e.get("coverage") or {}).get("status") in statuses)

        return {
            "eligible": len(eligible),
            "skipped": len(skipped),
            # Why skipped items are not paid for (effective PT-BR coverage).
            "covered": coverage_in({Effective.PT_BR}),
            "review": coverage_in(REVIEW_STATUSES),
            "discovery": sum(
                1
                for e in skipped
                if e.get("policy_skip")
                and (e.get("coverage") or {}).get("status") in DISCOVERY_STATUSES
            ),
            "extract_first": coverage_in({Effective.NEEDS_EXTRACTION}),
            "excluded_by_coverage": sum(1 for e in skipped if e.get("policy_skip")),
            "language_mismatch": sum(1 for e in skipped if e.get("language_skip")),
            "language_unconfirmed": sum(
                1 for e in eligible if (e.get("language") or {}).get("status") == INCONCLUSIVE
            ),
            "ambiguous": sum(1 for e in entries if e["status"] == ScanStatus.AMBIGUOUS),
            "errors": sum(1 for e in entries if e["status"] == ScanStatus.ERROR),
            "entries": sum(e.get("entries", 0) for e in eligible),
            "batches": sum(e.get("batches", 0) for e in eligible),
            "est_input_tokens": sum(e.get("est_input_tokens", 0) for e in eligible),
            "est_output_tokens": sum(e.get("est_output_tokens", 0) for e in eligible),
            "est_cost_usd": cost,
        }

    def _require_storage(self) -> None:
        status = self.storage.check(force=True)
        if not status.ok:
            raise PlanError(f"Media storage is unavailable: {status.message}")

    # ------------------------------------------------------ language check
    def _check_source_language(self, entry: dict[str, Any], source: Path, declared: str) -> None:
        """Verify the bytes a paid translation would send (never authorizes spending).

        Confident mismatch → the entry is skipped (no override exists for it).
        Inconclusive or unreadable → the entry stays eligible but is listed for
        explicit confirmation (``language_review``). The SHA-256 of the verified
        bytes is recorded and compared again at execution time.
        """
        try:
            checked = self.inventory.verifications.check_file(
                source, declared, item_key=entry.get("item_key")
            )
        except VerificationError as exc:
            entry["language"] = {
                "status": INCONCLUSIVE,
                "declared": declared,
                "detected": None,
                "reason": safe_message(str(exc), 300),
            }
            return
        verdict = checked.verdict
        entry["language"] = {
            "status": verdict.status,
            "declared": declared,
            "detected": verdict.detected,
            "detected_name": language_name(verdict.detected) if verdict.detected else None,
            "confidence": verdict.confidence,
            "reason": verdict.reason,
            "sha256": checked.sha256,
        }
        if verdict.status == MISMATCH:
            entry["status"] = ScanStatus.SKIP
            entry["reason"] = (
                f"Language mismatch: this subtitle is declared {language_name(declared)} but its "
                f"text is {language_name(verdict.detected)}; it is not used as a translation source"
            )
            entry["language_skip"] = True

    @staticmethod
    def _language_review(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
        pending = [
            {
                "label": e["label"],
                "reason": e["language"]["reason"],
                "detected": e["language"].get("detected"),
            }
            for e in entries
            if e["status"] == ScanStatus.TRANSLATE
            and (e.get("language") or {}).get("status") == INCONCLUSIVE
        ]
        if not pending:
            return None
        return {
            "count": len(pending),
            "files": pending[:20],
            "statement": (
                "The language of the subtitle(s) to be translated could not be confirmed. "
                "Translating a file in another language wastes the cost shown."
            ),
        }

    # ------------------------------------------------------- single file plan
    def single_translation(
        self,
        *,
        source: dict[str, Any],
        model: str,
        source_lang: str,
        target_lang: str,
        batch_size: int,
        destination: str,
        budget_usd: Any,
        override_existing: bool = False,
    ) -> dict[str, Any]:
        settings = self._settings(model, source_lang, target_lang, batch_size)
        budget = self._budget(budget_usd)
        if destination not in ("alongside", "download_only"):
            raise PlanError("Destination must be 'alongside' or 'download_only'")
        coverage: dict[str, Any] | None = None
        notes: list[str] = []

        entry: dict[str, Any] = {
            "seq": 0,
            "entries": 0,
            "batches": 0,
            "est_input_tokens": 0,
            "est_output_tokens": 0,
            "est_cost_usd": None,
        }
        if source.get("type") == "upload":
            upload = self._upload(str(source.get("upload_id", "")))
            src = Path(upload["stored_path"])
            entry.update(
                label=upload["original_name"],
                source_kind="upload",
                source_path=str(src),
                source_rel=upload["original_name"],
                upload_id=upload["id"],
            )
            destination = "download_only"
            out_name = default_output_path(Path(upload["original_name"]), target_lang).name
            notes.append(
                "Uploaded subtitle: it is not associated with a library video, so existing "
                "subtitle coverage is not evaluated."
            )
        elif source.get("type") == "library":
            self._require_storage()
            src, item = self._library_srt(source)
            root = self.config.root(item["library"])
            entry.update(
                label=f"{item['rel_path']} · {src.name}",
                source_kind="library",
                source_path=str(src),
                source_rel=relative_to_root(src, root.path),
                library=item["library"],
                item_id=item["id"],
                item_key=item["item_key"],
            )
            try:
                out_name = default_output_path(src, target_lang).name
            except ValueError as exc:
                raise PlanError(str(exc)) from exc
            if is_brazilian_target(target_lang):
                coverage = self._item_coverage_now(src.parent, item["item_key"])
                entry["coverage"] = _coverage_view(coverage, full=True)
        else:
            raise PlanError("Source type must be 'library' or 'upload'")

        entry["status"], entry["reason"] = ScanStatus.TRANSLATE, "Ready to translate"
        if destination == "alongside":
            output = src.with_name(out_name)
            entry.update(
                output_mode="alongside",
                output_path=str(output),
                output_name=out_name,
                output_rel=relative_to_root(output, self.config.root(entry["library"]).path),
            )
            if output == src:
                entry["status"] = ScanStatus.ERROR
                entry["reason"] = "Output path cannot be the same as the input subtitle file."
            elif output.exists() or read_directory(src.parent).has_name(out_name):
                entry["status"] = ScanStatus.SKIP
                entry["reason"] = (
                    "Output file already exists. Existing subtitles are never overwritten; "
                    "choose 'Download only' to translate without saving next to the source."
                )
        else:
            output = self.config.outputs_dir / uuid.uuid4().hex / out_name
            entry.update(
                output_mode="app",
                output_path=str(output),
                output_name=out_name,
                output_rel=out_name,
            )

        override: dict[str, Any] | None = None
        override_available = False
        blocker = (coverage or {}).get("blocker")
        if blocker and entry["status"] == ScanStatus.TRANSLATE:
            if override_existing:
                # Explicit, per-operation retranslation. The approved evidence is
                # part of the immutable plan and is re-checked before execution.
                override = {
                    "status": blocker["status"],
                    "reason": blocker["reason"],
                    "evidence_keys": coverage["evidence_keys"],  # type: ignore[index]
                    "evidence": coverage["evidence"],  # type: ignore[index]
                }
                entry["reason"] = "Retranslation explicitly requested despite existing coverage"
            else:
                entry["status"] = ScanStatus.SKIP
                entry["reason"] = blocker["reason"]
                entry["policy_skip"] = True
                override_available = True

        if entry["status"] == ScanStatus.TRANSLATE:
            self._dry_run_entry(entry, src, settings)
        if entry["status"] == ScanStatus.TRANSLATE:
            # Library files and uploads alike: the bytes to be sent are verified against
            # the declared source language (uploads are never written to the cache table).
            self._check_source_language(entry, src, settings.source_lang)
            sha = (entry.get("language") or {}).get("sha256")
            if sha and entry.get("source_sha256") and sha != entry["source_sha256"]:
                entry["status"] = ScanStatus.ERROR
                entry["reason"] = "The subtitle changed while the plan was being created; try again"

        totals = self._totals([entry])
        blockers = []
        if entry["status"] != ScanStatus.TRANSLATE:
            blockers.append(entry["reason"])
        verdict = budget_verdict(totals["est_cost_usd"], budget)
        if verdict and not blockers:
            blockers.append(verdict)
        warnings = []
        if override is not None:
            warnings.append(
                f"Translation is normally unnecessary: {override['reason']}. This plan "
                "retranslates anyway because you asked for it; confirm the override explicitly."
            )
        if totals["est_cost_usd"] is None and entry["status"] == ScanStatus.TRANSLATE:
            warnings.append("Pricing for this model is unknown; cost cannot be estimated.")
        if not self.config.openai_configured:
            warnings.append(
                "OpenAI API key is not configured; the dry run works but translation cannot start."
            )
        body = {
            "kind": "translate",
            "settings": {
                "model": settings.model,
                "source_lang": settings.source_lang,
                "target_lang": settings.target_lang,
                "batch_size": settings.batch_size,
                "include_variants": False,
            },
            "pricing": pricing.pricing_for(settings.model),
            "budget_usd": budget,
            "destination": destination,
            "entries": [entry],
            "totals": totals,
            "blockers": blockers,
            "warnings": warnings,
            "notes": notes,
            "coverage_policy": coverage is not None,
            "override": override,
            "override_available": override_available,
            "language_review": self._language_review([entry]),
            "executable": not blockers,
        }
        return self._store("translate", body)

    def _item_coverage_now(self, directory: Path, item_key: str) -> dict[str, Any]:
        """Effective coverage from a fresh directory read and (cached or new) probes."""
        stem = item_key.rpartition("/")[2]
        try:
            state = read_directory(directory)
        except OSError as exc:
            raise PlanError(f"Folder is not accessible: {safe_message(str(exc), 300)}") from exc
        if stem not in state.videos:
            raise PlanError("Media item no longer present; rescan the library")
        probes = probe_item_videos(state.videos[stem], self.probe_cache, allow_probe=True)
        return item_coverage(state, stem, probes, self.inventory.verifications)

    def _upload(self, upload_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM uploads WHERE id = ?", (upload_id,)).fetchone()
        if row is None:
            raise PlanError("Upload not found")
        path = Path(row["stored_path"])
        if not path.is_relative_to(self.config.uploads_dir) or not path.is_file():
            raise PlanError("Uploaded file is no longer available")
        return dict(row)

    def _library_srt(self, source: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
        try:
            item_id = int(source.get("item_id"))
        except (TypeError, ValueError) as exc:
            raise PlanError("item_id is required") from exc
        item = self.inventory.get_item(item_id)
        if item is None:
            raise PlanError("Media item not found; rescan the library")
        filename = str(source.get("filename", ""))
        if filename not in {s["filename"] for s in item["external"]}:
            raise PlanError("Subtitle is not associated with this media item")
        root = self.config.root(item["library"])
        rel = f"{item['rel_dir']}/{filename}" if item["rel_dir"] else filename
        try:
            path = safe_join(root.path, rel)
            assert_regular_file(path)
        except (PathRejected, OSError) as exc:
            raise PlanError(f"Subtitle is not accessible: {exc}") from exc
        if path.suffix.lower() != ".srt":
            raise PlanError("Only SRT subtitles can be translated")
        return path, item

    # ------------------------------------------------------------ batch plan
    def _item_rows(self, library: str, item_ids: list[int] | None) -> list[Any]:
        try:
            self.config.root(library)
        except KeyError as exc:
            raise PlanError("Unknown library") from exc
        rows = self.inventory.get_rows(library, item_ids)
        if not rows:
            raise PlanError("No media items selected (scan the library first)")
        if len(rows) > 20_000:
            raise PlanError("Too many items for one plan")
        return rows

    def _grouped(self, library: str, rows: list[Any]):
        root = self.config.root(library)
        by_dir: dict[str, list[Any]] = defaultdict(list)
        for row in rows:
            by_dir[row["rel_dir"]].append(row)
        for rel_dir, dir_rows in sorted(by_dir.items()):
            try:
                directory = safe_join(root.path, rel_dir) if rel_dir else root.path
                state = read_directory(directory)
            except (PathRejected, OSError) as exc:
                yield rel_dir, None, dir_rows, safe_message(str(exc), 300)
                continue
            yield rel_dir, state, dir_rows, None

    def batch_translation(
        self,
        *,
        library: str,
        item_ids: list[int] | None,
        model: str,
        batch_size: int,
        include_variants: bool,
        budget_usd: Any,
        scope: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        settings = self._settings(
            model, pricing.DEFAULT_SOURCE_LANG, pricing.DEFAULT_TARGET_LANG, batch_size
        )
        budget = self._budget(budget_usd)
        self._require_storage()
        rows = self._item_rows(library, item_ids)
        root = self.config.root(library)
        entries: list[dict[str, Any]] = []
        probe_budget = PLAN_PROBE_LIMIT
        for _rel_dir, state, dir_rows, error in self._grouped(library, rows):
            for row in dir_rows:
                label = (
                    f"{row['rel_dir']}/{row['display_name']}"
                    if row["rel_dir"]
                    else row["display_name"]
                )
                stem = row["item_key"].rpartition("/")[2]
                entry: dict[str, Any] = {
                    "seq": len(entries),
                    "label": label,
                    "library": library,
                    "item_id": row["id"],
                    "item_key": row["item_key"],
                    "source_kind": "library",
                    "output_mode": "alongside",
                    "entries": 0,
                    "batches": 0,
                    "est_input_tokens": 0,
                    "est_output_tokens": 0,
                    "est_cost_usd": None,
                }
                if state is None or stem not in state.videos:
                    entry["status"] = ScanStatus.ERROR
                    entry["reason"] = error or "Media item no longer present; rescan the library"
                    entries.append(entry)
                    continue
                cli = translation_decision(
                    state,
                    stem,
                    target_lang=settings.target_lang,
                    include_variants=include_variants,
                    verifications=self.inventory.verifications,
                )
                # Effective coverage (external + embedded), probing at most
                # PLAN_PROBE_LIMIT videos that have no valid cached probe.
                probes = probe_item_videos(
                    state.videos[stem],
                    self.probe_cache,
                    allow_probe=probe_budget > 0 and cli.status == ScanStatus.TRANSLATE,
                    max_fresh=probe_budget,
                )
                probe_budget -= probes.fresh
                coverage = item_coverage(state, stem, probes, self.inventory.verifications)
                decision = policy_decision(cli, coverage, target_lang=settings.target_lang)
                entry["status"], entry["reason"] = decision.status, decision.reason
                entry["coverage"] = _coverage_view(coverage, full=False)
                entry["policy_skip"] = (
                    cli.status == ScanStatus.TRANSLATE and decision.status == ScanStatus.SKIP
                )
                if decision.source is not None:
                    entry["source_path"] = str(decision.source)
                    entry["source_rel"] = relative_to_root(decision.source, root.path)
                if decision.output is not None:
                    entry["output_path"] = str(decision.output)
                    entry["output_name"] = decision.output.name
                    entry["output_rel"] = relative_to_root(decision.output, root.path)
                if decision.status == ScanStatus.TRANSLATE and decision.source is not None:
                    self._dry_run_entry(entry, decision.source, settings)
                if entry["status"] == ScanStatus.TRANSLATE and decision.source is not None:
                    self._check_source_language(entry, decision.source, settings.source_lang)
                entries.append(entry)

        totals = self._totals(entries)
        blockers = []
        if totals["eligible"] == 0:
            blockers.append("No eligible translations.")
        verdict = budget_verdict(totals["est_cost_usd"], budget)
        if verdict:
            blockers.append(verdict)
        warnings = []
        if not self.config.openai_configured:
            warnings.append("OpenAI API key is not configured; translation cannot start.")
        if budget is None and totals["eligible"]:
            warnings.append("No spending ceiling is set for this batch.")
        if totals["discovery"]:
            warnings.append(
                f"{totals['discovery']} item(s) were left out because their embedded subtitles "
                "are not inspected yet or could not be inspected. Run Discover embedded, then "
                "plan again."
            )
        notes = []
        if totals["excluded_by_coverage"]:
            notes.append(
                f"{totals['excluded_by_coverage']} item(s) with an English source were excluded "
                "because Portuguese subtitles already exist, need review, or could not be ruled "
                "out (see each reason). They add nothing to the estimated cost."
            )
        body = {
            "kind": "batch_translate",
            "library": library,
            "settings": {
                "model": settings.model,
                "source_lang": settings.source_lang,
                "target_lang": settings.target_lang,
                "batch_size": settings.batch_size,
                "include_variants": bool(include_variants),
            },
            "pricing": pricing.pricing_for(settings.model),
            "budget_usd": budget,
            "destination": "alongside",
            "entries": entries,
            "totals": totals,
            "blockers": blockers,
            "warnings": warnings,
            "notes": notes,
            "coverage_policy": is_brazilian_target(settings.target_lang),
            "scope": scope,
            "language_review": self._language_review(entries),
            "executable": not blockers,
        }
        return self._store("batch_translate", body)

    # ------------------------------------------------------- extraction plan
    def extraction(
        self,
        *,
        library: str,
        item_ids: list[int] | None,
        track_overrides: dict[str, dict[str, int]] | None = None,
        language: str = "en",
        scope: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if language not in EXTRACTION_LANGUAGES:
            raise PlanError("Extraction language must be 'en' or 'pt-BR'")
        self._require_storage()
        rows = self._item_rows(library, item_ids)
        root = self.config.root(library)
        overrides = track_overrides or {}
        entries: list[dict[str, Any]] = []
        for _rel_dir, state, dir_rows, error in self._grouped(library, rows):
            for row in dir_rows:
                stem = row["item_key"].rpartition("/")[2]
                base = {
                    "library": library,
                    "item_id": row["id"],
                    "item_key": row["item_key"],
                }
                if state is None or stem not in state.videos:
                    entries.append(
                        {
                            **base,
                            "seq": len(entries),
                            "label": row["display_name"],
                            "status": ExtractionStatus.SKIPPED,
                            "reason": error or "Media item no longer present; rescan the library",
                        }
                    )
                    continue
                probes = probe_item_videos(state.videos[stem], self.probe_cache, allow_probe=True)
                override = overrides.get(str(row["id"]))
                for decision in extraction_decisions_for(
                    language,
                    state,
                    stem,
                    streams=probes.streams,
                    tracks=probes.tracks,
                    probe_error=probes.probe_error,
                    track_override=override,
                ):
                    explicit = bool(override and decision.video.name in override)
                    track = None
                    if decision.track:
                        track = embedded_to_dict(decision.track, decision.disposition)
                        track["selection"] = "explicit" if explicit else "default"
                    entry = {
                        **base,
                        "seq": len(entries),
                        "label": relative_to_root(decision.video, root.path),
                        "video_path": str(decision.video),
                        "video_rel": relative_to_root(decision.video, root.path),
                        "status": decision.status,
                        "reason": decision.reason,
                        "track": track,
                        "explicit_track": explicit,
                        "language": decision.language,
                        "variant": decision.variant,
                    }
                    if decision.output is not None:
                        entry["output_path"] = str(decision.output)
                        entry["output_name"] = decision.output.name
                        entry["output_rel"] = relative_to_root(decision.output, root.path)
                    entries.append(entry)
        would = sum(1 for e in entries if e["status"] == ExtractionStatus.WOULD_EXTRACT)
        reasons: dict[str, int] = defaultdict(int)
        for entry in entries:
            if entry["status"] == ExtractionStatus.SKIPPED:
                reasons[entry["reason"]] += 1
        blockers = [] if would else ["Nothing to extract."]
        body = {
            "kind": "extract",
            "library": library,
            "language": language,
            "entries": entries,
            "totals": {
                "would_extract": would,
                "skipped": len(entries) - would,
                "skipped_reasons": dict(reasons),
            },
            "blockers": blockers,
            "warnings": [],
            "scope": scope,
            "executable": not blockers,
        }
        return self._store("extract", body)

    # ------------------------------------------------- language verification
    def language_verification(
        self,
        *,
        library: str,
        item_ids: list[int] | None,
        filename: str | None = None,
        scope: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Plan "Verify subtitle languages": read-only, offline, no cost.

        One entry per external SRT that declares a language (unlabeled files have
        nothing to compare with). ``filename`` limits an item to one subtitle.
        """
        self._require_storage()
        rows = self._item_rows(library, item_ids)
        root = self.config.root(library)
        entries: list[dict[str, Any]] = []
        skipped = 0
        for _rel_dir, state, dir_rows, _error in self._grouped(library, rows):
            for row in dir_rows:
                stem = row["item_key"].rpartition("/")[2]
                if state is None or stem not in state.videos:
                    skipped += 1
                    continue
                for sub in state.associated.get(stem, []):
                    if filename is not None and sub.path.name != filename:
                        continue
                    if not sub.language_tag:
                        skipped += 1
                        continue
                    entries.append(
                        {
                            "seq": len(entries),
                            "label": f"{row['rel_dir']}/{sub.path.name}"
                            if row["rel_dir"]
                            else sub.path.name,
                            "library": library,
                            "item_id": row["id"],
                            "item_key": row["item_key"],
                            "source_kind": "library",
                            "source_path": str(sub.path),
                            "source_rel": relative_to_root(sub.path, root.path),
                            "output_mode": "none",
                            "status": "VERIFY_LANGUAGE",
                            "reason": "",
                            "track": {"declared": sub.language_tag},
                            "declared": sub.language_tag,
                            "filename": sub.path.name,
                        }
                    )
        if filename is not None and not entries:
            raise PlanError("Subtitle is not associated with this media item")
        blockers = [] if entries else ["No subtitles with a declared language to verify."]
        body = {
            "kind": "verify_language",
            "library": library,
            "entries": entries,
            "totals": {"verify": len(entries), "skipped": skipped},
            "blockers": blockers,
            "warnings": [],
            "notes": [
                "Subtitles are only read; nothing in the library changes. Results are kept in "
                "application storage and refresh coverage. No OpenAI requests, no provider "
                "allowance, no translation, download, deletion or extraction.",
            ],
            "scope": scope,
            "executable": not blockers,
        }
        return self._store("verify_language", body)
