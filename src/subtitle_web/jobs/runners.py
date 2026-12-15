"""Job execution. Runs only inside the single worker thread."""

from __future__ import annotations

import contextlib
import json
import logging
import os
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
from ..engine.coverage import is_brazilian_target, override_allows
from ..engine.decisions import (
    ExtractionSkipReason,
    ExtractionStatus,
    ScanStatus,
    extraction_decisions_for,
    item_coverage,
    translation_decision,
)
from ..engine.extraction import ExtractionFailedError, extract_track_entries
from ..engine.language import INCONCLUSIVE, MISMATCH, detect_language, language_name
from ..engine.library import ProbeCache, probe_item_videos, probe_video, read_directory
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
from ..paths import PathRejected, assert_regular_file, is_within, relative_to_root, safe_join
from ..sanitize import safe_error
from ..storage import OutputExists, StorageMonitor, StorageUnavailable, TempJournal
from ..verification import VerificationError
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
    db: Any = None
    ops: Any = None
    backups: Any = None
    provider: Any = None
    sync: Any = None
    speech: Any = None


class JobContext:
    """Per-job helpers: cooperative control checks, throttled progress, logging."""

    def __init__(self, deps: RunnerDeps, job: dict[str, Any]) -> None:
        self.deps = deps
        self.job = job
        self.job_id = job["id"]
        self._last_progress = 0.0

    def check_control(self) -> None:
        if self.deps.stop_event.is_set():
            raise JobStop("shutdown")
        # Not throttled: a pause/cancel must be seen before the next paid request,
        # however fast the previous one returned. It is a primary-key lookup.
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

    if error is not None:
        # The item being worked on when the job failed must not stay "running".
        store.mark_items(job_id, [js.ITEM_RUNNING], js.ITEM_FAILED, error)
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
    from .provider_jobs import JobInterrupt, run_provider_download, run_provider_search
    from .subtitle_jobs import run_subtitle_change, run_subtitle_delete
    from .sync_jobs import run_speech_verification, run_sync_analysis

    ctx = JobContext(deps, job)
    runner = {
        "library_scan": run_scan,
        "coverage_scan": run_scan,
        "extract": run_extraction,
        "verify_language": run_language_verification,
        "translate": run_translation,
        "batch_translate": run_translation,
        "timing_adjust": run_subtitle_change,
        "subtitle_restore": run_subtitle_change,
        "subtitle_delete": run_subtitle_delete,
        "sync_apply": run_subtitle_change,
        "sync_analyze": run_sync_analysis,
        "sync_verify": run_speech_verification,
        "provider_search": run_provider_search,
        "provider_download": run_provider_download,
    }.get(job["type"])
    if runner is None:
        _finish(ctx, error=f"Unknown job type {job['type']}")
        return
    try:
        runner(ctx)
    except JobStop as stop:
        _finish(ctx, stop=stop)
    except JobInterrupt as exc:
        ctx.log("warning", str(exc))
        _finish(ctx, interrupted=str(exc))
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
    if probe and ctx.job["params"].get("scope"):
        _run_scoped_discovery(ctx, reprobe=reprobe)
        return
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


def _run_scoped_discovery(ctx: JobContext, *, reprobe: bool) -> None:
    """Coverage discovery limited to the approved items (one job item per media item)."""
    deps = ctx.deps
    items = deps.store.pending_items(ctx.job_id)
    total = ctx.job["total_items"]
    done_before = total - len(items)
    ctx.log("info", f"Inspecting embedded subtitles of {len(items)} item(s) in scope")
    for offset, item in enumerate(items):
        ctx.check_control()
        deps.storage.require_ok()
        deps.store.update_item(item["id"], status=js.ITEM_RUNNING, started_at=time.time())
        ctx.progress(current_item=item["label"], processed_items=done_before + offset)
        ok = deps.inventory.refresh_item(
            item["library_key"], item["item_key"], probe=True, reprobe=reprobe
        )
        if not ok:
            status = deps.storage.check(force=True)
            if not status.ok:
                raise StorageUnavailable(status.message)
            deps.store.update_item(
                item["id"],
                status=js.ITEM_SKIPPED,
                reason="Item is no longer present; rescan the library",
                finished_at=time.time(),
            )
            continue
        refreshed = deps.inventory.item_by_key(item["library_key"], item["item_key"])
        deps.store.update_item(
            item["id"],
            status=js.ITEM_DONE,
            reason=f"Coverage: {refreshed['coverage_status']}" if refreshed else "Inspected",
            finished_at=time.time(),
        )
    ctx.progress(force=True, processed_items=total, current_item=None)


# ---------------------------------------------------------------------------
# Language verification
# ---------------------------------------------------------------------------


