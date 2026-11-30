"""A fake OpenSubtitles.com API behind the application's real SafeHttp checks.

No network is used: ``SafeHttp`` runs unchanged (URL, allowlist, DNS and
redirect validation) and only the final socket I/O (``opener``) is replaced.
Responses follow the official API v1 contract.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from subtitle_web.provider.http import HttpResponse, SafeHttp, Target, TransportError

PUBLIC_IP = "93.184.216.34"
API = "api.opensubtitles.com"
VIP = "vip-api.opensubtitles.com"
DL_HOST = "www.opensubtitles.com"

FAKE_KEY = "osk-test-API-KEY-0123456789SECRET"
FAKE_PASSWORD = "os-password-SECRET-42"
FAKE_TOKEN = "eyJ0-session-TOKEN-SECRET"


def result(
    file_id: int,
    *,
    language: str = "pt-BR",
    release: str = "Some.Release",
    hash_match: bool = False,
    season: int | None = None,
    episode: int | None = None,
    title: str = "Movie Title",
    parent_title: str | None = None,
    year: int | None = None,
    forced: bool = False,
    hi: bool = False,
    ai: bool = False,
    mt: bool = False,
    trusted: bool = False,
    downloads: int = 100,
    files: int = 1,
    feature_type: str | None = None,
) -> dict[str, Any]:
    """One ``/subtitles`` result in the provider's shape."""
    feature: dict[str, Any] = {
        "feature_type": feature_type or ("Episode" if season is not None else "Movie"),
        "title": title,
        "year": year,
    }
    if season is not None:
        feature.update(
            season_number=season, episode_number=episode, parent_title=parent_title or title
        )
    attrs: dict[str, Any] = {
        "subtitle_id": str(file_id * 10),
        "language": language,
        "download_count": downloads,
        "hearing_impaired": hi,
        "foreign_parts_only": forced,
        "ai_translated": ai,
        "machine_translated": mt,
        "from_trusted": trusted,
        "fps": 23.976,
        "ratings": 0.0,
        "votes": 0,
        "upload_date": "2024-01-01T00:00:00Z",
        "release": release,
        "uploader": {"name": "uploader", "rank": "trusted" if trusted else "anonymous"},
        "feature_details": feature,
        "files": [
            {"file_id": file_id + n, "cd_number": n + 1, "file_name": f"{release}.srt"}
            for n in range(files)
        ],
    }
    if hash_match:
        attrs["moviehash_match"] = True
    return {"id": str(file_id * 10), "type": "subtitle", "attributes": attrs}


SRT_BODY = (
    "1\r\n00:00:01,000 --> 00:00:02,500\r\nOlá, mundo.\r\n\r\n"
    "2\r\n00:00:03,000 --> 00:00:04,000\r\nTudo bem?\r\n\r\n"
)


