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
from .engine.decisions import (
    ExtractionStatus,
    ScanStatus,
    extraction_decisions,
    translation_decision,
)
from .engine.library import ProbeCache, embedded_to_dict, probe_video, read_directory
from .engine.translation import dry_run, make_settings
from .inventory import Inventory
from .paths import PathRejected, assert_regular_file, relative_to_root, safe_join
from .sanitize import safe_message
from .storage import StorageMonitor

PLAN_VERSION = 1
_ABSOLUTE_KEYS = ("source_path", "output_path", "video_path")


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
        return {
            "eligible": len(eligible),
            "skipped": sum(1 for e in entries if e["status"] == ScanStatus.SKIP),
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
    ) -> dict[str, Any]:
        settings = self._settings(model, source_lang, target_lang, batch_size)
        budget = self._budget(budget_usd)
        if destination not in ("alongside", "download_only"):
            raise PlanError("Destination must be 'alongside' or 'download_only'")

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

        if entry["status"] == ScanStatus.TRANSLATE:
            self._dry_run_entry(entry, src, settings)

        totals = self._totals([entry])
        blockers = []
        if entry["status"] != ScanStatus.TRANSLATE:
            blockers.append(entry["reason"])
        verdict = budget_verdict(totals["est_cost_usd"], budget)
        if verdict and not blockers:
            blockers.append(verdict)
        warnings = []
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
            "executable": not blockers,
        }
        return self._store("translate", body)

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
    ) -> dict[str, Any]:
        settings = self._settings(
            model, pricing.DEFAULT_SOURCE_LANG, pricing.DEFAULT_TARGET_LANG, batch_size
        )
        budget = self._budget(budget_usd)
        self._require_storage()
        rows = self._item_rows(library, item_ids)
        root = self.config.root(library)
        entries: list[dict[str, Any]] = []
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
                decision = translation_decision(
                    state, stem, target_lang=settings.target_lang, include_variants=include_variants
                )
                entry["status"], entry["reason"] = decision.status, decision.reason
                if decision.source is not None:
                    entry["source_path"] = str(decision.source)
                    entry["source_rel"] = relative_to_root(decision.source, root.path)
                if decision.output is not None:
                    entry["output_path"] = str(decision.output)
                    entry["output_name"] = decision.output.name
                    entry["output_rel"] = relative_to_root(decision.output, root.path)
                if decision.status == ScanStatus.TRANSLATE and decision.source is not None:
                    self._dry_run_entry(entry, decision.source, settings)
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
    ) -> dict[str, Any]:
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
                streams: list[Any] = []
                probe_error: str | None = None
                for video in sorted(state.videos[stem]):
                    try:
                        result = probe_video(
                            video, self.probe_cache, use_cache=True, allow_probe=True
                        )
                    except OSError as exc:
                        probe_error = probe_error or f"cannot read {video.name}: {exc.strerror}"
                        continue
                    if result is not None:
                        streams.extend(result.streams)
                        if result.error and probe_error is None:
                            probe_error = result.error
                override = overrides.get(str(row["id"]))
                for decision in extraction_decisions(
                    state, stem, streams, probe_error, track_override=override
                ):
                    entry = {
                        **base,
                        "seq": len(entries),
                        "label": relative_to_root(decision.video, root.path),
                        "video_path": str(decision.video),
                        "video_rel": relative_to_root(decision.video, root.path),
                        "status": decision.status,
                        "reason": decision.reason,
                        "track": embedded_to_dict(decision.track) if decision.track else None,
                        "explicit_track": bool(override and decision.video.name in override),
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
            "entries": entries,
            "totals": {
                "would_extract": would,
                "skipped": len(entries) - would,
                "skipped_reasons": dict(reasons),
            },
            "blockers": blockers,
            "warnings": [],
            "executable": not blockers,
        }
        return self._store("extract", body)
