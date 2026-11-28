"""Job execution. Runs only inside the single worker thread."""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import openai
from subtranslate.checkpoint import compute_source_hash, load_checkpoint
from subtranslate.exceptions import SubtitleError, TranslationError
from subtranslate.srt import load_subtitles

from ..config import AppConfig
from ..engine import pricing
from ..engine.decisions import (
    ExtractionStatus,
    ScanStatus,
    extraction_decisions,
    translation_decision,
)
from ..engine.extraction import ExtractionFailedError, extract_track_entries
from ..engine.library import ProbeCache, probe_video, read_directory
from ..engine.meter import MeteredClient, RequestEstimate
from ..engine.output import publish_to_app_dir, publish_to_library, serialize_and_validate
from ..engine.translation import (
    BudgetExceeded,
    EngineHooks,
    JobStop,
    SourceChanged,
    checkpoint_file,
    make_settings,
    remove_checkpoint,
    translate_entries,
)
from ..inventory import Inventory, ScanFailed
from ..paths import PathRejected, assert_regular_file, is_within
from ..sanitize import safe_error
from ..storage import OutputExists, StorageMonitor, StorageUnavailable, TempJournal
from . import store as js
from .store import JobStore

log = logging.getLogger(__name__)

OpenAIFactory = Callable[[str, float], Any]


@dataclass
class RunnerDeps:
    config: AppConfig
    store: JobStore
    storage: StorageMonitor
    inventory: Inventory
    probe_cache: ProbeCache
    journal: TempJournal
    openai_factory: OpenAIFactory
    stop_event: threading.Event


class JobContext:
    """Per-job helpers: cooperative control checks, throttled progress, logging."""

    def __init__(self, deps: RunnerDeps, job: dict[str, Any]) -> None:
        self.deps = deps
        self.job = job
        self.job_id = job["id"]
        self._last_control_check = 0.0
        self._last_progress = 0.0

    def check_control(self) -> None:
        if self.deps.stop_event.is_set():
            raise JobStop("shutdown")
        current = time.monotonic()
        if current - self._last_control_check < 0.25:
            return
        self._last_control_check = current
        control = self.deps.store.control_of(self.job_id)
        if control in ("pause", "cancel"):
            raise JobStop(control)

    def stopped(self) -> bool:
        try:
            self.check_control()
        except JobStop:
            return True
        return False

    def progress(self, *, force: bool = False, **fields: Any) -> None:
        current = time.monotonic()
        if not force and current - self._last_progress < 0.5:
            return
        self._last_progress = current
        self.deps.store.update(self.job_id, **fields)

    def log(self, level: str, message: str) -> None:
        self.deps.store.event(self.job_id, level, message)


# ---------------------------------------------------------------------------
# Finishing
# ---------------------------------------------------------------------------


def _finish(
    ctx: JobContext,
    *,
    stop: JobStop | None = None,
    error: str | None = None,
    interrupted: str | None = None,
) -> None:
    store = ctx.deps.store
    job_id = ctx.job_id
    if stop is not None and stop.reason == "pause":
        store.mark_items(job_id, [js.ITEM_RUNNING], js.ITEM_PENDING, "Paused")
        store.transition(job_id, js.PAUSED, current_item=None)
        return
    if stop is not None and stop.reason == "cancel":
        store.mark_items(
            job_id,
            [js.ITEM_RUNNING, js.ITEM_PENDING, js.ITEM_INTERRUPTED],
            js.ITEM_CANCELLED,
            "Cancelled by user",
        )
        store.transition(job_id, js.CANCELLED, current_item=None)
        return
    if stop is not None or interrupted is not None:
        reason = interrupted or "Application shutdown"
        store.mark_items(job_id, [js.ITEM_RUNNING], js.ITEM_INTERRUPTED, reason)
        store.transition(job_id, js.INTERRUPTED, current_item=None, error=reason)
        return

    counts = store.item_counts(job_id)
    done = counts.get(js.ITEM_DONE, 0)
    failed = counts.get(js.ITEM_FAILED, 0)
    budget = counts.get(js.ITEM_BUDGET, 0)
    summary = {"counts": counts}
    if error is not None:
        store.transition(job_id, js.FAILED, current_item=None, error=error, summary=summary)
    elif failed == 0 and budget == 0:
        store.transition(job_id, js.COMPLETED, current_item=None, summary=summary)
    elif done > 0:
        store.transition(
            job_id,
            js.PARTIAL,
            current_item=None,
            summary=summary,
            error=f"{failed} failed, {budget} not started (budget)",
        )
    else:
        store.transition(
            job_id,
            js.FAILED,
            current_item=None,
            summary=summary,
            error="Budget would be exceeded" if budget and not failed else "All items failed",
        )