def run_language_verification(ctx: JobContext) -> None:
    """Verify the language of approved subtitles. Reads files; writes nothing to the library.

    A file that cannot be read fails alone; the others are still verified.
    """
    deps = ctx.deps
    items = deps.store.pending_items(ctx.job_id)
    total = ctx.job["total_items"]
    done_before = total - len(items)
    refreshed: set[tuple[str, str]] = set()
    for offset, item in enumerate(items):
        ctx.check_control()
        deps.storage.require_ok()
        deps.store.update_item(item["id"], status=js.ITEM_RUNNING, started_at=time.time())
        ctx.progress(current_item=item["label"], processed_items=done_before + offset)
        source = Path(item["source_path"])
        declared = (json.loads(item["track_json"]) if item["track_json"] else {}).get("declared")
        try:
            _revalidate(deps.config, source)
            checked = deps.inventory.verifications.check_file(
                source, declared, item_key=item["item_key"]
            )
        except (PathRejected, VerificationError) as exc:
            _escalate_if_storage_down(deps, exc)
            deps.store.update_item(
                item["id"],
                status=js.ITEM_FAILED,
                reason=f"Could not verify: {safe_error(exc)}",
                finished_at=time.time(),
            )
            continue
        verdict = checked.verdict
        deps.store.update_item(
            item["id"],
            status=js.ITEM_DONE,
            reason=(
                f"{verdict.status}: {verdict.reason}"
                + (f" (detected {language_name(verdict.detected)})" if verdict.detected else "")
            ),
            source_sha256=checked.sha256,
            finished_at=time.time(),
        )
        ctx.log("info", f"{item['label']}: {verdict.status}")
        key = (item["library_key"], item["item_key"])
        if key[0] and key[1] and key not in refreshed:
            refreshed.add(key)
    # One refresh per media item (coverage and recommendations read the stored results).
    for library_key, item_key in sorted(refreshed):
        deps.inventory.refresh_item(library_key, item_key)
    ctx.progress(force=True, processed_items=total, current_item=None)


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


def _revalidate(config: AppConfig, path: Path, *, must_exist: bool = True) -> Path:
    """Re-run the planning-time path checks at execution time.

    Plans are validated with ``safe_join`` when created, but directories can be
    replaced by symlinks before the job runs. Raises ``PathRejected``.
    """
    for root in config.roots:
        if is_within(path, root.path):
            rel = relative_to_root(path, root.path)
            return safe_join(root.path, rel, must_exist=must_exist)
    raise PathRejected("Path is outside the authorized libraries")


def _existing_bytes(path: Path) -> bytes | None:
    """Content of an existing regular file (never following a symlink), or None."""
    try:
        assert_regular_file(path)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except (OSError, PathRejected):
        return None
    with os.fdopen(fd, "rb") as handle:
        return handle.read()


def _library_listing_without(directory: Path, name: str) -> list[str]:
    """The directory listing ``read_directory`` would use, minus one file."""
    with os.scandir(directory) as iterator:
        return [
            entry.name
            for entry in iterator
            if (entry.is_symlink() or entry.is_file(follow_symlinks=False)) and entry.name != name
        ]


def _escalate_if_storage_down(deps: RunnerDeps, exc: BaseException) -> None:
    """An I/O error while the NAS is gone must interrupt the job, not skip items."""
    status = deps.storage.check(force=True)
    if not status.ok:
        raise StorageUnavailable(status.message) from exc


