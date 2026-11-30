"""OpenSubtitles integration: HTTP safety, API client, ranking, downloads, quota."""

from __future__ import annotations

import json
import struct
import time
from pathlib import Path
from typing import Any

import pytest

from subtitle_web.config import OpenSubtitlesConfig
from subtitle_web.provider import matching
from subtitle_web.provider.http import BlockedDestination, SafeHttp, is_public_address
from subtitle_web.provider.moviehash import MoviehashUnavailable, moviehash
from subtitle_web.provider.opensubtitles import (
    OpenSubtitlesClient,
    ProviderError,
    ProviderStatus,
    internal_language,
    provider_language,
)
from subtitle_web.provider.service import DownloadInvalid, validate_download

from .helpers import fake_video, stream, write_srt
from .provider_fakes import (
    API,
    DL_HOST,
    FAKE_KEY,
    FAKE_PASSWORD,
    FAKE_TOKEN,
    VIP,
    FakeOpenSubtitles,
    result,
)

PAD = 140 * 1024  # fake videos padded past the 128 KiB moviehash minimum


def padded_video(path: Path, streams: list[dict[str, Any]] | None = None) -> Path:
    fake_video(path, streams)
    with path.open("a", encoding="utf-8") as handle:  # trailing whitespace keeps it valid JSON
        handle.write(" " * PAD)
    return path


def reference_hash(path: Path) -> str:
    """Independent implementation of the published OpenSubtitles hash."""
    data = path.read_bytes()
    total = len(data)
    for block in (data[:65536], data[-65536:]):
        for offset in range(0, 65536, 8):
            total = (total + int.from_bytes(block[offset : offset + 8], "little")) % 2**64
    return f"{total:016x}"


# ---------------------------------------------------------------------------
# moviehash
# ---------------------------------------------------------------------------


def test_moviehash_matches_reference_algorithm(tmp_path: Path) -> None:
    path = tmp_path / "video.bin"
    path.write_bytes(bytes(range(256)) * 1000 + b"tail")
    assert moviehash(path) == reference_hash(path)
    # Overflow wraps at 64 bits.
    big = tmp_path / "ff.bin"
    big.write_bytes(b"\xff" * (200 * 1024))
    assert moviehash(big) == reference_hash(big)
    assert len(moviehash(big)) == 16


def test_moviehash_known_value(tmp_path: Path) -> None:
    # 131072 zero bytes: the hash is the file size.
    path = tmp_path / "zeros.bin"
    path.write_bytes(b"\x00" * 131072)
    assert moviehash(path) == f"{131072:016x}"
    # One little-endian word set in the head block.
    path.write_bytes(struct.pack("<Q", 5) + b"\x00" * (131072 - 8))
    assert moviehash(path) == f"{131072 + 5:016x}"


def test_moviehash_rejects_small_files_and_symlinks(tmp_path: Path) -> None:
    small = tmp_path / "small.mkv"
    small.write_bytes(b"x" * 1000)
    with pytest.raises(MoviehashUnavailable):
        moviehash(small)
    link = tmp_path / "link.mkv"
    big = tmp_path / "big.mkv"
    big.write_bytes(b"x" * 200_000)
    link.symlink_to(big)
    with pytest.raises(OSError):
        moviehash(link)


# ---------------------------------------------------------------------------
# Safe HTTP
# ---------------------------------------------------------------------------


def _http(fake: FakeOpenSubtitles) -> SafeHttp:
    return fake.http()


def _get(http: SafeHttp, url: str, **kwargs: Any):
    return http.request(
        "GET",
        url,
        headers={"User-Agent": "t", "Api-Key": FAKE_KEY},
        allowed=lambda h: True,
        **kwargs,
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://api.opensubtitles.com/api/v1/subtitles",
        "https://user:pw@api.opensubtitles.com/api/v1/subtitles",
        "https://api.opensubtitles.com:8443/api/v1/subtitles",
        "https://127.0.0.1/api/v1/subtitles",
        "https://[::1]/x",
        "ftp://api.opensubtitles.com/x",
    ],
)
def test_safe_http_rejects_unsafe_urls(url: str) -> None:
    fake = FakeOpenSubtitles()
    with pytest.raises(BlockedDestination):
        _get(_http(fake), url)
    assert fake.calls == []


@pytest.mark.parametrize(
    "addresses",
    [
        ["10.0.0.5"],
        ["127.0.0.1"],
        ["192.168.1.88"],
        ["100.64.0.1"],
        ["169.254.169.254"],
        ["::ffff:10.0.0.1"],
        ["fd00::1"],
        ["93.184.216.34", "10.0.0.5"],
    ],
)
def test_safe_http_rejects_private_resolution(addresses: list[str]) -> None:
    fake = FakeOpenSubtitles(resolve={API: addresses})
    with pytest.raises(BlockedDestination):
        _get(_http(fake), f"https://{API}/api/v1/infos/languages")
    assert fake.calls == []


def test_public_address_check() -> None:
    assert is_public_address("93.184.216.34")
    assert not is_public_address("100.100.1.1")  # CGNAT / tailnet range
    assert not is_public_address("not-an-ip")


def test_safe_http_host_allowlist_and_pinned_address() -> None:
    fake = FakeOpenSubtitles()
    http = _http(fake)
    with pytest.raises(BlockedDestination):
        http.request("GET", "https://evil.example/x", headers={}, allowed=lambda h: h == API)
    http.request(
        "GET",
        f"https://{API}/api/v1/infos/languages",
        headers={"Api-Key": FAKE_KEY},
        allowed=lambda h: h == API,
    )
    assert fake.calls[0]["address"] == "93.184.216.34"


def test_redirects_revalidated_and_credentials_dropped() -> None:
    fake = FakeOpenSubtitles(fetch_redirect="https://cdn.opensubtitles.org/file.srt")
    http = _http(fake)
    response = http.request(
        "GET",
        f"https://{DL_HOST}/download/abc",
        headers={"User-Agent": "ua", "Authorization": "Bearer SECRET", "Api-Key": FAKE_KEY},
        allowed=lambda h: h.endswith("opensubtitles.com") or h.endswith("opensubtitles.org"),
        max_redirects=2,
    )
    assert response.status == 200 and response.redirects == 1
    second = fake.calls[1]
    assert second["host"] == "cdn.opensubtitles.org"
    assert "Authorization" not in second["headers"] and "Api-Key" not in second["headers"]
    # A redirect to a non-allowlisted or private destination is refused.
    fake = FakeOpenSubtitles(fetch_redirect="https://internal.lan/x")
    with pytest.raises(BlockedDestination):
        fake.http().request(
            "GET",
            f"https://{DL_HOST}/download/abc",
            headers={},
            allowed=lambda h: h.endswith("opensubtitles.com"),
            max_redirects=2,
        )
    fake = FakeOpenSubtitles(
        fetch_redirect="https://cdn.opensubtitles.com/x",
        resolve={"cdn.opensubtitles.com": ["10.1.1.1"]},
    )
    with pytest.raises(BlockedDestination):
        fake.http().request(
            "GET",
            f"https://{DL_HOST}/download/abc",
            headers={},
            allowed=lambda h: h.endswith("opensubtitles.com"),
            max_redirects=2,
        )


