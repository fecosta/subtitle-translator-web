"""JSON API. Every route except session/login requires an authenticated session;
every state-changing route additionally requires a CSRF token and same-origin."""

from __future__ import annotations

import hashlib
import hmac
import re
import time
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlsplit

import pysubs2
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from subtranslate.exceptions import SubtitleError
from subtranslate.srt import load_subtitles

from .. import CLI_REFERENCE_COMMIT, __version__, installed_cli_commit
from ..auth import SESSION_COOKIE, Session, verify_password
from ..engine import pricing
from ..inventory import CATEGORIES
from ..jobs import store as js
from ..paths import PathRejected, is_within, safe_join
from ..planning import public_plan
from ..spending import spending_summary
from ..storage import publish_no_clobber

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9_-]{8,100}$")
_UPLOAD_NAME_RE = re.compile(r"[^A-Za-z0-9._ ()\[\]-]+")


def services(request: Request) -> Any:
    return request.app.state.services


def _verify_origin(request: Request) -> None:
    host = (request.headers.get("host") or "").lower()
    origin = request.headers.get("origin")
    if origin:
        if origin == "null" or urlsplit(origin).netloc.lower() != host:
            raise HTTPException(403, "Cross-origin request rejected")
        return
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site and fetch_site not in ("same-origin", "none"):
        raise HTTPException(403, "Cross-site request rejected")


def require_session(request: Request) -> Session:
    svc = services(request)
    session = svc.sessions.get(request.cookies.get(SESSION_COOKIE))
    if session is None:
        raise HTTPException(401, "Authentication required")
    if request.method not in SAFE_METHODS:
        _verify_origin(request)
        token = request.headers.get("x-csrf-token") or ""
        if not token or not hmac.compare_digest(token, session.csrf_token):
            raise HTTPException(403, "CSRF token missing or invalid")
    return session


public = APIRouter(prefix="/api")
router = APIRouter()
api = APIRouter(prefix="/api", dependencies=[Depends(require_session)])

# ---------------------------------------------------------------------------
# Session
# ---------------------------------------------------------------------------


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=1000)


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@public.get("/session")
def get_session(request: Request) -> dict[str, Any]:
    svc = services(request)
    session = svc.sessions.get(request.cookies.get(SESSION_COOKIE))
    return {
        "authenticated": session is not None,
        "username": svc.config.admin_username if session else None,
        "csrf_token": session.csrf_token if session else None,
        "auth_configured": svc.config.auth_configured,
    }


@public.post("/login")
def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
    svc = services(request)
    _verify_origin(request)
    client = _client_key(request)
    wait = svc.limiter.retry_after(client)
    if wait > 0:
        raise HTTPException(
            429,
            f"Too many failed sign-in attempts; try again in {int(wait) + 1} s",
            headers={"Retry-After": str(int(wait) + 1)},
        )
    if not svc.config.auth_configured:
        raise HTTPException(503, "Administrator password is not configured on the server")
    user_ok = hmac.compare_digest(body.username.strip(), svc.config.admin_username)
    password_ok = verify_password(body.password, svc.config.admin_password_hash)
    if not (user_ok and password_ok):
        svc.limiter.record_failure(client)
        raise HTTPException(401, "Invalid username or password")
    svc.limiter.record_success(client)
    old = request.cookies.get(SESSION_COOKIE)
    if old:
        svc.sessions.delete(old)
    token, session = svc.sessions.create()
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        samesite="strict",
        secure=svc.config.cookie_secure,
        max_age=svc.config.session_max_seconds,
        path="/",
    )
    return {
        "authenticated": True,
        "username": svc.config.admin_username,
        "csrf_token": session.csrf_token,
    }


@api.post("/logout")
def logout(request: Request, response: Response) -> dict[str, bool]:
    services(request).sessions.delete(request.cookies.get(SESSION_COOKIE))
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"authenticated": False}


# ---------------------------------------------------------------------------
# Status / dashboard
# ---------------------------------------------------------------------------


def _job_view(job: dict[str, Any]) -> dict[str, Any]:
    view = {
        key: job[key]
        for key in (
            "id",
            "type",
            "status",
            "title",
            "created_at",
            "started_at",
            "finished_at",
            "updated_at",
            "total_items",
            "processed_items",
            "current_item",
            "batches_total",
            "batches_done",
            "budget_usd",
            "uncertain_requests",
            "needs_uncertain_ack",
            "error",
            "attempt",
            "paid",
            "input_tokens",
            "output_tokens",
            "cost_usd",
            "cost_unknown",
            "uncertain_cost_estimate_usd",
            "requests",
            "duration_seconds",
            "summary",
            "control",
            "plan_id",
        )
    }
    view["actions"] = _actions(job)
    return view


