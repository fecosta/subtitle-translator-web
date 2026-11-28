"""Pure-ASGI security middleware applied to every request."""

from __future__ import annotations

import ipaddress
import json
from typing import Any

from ..config import AppConfig

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'none'"
)
SECURITY_HEADERS = [
    (b"content-security-policy", CSP.encode()),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
    (b"cross-origin-opener-policy", b"same-origin"),
    (b"cross-origin-resource-policy", b"same-origin"),
]
JSON_LIMIT = 1024 * 1024
BODY_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def host_name(host_header: str | None) -> str | None:
    if not host_header:
        return None
    host = host_header.strip().lower()
    if host.startswith("["):
        end = host.find("]")
        return host[1:end] if end > 0 else None
    if host.count(":") == 1:
        host = host.split(":", 1)[0]
    return host or None


class _BodyTooLarge(Exception):
    pass


async def _send_json(send: Any, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
                *SECURITY_HEADERS,
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class SecurityMiddleware:
    def __init__(self, app: Any, config: AppConfig) -> None:
        self.app = app
        self.config = config
        self.any_host = "*" in config.allowed_hosts

    def _trusted(self, client: Any) -> bool:
        if not self.config.trusted_networks:
            return True
        if not client:
            return False
        try:
            address = ipaddress.ip_address(client[0])
        except ValueError:
            return False
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        return any(address in network for network in self.config.trusted_networks)

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path: str = scope.get("path", "")
        method: str = scope.get("method", "GET")
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}

        if not self._trusted(scope.get("client")):
            await _send_json(send, 403, "Access is restricted to the local network and tailnet")
            return
        if path != "/healthz" and not self.any_host:
            host = host_name(headers.get("host"))
            if host is None or host not in self.config.allowed_hosts:
                await _send_json(send, 400, "Host not allowed")
                return

        limit = self.config.max_upload_bytes + 64 * 1024 if path == "/api/uploads" else JSON_LIMIT
        if method in BODY_METHODS:
            length = headers.get("content-length")
            if length is None:
                if "chunked" in headers.get("transfer-encoding", "").lower():
                    await _send_json(send, 411, "Content-Length is required")
                    return
            else:
                try:
                    declared = int(length)
                except ValueError:
                    await _send_json(send, 400, "Invalid Content-Length")
                    return
                if declared > limit:
                    await _send_json(send, 413, "Request body is too large")
                    return

        received = 0

        async def limited_receive() -> dict:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _BodyTooLarge
            return message

        is_api = path.startswith("/api") or path == "/" or path.endswith(".html")
        is_static = path.startswith("/static/")
        started = False

        async def secured_send(message: dict) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                extra = list(SECURITY_HEADERS)
                if is_api:
                    extra.append((b"cache-control", b"no-store"))
                elif is_static:
                    # Revalidate (cheap 304s) so an update never runs stale JS.
                    extra.append((b"cache-control", b"no-cache"))
                existing = {k.lower() for k, _ in message.get("headers", [])}
                message["headers"] = list(message.get("headers", [])) + [
                    (k, v) for k, v in extra if k not in existing
                ]
            await send(message)

        try:
            await self.app(scope, limited_receive, secured_send)
        except _BodyTooLarge:
            if not started:
                await _send_json(send, 413, "Request body is too large")
