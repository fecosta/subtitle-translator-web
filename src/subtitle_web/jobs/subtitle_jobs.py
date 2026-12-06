"""Timing adjustment, Auto Sync and restoration jobs (the only jobs that replace a file).

Timing and restore jobs have exactly one item; an Auto Sync apply job
(``sync_apply``) has one item per subtitle, each with its own parameters. Every
item has one ``subtitle_operations`` record whose status tells, after an
interruption, how far the transaction got:

``pending``/``backing_up``  the subtitle has not been touched;
``publishing``              the rename may or may not have happened: resuming
                            compares the file's hash with the original and the
                            intended result before doing anything;
``completed``/``failed``/``cancelled``/``recovery_needed``  final.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from ..engine.timing import TimingError, offset_text_short, shift_srt, transform_srt
from ..paths import PathRejected
from ..sanitize import safe_error
from ..storage import StorageUnavailable
from ..subtitles import (
    BackupError,
    ConflictingOperation,
    ReplaceFailed,
    SubtitleChanged,
    current_state,
    read_library_file,
    replace_subtitle,
    sha256,
)
from . import store as js


def run_subtitle_change(ctx: Any) -> None:
    from .runners import _escalate_if_storage_down, _revalidate

    deps = ctx.deps
    kind = ctx.job["type"]
    job_params = ctx.job["params"].get("job") or {}
    pending = deps.store.pending_items(ctx.job_id)
    already = max(0, int(ctx.job.get("total_items") or 0) - len(pending))
    for index, item in enumerate(pending):
        ctx.check_control()
        deps.storage.require_ok()
        params = job_params
        if kind == "sync_apply":
            track = json.loads(item["track_json"]) if item.get("track_json") else None
            params = (track or {}).get("sync") or {}
        deps.store.update_item(item["id"], status=js.ITEM_RUNNING, started_at=time.time())
        ctx.progress(force=True, current_item=item["label"], processed_items=already + index)
        path = Path(item["output_path"])

        def fail(reason: str, _item=item) -> None:
            deps.store.update_item(
                _item["id"], status=js.ITEM_FAILED, reason=reason, finished_at=time.time()
            )
            ctx.log("error", f"{_item['label']}: {reason}")

        try:
            _revalidate(deps.config, path, must_exist=False)
        except PathRejected as exc:
            _escalate_if_storage_down(deps, exc)
            fail(f"Path rejected: {safe_error(exc)}")
            continue
        try:
            outcome = _change(ctx, kind, params, item, path)
        except StorageUnavailable:
            raise
        except (OSError, PathRejected) as exc:
            _escalate_if_storage_down(deps, exc)
            fail(safe_error(exc))
            continue
        if outcome is None:
            continue
        if kind == "sync_apply" and deps.sync is not None:
            op = deps.ops.for_job_item(ctx.job_id, item["id"])
            if op is not None:
                deps.sync.mark_applied(params["analysis_id"], op["id"])
        deps.store.update_item(
            item["id"], status=js.ITEM_DONE, reason=outcome, finished_at=time.time()
        )
        ctx.log("info", f"{item['label']}: {outcome}")
        if item["library_key"] and item["item_key"]:
            deps.inventory.refresh_item(item["library_key"], item["item_key"])
    ctx.progress(force=True, processed_items=ctx.job["total_items"], current_item=None)


def _change(ctx: Any, kind: str, params: dict[str, Any], item: dict[str, Any], path: Path):
    """Run (or resume) the transaction. Returns the success message or None (failed)."""
    deps = ctx.deps
    ops = deps.ops
    backups = deps.backups
    expected = params.get("original_sha256") if kind in ("timing_adjust", "sync_apply") else None
    if kind == "subtitle_restore":
        expected = params.get("expected_sha256")
    intended = params["result_sha256"]
    per_item = kind == "sync_apply"

    def fail(op_id: int | None, reason: str, *, status: str = "failed") -> None:
        if op_id is not None:
            ops.update(op_id, status=status, message=reason)
        deps.store.update_item(
            item["id"], status=js.ITEM_FAILED, reason=reason, finished_at=time.time()
        )
        ctx.log("error", f"{item['label']}: {reason}")

    op = ops.for_job_item(ctx.job_id, item["id"]) if per_item else ops.for_job(ctx.job_id)
    if op is not None and op["status"] not in ("pending", "backing_up", "publishing"):
        op = None  # an earlier attempt ended; start a new operation record
    if op is None:
        extra: dict[str, Any] = {}
        if per_item:
            extra = {
                "job_item_id": item["id"],
                "details_json": json.dumps(
                    {
                        "analysis_id": params["analysis_id"],
                        "scale": params["scale"],
                        "method": params.get("method"),
                        "reference": params.get("reference_label"),
                        "engine": params.get("engine"),
                    }
                ),
            }
        try:
            op_id = ops.start(
                kind=kind,
                library_key=params["library"],
                item_key=params["item_key"],
                subtitle_rel=params["subtitle_rel"],
                filename=path.name,
                offset_ms=params.get("offset_ms"),
                expected_sha256=expected,
                source_backup_id=params.get("backup_id"),
                job_id=ctx.job_id,
                plan_id=ctx.job.get("plan_id"),
                **extra,
            )
        except ConflictingOperation as exc:
            fail(None, str(exc))
            return None
        op = ops.get(op_id)
    op_id = op["id"]

    # ---- reconcile an interrupted replacement by content hash
    current_sha, _size = current_state(path)
    if op["status"] == "publishing":
        if current_sha == intended:
            ops.update(
                op_id,
                status="completed",
                result_sha256=intended,
                message="Recovered after an interruption: the new version was already in place",
            )
            return "Recovered: the new version was already in place (verified by hash)"
        if current_sha != expected:
            fail(
                op_id,
                "The subtitle changed while the operation was interrupted; it was not "
                "modified again. Compare it with the backup before acting.",
                status="recovery_needed",
            )
            return None

    # ---- 1. revalidate identity and content
    if current_sha != expected:
        fail(
            op_id,
            "The subtitle changed since the plan was confirmed"
            if current_sha is not None
            else "The subtitle no longer exists",
        )
        return None
    if kind == "timing_adjust":
        try:
            original = read_library_file(path)
            result = shift_srt(original, int(params["offset_ms"]))
        except TimingError as exc:
            fail(op_id, str(exc))
            return None
        if not result.ok or result.result_sha256 != intended:
            fail(op_id, "The adjusted subtitle no longer matches the approved preview")
            return None
        data: bytes = result.data  # type: ignore[assignment]
        reason = f"before timing adjustment ({params['offset_ms']:+d} ms)"
    elif kind == "sync_apply":
        # The plan checked these when it was built; the job may run much later.
        review = ctx.job["params"].get("review") or {}
        acknowledged = bool(review.get("acknowledged")) and (
            review.get("analysis_id") == params["analysis_id"]
        )
        why = (
            deps.sync.apply_blocker(params["analysis_id"], acknowledged=acknowledged)
            if deps.sync is not None
            else "Auto Sync is unavailable"
        )
        if why:
            fail(op_id, why)
            return None
        try:
            original = read_library_file(path)
            result = transform_srt(original, int(params["offset_ms"]), float(params["scale"]))
        except TimingError as exc:
            fail(op_id, str(exc))
            return None
        if not result.ok or result.result_sha256 != intended:
            fail(op_id, "The synchronized subtitle no longer matches the reviewed analysis")
            return None
        data = result.data  # type: ignore[assignment]
        scale = float(params["scale"])
        reason = f"before Auto Sync ({params['offset_ms']:+d} ms" + (
            f", scale ×{scale:.6f})" if scale != 1.0 else ")"
        )
    else:
        source = backups.get(params["backup_id"])
        if source is None:
            fail(op_id, "The backup to restore is no longer recorded")
            return None
        try:
            data = backups.read(source)
        except BackupError as exc:
            fail(op_id, str(exc))
            return None
        if sha256(data) != intended:
            fail(op_id, "The backup content does not match the approved plan")
            return None
        original = read_library_file(path) if current_sha is not None else None
        reason = f"before restoring backup {params['backup_id'][:8]}"

    # ---- 2. durable, verified backup of the current version (before any change)
    ctx.check_control()
    if original is not None and not op.get("backup_id"):
        ops.update(op_id, status="backing_up")
        try:
            backup = backups.create(
                original,
                library_key=params["library"],
                item_key=params["item_key"],
                subtitle_rel=params["subtitle_rel"],
                reason=reason,
                operation_id=op_id,
            )
        except BackupError as exc:
            fail(op_id, f"{exc}; the subtitle was not changed")
            return None
        ops.update(op_id, backup_id=backup["backup_id"])
        ctx.log("info", f"Backup {backup['backup_id'][:8]} created and verified ({reason})")

    # ---- 3. replace (re-checks hash, inode and directory right before rename)
    ctx.check_control()
    ops.update(op_id, status="publishing")
    try:
        method = replace_subtitle(
            storage=deps.storage,
            journal=deps.journal,
            path=path,
            data=data,
            expected_sha256=expected,
            job_id=ctx.job_id,
        )
    except SubtitleChanged as exc:
        fail(op_id, f"{exc}; it was not modified")
        return None
    except (OSError, PathRejected) as exc:
        # Failed before or while preparing the rename (temp file, folder check).
        try:
            now_sha, _ = current_state(path)
        except OSError:
            now_sha = "unknown"  # never equal to a hash or to "missing" (None)
        if now_sha == expected:
            fail(
                op_id,
                f"Could not prepare the new version ({safe_error(exc)}); the subtitle "
                "was not changed",
            )
            return None
        if now_sha == intended:
            ops.update(op_id, status="completed", result_sha256=intended)
            return "Replaced (verified by hash after an error)"
        fail(
            op_id,
            f"{safe_error(exc)}; the current file needs checking",
            status="recovery_needed",
        )
        return None
    except ReplaceFailed as exc:
        now_sha, _ = current_state(path)
        if now_sha == intended:
            ops.update(op_id, status="completed", result_sha256=intended, message=str(exc))
            return "Replaced (verified by hash after a read-back warning)"
        if now_sha == expected:
            fail(op_id, f"{exc}")
            return None
        fail(op_id, f"{exc}; the current file needs checking", status="recovery_needed")
        return None
    ops.update(op_id, status="completed", result_sha256=intended)
    if kind == "sync_apply":
        scale = float(params["scale"])
        return (
            f"Synchronized ({offset_text_short(int(params['offset_ms']))}"
            + (f", scale ×{scale:.6f}" if scale != 1.0 else "")
            + f"), previous version backed up; published via {method}"
        )
    if kind == "timing_adjust":
        return (
            f"Timing adjusted ({offset_text_short(int(params['offset_ms']))}), previous version "
            f"backed up; published via {method}"
        )
    return f"Restored backup {params['backup_id'][:8]}; previous version backed up ({method})"
