"""OpenSubtitles.com REST API v1 client (search and download only).

Contract used (official OpenAPI document, ``opensubtitles-api`` v1.0.1):

* Every request sends ``Api-Key`` and ``User-Agent: <App name> v<version>``
  (the consumer name registered with the key).
* ``POST /login`` (``username``, ``password``) returns ``token`` and
  ``base_url``; later requests go to that host (``api.opensubtitles.com`` or
  ``vip-api.opensubtitles.com``) with ``Authorization: Bearer <token>``. A 401
  from ``/login`` means: stop using these credentials.
* ``GET /infos/user`` reports ``allowed_downloads`` and ``remaining_downloads``.
* ``GET /subtitles``: parameters sorted, lowercase, no default values, no
  leading zeros in ids (the provider redirects otherwise); ``moviehash``
  results carry ``moviehash_match``. Searching does not consume downloads.
* ``POST /download`` (``file_id``) returns a temporary ``link`` (valid for up
  to 3 hours, may be fetched more than once) and ``remaining``. The download
  allowance is counted on this request, not on fetching the link.
* Language codes: ``pt-br`` (Portuguese, Brazilian), ``pt-pt`` (Portuguese),
  ``en``; responses use ``pt-BR``/``pt-PT``.

Undocumented details (quota/rate-limit status codes and headers) are handled
conservatively: 406 or a quota message = allowance exhausted, 429 =
rate-limited (``Retry-After`` honoured for searches only), 5xx/timeouts on a
download request = outcome unknown (allowance possibly consumed).

The OpenSubtitles AI translation/transcription endpoints are never used.
"""

from __future__ import annotations

import email.utils
import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

from ..config import OpenSubtitlesConfig
from ..sanitize import safe_message
from .http import SafeHttp, TransportError, host_matches

PROVIDER = "opensubtitles"
API_HOSTS = frozenset({"api.opensubtitles.com", "vip-api.opensubtitles.com"})
DEFAULT_API_HOST = "api.opensubtitles.com"
API_PREFIX = "/api/v1"
API_MAX_BYTES = 4 * 1024 * 1024
LINK_LIFETIME_SECONDS = 3 * 3600 - 300  # documented 3 hours, minus a safety margin
MAX_RETRY_AFTER = 30.0

# Internal language tag -> provider query code (from GET /infos/languages).
LANGUAGES: dict[str, tuple[str, str]] = {
    "pt-BR": ("pt-br", "Portuguese (Brazil)"),
    "en": ("en", "English"),
}
_FROM_PROVIDER = {"pt-br": "pt-BR", "en": "en", "pt-pt": "pt-PT"}


def supported_languages() -> list[dict[str, str]]:
    return [
        {"code": code, "name": name, "provider_code": provider}
        for code, (provider, name) in LANGUAGES.items()
    ]


def provider_language(tag: str) -> str:
    try:
        return LANGUAGES[tag][0]
    except KeyError:
        raise ProviderError(
            "rejected", f"Language {tag!r} is not supported for provider search"
        ) from None


def internal_language(value: Any) -> str | None:
    """Normalize a provider language code; Brazilian and European stay distinct."""
    if not isinstance(value, str):
        return None
    return _FROM_PROVIDER.get(value.strip().lower().replace("_", "-"))


class ProviderError(Exception):
    """A provider request failed.

    ``kind``: not_configured | auth_failed | quota_exhausted | rate_limited |
    unavailable | invalid_response | not_found | rejected | blocked.
    ``sent``: the request may have been processed by the provider.
    """

    def __init__(
        self,
        kind: str,
        message: str,
        *,
        status: int | None = None,
        retry_after: float | None = None,
        sent: bool = True,
    ) -> None:
        super().__init__(safe_message(message, 500))
        self.kind = kind
        self.status = status
        self.retry_after = retry_after
        self.sent = sent

    @property
    def retryable(self) -> bool:
        return self.kind in ("unavailable", "rate_limited")


@dataclass(slots=True)
class DownloadGrant:
    link: str = field(repr=False)
    file_name: str
    requests: int | None
    remaining: int | None
    reset_time_utc: str | None
    message: str
    authorized_at: float

    @property
    def expires_at(self) -> float:
        return self.authorized_at + LINK_LIFETIME_SECONDS


def parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, when.timestamp() - time.time())


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value)
    return None


def _message(data: Any) -> str:
    if isinstance(data, dict):
        for key in ("message", "error", "errors"):
            value = data.get(key)
            if isinstance(value, list):
                value = "; ".join(str(v) for v in value[:3])
            if value:
                return safe_message(str(value), 200)
    return ""


