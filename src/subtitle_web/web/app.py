"""Application factory, service wiring and lifecycle."""

from __future__ import annotations

import logging
import shutil
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..auth import LoginRateLimiter, SessionStore
from ..config import AppConfig, load_config
from ..db import Database
from ..engine.library import ProbeCache
from ..engine.meter import make_openai_client
from ..inventory import Inventory
from ..jobs.runners import OpenAIFactory, RunnerDeps
from ..jobs.store import JobError, JobStore
from ..jobs.worker import InstanceLock, Worker
from ..paths import is_within
from ..planning import PlanError, Planner
from ..provider.http import SafeHttp
from ..provider.opensubtitles import OpenSubtitlesClient, ProviderError, ProviderStatus
from ..provider.service import ProviderService
from ..sanitize import safe_error
from ..speech.service import SpeechService
from ..storage import StorageMonitor, TempJournal, ensure_app_dirs
from ..subtitles import BackupStore, SubtitleOps, SubtitlePlanner
from ..sync import SyncError, SyncService
from .middleware import SecurityMiddleware

log = logging.getLogger(__name__)


@dataclass
class Services:
    config: AppConfig
    db: Database
    storage: StorageMonitor
    probe_cache: ProbeCache
    inventory: Inventory
    planner: Planner
    store: JobStore
    journal: TempJournal
    sessions: SessionStore
    limiter: LoginRateLimiter
    worker: Worker
    lock: InstanceLock
    tools: dict[str, bool]
    backups: BackupStore
    ops: SubtitleOps
    subtitles: SubtitlePlanner
    provider: ProviderService
    sync: SyncService
    speech: SpeechService


def build_services(
    config: AppConfig,
    openai_factory: OpenAIFactory | None = None,
    provider_http: SafeHttp | None = None,
) -> Services:
    ensure_app_dirs(config)
    db = Database(config.db_path)
    storage = StorageMonitor(config)
    probe_cache = ProbeCache(db)
    inventory = Inventory(db, config, storage, probe_cache)
    # Effective coverage for rows stored by earlier versions (metadata only, no I/O
    # on the media library), so an upgrade does not require a rescan.
    backfilled = inventory.backfill_coverage()
    if backfilled:
        log.info("Evaluated effective subtitle coverage for %d inventory item(s)", backfilled)
    planner = Planner(db, config, storage, inventory, probe_cache)
    store = JobStore(db)
    journal = TempJournal(db)
    backups = BackupStore(db, config, journal)
    ops = SubtitleOps(db)
    provider_status = ProviderStatus(db)
    provider = ProviderService(
        db=db,
        config=config,
        storage=storage,
        inventory=inventory,
        planner=planner,
        client=OpenSubtitlesClient(
            config.opensubtitles,
            provider_http or SafeHttp(),
            version=__version__,
            status=provider_status,
        ),
        status=provider_status,
    )
    subtitles = SubtitlePlanner(planner, backups, ops)
    sync = SyncService(
        db=db,
        config=config,
        storage=storage,
        inventory=inventory,
        planner=planner,
        subtitles=subtitles,
        ops=ops,
    )
    speech = SpeechService(
        db=db,
        config=config,
        inventory=inventory,
        planner=planner,
        store=store,
        sync=sync,
    )
    sync.speech = speech
    deps = RunnerDeps(
        config=config,
        store=store,
        storage=storage,
        inventory=inventory,
        probe_cache=probe_cache,
        journal=journal,
        openai_factory=openai_factory or make_openai_client,
        stop_event=threading.Event(),
        db=db,
        ops=ops,
        backups=backups,
        provider=provider,
        sync=sync,
        speech=speech,
    )
    return Services(
        config=config,
        db=db,
        storage=storage,
        probe_cache=probe_cache,
        inventory=inventory,
        planner=planner,
        store=store,
        journal=journal,
        sessions=SessionStore(
            db, idle_seconds=config.session_idle_seconds, max_seconds=config.session_max_seconds
        ),
        limiter=LoginRateLimiter(),
        worker=Worker(deps),
        lock=InstanceLock(config.lock_path),
        tools={"ffmpeg": bool(shutil.which("ffmpeg")), "ffprobe": bool(shutil.which("ffprobe"))},
        backups=backups,
        ops=ops,
        subtitles=subtitles,
        provider=provider,
        sync=sync,
        speech=speech,
    )


def _clear_private_tmp(config: AppConfig) -> None:
    """Empty the private temp directory. Local disk only; runs before the worker starts."""
    for leftover in config.tmp_dir.glob("*"):
        if leftover.is_file() and not leftover.is_symlink():
            leftover.unlink(missing_ok=True)