def run_job(deps: RunnerDeps, job: dict[str, Any]) -> None:
    ctx = JobContext(deps, job)
    runner = {
        "library_scan": run_scan,
        "coverage_scan": run_scan,
        "extract": run_extraction,
        "translate": run_translation,
        "batch_translate": run_translation,
    }.get(job["type"])
    if runner is None:
        _finish(ctx, error=f"Unknown job type {job['type']}")
        return
    try:
        runner(ctx)
    except JobStop as stop:
        _finish(ctx, stop=stop)
    except StorageUnavailable as exc:
        ctx.log("error", f"Media storage unavailable: {safe_error(exc)}")
        _finish(
            ctx,
            interrupted=f"Media storage unavailable: {safe_error(exc)}. Verify the NAS, "
            "then resume the job.",
        )
    except Exception as exc:  # noqa: BLE001 - jobs must always settle
        log.exception("Job %s failed", job["id"])
        ctx.log("error", f"Job failed: {safe_error(exc)}")
        _finish(ctx, error=safe_error(exc))
    else:
        _finish(ctx)


# ---------------------------------------------------------------------------
# Scans
# ---------------------------------------------------------------------------


def run_scan(ctx: JobContext) -> None:
    deps = ctx.deps
    probe = ctx.job["type"] == "coverage_scan"
    reprobe = bool(ctx.job["params"].get("reprobe"))
    items = deps.store.pending_items(ctx.job_id)
    for index, item in enumerate(items):
        ctx.check_control()
        try:
            root = deps.config.root(item["library_key"])
        except KeyError:
            deps.store.update_item(item["id"], status=js.ITEM_FAILED, reason="Unknown library")
            continue
        deps.store.update_item(item["id"], status=js.ITEM_RUNNING, started_at=time.time())
        ctx.progress(force=True, current_item=f"{root.label}: listing", processed_items=index)
        ctx.log("info", f"Scanning {root.label} ({'with' if probe else 'without'} embedded probe)")

        def on_progress(p: dict[str, Any], _root=root) -> None:
            label = p.get("current") or p.get("phase", "")
            fields: dict[str, Any] = {"current_item": f"{_root.label}: {label}"}
            if "total" in p:
                fields["batches_total"] = p["total"]
                fields["batches_done"] = p["processed"]
            ctx.progress(**fields)

        try:
            summary = deps.inventory.scan_root(
                root,
                job_id=ctx.job_id,
                probe=probe,
                reprobe=reprobe,
                progress=on_progress,
                should_stop=ctx.check_control,
            )
        except ScanFailed as exc:
            if isinstance(exc.__cause__, StorageUnavailable):
                raise exc.__cause__ from None
            deps.store.update_item(
                item["id"], status=js.ITEM_FAILED, reason=safe_error(exc), finished_at=time.time()
            )
            ctx.log(
                "error",
                f"{root.label}: scan failed: {safe_error(exc)}; previous inventory preserved",
            )
            continue
        deps.store.update_item(
            item["id"],
            status=js.ITEM_DONE,
            reason=f"{summary['items']} items, {summary['errors']} problems ({summary['status']})",
            finished_at=time.time(),
        )
        ctx.log(
            "info",
            f"{root.label}: {summary['items']} items indexed, {summary['probed']} "
            f"probed, {summary['errors']} problems",
        )
        ctx.progress(force=True, processed_items=index + 1)


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


def _within_roots(config: AppConfig, path: Path) -> bool:
    return any(is_within(path, root.path) for root in config.roots)