def _actions(job: dict[str, Any]) -> list[str]:
    status = job["status"]
    actions: list[str] = []
    if status == js.RUNNING and not job["control"]:
        actions += ["pause", "cancel"]
    if status == js.PENDING:
        actions += ["pause", "cancel"]
    if status in (js.PAUSED, js.INTERRUPTED):
        actions += ["resume", "cancel"]
    if status in (js.FAILED, js.PARTIAL):
        actions.append("retry")
    return actions


@api.get("/status")
def status(request: Request) -> dict[str, Any]:
    svc = services(request)
    storage = svc.storage.check()
    libraries = svc.inventory.libraries()
    for library in libraries:
        library["summary"] = svc.inventory.summary(library["key"])
    active = svc.store.list(statuses=[js.PENDING, js.RUNNING, js.PAUSED, js.INTERRUPTED], limit=20)
    recent = svc.store.list(limit=8)
    with svc.db.connect() as conn:
        errors = conn.execute(
            "SELECT e.job_id, e.ts, e.message, j.title FROM job_events e JOIN jobs j "
            "ON j.id = e.job_id WHERE e.level = 'error' ORDER BY e.id DESC LIMIT 8"
        ).fetchall()
    worker = svc.worker
    return {
        "version": __version__,
        "libraries": libraries,
        "totals": {
            "movies": sum(lib["items"] for lib in libraries if lib["kind"] == "movie"),
            "episodes": sum(lib["items"] for lib in libraries if lib["kind"] == "tv"),
        },
        "storage": storage.to_dict(),
        "health": {
            "status": "ok" if worker.alive and storage.ok else "degraded",
            "database": "ok",
            "worker_alive": worker.alive,
            "worker_heartbeat": worker.last_heartbeat,
            "current_job_id": worker.current_job_id,
            "ffmpeg": svc.tools["ffmpeg"],
            "ffprobe": svc.tools["ffprobe"],
            "openai_configured": svc.config.openai_configured,
        },
        "jobs": {
            "active": [_job_view(job) for job in active["jobs"]],
            "recent": [_job_view(job) for job in recent["jobs"]],
        },
        "recent_errors": [dict(row) for row in errors],
        "spending": spending_summary(svc.db, days=14, months=6),
    }


@api.get("/storage")
def storage_status(request: Request) -> dict[str, Any]:
    return services(request).storage.check().to_dict()


@api.post("/storage/verify")
def storage_verify(request: Request) -> dict[str, Any]:
    return services(request).storage.check(force=True).to_dict()


@api.get("/spending")
def spending(request: Request) -> dict[str, Any]:
    return spending_summary(services(request).db)


# ---------------------------------------------------------------------------
# Library
# ---------------------------------------------------------------------------


def _library(svc: Any, key: str) -> Any:
    try:
        return svc.config.root(key)
    except KeyError:
        raise HTTPException(404, "Unknown library") from None


def _filters(
    library: str,
    q: str | None,
    category: list[str] | None,
    missing_ptbr: bool,
    ambiguous: bool,
    extractable: bool,
    translatable: bool,
    probe_error: bool,
    show: str | None,
    season: int | None,
) -> dict[str, Any]:
    return {
        "library": library,
        "q": (q or "")[:200],
        "categories": [c for c in (category or []) if c in CATEGORIES],
        "missing_ptbr": missing_ptbr,
        "ambiguous": ambiguous,
        "extractable": extractable,
        "translatable": translatable,
        "probe_error": probe_error,
        "show": show,
        "season": season,
    }


class FilterParams(BaseModel):
    q: str | None = Field(default=None, max_length=200)
    categories: list[str] | None = None
    missing_ptbr: bool = False
    ambiguous: bool = False
    extractable: bool = False
    translatable: bool = False
    probe_error: bool = False
    show: str | None = Field(default=None, max_length=500)
    season: int | None = None


@api.get("/libraries")
def libraries(request: Request) -> list[dict[str, Any]]:
    svc = services(request)
    result = svc.inventory.libraries()
    for library in result:
        library["summary"] = svc.inventory.summary(library["key"])
    return result