def _cleanup_temp_files(services: Services, started_at: float) -> None:
    """Remove journaled temp files left by a crash (only when storage is verified).

    Runs in the background because it may wait on the NAS; ``started_at``
    keeps it away from temp files the worker creates in the meantime.
    """
    config = services.config

    def allowed(path: Path) -> bool:
        if is_within(path, config.data_dir):
            return True
        return services.storage.check().ok and any(
            is_within(path, root.path) for root in config.roots
        )

    try:
        removed = services.journal.cleanup(allowed=allowed, created_before=started_at)
        if removed:
            log.info("Removed %d leftover application temp file(s)", len(removed))
    except Exception:  # noqa: BLE001 - best effort, never blocks startup
        log.exception("Temp file cleanup failed")


def create_app(
    config: AppConfig | None = None,
    *,
    openai_factory: OpenAIFactory | None = None,
    start_worker: bool = True,
    provider_http: SafeHttp | None = None,
) -> FastAPI:
    config = config or load_config()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        services = build_services(config, openai_factory, provider_http)
        services.lock.acquire()
        try:
            recovered = services.store.recover_after_restart()
            if recovered:
                log.warning(
                    "Marked %d abandoned job(s) as interrupted: %s", len(recovered), recovered
                )
            from ..jobs.provider_jobs import purge_stale_links
            from ..jobs.subtitle_jobs import reconcile_deletions

            reconciled = reconcile_deletions(services)
            if reconciled:
                log.warning("Reconciled %d interrupted subtitle deletion(s)", reconciled)
            purged = purge_stale_links(services.db)
            if purged:
                log.info("Cleared %d expired or used download link(s)", purged)
            interrupted = services.sync.recover_after_restart()
            if interrupted:
                log.warning("Marked %d interrupted Auto Sync analysis(es)", interrupted)
            stopped = services.speech.recover_after_restart()
            if stopped:
                log.warning("Marked %d interrupted speech verification(s) as failed", stopped)
            started_at = time.time()
            _clear_private_tmp(config)
            SyncService.clear_work_dirs(config.tmp_dir)
            try:
                services.sync.cleanup()
                services.speech.cleanup()
            except Exception:  # noqa: BLE001 - best effort, never blocks startup
                log.exception("Auto Sync result cleanup failed")
            threading.Thread(
                target=_cleanup_temp_files,
                args=(services, started_at),
                name="temp-cleanup",
                daemon=True,
            ).start()
            # Probe storage in the background so startup never blocks on the NAS.
            threading.Thread(
                target=services.storage.check, kwargs={"force": True}, daemon=True
            ).start()
            if start_worker:
                services.worker.start()
            app.state.services = services
            yield
        finally:
            stopped = services.worker.stop(timeout=90)
            if not stopped:
                log.warning("Worker did not stop in time; in-flight state is recorded for recovery")
            services.lock.release()

    app = FastAPI(
        title="Subtitle Translator",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.exception_handler(JobError)
    async def job_error(_request: Request, exc: JobError) -> JSONResponse:
        payload: dict = {"detail": safe_error(exc)}
        if exc.job_id is not None:
            payload["job_id"] = exc.job_id
        return JSONResponse(payload, status_code=exc.status_code)

    @app.exception_handler(PlanError)
    async def plan_error(_request: Request, exc: PlanError) -> JSONResponse:
        return JSONResponse({"detail": safe_error(exc)}, status_code=400)

    @app.exception_handler(SyncError)
    async def sync_error(_request: Request, exc: SyncError) -> JSONResponse:
        return JSONResponse({"detail": safe_error(exc)}, status_code=409)

    @app.exception_handler(ProviderError)
    async def provider_error(_request: Request, exc: ProviderError) -> JSONResponse:
        status = {
            "not_configured": 409,
            "auth_failed": 502,
            "quota_exhausted": 429,
            "rate_limited": 429,
            "rejected": 400,
            "not_found": 404,
        }.get(exc.kind, 502)
        return JSONResponse(
            {"detail": f"OpenSubtitles: {safe_error(exc)}", "provider_error": exc.kind},
            status_code=status,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {"loc": list(err.get("loc", [])), "msg": str(err.get("msg", ""))[:200]}
            for err in exc.errors()[:20]
        ]
        return JSONResponse({"detail": "Invalid request", "errors": errors}, status_code=422)

    @app.exception_handler(Exception)
    async def unhandled(_request: Request, exc: Exception) -> JSONResponse:
        log.error("Unhandled error: %s", safe_error(exc))
        return JSONResponse({"detail": "Internal error"}, status_code=500)

    from .routes import router

    app.include_router(router)

    static_dir = Path(str(resources.files("subtitle_web") / "static"))
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(static_dir / "index.html", media_type="text/html")

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, str]:
        # Deliberately minimal and unauthenticated: reveals nothing sensitive.
        return {"status": "ok"}

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> FileResponse:
        path = static_dir / "favicon.svg"
        if not path.exists():
            raise HTTPException(404)
        return FileResponse(path, media_type="image/svg+xml")

    app.add_middleware(SecurityMiddleware, config=config)
    return app
