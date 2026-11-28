"""Server-side configuration loaded from environment variables and secret files.

Everything security-relevant (credentials, authorized filesystem roots, the
expected NAS identity, network restrictions) is configured here and can never
be changed from the browser.
"""

from __future__ import annotations

import ipaddress
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .sanitize import register_secret

log = logging.getLogger(__name__)

DEFAULT_TRUSTED_NETWORKS = (
    "127.0.0.0/8",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "100.64.0.0/10",  # Tailscale (CGNAT range)
    "::1/128",
    "fc00::/7",  # ULA, includes the Tailscale fd7a:115c:a1e0::/48 range
    "fe80::/10",
)
DEFAULT_ALLOWED_HOSTS = ("localhost", "127.0.0.1", "::1")

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class ConfigError(Exception):
    """Raised when the server configuration is invalid."""


@dataclass(frozen=True, slots=True)
class LibraryRoot:
    """A server-authorized media root. The browser can only work inside these."""

    key: str
    kind: str  # "movie" | "tv"
    path: Path
    label: str


@dataclass(frozen=True, slots=True)
class StorageIdentity:
    """Expected identity of the media filesystem, verified via mountinfo."""

    mount_point: Path | None
    fstype: str | None
    source: str | None
    required: bool


@dataclass(frozen=True)
class AppConfig:
    data_dir: Path
    roots: tuple[LibraryRoot, ...]
    storage: StorageIdentity
    admin_username: str
    admin_password_hash: str | None = field(repr=False)
    openai_api_key: str | None = field(repr=False)
    openai_timeout_seconds: float = 120.0
    allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS
    trusted_networks: tuple[IPNetwork, ...] = ()
    cookie_secure: bool = False
    session_idle_seconds: int = 12 * 3600
    session_max_seconds: int = 7 * 86400
    max_upload_bytes: int = 5 * 1024 * 1024
    extra_models: tuple[str, ...] = ()
    mountinfo_path: Path = Path("/proc/self/mountinfo")
    storage_probe_timeout: float = 10.0
    plan_ttl_seconds: int = 3600
    port: int = 8095

    @property
    def openai_configured(self) -> bool:
        return bool(self.openai_api_key)

    @property
    def auth_configured(self) -> bool:
        return bool(self.admin_password_hash)

    def root(self, key: str) -> LibraryRoot:
        for root in self.roots:
            if root.key == key:
                return root
        raise KeyError(key)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def checkpoint_dir(self) -> Path:
        return self.data_dir / "checkpoints"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def outputs_dir(self) -> Path:
        return self.data_dir / "outputs"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def lock_path(self) -> Path:
        return self.data_dir / ".instance.lock"


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    lowered = value.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"Invalid boolean value: {value!r}")


def _number(env: Mapping[str, str], name: str, default: float, *, minimum: float) -> float:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}")
    return value


