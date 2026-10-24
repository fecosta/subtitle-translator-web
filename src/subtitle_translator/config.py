"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _path(value: str | None, default: str) -> Path:
    return Path(value or default).expanduser()


def _resolve_database_url(value: str) -> str:
    """Return a filesystem path string from a SQLite URL."""
    if value.startswith("sqlite:///"):
        return value[len("sqlite:///") :]
    return value


@dataclass(frozen=True, slots=True)
class Settings:
    host: str
    port: int
    movie_path: Path
    tv_path: Path
    database_url: str
    openai_api_key: str | None
    openai_model: str
    chunk_size: int
    secret_key: bytes
    app_state_path: Path

    @property
    def api_key_configured(self) -> bool:
        return bool(self.openai_api_key)


def load_settings() -> Settings:
    secret = os.environ.get("SECRET_KEY", "").encode()
    if not secret:
        secret = b"subtitle-translator-development-secret-key"

    return Settings(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8090")),
        movie_path=_path(os.environ.get("MOVIE_PATH"), "~/media/movies"),
        tv_path=_path(os.environ.get("TV_PATH"), "~/media/tv"),
        database_url=_resolve_database_url(
            os.environ.get(
                "DATABASE_URL",
                "sqlite:///" + str(Path(__file__).resolve().parents[2] / "data" / "subtitle_translator.db"),
            )
        ),
        openai_api_key=os.environ.get("OPENAI_API_KEY") or None,
        openai_model=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
        chunk_size=int(os.environ.get("CHUNK_SIZE", "40")),
        secret_key=secret,
        app_state_path=_path(os.environ.get("APP_STATE_PATH"), "~/subtitle-translator-state"),
    )
