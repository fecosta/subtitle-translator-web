"""Validation for the Docker Compose setup."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def compose_text() -> str:
    path = Path(__file__).resolve().parents[1] / "docker-compose.yml"
    return path.read_text(encoding="utf-8")


def test_media_mounts_are_writable(compose_text: str):
    """Generated subtitles must be written next to media files."""
    for line in compose_text.splitlines():
        if "/media/movies" in line or "/media/tv" in line:
            assert ":ro" not in line, f"media mount must not be read-only: {line}"


def test_state_volume_is_separate(compose_text: str):
    """Application state must be isolated from media mounts."""
    assert "/app/data" in compose_text


def test_localhost_only_port_binding(compose_text: str):
    """The compose port must bind to loopback only."""
    assert "127.0.0.1:8090:8090" in compose_text


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker not available")
def test_compose_config_is_valid():
    """Run docker compose config to validate the file."""
    repo = Path(__file__).resolve().parents[1]
    env_file = repo / ".env"
    created = False
    if not env_file.exists():
        env_file.write_text("OPENAI_API_KEY=\n")
        created = True
    try:
        result = subprocess.run(
            ["docker", "compose", "config"],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
    finally:
        if created:
            env_file.unlink()