def _list(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _read_secret(env: Mapping[str, str], name: str) -> str | None:
    """Read ``NAME_FILE`` (preferred, e.g. Docker secrets) or ``NAME``."""
    file_name = env.get(f"{name}_FILE")
    if file_name:
        path = Path(file_name)
        try:
            value = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            log.warning("%s_FILE points to a missing file; %s is not configured", name, name)
            return None
        except OSError as exc:
            raise ConfigError(f"Cannot read {name}_FILE: {exc.strerror}") from exc
        return value or None
    value = (env.get(name) or "").strip()
    return value or None


def _abs_path(value: str, name: str) -> Path:
    # Deliberately avoid Path.resolve(): resolving a path on a hung CIFS mount
    # can block startup. Symlinks are checked later with bounded operations.
    path = Path(os.path.normpath(value))
    if not path.is_absolute():
        raise ConfigError(f"{name} must be an absolute path")
    return path


def load_config(env: Mapping[str, str] | None = None) -> AppConfig:
    env = os.environ if env is None else env

    data_dir = _abs_path(env.get("ST_DATA_DIR", "/app/data"), "ST_DATA_DIR")

    roots: list[LibraryRoot] = []
    movies = env.get("ST_MOVIES_ROOT")
    tv = env.get("ST_TV_ROOT")
    if movies:
        roots.append(LibraryRoot("movies", "movie", _abs_path(movies, "ST_MOVIES_ROOT"), "Movies"))
    if tv:
        roots.append(LibraryRoot("tv", "tv", _abs_path(tv, "ST_TV_ROOT"), "TV Shows"))
    for first in roots:
        for second in roots:
            if first is not second and (
                first.path == second.path or first.path.is_relative_to(second.path)
            ):
                raise ConfigError("Library roots must not overlap")
        if data_dir == first.path or data_dir.is_relative_to(first.path):
            raise ConfigError("ST_DATA_DIR must not be inside a media library root")

    mount_raw = env.get("ST_NAS_MOUNT_POINT")
    mount_point = _abs_path(mount_raw, "ST_NAS_MOUNT_POINT") if mount_raw else None
    storage = StorageIdentity(
        mount_point=mount_point,
        fstype=(env.get("ST_NAS_EXPECTED_FSTYPE") or ("cifs" if mount_point else None)),
        source=env.get("ST_NAS_EXPECTED_SOURCE") or None,
        required=_bool(env.get("ST_REQUIRE_STORAGE_VERIFICATION"), True),
    )
    if mount_point is not None:
        for root in roots:
            if not (root.path == mount_point or root.path.is_relative_to(mount_point)):
                raise ConfigError(f"Library root {root.path} is not under ST_NAS_MOUNT_POINT")
        if storage.required and not storage.source:
            raise ConfigError("ST_NAS_EXPECTED_SOURCE is required when verification is enabled")

    networks_raw = env.get("ST_TRUSTED_NETWORKS")
    network_specs = _list(networks_raw) if networks_raw else DEFAULT_TRUSTED_NETWORKS
    try:
        networks = tuple(ipaddress.ip_network(spec, strict=False) for spec in network_specs)
    except ValueError as exc:
        raise ConfigError(f"Invalid ST_TRUSTED_NETWORKS entry: {exc}") from exc

    hosts = _list(env.get("ST_ALLOWED_HOSTS")) or DEFAULT_ALLOWED_HOSTS

    api_key = _read_secret(env, "OPENAI_API_KEY")
    password_hash = _read_secret(env, "ST_ADMIN_PASSWORD_HASH")
    register_secret(api_key)
    register_secret(password_hash)

    return AppConfig(
        data_dir=data_dir,
        roots=tuple(roots),
        storage=storage,
        admin_username=(env.get("ST_ADMIN_USERNAME") or "admin").strip(),
        admin_password_hash=password_hash,
        openai_api_key=api_key,
        openai_timeout_seconds=_number(env, "ST_OPENAI_TIMEOUT_SECONDS", 120.0, minimum=5),
        allowed_hosts=tuple(h.lower() for h in hosts),
        trusted_networks=networks,
        cookie_secure=_bool(env.get("ST_COOKIE_SECURE"), False),
        session_idle_seconds=int(_number(env, "ST_SESSION_IDLE_HOURS", 12, minimum=0.1) * 3600),
        session_max_seconds=int(_number(env, "ST_SESSION_MAX_DAYS", 7, minimum=0.01) * 86400),
        max_upload_bytes=int(_number(env, "ST_MAX_UPLOAD_MB", 5, minimum=0.01) * 1024 * 1024),
        extra_models=_list(env.get("ST_EXTRA_MODELS")),
        mountinfo_path=Path(env.get("ST_MOUNTINFO_PATH", "/proc/self/mountinfo")),
        storage_probe_timeout=_number(env, "ST_STORAGE_PROBE_TIMEOUT_SECONDS", 10.0, minimum=1),
        plan_ttl_seconds=int(_number(env, "ST_PLAN_TTL_MINUTES", 60, minimum=1) * 60),
        port=int(_number(env, "ST_PORT", 8095, minimum=1)),
    )
