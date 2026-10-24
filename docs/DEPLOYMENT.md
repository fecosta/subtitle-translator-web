# Mac Mini Deployment Guide

This guide deploys Subtitle Translator on a Mac Mini using Docker Compose. The web UI is only exposed on the Mac's loopback interface and is accessed from another machine via an SSH tunnel.

## Prerequisites

- Mac Mini with macOS 11+ (Apple Silicon or Intel)
- Docker Desktop or Docker Engine + Docker Compose installed
- OpenAI API key (only required for translation; browsing and scanning work without it)
- SSH access to the Mac Mini from the machine you will browse from

## 1. Copy the project to the Mac Mini

```bash
# From your development machine
rsync -av --exclude='.venv' --exclude='.git' \
  ./ subtitle-translator/ \
  user@mac-mini.local:~/subtitle-translator/
```

Or clone the repository on the Mac Mini.

## 2. Configure environment variables

On the Mac Mini:

```bash
cd ~/subtitle-translator
cp .env.example .env
```

Edit `.env` with paths that make sense for the Mac. Example:

```env
OPENAI_API_KEY=sk-...
HOST=0.0.0.0
PORT=8090
MOVIE_PATH=/Volumes/Media/Movies
TV_PATH=/Volumes/Media/TV
DATABASE_URL=sqlite:////Users/your-user/subtitle-translator-state/subtitle_translator.db
APP_STATE_PATH=/Users/your-user/subtitle-translator-state
OPENAI_MODEL=gpt-4o-mini
CHUNK_SIZE=40
SECRET_KEY=$(openssl rand -hex 32)
```

`SECRET_KEY` can be generated with:

```bash
openssl rand -hex 32
```

## 3. Start the container

```bash
cd ~/subtitle-translator
docker compose up -d
```

Verify it is running:

```bash
docker compose logs -f
```

The compose file binds the container port to `127.0.0.1:8090` on the Mac, so it is not reachable from the local network directly.

### Verify write permissions before translating

Media folders are mounted read-write so subtitles can be saved next to the video files. Before running your first translation job, confirm the container can write to them:

```bash
docker compose exec subtitle-translator touch /media/movies/.write-test
docker compose exec subtitle-translator rm /media/movies/.write-test
docker compose exec subtitle-translator touch /media/tv/.write-test
docker compose exec subtitle-translator rm /media/tv/.write-test
```

If any command fails with "Permission denied", the container UID does not match the host owner. Fix the host directory ownership or add a `user:` line to `docker-compose.yml` that matches the media owner. Do not run the container as privileged.

## 4. Access via SSH port forwarding

From the machine you are browsing on, open a terminal and run:

```bash
ssh -L 8090:127.0.0.1:8090 user@mac-mini.local
```

Keep the terminal open. Then open http://127.0.0.1:8090 in your browser on the local machine.

### Background tunnel with autossh (optional)

```bash
autossh -M 0 -N -L 8090:127.0.0.1:8090 user@mac-mini.local
```

## 5. Scan your library

Open the dashboard and click **Scan library**. The scan walks `MOVIE_PATH` and `TV_PATH`, classifies each video, and caches the results. Then browse movies/TV and enqueue translation jobs.

## 6. Updating after code changes

On the Mac Mini:

```bash
cd ~/subtitle-translator
docker compose down
docker compose build --no-cache
docker compose up -d
```

## 7. Worker ownership and graceful shutdown

Only one application process may own the queue. `docker compose down` performs a graceful shutdown: the active translation thread is allowed to finish and the heartbeat is released only after the worker stops. Do not scale the service or send `SIGKILL` during an active translation unless you are prepared to retry the interrupted job after restart.

If a container is killed while translating, the next startup will detect the stale heartbeat, recover the job as `INTERRUPTED`, and let you retry it.

## 8. Backups

Back up the state directory configured by `APP_STATE_PATH`. It contains:

- `subtitle_translator.db` (SQLite job queue)
- `library_cache.json` (last scan results)

## Troubleshooting

- **Container exits immediately**: check `docker compose logs` for permission errors on the state directory or a second process heartbeat conflict. Only one application process may use the database at a time.
- **Media not visible**: ensure the paths in `.env` match the volume mounts in `docker-compose.yml` and that Docker has file-system access to those locations (macOS: File sharing in Docker Desktop).
- **Translation jobs fail with FFmpeg errors**: verify FFmpeg is installed in the image (`docker compose exec subtitle-translator ffmpeg -version`). The Dockerfile installs it automatically.
- **Dashboard works but translations fail**: make sure `OPENAI_API_KEY` is set. The app starts without it, but translation jobs cannot run.
