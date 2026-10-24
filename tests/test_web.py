"""Tests for the web application endpoints and security."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from subtitle_translator.web.app import app


@pytest.fixture
def client(tmp_path: Path, monkeypatch):
    media = tmp_path / "media"
    movies = media / "movies"
    tv = media / "tv"
    state = tmp_path / "state"
    movies.mkdir(parents=True)
    tv.mkdir(parents=True)
    state.mkdir(parents=True)

    db_path = tmp_path / "test.db"
    monkeypatch.setenv("MOVIE_PATH", str(movies))
    monkeypatch.setenv("TV_PATH", str(tv))
    monkeypatch.setenv("APP_STATE_PATH", str(state))
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + str(db_path))
    monkeypatch.setenv("OPENAI_API_KEY", "dummy")

    # Avoid ffprobe for these web tests.
    with patch("subtitle_translator.subtitles.probe_subtitles", return_value=[]):
        with TestClient(app) as c:
            # Prime the CSRF cookie.
            response = c.get("/")
            assert response.status_code == 200
            yield c


def _csrf(c):
    return c.cookies.get("csrf_token")


def test_dashboard_renders(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "Dashboard" in response.text
    assert "csrf-token" in response.text
    assert "set-cookie" in response.headers.get("set-cookie", "").lower() or client.cookies.get("csrf_token")


def test_movies_list_and_search(client, tmp_path):
    (tmp_path / "media" / "movies" / "Film.mkv").write_bytes(b"x")
    (tmp_path / "media" / "movies" / "Film.eng.srt").write_text("hello\n")
    client.post("/scan", data={"csrf_token": _csrf(client)})

    response = client.get("/movies")
    assert response.status_code == 200
    assert "Film" in response.text

    response = client.get("/movies?q=Other")
    assert "Film" not in response.text


def test_tv_list(client, tmp_path):
    show = tmp_path / "media" / "tv" / "Show" / "Season 1"
    show.mkdir(parents=True)
    (show / "S01E01.mkv").write_bytes(b"x")
    (show / "S01E01.eng.srt").write_text("hello\n")
    client.post("/scan", data={"csrf_token": _csrf(client)})

    response = client.get("/tv")
    assert response.status_code == 200
    assert "Show" in response.text


def test_translation_request_validation(client, tmp_path):
    (tmp_path / "media" / "movies" / "Film.mkv").write_bytes(b"x")
    (tmp_path / "media" / "movies" / "Film.eng.srt").write_text("hello\n")
    client.post("/scan", data={"csrf_token": _csrf(client)})

    response = client.post(
        "/jobs/create",
        data={
            "csrf_token": _csrf(client),
            "media_path": str(tmp_path / "media" / "movies" / "Film.mkv"),
            "library_type": "movie",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/jobs"


def test_translation_request_without_english_source(client, tmp_path):
    (tmp_path / "media" / "movies" / "Film.mkv").write_bytes(b"x")
    client.post("/scan", data={"csrf_token": _csrf(client)})

    response = client.post(
        "/jobs/create",
        data={
            "csrf_token": _csrf(client),
            "media_path": str(tmp_path / "media" / "movies" / "Film.mkv"),
            "library_type": "movie",
        },
    )
    assert response.status_code == 400


def test_csrf_protection(client):
    response = client.post("/scan", data={"csrf_token": "invalid"})
    assert response.status_code == 403


def test_path_traversal_rejected(client, tmp_path):
    (tmp_path / "media" / "movies" / "Film.mkv").write_bytes(b"x")
    (tmp_path / "media" / "movies" / "Film.eng.srt").write_text("hello\n")
    client.post("/scan", data={"csrf_token": _csrf(client)})

    response = client.post(
        "/jobs/create",
        data={
            "csrf_token": _csrf(client),
            "media_path": "/etc/passwd",
            "library_type": "movie",
        },
    )
    assert response.status_code == 400


def test_filesystem_allowlist_enforcement(client, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "Film.mkv").write_bytes(b"x")
    (outside / "Film.eng.srt").write_text("hello\n")

    response = client.post(
        "/jobs/create",
        data={
            "csrf_token": _csrf(client),
            "media_path": str(outside / "Film.mkv"),
            "library_type": "movie",
        },
    )
    assert response.status_code == 400