@api.get("/library/items")
def library_items(
    request: Request,
    library: str,
    q: str | None = Query(default=None, max_length=200),
    category: list[str] | None = Query(default=None),
    missing_ptbr: bool = False,
    ambiguous: bool = False,
    extractable: bool = False,
    translatable: bool = False,
    probe_error: bool = False,
    show: str | None = Query(default=None, max_length=500),
    season: int | None = None,
    sort: Literal["title", "name", "category", "path", "updated", "episode"] = "title",
    order: Literal["asc", "desc"] = "asc",
    page: int = Query(default=1, ge=1, le=100_000),
    page_size: int = Query(default=50, ge=10, le=200),
) -> dict[str, Any]:
    svc = services(request)
    _library(svc, library)
    params = _filters(
        library,
        q,
        category,
        missing_ptbr,
        ambiguous,
        extractable,
        translatable,
        probe_error,
        show,
        season,
    )
    params.update(sort=sort, order=order, page=page, page_size=page_size)
    return svc.inventory.list_items(params)


@api.get("/library/items/{item_id}")
def library_item(request: Request, item_id: int) -> dict[str, Any]:
    item = services(request).inventory.get_item(item_id)
    if item is None:
        raise HTTPException(404, "Media item not found")
    return item


@api.get("/library/shows")
def library_shows(request: Request, library: str) -> list[dict[str, Any]]:
    svc = services(request)
    _library(svc, library)
    return svc.inventory.shows(library)


@api.get("/library/export")
def library_export(
    request: Request,
    library: str,
    fmt: Literal["json", "csv"] = Query(default="json", alias="format"),
    q: str | None = Query(default=None, max_length=200),
    category: list[str] | None = Query(default=None),
    missing_ptbr: bool = False,
    ambiguous: bool = False,
    extractable: bool = False,
    translatable: bool = False,
    probe_error: bool = False,
    show: str | None = Query(default=None, max_length=500),
    season: int | None = None,
) -> Response:
    svc = services(request)
    _library(svc, library)
    params = _filters(
        library,
        q,
        category,
        missing_ptbr,
        ambiguous,
        extractable,
        translatable,
        probe_error,
        show,
        season,
    )
    content, media_type = svc.inventory.export(params, fmt)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return Response(
        content,
        media_type=media_type,
        headers={"content-disposition": f'attachment; filename="coverage-{library}-{stamp}.{fmt}"'},
    )


@api.get("/library/subtitles")
def library_subtitles(
    request: Request,
    library: str,
    q: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict[str, Any]]:
    """External SRT files from the inventory, for the individual translation picker."""
    svc = services(request)
    _library(svc, library)
    listing = svc.inventory.list_items(
        {"library": library, "q": q, "page": 1, "page_size": 200, "sort": "title"}
    )
    result: list[dict[str, Any]] = []
    for summary in listing["items"]:
        if summary["external_count"] == 0:
            continue
        item = svc.inventory.get_item(summary["id"])
        for sub in item["external"]:
            result.append(
                {
                    "item_id": item["id"],
                    "title": item["title"],
                    "display_name": item["display_name"],
                    "rel_path": item["rel_path"],
                    "filename": sub["filename"],
                    "language_tag": sub["language_tag"],
                    "attributes": sub["attributes"],
                    "is_english": sub["is_english"],
                    "is_specialized_variant": sub["is_specialized_variant"],
                }
            )
            if len(result) >= limit:
                return result
    return result


class ScanBody(BaseModel):
    libraries: list[str] | None = Field(default=None, max_length=10)
    kind: Literal["library", "coverage"] = "library"
    reprobe: bool = False


@api.post("/scans", status_code=202)
def start_scan(body: ScanBody, request: Request, response: Response) -> dict[str, Any]:
    svc = services(request)
    keys = body.libraries or [
        root.key for root in svc.config.roots if svc.inventory.library_prefs(root.key)["enabled"]
    ]
    for key in keys:
        _library(svc, key)
    if not keys:
        raise HTTPException(400, "No enabled libraries to scan")
    storage = svc.storage.check(force=True)
    if not storage.ok:
        raise HTTPException(409, f"Media storage is unavailable: {storage.message}")
    created = svc.store.create_scan_job(kind=body.kind, libraries=keys, reprobe=body.reprobe)
    svc.worker.wake()
    if not created.created:
        response.status_code = 200
    return {"job_id": created.job_id, "created": created.created}


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------


