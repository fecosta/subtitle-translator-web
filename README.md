# Subtitle Translator

Self-hosted web application that finds English subtitle sources in your movie/TV library and translates them to Brazilian Portuguese using OpenAI.

Built with **FastAPI**, **Jinja2**, **HTMX**, **SQLite**, and **FFmpeg**.

## Features

- **Library browsers** for movies and TV shows with search/filter.
- **Subtitle detection** that classifies each video as complete, translate candidate, no source, unsupported, or error.
- **Forced-only subtitle handling**: videos with only a forced English track are flagged so they are not treated as full translations.
- **SQLite-backed job queue** with one FIFO worker, progress reporting, crash recovery, and retry.
- **CSRF protection** on all state-changing forms.
- **Path validation** so the web UI can only touch configured media roots.
- **CLI wrappers** (`scan.py`, `translate_srt.py`, `translate_episode.py`, `batch_translate.py`) remain usable.

## Requirements

- Python 3.10+
- [uv](https://docs.astral.sh/uv/) (used for dependency management)
- FFmpeg / FFprobe (required for embedded subtitle extraction)
- OpenAI API key (only required for translation; browsing works without it)

## Quick start (native)

```bash
# 1. Install dependencies
uv sync

# 2. Configure environment
cp .env.example .env
# Edit .env and set OPENAI_API_KEY and media paths.

# 3. Run the server (binds to 127.0.0.1:8090 by default)
uv run uvicorn subtitle_translator.web.app:app --host 127.0.0.1 --port 8090
```

Open http://127.0.0.1:8090.

## Configuration

Copy `.env.example` to `.env` and adjust values:

| Variable | Default | Description |
|----------|---------|-------------|
| `OPENAI_API_KEY` | — | Optional for browsing; required to execute translation jobs. |
| `HOST` | `127.0.0.1` | Bind address used by the running app for display/links. |
| `PORT` | `8090` | Port used by the running app for display/links. |
| `MOVIE_PATH` | `~/media/movies` | Root directory for movie files. |
| `TV_PATH` | `~/media/tv` | Root directory for TV files. |
| `DATABASE_URL` | `sqlite:///.../data/subtitle_translator.db` | SQLite database path. Use an absolute path. |
| `APP_STATE_PATH` | `~/subtitle-translator-state` | Persistent state directory (library cache). |
| `OPENAI_MODEL` | `gpt-4o-mini` | OpenAI model used for translation. |
| `CHUNK_SIZE` | `40` | Subtitle entries translated per LLM call. |
| `SECRET_KEY` | dev secret | Change in production; used to sign CSRF cookies. |

## Development & testing

```bash
# Run the test suite (no NAS, no real OpenAI calls, no production media)
uv run pytest -q

# Run a read-only scan from the CLI
uv run python scan.py ~/media/movies --candidates-only
```

Tests use synthetic fixtures under `/tmp/opencode/subtitle-translator-test/` and mock `probe_subtitles` where FFmpeg is unavailable.

## Docker

```bash
# Build and start with localhost-only port binding
cp .env.example .env
# Edit .env for container paths, e.g. MOVIE_PATH=/media/movies
docker compose up -d
```

The compose file maps port `127.0.0.1:8090:8090`, so the web UI is only reachable from the Docker host itself. Media folders are mounted **read-write** so generated subtitles can be written next to the video files; the state/database folder is mounted separately so the queue and library cache persist.

### Filesystem ownership in Docker

The container runs as root by default. Subtitles are written with the same UID/GID as the container process, which may differ from the host user that owns the media files. Before enabling translations, verify the container can write to your media directories:

```bash
# Create a test file through the running container
docker compose exec subtitle-translator touch /media/movies/.write-test && docker compose exec subtitle-translator rm /media/movies/.write-test
```

If this fails, adjust the host directory ownership or set a `user:` in `docker-compose.yml` that matches your media owner.

To stop:

```bash
docker compose down
```

### Single-process topology and graceful shutdown

Only one application process may run against a database at a time. A second process will refuse to start while heartbeats from the first are still fresh. Do not scale the compose service or run multiple Uvicorn workers.

`docker compose down` (or any clean shutdown) waits for the active translation to finish before releasing ownership, so a replacement process can never take over while files are still being written. A crash or `SIGKILL` during translation leaves the job in `INTERRUPTED` state for retry.

## Deployment: Mac Mini with Docker

See [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) for a step-by-step guide including SSH port forwarding from another machine.

## Security notes

- The default bind address is `127.0.0.1` so the app is not exposed to the network.
- CSRF tokens are signed with `SECRET_KEY` and validated on every `POST`.
- Media paths are resolved and checked against the configured `MOVIE_PATH`/`TV_PATH` roots; symlinks that escape the roots are rejected.
- Existing subtitles are never overwritten automatically. A checkpoint alone does not authorize overwriting; the output must be provably complete or absent before the job proceeds.
- The OpenAI client is not created until translation runs, so the API key is not required to start the app.
- Keep `.env` out of version control (it is already ignored).

## Architecture

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for an overview of the components, data flow, and queue design.
