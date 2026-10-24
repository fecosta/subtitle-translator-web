"""Lightweight CSRF token generation and verification."""

from __future__ import annotations

import base64
import hmac
import secrets
from typing import Annotated

from fastapi import Cookie, Form, Header, HTTPException, Request, Response
from starlette.middleware.base import BaseHTTPMiddleware


class CSRFError(Exception):
    pass


def _sign_token(token: str, secret: bytes) -> str:
    signature = hmac.new(secret, token.encode(), "sha256").hexdigest()[:16]
    return f"{token}:{signature}"


def _verify_signed(value: str, secret: bytes) -> str:
    if ":" not in value:
        raise CSRFError("Malformed CSRF cookie")
    token, signature = value.rsplit(":", 1)
    expected = hmac.new(secret, token.encode(), "sha256").hexdigest()[:16]
    if not hmac.compare_digest(signature, expected):
        raise CSRFError("Invalid CSRF signature")
    return token


def generate_csrf_token(secret: bytes) -> str:
    token = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    return _sign_token(token, secret)


def set_csrf_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key="csrf_token",
        value=token,
        httponly=False,
        samesite="strict",
        secure=False,  # localhost development
        max_age=60 * 60 * 24 * 30,
        path="/",
    )


class CSRFMiddleware(BaseHTTPMiddleware):
    """Ensure every response carries a valid CSRF cookie."""

    def __init__(self, app):
        super().__init__(app)

    async def dispatch(self, request: Request, call_next):
        secret = request.app.state.csrf_secret
        cookie = request.cookies.get("csrf_token")
        valid = False
        if cookie:
            try:
                _verify_signed(cookie, secret)
                valid = True
            except CSRFError:
                valid = False

        if not valid:
            cookie = generate_csrf_token(secret)

        request.state.csrf_token = cookie
        response = await call_next(request)
        if response.headers.get("set-cookie") is None:
            set_csrf_cookie(response, cookie)
        return response


async def get_csrf_token(request: Request) -> str:
    return request.state.csrf_token


async def require_csrf_token(
    request: Request,
    x_csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
    form_csrf_token: Annotated[str | None, Form(alias="csrf_token")] = None,
) -> str:
    expected = request.state.csrf_token
    submitted = x_csrf_token or form_csrf_token
    if not submitted:
        raise HTTPException(status_code=403, detail="CSRF token missing")
    if not hmac.compare_digest(expected, submitted):
        raise HTTPException(status_code=403, detail="CSRF token mismatch")
    return submitted