# ---------------------------------------------------------------------------
# API client
# ---------------------------------------------------------------------------


class _Db:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    def get_setting(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)

    def set_settings(self, values: dict[str, Any]) -> None:
        self.values.update(values)


def _client(fake: FakeOpenSubtitles, **overrides: Any) -> OpenSubtitlesClient:
    cfg = OpenSubtitlesConfig(
        api_key=FAKE_KEY,
        username="tester",
        password=FAKE_PASSWORD,
        min_request_interval=0.0,
        **overrides,
    )
    return OpenSubtitlesClient(cfg, fake.http(), version="1.1.0", status=ProviderStatus(_Db()))


def test_client_headers_login_and_base_url() -> None:
    fake = FakeOpenSubtitles(base_url=VIP, results=[result(1)])
    client = _client(fake)
    client.search({"languages": "pt-br", "query": "matrix", "type": "movie", "year": 1999})
    login, search = fake.calls
    assert login["path"] == "/api/v1/login" and login["host"] == API
    assert login["body"] == {"username": "tester", "password": FAKE_PASSWORD}
    assert search["host"] == VIP
    assert search["headers"]["Api-Key"] == FAKE_KEY
    assert search["headers"]["User-Agent"] == "SubtitleTranslatorWeb v1.1.0"
    assert search["headers"]["Authorization"] == f"Bearer {FAKE_TOKEN}"
    # Parameters sorted alphabetically (the provider redirects otherwise).
    assert search["raw_query"] == "languages=pt-br&query=matrix&type=movie&year=1999"


def test_client_without_account_sends_no_authorization() -> None:
    fake = FakeOpenSubtitles(results=[])
    cfg = OpenSubtitlesConfig(api_key=FAKE_KEY, min_request_interval=0.0)
    client = OpenSubtitlesClient(cfg, fake.http(), version="1.1.0", status=ProviderStatus(_Db()))
    client.search({"languages": "en", "query": "x"})
    assert [c["path"] for c in fake.calls] == ["/api/v1/subtitles"]
    assert "Authorization" not in fake.calls[0]["headers"]


def test_invalid_credentials_are_not_retried() -> None:
    fake = FakeOpenSubtitles(login_status=401)
    client = _client(fake)
    for _ in range(3):
        with pytest.raises(ProviderError) as info:
            client.search({"languages": "pt-br", "query": "x"})
        assert info.value.kind == "auth_failed"
        assert FAKE_PASSWORD not in str(info.value)
    assert fake.count("/api/v1/login") == 1
    assert fake.count("/api/v1/subtitles") == 0


def test_invalid_api_key_is_reported_without_leaking() -> None:
    fake = FakeOpenSubtitles()
    cfg = OpenSubtitlesConfig(api_key="wrong-key-SECRET", min_request_interval=0.0)
    client = OpenSubtitlesClient(cfg, fake.http(), version="1.1.0", status=ProviderStatus(_Db()))
    with pytest.raises(ProviderError) as info:
        client.search({"languages": "en", "query": "x"})
    assert info.value.kind == "auth_failed"
    assert "SECRET" not in str(info.value)


def test_search_honours_retry_after_bounded() -> None:
    fake = FakeOpenSubtitles(search_status=[429, 200], retry_after="1", results=[result(7)])
    client = _client(fake)
    data = client.search({"languages": "pt-br", "query": "x"})
    assert len(data["data"]) == 1
    assert fake.count("/api/v1/subtitles") == 2
    # A Retry-After beyond the bound is not waited for.
    fake = FakeOpenSubtitles(search_status=[429, 200], retry_after="3600")
    with pytest.raises(ProviderError) as info:
        _client(fake).search({"languages": "pt-br", "query": "x"})
    assert info.value.kind == "rate_limited"
    assert fake.count("/api/v1/subtitles") == 1


def test_download_authorization_is_never_retried() -> None:
    fake = FakeOpenSubtitles(download_status=503)
    client = _client(fake)
    with pytest.raises(ProviderError) as info:
        client.request_download(123)
    assert info.value.kind == "unavailable" and info.value.sent
    assert fake.count("/api/v1/download") == 1
    fake = FakeOpenSubtitles(download_error="timeout")
    with pytest.raises(ProviderError) as info:
        _client(fake).request_download(123)
    assert info.value.sent
    assert fake.count("/api/v1/download") == 1


def test_download_grant_and_fetch_never_send_credentials() -> None:
    fake = FakeOpenSubtitles()
    client = _client(fake)
    grant = client.request_download(55)
    assert fake.calls[-1]["body"] == {"file_id": 55, "sub_format": "srt"}
    assert grant.remaining == 19
    assert "SECRETLINK" not in repr(grant)
    data = client.fetch(grant.link, max_bytes=100_000)
    fetch = fake.calls[-1]
    assert fetch["host"] == DL_HOST
    assert set(fetch["headers"]) == {"User-Agent", "Accept"}
    assert data.startswith(b"1\r\n")


def test_fetch_rejects_unapproved_download_host() -> None:
    client = _client(FakeOpenSubtitles())
    with pytest.raises(ProviderError) as info:
        client.fetch("https://evil.example/file.srt", max_bytes=1000)
    assert info.value.kind == "blocked" and not info.value.sent


def test_language_mapping_keeps_portuguese_variants_apart() -> None:
    assert provider_language("pt-BR") == "pt-br"
    assert provider_language("en") == "en"
    with pytest.raises(ProviderError):
        provider_language("pt")
    assert internal_language("pt-BR") == "pt-BR"
    assert internal_language("pt-PT") == "pt-PT"
    assert internal_language("pt") is None


# ---------------------------------------------------------------------------
# Identification and ranking
# ---------------------------------------------------------------------------


