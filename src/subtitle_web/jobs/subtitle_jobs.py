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

A ``subtitle_delete`` job uses the same states: ``pending``/``backing_up`` (backup
not yet verified or verified but the file untouched) and ``publishing`` (the
``unlink`` may or may not have happened: resuming compares the file with the
approved identity and hash, and a missing file is accepted only with a verified
backup of the approved content).
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from functools import partial
from pathlib import Path
from typing import Any

from ..engine.timing import TimingError, offset_text_short, shift_srt, transform_srt
from ..paths import PathRejected
from ..sanitize import safe_error
from ..storage import StorageUnavailable, run_bounded
from ..subtitles import (
    DELETE_REASON,
    BackupError,
    ConflictingOperation,
    ReplaceFailed,
    SubtitleChanged,
    _exists_at,
    _read_at,
    current_state,
    identity,
    read_library_file,
    replace_subtitle,
    sha256,
    verified_backup,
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
        if kind == "subtitle_restore":
            # The restored bytes are not the ones whose language was verified.
            deps.inventory.verifications.forget(params["library"], params["subtitle_rel"])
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


def run_subtitle_delete(ctx: Any) -> None:
    """Delete one approved external subtitle after a verified backup (never a video)."""
    from .runners import _escalate_if_storage_down, _revalidate

    deps = ctx.deps
    params = ctx.job["params"].get("job") or {}
    for item in deps.store.pending_items(ctx.job_id):
        ctx.check_control()
        deps.storage.require_ok()
        deps.store.update_item(item["id"], status=js.ITEM_RUNNING, started_at=time.time())
        ctx.progress(force=True, current_item=item["label"], processed_items=0)
        path = Path(item["output_path"])

        def fail(reason: str, _item=item) -> None:
            deps.store.update_item(
                _item["id"], status=js.ITEM_FAILED, reason=reason, finished_at=time.time()
            )
            ctx.log("error", f"{_item['label']}: {reason}")

        try:
            _revalidate(deps.config, path, must_exist=False)
            outcome = _delete(ctx, params, item, path)
        except StorageUnavailable:
            raise
        except (OSError, PathRejected) as exc:
            _escalate_if_storage_down(deps, exc)
            fail(f"{safe_error(exc)}; the subtitle was not removed by this attempt")
            continue
        if outcome is None:
            continue
        # The file is gone and the backup is recorded: what follows only refreshes views
        # and can never cause a second removal (a completed operation is never replayed).
        note = ""
        try:
            deps.inventory.verifications.forget(params["library"], params["subtitle_rel"])
            if not deps.inventory.refresh_item(params["library"], params["item_key"]):
                note = "; the inventory could not be refreshed, rescan the library"
        except Exception as exc:  # noqa: BLE001 - never turn a finished deletion into a failure
            note = f"; the inventory refresh failed ({safe_error(exc)}), rescan the library"
        deps.store.update_item(
            item["id"], status=js.ITEM_DONE, reason=outcome + note, finished_at=time.time()
        )
        ctx.log("info", f"{item['label']}: {outcome}{note}")
    ctx.progress(force=True, processed_items=ctx.job["total_items"], current_item=None)


def _delete(ctx: Any, params: dict[str, Any], item: dict[str, Any], path: Path) -> str | None:
    """Run (or resume) the deletion. Returns the success message, or None when it failed."""
    deps = ctx.deps
    ops, backups = deps.ops, deps.backups
    expected = params["expected_sha256"]
    approved = (params["inode"], params["size"], params["mtime_ns"])  # same order as identity()
    name = path.name

    def fail(op_id: int | None, reason: str, *, status: str = "failed") -> None:
        if op_id is not None:
            ops.update(op_id, status=status, message=reason)
        deps.store.update_item(
            item["id"], status=js.ITEM_FAILED, reason=reason, finished_at=time.time()
        )
        ctx.log("error", f"{item['label']}: {reason}")

    def own_backup(op_id: int) -> dict[str, Any] | None:
        for known in backups.for_subtitle(params["library"], params["subtitle_rel"]):
            if known["operation_id"] == op_id and known["sha256"] == expected:
                found = verified_backup(backups, known["backup_id"], expected)
                if found is not None:
                    return found
        return None

    op = ops.for_job(ctx.job_id)
    if op is not None and op["kind"] != "subtitle_delete":
        op = None
    if op is not None and op["status"] == "completed":
        return "Already deleted (the earlier attempt completed); the backup stays in History"
    stopped = None
    if op is not None and op["status"] not in ("pending", "backing_up", "publishing"):
        stopped = op if op["status"] == "recovery_needed" else None
        op = None  # an earlier attempt ended; a new operation record is needed
    if op is None:
        try:
            dir_fd = deps.storage.open_destination_dir(path)
            try:
                missing = not _exists_at(name, dir_fd)
            finally:
                os.close(dir_fd)
        except FileNotFoundError:
            missing = True
        if (
            missing
            and stopped is not None
            and stopped.get("backup_id")
            and verified_backup(backups, stopped["backup_id"], expected) is not None
        ):
            ops.update(
                stopped["id"],
                status="completed",
                message="Reconciled: the subtitle was already removed and its backup is verified",
            )
            return "Recovered: the subtitle was already removed (verified backup kept)"
        try:
            op_id = ops.start(
                kind="subtitle_delete",
                library_key=params["library"],
                item_key=params["item_key"],
                subtitle_rel=params["subtitle_rel"],
                filename=name,
                expected_sha256=expected,
                job_id=ctx.job_id,
                plan_id=ctx.job.get("plan_id"),
            )
        except ConflictingOperation as exc:
            fail(None, str(exc))
            return None
        op = ops.get(op_id)
    op_id = op["id"]

    dir_fd = deps.storage.open_destination_dir(path)  # NAS identity + no-follow directory handle
    try:
        try:
            data, st = _read_at(name, dir_fd)
        except FileNotFoundError:
            backup = own_backup(op_id)
            if op["status"] == "publishing" and backup is not None:
                ops.update(
                    op_id,
                    status="completed",
                    message="Recovered after an interruption: the subtitle was already removed",
                )
                return "Recovered: the subtitle was already removed (verified backup kept)"
            fail(op_id, "The subtitle no longer exists; nothing was removed by this job")
            return None
        except (SubtitleChanged, PathRejected) as exc:
            fail(op_id, f"{safe_error(exc)}; it was not removed")
            return None
        if identity(st) != approved or sha256(data) != expected:
            fail(
                op_id,
                "The subtitle is not the file that was approved (it was changed or replaced); "
                "it was not removed",
            )
            return None

        # ---- durable, verified backup of exactly the approved content (before any removal)
        ctx.check_control()
        backup = own_backup(op_id)
        if backup is None:
            ops.update(op_id, status="backing_up")
            try:
                created = backups.create(
                    data,
                    library_key=params["library"],
                    item_key=params["item_key"],
                    subtitle_rel=params["subtitle_rel"],
                    reason=DELETE_REASON,
                    operation_id=op_id,
                )
            except BackupError as exc:
                fail(op_id, f"{exc}; the subtitle was not removed")
                return None
            backup = verified_backup(backups, created["backup_id"], expected)
            if backup is None:
                fail(op_id, "Backup verification failed; the subtitle was not removed")
                return None
            ctx.log(
                "info", f"Backup {backup['backup_id'][:8]} created and verified ({DELETE_REASON})"
            )
        ops.update(op_id, backup_id=backup["backup_id"])

        # ---- removal: record intent, re-check directory and file, unlink that one name
        ctx.check_control()
        ops.update(op_id, status="publishing")
        try:
            deps.storage.verify_destination_dir(path, dir_fd)
            again, now = _read_at(name, dir_fd)
            if identity(now) != identity(st) or sha256(again) != expected:
                raise SubtitleChanged("The subtitle was modified during the operation")
            last = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if identity(last) != identity(st):
                raise SubtitleChanged("The subtitle was replaced during the operation")
        except FileNotFoundError:
            fail(op_id, "The subtitle disappeared before removal; it was not removed by this job")
            return None
        except (SubtitleChanged, PathRejected) as exc:
            fail(op_id, f"{safe_error(exc)}; it was not removed")
            return None
        try:
            os.unlink(name, dir_fd=dir_fd)
        except OSError as exc:
            if _exists_at(name, dir_fd):
                fail(
                    op_id,
                    f"The NAS refused to remove the subtitle ({exc.strerror or exc}); "
                    "it is unchanged and its backup is kept",
                )
                return None
        if _exists_at(name, dir_fd):
            fail(
                op_id,
                "A file with this name is present after removal; it was not touched. "
                "Check it against the backup before acting",
                status="recovery_needed",
            )
            return None
        with contextlib.suppress(OSError):
            os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    ops.update(op_id, status="completed")
    return f"Deleted; verified backup {backup['backup_id'][:8]} kept (restore it from History)"


def reconcile_deletions(deps: Any) -> int:
    """Record as completed a removal that finished right before a crash.

    Only an interrupted ``publishing`` delete is considered, and a missing file proves
    nothing by itself: the expected NAS must be verified, the file must be absent from
    its folder on that NAS, and the backup must still match the approved hash. Anything
    else stays as it is for the explicit resume, which repeats every check. Never
    changes the library.

    The worker runs it once, before its first job: every look at the NAS up to the
    decision is time-bounded, startup never waits for it, and it cannot overlap a job.
    """
    with deps.db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM subtitle_operations WHERE kind = 'subtitle_delete' "
            "AND status = 'publishing'"
        ).fetchall()
    done = 0
    for row in map(dict, rows):
        try:
            path = deps.config.root(row["library_key"]).path / row["subtitle_rel"]
            # One bounded probe: after a timeout its thread still owns (and closes) the
            # folder handle, its late answer is ignored and the next row fails at once.
            absent = run_bounded(
                "reconcile-deletion",
                partial(_absent_from_verified_folder, deps.storage, path),
                deps.config.storage_probe_timeout,
            )
            if not absent:
                continue  # still there: resuming re-checks it before removal
        except (OSError, PathRejected, StorageUnavailable, KeyError):
            continue
        if verified_backup(deps.backups, row["backup_id"], row["expected_sha256"]) is None:
            continue
        deps.ops.update(
            row["id"],
            status="completed",
            message="Recovered after a restart: the subtitle was already removed",
        )
        with contextlib.suppress(Exception):
            deps.inventory.verifications.forget(row["library_key"], row["subtitle_rel"])
            deps.inventory.refresh_item(row["library_key"], row["item_key"])
        done += 1
    return done


def _absent_from_verified_folder(storage: Any, path: Path) -> bool:
    """Whether ``path`` is missing from its own folder on the verified NAS (read-only)."""
    dir_fd = storage.open_destination_dir(path)  # NAS identity + no-follow directory handle
    try:
        if _exists_at(path.name, dir_fd):
            return False
        storage.verify_destination_dir(path, dir_fd)  # still the NAS, still that folder
        return True
    finally:
        os.close(dir_fd)