def _escalate_if_storage_down(deps: RunnerDeps, exc: BaseException) -> None:
    """An I/O error while the NAS is gone must interrupt the job, not skip items."""
    status = deps.storage.check(force=True)
    if not status.ok:
        raise StorageUnavailable(status.message) from exc


def run_extraction(ctx: JobContext) -> None:
    deps = ctx.deps
    items = deps.store.pending_items(ctx.job_id)
    total = ctx.job["total_items"]
    done_before = total - len(items)
    for offset, item in enumerate(items):
        ctx.check_control()
        deps.storage.require_ok()
        video = Path(item["video_path"])
        output = Path(item["output_path"])
        planned = json.loads(item["track_json"]) if item["track_json"] else None
        deps.store.update_item(item["id"], status=js.ITEM_RUNNING, started_at=time.time())
        ctx.progress(force=True, current_item=item["label"], processed_items=done_before + offset)

        def skip(reason: str, _item=item) -> None:
            deps.store.update_item(
                _item["id"], status=js.ITEM_SKIPPED, reason=reason, finished_at=time.time()
            )
            ctx.log("info", f"Skipped {_item['label']}: {reason}")

        if not (_within_roots(deps.config, video) and _within_roots(deps.config, output)):
            skip("Path is outside the authorized libraries")
            continue
        try:
            assert_regular_file(video)
            state = read_directory(video.parent)
        except (OSError, PathRejected) as exc:
            _escalate_if_storage_down(deps, exc)
            skip(f"Video is no longer accessible: {safe_error(exc)}")
            continue
        stem = video.stem.lower()
        # Revalidate with a fresh, live probe (CLI rules at execution time).
        try:
            fresh = probe_video(video, deps.probe_cache, use_cache=False, allow_probe=True)
        except OSError as exc:
            _escalate_if_storage_down(deps, exc)
            skip(f"Video is no longer accessible: {safe_error(exc)}")
            continue
        streams = list(fresh.streams) if fresh else []
        for other in sorted(state.videos.get(stem, [])):
            if other != video:
                with contextlib.suppress(OSError):
                    extra = probe_video(other, deps.probe_cache, use_cache=True, allow_probe=True)
                    if extra:
                        streams.extend(extra.streams)
        override = None
        if planned is not None:
            override = {video.name: int(planned["subtitle_stream_index"])}
        decisions = [
            d
            for d in extraction_decisions(
                state,
                stem,
                streams,
                fresh.error if fresh else "probe failed",
                track_override=override,
            )
            if d.video == video
        ]
        decision = decisions[0] if decisions else None
        if decision is None or decision.status != ExtractionStatus.WOULD_EXTRACT:
            skip(f"Plan no longer valid: {decision.reason if decision else 'video changed'}")
            continue
        track = decision.track
        if planned is not None and (
            track.codec != planned["codec"] or track.stream_index != planned["stream_index"]
        ):
            skip("Embedded tracks changed since the plan was created")
            continue
        if decision.output != output:
            skip("Output path changed since the plan was created")
            continue

        try:
            entries = extract_track_entries(
                video, track, deps.config.tmp_dir, should_stop=ctx.stopped
            )
            data, report = serialize_and_validate(entries, entries, deps.config.tmp_dir)
            method = publish_to_library(
                data, output, storage=deps.storage, journal=deps.journal, job_id=ctx.job_id
            )
        except InterruptedError:
            ctx.check_control()
            raise JobStop("shutdown") from None
        except OutputExists:
            skip("output exists")
            continue
        except (ExtractionFailedError, SubtitleError) as exc:
            deps.store.update_item(
                item["id"], status=js.ITEM_FAILED, reason=safe_error(exc), finished_at=time.time()
            )
            ctx.log("error", f"Extraction failed for {item['label']}: {safe_error(exc)}")
            continue
        deps.store.update_item(
            item["id"],
            status=js.ITEM_DONE,
            reason="Extracted",
            validation=report.to_dict(),
            entries_total=report.entries,
            finished_at=time.time(),
        )
        ctx.log(
            "info",
            f"Extracted {item['label']} → {output.name} ({report.entries} entries, "
            f"published via {method})",
        )
        if item["library_key"] and item["item_key"]:
            deps.inventory.refresh_item(item["library_key"], item["item_key"])
    ctx.progress(force=True, processed_items=total, current_item=None)