def _movie(**extra: Any) -> dict[str, Any]:
    item = {
        "kind": "movie",
        "rel_dir": "The Matrix (1999) {imdb-tt0133093}",
        "display_name": "The.Matrix.1999.1080p.BluRay.x264-GRP",
        "video_files": ["The.Matrix.1999.1080p.BluRay.x264-GRP.mkv"],
        "title": "The Matrix (1999) {imdb-tt0133093}",
        "season": None,
        "episode": None,
    }
    item.update(extra)
    return item


def _episode(**extra: Any) -> dict[str, Any]:
    item = {
        "kind": "episode",
        "rel_dir": "Sample Show (2015)/Season 01",
        "display_name": "Sample.Show.S01E02.720p.WEB-GRP",
        "video_files": ["Sample.Show.S01E02.720p.WEB-GRP.mkv"],
        "show_name": "Sample Show (2015)",
        "season": 1,
        "episode": 2,
    }
    item.update(extra)
    return item


def test_identify_and_privacy_of_query() -> None:
    ident = matching.identify(_movie())
    assert (ident.title, ident.year, ident.imdb_id) == ("The Matrix", 1999, "tt0133093")
    params = matching.build_params(ident, "pt-BR")
    assert params == {"languages": "pt-br", "type": "movie", "imdb_id": "133093"}
    ep = matching.identify(_episode())
    params = matching.build_params(ep, "pt-BR")
    assert params == {
        "languages": "pt-br",
        "type": "episode",
        "query": "sample show",
        "season_number": 1,
        "episode_number": 2,
    }
    # Release names, folders and paths are compared locally and never sent.
    flat = json.dumps(params)
    assert "GRP" not in flat and "/" not in flat and "Season" not in flat


@pytest.mark.parametrize(
    ("file_name", "title", "year"),
    [
        ("The.Matrix.1999.1080p.BluRay.x264-GRP.mkv", "The Matrix", 1999),
        ("The Matrix 1999 1080p BluRay x264-GRP.mkv", "The Matrix", 1999),
        ("Heat.1080p.WEB-DL.DDP5.1.H264-XYZ.mkv", "Heat", None),
        ("1917.2019.2160p.UHD.mkv", "1917", 2019),
        ("Some_Film_(2004)_DVDRip.avi", "Some Film", 2004),
    ],
)
def test_movie_without_folder_sends_only_the_title_part(
    file_name: str, title: str, year: int | None
) -> None:
    stem = file_name.rsplit(".", 1)[0]
    item = {
        "kind": "movie",
        "title": stem,
        "display_name": stem,
        "rel_dir": "",
        "rel_path": file_name,
        "video_files": [file_name],
    }
    ident = matching.identify(item)
    assert (ident.title, ident.year) == (title, year)
    query = matching.build_params(ident, "pt-BR", use_moviehash=False).get("query", "")
    for leaked in ("1080p", "bluray", "x264", "grp", "web", "h264", "2160p", "dvdrip"):
        assert leaked not in query.split()


def test_episode_results_for_other_episodes_are_never_eligible() -> None:
    ident = matching.identify(_episode())
    ranked = matching.rank(
        [
            result(1, season=1, episode=3, title="Sample Show", hash_match=True),
            result(2, season=2, episode=2, title="Sample Show"),
            result(3, season=1, episode=2, title="Sample Show", release="Other.Release"),
        ],
        ident,
        "pt-BR",
    )
    tiers = {c["file_id"]: c["tier"] for c in ranked["candidates"]}
    assert tiers[1] == "excluded" and tiers[2] == "excluded"
    assert tiers[3] == "identity_only"
    assert ranked["outcome"] == "ambiguous" and ranked["recommended_file_id"] is None


def test_hash_match_is_recommended_as_exact_file_not_quality() -> None:
    ident = matching.identify(_movie())
    ident.moviehash = "0123456789abcdef"
    ranked = matching.rank(
        [
            result(10, title="The Matrix", year=1999, downloads=9999),
            result(20, title="The Matrix", year=1999, hash_match=True, downloads=1),
        ],
        ident,
        "pt-BR",
    )
    assert ranked["recommended_file_id"] == 20
    top = ranked["candidates"][0]
    assert top["tier"] == "exact_file"
    assert "does not guarantee" in ranked["note"]
    other = ranked["candidates"][1]
    assert "Synchronization with the local file is not verified" in other["warnings"]


def test_language_variant_forced_and_machine_translated_handling() -> None:
    ident = matching.identify(_movie())
    ranked = matching.rank(
        [
            result(1, language="pt-PT", title="The Matrix", year=1999, hash_match=True),
            result(2, title="The Matrix", year=1999, hash_match=True, forced=True),
            result(3, title="The Matrix", year=1999, hash_match=True, ai=True),
            result(4, title="The Matrix", year=2003),
            result(5, title="The Matrix", year=1999, files=2, hash_match=True),
        ],
        ident,
        "pt-BR",
    )
    by_id = {c["file_id"]: c for c in ranked["candidates"]}
    assert by_id[1]["tier"] == "excluded" and "pt-PT" in by_id[1]["excluded_reason"]
    assert by_id[4]["tier"] == "excluded" and "year" in by_id[4]["excluded_reason"]
    assert by_id[5]["tier"] == "excluded"
    # Forced and AI-translated results are shown but never auto-selected.
    assert by_id[2]["tier"] == "exact_file" and not by_id[2]["standard"]
    assert by_id[3]["tier"] == "exact_file" and not by_id[3]["standard"]
    assert ranked["recommended_file_id"] is None
    assert matching.output_suffix("pt-BR", by_id[2]) == ".pt-BR.forced.srt"


def test_release_name_matches_need_to_be_unambiguous() -> None:
    ident = matching.identify(_movie())
    same = "The.Matrix.1999.1080p.BluRay.x264-GRP"
    ranked = matching.rank([result(1, title="The Matrix", year=1999, release=same)], ident, "pt-BR")
    assert ranked["recommended_file_id"] == 1
    assert ranked["candidates"][0]["tier"] == "release_exact"
    assert "not verified" in ranked["note"]
    similar = matching.rank(
        [
            result(
                1, title="The Matrix", year=1999, release="The.Matrix.1999.1080p.BluRay.x264-OTHER"
            )
        ],
        ident,
        "pt-BR",
    )
    assert similar["candidates"][0]["tier"] == "release_similar"
    assert similar["recommended_file_id"] is None


