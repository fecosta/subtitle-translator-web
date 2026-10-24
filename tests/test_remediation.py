"""Regression tests for PR #1 remediation findings."""

import asyncio
import json
import os
import re
from pathlib import Path
from unittest.mock import patch

import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from subtitle_translator.db import Database, JobQueueError
from subtitle_translator.library import LibraryService
from subtitle_translator.subtitles import SubtitleSource, VideoClassification
from subtitle_translator.worker import TranslationWorker, _stable_extracted_path


def _mock_translate(model: str, instructions: str, input_text: str) -> str:
    blocks = []
    for match in re.finditer(r"\[\[ID:(\d+)\]\]\n(.*?)(?=\n\n\[\[ID:|$)", input_text, re.S):
        blocks.append(f"[[ID:{match.group(1)}]]\nTradução: {match.group(2).strip()}")
    return "\n\n".join(blocks)


@pytest_asyncio.fixture
async def responsive_app(tmp_path: Path):
    movies = tmp_path / "movies"
    tv = tmp_path / "tv"
    state = tmp_path / "state"
    for path in (movies, tv, state):
        path.mkdir(parents=True)

    db_path = tmp_path / "app.db"
    os.environ["MOVIE_PATH"] = str(movies)
    os.environ["TV_PATH"] = str(tv)
    os.environ["APP_STATE_PATH"] = str(state)
    os.environ["DATABASE_URL"] = "sqlite:///" + str(db_path)
    os.environ["OPENAI_API_KEY"] = "dummy"

    call_count = {"started": 0}

    def slow_translate(model: str, instructions: str, input_text: str) -> str:
        call_count["started"] += 1
        # Simulate a slow blocking API call.
        import time

        time.sleep(0.6)
        return _mock_translate(model, instructions, input_text)

    from subtitle_translator.web.app import app
    from subtitle_translator.worker import build_translate_fn as real_build_translate_fn

    import subtitle_translator.web.app as app_module

    app_module.build_translate_fn = lambda settings: slow_translate

    try:
        async with LifespanManager(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                yield client, movies, call_count
    finally:
        app_module.build_translate_fn = real_build_translate_fn


@pytest.mark.asyncio
async def test_web_request_responsive_during_translation(responsive_app):
    """Blocking translation work must not stall the web event loop."""
    client, movies, call_count = responsive_app

    (movies / "Movie.mkv").write_bytes(b"fake video")
    (movies / "Movie.eng.srt").write_text(
        "1\n00:00:01,000 --> 00:00:04,000\nHello.\n\n"
        "2\n00:00:05,000 --> 00:00:08,000\nWorld.\n"
    )

    response = await client.get("/")
    assert response.status_code == 200
    csrf = client.cookies.get("csrf_token")

    await client.post("/scan", data={"csrf_token": csrf}, follow_redirects=True)

    response = await client.post(
        "/jobs/create",
        data={
            "csrf_token": csrf,
            "media_path": str(movies / "Movie.mkv"),
            "library_type": "movie",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    # Wait until the worker thread has entered the slow translate function.
    for _ in range(40):
        await asyncio.sleep(0.1)
        if call_count["started"] >= 1:
            break
    assert call_count["started"] >= 1

    # This request must complete quickly even though translation is active.
    response = await asyncio.wait_for(client.get("/"), timeout=1.0)
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_concurrent_claim_returns_only_one_job(tmp_path: Path):
    """Only one worker may claim the same queued job."""
    db_path = tmp_path / "jobs.db"
    db1 = Database(str(db_path))
    await db1.migrate()
    db2 = Database(str(db_path))

    await db1.create_job(
        media_type="movie",
        media_path="/movies/Movie.mkv",
        source_type="external",
        source_path="/movies/Movie.eng.srt",
        source_stream_index=None,
        output_path="/movies/Movie.pt-BR.srt",
        title="Movie",
        library_type="movie",
    )

    results = await asyncio.gather(db1.claim_next_job(), db2.claim_next_job())
    claimed = [r for r in results if r is not None]
    assert len(claimed) == 1
    assert claimed[0].status == "RUNNING"


@pytest.mark.asyncio
async def test_concurrent_create_job_rejects_duplicate_active(tmp_path: Path):
    """The database must reject two active jobs for the same output path."""
    db_path = tmp_path / "jobs.db"
    db = Database(str(db_path))
    await db.migrate()

    kwargs = {
        "media_type": "movie",
        "media_path": "/movies/Movie.mkv",
        "source_type": "external",
        "source_path": "/movies/Movie.eng.srt",
        "source_stream_index": None,
        "output_path": "/movies/Movie.pt-BR.srt",
        "title": "Movie",
        "library_type": "movie",
    }

    await db.create_job(**kwargs)

    async def attempt():
        try:
            await db.create_job(**kwargs)
            return "created"
        except JobQueueError:
            return "rejected"

    results = await asyncio.gather(attempt(), attempt())
    assert results.count("rejected") >= 1


@pytest.mark.asyncio
async def test_single_process_enforcement(tmp_path: Path):
    """A second process must be refused while ownership from the first is fresh."""
    db_path = tmp_path / "jobs.db"
    db1 = Database(str(db_path))
    await db1.migrate()
    await db1.acquire_ownership()

    db2 = Database(str(db_path))
    with pytest.raises(JobQueueError, match="Another process"):
        await db2.acquire_ownership()


@pytest.mark.asyncio
async def test_existing_output_same_entry_count_is_rejected(tmp_path: Path):
    """An existing subtitle with matching entry counts must not be auto-completed."""
    movies = tmp_path / "movies"
    state = tmp_path / "state"
    movies.mkdir(parents=True)
    state.mkdir(parents=True)

    video = movies / "Movie.mkv"
    video.write_bytes(b"fake video")
    source = movies / "Movie.eng.srt"
    source.write_text(
        "1\n00:00:01,000 --> 00:00:04,000\nHello.\n\n"
        "2\n00:00:05,000 --> 00:00:08,000\nWorld.\n"
    )
    output = movies / "Movie.pt-BR.srt"
    original_output = (
        "1\n00:00:01,000 --> 00:00:04,000\nOlá.\n\n"
        "2\n00:00:05,000 --> 00:00:08,000\nMundo.\n"
    )
    output.write_text(original_output)

    db_path = tmp_path / "jobs.db"
    db = Database(str(db_path))
    await db.migrate()
    await db.acquire_ownership()

    job = await db.create_job(
        media_type="movie",
        media_path=str(video),
        source_type="external",
        source_path=str(source),
        source_stream_index=None,
        output_path=str(output),
        title="Movie",
        library_type="movie",
    )
    await db.claim_next_job()

    # Simulate a crashed previous process and retry the interrupted job.
    await db.unregister_heartbeat()
    await db.reset_running_jobs()
    retried = await db.retry_job(job.id)
    assert retried.status == "QUEUED"

    from subtitle_translator.config import Settings

    settings = Settings(
        host="127.0.0.1",
        port=8090,
        movie_path=movies,
        tv_path=tmp_path / "tv",
        database_url="sqlite:///" + str(db_path),
        openai_api_key="dummy",
        openai_model="gpt-4o-mini",
        chunk_size=40,
        secret_key=b"test",
        app_state_path=state,
    )

    worker = TranslationWorker(db, settings, _mock_translate)
    await worker.start()

    for _ in range(30):
        await asyncio.sleep(0.1)
        counts = await db.job_counts()
        if counts["COMPLETED"] + counts["FAILED"] > 0:
            break

    await worker.stop()

    updated = await db.get_job(job.id)
    assert updated.status == "FAILED"
    assert "already exists" in updated.error_message
    assert output.read_text() == original_output


@pytest.mark.asyncio
async def test_embedded_extraction_uses_stable_path(tmp_path: Path):
    """Embedded subtitles are extracted to a deterministic path for stable retries."""
    movies = tmp_path / "movies"
    state = tmp_path / "state"
    movies.mkdir(parents=True)
    state.mkdir(parents=True)

    video = movies / "Movie.mkv"
    video.write_bytes(b"fake video")

    source_text = "1\n00:00:01,000 --> 00:00:04,000\nHello.\n"
    stable = _stable_extracted_path(state, video, 0)
    assert stable == _stable_extracted_path(state, video, 0)

    extract_calls = []

    def fake_extract(embedded_video, stream_index, output):
        extract_calls.append((str(embedded_video), stream_index, str(output)))
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(source_text)

    db_path = tmp_path / "jobs.db"
    db = Database(str(db_path))
    await db.migrate()
    await db.acquire_ownership()

    job = await db.create_job(
        media_type="movie",
        media_path=str(video),
        source_type="embedded",
        source_path=None,
        source_stream_index=0,
        output_path=str(movies / "Movie.pt-BR.srt"),
        title="Movie",
        library_type="movie",
    )

    from subtitle_translator.config import Settings

    settings = Settings(
        host="127.0.0.1",
        port=8090,
        movie_path=movies,
        tv_path=tmp_path / "tv",
        database_url="sqlite:///" + str(db_path),
        openai_api_key="dummy",
        openai_model="gpt-4o-mini",
        chunk_size=40,
        secret_key=b"test",
        app_state_path=state,
    )

    with patch("subtitle_translator.worker.extract_embedded_subtitle", fake_extract):
        worker = TranslationWorker(db, settings, _mock_translate)
        await worker.start()

        for _ in range(30):
            await asyncio.sleep(0.1)
            counts = await db.job_counts()
            if counts["COMPLETED"] + counts["FAILED"] > 0:
                break

        await worker.stop()

    assert len(extract_calls) == 1
    assert extract_calls[0][2] == str(stable)

    updated = await db.get_job(job.id)
    assert updated.status == "COMPLETED"


@pytest.mark.asyncio
async def test_incomplete_existing_output_is_rejected(tmp_path: Path):
    """An existing incomplete output without a checkpoint must not be overwritten."""
    movies = tmp_path / "movies"
    state = tmp_path / "state"
    movies.mkdir(parents=True)
    state.mkdir(parents=True)

    video = movies / "Movie.mkv"
    video.write_bytes(b"fake video")
    source = movies / "Movie.eng.srt"
    source.write_text(
        "1\n00:00:01,000 --> 00:00:04,000\nHello.\n\n"
        "2\n00:00:05,000 --> 00:00:08,000\nWorld.\n"
    )
    output = movies / "Movie.pt-BR.srt"
    output.write_text("incomplete output\n")

    db_path = tmp_path / "jobs.db"
    db = Database(str(db_path))
    await db.migrate()
    await db.acquire_ownership()

    job = await db.create_job(
        media_type="movie",
        media_path=str(video),
        source_type="external",
        source_path=str(source),
        source_stream_index=None,
        output_path=str(output),
        title="Movie",
        library_type="movie",
    )

    from subtitle_translator.config import Settings

    settings = Settings(
        host="127.0.0.1",
        port=8090,
        movie_path=movies,
        tv_path=tmp_path / "tv",
        database_url="sqlite:///" + str(db_path),
        openai_api_key="dummy",
        openai_model="gpt-4o-mini",
        chunk_size=40,
        secret_key=b"test",
        app_state_path=state,
    )

    worker = TranslationWorker(db, settings, _mock_translate)
    await worker.start()

    for _ in range(30):
        await asyncio.sleep(0.1)
        counts = await db.job_counts()
        if counts["FAILED"] > 0:
            break

    await worker.stop()

    updated = await db.get_job(job.id)
    assert updated.status == "FAILED"
    assert "already exists" in updated.error_message


@pytest.mark.asyncio
async def test_embedded_interrupted_job_resumes_from_checkpoint(tmp_path: Path):
    """Retrying an embedded job reuses the stable extracted source and checkpoint."""
    movies = tmp_path / "movies"
    state = tmp_path / "state"
    movies.mkdir(parents=True)
    state.mkdir(parents=True)

    video = movies / "Movie.mkv"
    video.write_bytes(b"fake video")
    source_text = "1\n00:00:01,000 --> 00:00:04,000\nHello.\n\n" "2\n00:00:05,000 --> 00:00:08,000\nWorld.\n"

    extract_calls = []

    def fake_extract(embedded_video, stream_index, output):
        extract_calls.append((str(embedded_video), stream_index, str(output)))
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(source_text)

    attempts = {"count": 0}

    def flaky_translate(model: str, instructions: str, input_text: str) -> str:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise ValueError("API outage")
        return _mock_translate(model, instructions, input_text)

    db_path = tmp_path / "jobs.db"
    db = Database(str(db_path))
    await db.migrate()
    await db.acquire_ownership()

    job = await db.create_job(
        media_type="movie",
        media_path=str(video),
        source_type="embedded",
        source_path=None,
        source_stream_index=0,
        output_path=str(movies / "Movie.pt-BR.srt"),
        title="Movie",
        library_type="movie",
    )

    from subtitle_translator.config import Settings

    settings = Settings(
        host="127.0.0.1",
        port=8090,
        movie_path=movies,
        tv_path=tmp_path / "tv",
        database_url="sqlite:///" + str(db_path),
        openai_api_key="dummy",
        openai_model="gpt-4o-mini",
        chunk_size=40,
        secret_key=b"test",
        app_state_path=state,
    )

    with patch("subtitle_translator.worker.extract_embedded_subtitle", fake_extract):
        worker = TranslationWorker(db, settings, flaky_translate)
        await worker.start()

        for _ in range(30):
            await asyncio.sleep(0.1)
            counts = await db.job_counts()
            if counts["FAILED"] + counts["COMPLETED"] > 0:
                break

        await worker.stop()

    assert attempts["count"] >= 1

    # First run failed; the job is now FAILED. Retry it.
    retried = await db.retry_job(job.id)
    assert retried.status == "QUEUED"

    with patch("subtitle_translator.worker.extract_embedded_subtitle", fake_extract):
        worker2 = TranslationWorker(db, settings, _mock_translate)
        await worker2.start()

        for _ in range(30):
            await asyncio.sleep(0.1)
            counts = await db.job_counts()
            if counts["COMPLETED"] > 0:
                break

        await worker2.stop()

    # Extraction should only happen once because the stable path is reused.
    assert len(extract_calls) == 1

    updated = await db.get_job(job.id)
    assert updated.status == "COMPLETED"


def test_library_cache_round_trip_preserves_sources(tmp_path: Path):
    """Cached classifications must keep subtitle sources and selected source."""
    movies = tmp_path / "movies"
    movies.mkdir(parents=True)
    video = movies / "Film.mkv"
    video.write_bytes(b"x")
    (movies / "Film.eng.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n")

    state = tmp_path / "state"
    service = LibraryService(movie_path=movies, tv_path=tmp_path / "tv", state_path=state)
    result = asyncio.run(service.scan())
    assert result["movies"] == 1

    loaded = LibraryService(movie_path=movies, tv_path=tmp_path / "tv", state_path=state)
    loaded.load()

    movie = loaded.movies[0]
    assert movie.classification.status == "TRANSLATE"
    assert len(movie.classification.sources) == 1
    assert movie.classification.selected_source is not None
    assert movie.classification.selected_source.kind == "external"


def test_library_cache_backward_compatibility(tmp_path: Path):
    """Older caches without source lists load safely."""
    state = tmp_path / "state"
    state.mkdir(parents=True)
    cache = {
        "movies": [
            {
                "path": str(tmp_path / "Film.mkv"),
                "classification": {
                    "video": str(tmp_path / "Film.mkv"),
                    "status": "TRANSLATE",
                    "reason": "external English",
                },
            }
        ],
        "episodes": [],
    }
    (state / "library_cache.json").write_text(json.dumps(cache))

    service = LibraryService(
        movie_path=tmp_path / "movies",
        tv_path=tmp_path / "tv",
        state_path=state,
    )
    service.load()
    assert len(service.movies) == 1
    assert service.movies[0].classification.status == "TRANSLATE"
    assert service.movies[0].classification.sources == []


def test_missing_media_roots_preserve_cache(tmp_path: Path):
    """A scan with missing NAS roots must not overwrite the existing cache."""
    movies = tmp_path / "movies"
    movies.mkdir(parents=True)
    video = movies / "Film.mkv"
    video.write_bytes(b"x")
    (movies / "Film.eng.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n")

    state = tmp_path / "state"
    service = LibraryService(
        movie_path=movies, tv_path=tmp_path / "tv", state_path=state
    )
    asyncio.run(service.scan())
    assert len(service.movies) == 1

    # Remove the media root and rescan.
    import shutil

    shutil.rmtree(movies)
    with pytest.raises(FileNotFoundError):
        asyncio.run(service.scan())

    # The previously loaded data should still be present.
    assert len(service.movies) == 1

    # A fresh load from cache should also still contain the movie.
    loaded = LibraryService(
        movie_path=tmp_path / "movies",
        tv_path=tmp_path / "tv",
        state_path=state,
    )
    loaded.load()
    assert len(loaded.movies) == 1


@pytest.mark.asyncio
async def test_concurrent_startup_ownership_is_atomic(tmp_path: Path):
    """Exactly one of two simultaneous startup attempts may acquire ownership."""
    db_path = tmp_path / "jobs.db"
    db1 = Database(str(db_path))
    await db1.migrate()
    db2 = Database(str(db_path))

    async def try_acquire(db: Database):
        try:
            await db.acquire_ownership()
            return "acquired"
        except JobQueueError:
            return "rejected"

    results = await asyncio.gather(try_acquire(db1), try_acquire(db2))
    assert sorted(results) == ["acquired", "rejected"]


@pytest.mark.asyncio
async def test_shutdown_waits_for_active_translation_and_keeps_ownership(tmp_path: Path):
    """Stop() waits for the translation thread; ownership is held until it finishes."""
    import time

    movies = tmp_path / "movies"
    state = tmp_path / "state"
    movies.mkdir(parents=True)
    state.mkdir(parents=True)

    video = movies / "Movie.mkv"
    video.write_bytes(b"fake video")
    source = movies / "Movie.eng.srt"
    source.write_text(
        "1\n00:00:01,000 --> 00:00:04,000\nHello.\n\n"
        "2\n00:00:05,000 --> 00:00:08,000\nWorld.\n"
    )

    db_path = tmp_path / "jobs.db"
    db = Database(str(db_path))
    await db.migrate()
    await db.acquire_ownership()

    job = await db.create_job(
        media_type="movie",
        media_path=str(video),
        source_type="external",
        source_path=str(source),
        source_stream_index=None,
        output_path=str(movies / "Movie.pt-BR.srt"),
        title="Movie",
        library_type="movie",
    )

    from subtitle_translator.config import Settings

    settings = Settings(
        host="127.0.0.1",
        port=8090,
        movie_path=movies,
        tv_path=tmp_path / "tv",
        database_url="sqlite:///" + str(db_path),
        openai_api_key="dummy",
        openai_model="gpt-4o-mini",
        chunk_size=40,
        secret_key=b"test",
        app_state_path=state,
    )

    slow_started = {"at": None}

    def slow_translate(model: str, instructions: str, input_text: str) -> str:
        slow_started["at"] = time.monotonic()
        time.sleep(0.5)
        return _mock_translate(model, instructions, input_text)

    worker = TranslationWorker(db, settings, slow_translate)
    await worker.start()

    # Wait until the blocking translation has started.
    for _ in range(50):
        await asyncio.sleep(0.02)
        if slow_started["at"] is not None:
            break
    assert slow_started["at"] is not None

    # While the translation thread is active, this process still owns the queue.
    db_check = Database(str(db_path))
    with pytest.raises(JobQueueError, match="Another process"):
        await db_check.acquire_ownership()

    # Stop returns only after the translation thread finishes.
    stop_start = time.monotonic()
    await worker.stop()
    assert time.monotonic() - stop_start >= 0.4

    updated = await db.get_job(job.id)
    assert updated.status == "COMPLETED"

    # After graceful stop, release ownership so a new process can take over.
    await db.unregister_heartbeat()

    db_new = Database(str(db_path))
    await db_new.acquire_ownership()
    await db_new.unregister_heartbeat()


@pytest.mark.asyncio
async def test_existing_output_with_checkpoint_is_rejected(tmp_path: Path):
    """An existing subtitle plus a checkpoint must be rejected; both files preserved."""
    movies = tmp_path / "movies"
    state = tmp_path / "state"
    movies.mkdir(parents=True)
    state.mkdir(parents=True)

    video = movies / "Movie.mkv"
    video.write_bytes(b"fake video")
    source = movies / "Movie.eng.srt"
    source.write_text(
        "1\n00:00:01,000 --> 00:00:04,000\nHello.\n\n"
        "2\n00:00:05,000 --> 00:00:08,000\nWorld.\n"
    )
    output = movies / "Movie.pt-BR.srt"
    original_output = (
        "1\n00:00:01,000 --> 00:00:04,000\nOlá.\n\n"
        "2\n00:00:05,000 --> 00:00:08,000\nMundo.\n"
    )
    output.write_text(original_output)
    checkpoint = movies / "Movie.pt-BR.srt.checkpoint.json"
    checkpoint.write_text("{}")

    db_path = tmp_path / "jobs.db"
    db = Database(str(db_path))
    await db.migrate()
    await db.acquire_ownership()

    job = await db.create_job(
        media_type="movie",
        media_path=str(video),
        source_type="external",
        source_path=str(source),
        source_stream_index=None,
        output_path=str(output),
        title="Movie",
        library_type="movie",
    )

    from subtitle_translator.config import Settings

    settings = Settings(
        host="127.0.0.1",
        port=8090,
        movie_path=movies,
        tv_path=tmp_path / "tv",
        database_url="sqlite:///" + str(db_path),
        openai_api_key="dummy",
        openai_model="gpt-4o-mini",
        chunk_size=40,
        secret_key=b"test",
        app_state_path=state,
    )

    translate_calls = {"count": 0}

    def counting_translate(*args, **kwargs):
        translate_calls["count"] += 1
        return _mock_translate(*args, **kwargs)

    worker = TranslationWorker(db, settings, counting_translate)
    await worker.start()

    for _ in range(30):
        await asyncio.sleep(0.1)
        counts = await db.job_counts()
        if counts["COMPLETED"] + counts["FAILED"] > 0:
            break

    await worker.stop()

    updated = await db.get_job(job.id)
    assert updated.status == "FAILED"
    assert "already exists" in updated.error_message
    assert translate_calls["count"] == 0
    assert output.read_text() == original_output
    assert checkpoint.exists()


@pytest.mark.asyncio
async def test_existing_output_with_checkpoint_incomplete_is_rejected(tmp_path: Path):
    """An incomplete output plus a checkpoint must not be overwritten automatically."""
    movies = tmp_path / "movies"
    state = tmp_path / "state"
    movies.mkdir(parents=True)
    state.mkdir(parents=True)

    video = movies / "Movie.mkv"
    video.write_bytes(b"fake video")
    source = movies / "Movie.eng.srt"
    source.write_text(
        "1\n00:00:01,000 --> 00:00:04,000\nHello.\n\n"
        "2\n00:00:05,000 --> 00:00:08,000\nWorld.\n"
    )
    output = movies / "Movie.pt-BR.srt"
    output.write_text("incomplete output\n")
    checkpoint = movies / "Movie.pt-BR.srt.checkpoint.json"
    checkpoint.write_text("{}")

    db_path = tmp_path / "jobs.db"
    db = Database(str(db_path))
    await db.migrate()
    await db.acquire_ownership()

    job = await db.create_job(
        media_type="movie",
        media_path=str(video),
        source_type="external",
        source_path=str(source),
        source_stream_index=None,
        output_path=str(output),
        title="Movie",
        library_type="movie",
    )

    from subtitle_translator.config import Settings

    settings = Settings(
        host="127.0.0.1",
        port=8090,
        movie_path=movies,
        tv_path=tmp_path / "tv",
        database_url="sqlite:///" + str(db_path),
        openai_api_key="dummy",
        openai_model="gpt-4o-mini",
        chunk_size=40,
        secret_key=b"test",
        app_state_path=state,
    )

    worker = TranslationWorker(db, settings, _mock_translate)
    await worker.start()

    for _ in range(30):
        await asyncio.sleep(0.1)
        counts = await db.job_counts()
        if counts["FAILED"] > 0:
            break

    await worker.stop()

    updated = await db.get_job(job.id)
    assert updated.status == "FAILED"
    assert "already exists" in updated.error_message
    assert output.exists()
    assert checkpoint.exists()