def run_extraction(ctx: JobContext) -> None:
    deps = ctx.deps
    # Jobs created before PT-BR extraction existed have no language: English.
    language = ctx.job["params"].get("language") or "en"
    items = deps.store.pending_items(ctx.job_id)
    total = ctx.job["total_items"]
    done_before = total - len(items)
    for offset, item in enumerate(items):
        ctx.check_control()
        deps.storage.require_ok()
        video = Path(item["video_path"])
        output = Path(item["output_path"])
        planned = json.loads(item["track_json"]) if item["track_json"] else None
        # Started before (and not finished): an earlier run may have published the
        # output and been interrupted before recording success.
        resumed = item["started_at"] is not None
        deps.store.update_item(item["id"], status=js.ITEM_RUNNING, started_at=time.time())
        ctx.progress(force=True, current_item=item["label"], processed_items=done_before + offset)

        def skip(reason: str, _item=item) -> None:
            deps.store.update_item(
                _item["id"], status=js.ITEM_SKIPPED, reason=reason, finished_at=time.time()
            )
            ctx.log("info", f"Skipped {_item['label']}: {reason}")

        try:
            _revalidate(deps.config, video)
            _revalidate(deps.config, output, must_exist=False)
        except PathRejected as exc:
            _escalate_if_storage_down(deps, exc)
            skip(f"Path rejected: {safe_error(exc)}")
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
        tracks = fresh.track_dicts() if fresh else []
        for other in sorted(state.videos.get(stem, [])):
            if other != video:
                with contextlib.suppress(OSError):
                    extra = probe_video(other, deps.probe_cache, use_cache=True, allow_probe=True)
                    if extra:
                        streams.extend(extra.streams)
                        tracks.extend(extra.track_dicts())
        override = None
        # English plans always pin the planned track (CLI-eligible only). A default
        # PT-BR plan is re-decided without pinning, so subtitles added since
        # planning (an external pt-BR file) still cause a skip.
        if planned is not None and (language == "en" or planned.get("selection") == "explicit"):
            override = {video.name: int(planned["subtitle_stream_index"])}
        probe_error = fresh.error if fresh else "probe failed"

        def decide(
            directory_state: Any,
            _video=video,
            _stem=stem,
            _streams=streams,
            _tracks=tracks,
            _override=override,
            _error=probe_error,
        ) -> Any:
            matches = [
                d
                for d in extraction_decisions_for(
                    language,
                    directory_state,
                    _stem,
                    streams=_streams,
                    tracks=_tracks,
                    probe_error=_error,
                    track_override=_override,
                )
                if d.video == _video
            ]
            return matches[0] if matches else None

        decision = decide(state)
        reconciling = False
        if (decision is None or decision.status != ExtractionStatus.WOULD_EXTRACT) and (
            resumed and os.path.lexists(output)
        ):
            # Decide as if our own earlier output were absent, then compare.
            try:
                without = read_directory(
                    video.parent, _library_listing_without(video.parent, output.name)
                )
            except OSError as exc:
                _escalate_if_storage_down(deps, exc)
                without = None
            retry = decide(without) if without is not None else None
            # The CLI also checks the output on disk, so "output exists" with the
            # planned track and destination is the only acceptable remaining reason.
            if (
                retry is not None
                and retry.track is not None
                and retry.output == output
                and (
                    retry.status == ExtractionStatus.WOULD_EXTRACT
                    or retry.reason == ExtractionSkipReason.OUTPUT_EXISTS
                )
            ):
                decision, reconciling = retry, True
        if not reconciling and (
            decision is None or decision.status != ExtractionStatus.WOULD_EXTRACT
        ):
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
            expected = "pt-BR" if language == "pt-BR" else "en"
            verdict = detect_language(data, expected)
            if verdict.status == MISMATCH:
                # Never publish text in another language under this language's name.
                raise ExtractionFailedError(
                    f"The embedded track is labelled {language_name(expected)} but its text is "
                    f"{language_name(verdict.detected)}; it was not extracted"
                )
            if reconciling:
                if _existing_bytes(output) != data:
                    skip("output exists")
                    continue
                method = None
            else:
                method = publish_to_library(
                    data, output, storage=deps.storage, journal=deps.journal, job_id=ctx.job_id
                )
                deps.inventory.verifications.record_published(
                    output, data, verdict, item_key=item["item_key"]
                )
        except InterruptedError:
            ctx.check_control()
            raise JobStop("shutdown") from None
        except OutputExists:
            skip("output exists")
            continue
        except PathRejected as exc:
            skip(f"Destination rejected: {safe_error(exc)}")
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
            reason="Extracted"
            if method
            else "Recovered: the output was already published by this job before an interruption",
            validation=report.to_dict(),
            entries_total=report.entries,
            finished_at=time.time(),
        )
        ctx.log(
            "info",
            f"Extracted {item['label']} → {output.name} ({report.entries} entries, "
            + (
                f"published via {method})"
                if method
                else "identical to the file already there; reconciled)"
            ),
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

    def wait(self, seconds: float) -> None:
        """Back off before an SDK-level retry; pause, cancel and shutdown cut it short."""
        deadline = time.monotonic() + seconds
        while (remaining := deadline - time.monotonic()) > 0:
            if self.ctx.deps.stop_event.wait(min(remaining, 0.25)):
                raise JobStop("shutdown")
            self.ctx.check_control()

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

        # CLI batch budget guard before each file (execute_batch semantics). A
        # resumed file has already paid for its checkpointed batches, which are
        # in ``spent``; only the rest of its estimate is still to come.
        if budget is not None:
            estimated = item["est_cost_usd"]
            spent = deps.store.spent_for_budget(ctx.job_id)
            remaining = (
                None
                if estimated is None
                else max(0.0, estimated - deps.store.item_spent_for_budget(item["id"]))
            )
            if remaining is None or spent + remaining > budget:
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
        try:
            if item["source_kind"] == "library":
                _revalidate(config, source)
        except PathRejected as exc:
            _escalate_if_storage_down(deps, exc)
            finish_item(js.ITEM_SKIPPED, f"Source rejected: {safe_error(exc)}")
            continue
        try:
            if alongside:
                _revalidate(config, output, must_exist=False)
        except PathRejected as exc:
            _escalate_if_storage_down(deps, exc)
            finish_item(js.ITEM_SKIPPED, f"Destination rejected: {safe_error(exc)}")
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
                state,
                stem,
                target_lang=settings.target_lang,
                include_variants=include_variants,
                verifications=deps.inventory.verifications,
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

        # Effective PT-BR coverage, re-evaluated with a fresh probe of every video
        # of the item before any paid request (new runs, resumes and retries, and
        # jobs created from plans made before this check existed).
        if item["source_kind"] == "library" and is_brazilian_target(settings.target_lang):
            refusal = _coverage_refusal(ctx, item, source, override=job["params"].get("override"))
            if refusal is not None:
                # The checkpoint is kept: an explicit override can still use it later.
                finish_item(js.ITEM_SKIPPED, f"{js.COVERAGE_SKIP}: {refusal}")
                ctx.log("warning", f"Not translated (no OpenAI request): {label}: {refusal}")
                continue

        # The language of the bytes about to be sent is verified again here: a plan
        # made earlier, or a source replaced since, cannot bypass the check.
        language_refusal = _language_refusal(ctx, item, source, settings.source_lang)
        if language_refusal is not None:
            finish_item(js.ITEM_SKIPPED, f"{js.LANGUAGE_SKIP}: {language_refusal}")
            ctx.log("warning", f"Not translated (no OpenAI request): {label}: {language_refusal}")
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
        except PathRejected as exc:
            finish_item(js.ITEM_SKIPPED, f"Destination rejected: {safe_error(exc)}")
            ctx.log(
                "warning",
                f"{label}: destination is no longer safe ({safe_error(exc)}); nothing was "
                "written and the checkpoint was kept",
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
        # CLI parity: with a ceiling, a file whose real cost is unknown (a response
        # without usage data) stops the remaining files.
        if budget is not None and deps.store.cost(ctx.job_id)["cost_unknown"]:
            reason = "Cannot verify budget: runtime cost unknown"
            deps.store.mark_items(ctx.job_id, [js.ITEM_PENDING], js.ITEM_BUDGET, reason)
            ctx.log("warning", f"Stopping: {reason}")
            break
    ctx.progress(force=True, current_item=None, processed_items=total)


def _coverage_refusal(
    ctx: JobContext, item: dict[str, Any], source: Path, *, override: dict[str, Any] | None
) -> str | None:
    """Why a library item must not be translated now, or ``None`` when it may.

    A failed or impossible probe never counts as "no embedded subtitles". An
    approved override (single translation only) holds only while the existing
    target-language evidence is the evidence that was approved.
    """
    deps = ctx.deps
    stem = (item["item_key"] or "").rpartition("/")[2]
    try:
        state = read_directory(source.parent)
    except OSError as exc:
        _escalate_if_storage_down(deps, exc)
        return f"Existing subtitles could not be checked: {safe_error(exc)}"
    if stem not in state.videos:
        return "Media item is no longer present; existing subtitles could not be checked"
    probes = probe_item_videos(
        state.videos[stem], deps.probe_cache, use_cache=False, allow_probe=True
    )
    if probes.probe_error:
        _escalate_if_storage_down(deps, RuntimeError(probes.probe_error))
    coverage = item_coverage(state, stem, probes)
    blocker = coverage["blocker"]
    if blocker is None:
        return None
    if override is not None:
        if override_allows(override.get("evidence_keys"), coverage["evidence_keys"]):
            ctx.log(
                "warning",
                f"{item['label']}: retranslating despite existing coverage (approved "
                f"override): {blocker['reason']}",
            )
            return None
        return (
            "Target-language coverage changed since the retranslation override was approved: "
            f"{blocker['reason']}"
        )
    return f"Existing target-language coverage: {blocker['reason']}"


def _language_refusal(
    ctx: JobContext, item: dict[str, Any], source: Path, declared: str
) -> str | None:
    """Why the source must not be sent to a paid translation, or ``None`` when it may.

    Confident mismatch always refuses. An inconclusive result passes only when
    the confirmed plan carried (and the user acknowledged) the language warning.
    Verification never authorizes spending: this runs after every other check.
    """
    try:
        checked = ctx.deps.inventory.verifications.check_file(
            source, declared, item_key=item["item_key"]
        )
    except VerificationError as exc:
        return f"The source language could not be verified: {safe_error(exc)}"
    if item["source_sha256"] and checked.sha256 != item["source_sha256"]:
        return "Source subtitle changed since the plan was approved; create a new plan"
    verdict = checked.verdict
    if verdict.status == MISMATCH:
        return (
            f"Source is declared {language_name(declared)} but its text is "
            f"{language_name(verdict.detected)}"
        )
    if verdict.status == INCONCLUSIVE and not ctx.job["params"].get("language_ack"):
        return f"Source language could not be confirmed ({verdict.reason}) and was not acknowledged"
    return None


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