@dataclass
class FakeOpenSubtitles:
    results: list[dict[str, Any]] = field(default_factory=list)
    remaining: int = 20
    allowed: int = 20
    login_status: int = 200
    base_url: str = API
    download_status: int = 200
    download_error: str | None = None  # "timeout" | "reset" | None
    download_message: str | None = None  # overrides the error message of download_status
    download_body: dict[str, Any] | bytes | None = None  # a counted 200 with this body
    login_error: str | None = None  # "timeout": the login request fails in transit
    fetch_status: int = 200
    fetch_body: bytes = SRT_BODY.encode("utf-8")
    fetch_content_type: str = "application/x-subrip"
    fetch_redirect: str | None = None
    search_status: list[int] = field(default_factory=list)  # consumed per search
    retry_after: str | None = None
    resolve: dict[str, list[str]] = field(default_factory=dict)
    calls: list[dict[str, Any]] = field(default_factory=list)
    on_download: Callable[[], None] | None = None

    # -------------------------------------------------------------- wiring
    def http(self) -> SafeHttp:
        return SafeHttp(resolver=self.resolver, opener=self.opener, sleep=lambda _s: None)

    def resolver(self, host: str, _port: int) -> list[str]:
        return self.resolve.get(host, [PUBLIC_IP])

    def count(self, path: str) -> int:
        return sum(1 for c in self.calls if c["path"] == path)

    def opener(
        self,
        target: Target,
        method: str,
        headers: dict[str, str],
        body: bytes | None,
        _timeout: float,
        max_bytes: int,
    ) -> HttpResponse:
        parts = urlsplit(target.path)
        call = {
            "host": target.host,
            "address": target.address,
            "method": method,
            "path": parts.path,
            "query": dict(parse_qsl(parts.query)),
            "raw_query": parts.query,
            "headers": dict(headers),
            "body": json.loads(body) if body else None,
        }
        self.calls.append(call)
        if target.host in (API, VIP):
            return self._api(call, target)
        return self._file(call, target, max_bytes)

    @staticmethod
    def _json(status: int, data: Any, host: str, headers: dict[str, str] | None = None):
        return HttpResponse(
            status=status,
            headers={"content-type": "application/json", **(headers or {})},
            body=json.dumps(data).encode(),
            host=host,
        )

    def _api(self, call: dict[str, Any], target: Target) -> HttpResponse:
        path = call["path"].removeprefix("/api/v1")
        host = target.host
        if call["headers"].get("Api-Key") != FAKE_KEY:
            return self._json(403, {"message": "Invalid API key"}, host)
        if path == "/login":
            if self.login_error == "timeout":
                raise TransportError("Request timed out", sent=True, timeout=True)
            if self.login_status != 200:
                return self._json(self.login_status, {"message": "Invalid credentials"}, host)
            return self._json(
                200,
                {
                    "user": {
                        "allowed_downloads": self.allowed,
                        "level": "Sub leecher",
                        "vip": False,
                    },
                    "base_url": self.base_url,
                    "token": FAKE_TOKEN,
                    "status": 200,
                },
                host,
            )
        if path == "/infos/user":
            return self._json(
                200,
                {
                    "data": {
                        "allowed_downloads": self.allowed,
                        "remaining_downloads": self.remaining,
                        "level": "Sub leecher",
                        "vip": False,
                    }
                },
                host,
            )
        if path == "/infos/languages":
            return self._json(200, {"data": [{"language_code": "pt-br"}]}, host)
        if path == "/subtitles":
            if self.search_status:
                status = self.search_status.pop(0)
                if status != 200:
                    extra = {"retry-after": self.retry_after} if self.retry_after else {}
                    return self._json(status, {"message": "Throttled"}, host, extra)
            return self._json(
                200,
                {"total_count": len(self.results), "page": 1, "data": self.results},
                host,
            )
        if path == "/download":
            if self.on_download:
                self.on_download()
            if self.download_error == "timeout":
                raise TransportError("Request timed out", sent=True, timeout=True)
            if self.download_status != 200:
                message = self.download_message or (
                    "You have downloaded your allowed 20 subtitles for 24h"
                    if self.download_status < 500
                    else "Service unavailable, you are allowed to retry later"
                )
                return self._json(self.download_status, {"message": message}, host)
            if self.remaining <= 0:
                return self._json(
                    406, {"message": "You have downloaded your allowed 20 subtitles"}, host
                )
            self.remaining -= 1
            if isinstance(self.download_body, bytes):
                return HttpResponse(
                    status=200,
                    headers={"content-type": "text/html"},
                    body=self.download_body,
                    host=host,
                )
            if self.download_body is not None:
                return self._json(200, self.download_body, host)
            file_id = call["body"]["file_id"]
            return self._json(
                200,
                {
                    "link": f"https://{DL_HOST}/download/SECRETLINK{file_id}/subfile/x.srt",
                    "file_name": "../../etc/evil.srt",
                    "requests": self.allowed - self.remaining,
                    "remaining": self.remaining,
                    "message": "ok",
                    "reset_time": "12 hours",
                    "reset_time_utc": "2030-01-01T00:00:00.000Z",
                },
                host,
            )
        return self._json(404, {"message": "not found"}, host)

    def _file(self, call: dict[str, Any], target: Target, max_bytes: int) -> HttpResponse:
        if self.fetch_redirect and call["path"].startswith("/download/"):
            return HttpResponse(
                status=302, headers={"location": self.fetch_redirect}, body=b"", host=target.host
            )
        if len(self.fetch_body) > max_bytes:
            from subtitle_web.provider.http import ResponseTooLarge

            raise ResponseTooLarge(max_bytes)
        return HttpResponse(
            status=self.fetch_status,
            headers={"content-type": self.fetch_content_type},
            body=self.fetch_body if self.fetch_status == 200 else b"gone",
            host=target.host,
        )
