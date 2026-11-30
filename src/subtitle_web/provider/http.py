"""A small, defensive HTTPS client for the subtitle provider.

Why not a general HTTP library: every request made here goes to a host chosen
by server-side configuration or returned by the provider, so the client
enforces, for every request *and every redirect*:

* HTTPS on port 443 only, no credentials in the URL, a host accepted by the
  caller's allowlist;
* DNS resolution checked before connecting: every address must be a public
  (global unicast) address, so a provider link or a redirect can never reach
  localhost, the LAN, the tailnet or link-local metadata services;
* the connection goes to the address that was checked (no second lookup that
  a rebinding DNS server could answer differently), with certificate
  verification against the host name;
* bounded response size and total duration; no proxies, cookies or caches;
* errors never include the request path or query (temporary download links
  are credentials).

Whether a request may have reached the server is reported on errors
(``TransportError.sent``), which the quota logic uses to tell "not sent"
from "outcome unknown".
"""

from __future__ import annotations

import contextlib
import http.client
import ipaddress
import socket
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

Resolver = Callable[[str, int], list[str]]


class TransportError(Exception):
    """A request failed below HTTP. ``sent``: the request may have been processed."""

    def __init__(self, message: str, *, sent: bool, timeout: bool = False) -> None:
        super().__init__(message)
        self.sent = sent
        self.timeout = timeout


class BlockedDestination(TransportError):
    """The URL or its resolved address is not an allowed destination (never sent)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, sent=False)


class ResponseTooLarge(TransportError):
    def __init__(self, limit: int) -> None:
        super().__init__(f"Response exceeds the {limit // 1024} KiB limit", sent=True)


@dataclass(slots=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes
    host: str
    redirects: int = 0

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())


@dataclass(frozen=True, slots=True)
class Target:
    host: str
    port: int
    path: str  # path + query (never logged)
    address: str


Opener = Callable[[Target, str, dict[str, str], bytes | None, float, int], HttpResponse]


def default_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


def is_public_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_global
        and not ip.is_multicast
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def host_matches(host: str, suffixes: tuple[str, ...]) -> bool:
    """``host`` equals one of ``suffixes`` or is a subdomain of one."""
    host = host.lower().rstrip(".")
    return any(host == s or host.endswith("." + s) for s in suffixes)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to a pre-resolved address, verifying the certificate for ``host``."""

    def __init__(self, host: str, address: str, *, timeout: float, context: ssl.SSLContext):
        super().__init__(host, 443, timeout=timeout, context=context)
        self._address = address
        self._ctx = context

    def connect(self) -> None:  # pragma: no cover - exercised against real servers only
        sock = socket.create_connection((self._address, 443), timeout=self.timeout)
        # Handshake after ``self.sock`` is set, so the deadline watchdog can cut a
        # slow handshake too (the certificate is still verified by do_handshake).
        self.sock = self._ctx.wrap_socket(
            sock, server_hostname=self.host, do_handshake_on_connect=False
        )
        self.sock.do_handshake()


