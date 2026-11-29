"""Single-administrator authentication: scrypt password hashes and server-side sessions."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass

from .db import Database

_SCRYPT_N = 2**15
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_MAXMEM = 64 * 1024 * 1024
_HASH_PREFIX = "scrypt"

SESSION_COOKIE = "st_session"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    """Return ``scrypt:N:r:p:salt:hash`` (no ``$`` so it is safe in Compose files)."""
    if len(password) < 10:
        raise ValueError("Password must be at least 10 characters long")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=32,
    )
    return f"{_HASH_PREFIX}:{_SCRYPT_N}:{_SCRYPT_R}:{_SCRYPT_P}:{_b64(salt)}:{_b64(digest)}"


def verify_password(password: str, encoded: str | None) -> bool:
    if not encoded:
        # Burn comparable time so a missing configuration is not observable.
        hashlib.scrypt(
            b"x",
            salt=b"0" * 16,
            n=_SCRYPT_N,
            r=_SCRYPT_R,
            p=_SCRYPT_P,
            maxmem=_SCRYPT_MAXMEM,
            dklen=32,
        )
        return False
    try:
        prefix, n, r, p, salt, digest = encoded.split(":")
        if prefix != _HASH_PREFIX:
            return False
        n_i, r_i, p_i = int(n), int(r), int(p)
        if n_i > 2**20 or r_i > 32 or p_i > 16:
            return False
        expected = _unb64(digest)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=_unb64(salt),
            n=n_i,
            r=r_i,
            p=p_i,
            maxmem=max(_SCRYPT_MAXMEM, 256 * n_i * r_i),
            dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Session:
    token_hash: str
    csrf_token: str
    created_at: float
    last_seen: float


class SessionStore:
    def __init__(self, db: Database, *, idle_seconds: int, max_seconds: int) -> None:
        self.db = db
        self.idle_seconds = idle_seconds
        self.max_seconds = max_seconds

    def create(self) -> tuple[str, Session]:
        token = secrets.token_urlsafe(32)
        session = Session(
            token_hash=_token_hash(token),
            csrf_token=secrets.token_urlsafe(32),
            created_at=time.time(),
            last_seen=time.time(),
        )
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO sessions(token_hash, csrf_token, created_at, last_seen) "
                "VALUES (?, ?, ?, ?)",
                (session.token_hash, session.csrf_token, session.created_at, session.last_seen),
            )
            # Opportunistic cleanup of expired sessions.
            cutoff = time.time() - self.max_seconds
            conn.execute("DELETE FROM sessions WHERE created_at < ?", (cutoff,))
        return token, session

    def get(self, token: str | None) -> Session | None:
        if not token or len(token) > 200:
            return None
        token_hash = _token_hash(token)
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE token_hash = ?", (token_hash,)
            ).fetchone()
        if row is None:
            return None
        current = time.time()
        if current - row["created_at"] > self.max_seconds or (
            current - row["last_seen"] > self.idle_seconds
        ):
            self.delete(token)
            return None
        if current - row["last_seen"] > 60:
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE sessions SET last_seen = ? WHERE token_hash = ?",
                    (current, token_hash),
                )
        return Session(row["token_hash"], row["csrf_token"], row["created_at"], current)

    def delete(self, token: str | None) -> None:
        if not token:
            return
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))

    def delete_all(self) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM sessions")


class LoginRateLimiter:
    """In-memory sliding-window limiter for failed logins (per client and global)."""

    def __init__(
        self,
        *,
        per_client: int = 5,
        global_limit: int = 30,
        window_seconds: float = 900.0,
    ) -> None:
        self.per_client = per_client
        self.global_limit = global_limit
        self.window = window_seconds
        self._clients: dict[str, deque[float]] = {}
        self._global: deque[float] = deque()
        self._lock = threading.Lock()

    def _trim(self, queue: deque[float], current: float) -> None:
        while queue and current - queue[0] > self.window:
            queue.popleft()

    def _wait_locked(self, client: str, current: float) -> float:
        self._trim(self._global, current)
        queue = self._clients.get(client)
        waits = [0.0]
        if queue is not None:
            self._trim(queue, current)
            if len(queue) >= self.per_client:
                waits.append(self.window - (current - queue[0]))
        if len(self._global) >= self.global_limit:
            waits.append(self.window - (current - self._global[0]))
        return max(waits)

    def retry_after(self, client: str) -> float:
        """Seconds until ``client`` may try again; 0 when allowed."""
        with self._lock:
            return self._wait_locked(client, time.monotonic())

    def acquire(self, client: str) -> tuple[float, float | None]:
        """Atomically check the limits and reserve one attempt.

        Returns ``(wait, None)`` when refused, or ``(0, stamp)`` with the attempt
        already counted as a failure, so concurrent requests cannot all pass the
        check while the password hash is being verified. Call ``release`` with
        the stamp when the attempt succeeds.
        """
        current = time.monotonic()
        with self._lock:
            wait = self._wait_locked(client, current)
            if wait > 0:
                return wait, None
            if len(self._clients) > 10_000:
                self._clients.clear()
            self._clients.setdefault(client, deque()).append(current)
            self._global.append(current)
            return 0.0, current

    def release(self, client: str, stamp: float) -> None:
        """A successful attempt: forget the client's failures and its reservation."""
        with self._lock:
            self._clients.pop(client, None)
            with contextlib.suppress(ValueError):
                self._global.remove(stamp)
