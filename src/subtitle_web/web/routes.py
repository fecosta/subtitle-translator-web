"""JSON API. Every route except session/login requires an authenticated session;
every state-changing route additionally requires a CSRF token and same-origin."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlsplit

import pysubs2
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, StrictBool
from subtranslate.exceptions import SubtitleError
from subtranslate.srt import load_subtitles

from .. import CLI_REFERENCE_COMMIT, __version__, installed_cli_commit
from ..auth import SESSION_COOKIE, Session, verify_password
from ..engine import pricing
from ..inventory import CATEGORIES, parse_season, season_label
from ..jobs import store as js
from ..paths import PathRejected, is_within, safe_join
from ..planning import public_plan
from ..provider.opensubtitles import LANGUAGES as PROVIDER_LANGUAGES
from ..recommend import recommend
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
    if not svc.config.auth_configured:
        raise HTTPException(503, "Administrator password is not configured on the server")
    wait, stamp = svc.limiter.acquire(client)
    if stamp is None:
        raise HTTPException(
            429,
            f"Too many failed sign-in attempts; try again in {int(wait) + 1} s",
            headers={"Retry-After": str(int(wait) + 1)},
        )
    user_ok = hmac.compare_digest(body.username.strip(), svc.config.admin_username)
    password_ok = verify_password(body.password, svc.config.admin_password_hash)
    if not (user_ok and password_ok):
        raise HTTPException(401, "Invalid username or password")  # attempt stays counted
    svc.limiter.release(client, stamp)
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
    view["category"] = js.JOB_CATEGORIES.get(job["type"], "read_only")
    view["quota"] = job["type"] in js.QUOTA_TYPES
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
        "provider": {
            "configured": svc.provider.configured,
            "enabled": svc.config.opensubtitles.enabled,
            "searches": svc.provider.search_counts(),
            "allowance": svc.provider.view()["allowance"],
            "recent_downloads": svc.provider.recent_downloads(6),
            "last_error": svc.provider.status.get().get("last_error"),
        },
        "subtitle_operations": svc.ops.recent(6),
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


class FilterParams(BaseModel):
    q: str | None = Field(default=None, max_length=200)
    categories: list[str] | None = None
    missing_ptbr: bool = False
    ambiguous: bool = False
    extractable: bool = False
    translatable: bool = False
    probe_error: bool = False
    # Effective PT-BR coverage (external + embedded).
    ptbr_available: bool = False
    ptbr_embedded: bool = False
    ptbr_external: bool = False
    generic_pt: bool = False
    needs_review: bool = False
    not_inspected: bool = False
    discovery_incomplete: bool = False
    extract_ptbr: bool = False
    show: str | None = Field(default=None, max_length=500)
    # A season number (0 = Specials) or "unknown" (episodes without a season).
    season: str | None = Field(default=None, pattern=r"^(?:\d{1,4}|[Uu][Nn][Kk][Nn][Oo][Ww][Nn])$")
    # Items with a recommended OpenSubtitles result (stored, unexpired search).
    provider_match: bool = False


def _filters(library: str, category: list[str] | None, flt: FilterParams) -> dict[str, Any]:
    data = flt.model_dump()
    data.update(
        library=library,
        q=(flt.q or "")[:200],
        categories=[c for c in (category or flt.categories or []) if c in CATEGORIES],
    )
    return data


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
    flt: Annotated[FilterParams, Query()],
    category: list[str] | None = Query(default=None),
    sort: Literal["title", "name", "category", "path", "updated", "episode"] = "title",
    order: Literal["asc", "desc"] = "asc",
    page: int = Query(default=1, ge=1, le=100_000),
    page_size: int = Query(default=50, ge=10, le=200),
) -> dict[str, Any]:
    svc = services(request)
    _library(svc, library)
    params = _filters(library, category, flt)
    params.update(sort=sort, order=order, page=page, page_size=page_size)
    result = svc.inventory.list_items(params)
    _attach_recommendations(svc, library, result["items"])
    return result


def _searching_keys(svc: Any, library: str) -> set[str]:
    with svc.db.connect() as conn:
        rows = conn.execute(
            "SELECT i.item_key FROM job_items i JOIN jobs j ON j.id = i.job_id WHERE "
            "j.type = 'provider_search' AND j.status IN ('pending','running') AND "
            "i.status IN ('pending','running') AND i.library_key = ?",
            (library,),
        ).fetchall()
    return {row["item_key"] for row in rows}


def _attach_recommendations(svc: Any, library: str, items: list[dict[str, Any]]) -> None:
    if not items:
        return
    keys = [item["item_key"] for item in items if item.get("item_key")]
    searches = svc.provider.searches_for(library, keys, "pt-BR") if keys else {}
    searching = _searching_keys(svc, library)
    for item in items:
        search = searches.get(item.get("item_key"))
        item["provider_search"] = search
        item["recommendation"] = recommend(
            item,
            search,
            provider_configured=svc.provider.configured,
            searching=item.get("item_key") in searching,
        )


@api.get("/library/items/{item_id}")
def library_item(request: Request, item_id: int) -> dict[str, Any]:
    svc = services(request)
    item = svc.inventory.get_item(item_id)
    if item is None:
        raise HTTPException(404, "Media item not found")
    _attach_recommendations(svc, item["library"], [item])
    item["season_label"] = season_label(item["season"]) if item["kind"] == "episode" else None
    item["backups"] = len(svc.backups.for_item(item["library"], item["item_key"]))
    item["auto_sync"] = svc.config.autosync.enabled
    return item


@api.get("/library/shows")
def library_shows(request: Request, library: str) -> list[dict[str, Any]]:
    svc = services(request)
    _library(svc, library)
    return svc.inventory.shows(library)


@api.get("/library/seasons")
def library_seasons(
    request: Request, library: str, show: str | None = Query(default=None, max_length=500)
) -> list[dict[str, Any]]:
    """Seasons present in the inventory (of one show, or of every show)."""
    svc = services(request)
    _library(svc, library)
    return svc.inventory.seasons(library, show or None)


@api.get("/library/export")
def library_export(
    request: Request,
    library: str,
    flt: Annotated[FilterParams, Query()],
    fmt: Literal["json", "csv"] = Query(default="json", alias="format"),
    category: list[str] | None = Query(default=None),
) -> Response:
    svc = services(request)
    _library(svc, library)
    params = _filters(library, category, flt)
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
                    "coverage_status": item["coverage_status"],
                    "coverage_reason": item["coverage_reason"],
                }
            )
            if len(result) >= limit:
                return result
    return result


class ScopeBody(BaseModel):
    """What the user sees as the operation scope; the server re-checks it."""

    kind: Literal["selection", "all_matching", "season", "show", "library"] = "selection"
    show: str | None = Field(default=None, max_length=500)
    season: str | None = Field(default=None, pattern=r"^(?:\d{1,4}|[Uu][Nn][Kk][Nn][Oo][Ww][Nn])$")
    count: int | None = Field(default=None, ge=0, le=100_000)


class ScanBody(BaseModel):
    libraries: list[str] | None = Field(default=None, max_length=10)
    kind: Literal["library", "coverage"] = "library"
    reprobe: bool = False
    # Coverage discovery limited to a show/season or to selected items.
    scope: ScopeBody | None = None
    item_ids: list[int] | None = Field(default=None, max_length=20_000)
    item_keys: dict[str, str] | None = Field(default=None, max_length=20_000)
    all_matching: FilterParams | None = None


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
    if body.scope is not None or body.item_ids is not None or body.all_matching is not None:
        if body.kind != "coverage" or len(keys) != 1:
            raise HTTPException(400, "Scoped discovery needs kind 'coverage' and one library")
        selection = SelectionBody(
            library=keys[0],
            item_ids=body.item_ids,
            item_keys=body.item_keys,
            all_matching=body.all_matching if body.item_ids is None else None,
            scope=body.scope,
        )
        ids, scope = _selection(svc, selection)
        rows = svc.inventory.get_rows(keys[0], ids)
        if not rows:
            raise HTTPException(400, "No media items in this scope")
        created = svc.store.create_scan_job(
            kind="coverage",
            libraries=keys,
            reprobe=body.reprobe,
            scope=scope,
            scoped_items=[
                (
                    row["item_key"],
                    f"{row['rel_dir']}/{row['display_name']}"
                    if row["rel_dir"]
                    else row["display_name"],
                )
                for row in rows
            ],
        )
        svc.worker.wake()
        if not created.created:
            response.status_code = 200
        return {"job_id": created.job_id, "created": created.created, "scope": scope}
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
    # Explicit, per-operation retranslation although target subtitles exist.
    override_existing: bool = False


class SelectionBody(BaseModel):
    library: str = Field(max_length=50)
    item_ids: list[int] | None = Field(default=None, max_length=20_000)
    # {id: item_key} as listed when the items were selected: ids may be reused
    # by other items after a rescan, item keys identify the media item itself.
    item_keys: dict[str, str] | None = Field(default=None, max_length=20_000)
    all_matching: FilterParams | None = None
    # The scope shown to the user (show/season filter in force when selecting).
    scope: ScopeBody | None = None


class BatchTranslationBody(SelectionBody):
    model: str = Field(max_length=100)
    batch_size: int = Field(ge=1, le=pricing.MAX_BATCH_SIZE)
    include_variants: bool = False
    budget_usd: float | None = Field(default=None, gt=0, le=10_000)


class VerifyLanguageBody(SelectionBody):
    # One subtitle of the (single) selected item; omitted: every labelled subtitle in scope.
    filename: str | None = Field(default=None, max_length=1000)


class ExtractionBody(SelectionBody):
    track_overrides: dict[str, dict[str, int]] | None = None
    language: Literal["en", "pt-BR"] = "en"


def _norm_season(value: str | None) -> str | None:
    season = parse_season(value)
    return None if season is None else str(season)


def _selection(svc: Any, body: SelectionBody) -> tuple[list[int] | None, dict[str, Any]]:
    """Selected item ids and the scope record stored in the plan.

    The server enforces the scope independently of the browser: explicitly
    selected ids must all exist in the library and lie inside the declared
    show/season (a stale or out-of-scope selection is refused, never silently
    trimmed), and an "all matching" selection must use the declared scope.
    """
    root = _library(svc, body.library)
    scope = body.scope
    show = (scope.show if scope else None) or None
    season = _norm_season(scope.season) if scope else None
    if season is not None and root.kind != "tv":
        raise HTTPException(400, "Season scope applies to TV libraries only")
    record: dict[str, Any] = {
        "library": body.library,
        "kind": scope.kind if scope else ("selection" if body.item_ids else "library"),
        "show": show,
        "season": season,
        "season_label": season_label(parse_season(season)) if season is not None else None,
    }
    if body.item_ids is not None:
        if not body.item_ids:
            raise HTTPException(400, "Select at least one media item")
        ids = list(dict.fromkeys(body.item_ids))
        outside = svc.inventory.scope_mismatches(
            body.library, ids, show, season, item_keys=body.item_keys
        )
        if outside:
            raise HTTPException(
                409,
                f"{len(outside)} selected item(s) are no longer in "
                + ("this scope" if show or season is not None else "the library")
                + " (the inventory changed or the filter changed); refresh and select again",
            )
        record["count"] = len(ids)
        _check_declared(scope, len(ids))
        return ids, record
    if body.all_matching is not None:
        flt = body.all_matching
        if scope is not None and ((flt.show or None) != show or _norm_season(flt.season) != season):
            raise HTTPException(409, "The filter does not match the declared scope; refresh")
        params = {"library": body.library, **flt.model_dump()}
        ids = svc.inventory.all_ids(params)
        record["count"] = len(ids)
        record["filtered"] = True
        _check_declared(scope, len(ids))
        return ids, record
    if show or season is not None:
        params = {"library": body.library, "show": show, "season": season}
        ids = svc.inventory.all_ids(params)
        record["count"] = len(ids)
        _check_declared(scope, len(ids))
        return ids, record
    return None, record


def _check_declared(scope: ScopeBody | None, count: int) -> None:
    if scope is not None and scope.count is not None and scope.count != count:
        raise HTTPException(
            409,
            f"The scope now contains {count} item(s), not the {scope.count} shown; review the "
            "selection again",
        )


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
        override_existing=body.override_existing,
    )
    return public_plan(plan)


@api.post("/plans/batch-translation", status_code=201)
def plan_batch_translation(body: BatchTranslationBody, request: Request) -> dict[str, Any]:
    svc = services(request)
    ids, scope = _selection(svc, body)
    plan = svc.planner.batch_translation(
        library=body.library,
        item_ids=ids,
        model=body.model,
        batch_size=body.batch_size,
        include_variants=body.include_variants,
        budget_usd=body.budget_usd,
        scope=scope,
    )
    return public_plan(plan)


@api.post("/plans/extraction", status_code=201)
def plan_extraction(body: ExtractionBody, request: Request) -> dict[str, Any]:
    svc = services(request)
    ids, scope = _selection(svc, body)
    plan = svc.planner.extraction(
        library=body.library,
        item_ids=ids,
        track_overrides=body.track_overrides,
        language=body.language,
        scope=scope,
    )
    return public_plan(plan)


@api.post("/plans/language-verification", status_code=201)
def plan_language_verification(body: VerifyLanguageBody, request: Request) -> dict[str, Any]:
    svc = services(request)
    ids, scope = _selection(svc, body)
    plan = svc.planner.language_verification(
        library=body.library, item_ids=ids, filename=body.filename, scope=scope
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
    # Required (in addition to ``confirm``) for plans that retranslate despite
    # existing target-language subtitles.
    override_confirmed: bool = False
    # Required (in addition to ``confirm``) for an Auto Sync result whose
    # localized synchronization could not be verified (individual review).
    review_acknowledged: StrictBool = False
    # Required for a translation plan whose source language could not be confirmed.
    language_acknowledged: StrictBool = False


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
    if plan["kind"] == "sync_verify":
        raise HTTPException(409, "Advanced speech verification is started from its result")
    created = svc.store.create_from_plan(
        plan,
        plan_hash=body.plan_hash,
        idempotency_key=body.idempotency_key,
        openai_configured=svc.config.openai_configured,
        override_confirmed=body.override_confirmed,
        review_acknowledged=body.review_acknowledged,
        language_acknowledged=body.language_acknowledged,
        # v1.4.1: never while a speech verification of one of its results runs.
        guard=svc.speech.apply_guard(plan)
        if plan["kind"] == "sync_apply"
        else svc.subtitles.delete_guard(plan)
        if plan["kind"] == "subtitle_delete"
        else None,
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
    category: list[str] | None = Query(default=None),
    page: int = Query(default=1, ge=1, le=100_000),
    page_size: int = Query(default=25, ge=5, le=100),
) -> dict[str, Any]:
    svc = services(request)
    statuses = [s for s in (status or []) if s in js.ALL_STATUSES] or None
    types = [t for t in (type or []) if t in js.JOB_TYPES] or None
    if category:
        by_category = [t for t in sorted(js.JOB_TYPES) if js.JOB_CATEGORIES.get(t) in category]
        types = [t for t in types if t in by_category] if types else by_category
        if not types:
            return {"jobs": [], "total": 0, "page": page, "page_size": page_size}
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
    if track and job["type"] == "provider_download":
        view["provider"] = {
            k: track.get(k)
            for k in (
                "file_id",
                "language",
                "variant",
                "release",
                "tier",
                "tier_label",
                "hash_match",
                "explicit_choice",
                "alternative",
            )
        }
    elif track and job["type"] in ("sync_analyze", "sync_apply"):
        sync = track.get("sync") or {}
        view["sync"] = {
            "filename": sync.get("filename") or Path(sync.get("subtitle_rel") or "").name,
            "method": sync.get("method"),
            "reference": (sync.get("reference") or {}).get("label")
            if isinstance(sync.get("reference"), dict)
            else sync.get("reference_label"),
            "analysis_id": sync.get("analysis_id"),
        }
    elif track and job["type"] == "sync_verify":
        verify = track.get("verify") or {}
        view["sync"] = {
            "analysis_id": verify.get("analysis_id"),
            "scenario": verify.get("scenario"),
            "reference": (verify.get("reference") or {}).get("filename"),
        }
    elif track:
        view["track"] = {
            k: track.get(k)
            for k in ("stream_index", "subtitle_stream_index", "codec", "language_tag", "title")
        }
    view["downloadable"] = (
        item["status"] == js.ITEM_DONE and bool(output) and item["output_mode"] != "delete"
    )
    return view


@api.get("/jobs/{job_id}")
def get_job(job_id: int, request: Request) -> dict[str, Any]:
    svc = services(request)
    job = _job_or_404(svc, job_id)
    items = svc.store.items(job_id)
    view = _job_view(job)
    view["items"] = [_item_view(item, job) for item in items]
    if job["type"] in js.QUOTA_TYPES:
        downloads = svc.provider.job_downloads(job_id)
        view["quota"] = downloads["summary"]
        for entry in view["items"]:
            record = downloads["items"].get(entry["id"])
            if record and entry.get("provider") is not None:
                entry["provider"]["download_status"] = record["status"]
                entry["provider"]["download_message"] = record["message"]
    view["item_counts"] = svc.store.item_counts(job_id)
    view["coverage_skips"] = svc.store.coverage_skips(job_id)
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
    if job["type"] in ("provider_search", "provider_download") and not svc.provider.configured:
        raise HTTPException(409, "OpenSubtitles is not configured on the server")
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
    if (
        item is None
        or item["status"] != js.ITEM_DONE
        or not item["output_path"]
        or item["output_mode"] == "delete"
    ):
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
        "provider": svc.provider.view(),
        "backups": {"location": "application data volume", **svc.backups.usage()},
        "auto_sync": _sync_status(svc),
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
    provider_language: Literal["pt-BR", "en"] | None = None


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
    if body.provider_language is not None:
        svc.provider.set_default_language(body.provider_language)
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


# ---------------------------------------------------------------------------
# Subtitle timing adjustment, backups and restoration
# ---------------------------------------------------------------------------


class TimingBody(BaseModel):
    item_id: int
    filename: str = Field(min_length=1, max_length=1000)
    offset_ms: int = Field(ge=-600_000, le=600_000)


class RestoreBody(BaseModel):
    item_id: int
    filename: str = Field(min_length=1, max_length=1000)
    backup_id: str = Field(min_length=32, max_length=32, pattern=r"^[0-9a-f]{32}$")


class DeleteBody(BaseModel):
    item_id: int
    filename: str = Field(min_length=1, max_length=1000)


def _attachment(name: str, data: bytes) -> Response:
    ascii_name = name.encode("ascii", "replace").decode().replace('"', "_")
    return Response(
        data,
        media_type="application/x-subrip",
        headers={
            "content-disposition": f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(name)}",
            "cache-control": "no-store",
        },
    )


@api.post("/subtitles/timing/preview")
def timing_preview(body: TimingBody, request: Request) -> dict[str, Any]:
    """Read-only preview; nothing is stored or written."""
    return services(request).subtitles.preview(body.item_id, body.filename, body.offset_ms)


@api.get("/subtitles/timing/download")
def timing_download(
    request: Request,
    item_id: int,
    filename: str = Query(min_length=1, max_length=1000),
    offset_ms: int = Query(ge=-600_000, le=600_000),
) -> Response:
    """The adjusted subtitle as a browser download (the library file is not changed)."""
    name, data = services(request).subtitles.adjusted_bytes(item_id, filename, offset_ms)
    return _attachment(name, data)


@api.post("/plans/timing", status_code=201)
def plan_timing(body: TimingBody, request: Request) -> dict[str, Any]:
    plan = services(request).subtitles.timing_plan(body.item_id, body.filename, body.offset_ms)
    return public_plan(plan)


@api.post("/plans/restore", status_code=201)
def plan_restore(body: RestoreBody, request: Request) -> dict[str, Any]:
    plan = services(request).subtitles.restore_plan(body.item_id, body.filename, body.backup_id)
    return public_plan(plan)


@api.post("/plans/delete-subtitle", status_code=201)
def plan_delete_subtitle(body: DeleteBody, request: Request) -> dict[str, Any]:
    """Read-only plan: nothing is backed up, written or removed until it is confirmed."""
    return public_plan(services(request).subtitles.delete_plan(body.item_id, body.filename))


@api.get("/library/items/{item_id}/subtitle-history")
def subtitle_history(item_id: int, request: Request) -> dict[str, Any]:
    return services(request).subtitles.history(item_id)


@api.get("/backups/{backup_id}/download")
def backup_download(backup_id: str, request: Request) -> Response:
    """A recorded backup by id (never a browser-supplied path)."""
    svc = services(request)
    backup = svc.backups.get(backup_id)
    if backup is None:
        raise HTTPException(404, "Backup not found")
    try:
        data = svc.backups.read(backup)
    except Exception as exc:  # noqa: BLE001 - BackupError/OSError
        raise HTTPException(409, f"Backup unavailable: {str(exc)[:200]}") from None
    return _attachment(backup["filename"], data)


# ---------------------------------------------------------------------------
# OpenSubtitles
# ---------------------------------------------------------------------------


class RefineBody(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    year: int | None = Field(default=None, ge=1870, le=2100)
    season: int | None = Field(default=None, ge=0, le=9999)
    episode: int | None = Field(default=None, ge=0, le=99999)
    use_moviehash: bool = True


class ProviderSearchBody(BaseModel):
    item_id: int
    language: Literal["pt-BR", "en"] | None = None
    refine: RefineBody | None = None


class ProviderSearchPlanBody(SelectionBody):
    language: Literal["pt-BR", "en"] | None = None
    include_covered: bool = False


class ProviderDownloadPlanBody(SelectionBody):
    language: Literal["pt-BR", "en"] | None = None
    # item id -> provider file id (explicit choices; others use the recommendation)
    choices: dict[int, int] | None = Field(default=None, max_length=5000)
    mode: Literal["alongside", "app"] = "alongside"
    # Explicit request for an alternative although suitable subtitles exist.
    alternative: bool = False


def _provider_language(svc: Any, language: str | None) -> str:
    value = language or svc.provider.default_language()
    if value not in PROVIDER_LANGUAGES:
        raise HTTPException(422, "Unsupported language")
    return value


def _provider_items(svc: Any, library: str, ids: list[int] | None) -> list[dict[str, Any]]:
    rows = svc.inventory.get_rows(library, ids)
    from ..inventory import item_detail

    return [item_detail(row) for row in rows]


@api.get("/provider/status")
def provider_status(request: Request) -> dict[str, Any]:
    return services(request).provider.view()


@api.post("/provider/test")
def provider_test(request: Request) -> dict[str, Any]:
    """Explicit connection test (authenticates when an account is configured; no download)."""
    return services(request).provider.test_connection()


@api.post("/provider/search")
def provider_search(body: ProviderSearchBody, request: Request) -> dict[str, Any]:
    """Search one item now (does not download and does not use download allowance)."""
    svc = services(request)
    if not svc.provider.configured:
        raise HTTPException(409, "OpenSubtitles is not configured on the server")
    item = svc.inventory.get_item(body.item_id)
    if item is None:
        raise HTTPException(404, "Media item not found")
    language = _provider_language(svc, body.language)
    refine = body.refine.model_dump(exclude_none=True) if body.refine else None
    result = svc.provider.search(item, language, refine=refine)
    result["item"] = _item_brief(item)
    result["covered"] = svc.provider.covered(item, language)
    return result


@api.get("/provider/search")
def provider_search_result(
    request: Request, item_id: int, language: Literal["pt-BR", "en"] | None = None
) -> dict[str, Any]:
    svc = services(request)
    item = svc.inventory.get_item(item_id)
    if item is None:
        raise HTTPException(404, "Media item not found")
    language = _provider_language(svc, language)
    result = svc.provider.latest(item["library"], item["item_key"], language)
    return {
        "item": _item_brief(item),
        "language": language,
        "configured": svc.provider.configured,
        "covered": svc.provider.covered(item, language),
        "search": result,
    }


def _item_brief(item: dict[str, Any]) -> dict[str, Any]:
    return {
        key: item.get(key)
        for key in (
            "id",
            "kind",
            "title",
            "display_name",
            "rel_path",
            "show_name",
            "season",
            "episode",
            "episode_code",
            "coverage_status",
        )
    }


@api.post("/plans/provider-search", status_code=201)
def plan_provider_search(body: ProviderSearchPlanBody, request: Request) -> dict[str, Any]:
    svc = services(request)
    ids, scope = _selection(svc, body)
    items = _provider_items(svc, body.library, ids)
    plan = svc.provider.search_plan(
        items,
        _provider_language(svc, body.language),
        scope=scope,
        include_covered=body.include_covered,
    )
    return public_plan(plan)


@api.post("/plans/provider-download", status_code=201)
def plan_provider_download(body: ProviderDownloadPlanBody, request: Request) -> dict[str, Any]:
    svc = services(request)
    ids, scope = _selection(svc, body)
    if body.alternative and (ids is None or len(ids) != 1):
        raise HTTPException(400, "An alternative subtitle can be requested for one item at a time")
    if body.choices:
        chosen = set(body.choices)
        if ids is None or not chosen <= set(ids):
            raise HTTPException(409, "A chosen subtitle belongs to an item outside the selection")
    items = _provider_items(svc, body.library, ids)
    plan = svc.provider.download_plan(
        items,
        _provider_language(svc, body.language),
        scope=scope,
        choices=body.choices or {},
        mode=body.mode,
        alternative=body.alternative,
    )
    return public_plan(plan)


# ---------------------------------------------------------------------------
# Auto Sync (v1.3): local FFsubsync analysis, review and confirmed application
# ---------------------------------------------------------------------------

_ANALYSIS_ID = r"^[0-9a-f]{32}$"


def _sync_status(svc: Any) -> dict[str, Any]:
    from ..engine.autosync import engine_status

    settings = svc.config.autosync
    return {
        "enabled": settings.enabled,
        "engine": engine_status() if settings.enabled else None,
        "limits": {
            "timeout_seconds": settings.timeout_seconds,
            "max_offset_seconds": settings.max_offset_seconds,
            "max_media_hours": round(settings.max_media_seconds / 3600, 2),
            "memory_mb": settings.memory_mb,
            "result_ttl_hours": round(settings.result_ttl_seconds / 3600, 2),
            "max_batch_items": settings.max_batch_items,
        },
        "results": svc.sync.usage(),
        "speech": svc.speech.status(),
    }


class SyncReferenceBody(BaseModel):
    model_config = {"extra": "forbid"}

    type: Literal["audio", "external", "embedded"]
    video: str | None = Field(default=None, min_length=1, max_length=1000)
    stream: int | None = Field(default=None, ge=0, le=1000)
    filename: str | None = Field(default=None, min_length=1, max_length=1000)


class SyncAnalyzeBody(BaseModel):
    model_config = {"extra": "forbid"}

    item_id: int
    filename: str = Field(min_length=1, max_length=1000)
    reference: SyncReferenceBody
    idempotency_key: str = Field(min_length=8, max_length=100)


class SyncBatchBody(SelectionBody):
    language: Literal["pt-BR", "pt", "en", "und"]
    variant: Literal["standard", "sdh", "forced"] = "standard"
    method: Literal["audio", "reference"] = "audio"


class SyncApplyBody(BaseModel):
    model_config = {"extra": "forbid"}

    analysis_ids: list[Annotated[str, Field(pattern=_ANALYSIS_ID)]] = Field(
        min_length=1, max_length=1000
    )


@api.get("/sync/status")
def sync_status(request: Request, refresh: bool = False) -> dict[str, Any]:
    from ..engine.autosync import engine_status

    svc = services(request)
    if refresh and svc.config.autosync.enabled:
        engine_status(refresh=True)
    return _sync_status(svc)


@api.get("/sync/sources")
def sync_sources(
    request: Request, item_id: int, filename: str = Query(min_length=1, max_length=1000)
) -> dict[str, Any]:
    """Audio streams and reference subtitles available for one external subtitle."""
    return services(request).sync.sources(item_id, filename)


@api.post("/sync/analyze", status_code=201)
def sync_analyze(body: SyncAnalyzeBody, request: Request, response: Response) -> dict[str, Any]:
    """Start a read-only analysis of one subtitle (no library file is changed)."""
    svc = services(request)
    if not _IDEMPOTENCY_RE.match(body.idempotency_key):
        raise HTTPException(422, "Invalid idempotency key")
    reference = body.reference.model_dump(exclude_none=True)
    # The key stands for this exact request: same subtitle, same reference.
    request_hash = hashlib.sha256(
        json.dumps(
            ["sync_analyze", body.item_id, body.filename, reference],
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    with svc.db.connect() as conn:
        seen = conn.execute(
            "SELECT job_id, request_hash FROM idempotency_keys WHERE key = ?",
            (body.idempotency_key,),
        ).fetchone()
    if seen is not None:
        job = svc.store.get(seen["job_id"])
        if job is None or job["type"] != "sync_analyze" or seen["request_hash"] != request_hash:
            raise HTTPException(422, "Idempotency key was already used for a different request")
        response.status_code = 200
        return {"job": _job_view(job), "created": False}
    plan = svc.sync.analysis_plan(body.item_id, body.filename, reference)
    created = svc.store.create_from_plan(
        plan,
        plan_hash=plan["plan_hash"],
        idempotency_key=body.idempotency_key,
        openai_configured=svc.config.openai_configured,
        request_hash=request_hash,
    )
    if not created.created:
        response.status_code = 200
    svc.worker.wake()
    job = svc.store.get(created.job_id)
    return {"job": _job_view(job), "created": created.created}


@api.post("/plans/sync-analysis", status_code=201)
def plan_sync_analysis(body: SyncBatchBody, request: Request) -> dict[str, Any]:
    """Batch analysis plan (one target subtitle per selected item); confirmed via /jobs."""
    svc = services(request)
    ids, scope = _selection(svc, body)
    plan = svc.sync.batch_analysis_plan(
        library=body.library,
        item_ids=ids,
        scope=scope,
        language=body.language,
        variant=body.variant,
        method=body.method,
    )
    return public_plan(plan)


@api.get("/sync/analyses/{analysis_id}")
def sync_analysis(analysis_id: str, request: Request) -> dict[str, Any]:
    if not re.match(_ANALYSIS_ID, analysis_id):
        raise HTTPException(404, "Analysis not found")
    svc = services(request)
    return svc.sync.view(svc.sync.get_row(analysis_id), check_current=True)


@api.get("/sync/analyses/{analysis_id}/download")
def sync_analysis_download(analysis_id: str, request: Request) -> Response:
    """The synchronized copy as a browser download (the library file is not changed)."""
    if not re.match(_ANALYSIS_ID, analysis_id):
        raise HTTPException(404, "Analysis not found")
    name, data = services(request).sync.candidate(analysis_id)
    return _attachment(name, data)


@api.delete("/sync/analyses/{analysis_id}")
def sync_analysis_discard(analysis_id: str, request: Request) -> dict[str, Any]:
    if not re.match(_ANALYSIS_ID, analysis_id):
        raise HTTPException(404, "Analysis not found")
    return services(request).sync.discard(analysis_id)


@api.get("/sync/jobs/{job_id}/analyses")
def sync_job_analyses(job_id: int, request: Request) -> dict[str, Any]:
    """Results of an analysis job, for review before applying."""
    svc = services(request)
    job = _job_or_404(svc, job_id)
    if job["type"] != "sync_analyze":
        raise HTTPException(404, "Not an Auto Sync analysis job")
    items = {i["id"]: i for i in svc.store.items(job_id, limit=1000)}
    analyses = svc.sync.for_job(job_id)
    analyzed = {a["job_item_id"] for a in analyses}
    skipped = [
        {"label": i["label"], "status": i["status"], "reason": i["reason"]}
        for i in items.values()
        if i["id"] not in analyzed
    ]
    for analysis in analyses:
        item = items.get(analysis["job_item_id"])
        label = item["label"] if item else analysis["filename"]
        suffix = f" · {analysis['filename']}"
        analysis["label"] = label
        analysis["location"] = label[: -len(suffix)] if label.endswith(suffix) else ""
    return {"job": _job_view(job), "analyses": analyses, "not_analyzed": skipped}


class SpeechVerifyBody(BaseModel):
    model_config = {"extra": "forbid"}

    reference: str | None = Field(default=None, min_length=1, max_length=1000)
    idempotency_key: str = Field(min_length=8, max_length=100)


@api.post("/sync/analyses/{analysis_id}/speech-verification", status_code=201)
def sync_speech_verification(
    analysis_id: str, body: SpeechVerifyBody, request: Request, response: Response
) -> dict[str, Any]:
    """Start Advanced Speech Verification of one result (v1.4.1; read-only, local)."""
    if not re.match(_ANALYSIS_ID, analysis_id):
        raise HTTPException(404, "Analysis not found")
    svc = services(request)
    if not _IDEMPOTENCY_RE.match(body.idempotency_key):
        raise HTTPException(422, "Invalid idempotency key")
    request_hash = hashlib.sha256(
        json.dumps(
            ["sync_verify", analysis_id, body.reference], sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()
    with svc.db.connect() as conn:
        seen = conn.execute(
            "SELECT job_id, request_hash FROM idempotency_keys WHERE key = ?",
            (body.idempotency_key,),
        ).fetchone()
    if seen is not None:
        job = svc.store.get(seen["job_id"])
        if job is None or job["type"] != "sync_verify" or seen["request_hash"] != request_hash:
            raise HTTPException(422, "Idempotency key was already used for a different request")
        response.status_code = 200
        return {"job": _job_view(job), "created": False}
    svc.sync.subtitles._require_storage()
    plan = svc.speech.plan(analysis_id, body.reference)
    created = svc.store.create_from_plan(
        plan,
        plan_hash=plan["plan_hash"],
        idempotency_key=body.idempotency_key,
        openai_configured=svc.config.openai_configured,
        request_hash=request_hash,
        guard=svc.speech.guard(analysis_id),
    )
    if not created.created:
        response.status_code = 200
    svc.worker.wake()
    job = svc.store.get(created.job_id)
    return {"job": _job_view(job), "created": created.created}


@api.post("/plans/sync-apply", status_code=201)
def plan_sync_apply(body: SyncApplyBody, request: Request) -> dict[str, Any]:
    """Confirmation plan replacing reviewed subtitles with their synchronized versions."""
    plan = services(request).sync.apply_plan(body.analysis_ids)
    return public_plan(plan)


router.include_router(public)
router.include_router(api)