class SingleTranslationBody(BaseModel):
    source_type: Literal["library", "upload"]
    item_id: int | None = None
    filename: str | None = Field(default=None, max_length=1000)
    upload_id: str | None = Field(default=None, max_length=64)
    model: str = Field(max_length=100)
    source_lang: str = Field(max_length=20)
    target_lang: str = Field(max_length=20)
    batch_size: int = Field(ge=1, le=pricing.MAX_BATCH_SIZE)
    destination: Literal["alongside", "download_only"] = "alongside"
    budget_usd: float | None = Field(default=None, gt=0, le=10_000)


class SelectionBody(BaseModel):
    library: str = Field(max_length=50)
    item_ids: list[int] | None = Field(default=None, max_length=20_000)
    all_matching: FilterParams | None = None


class BatchTranslationBody(SelectionBody):
    model: str = Field(max_length=100)
    batch_size: int = Field(ge=1, le=pricing.MAX_BATCH_SIZE)
    include_variants: bool = False
    budget_usd: float | None = Field(default=None, gt=0, le=10_000)


class ExtractionBody(SelectionBody):
    track_overrides: dict[str, dict[str, int]] | None = None


def _selection(svc: Any, body: SelectionBody) -> list[int] | None:
    _library(svc, body.library)
    if body.item_ids is not None:
        if not body.item_ids:
            raise HTTPException(400, "Select at least one media item")
        return body.item_ids
    if body.all_matching is not None:
        params = {"library": body.library, **body.all_matching.model_dump()}
        return svc.inventory.all_ids(params)
    return None


@api.post("/plans/translation", status_code=201)
def plan_translation(body: SingleTranslationBody, request: Request) -> dict[str, Any]:
    svc = services(request)
    source = (
        {"type": "upload", "upload_id": body.upload_id}
        if body.source_type == "upload"
        else {"type": "library", "item_id": body.item_id, "filename": body.filename}
    )
    plan = svc.planner.single_translation(
        source=source,
        model=body.model,
        source_lang=body.source_lang,
        target_lang=body.target_lang,
        batch_size=body.batch_size,
        destination=body.destination,
        budget_usd=body.budget_usd,
    )
    return public_plan(plan)


@api.post("/plans/batch-translation", status_code=201)
def plan_batch_translation(body: BatchTranslationBody, request: Request) -> dict[str, Any]:
    svc = services(request)
    plan = svc.planner.batch_translation(
        library=body.library,
        item_ids=_selection(svc, body),
        model=body.model,
        batch_size=body.batch_size,
        include_variants=body.include_variants,
        budget_usd=body.budget_usd,
    )
    return public_plan(plan)


@api.post("/plans/extraction", status_code=201)
def plan_extraction(body: ExtractionBody, request: Request) -> dict[str, Any]:
    svc = services(request)
    plan = svc.planner.extraction(
        library=body.library,
        item_ids=_selection(svc, body),
        track_overrides=body.track_overrides,
    )
    return public_plan(plan)


@api.get("/plans/{plan_id}")
def get_plan(plan_id: int, request: Request) -> dict[str, Any]:
    plan = services(request).planner.get(plan_id)
    if plan is None:
        raise HTTPException(404, "Plan not found")
    return public_plan(plan)


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------


class ConfirmBody(BaseModel):
    plan_id: int
    plan_hash: str = Field(min_length=64, max_length=64)
    confirm: Literal[True]
    idempotency_key: str = Field(min_length=8, max_length=100)


@api.post("/jobs", status_code=201)
def create_job(body: ConfirmBody, request: Request, response: Response) -> dict[str, Any]:
    svc = services(request)
    if not _IDEMPOTENCY_RE.match(body.idempotency_key):
        raise HTTPException(422, "Invalid idempotency key")
    plan = svc.planner.get(body.plan_id)
    if plan is None:
        raise HTTPException(404, "Plan not found")
    if any(
        e.get("source_kind", "library") == "library" or e.get("output_mode") == "alongside"
        for e in plan["body"].get("entries", [])
    ):
        storage = svc.storage.check(force=True)
        if not storage.ok:
            raise HTTPException(409, f"Media storage is unavailable: {storage.message}")
    created = svc.store.create_from_plan(
        plan,
        plan_hash=body.plan_hash,
        idempotency_key=body.idempotency_key,
        openai_configured=svc.config.openai_configured,
    )
    svc.worker.wake()
    if not created.created:
        response.status_code = 200
    job = svc.store.get(created.job_id)
    return {"job": _job_view(job), "created": created.created}


