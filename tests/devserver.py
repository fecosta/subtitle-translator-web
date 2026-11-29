"""Test-only server: the real application on disposable fixtures with a fake OpenAI.

Used by the browser end-to-end tests and for manual UI review::

    uv run python -m tests.devserver /tmp/st-dev 8765

Nothing here is part of the shipped package. It never touches real media and
never calls OpenAI.
"""

from __future__ import annotations

import ipaddress
import sys
import threading
import time
from pathlib import Path

import subtranslate.coverage as cli_coverage
import subtranslate.translator as cli_translator
import uvicorn

from subtitle_web.auth import hash_password
from subtitle_web.config import AppConfig, LibraryRoot, StorageIdentity
from subtitle_web.web.app import create_app

from .helpers import (
    FakeOpenAI,
    NoBackoffTime,
    fake_prober,
    have_ffmpeg,
    make_real_video,
    write_mountinfo,
)
from .library_fixtures import build_movies, build_tv

PASSWORD = "correct horse battery"


def build_environment(base: Path, *, real_video: bool = True) -> AppConfig:
    media = base / "media"
    movies = media / "movies"
    tv = media / "tv"
    movies.mkdir(parents=True, exist_ok=True)
    tv.mkdir(parents=True, exist_ok=True)
    build_movies(movies)
    build_tv(tv)
    if real_video and have_ffmpeg():
        work = base / "work"
        work.mkdir(exist_ok=True)
        make_real_video(
            movies / "Real Embedded (2019)" / "Real Embedded.mkv",
            [
                {"texts": ["Forced sign."], "lang": "eng", "forced": True},
                {"texts": ["Hello, world.", "This is extracted.", "Goodbye."], "lang": "eng"},
                {"texts": ["Olá."], "lang": "por"},
            ],
            work,
        )
    mountinfo = base / "mountinfo"
    write_mountinfo(mountinfo, media)
    return AppConfig(
        data_dir=base / "data",
        roots=(
            LibraryRoot("movies", "movie", movies, "Movies"),
            LibraryRoot("tv", "tv", tv, "TV Shows"),
        ),
        storage=StorageIdentity(
            mount_point=media, fstype="cifs", source="//nas.test/data", required=True
        ),
        admin_username="admin",
        admin_password_hash=hash_password(PASSWORD),
        openai_api_key="sk-fake-for-local-tests-only",
        allowed_hosts=("localhost", "127.0.0.1"),
        trusted_networks=(ipaddress.ip_network("127.0.0.0/8"),),
        mountinfo_path=mountinfo,
        storage_probe_timeout=3.0,
    )


def _patch_prober() -> None:
    real = cli_coverage.probe_video_subtitles

    def prober(video: Path):
        try:
            head = video.read_bytes()[:1]
        except OSError:
            head = b""
        return fake_prober(video) if head == b"{" else real(video)

    cli_coverage.probe_video_subtitles = prober
    cli_translator.time = NoBackoffTime()


class ServerThread:
    def __init__(self, config: AppConfig, fake: FakeOpenAI, port: int) -> None:
        _patch_prober()
        app = create_app(config, openai_factory=lambda _k, _t: fake)
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", workers=1)
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.url = f"http://127.0.0.1:{port}"

    def start(self) -> ServerThread:
        self.thread.start()
        deadline = time.time() + 15
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("dev server did not start")
            time.sleep(0.05)
        return self

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(15)


def slow_fake(delay: float = 0.25) -> FakeOpenAI:
    return FakeOpenAI(hook=lambda _n, _kw: time.sleep(delay))


if __name__ == "__main__":
    base = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/st-dev")
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 8765
    config = build_environment(base)
    server = ServerThread(config, slow_fake(), port).start()
    print(f"Dev server on {server.url} (admin / {PASSWORD}); data in {base}", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        server.stop()