# ---------------------------------------------------------------------------
# Translation
# ---------------------------------------------------------------------------


class _JobMeter:
    """MeterHooks implementation persisting every request to the job store."""

    def __init__(self, ctx: JobContext, item_id: int, budget: float | None) -> None:
        self.ctx = ctx
        self.item_id = item_id
        self.budget = budget

    def before_request(self, estimate: RequestEstimate) -> int:
        self.ctx.check_control()
        if self.budget is not None:
            if estimate.cost_usd is None:
                raise BudgetExceeded("Cannot verify budget: model pricing unknown")
            spent = self.ctx.deps.store.spent_for_budget(self.ctx.job_id)
            if spent + estimate.cost_usd > self.budget:
                raise BudgetExceeded(
                    f"Next request (~${estimate.cost_usd:.4f}) would exceed the remaining "
                    f"budget (${max(0.0, self.budget - spent):.4f} of ${self.budget:.4f})"
                )
        return self.ctx.deps.store.begin_request(
            self.ctx.job_id, self.item_id, estimate.model, estimate.cost_usd
        )

    def after_request(
        self,
        token: int,
        *,
        outcome: str,
        estimate: RequestEstimate,
        input_tokens: int = 0,
        output_tokens: int = 0,
        error: BaseException | None = None,
    ) -> None:
        self.ctx.deps.store.finish_request(
            token,
            job_id=self.ctx.job_id,
            item_id=self.item_id,
            model=estimate.model,
            outcome=outcome,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            estimated_cost=estimate.cost_usd,
            note=f"{type(error).__name__}: {safe_error(error)}" if error else None,
        )
        if outcome == "uncertain":
            self.ctx.log(
                "warning",
                "An OpenAI request ended without a confirmed result "
                f"({type(error).__name__}); its cost is unknown",
            )


def _reconcile_existing_output(item: dict[str, Any], settings: Any, checkpoint_dir: Path) -> bool:
    """True when ``output_path`` holds exactly this job's checkpointed translation.

    This covers a crash between publishing the file and recording success.
    """
    output = Path(item["output_path"])
    source = Path(item["source_path"])
    try:
        source_hash = compute_source_hash(source)
        if item["source_sha256"] and source_hash != item["source_sha256"]:
            return False
        cp_path, identity = checkpoint_file(checkpoint_dir, source, settings, source_hash)
        if not cp_path.exists():
            return False
        source_entries = load_subtitles(source)
        translations = load_checkpoint(cp_path, identity, {e.id for e in source_entries})
        if len(translations) != len(source_entries):
            return False
        published = load_subtitles(output)
    except (OSError, SubtitleError):
        return False
    if len(published) != len(source_entries):
        return False
    return all(
        p.text == translations[s.id] and (p.start, p.end) == (s.start, s.end)
        for p, s in zip(published, source_entries, strict=True)
    )