@api.get("/jobs")
def list_jobs(
    request: Request,
    status: list[str] | None = Query(default=None),
    type: list[str] | None = Query(default=None),  # noqa: A002
    page: int = Query(default=1, ge=1, le=100_000),
    page_size: int = Query(default=25, ge=5, le=100),
) -> dict[str, Any]:
    svc = services(request)
    statuses = [s for s in (status or []) if s in js.ALL_STATUSES] or None
    types = [t for t in (type or []) if t in js.JOB_TYPES] or None
    result = svc.store.list(
        statuses=statuses, types=types, limit=page_size, offset=(page - 1) * page_size
    )
    return {
        "jobs": [_job_view(job) for job in result["jobs"]],
        "total": result["total"],
        "page": page,
        "page_size": page_size,
    }


def _job_or_404(svc: Any, job_id: int) -> dict[str, Any]:
    job = svc.store.get(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    return job


def _item_view(item: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    view = {
        key: item.get(key)
        for key in (
            "id",
            "seq",
            "label",
            "status",
            "reason",
            "est_input_tokens",
            "est_output_tokens",
            "est_cost_usd",
            "batches_total",
            "batches_done",
            "entries_total",
            "validation",
            "started_at",
            "finished_at",
            "input_tokens",
            "output_tokens",
            "cost_usd",
            "requests",
            "uncertain_requests",
            "cost_unknown",
            "output_mode",
            "source_kind",
        )
    }
    output = item.get("output_path")
    view["output_name"] = Path(output).name if output else None
    track = item.get("track")
    if track:
        view["track"] = {
            k: track.get(k)
            for k in ("stream_index", "subtitle_stream_index", "codec", "language_tag", "title")
        }
    view["downloadable"] = item["status"] == js.ITEM_DONE and bool(output)
    return view


@api.get("/jobs/{job_id}")
def get_job(job_id: int, request: Request) -> dict[str, Any]:
    svc = services(request)
    job = _job_or_404(svc, job_id)
    items = svc.store.items(job_id)
    view = _job_view(job)
    view["items"] = [_item_view(item, job) for item in items]
    view["item_counts"] = svc.store.item_counts(job_id)
    view["events"] = svc.store.events(job_id)
    view["params"] = job["params"]
    return view


class ResumeBody(BaseModel):
    acknowledge_uncertain: bool = False


def _paid_resume_checks(svc: Any, job: dict[str, Any]) -> None:
    if job["requires_storage"]:
        storage = svc.storage.check(force=True)
        if not storage.ok:
            raise HTTPException(409, f"Media storage is unavailable: {storage.message}")
    if job["paid"]:
        if not svc.config.openai_configured:
            raise HTTPException(409, "OpenAI API key is not configured on the server")
        if job["budget_usd"] is not None:
            spent = svc.store.spent_for_budget(job["id"])
            if spent >= job["budget_usd"]:
                raise HTTPException(
                    409,
                    f"No budget remains (${spent:.4f} of ${job['budget_usd']:.4f} used); "
                    "create a new plan with a higher ceiling",
                )


@api.post("/jobs/{job_id}/resume")
def resume_job(job_id: int, body: ResumeBody, request: Request) -> dict[str, Any]:
    svc = services(request)
    job = _job_or_404(svc, job_id)
    _paid_resume_checks(svc, job)
    svc.store.resume(job_id, acknowledge_uncertain=body.acknowledge_uncertain)
    svc.worker.wake()
    return _job_view(_job_or_404(svc, job_id))


@api.post("/jobs/{job_id}/retry")
def retry_job(job_id: int, body: ResumeBody, request: Request) -> dict[str, Any]:
    svc = services(request)
    job = _job_or_404(svc, job_id)
    _paid_resume_checks(svc, job)
    svc.store.resume(job_id, acknowledge_uncertain=body.acknowledge_uncertain, retry=True)
    svc.worker.wake()
    return _job_view(_job_or_404(svc, job_id))


@api.post("/jobs/{job_id}/pause")
def pause_job(job_id: int, request: Request) -> dict[str, Any]:
    svc = services(request)
    _job_or_404(svc, job_id)
    return _job_view(svc.store.request_control(job_id, "pause"))


@api.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: int, request: Request) -> dict[str, Any]:
    svc = services(request)
    _job_or_404(svc, job_id)
    return _job_view(svc.store.request_control(job_id, "cancel"))


@api.get("/jobs/{job_id}/items/{item_id}/download")
def download_item(job_id: int, item_id: int, request: Request) -> FileResponse:
    svc = services(request)
    _job_or_404(svc, job_id)
    item = svc.store.item(job_id, item_id)
    if item is None or item["status"] != js.ITEM_DONE or not item["output_path"]:
        raise HTTPException(404, "No downloadable output for this item")
    path = Path(item["output_path"])
    allowed = is_within(path, svc.config.outputs_dir) or any(
        is_within(path, root.path) for root in svc.config.roots
    )
    if not allowed or path.suffix.lower() != ".srt":
        raise HTTPException(403, "Output is outside the authorized locations")
    try:
        if not path.is_relative_to(svc.config.outputs_dir):
            root = next(r for r in svc.config.roots if is_within(path, r.path))
            safe_join(root.path, path.relative_to(root.path).as_posix())
        elif path.is_symlink() or not path.is_file():
            raise PathRejected("Output is not a regular file")
    except (PathRejected, OSError):
        raise HTTPException(404, "Output file is no longer available") from None
    name = path.name
    ascii_name = name.encode("ascii", "replace").decode().replace('"', "_")
    return FileResponse(
        path,
        media_type="application/x-subrip",
        headers={
            "content-disposition": f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(name)}"
        },
    )