class ProviderStatus:
    """Last known provider state (no secrets), kept in the settings table."""

    KEY = "provider.opensubtitles.status"

    def __init__(self, db: Any) -> None:
        self.db = db
        self._lock = threading.Lock()

    def get(self) -> dict[str, Any]:
        return dict(self.db.get_setting(self.KEY, {}) or {})

    def update(self, **fields: Any) -> None:
        with self._lock:
            current = self.get()
            current.update(fields)
            self.db.set_settings({self.KEY: current})

    def success(self) -> None:
        self.update(last_success_at=time.time())

    def error(self, exc: ProviderError) -> None:
        self.update(last_error=str(exc), last_error_kind=exc.kind, last_error_at=time.time())

    def allowance(self, *, allowed: Any = None, remaining: Any = None, reset: Any = None) -> None:
        fields: dict[str, Any] = {"allowance_updated_at": time.time()}
        if _int_or_none(allowed) is not None:
            fields["allowed_downloads"] = _int_or_none(allowed)
        if _int_or_none(remaining) is not None:
            fields["remaining_downloads"] = _int_or_none(remaining)
        if isinstance(reset, str) and reset:
            fields["reset_time_utc"] = reset[:40]
        self.update(**fields)


class OpenSubtitlesClient:
    def __init__(
        self,
        config: OpenSubtitlesConfig,
        http: SafeHttp,
        *,
        version: str,
        status: ProviderStatus,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.http = http
        self.status = status
        self.user_agent = f"{config.app_name} v{version}"
        self._clock = clock
        self._lock = threading.RLock()
        self._token: str | None = None
        self._host = DEFAULT_API_HOST
        self._auth_failed = False
        self._last_request = 0.0

    # ------------------------------------------------------------ helpers
    @property
    def logged_in(self) -> bool:
        return self._token is not None

    @property
    def credentials_rejected(self) -> bool:
        return self._auth_failed

    def _require_configured(self) -> None:
        if not self.config.enabled:
            raise ProviderError("not_configured", "OpenSubtitles is disabled", sent=False)
        if not self.config.api_key:
            raise ProviderError(
                "not_configured", "OpenSubtitles API key is not configured", sent=False
            )

    def _headers(self, *, auth: bool, json_body: bool = False) -> dict[str, str]:
        headers = {
            "Api-Key": self.config.api_key or "",
            "User-Agent": self.user_agent,
            "Accept": "application/json",
        }
        if json_body:
            headers["Content-Type"] = "application/json"
        if auth and self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _pace(self, should_stop: Callable[[], bool] | None) -> None:
        wait = self._last_request + self.config.min_request_interval - self._clock()
        if wait > 0:
            self._sleep(wait, should_stop)
        self._last_request = self._clock()

    def _sleep(self, seconds: float, should_stop: Callable[[], bool] | None) -> None:
        deadline = self._clock() + seconds
        while (remaining := deadline - self._clock()) > 0:
            if should_stop is not None and should_stop():
                raise ProviderError("unavailable", "Stopped while waiting", sent=False)
            self.http.sleep(min(remaining, 0.25))

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        auth: bool = True,
        should_stop: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """One API request (no retries). Raises ``ProviderError``."""
        self._require_configured()
        url = f"https://{self._host}{API_PREFIX}{path}"
        if params:
            url += "?" + urlencode(sorted((k, str(v)) for k, v in params.items()))
        payload = json.dumps(body).encode() if body is not None else None
        self._pace(should_stop)
        try:
            response = self.http.request(
                method,
                url,
                headers=self._headers(auth=auth, json_body=payload is not None),
                allowed=lambda host: host in API_HOSTS,
                body=payload,
                timeout=self.config.timeout_seconds,
                max_bytes=API_MAX_BYTES,
                max_redirects=2 if method == "GET" else 0,
                keep_headers_on_redirect=lambda host: host in API_HOSTS,
            )
        except TransportError as exc:
            kind = "blocked" if not exc.sent and "allowed" in str(exc) else "unavailable"
            raise ProviderError(
                kind,
                f"OpenSubtitles is unreachable: {exc}",
                sent=exc.sent,
            ) from None
        try:
            data = json.loads(response.body.decode("utf-8")) if response.body else {}
        except (UnicodeDecodeError, ValueError, RecursionError):
            data = None
        status = response.status
        if 200 <= status < 300:
            if not isinstance(data, dict):
                raise ProviderError(
                    "invalid_response",
                    "OpenSubtitles returned an unexpected response",
                    status=status,
                )
            return data
        detail = _message(data)
        if status == 401:
            raise ProviderError("auth_failed", detail or "Authentication failed", status=status)
        if status == 403:
            raise ProviderError(
                "auth_failed", detail or "The API key or account was rejected", status=status
            )
        if status == 404:
            raise ProviderError("not_found", detail or "Not found", status=status)
        if status >= 500:
            # Server-side failure: never classified from its message text.
            raise ProviderError(
                "unavailable", f"OpenSubtitles error {status}: {detail}".rstrip(": "), status=status
            )
        lowered = detail.lower()
        quota_text = "quota" in lowered or "allowed" in lowered
        if status == 406 or (quota_text and (status != 429 or "download" in lowered)):
            raise ProviderError(
                "quota_exhausted", detail or "Download allowance exhausted", status=status
            )
        if status == 429:
            raise ProviderError(
                "rate_limited",
                detail or "Rate limited by OpenSubtitles",
                status=status,
                retry_after=parse_retry_after(response.header("retry-after")),
            )
        raise ProviderError("rejected", detail or f"Request rejected ({status})", status=status)

    # ------------------------------------------------------------- session
    def ensure_login(self, should_stop: Callable[[], bool] | None = None) -> bool:
        """Log in when an account is configured. Returns False for API-key-only use."""
        if not self.config.account_configured:
            return False
        if self._token:
            return True
        if self._auth_failed:
            raise ProviderError(
                "auth_failed",
                "OpenSubtitles rejected the configured account; fix the credentials and "
                "restart the application (or run Test connection)",
                sent=False,
            )
        try:
            data = self._call(
                "POST",
                "/login",
                body={"username": self.config.username, "password": self.config.password},
                auth=False,
                should_stop=should_stop,
            )
        except ProviderError as exc:
            if exc.status == 401 or (exc.kind == "auth_failed" and exc.status == 403):
                self._auth_failed = True
                self.status.update(auth="failed")
            raise
        token = data.get("token")
        if not isinstance(token, str) or not token:
            raise ProviderError("invalid_response", "Login response had no token")
        self._token = token
        from ..sanitize import register_secret

        register_secret(token, transient=True)
        base = data.get("base_url")
        if isinstance(base, str) and base.strip().lower() in API_HOSTS:
            self._host = base.strip().lower()
        user = data.get("user") if isinstance(data.get("user"), dict) else {}
        self.status.update(
            auth="ok",
            level=str(user.get("level", ""))[:60] or None,
            vip=bool(user.get("vip")),
            api_host=self._host,
        )
        self.status.allowance(allowed=user.get("allowed_downloads"))
        return True

    def reset_credentials_state(self) -> None:
        """Explicit user action (Test connection): allow one new login attempt."""
        with self._lock:
            self._auth_failed = False
            self._token = None

    def _authed(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        logged_in = self.ensure_login(kwargs.get("should_stop"))
        try:
            return self._call(method, path, auth=logged_in, **kwargs)
        except ProviderError as exc:
            if exc.status == 401 and logged_in:
                # Expired token: log in again once; the 401 was a definite rejection.
                self._token = None
                self.ensure_login(kwargs.get("should_stop"))
                return self._call(method, path, auth=True, **kwargs)
            raise

    # ----------------------------------------------------------------- API
    def user_info(self) -> dict[str, Any]:
        with self._lock:
            if not self.ensure_login():
                raise ProviderError(
                    "not_configured", "No OpenSubtitles account is configured", sent=False
                )
            data = self._authed("GET", "/infos/user").get("data")
            if not isinstance(data, dict):
                raise ProviderError("invalid_response", "Unexpected user information response")
            self.status.allowance(
                allowed=data.get("allowed_downloads"), remaining=data.get("remaining_downloads")
            )
            self.status.update(
                level=str(data.get("level", ""))[:60] or None, vip=bool(data.get("vip"))
            )
            self.status.success()
            return data

    def languages(self) -> list[dict[str, Any]]:
        with self._lock:
            data = self._call("GET", "/infos/languages", auth=False).get("data")
            if not isinstance(data, list):
                raise ProviderError("invalid_response", "Unexpected languages response")
            self.status.success()
            return [d for d in data if isinstance(d, dict)]

    def search(
        self, params: dict[str, Any], *, should_stop: Callable[[], bool] | None = None
    ) -> dict[str, Any]:
        """``GET /subtitles`` with bounded ``Retry-After`` handling (searches are free)."""
        with self._lock:
            attempt = 0
            while True:
                try:
                    data = self._authed("GET", "/subtitles", params=params, should_stop=should_stop)
                except ProviderError as exc:
                    if exc.kind == "rate_limited" and attempt < 2:
                        delay = (
                            exc.retry_after if exc.retry_after is not None else 2.0 * (attempt + 1)
                        )
                        if delay <= MAX_RETRY_AFTER:
                            attempt += 1
                            self._sleep(delay, should_stop)
                            continue
                    if (
                        exc.kind == "unavailable"
                        and attempt < 1
                        and exc.status is None
                        and not (exc.sent)
                    ):
                        attempt += 1
                        self._sleep(2.0, should_stop)
                        continue
                    self.status.error(exc)
                    raise
                if not isinstance(data.get("data"), list):
                    exc = ProviderError("invalid_response", "Unexpected search response")
                    self.status.error(exc)
                    raise exc
                self.status.success()
                return data

    def ensure_login_before_download(self) -> bool:
        """Log in ahead of ``POST /download``.

        Login failures are reported as *not sent*: no download was requested, so
        they can never be mistaken for an authorization that used allowance.
        """
        with self._lock:
            try:
                return self.ensure_login()
            except ProviderError as exc:
                self.status.error(exc)
                raise ProviderError(
                    exc.kind,
                    f"{exc} (no download was requested)",
                    status=exc.status,
                    retry_after=exc.retry_after,
                    sent=False,
                ) from None

    def request_download(self, file_id: int) -> DownloadGrant:
        """``POST /download``: consumes one download from the allowance. Never retried."""
        if isinstance(file_id, bool) or not isinstance(file_id, int) or file_id <= 0:
            raise ProviderError("rejected", "Invalid file id", sent=False)
        logged_in = self.ensure_login_before_download()
        with self._lock:
            body = {"file_id": file_id, "sub_format": "srt"}
            try:
                try:
                    data = self._call("POST", "/download", auth=logged_in, body=body)
                except ProviderError as exc:
                    if not (exc.status == 401 and logged_in):
                        raise
                    # Expired session: a 401 is a definite rejection (nothing counted).
                    self._token = None
                    try:
                        self.ensure_login()
                    except ProviderError as login_exc:
                        raise ProviderError(
                            login_exc.kind,
                            f"{login_exc} (no download was requested)",
                            status=login_exc.status,
                            sent=False,
                        ) from None
                    data = self._call("POST", "/download", auth=True, body=body)
            except ProviderError as exc:
                self.status.error(exc)
                raise
            link = data.get("link")
            if not isinstance(link, str) or not link.startswith("https://"):
                # The request was processed; whether it counted is unknown.
                exc = ProviderError("invalid_response", "Download response had no valid link")
                self.status.error(exc)
                raise exc
            from ..sanitize import register_secret

            register_secret(link, transient=True)
            grant = DownloadGrant(
                link=link,
                file_name=safe_message(str(data.get("file_name") or ""), 255),
                requests=_int_or_none(data.get("requests")),
                remaining=_int_or_none(data.get("remaining")),
                reset_time_utc=str(data.get("reset_time_utc") or "")[:40] or None,
                message=safe_message(str(data.get("message") or ""), 300),
                authorized_at=time.time(),
            )
            self.status.allowance(remaining=grant.remaining, reset=grant.reset_time_utc)
            self.status.success()
            return grant

    def fetch(self, link: str, *, max_bytes: int) -> bytes:
        """Fetch a temporary link: approved download hosts only, no credentials sent."""
        hosts = self.config.download_hosts
        try:
            response = self.http.request(
                "GET",
                link,
                headers={"User-Agent": self.user_agent, "Accept": "*/*"},
                allowed=lambda host: host_matches(host, hosts),
                timeout=self.config.timeout_seconds * 2,
                max_bytes=max_bytes,
                max_redirects=3,
            )
        except TransportError as exc:
            kind = "blocked" if not exc.sent and "allowed" in str(exc) else "unavailable"
            if "non-public" in str(exc):
                kind = "blocked"
            raise ProviderError(kind, f"Subtitle download failed: {exc}", sent=exc.sent) from None
        if response.status == 404 or response.status == 410:
            raise ProviderError("not_found", "The download link is no longer valid", status=404)
        if not 200 <= response.status < 300:
            raise ProviderError("unavailable", f"Subtitle download failed (HTTP {response.status})")
        content_type = (response.header("content-type") or "").lower()
        if "text/html" in content_type or "application/json" in content_type:
            raise ProviderError(
                "invalid_response",
                "The download returned a web page or error instead of a subtitle",
            )
        return response.body
