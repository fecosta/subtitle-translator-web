"""Test-only server: the real application on disposable fixtures with fake providers.

Used by the browser end-to-end tests and for manual UI review::

    uv run python -m tests.devserver /tmp/st-dev 8765

Nothing here is part of the shipped package. It never touches real media, never
calls OpenAI and never contacts OpenSubtitles (a local fake answers behind the
application's real SafeHttp checks).
"""

from __future__ import annotations

import ipaddress
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import subtranslate.coverage as cli_coverage
import subtranslate.translator as cli_translator
import uvicorn

from subtitle_web.auth import hash_password
from subtitle_web.config import AppConfig, LibraryRoot, OpenSubtitlesConfig, StorageIdentity
from subtitle_web.engine import library as web_library
from subtitle_web.web.app import create_app

from .helpers import (
    FakeOpenAI,
    NoBackoffTime,
    fake_prober,
    fake_web_prober,
    have_ffmpeg,
    make_real_video,
    write_mountinfo,
    write_srt,
)
from .library_fixtures import build_movies, build_tv
from .provider_fakes import FAKE_KEY, FAKE_PASSWORD, FakeOpenSubtitles, result

PASSWORD = "correct horse battery"


def build_environment(
    base: Path, *, real_video: bool = True, sync_fixtures: bool = False
) -> AppConfig:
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
        # Synthetic copy of the production regression: English extracted next to a
        # video that already embeds Brazilian Portuguese (tagged "por").
        season = tv / "Sample Show" / "Season 01"
        stem = "Sample.Show.S01E02.720p.WEB.x264-GROUP"
        make_real_video(
            season / f"{stem}.mkv",
            [
                {"texts": ["Group intro."], "lang": "eng", "title": "ReleaseGroup - tagline"},
                {"texts": ["[door creaks] Hello, class."], "lang": "eng", "title": "SDH"},
                {
                    "texts": ["Olá, turma.", "Bom dia."],
                    "lang": "por",
                    "title": "Português (Brasil)",
                },
                {"texts": ["Comentário."], "lang": "por", "title": "Português", "comment": True},
            ],
            work,
        )
        write_srt(season / f"{stem}.en.srt", ["Hello, class.", "Good morning."])
        if sync_fixtures:
            build_sync_movies(movies)
            build_sync_season(tv)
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


def build_sync_movies(movies: Path) -> None:
    """Auto Sync fixtures: real speech audio (synthetic dialogue) with mistimed subtitles."""
    from .sync_fixtures import make_video, srt_bytes, unrelated_entries

    ntsc = 24000 / 1001
    demo = movies / "Sync Demo (2022)"
    make_video(demo / "Sync Demo.mkv")
    # PAL-timed subtitle, 3.2 s late: needs offset and frame-rate correction.
    (demo / "Sync Demo.pt-BR.srt").write_bytes(
        srt_bytes(scale=25 / ntsc, offset=-3.2, crlf=True, styled=True)
    )
    (demo / "Sync Demo.en.srt").write_bytes(srt_bytes())
    late = movies / "Sync Late (2021)"
    make_video(late / "Sync Late.mkv")
    (late / "Sync Late.pt-BR.srt").write_bytes(srt_bytes(offset=-1.8))
    wrong = movies / "Sync Wrong (2020)"
    make_video(wrong / "Sync Wrong.mkv")
    (wrong / "Sync Wrong.pt-BR.srt").write_bytes(srt_bytes(unrelated_entries()))
    fine = movies / "Sync Fine (2023)"
    make_video(fine / "Sync Fine.mkv")
    (fine / "Sync Fine.pt-BR.srt").write_bytes(srt_bytes())
    silent = movies / "Sync Silent (2019)"
    make_video(silent / "Sync Silent.mkv", silent=True)
    (silent / "Sync Silent.pt-BR.srt").write_bytes(srt_bytes(offset=-1.0))
    for name, year in (("Sync Edit", 2017), ("Sync Old", 2016)):
        folder = movies / f"{name} ({year})"
        make_video(folder / f"{name}.mkv")
        (folder / f"{name}.pt-BR.srt").write_bytes(srt_bytes(offset=2.2))
    mute = movies / "Sync Mute (2018)"
    make_video(mute / "Sync Mute.mkv", no_audio=True)
    (mute / "Sync Mute.pt-BR.srt").write_bytes(srt_bytes(offset=-1.0))


def build_sync_season(tv: Path) -> None:
    """A season of three episodes with speech audio: late, PAL-timed and unrelated subtitles."""
    from .sync_fixtures import make_video, srt_bytes, unrelated_entries

    season = tv / "Sync Show" / "Season 01"
    subs = {
        1: srt_bytes(offset=-2.4),
        2: srt_bytes(scale=25 / (24000 / 1001), offset=1.5),
        3: srt_bytes(unrelated_entries(7)),
    }
    for number, data in subs.items():
        stem = f"Sync.Show.S01E{number:02d}.1080p.WEB"
        make_video(season / f"{stem}.mkv")
        (season / f"{stem}.pt-BR.srt").write_bytes(data)


def _patch_prober() -> None:
    real = cli_coverage.probe_video_subtitles
    real_web = web_library.probe_subtitle_streams

    def is_fake(video: Path) -> bool:
        try:
            return video.read_bytes()[:1] == b"{"
        except OSError:
            return False

    def prober(video: Path):
        return fake_prober(video) if is_fake(video) else real(video)

    def web_prober(video: Path):
        return fake_web_prober(video) if is_fake(video) else real_web(video)

    cli_coverage.probe_video_subtitles = prober
    web_library.probe_subtitle_streams = web_prober
    cli_translator.time = NoBackoffTime()


def with_fake_provider(config: AppConfig) -> AppConfig:
    """Enable OpenSubtitles with the fake credentials (served by FakeOpenSubtitles)."""
    return replace(
        config,
        opensubtitles=OpenSubtitlesConfig(
            api_key=FAKE_KEY, username="tester", password=FAKE_PASSWORD, min_request_interval=0.0
        ),
    )


def parks_results() -> list[dict]:
    """Fake PT-BR results for the Parks and Recreation season 5 fixture episodes."""
    return [
        result(
            7000 + number * 10,
            season=5,
            episode=number,
            title="Parks and Recreation",
            year=2012,
            release=f"Parks.and.Recreation.S05E{number:02d}.720p",
        )
        for number in range(1, 5)
    ]


class ServerThread:
    def __init__(
        self,
        config: AppConfig,
        fake: FakeOpenAI,
        port: int,
        provider: FakeOpenSubtitles | None = None,
    ) -> None:
        _patch_prober()
        app = create_app(
            config,
            openai_factory=lambda _k, _t: fake,
            provider_http=provider.http() if provider else None,
        )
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
    provider = FakeOpenSubtitles(results=parks_results())
    config = with_fake_provider(build_environment(base, sync_fixtures=True))
    server = ServerThread(config, slow_fake(), port, provider).start()
    print(f"Dev server on {server.url} (admin / {PASSWORD}); data in {base}", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        server.stop()
