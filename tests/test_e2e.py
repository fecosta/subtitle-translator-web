"""End-to-end test with mocked translation provider."""

import asyncio
import os
import re
from pathlib import Path
from unittest.mock import patch

import subtitle_translator.web.app as _app_module

import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from subtitle_translator.db import Database
from subtitle_translator.worker import TranslationWorker


def _mock_translate(model: str, instructions: str, input_text: str) -> str:
    blocks = []
    for match in re.finditer(r"\[\[ID:(\d+)\]\]\n(.*?)(?=\n\n\[\[ID:|$)", input_text, re.S):
        blocks.append(f"[[ID:{match.group(1)}]]\nTradução: {match.group(2).strip()}")
    return "\n\n".join(blocks)


@pytest_asyncio.fixture
async def e2e_app(tmp_path: Path):
    movies = tmp_path / "movies"
    tv = tmp_path / "tv"
    state = tmp_path / "state"
    movies.mkdir(parents=True)
    tv.mkdir(parents=True)
    state.mkdir(parents=True)

    db_path = tmp_path / "e2e.db"
    os.environ["MOVIE_PATH"] = str(movies)
    os.environ["TV_PATH"] = str(tv)
    os.environ["APP_STATE_PATH"] = str(state)
    os.environ["DATABASE_URL"] = "sqlite:///" + str(db_path)
    os.environ["OPENAI_API_KEY"] = "dummy"

    (movies / "Movie.2024.mkv").write_bytes(b"fake video")
    (movies / "Movie.2024.eng.srt").write_text(
        "1\n00:00:01,000 --> 00:00:04,000\nHello, world.\n\n"
        "2\n00:00:05,000 --> 00:00:08,000\nThis is a test subtitle.\n"
    )

    from subtitle_translator.web.app import app
    from subtitle_translator.worker import build_translate_fn as real_build_translate_fn

    # Patch the translate function only for this fixture so other tests get the
    # real builder back afterwards.
    with patch.object(
        _app_module, "build_translate_fn", lambda settings: _mock_translate
    ):
        async with LifespanManager(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                yield client, movies, db_path


@pytest.mark.asyncio
async def test_full_translation_flow(e2e_app):
    client, movies, db_path = e2e_app

    # 1. Dashboard loads.
    response = await client.get("/")
    assert response.status_code == 200
    csrf = client.cookies.get("csrf_token")
    assert csrf

    # 2. Scan discovers media.
    response = await client.post("/scan", data={"csrf_token": csrf}, follow_redirects=True)
    assert response.status_code == 200

    # 3. Movies page shows candidate.
    response = await client.get("/movies")
    assert response.status_code == 200
    assert "Movie.2024" in response.text
    assert "TRANSLATE" in response.text

    # 4. Create translation job.
    response = await client.post(
        "/jobs/create",
        data={
            "csrf_token": csrf,
            "media_path": str(movies / "Movie.2024.mkv"),
            "library_type": "movie",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    # 5. Manually run worker in the same event loop to execute the job.
    from subtitle_translator.config import load_settings

    settings = load_settings()
    db = Database(str(db_path))
    worker = TranslationWorker(db, settings, _mock_translate)
    await worker.start()

    # Poll until the job finishes.
    for _ in range(20):
        await asyncio.sleep(0.2)
        counts = await db.job_counts()
        if counts["COMPLETED"] + counts["FAILED"] > 0:
            break

    await worker.stop()

    # 6. Verify job completed.
    response = await client.get("/jobs")
    assert response.status_code == 200
    assert "COMPLETED" in response.text

    # 7. Verify Portuguese SRT output.
    output = movies / "Movie.2024.pt-BR.srt"
    assert output.exists()
    text = output.read_text(encoding="utf-8")
    assert "Tradução:" in text
    assert "00:00:01,000 --> 00:00:04,000" in text