# ---------------------------------------------------------------------------
# Uploads
# ---------------------------------------------------------------------------


def _clean_upload_name(name: str) -> str:
    base = Path(name.replace("\\", "/")).name
    base = _UPLOAD_NAME_RE.sub("_", base).strip(" .") or "subtitle.srt"
    if not base.lower().endswith(".srt"):
        base += ".srt"
    if len(base) > 150:
        base = base[:146] + ".srt"
    return base


@api.post("/uploads", status_code=201)
async def upload(request: Request, file: Annotated[UploadFile, File()]) -> dict[str, Any]:
    svc = services(request)
    name = _clean_upload_name(file.filename or "subtitle.srt")
    if not (file.filename or "").lower().endswith(".srt"):
        raise HTTPException(415, "Only .srt files can be uploaded")
    limit = svc.config.max_upload_bytes
    data = bytearray()
    while chunk := await file.read(64 * 1024):
        data.extend(chunk)
        if len(data) > limit:
            raise HTTPException(413, f"Upload exceeds {limit // (1024 * 1024)} MB")
    if not data:
        raise HTTPException(400, "Empty upload")

    upload_id = uuid.uuid4().hex
    directory = svc.config.uploads_dir / upload_id
    directory.mkdir(parents=True, mode=0o700)
    tmp = directory / ".incoming"
    tmp.write_bytes(bytes(data))
    try:
        try:
            detected = pysubs2.load(str(tmp))
            if getattr(detected, "format", None) != "srt":
                raise SubtitleError("File is not in SubRip (SRT) format")
            entries = load_subtitles(tmp)
        except (SubtitleError, Exception) as exc:  # noqa: BLE001 - untrusted input
            raise HTTPException(422, f"Invalid SRT file: {str(exc)[:200]}") from None
        final = directory / name
        publish_no_clobber(tmp, final)
    except BaseException:
        for leftover in directory.glob("*"):
            leftover.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)
        directory.rmdir()
        raise
    digest = hashlib.sha256(bytes(data)).hexdigest()
    with svc.db.transaction() as conn:
        conn.execute(
            "INSERT INTO uploads(id, original_name, stored_path, size, sha256, entries, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (upload_id, name, str(final), len(data), digest, len(entries), time.time()),
        )
    return {"upload_id": upload_id, "filename": name, "size": len(data), "entries": len(entries)}


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

DEFAULTS = {
    "defaults.model": pricing.DEFAULT_MODEL,
    "defaults.source_lang": pricing.DEFAULT_SOURCE_LANG,
    "defaults.target_lang": pricing.DEFAULT_TARGET_LANG,
    "defaults.batch_size": pricing.DEFAULT_BATCH_SIZE,
    "defaults.budget_usd": 2.0,
    "prefs.page_size": 50,
}