def network_opener(
    target: Target,
    method: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
    max_bytes: int,
) -> HttpResponse:
    """One HTTPS exchange, bounded by ``timeout`` from start to end.

    The socket timeout bounds each blocking call; a watchdog also shuts the
    socket down when the overall deadline passes, so a peer trickling headers or
    body bytes cannot hold the single worker. A body cut short by the watchdog
    is never returned as complete.
    """
    context = ssl.create_default_context()
    conn = _PinnedHTTPSConnection(target.host, target.address, timeout=timeout, context=context)
    expired = threading.Event()

    def abort() -> None:
        expired.set()
        sock = conn.sock
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    watchdog = threading.Timer(timeout, abort)
    watchdog.daemon = True
    watchdog.start()
    sent = False
    try:
        conn.connect()
        if expired.is_set():
            # The deadline passed while connecting: nothing was sent.
            raise TransportError("Connection took too long", sent=False, timeout=True)
        # From the first byte on, the server may have received the request.
        sent = True
        conn.request(method, target.path, body=body, headers=headers)
        response = conn.getresponse()
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = response.read1(64 * 1024)
            if expired.is_set():
                raise TransportError("Response took too long", sent=True, timeout=True)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ResponseTooLarge(max_bytes)
            chunks.append(chunk)
        return HttpResponse(
            status=response.status,
            headers={k.lower(): v for k, v in response.getheaders()},
            body=b"".join(chunks),
            host=target.host,
        )
    except TransportError:
        raise
    except Exception as exc:
        if expired.is_set() or isinstance(exc, TimeoutError):
            raise TransportError("Request timed out", sent=sent, timeout=True) from exc
        if isinstance(exc, ssl.SSLError):
            raise TransportError(
                f"TLS error: {exc.reason or 'handshake failed'}", sent=sent
            ) from exc
        if isinstance(exc, (OSError, http.client.HTTPException)):
            raise TransportError(f"Connection failed: {type(exc).__name__}", sent=sent) from exc
        raise
    finally:
        watchdog.cancel()
        conn.close()


@dataclass
class SafeHttp:
    resolver: Resolver = default_resolver
    opener: Opener = network_opener
    sleep: Callable[[float], None] = time.sleep
    requests: list[tuple[str, str]] = field(default_factory=list)  # (method, host) for tests

    def _target(self, url: str, allowed: Callable[[str], bool]) -> Target:
        parts = urlsplit(url)
        if parts.scheme != "https":
            raise BlockedDestination("Only HTTPS destinations are allowed")
        if parts.username or parts.password:
            raise BlockedDestination("Credentials in URLs are not allowed")
        host = (parts.hostname or "").lower().rstrip(".")
        try:
            port = parts.port or 443
        except ValueError:
            raise BlockedDestination("Invalid port") from None
        if port != 443:
            raise BlockedDestination("Only port 443 is allowed")
        if not host or not allowed(host):
            raise BlockedDestination(f"Destination host is not allowed: {host or '(none)'}")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise BlockedDestination("IP address destinations are not allowed")
        try:
            addresses = self.resolver(host, 443)
        except (OSError, UnicodeError) as exc:
            raise TransportError(f"Could not resolve {host}", sent=False) from exc
        if not addresses:
            raise TransportError(f"Could not resolve {host}", sent=False)
        if not all(is_public_address(a) for a in addresses):
            raise BlockedDestination(f"{host} resolves to a non-public address")
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        return Target(host=host, port=443, path=path, address=addresses[0])

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        allowed: Callable[[str], bool],
        body: bytes | None = None,
        timeout: float = 20.0,
        max_bytes: int = 2 * 1024 * 1024,
        max_redirects: int = 0,
        keep_headers_on_redirect: Callable[[str], bool] | None = None,
    ) -> HttpResponse:
        """One request; redirects (GET only) are followed with full re-validation.

        Headers are dropped on a redirect unless ``keep_headers_on_redirect``
        accepts the new host (credentials never follow to another host).
        """
        deadline = time.monotonic() + timeout
        current = url
        current_headers = dict(headers)
        for hop in range(max_redirects + 1):
            target = self._target(current, allowed)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TransportError("Request timed out", sent=hop > 0, timeout=True)
            self.requests.append((method, target.host))
            response = self.opener(target, method, current_headers, body, remaining, max_bytes)
            if response.status in (301, 302, 303, 307, 308) and method == "GET":
                location = response.header("location")
                if not location or hop >= max_redirects:
                    raise TransportError("Too many or invalid redirects", sent=True)
                current = urljoin(current, location)
                new_host = (urlsplit(current).hostname or "").lower()
                if new_host != target.host and not (
                    keep_headers_on_redirect and keep_headers_on_redirect(new_host)
                ):
                    current_headers = {
                        k: v for k, v in current_headers.items() if k.lower() == "user-agent"
                    }
                continue
            response.redirects = hop
            return response
        raise TransportError("Too many redirects", sent=True)  # pragma: no cover
