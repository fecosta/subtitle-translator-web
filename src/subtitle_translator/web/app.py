"""FastAPI web application for subtitle translator."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from subtitle_translator.config import Settings, load_settings
from subtitle_translator.db import Database, JobQueueError
from subtitle_translator.library import Episode, LibraryService, Movie
from subtitle_translator.subtitles import VideoClassification, classify_video
from subtitle_translator.web.csrf import CSRFMiddleware, get_csrf_token, require_csrf_token
from subtitle_translator.web.security import (
    output_path_for_video,
    validate_media_path,
)
from subtitle_translator.worker import TranslationWorker, build_translate_fn


_settings: Settings | None = None
_database: Database | None = None
_library: LibraryService | None = None
_worker: TranslationWorker | None = None
_heartbeat_task: asyncio.Task | None = None


def get_settings() -> Settings:
    if _settings is None:
        raise RuntimeError("Settings not initialized")
    return _settings


def get_database() -> Database:
    if _database is None:
        raise RuntimeError("Database not initialized")
    return _database


def get_library() -> LibraryService:
    if _library is None:
        raise RuntimeError("Library not initialized")
    return _library


def get_worker() -> TranslationWorker:
    if _worker is None:
        raise RuntimeError("Worker not initialized")
    return _worker


_HEARTBEAT_INTERVAL_SECONDS = 10


async def _heartbeat_loop(database: Database) -> None:
    while True:
        await asyncio.sleep(_HEARTBEAT_INTERVAL_SECONDS)
        try:
            await database.update_heartbeat()
        except Exception:
            break


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _settings, _database, _library, _worker, _heartbeat_task

    _settings = load_settings()
    _settings.app_state_path.mkdir(parents=True, exist_ok=True)
    app.state.csrf_secret = _settings.secret_key

    _database = Database(_settings.database_url)
    await _database.migrate()

    # Enforce the single-process worker topology. A second process pointing at
    # the same database will fail to start while heartbeats from the first are
    # still fresh.
    await _database.ensure_single_process()
    await _database.register_heartbeat()
    await _database.reset_running_jobs()

    _library = LibraryService(
        movie_path=_settings.movie_path,
        tv_path=_settings.tv_path,
        state_path=_settings.app_state_path,
    )
    _library.load()

    translate_fn = build_translate_fn(_settings)
    _worker = TranslationWorker(_database, _settings, translate_fn)
    await _worker.start()

    _heartbeat_task = asyncio.create_task(_heartbeat_loop(_database))

    yield

    if _heartbeat_task is not None:
        _heartbeat_task.cancel()
        try:
            await _heartbeat_task
        except asyncio.CancelledError:
            pass

    if _worker is not None:
        await _worker.stop()

    if _database is not None:
        await _database.unregister_heartbeat()


def create_app() -> FastAPI:
    app = FastAPI(title="Subtitle Translator", lifespan=lifespan)
    app.add_middleware(CSRFMiddleware)
    app.mount("/static", StaticFiles(directory="static"), name="static")
    return app


app = create_app()
templates = Jinja2Templates(directory="templates")


def _basename(value: str) -> str:
    return Path(value).name


templates.env.filters["basename"] = _basename




@app.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    csrf_token: Annotated[str, Depends(get_csrf_token)],
):
    db = get_database()
    library = get_library()
    stats = library.statistics()
    counts = await db.job_counts()

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "csrf_token": csrf_token,
            "stats": stats,
            "counts": counts,
            "settings": get_settings(),
        },
    )


@app.get("/movies", response_class=HTMLResponse)
async def movies(
    request: Request,
    csrf_token: Annotated[str, Depends(get_csrf_token)],
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    q: Annotated[str | None, Query(alias="q")] = None,
):
    library = get_library()
    movies = list(library.movies)

    if status_filter:
        movies = [m for m in movies if m.classification.status.lower() == status_filter.lower()]

    if q:
        needle = q.lower()
        movies = [m for m in movies if needle in m.title.lower()]

    return templates.TemplateResponse(
        request,
        "movies.html",
        {
            "csrf_token": csrf_token,
            "movies": movies,
            "status_filter": status_filter,
            "q": q,
        },
    )


@app.get("/movies/detail", response_class=HTMLResponse)
async def movie_detail(
    request: Request,
    csrf_token: Annotated[str, Depends(get_csrf_token)],
    path: Annotated[str, Query(...)],
):
    library = get_library()
    resolved, library_type = validate_media_path(
        Path(path), get_settings().movie_path, get_settings().tv_path
    )

    movie = library.get_movie(resolved)
    if movie is None:
        classification = classify_video(resolved)
        movie = Movie(path=resolved, classification=classification)

    return templates.TemplateResponse(
        request,
        "movie_detail.html",
        {
            "csrf_token": csrf_token,
            "movie": movie,
            "library_type": library_type,
        },
    )


@app.get("/tv", response_class=HTMLResponse)
async def tv_index(
    request: Request,
    csrf_token: Annotated[str, Depends(get_csrf_token)],
    q: Annotated[str | None, Query(alias="q")] = None,
):
    library = get_library()
    shows = library.list_shows()

    if q:
        needle = q.lower()
        shows = [s for s in shows if needle in s.name.lower()]

    return templates.TemplateResponse(
        request,
        "tv.html",
        {
            "csrf_token": csrf_token,
            "shows": shows,
            "q": q,
        },
    )


@app.get("/tv/show", response_class=HTMLResponse)
async def tv_show(
    request: Request,
    csrf_token: Annotated[str, Depends(get_csrf_token)],
    show: Annotated[str, Query(...)],
):
    library = get_library()
    series = library.get_show(show)
    if series is None:
        raise HTTPException(status_code=404, detail="Show not found")

    return templates.TemplateResponse(
        request,
        "show.html",
        {
            "csrf_token": csrf_token,
            "series": series,
        },
    )


@app.get("/jobs", response_class=HTMLResponse)
async def jobs(
    request: Request,
    csrf_token: Annotated[str, Depends(get_csrf_token)],
    status_filter: Annotated[str | None, Query(alias="status")] = None,
):
    db = get_database()
    jobs_list = await db.list_jobs(status=status_filter, limit=200)

    return templates.TemplateResponse(
        request,
        "jobs.html",
        {
            "csrf_token": csrf_token,
            "jobs": jobs_list,
            "status_filter": status_filter,
        },
    )


@app.post("/jobs/create")
async def create_job(
    request: Request,
    _csrf: Annotated[str, Depends(require_csrf_token)],
    media_path: Annotated[str, Form(...)],
    library_type: Annotated[str, Form(...)],
):
    settings = get_settings()
    db = get_database()
    library = get_library()

    resolved, detected_library_type = validate_media_path(
        Path(media_path), settings.movie_path, settings.tv_path
    )

    classification = classify_video(resolved)
    if classification.status != "TRANSLATE":
        raise HTTPException(status_code=400, detail="Media is not a translation candidate")

    source = classification.selected_source
    if source is None:
        raise HTTPException(status_code=400, detail="No usable source selected")

    output_path = output_path_for_video(resolved)
    if output_path.exists():
        raise HTTPException(
            status_code=409,
            detail=f"Portuguese subtitle already exists: {output_path.name}",
        )

    title = resolved.stem
    if detected_library_type == "tv":
        episode = library.get_episode(resolved)
        if episode:
            title = f"{episode.show} - {episode.season or ''} - {episode.episode_name}"

    try:
        job = await db.create_job(
            media_type="movie" if detected_library_type == "movie" else "episode",
            media_path=str(resolved),
            source_type=source.kind,
            source_path=str(source.path) if source.path else None,
            source_stream_index=source.subtitle_stream_index,
            output_path=str(output_path),
            title=title,
            library_type=detected_library_type,
        )
    except JobQueueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(
        request,
        "partials/job_row.html",
        {
                "job": job,
            },
            headers={"HX-Redirect": "/jobs"},
        )

    return RedirectResponse("/jobs", status_code=303)


@app.post("/jobs/{job_id}/retry")
async def retry_job(
    request: Request,
    job_id: int,
    _csrf: Annotated[str, Depends(require_csrf_token)],
):
    db = get_database()
    try:
        job = await db.retry_job(job_id)
    except JobQueueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(
        request,
        "partials/job_row.html",
        {
                "job": job,
            },
            headers={"HX-Redirect": "/jobs"},
        )

    return RedirectResponse("/jobs", status_code=303)


@app.post("/scan")
async def scan_library(
    request: Request,
    _csrf: Annotated[str, Depends(require_csrf_token)],
):
    library = get_library()
    settings = get_settings()

    if not settings.movie_path.exists() and not settings.tv_path.exists():
        raise HTTPException(status_code=503, detail="Media directories are not available")

    try:
        result = await library.scan()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Scan failed: {exc}")

    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(
        request,
        "partials/scan_result.html",
        {
                "result": result,
                "error": library.last_scan_error,
            },
            headers={"HX-Redirect": "/"},
        )

    return RedirectResponse("/", status_code=303)


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    csrf_token: Annotated[str, Depends(get_csrf_token)],
):
    settings = get_settings()
    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "csrf_token": csrf_token,
            "settings": settings,
        },
    )
