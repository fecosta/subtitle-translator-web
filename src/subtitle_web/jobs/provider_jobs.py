"""OpenSubtitles search and download jobs (sequential, in the single worker).

Download authorization is the only step that consumes provider allowance. Its
state is persisted in ``provider_downloads`` *before* the request, so an
interruption can never lead to a silent second authorization:

``authorizing``  request sent or about to be sent (becomes ``uncertain`` after
                 a restart: resuming then needs explicit acknowledgment);
``authorized``   link received (reused while valid, never re-requested);
``completed``    file validated and published; ``failed``/``rejected``/
``not_sent``/``uncertain``/``expired`` otherwise.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from ..paths import PathRejected
from ..provider.opensubtitles import PROVIDER, ProviderError
from ..provider.service import DownloadInvalid, validate_download, video_fingerprint
from ..sanitize import safe_error
from ..storage import OutputExists, StorageUnavailable
from . import store as js

MAX_CONSECUTIVE_FAILURES = 3


class JobInterrupt(Exception):
    """Stop the job as *interrupted* (resumable by an explicit user action)."""


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


def run_provider_search(ctx: Any) -> None:
    deps = ctx.deps
    provider = deps.provider
    language = (ctx.job["params"].get("job") or {}).get("language", "pt-BR")
    items = deps.store.pending_items(ctx.job_id)
    total = ctx.job["total_items"]
    done_before = total - len(items)
    failures = 0
    for offset, item in enumerate(items):
        ctx.check_control()
        deps.store.update_item(item["id"], status=js.ITEM_RUNNING, started_at=time.time())
        ctx.progress(force=True, current_item=item["label"], processed_items=done_before + offset)
        media = deps.inventory.item_by_key(item["library_key"], item["item_key"])
        if media is None:
            deps.store.update_item(
                item["id"],
                status=js.ITEM_SKIPPED,
                reason="Media item no longer in the inventory",
                finished_at=time.time(),
            )
            continue
        try:
            result = provider.search(media, language, should_stop=ctx.stopped, job_id=ctx.job_id)
        except ProviderError as exc:
            ctx.check_control()
            if exc.kind in ("auth_failed", "not_configured", "blocked"):
                raise RuntimeError(f"OpenSubtitles: {exc}") from None
            if exc.kind == "rate_limited":
                raise JobInterrupt(
                    f"OpenSubtitles rate limit not resolved within bounded retries ({exc}); "
                    "resume the job later"
                ) from None
            failures += 1
            deps.store.update_item(
                item["id"],
                status=js.ITEM_FAILED,
                reason=f"Search failed: {exc}",
                finished_at=time.time(),
            )
            ctx.log("warning", f"{item['label']}: search failed: {exc}")
            if failures >= MAX_CONSECUTIVE_FAILURES:
                raise JobInterrupt(
                    f"OpenSubtitles failed {failures} times in a row ({exc}); resume later"
                ) from None
            continue
        failures = 0
        counts = result.get("counts") or {}
        summary = {
            "match": "Recommended subtitle found",
            "ambiguous": f"{counts.get('eligible', 0)} compatible result(s); choose manually",
            "none": "No compatible result",
        }.get(result["outcome"], result["outcome"])
        deps.store.update_item(
            item["id"], status=js.ITEM_DONE, reason=summary, finished_at=time.time()
        )
    ctx.progress(force=True, processed_items=total, current_item=None)


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------


def _record(deps: Any, **fields: Any) -> int:
    now = time.time()
    fields.update(provider=PROVIDER, created_at=now, updated_at=now)
    with deps.db.transaction() as conn:
        return conn.execute(
            f"INSERT INTO provider_downloads({', '.join(fields)}) VALUES "
            f"({','.join('?' * len(fields))})",
            list(fields.values()),
        ).lastrowid


def _update(deps: Any, row_id: int, **fields: Any) -> None:
    fields["updated_at"] = time.time()
    with deps.db.transaction() as conn:
        conn.execute(
            f"UPDATE provider_downloads SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
            [*fields.values(), row_id],
        )


def maybe_counted(exc: ProviderError) -> bool:
    """Whether a failed ``POST /download`` may still have used allowance.

    Sent requests without a definite rejection: transport errors after sending,
    server errors, and 2xx answers without a usable body.
    """
    return exc.sent and (exc.status is None or exc.status >= 500 or 200 <= exc.status < 300)


def _latest(deps: Any, job_id: int, item_id: int) -> dict[str, Any] | None:
    with deps.db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM provider_downloads WHERE job_id = ? AND job_item_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (job_id, item_id),
        ).fetchone()
    return dict(row) if row is not None else None


def purge_stale_links(db: Any) -> int:
    """Clear download links that can no longer be used (expired or already used)."""
    with db.transaction() as conn:
        return conn.execute(
            "UPDATE provider_downloads SET link = NULL WHERE link IS NOT NULL AND "
            "(link_expires_at IS NULL OR link_expires_at < ? OR status != 'authorized')",
            (time.time(),),
        ).rowcount


def _flag_uncertain(ctx: Any, label: str, reason: str) -> None:
    with ctx.deps.db.transaction() as conn:
        conn.execute(
            "UPDATE jobs SET uncertain_requests = uncertain_requests + 1, "
            "needs_uncertain_ack = 1 WHERE id = ?",
            (ctx.job_id,),
        )
    ctx.log(
        "warning",
        f"{label}: the download authorization outcome is unknown ({reason}); it may have used "
        "allowance. Resuming requires explicit acknowledgment.",
    )


def _unexpected_authorization_error(ctx: Any, row_id: int, label: str, exc: Exception) -> None:
    """Best effort: record an unexpected failure during authorization as uncertain."""
    with contextlib.suppress(Exception):
        _update(
            ctx.deps,
            row_id,
            status="uncertain",
            message=f"Unexpected error during authorization: {safe_error(exc)}",
        )
    with contextlib.suppress(Exception):
        _flag_uncertain(ctx, label, "unexpected error")


def _existing(deps: Any, job_id: int, item_id: int, file_id: int) -> dict[str, Any] | None:
    """A still-valid authorization for this file (this item first, then any job)."""
    with deps.db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM provider_downloads WHERE job_id = ? AND job_item_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (job_id, item_id),
        ).fetchone()
        if row is not None and row["status"] == "authorized":
            return dict(row)
        reusable = conn.execute(
            "SELECT * FROM provider_downloads WHERE provider = ? AND file_id = ? AND status = "
            "'authorized' AND link IS NOT NULL AND link_expires_at > ? ORDER BY id DESC LIMIT 1",
            (PROVIDER, file_id, time.time() + 60),
        ).fetchone()
    return dict(reusable) if reusable is not None else None


def _still_needed(ctx: Any, item: dict[str, Any], language: str, provider: dict[str, Any]):
    """Execution-time revalidation (no allowance used). Returns a skip reason or None."""
    from .runners import _escalate_if_storage_down

    deps = ctx.deps
    video = Path(item["video_path"])
    try:
        if (
            provider.get("video_fingerprint")
            and video_fingerprint(video) != provider["video_fingerprint"]
        ):
            return "The video changed since the plan was approved"
    except OSError as exc:
        _escalate_if_storage_down(deps, exc)
        return f"Video is no longer accessible: {safe_error(exc)}"
    if provider.get("alternative"):
        return None
    if language == "pt-BR" and item["library_key"] and item["item_key"]:
        # Same rule as the planner: only standard PT-BR (external or embedded)
        # makes a download unnecessary. Items needing review stay downloadable.
        current = deps.inventory.item_by_key(item["library_key"], item["item_key"])
        covered = deps.provider.covered(current, language) if current is not None else None
        if covered:
            return covered
    try:
        from ..engine.library import read_directory

        state = read_directory(video.parent)
    except OSError as exc:
        _escalate_if_storage_down(deps, exc)
        return f"Existing subtitles could not be checked: {safe_error(exc)}"
    for sub in state.associated.get(video.stem.lower(), []):
        if sub.attributes:
            continue
        if language == "pt-BR" and sub.is_brazilian_portuguese:
            return "A Brazilian Portuguese subtitle file now exists"
        if language == "en" and sub.is_english:
            return "An English subtitle file now exists"
    return None


def run_provider_download(ctx: Any) -> None:
    from ..engine.output import publish_to_app_dir, publish_to_library
    from .runners import _escalate_if_storage_down, _revalidate

    deps = ctx.deps
    client = deps.provider.client
    params = ctx.job["params"].get("job") or {}
    language = params.get("language", "pt-BR")
    max_bytes = deps.config.opensubtitles.max_download_bytes
    purge_stale_links(deps.db)
    items = deps.store.pending_items(ctx.job_id)
    total = ctx.job["total_items"]
    done_before = total - len(items)
    failures = 0
    for offset, item in enumerate(items):
        ctx.check_control()
        allowance_left: int | None = None
        provider = json.loads(item["track_json"] or "{}")
        file_id = int(provider["file_id"])
        output = Path(item["output_path"])
        alongside = item["output_mode"] == "alongside"
        deps.store.update_item(item["id"], status=js.ITEM_RUNNING, started_at=time.time())
        ctx.progress(force=True, current_item=item["label"], processed_items=done_before + offset)

        def finish(status: str, reason: str, _item=item) -> None:
            deps.store.update_item(
                _item["id"], status=status, reason=reason, finished_at=time.time()
            )
            ctx.log("info" if status != js.ITEM_FAILED else "error", f"{_item['label']}: {reason}")

        # ---- revalidation before any allowance is used
        if alongside:
            deps.storage.require_ok()
            try:
                _revalidate(deps.config, output, must_exist=False)
            except PathRejected as exc:
                _escalate_if_storage_down(deps, exc)
                finish(js.ITEM_SKIPPED, f"Destination rejected: {safe_error(exc)}")
                continue
            if os.path.lexists(output):
                finish(js.ITEM_SKIPPED, f"{output.name} already exists; it was not overwritten")
                continue
            reason = _still_needed(ctx, item, language, provider)
            if reason is not None:
                finish(js.ITEM_SKIPPED, f"Not downloaded: {reason}")
                continue
        ctx.check_control()

        # ---- authorization (allowance) — reuse a valid link, never repeat silently
        latest = _latest(deps, ctx.job_id, item["id"])
        if latest is not None and latest["status"] == "authorizing":
            # An earlier attempt stopped between sending and recording the result.
            _update(
                deps,
                latest["id"],
                status="uncertain",
                message="The earlier authorization attempt ended without a recorded result",
            )
            _flag_uncertain(ctx, item["label"], "an earlier attempt ended without a result")
            deps.store.update_item(item["id"], status=js.ITEM_PENDING)
            raise JobInterrupt(
                "A download authorization ended without a confirmed result; it may have used "
                "download allowance. Resume explicitly to continue."
            )
        existing = _existing(deps, ctx.job_id, item["id"], file_id)
        if (
            existing is not None
            and existing["status"] == "authorized"
            and existing["link"]
            and (existing["link_expires_at"] or 0) > time.time() + 60
        ):
            row_id = existing["id"]
            link = existing["link"]
            if existing["job_item_id"] != item["id"]:
                row_id = _record(
                    deps,
                    job_id=ctx.job_id,
                    job_item_id=item["id"],
                    library_key=item["library_key"],
                    item_key=item["item_key"],
                    file_id=file_id,
                    language=language,
                    variant=provider.get("variant", "standard"),
                    release_name=provider.get("release"),
                    destination=output.name,
                    status="authorized",
                    link=link,
                    link_expires_at=existing["link_expires_at"],
                    message="Reused a still-valid download link (no allowance used)",
                )
                # One live copy of the link at a time.
                _update(deps, existing["id"], link=None, message=f"Link reused by job {ctx.job_id}")
            ctx.log("info", f"{item['label']}: reusing a valid download link (no allowance used)")
        else:
            row_id = _record(
                deps,
                job_id=ctx.job_id,
                job_item_id=item["id"],
                library_key=item["library_key"],
                item_key=item["item_key"],
                file_id=file_id,
                language=language,
                variant=provider.get("variant", "standard"),
                release_name=provider.get("release"),
                destination=output.name,
                status="authorizing",
            )
            try:
                grant = client.request_download(file_id)
                _update(
                    deps,
                    row_id,
                    status="authorized",
                    link=grant.link,
                    link_expires_at=grant.expires_at,
                    remaining=grant.remaining,
                    authorized_at=grant.authorized_at,
                )
            except ProviderError as exc:
                if not exc.sent:
                    _update(deps, row_id, status="not_sent", message=str(exc))
                elif maybe_counted(exc):
                    _update(deps, row_id, status="uncertain", message=str(exc))
                else:
                    _update(deps, row_id, status="rejected", message=str(exc))
                if _handle_authorization_error(ctx, item, exc):
                    break
                failures += exc.status is None or exc.status >= 500
                if failures >= MAX_CONSECUTIVE_FAILURES:
                    raise JobInterrupt(
                        f"OpenSubtitles failed {failures} times in a row; resume later"
                    ) from None
                continue
            except Exception as exc:
                # Anything else (an unreadable reply, a database error) may have happened
                # after the provider counted the download: never leave it looking unsent.
                _unexpected_authorization_error(ctx, row_id, item["label"], exc)
                raise
            link = grant.link
            ctx.log(
                "info",
                f"{item['label']}: download authorized (file {file_id}); remaining allowance: "
                + (str(grant.remaining) if grant.remaining is not None else "not reported"),
            )
            allowance_left = grant.remaining

        # ---- fetch, validate, publish (no allowance involved from here on)
        try:
            raw = client.fetch(link, max_bytes=max_bytes)
            data, entries = validate_download(
                raw, max_bytes=max_bytes, tmp_dir=deps.config.tmp_dir, expected_language=language
            )
        except ProviderError as exc:
            if exc.kind == "not_found":
                _update(deps, row_id, status="expired", link=None, message=str(exc))
            else:
                _update(deps, row_id, message=str(exc))
            finish(
                js.ITEM_FAILED,
                f"Download failed after authorization: {exc}. Retrying the job reuses the "
                "link while it is valid.",
            )
            failures += 1
            if failures >= MAX_CONSECUTIVE_FAILURES:
                raise JobInterrupt("Downloads failed repeatedly; resume later") from None
            continue
        except DownloadInvalid as exc:
            _update(deps, row_id, status="failed", link=None, message=str(exc))
            finish(js.ITEM_FAILED, f"Rejected downloaded file: {exc}")
            continue
        ctx.check_control()
        try:
            if alongside:
                method = publish_to_library(
                    data, output, storage=deps.storage, journal=deps.journal, job_id=ctx.job_id
                )
            else:
                method = publish_to_app_dir(data, output, journal=deps.journal, job_id=ctx.job_id)
        except OutputExists:
            _update(deps, row_id, message="Destination appeared before publishing")
            finish(
                js.ITEM_SKIPPED,
                f"{output.name} appeared before publishing; it was not overwritten (the "
                "authorized link stays reusable while valid)",
            )
            continue
        except PathRejected as exc:
            finish(js.ITEM_SKIPPED, f"Destination rejected: {safe_error(exc)}")
            continue
        except StorageUnavailable:
            raise
        except OSError as exc:
            if alongside:
                _escalate_if_storage_down(deps, exc)
            finish(js.ITEM_FAILED, f"Could not save the subtitle: {safe_error(exc)}")
            continue
        _update(
            deps,
            row_id,
            status="completed",
            link=None,
            content_sha256=hashlib.sha256(data).hexdigest(),
            message=f"Saved {output.name} ({entries} entries)",
        )
        failures = 0
        deps.store.update_item(
            item["id"],
            status=js.ITEM_DONE,
            reason=(
                f"Saved {output.name} ({entries} entries, {method})"
                if alongside
                else f"Ready for browser download ({entries} entries)"
            ),
            entries_total=entries,
            finished_at=time.time(),
        )
        ctx.log("info", f"{item['label']}: saved {output.name} ({entries} entries)")
        if alongside and item["library_key"] and item["item_key"]:
            deps.inventory.refresh_item(item["library_key"], item["item_key"])
        if allowance_left == 0 and offset + 1 < len(items):
            # The provider reported no allowance left: stop instead of asking for a refusal.
            deps.store.mark_items(
                ctx.job_id,
                [js.ITEM_PENDING],
                js.ITEM_SKIPPED,
                "Not started: the provider reported no download allowance left",
            )
            ctx.log("warning", "Stopping: the provider reported no download allowance left")
            break
    ctx.progress(force=True, processed_items=total, current_item=None)


def _handle_authorization_error(ctx: Any, item: dict[str, Any], exc: ProviderError) -> bool:
    """Record a refused/failed authorization. True: stop the remaining downloads."""
    deps = ctx.deps
    store = deps.store
    label = item["label"]
    if exc.kind == "quota_exhausted":
        store.update_item(
            item["id"],
            status=js.ITEM_FAILED,
            reason=f"Not downloaded: {exc}",
            finished_at=time.time(),
        )
        store.mark_items(
            ctx.job_id,
            [js.ITEM_PENDING],
            js.ITEM_SKIPPED,
            "Not started: the OpenSubtitles download allowance is exhausted",
        )
        ctx.log("warning", f"Stopping: download allowance exhausted ({exc})")
        return True
    if exc.kind in ("auth_failed", "not_configured", "blocked"):
        store.update_item(
            item["id"],
            status=js.ITEM_FAILED,
            reason=f"Not downloaded: {exc}",
            finished_at=time.time(),
        )
        store.mark_items(ctx.job_id, [js.ITEM_PENDING], js.ITEM_SKIPPED, f"Not started: {exc}")
        ctx.log("error", f"Stopping: {exc}")
        return True
    if maybe_counted(exc):
        # The authorization may have been counted: never retry it automatically.
        _flag_uncertain(ctx, label, str(exc))
        raise JobInterrupt(
            "A download authorization ended without a confirmed result; it may have used "
            "download allowance. Resume explicitly to continue."
        )
    if exc.kind == "rate_limited":
        raise JobInterrupt(f"Rate limited by OpenSubtitles ({exc}); resume the job later")
    store.update_item(
        item["id"],
        status=js.ITEM_FAILED,
        reason=f"Not downloaded: {exc}",
        finished_at=time.time(),
    )
    ctx.log("error", f"{label}: download refused: {exc}")
    return False