# ---------------------------------------------------------------------------
# Download validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"<!DOCTYPE html><html><body>Error</body></html>", "web page"),
        (b'{"message": "quota"}', "error response"),
        (b"PK\x03\x04zipdata", "archive"),
        (b"1\n00:00:01,000 --> 00:00:02,000\nhi\x00\n", "binary"),
        (b"just some text", "SRT timings"),
        (b"", "empty"),
    ],
)
def test_untrusted_download_rejected(tmp_path: Path, body: bytes, message: str) -> None:
    with pytest.raises(DownloadInvalid) as info:
        validate_download(body, max_bytes=10_000, tmp_dir=tmp_path)
    assert message in str(info.value)


def test_download_size_limit_and_encoding_normalization(tmp_path: Path) -> None:
    with pytest.raises(DownloadInvalid):
        validate_download(b"x" * 2000, max_bytes=1000, tmp_dir=tmp_path)
    cp1252 = "1\r\n00:00:01,000 --> 00:00:02,000\r\nAção\r\n".encode("cp1252")
    data, entries = validate_download(cp1252, max_bytes=10_000, tmp_dir=tmp_path)
    assert entries == 1 and data.decode("utf-8").splitlines()[2] == "Ação"
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# Application flows (fake provider)
# ---------------------------------------------------------------------------


def _movie_library(media: Path) -> Path:
    folder = media / "movies" / "The Matrix (1999)"
    return padded_video(folder / "The.Matrix.1999.1080p.BluRay.x264-GRP.mkv")


def _scan(api: Any) -> None:
    job = api.scan("coverage")
    assert job["status"] == "completed", job


def _item(api: Any, library: str = "movies", **filters: Any) -> dict[str, Any]:
    params = {"library": library, **filters}
    items = api.get("/api/library/items", params=params).json()["items"]
    assert items
    return items[0]


def _no_secrets(text: str) -> None:
    for secret in (FAKE_KEY, FAKE_PASSWORD, FAKE_TOKEN, "SECRETLINK"):
        assert secret not in text


def test_settings_and_status_never_expose_credentials(
    papi: Any, opensubs: FakeOpenSubtitles
) -> None:
    settings = papi.get("/api/settings")
    provider = settings.json()["provider"]
    assert provider["api_key_configured"] and provider["account_configured"]
    assert provider["allowance"]["known"] is False  # never invented
    tested = papi.post("/api/provider/test")
    assert tested.status_code == 200, tested.text
    assert tested.json()["allowance"]["remaining"] == 20
    for response in (settings, tested, papi.get("/api/status"), papi.get("/api/provider/status")):
        _no_secrets(response.text)


def test_individual_search_and_download(
    papi: Any, opensubs: FakeOpenSubtitles, media: Path
) -> None:
    video = _movie_library(media)
    _scan(papi)
    item = _item(papi)
    assert item["recommendation"]["code"] == "search_provider"
    opensubs.results = [
        result(301, title="The Matrix", year=1999, release="The.Matrix.1999.720p-XYZ"),
        result(302, title="The Matrix", year=1999, hash_match=True, release="Matrix.BR"),
    ]
    response = papi.post("/api/provider/search", json={"item_id": item["id"]})
    assert response.status_code == 200, response.text
    found = response.json()
    assert found["recommended_file_id"] == 302 and found["outcome"] == "match"
    sent = next(c for c in opensubs.calls if c["path"] == "/api/v1/subtitles")["query"]
    assert sent["moviehash"] == reference_hash(video)
    assert set(sent) <= {"languages", "type", "query", "year", "moviehash", "imdb_id", "tmdb_id"}
    assert not any("/" in str(v) or "GRP" in str(v) for v in sent.values())
    assert opensubs.count("/api/v1/download") == 0  # searching never downloads

    listed = _item(papi)
    assert listed["recommendation"]["code"] == "download"

    plan = papi.post(
        "/api/plans/provider-download",
        json={"library": "movies", "item_ids": [item["id"]], "choices": {str(item["id"]): 302}},
    ).json()
    assert plan["executable"], plan
    assert plan["totals"]["download"] == 1 and plan["allowance"]["remaining"] == 20
    entry = plan["entries"][0]
    assert entry["output_name"] == "The.Matrix.1999.1080p.BluRay.x264-GRP.pt-BR.srt"
    assert "output_path" not in entry and "video_path" not in entry
    _no_secrets(json.dumps(plan))

    job = papi.confirm(plan).json()["job"]
    assert job["category"] == "provider_quota" and job["quota"] and not job["paid"]
    papi.run_jobs()
    done = papi.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "completed", done
    out = video.parent / "The.Matrix.1999.1080p.BluRay.x264-GRP.pt-BR.srt"
    assert out.read_bytes().decode("utf-8").startswith("1\r\n00:00:01,000")
    assert not (media / "etc").exists()  # the remote file name is never used
    assert opensubs.count("/api/v1/download") == 1
    _no_secrets(json.dumps(done))
    assert done["quota"] == {"authorized": 1, "uncertain": 0, "remaining": 19}
    assert done["items"][0]["provider"]["download_status"] == "completed"
    by_category = papi.get("/api/jobs", params={"category": "provider_quota"}).json()
    assert [j["id"] for j in by_category["jobs"]] == [job["id"]]
    assert papi.get("/api/jobs", params={"category": "nonsense"}).json()["total"] == 0
    after = _item(papi)
    assert after["ptbr_external"] and after["recommendation"]["code"] == "none"
    with papi.services.db.connect() as conn:
        row = conn.execute("SELECT * FROM provider_downloads").fetchone()
    assert row["status"] == "completed" and row["link"] is None


def test_existing_destination_is_never_overwritten(
    papi: Any, opensubs: FakeOpenSubtitles, media: Path
) -> None:
    video = _movie_library(media)
    _scan(papi)
    item = _item(papi)
    opensubs.results = [result(400, title="The Matrix", year=1999, hash_match=True)]
    papi.post("/api/provider/search", json={"item_id": item["id"]})
    plan = papi.post(
        "/api/plans/provider-download", json={"library": "movies", "item_ids": [item["id"]]}
    ).json()
    job = papi.confirm(plan).json()["job"]
    dest = video.parent / f"{video.stem}.pt-BR.srt"
    dest.write_text("existing", encoding="utf-8")
    papi.run_jobs()
    done = papi.get(f"/api/jobs/{job['id']}").json()
    assert done["items"][0]["status"] == "skipped"
    assert dest.read_text(encoding="utf-8") == "existing"
    assert opensubs.count("/api/v1/download") == 0  # no allowance used
    # A new plan reports the conflict; the browser-download mode still works.
    papi.scan("library")
    item = _item(papi)
    plan = papi.post(
        "/api/plans/provider-download",
        json={"library": "movies", "item_ids": [item["id"]], "alternative": True},
    ).json()
    assert not plan["executable"] and "never overwritten" in plan["entries"][0]["reason"]
    plan = papi.post(
        "/api/plans/provider-download",
        json={"library": "movies", "item_ids": [item["id"]], "alternative": True, "mode": "app"},
    ).json()
    assert plan["executable"], plan
    job = papi.confirm(plan).json()["job"]
    papi.run_jobs()
    done = papi.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "completed", done
    download = papi.get(f"/api/jobs/{job['id']}/items/{done['items'][0]['id']}/download")
    assert download.status_code == 200 and download.content.startswith(b"1\r\n")
    assert dest.read_text(encoding="utf-8") == "existing"


