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
4. **Worker**: A single asyncio task runs inside the FastAPI process. It claims the oldest `QUEUED` job, extracts embedded subtitles to a temporary directory if needed, calls `translate_srt_file()`, and marks the job `COMPLETED` or `FAILED`.
5. **Progress**: During translation the worker writes `progress_current`/`progress_total` back to SQLite; the jobs page polls via HTMX.

## Job queue schema

Key fields in the `jobs` table:

- `media_type`, `media_path`, `output_path`
- `source_type` (`external` | `embedded`)
- `source_path` or `source_stream_index`
- `status` (`QUEUED`, `RUNNING`, `COMPLETED`, `FAILED`, `INTERRUPTED`)
- `progress_current`, `progress_total`
- `process_id` (for crash recovery)

On startup the app calls `reset_running_jobs()`, which marks any `RUNNING` rows as `INTERRUPTED` so they can be retried.

## CSRF protection

`CSRFMiddleware` ensures every response contains a signed `csrf_token` cookie. State-changing routes depend on `require_csrf_token`, which compares the cookie value against either the `X-CSRF-Token` header or the `csrf_token` form field submitted by HTMX.

## Security boundaries

- `validate_media_path()` resolves the requested path and verifies it is inside `MOVIE_PATH` or `TV_PATH`.
- Each path component is checked for symlinks that escape the configured roots.
- The default bind address is `127.0.0.1`; Docker Compose maps the container port to `127.0.0.1:8090` on the host.

## Single-process topology

The worker is intentionally a single asyncio task inside the same process as the web server. This keeps operations simple and avoids Redis/Celery. For heavy throughput, scale vertically or swap the worker for a separate process later.
