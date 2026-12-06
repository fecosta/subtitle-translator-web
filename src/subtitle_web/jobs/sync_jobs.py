"""Auto Sync analysis jobs (``sync_analyze``): read-only on media, one item per subtitle.

Each item runs one bounded FFsubsync analysis (``SyncService.run_analysis``)
and records its result in ``sync_analyses``. A completed analysis is a
``done`` item whatever its classification (the classification is the result);
only an analysis that could not run is ``failed``. Nothing in the media
library is written: applying a result is a separate ``sync_apply`` job.
"""

from __future__ import annotations

import time
from typing import Any

from ..paths import PathRejected
from ..sanitize import safe_error
from ..storage import StorageUnavailable
from . import store as js


def run_sync_analysis(ctx: Any) -> None:
    from .runners import _escalate_if_storage_down

    deps = ctx.deps
    service = deps.sync
    pending = deps.store.pending_items(ctx.job_id)
    already = max(0, int(ctx.job.get("total_items") or 0) - len(pending))
    for index, item in enumerate(pending):
        ctx.check_control()
        deps.storage.require_ok()
        deps.store.update_item(item["id"], status=js.ITEM_RUNNING, started_at=time.time())
        ctx.progress(force=True, current_item=item["label"], processed_items=already + index)
        try:
            status, reason, validation = service.run_analysis(ctx, item)
        except StorageUnavailable:
            raise
        except (OSError, PathRejected) as exc:
            _escalate_if_storage_down(deps, exc)
            status, reason, validation = js.ITEM_FAILED, safe_error(exc), {}
        deps.store.update_item(
            item["id"],
            status=status,
            reason=reason,
            validation=validation or None,
            finished_at=time.time(),
        )
        ctx.log("error" if status == js.ITEM_FAILED else "info", f"{item['label']}: {reason}")
    ctx.progress(force=True, processed_items=ctx.job["total_items"], current_item=None)


def run_speech_verification(ctx: Any) -> None:
    """Advanced Speech Verification (``sync_verify``, v1.4.1): one analysis, read-only.

    Reads six short samples of the analyzed audio stream and writes only the
    verification record (``speech_verifications``) and, for a potential
    textual timing mismatch, the analysis's ``blocked`` status.
    """
    from .runners import _escalate_if_storage_down

    deps = ctx.deps
    if deps.speech is None:
        raise RuntimeError("Advanced Speech Verification is not set up")
    for item in deps.store.pending_items(ctx.job_id):
        ctx.check_control()
        deps.storage.require_ok()
        deps.store.update_item(item["id"], status=js.ITEM_RUNNING, started_at=time.time())
        ctx.progress(force=True, current_item=item["label"], processed_items=0)
        try:
            status, reason, validation = deps.speech.run(ctx, item)
        except StorageUnavailable:
            raise
        except (OSError, PathRejected) as exc:
            _escalate_if_storage_down(deps, exc)
            status, reason, validation = js.ITEM_FAILED, safe_error(exc), {}
        deps.store.update_item(
            item["id"],
            status=status,
            reason=reason,
            validation=validation or None,
            finished_at=time.time(),
        )
        ctx.log("error" if status == js.ITEM_FAILED else "info", f"{item['label']}: {reason}")
    ctx.progress(force=True, processed_items=ctx.job["total_items"], current_item=None)