def _two_movies(media: Path) -> list[Path]:
    return [
        padded_video(media / "movies" / "Alpha (2001)" / "Alpha.2001.mkv"),
        padded_video(media / "movies" / "Beta (2002)" / "Beta.2002.mkv"),
    ]


def _search_all(papi: Any, opensubs: FakeOpenSubtitles) -> list[dict[str, Any]]:
    items = papi.get("/api/library/items", params={"library": "movies"}).json()["items"]
    for item in items:
        year = 2001 if item["title"].startswith("Alpha") else 2002
        title = "Alpha" if year == 2001 else "Beta"
        opensubs.results = [result(1000 + year, title=title, year=year, hash_match=True)]
        assert papi.post("/api/provider/search", json={"item_id": item["id"]}).status_code == 200
    return items


def test_quota_exhaustion_stops_the_batch(
    papi: Any, opensubs: FakeOpenSubtitles, media: Path
) -> None:
    _two_movies(media)
    _scan(papi)
    items = _search_all(papi, opensubs)
    plan = papi.post(
        "/api/plans/provider-download",
        json={"library": "movies", "item_ids": [i["id"] for i in items]},
    ).json()
    assert plan["totals"]["download"] == 2 and plan["executable"]
    opensubs.download_status = 406
    job = papi.confirm(plan).json()["job"]
    papi.run_jobs()
    done = papi.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "failed"
    statuses = sorted(i["status"] for i in done["items"])
    assert statuses == ["failed", "skipped"]
    assert any("allowance is exhausted" in (i["reason"] or "") for i in done["items"])
    assert opensubs.count("/api/v1/download") == 1


def test_allowance_lower_than_plan_requires_reducing_the_selection(
    papi: Any, opensubs: FakeOpenSubtitles, media: Path
) -> None:
    _two_movies(media)
    _scan(papi)
    items = _search_all(papi, opensubs)
    opensubs.remaining = 1
    plan = papi.post(
        "/api/plans/provider-download",
        json={"library": "movies", "item_ids": [i["id"] for i in items]},
    ).json()
    assert not plan["executable"]
    assert any("Reduce the selection to 1" in b for b in plan["blockers"])
    plan = papi.post(
        "/api/plans/provider-download",
        json={"library": "movies", "item_ids": [items[0]["id"]]},
    ).json()
    assert plan["executable"]


def test_uncertain_authorization_requires_acknowledgment(
    papi: Any, opensubs: FakeOpenSubtitles, media: Path
) -> None:
    video = _movie_library(media)
    _scan(papi)
    item = _item(papi)
    opensubs.results = [result(500, title="The Matrix", year=1999, hash_match=True)]
    papi.post("/api/provider/search", json={"item_id": item["id"]})
    plan = papi.post(
        "/api/plans/provider-download", json={"library": "movies", "item_ids": [item["id"]]}
    ).json()
    opensubs.download_error = "timeout"
    job = papi.confirm(plan).json()["job"]
    papi.run_jobs()
    state = papi.get(f"/api/jobs/{job['id']}").json()
    assert state["status"] == "interrupted" and state["needs_uncertain_ack"]
    refused = papi.post(f"/api/jobs/{job['id']}/resume", json={})
    assert refused.status_code == 409 and "allowance" in refused.json()["detail"]
    opensubs.download_error = None
    ok = papi.post(f"/api/jobs/{job['id']}/resume", json={"acknowledge_uncertain": True})
    assert ok.status_code == 200, ok.text
    papi.run_jobs()
    assert papi.get(f"/api/jobs/{job['id']}").json()["status"] == "completed"
    assert (video.parent / f"{video.stem}.pt-BR.srt").exists()
    assert opensubs.count("/api/v1/download") == 2


def test_valid_link_is_reused_instead_of_a_new_authorization(
    papi: Any, opensubs: FakeOpenSubtitles, media: Path
) -> None:
    video = _movie_library(media)
    _scan(papi)
    item = _item(papi)
    opensubs.results = [result(600, title="The Matrix", year=1999, hash_match=True)]
    papi.post("/api/provider/search", json={"item_id": item["id"]})
    plan = papi.post(
        "/api/plans/provider-download", json={"library": "movies", "item_ids": [item["id"]]}
    ).json()
    opensubs.fetch_status = 500
    job = papi.confirm(plan).json()["job"]
    papi.run_jobs()
    assert papi.get(f"/api/jobs/{job['id']}").json()["status"] == "failed"
    opensubs.fetch_status = 200
    assert papi.post(f"/api/jobs/{job['id']}/retry", json={}).status_code == 200
    papi.run_jobs()
    assert papi.get(f"/api/jobs/{job['id']}").json()["status"] == "completed"
    assert opensubs.count("/api/v1/download") == 1  # allowance used once
    assert (video.parent / f"{video.stem}.pt-BR.srt").exists()


def test_download_link_to_private_address_is_blocked(
    papi: Any, opensubs: FakeOpenSubtitles, media: Path
) -> None:
    video = _movie_library(media)
    _scan(papi)
    item = _item(papi)
    opensubs.results = [result(700, title="The Matrix", year=1999, hash_match=True)]
    papi.post("/api/provider/search", json={"item_id": item["id"]})
    plan = papi.post(
        "/api/plans/provider-download", json={"library": "movies", "item_ids": [item["id"]]}
    ).json()
    opensubs.resolve[DL_HOST] = ["192.168.1.10"]
    job = papi.confirm(plan).json()["job"]
    papi.run_jobs()
    done = papi.get(f"/api/jobs/{job['id']}").json()
    assert done["items"][0]["status"] == "failed"
    assert "non-public" in done["items"][0]["reason"]
    assert not any(c["host"] == DL_HOST for c in opensubs.calls)
    assert not (video.parent / f"{video.stem}.pt-BR.srt").exists()


