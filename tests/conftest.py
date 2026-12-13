from __future__ import annotations

import ipaddress
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from subtitle_web.auth import hash_password
from subtitle_web.config import AppConfig, LibraryRoot, StorageIdentity
from subtitle_web.web.app import create_app

from .helpers import FakeOpenAI, NoBackoffTime, fake_prober, fake_web_prober, write_mountinfo

PASSWORD = "correct horse battery"
_HASH = hash_password(PASSWORD)
TEST_KEY = "sk-test-0123456789abcdefSECRET"


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI retry backoff uses time.sleep(2**attempt); make tests fast."""
    import subtranslate.translator as cli_translator

    monkeypatch.setattr(cli_translator, "time", NoBackoffTime())


@pytest.fixture
def fake_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    import subtranslate.coverage as cli_coverage

    from subtitle_web.engine import library

    # The CLI prober serves the CLI parity references; the web prober is what
    # the application calls (same parser, plus dispositions).
    monkeypatch.setattr(cli_coverage, "probe_video_subtitles", fake_prober)
    monkeypatch.setattr(library, "probe_subtitle_streams", fake_web_prober)


@pytest.fixture
def real_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo ``fake_probe``: real ffprobe for both the CLI reference and the app."""
    import subtranslate.coverage as cli_coverage

    from subtitle_web.engine import library

    from .helpers import REAL_CLI_PROBE, REAL_WEB_PROBE

    monkeypatch.setattr(cli_coverage, "probe_video_subtitles", REAL_CLI_PROBE)
    monkeypatch.setattr(library, "probe_subtitle_streams", REAL_WEB_PROBE)


@pytest.fixture
def media(tmp_path: Path) -> Path:
    root = tmp_path / "media"
    (root / "movies").mkdir(parents=True)
    (root / "tv").mkdir()
    return root


@pytest.fixture
def config(tmp_path: Path, media: Path) -> AppConfig:
    mountinfo = tmp_path / "mountinfo"
    write_mountinfo(mountinfo, media)
    return AppConfig(
        data_dir=tmp_path / "data",
        roots=(
            LibraryRoot("movies", "movie", media / "movies", "Movies"),
            LibraryRoot("tv", "tv", media / "tv", "TV Shows"),
        ),
        storage=StorageIdentity(
            mount_point=media, fstype="cifs", source="//nas.test/data", required=True
        ),
        admin_username="admin",
        admin_password_hash=_HASH,
        openai_api_key=TEST_KEY,
        allowed_hosts=("localhost", "testserver", "127.0.0.1"),
        trusted_networks=(ipaddress.ip_network("127.0.0.0/8"),),
        mountinfo_path=mountinfo,
        storage_probe_timeout=3.0,
    )


@pytest.fixture
def fake_openai() -> FakeOpenAI:
    return FakeOpenAI()


class Api:
    """Authenticated TestClient wrapper that adds CSRF and Origin headers."""

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.csrf: str | None = None

    @property
    def services(self) -> Any:
        return self.client.app.state.services

    def login(self, password: str = PASSWORD) -> Any:
        response = self.client.post(
            "/api/login",
            json={"username": "admin", "password": password},
            headers={"Origin": "http://localhost"},
        )
        if response.status_code == 200:
            self.csrf = response.json()["csrf_token"]
        return response

    def _headers(self, extra: dict[str, str] | None) -> dict[str, str]:
        headers = {"Origin": "http://localhost"}
        if self.csrf:
            headers["X-CSRF-Token"] = self.csrf
        headers.update(extra or {})
        return headers

    def get(self, url: str, **kwargs: Any) -> Any:
        return self.client.get(url, **kwargs)

    def post(
        self, url: str, json: Any = None, headers: dict[str, str] | None = None, **kwargs: Any
    ) -> Any:
        return self.client.post(url, json=json, headers=self._headers(headers), **kwargs)

    def put(self, url: str, json: Any = None, headers: dict[str, str] | None = None) -> Any:
        return self.client.put(url, json=json, headers=self._headers(headers))

    def run_jobs(self, limit: int = 50) -> int:
        count = 0
        while count < limit and self.services.worker.run_once():
            count += 1
        return count

    def scan(self, kind: str = "library", libraries: list[str] | None = None) -> dict:
        response = self.post("/api/scans", json={"kind": kind, "libraries": libraries})
        assert response.status_code in (200, 202), response.text
        self.run_jobs()
        return self.get(f"/api/jobs/{response.json()['job_id']}").json()

    def confirm(
        self, plan: dict, key: str | None = None, language_acknowledged: bool | None = None
    ) -> Any:
        # Tiny fixture subtitles are language-inconclusive; by default the helper acknowledges
        # that warning like a user would. Tests of the guard pass language_acknowledged=False.
        if language_acknowledged is None:
            language_acknowledged = bool(plan.get("language_review"))
        import uuid

        return self.post(
            "/api/jobs",
            json={
                "plan_id": plan["id"],
                "plan_hash": plan["plan_hash"],
                "confirm": True,
                "language_acknowledged": language_acknowledged,
                "idempotency_key": key or uuid.uuid4().hex,
            },
        )


def make_client(
    config: AppConfig, fake: FakeOpenAI | None = None, provider_http: Any = None
) -> TestClient:
    app = create_app(
        config,
        openai_factory=(lambda _key, _timeout: fake) if fake is not None else None,
        start_worker=False,
        provider_http=provider_http,
    )
    return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))


@pytest.fixture
def api(config: AppConfig, fake_openai: FakeOpenAI, fake_probe: None):
    with make_client(config, fake_openai) as client:
        wrapper = Api(client)
        assert wrapper.login().status_code == 200
        yield wrapper


@pytest.fixture
def anon(config: AppConfig, fake_openai: FakeOpenAI, fake_probe: None):
    with make_client(config, fake_openai) as client:
        yield Api(client)


def with_config(config: AppConfig, **changes: Any) -> AppConfig:
    return replace(config, **changes)


@pytest.fixture
def opensubs() -> Any:
    from .provider_fakes import FakeOpenSubtitles

    return FakeOpenSubtitles()


@pytest.fixture
def provider_config(config: AppConfig) -> AppConfig:
    from subtitle_web.config import OpenSubtitlesConfig
    from subtitle_web.sanitize import register_secret

    from .provider_fakes import FAKE_KEY, FAKE_PASSWORD

    register_secret(FAKE_KEY)
    register_secret(FAKE_PASSWORD)
    return replace(
        config,
        opensubtitles=OpenSubtitlesConfig(
            api_key=FAKE_KEY,
            username="tester",
            password=FAKE_PASSWORD,
            min_request_interval=0.0,
        ),
    )


@pytest.fixture
def papi(provider_config: AppConfig, fake_openai: FakeOpenAI, fake_probe: None, opensubs: Any):
    """Authenticated client with OpenSubtitles configured against the fake API."""
    with make_client(provider_config, fake_openai, opensubs.http()) as client:
        wrapper = Api(client)
        assert wrapper.login().status_code == 200
        yield wrapper