def run_translation(ctx: JobContext) -> None:
    deps = ctx.deps
    config = deps.config
    job = ctx.job
    if not config.openai_api_key:
        raise RuntimeError("OpenAI API key is not configured on the server")
    params = job["params"]["settings"]
    settings = make_settings(
        model=params["model"],
        source_lang=params["source_lang"],
        target_lang=params["target_lang"],
        batch_size=int(params["batch_size"]),
        api_key=config.openai_api_key,
    )
    include_variants = bool(params.get("include_variants"))
    budget = job["budget_usd"]
    if budget is not None and pricing.pricing_for(settings.model) is None:
        raise RuntimeError("Cost ceiling requested but model pricing is unknown.")
    inner_client = deps.openai_factory(config.openai_api_key, config.openai_timeout_seconds)

    items = deps.store.pending_items(ctx.job_id)
    total = job["total_items"]
    done_before = total - len(items)
    single = job["type"] == "translate"

    for offset, item in enumerate(items):
        ctx.check_control()
        label = item["label"]
        deps.store.update_item(item["id"], status=js.ITEM_RUNNING, started_at=time.time())
        ctx.progress(
            force=True,
            current_item=label,
            processed_items=done_before + offset,
            batches_done=0,
            batches_total=item["batches_total"],
        )

        def finish_item(status: str, reason: str, _item=item, **extra: Any) -> None:
            deps.store.update_item(
                _item["id"], status=status, reason=reason, finished_at=time.time(), **extra
            )

        # CLI batch budget guard before each file (execute_batch semantics).
        if budget is not None:
            estimated = item["est_cost_usd"]
            spent = deps.store.spent_for_budget(ctx.job_id)
            if estimated is None or spent + estimated > budget:
                reason = (
                    "Cannot verify budget: file cost unknown"
                    if estimated is None
                    else f"Budget would exceed ${budget:.4f}"
                )
                finish_item(js.ITEM_BUDGET, reason)
                deps.store.mark_items(ctx.job_id, [js.ITEM_PENDING], js.ITEM_BUDGET, reason)
                ctx.log("warning", f"Stopping: {reason}")
                break

        source = Path(item["source_path"])
        output = Path(item["output_path"])
        alongside = item["output_mode"] == "alongside"
        if item["source_kind"] == "library" or alongside:
            deps.storage.require_ok()
        if item["source_kind"] == "library" and not _within_roots(config, source):
            finish_item(js.ITEM_SKIPPED, "Source is outside the authorized libraries")
            continue
        if alongside and not _within_roots(config, output):
            finish_item(js.ITEM_SKIPPED, "Destination is outside the authorized libraries")
            continue
        if not alongside and not is_within(output, config.outputs_dir):
            finish_item(js.ITEM_SKIPPED, "Destination is outside the application output directory")
            continue
        try:
            assert_regular_file(source)
        except (OSError, PathRejected) as exc:
            if item["source_kind"] == "library":
                _escalate_if_storage_down(deps, exc)
            finish_item(js.ITEM_SKIPPED, f"Source is no longer accessible: {safe_error(exc)}")
            continue

        # Revalidate eligibility for library batch items with the CLI rules.
        if not single and item["source_kind"] == "library":
            try:
                state = read_directory(source.parent)
            except OSError as exc:
                _escalate_if_storage_down(deps, exc)
                finish_item(
                    js.ITEM_SKIPPED, f"Directory is no longer accessible: {safe_error(exc)}"
                )
                continue
            stem = item["item_key"].rpartition("/")[2]
            decision = translation_decision(
                state, stem, target_lang=settings.target_lang, include_variants=include_variants
            )
            if (
                decision.status != ScanStatus.TRANSLATE
                or decision.source != source
                or (decision.output != output)
            ):
                if output.exists() and _reconcile_existing_output(
                    item, settings, config.checkpoint_dir
                ):
                    _complete_reconciled(ctx, item, settings)
                    continue
                if decision.reason == "Output file already exists":
                    finish_item(js.ITEM_SKIPPED, "Output file appeared after planning")
                else:
                    finish_item(js.ITEM_SKIPPED, f"Plan no longer valid: {decision.reason}")
                continue
        elif output.exists():
            if _reconcile_existing_output(item, settings, config.checkpoint_dir):
                _complete_reconciled(ctx, item, settings)
                continue
            finish_item(js.ITEM_SKIPPED, "Output file appeared after planning")
            continue

        meter = _JobMeter(ctx, item["id"], budget)
        client = MeteredClient(inner_client, meter)

        def on_start(entries: int, batches: int, resumed: int, _item=item) -> None:
            deps.store.update_item(_item["id"], entries_total=entries, batches_total=batches)
            ctx.progress(force=True, batches_total=batches)
            if resumed:
                ctx.log(
                    "info",
                    f"Resuming {_item['label']} from checkpoint ({resumed} entries "
                    "already translated)",
                )

        def on_batch(done: int, batches: int, _translated: int, _item=item) -> None:
            deps.store.update_item(_item["id"], batches_done=done)
            ctx.progress(force=done == batches, batches_done=done, batches_total=batches)

        def on_retry(attempt: int, max_retries: int, _item=item) -> None:
            ctx.log(
                "warning",
                f"{_item['label']}: transient OpenAI error, retry {attempt}/{max_retries}",
            )

        def check_budget(estimated: float | None) -> None:
            if budget is None:
                return
            if estimated is None:
                raise BudgetExceeded("Cannot verify budget: model pricing unknown")
            spent = deps.store.spent_for_budget(ctx.job_id)
            if spent + estimated > budget:
                raise BudgetExceeded(
                    f"Next batch (~${estimated:.4f}) would exceed the remaining budget "
                    f"(${max(0.0, budget - spent):.4f} of ${budget:.4f})"
                )

        hooks = EngineHooks(
            check_control=ctx.check_control,
            check_budget=check_budget,
            on_batch_done=on_batch,
            on_retry=on_retry,
            on_start=on_start,
        )
        try:
            result = translate_entries(
                source,
                settings,
                client=client,
                checkpoint_dir=config.checkpoint_dir,
                hooks=hooks,
                expected_sha256=item["source_sha256"],
            )
            data, report = serialize_and_validate(
                result.entries, result.source_entries, config.tmp_dir
            )
            if alongside:
                method = publish_to_library(
                    data, output, storage=deps.storage, journal=deps.journal, job_id=ctx.job_id
                )
            else:
                method = publish_to_app_dir(data, output, journal=deps.journal, job_id=ctx.job_id)
        except BudgetExceeded as exc:
            finish_item(js.ITEM_BUDGET, str(exc))
            deps.store.mark_items(
                ctx.job_id, [js.ITEM_PENDING], js.ITEM_BUDGET, "Not started: budget limit reached"
            )
            ctx.log("warning", f"Stopping: {exc}. Completed batches are checkpointed.")
            break
        except SourceChanged as exc:
            finish_item(js.ITEM_SKIPPED, f"{exc}; create a new plan")
            continue
        except OutputExists:
            finish_item(js.ITEM_SKIPPED, "Output file appeared after planning")
            ctx.log(
                "warning",
                f"{label}: destination appeared before publishing; nothing was "
                "overwritten and the checkpoint was kept",
            )
            continue
        except (TranslationError, SubtitleError) as exc:
            cause = exc.__cause__
            finish_item(js.ITEM_FAILED, safe_error(exc))
            ctx.log("error", f"{label}: {safe_error(exc)}")
            if isinstance(cause, (openai.AuthenticationError, openai.PermissionDeniedError)):
                deps.store.mark_items(
                    ctx.job_id,
                    [js.ITEM_PENDING],
                    js.ITEM_FAILED,
                    "Not started: OpenAI rejected the API key",
                )
                raise RuntimeError("OpenAI rejected the API key") from None
            continue
        remove_checkpoint(result.checkpoint_path)
        usage = deps.store.item_usage(item["id"])
        finish_item(
            js.ITEM_DONE,
            "Translation completed",
            validation=report.to_dict(),
            entries_total=result.total_entries,
            batches_done=result.batch_count,
        )
        ctx.log(
            "info",
            f"Translated {label} → {output.name}: {result.total_entries} entries, "
            f"{result.batch_count} batches, {result.duration_seconds:.1f}s"
            + f", {usage['input_tokens']:,} in / {usage['output_tokens']:,} out tokens, "
            f"${usage['cost_usd']:.4f} estimated, published via {method}",
        )
        if alongside and item["library_key"] and item["item_key"]:
            deps.inventory.refresh_item(item["library_key"], item["item_key"])
    ctx.progress(force=True, current_item=None, processed_items=total)


def _complete_reconciled(ctx: JobContext, item: dict[str, Any], settings: Any) -> None:
    source = Path(item["source_path"])
    with contextlib.suppress(OSError):
        cp_path, _identity = checkpoint_file(
            ctx.deps.config.checkpoint_dir, source, settings, compute_source_hash(source)
        )
        remove_checkpoint(cp_path)
    ctx.deps.store.update_item(
        item["id"],
        status=js.ITEM_DONE,
        finished_at=time.time(),
        reason="Recovered: the output was already published by this job before an interruption",
    )
    ctx.log("info", f"{item['label']}: reconciled existing output with this job's checkpoint")