def test_invalid_download_is_rejected_and_nothing_published(
    papi: Any, opensubs: FakeOpenSubtitles, media: Path
) -> None:
    video = _movie_library(media)
    _scan(papi)
    item = _item(papi)
    opensubs.results = [result(800, title="The Matrix", year=1999, hash_match=True)]
    papi.post("/api/provider/search", json={"item_id": item["id"]})
    plan = papi.post(
        "/api/plans/provider-download", json={"library": "movies", "item_ids": [item["id"]]}
    ).json()
    opensubs.fetch_body = b"<html><body>Too many requests</body></html>"
    opensubs.fetch_content_type = "application/octet-stream"
    job = papi.confirm(plan).json()["job"]
    papi.run_jobs()
    done = papi.get(f"/api/jobs/{job['id']}").json()
    assert done["items"][0]["status"] == "failed" and "web page" in done["items"][0]["reason"]
    assert sorted(p.name for p in video.parent.iterdir()) == [video.name]


def test_restart_during_authorization_marks_uncertain(papi: Any) -> None:
    store = papi.services.store
    with papi.services.db.transaction() as conn:
        job_id = conn.execute(
            "INSERT INTO jobs(type, status, title, params_json, paid, requires_storage, "
            "created_at, updated_at) VALUES ('provider_download', 'running', 't', '{}', 0, 1, "
            "?, ?)",
            (time.time(), time.time()),
        ).lastrowid
        conn.execute(
            "INSERT INTO provider_downloads(provider, job_id, file_id, language, status, "
            "created_at, updated_at) VALUES ('opensubtitles', ?, 1, 'pt-BR', 'authorizing', ?, ?)",
            (job_id, time.time(), time.time()),
        )
    store.recover_after_restart()
    job = store.get(job_id)
    assert job["status"] == "interrupted" and job["needs_uncertain_ack"]
    with papi.services.db.connect() as conn:
        assert conn.execute("SELECT status FROM provider_downloads").fetchone()[0] == "uncertain"
    events = " ".join(e["message"] for e in store.events(job_id))
    assert "download authorization" in events


def _tv_library(media: Path) -> None:
    season1 = media / "tv" / "Sample Show" / "Season 01"
    for ep in (1, 2):
        padded_video(season1 / f"Sample.Show.S01E0{ep}.mkv")
    # Episode 3 already has PT-BR (embedded): covered, skipped by default.
    padded_video(
        season1 / "Sample.Show.S01E03.mkv", [stream(0, "subrip", "por", "Português (Brasil)")]
    )
    padded_video(media / "tv" / "Sample Show" / "Season 02" / "Sample.Show.S02E01.mkv")
    write_srt(season1 / "Sample.Show.S01E01.en.srt")


def test_season_scoped_batch_search_and_download(
    papi: Any, opensubs: FakeOpenSubtitles, media: Path
) -> None:
    _tv_library(media)
    _scan(papi)
    scope = {"kind": "season", "show": "Sample Show", "season": "1", "count": 3}
    plan = papi.post(
        "/api/plans/provider-search",
        json={
            "library": "tv",
            "scope": scope,
            "all_matching": {"show": "Sample Show", "season": "1"},
        },
    ).json()
    assert plan["executable"], plan
    assert plan["scope"]["season"] == "1" and plan["scope"]["count"] == 3
    assert plan["totals"] == {"items": 3, "search": 2, "covered": 1, "unidentified": 0}
    opensubs.results = [
        result(900, season=1, episode=1, title="Sample Show", hash_match=True),
        result(901, season=1, episode=2, title="Sample Show", release="Other"),
    ]
    job = papi.confirm(plan).json()["job"]
    assert job["category"] == "read_only"
    papi.run_jobs()
    done = papi.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "completed", done
    assert opensubs.count("/api/v1/download") == 0
    items = papi.get(
        "/api/library/items", params={"library": "tv", "show": "Sample Show", "season": "1"}
    ).json()["items"]
    codes = {i["episode"]: i["recommendation"]["code"] for i in items}
    assert codes == {1: "download", 2: "choose_download", 3: "use_embedded"}
    matches = papi.get(
        "/api/library/items", params={"library": "tv", "provider_match": "true"}
    ).json()
    assert matches["total"] == 1
    ids = [i["id"] for i in items]
    plan = papi.post(
        "/api/plans/provider-download",
        json={"library": "tv", "item_ids": ids, "scope": {**scope, "kind": "selection"}},
    ).json()
    assert plan["totals"]["download"] == 1
    assert plan["totals"]["ambiguous"] == 1 and plan["totals"]["covered"] == 1
    job = papi.confirm(plan).json()["job"]
    papi.run_jobs()
    assert papi.get(f"/api/jobs/{job['id']}").json()["status"] == "completed"
    season1 = media / "tv" / "Sample Show" / "Season 01"
    assert (season1 / "Sample.Show.S01E01.pt-BR.srt").exists()
    assert not (season1 / "Sample.Show.S01E02.pt-BR.srt").exists()  # ambiguous: never auto
    assert not list((media / "tv" / "Sample Show" / "Season 02").glob("*.srt"))


def test_provider_not_configured(api: Any, media: Path) -> None:
    _movie_library(media)
    _scan(api)
    item = _item(api)
    assert item["recommendation"]["provider"] == "not_configured"
    assert item["recommendation"]["code"] in ("manual", "translate", "extract_en")
    response = api.post("/api/provider/search", json={"item_id": item["id"]})
    assert response.status_code == 409
    plan = api.post(
        "/api/plans/provider-search", json={"library": "movies", "item_ids": [item["id"]]}
    ).json()
    assert not plan["executable"]


def test_network_opener_enforces_an_overall_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """A peer trickling the body cannot hold the worker past the timeout."""
    import socket
    import threading

    from subtitle_web.provider import http as phttp

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    stop = threading.Event()

    def serve() -> None:
        conn, _ = server.accept()
        with conn:
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
            while not stop.is_set():  # one byte every 50 ms: each read "succeeds"
                try:
                    conn.sendall(b"x")
                except OSError:
                    return
                time.sleep(0.05)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    def plain_connect(self) -> None:  # the same opener, without TLS, to the local peer
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=self.timeout)

    monkeypatch.setattr(phttp._PinnedHTTPSConnection, "connect", plain_connect)
    target = phttp.Target(host="example.org", port=443, path="/x", address="127.0.0.1")
    started = time.monotonic()
    try:
        with pytest.raises(phttp.TransportError) as caught:
            phttp.network_opener(target, "GET", {}, None, 0.6, 1_000_000)
    finally:
        stop.set()
        server.close()
    assert caught.value.timeout and caught.value.sent
    assert time.monotonic() - started < 3


