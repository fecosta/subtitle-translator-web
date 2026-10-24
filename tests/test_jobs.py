"""Tests for the SQLite-backed job queue."""

import asyncio

import pytest
import pytest_asyncio

from subtitle_translator.db import Database, JobQueueError


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "jobs.db"))
    await database.migrate()
    return database


@pytest.mark.asyncio
async def test_create_and_claim_job(db):
    job = await db.create_job(
        media_type="movie",
        media_path="/movies/Movie.mkv",
        source_type="external",
        source_path="/movies/Movie.eng.srt",
        source_stream_index=None,
        output_path="/movies/Movie.pt-BR.srt",
        title="Movie",
        library_type="movie",
    )
    assert job.status == "QUEUED"

    claimed = await db.claim_next_job()
    assert claimed is not None
    assert claimed.id == job.id
    assert claimed.status == "RUNNING"

    # No more jobs.
    assert await db.claim_next_job() is None


@pytest.mark.asyncio
async def test_fifo_ordering(db):
    for i in range(3):
        await db.create_job(
            media_type="movie",
            media_path=f"/movies/Movie{i}.mkv",
            source_type="external",
            source_path=f"/movies/Movie{i}.eng.srt",
            source_stream_index=None,
            output_path=f"/movies/Movie{i}.pt-BR.srt",
            title=f"Movie{i}",
            library_type="movie",
        )

    ids = []
    while True:
        job = await db.claim_next_job()
        if job is None:
            break
        ids.append(job.id)

    assert ids == sorted(ids)


@pytest.mark.asyncio
async def test_duplicate_active_job_prevention(db):
    await db.create_job(
        media_type="movie",
        media_path="/movies/Movie.mkv",
        source_type="external",
        source_path="/movies/Movie.eng.srt",
        source_stream_index=None,
        output_path="/movies/Movie.pt-BR.srt",
        title="Movie",
        library_type="movie",
    )

    with pytest.raises(JobQueueError):
        await db.create_job(
            media_type="movie",
            media_path="/movies/Movie.mkv",
            source_type="external",
            source_path="/movies/Movie.eng.srt",
            source_stream_index=None,
            output_path="/movies/Movie.pt-BR.srt",
            title="Movie",
            library_type="movie",
        )


@pytest.mark.asyncio
async def test_state_transitions_and_failure(db):
    job = await db.create_job(
        media_type="movie",
        media_path="/movies/Movie.mkv",
        source_type="external",
        source_path="/movies/Movie.eng.srt",
        source_stream_index=None,
        output_path="/movies/Movie.pt-BR.srt",
        title="Movie",
        library_type="movie",
    )

    claimed = await db.claim_next_job()
    await db.update_progress(claimed.id, 5, 10)
    await db.mark_failed(claimed.id, "API error")

    updated = await db.get_job(claimed.id)
    assert updated.status == "FAILED"
    assert updated.error_message == "API error"
    assert updated.progress_current == 5


@pytest.mark.asyncio
async def test_interrupted_recovery_and_retry(db):
    job = await db.create_job(
        media_type="movie",
        media_path="/movies/Movie.mkv",
        source_type="external",
        source_path="/movies/Movie.eng.srt",
        source_stream_index=None,
        output_path="/movies/Movie.pt-BR.srt",
        title="Movie",
        library_type="movie",
    )

    claimed = await db.claim_next_job()
    # Simulate process crash by resetting running jobs.
    reset_count = await db.reset_running_jobs()
    assert reset_count == 1

    recovered = await db.get_job(job.id)
    assert recovered.status == "INTERRUPTED"

    retried = await db.retry_job(job.id)
    assert retried.status == "QUEUED"

    claimed_again = await db.claim_next_job()
    assert claimed_again.id == job.id
    assert claimed_again.status == "RUNNING"


@pytest.mark.asyncio
async def test_job_counts(db):
    await db.create_job(
        media_type="movie",
        media_path="/movies/A.mkv",
        source_type="external",
        source_path="/movies/A.eng.srt",
        source_stream_index=None,
        output_path="/movies/A.pt-BR.srt",
        title="A",
        library_type="movie",
    )
    await db.create_job(
        media_type="movie",
        media_path="/movies/B.mkv",
        source_type="external",
        source_path="/movies/B.eng.srt",
        source_stream_index=None,
        output_path="/movies/B.pt-BR.srt",
        title="B",
        library_type="movie",
    )
    j2 = await db.claim_next_job()
    await db.mark_completed(j2.id)

    counts = await db.job_counts()
    assert counts["QUEUED"] == 1
    assert counts["COMPLETED"] == 1
