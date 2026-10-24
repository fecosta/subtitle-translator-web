# Architecture Overview

## Components

```
┌─────────────────────────────────────────────────────────────┐
│  Browser                                                    │
│  ────────                                                   │
│  HTMX + Jinja2 templates, dark-themed CSS                   │
└───────────────────────┬─────────────────────────────────────┘
                        │ HTTP (127.0.0.1:8090)
┌───────────────────────▼─────────────────────────────────────┐
│  FastAPI app (`src/subtitle_translator/web/app.py`)         │
│  ─────────────────────────────────────────────────          │
│  • CSRF middleware (`web/csrf.py`)                          │
│  • Path security (`web/security.py`)                        │
│  • Routes: dashboard, movies, tv, jobs, settings, scan      │
└───────┬───────────────────────────────┬─────────────────────┘
        │                               │
┌───────▼────────┐            ┌─────────▼──────────┐
│ LibraryService │            │ Database (SQLite)  │
│ (library.py)   │            │ (db.py)            │
│                │            │                    │
│ • Scan roots   │            │ • Job queue        │
│ • Cache state  │            │ • Progress         │
│ • Browse       │            │ • Retry            │
└───────┬────────┘            └─────────┬──────────┘
        │                               │
┌───────▼────────┐            ┌─────────▼──────────┐
│ subtitles.py   │            │ worker.py          │
│                │            │                    │
│ • classify_video            │ • FIFO asyncio task│
│ • probe with FFprobe        │ • claim -> run     │
│ • extract with FFmpeg       │ • mark done/failed │
└───────┬────────┘            └─────────┬──────────┘
        │                               │
┌───────▼────────┐            ┌─────────▼──────────┐
│ translate.py   │            │ OpenAI API         │
│                │            │                    │
│ • chunk SRT    │            │ • gpt-4o-mini etc  │
│ • resume/checkpoint          │                    │
│ • validate     │            │                    │
└────────────────┘            └────────────────────┘
```

## Data flow

1. **Scan**: `LibraryService.scan()` walks `MOVIE_PATH` and `TV_PATH`, calls `classify_video()` for every video, and writes a JSON cache to `APP_STATE_PATH/library_cache.json`.
2. **Classification**: `subtitles.py` first looks for external `.srt` files, then runs `ffprobe` to list embedded subtitle streams. A video is marked:
   - `COMPLETE` if a non-forced Portuguese subtitle exists.
   - `TRANSLATE` if a usable English source is found.
   - `NO_SOURCE` if no English source is found.
   - `UNSUPPORTED` if the only English source uses an unsupported codec.
   - `ERROR` if probing fails and no external English source exists.
3. **Queueing**: The user clicks *Translate* in the UI. The route validates the path, re-classifies the video, and inserts a row into the SQLite `jobs` table with status `QUEUED`.
4. **Worker**: A single asyncio task runs inside the FastAPI process. It atomically claims the oldest `QUEUED` job. The blocking body of each job (FFmpeg extraction and OpenAI requests) runs in a thread pool via `asyncio.to_thread()` so the web event loop stays responsive. Embedded subtitles are extracted to a deterministic path under `APP_STATE_PATH/extracted/` so retries use a stable source identity. Shutdown waits for the active translation thread to finish before releasing ownership, so subtitles and checkpoints are never written after the heartbeat disappears.
5. **Progress**: During translation the worker schedules SQLite progress updates back to the event loop; the jobs page polls via HTMX.
6. **Recovery**: On startup the app atomically acquires ownership through the `worker_heartbeats` table. If another active process already owns the queue, startup fails. Once ownership is acquired, stale `RUNNING` jobs are marked `INTERRUPTED` so they can be retried.

## Job queue schema

Key fields in the `jobs` table:

- `media_type`, `media_path`, `output_path`
- `source_type` (`external` | `embedded`)
- `source_path` or `source_stream_index`
- `status` (`QUEUED`, `RUNNING`, `COMPLETED`, `FAILED`, `INTERRUPTED`)
- `progress_current`, `progress_total`
- `process_id` (for crash recovery)

On startup the app calls `ensure_single_process()` and `reset_running_jobs()`. The latter only marks `RUNNING` rows as `INTERRUPTED` when their owning process has no recent heartbeat, so an active worker is never incorrectly interrupted.

## CSRF protection

`CSRFMiddleware` ensures every response contains a signed `csrf_token` cookie. State-changing routes depend on `require_csrf_token`, which compares the cookie value against either the `X-CSRF-Token` header or the `csrf_token` form field submitted by HTMX.

## Security boundaries

- `validate_media_path()` resolves the requested path and verifies it is inside `MOVIE_PATH` or `TV_PATH`.
- Each path component is checked for symlinks that escape the configured roots.
- The default bind address is `127.0.0.1`; Docker Compose maps the container port to `127.0.0.1:8090` on the host.

## Single-process topology

The worker is intentionally a single asyncio task inside the same process as the web server. This keeps operations simple and avoids Redis/Celery. For heavy throughput, scale vertically or swap the worker for a separate process later.

Only one application process may use a database at a time. A `worker_heartbeats` table enforces this: a second process will fail to start while heartbeats from the first are fresh. Do not run multiple Uvicorn workers or scale the Docker service.

## Subtitle overwrite protection

The worker never overwrites an existing output based only on a checkpoint. When an output file already exists it is validated against the source:

- If the output is a complete translation (same entry count as the source), the job is marked completed and any stale checkpoint is removed.
- If the output is incomplete or does not match the source, the job fails with a conflict error and the operator must resolve it manually.

This prevents a manually added or replaced subtitle from being silently overwritten after an interruption.

## Embedded subtitle stream indexing

`ffprobe -select_streams s` returns subtitle streams in order, but each stream's `index` field is its absolute position in the container. The app stores both values:

- `stream_index` — absolute stream index (display only).
- `subtitle_stream_index` — zero-based index among subtitle streams (used for extraction).

Extraction uses `ffmpeg -map 0:s:{subtitle_stream_index}`, which selects the correct subtitle even when video/audio streams create gaps in the absolute indexes.

## Library cache

`LibraryService` persists `VideoClassification` objects (including their `SubtitleSource` list and selected source) as JSON. If the configured media roots disappear, the scan aborts and the previous cache is preserved, so a transient NAS outage is not treated as an empty library.