def test_transient_secrets_are_bounded_and_credentials_kept() -> None:
    from subtitle_web import sanitize

    sanitize.register_secret("configured-credential-value")
    before = sanitize.registered_count()
    links = [f"https://dl.opensubtitles.com/x/{i:08d}-secret" for i in range(1000)]
    for link in links:
        sanitize.register_secret(link, transient=True)
    assert sanitize.registered_count() <= before + sanitize.MAX_TRANSIENT
    assert "[redacted]" in sanitize.redact(f"saw {links[-1]}")  # recent links still redacted
    assert sanitize.redact("configured-credential-value") == "[redacted]"


# ---------------------------------------------------------------------------
# Review remediation: authorization outcomes, links, run-time checks
# ---------------------------------------------------------------------------


def _planned_matrix(papi: Any, opensubs: FakeOpenSubtitles, media: Path, file_id: int) -> Any:
    video = _movie_library(media)
    _scan(papi)
    item = _item(papi)
    opensubs.results = [result(file_id, title="The Matrix", year=1999, hash_match=True)]
    assert papi.post("/api/provider/search", json={"item_id": item["id"]}).status_code == 200
    plan = papi.post(
        "/api/plans/provider-download", json={"library": "movies", "item_ids": [item["id"]]}
    ).json()
    assert plan["executable"], plan
    return video, item, plan


def _download_rows(papi: Any) -> list[dict[str, Any]]:
    with papi.services.db.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM provider_downloads ORDER BY id")]


@pytest.mark.parametrize("body", [{"message": "ok"}, b"<html>maintenance</html>"])
def test_success_without_a_link_is_uncertain_not_rejected(
    papi: Any, opensubs: FakeOpenSubtitles, media: Path, body: Any
) -> None:
    _planned_matrix(papi, opensubs, media, 910)
    opensubs.download_body = body  # 2xx (may have counted) without a usable link
    plan = papi.post(
        "/api/plans/provider-download",
        json={"library": "movies", "item_ids": [_item(papi)["id"]]},
    ).json()
    job = papi.confirm(plan).json()["job"]
    papi.run_jobs()
    state = papi.get(f"/api/jobs/{job['id']}").json()
    assert state["status"] == "interrupted" and state["needs_uncertain_ack"]
    assert _download_rows(papi)[-1]["status"] == "uncertain"
    assert state["quota"]["uncertain"] == 1
    for action in ("resume", "retry"):
        refused = papi.post(f"/api/jobs/{job['id']}/{action}", json={})
        assert refused.status_code == 409, action
    assert opensubs.count("/api/v1/download") == 1  # never repeated on its own