def _setting(svc: Any, key: str) -> Any:
    return svc.db.get_setting(key, DEFAULTS.get(key))


@api.get("/settings")
def get_settings(request: Request) -> dict[str, Any]:
    svc = services(request)
    config = svc.config
    return {
        "defaults": {
            "model": _setting(svc, "defaults.model"),
            "source_lang": _setting(svc, "defaults.source_lang"),
            "target_lang": _setting(svc, "defaults.target_lang"),
            "batch_size": _setting(svc, "defaults.batch_size"),
            "budget_usd": _setting(svc, "defaults.budget_usd"),
        },
        "preferences": {"page_size": _setting(svc, "prefs.page_size")},
        "models": pricing.supported_models(config.extra_models),
        "languages": pricing.supported_languages(),
        "max_batch_size": pricing.MAX_BATCH_SIZE,
        "libraries": svc.inventory.libraries(),
        "storage": {
            "mount_point": str(config.storage.mount_point) if config.storage.mount_point else None,
            "expected_fstype": config.storage.fstype,
            "expected_source": config.storage.source,
            "verification_required": config.storage.required,
            "status": svc.storage.check().to_dict(),
        },
        "openai": {
            "configured": config.openai_configured,
            "timeout_seconds": config.openai_timeout_seconds,
            "sdk_retries": 0,
            "cli_max_retries": 3,
        },
        "security": {
            "username": config.admin_username,
            "cookie_secure": config.cookie_secure,
            "session_idle_hours": round(config.session_idle_seconds / 3600, 2),
            "allowed_hosts": list(config.allowed_hosts),
        },
        "limits": {"max_upload_mb": round(config.max_upload_bytes / 1024 / 1024, 2)},
        "about": {
            "version": __version__,
            "cli_reference_commit": CLI_REFERENCE_COMMIT,
            "cli_installed_commit": installed_cli_commit(),
            "ffmpeg": svc.tools["ffmpeg"],
            "ffprobe": svc.tools["ffprobe"],
        },
    }


class LibraryPrefs(BaseModel):
    enabled: bool
    subpath: str = Field(default="", max_length=1000)


class SettingsBody(BaseModel):
    model: str | None = Field(default=None, max_length=100)
    source_lang: str | None = Field(default=None, max_length=20)
    target_lang: str | None = Field(default=None, max_length=20)
    batch_size: int | None = Field(default=None, ge=1, le=pricing.MAX_BATCH_SIZE)
    budget_usd: float | None = Field(default=None, ge=0, le=10_000)
    clear_budget: bool = False
    page_size: int | None = Field(default=None, ge=10, le=200)
    libraries: dict[str, LibraryPrefs] | None = None


@api.put("/settings")
def put_settings(body: SettingsBody, request: Request) -> dict[str, Any]:
    svc = services(request)
    values: dict[str, Any] = {}
    if body.model is not None:
        if not pricing.model_allowed(body.model, svc.config.extra_models):
            raise HTTPException(422, "Unsupported model")
        values["defaults.model"] = body.model
    for field, key in (
        ("source_lang", "defaults.source_lang"),
        ("target_lang", "defaults.target_lang"),
    ):
        value = getattr(body, field)
        if value is not None:
            try:
                values[key] = pricing.validate_language(value)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
    if body.batch_size is not None:
        values["defaults.batch_size"] = body.batch_size
    if body.clear_budget:
        values["defaults.budget_usd"] = None
    elif body.budget_usd is not None:
        values["defaults.budget_usd"] = round(body.budget_usd, 4) or None
    if body.page_size is not None:
        values["prefs.page_size"] = body.page_size
    for key, prefs in (body.libraries or {}).items():
        root = _library(svc, key)
        subpath = prefs.subpath.strip().strip("/")
        if subpath:
            storage = svc.storage.check(force=True)
            if not storage.ok:
                raise HTTPException(409, "Media storage is unavailable; cannot validate the path")
            try:
                target = safe_join(root.path, subpath)
            except PathRejected as exc:
                raise HTTPException(422, f"Invalid library folder: {exc}") from None
            if not target.is_dir():
                raise HTTPException(422, "Library folder must be a directory")
        values[f"library.{key}.enabled"] = prefs.enabled
        values[f"library.{key}.subpath"] = subpath
    if values:
        svc.db.set_settings(values)
    return get_settings(request)


router.include_router(public)
router.include_router(api)
