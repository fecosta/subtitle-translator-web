"""Redaction helpers so secrets never reach logs, job events, or API responses."""

from __future__ import annotations

import logging
import re
import threading
from collections import OrderedDict

_OPENAI_KEY_RE = re.compile(r"sk-[A-Za-z0-9_\-*]{4,}")
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9_\-.=]+")
_MAX_MESSAGE = 2000

# Configured credentials: few, registered once at startup, kept for the process.
_registered: set[str] = set()
# Short-lived values (session tokens, download links): most recent ones only, so a
# long-running process does not accumulate them. Older values have expired.
MAX_TRANSIENT = 256
_transient: OrderedDict[str, None] = OrderedDict()
_lock = threading.Lock()


def register_secret(value: str | None, *, transient: bool = False) -> None:
    """Remember a secret value so it is redacted verbatim wherever it appears."""
    if not value or len(value) < 8:
        return
    with _lock:
        if not transient:
            _registered.add(value)
            return
        _transient[value] = None
        _transient.move_to_end(value)
        while len(_transient) > MAX_TRANSIENT:
            _transient.popitem(last=False)


def registered_count() -> int:
    with _lock:
        return len(_registered) + len(_transient)


def redact(text: str) -> str:
    """Remove API keys, bearer tokens and registered secrets from ``text``."""
    if not text:
        return text
    with _lock:
        secrets = sorted(_registered.union(_transient), key=len, reverse=True)
    for secret in secrets:
        text = text.replace(secret, "[redacted]")
    text = _OPENAI_KEY_RE.sub("sk-[redacted]", text)
    text = _BEARER_RE.sub(r"\1[redacted]", text)
    return text


def safe_message(text: str, limit: int = _MAX_MESSAGE) -> str:
    text = redact(str(text))
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def safe_error(exc: BaseException) -> str:
    """Return a sanitized, bounded, human-readable description of an exception."""
    message = str(exc).strip()
    name = type(exc).__name__
    if not message:
        return name
    return safe_message(message)


class RedactingFormatter(logging.Formatter):
    """Log formatter that redacts secrets from the message and any traceback."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def install_log_redaction() -> None:
    """Apply redaction to every handler on the root logger."""
    for handler in logging.getLogger().handlers:
        current = handler.formatter
        handler.setFormatter(
            RedactingFormatter(
                current._fmt if current else None,  # noqa: SLF001 - reuse the configured format
                current.datefmt if current else None,
            )
        )