@pytest.mark.parametrize("failure", ["database_error", "nested_json"])
def test_unexpected_error_after_authorizing_is_uncertain_and_warned(
    papi: Any,
    opensubs: FakeOpenSubtitles,
    media: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    import sqlite3

    _video, item, plan = _planned_matrix(papi, opensubs, media, 915)
    if failure == "database_error":  # fails after POST /download was answered
        status = papi.services.provider.client.status
        original, calls = status.allowance, {"n": 0}

        def flaky(**kwargs: Any) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            original(**kwargs)

        monkeypatch.setattr(status, "allowance", flaky)
    else:
        opensubs.download_body = b"[" * 200_000  # 2xx, JSON too deeply nested to parse
    job = papi.confirm(plan).json()["job"]
    papi.run_jobs()
    state = papi.get(f"/api/jobs/{job['id']}").json()
    assert state["needs_uncertain_ack"], state["status"]
    assert [r["status"] for r in _download_rows(papi)] == ["uncertain"]
    assert opensubs.count("/api/v1/download") == 1
    # A new plan for the same item says that allowance may already have been used.
    again = papi.post(
        "/api/plans/provider-download", json={"library": "movies", "item_ids": [item["id"]]}
    ).json()
    assert any("unknown result" in w and f"job {job['id']}" in w for w in again["warnings"])


def test_deadline_passing_while_connecting_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow connect/handshake is not followed by a late request (or a hang)."""
    import socket
    import threading

    from subtitle_web.provider import http as phttp

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    received: list[bytes] = []

    def serve() -> None:
        conn, _ = server.accept()
        with conn:
            conn.settimeout(2)
            try:
                received.append(conn.recv(65536))
            except OSError:
                return

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    def slow_connect(self) -> None:  # connect + handshake finish after the deadline
        time.sleep(0.8)
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=self.timeout)

    monkeypatch.setattr(phttp._PinnedHTTPSConnection, "connect", slow_connect)
    target = phttp.Target(host="example.org", port=443, path="/x", address="127.0.0.1")
    started = time.monotonic()
    try:
        with pytest.raises(phttp.TransportError) as caught:
            phttp.network_opener(target, "POST", {}, b"{}", 0.6, 1_000_000)
        thread.join(3)
    finally:
        server.close()
    assert caught.value.timeout and not caught.value.sent
    assert time.monotonic() - started < 3
    assert received in ([], [b""])  # the request was never written


def test_unrecorded_authorizing_row_blocks_a_silent_new_request(
    papi: Any, opensubs: FakeOpenSubtitles, media: Path
) -> None:
    _video, _item_row, plan = _planned_matrix(papi, opensubs, media, 911)
    job = papi.confirm(plan).json()["job"]
    job_item = papi.services.store.pending_items(job["id"])[0]
    with papi.services.db.transaction() as conn:  # a previous attempt left no result
        conn.execute(
            "INSERT INTO provider_downloads(provider, job_id, job_item_id, file_id, language, "
            "status, created_at, updated_at) VALUES ('opensubtitles', ?, ?, 911, 'pt-BR', "
            "'authorizing', ?, ?)",
            (job["id"], job_item["id"], time.time(), time.time()),
        )
    papi.run_jobs()
    state = papi.get(f"/api/jobs/{job['id']}").json()
    assert state["status"] == "interrupted" and state["needs_uncertain_ack"]
    assert opensubs.count("/api/v1/download") == 0
    assert [r["status"] for r in _download_rows(papi)] == ["uncertain"]
    ok = papi.post(f"/api/jobs/{job['id']}/resume", json={"acknowledge_uncertain": True})
    assert ok.status_code == 200
    papi.run_jobs()
    assert papi.get(f"/api/jobs/{job['id']}").json()["status"] == "completed"
    assert opensubs.count("/api/v1/download") == 1


def test_login_failure_before_download_is_not_an_uncertain_download(
    papi: Any, opensubs: FakeOpenSubtitles, media: Path
) -> None:
    video, _item_row, plan = _planned_matrix(papi, opensubs, media, 912)
    papi.services.provider.client._token = None  # the next request must log in again
    opensubs.login_error = "timeout"
    job = papi.confirm(plan).json()["job"]
    papi.run_jobs()
    state = papi.get(f"/api/jobs/{job['id']}").json()
    assert not state["needs_uncertain_ack"] and state["quota"]["uncertain"] == 0
    assert [r["status"] for r in _download_rows(papi)] == ["not_sent"]
    assert "no download was requested" in state["items"][0]["reason"]
    assert opensubs.count("/api/v1/download") == 0
    assert not (video.parent / f"{video.stem}.pt-BR.srt").exists()


def test_failed_search_keeps_its_error_kind_for_display(
    papi: Any, opensubs: FakeOpenSubtitles, media: Path
) -> None:
    _movie_library(media)
    _scan(papi)
    item = _item(papi)
    opensubs.search_status = [403]
    response = papi.post("/api/provider/search", json={"item_id": item["id"]})
    assert response.status_code == 502 and response.json()["provider_error"] == "auth_failed"
    stored = papi.get("/api/provider/search", params={"item_id": item["id"]}).json()["search"]
    assert stored["status"] == "error" and stored["error_kind"] == "auth_failed"
    assert opensubs.count("/api/v1/download") == 0


def test_rate_limit_mentioning_allowed_is_not_quota_exhaustion() -> None:
    fake = FakeOpenSubtitles(download_status=429)
    fake.download_message = "Throttle limit reached: 5 requests allowed per 1 second"
    client = _client(fake)
    with pytest.raises(ProviderError) as caught:
        client.request_download(1)
    assert caught.value.kind == "rate_limited"
    fake.download_message = "You have downloaded your allowed 20 subtitles for 24h"
    with pytest.raises(ProviderError) as caught:
        client.request_download(2)
    assert caught.value.kind == "quota_exhausted"


def test_zero_remaining_allowance_stops_before_the_next_request(
    papi: Any, opensubs: FakeOpenSubtitles, media: Path
) -> None:
    _two_movies(media)
    _scan(papi)
    items = _search_all(papi, opensubs)
    plan = papi.post(
        "/api/plans/provider-download",
        json={"library": "movies", "item_ids": [i["id"] for i in items]},
    ).json()
    assert plan["executable"]
    opensubs.remaining = 1  # used elsewhere since planning: the first grant reports 0 left
    job = papi.confirm(plan).json()["job"]
    papi.run_jobs()
    done = papi.get(f"/api/jobs/{job['id']}").json()
    assert sorted(i["status"] for i in done["items"]) == ["done", "skipped"]
    assert any("no download allowance left" in (i["reason"] or "") for i in done["items"])
    assert opensubs.count("/api/v1/download") == 1  # no request just to be refused


def test_links_are_cleared_when_reused_and_when_stale(
    papi: Any, opensubs: FakeOpenSubtitles, media: Path
) -> None:
    from subtitle_web.jobs.provider_jobs import purge_stale_links

    video, item, plan = _planned_matrix(papi, opensubs, media, 913)
    opensubs.fetch_status = 500
    first = papi.confirm(plan).json()["job"]
    papi.run_jobs()
    assert papi.get(f"/api/jobs/{first['id']}").json()["status"] == "failed"
    assert _download_rows(papi)[0]["link"]  # still valid: kept for reuse
    opensubs.fetch_status = 200
    plan = papi.post(
        "/api/plans/provider-download", json={"library": "movies", "item_ids": [item["id"]]}
    ).json()
    second = papi.confirm(plan).json()["job"]
    papi.run_jobs()
    assert papi.get(f"/api/jobs/{second['id']}").json()["status"] == "completed"
    assert opensubs.count("/api/v1/download") == 1  # the second job reused the link
    assert [r["link"] for r in _download_rows(papi)] == [None, None]
    assert (video.parent / f"{video.stem}.pt-BR.srt").exists()
    # Expired links are purged (at startup and when a download job starts).
    with papi.services.db.transaction() as conn:
        conn.execute(
            "INSERT INTO provider_downloads(provider, file_id, language, status, link, "
            "link_expires_at, created_at, updated_at) VALUES ('opensubtitles', 1, 'pt-BR', "
            "'authorized', 'https://dl.example/old', ?, ?, ?)",
            (time.time() - 1, time.time(), time.time()),
        )
    assert purge_stale_links(papi.services.db) == 1
    assert all(r["link"] is None for r in _download_rows(papi))


def test_items_needing_review_are_downloaded_not_skipped_at_run_time(
    papi: Any, opensubs: FakeOpenSubtitles, media: Path
) -> None:
    video = _movie_library(media)
    write_srt(video.parent / f"{video.stem}.pt.srt")  # generic Portuguese: review, not covered
    _scan(papi)
    item = _item(papi)
    assert item["coverage_status"] != "PT_BR"
    opensubs.results = [result(914, title="The Matrix", year=1999, hash_match=True)]
    papi.post("/api/provider/search", json={"item_id": item["id"]})
    plan = papi.post(
        "/api/plans/provider-download", json={"library": "movies", "item_ids": [item["id"]]}
    ).json()
    assert plan["totals"]["download"] == 1, plan
    job = papi.confirm(plan).json()["job"]
    papi.run_jobs()
    done = papi.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "completed", done["items"]
    assert (video.parent / f"{video.stem}.pt-BR.srt").exists()


def test_replaced_video_since_the_search_is_detected_when_planning(
    papi: Any, opensubs: FakeOpenSubtitles, media: Path
) -> None:
    video = _movie_library(media)
    _scan(papi)
    item = _item(papi)
    opensubs.results = [result(915, title="The Matrix", year=1999, hash_match=True)]
    papi.post("/api/provider/search", json={"item_id": item["id"]})
    stored = papi.get("/api/provider/search", params={"item_id": item["id"]}).json()
    assert stored["search"]["video_fingerprint"]
    with video.open("ab") as fh:  # a different file now (size and mtime change)
        fh.write(b"\0" * 4096)
    plan = papi.post(
        "/api/plans/provider-download", json={"library": "movies", "item_ids": [item["id"]]}
    ).json()
    assert plan["totals"]["download"] == 0
    assert any("changed" in (e.get("reason") or "") for e in plan["entries"]), plan["entries"]
