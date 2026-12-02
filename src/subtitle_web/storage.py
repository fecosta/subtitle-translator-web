"""Media storage identity verification and safe, no-clobber file publication.

A directory existing inside the container is not proof that the NAS is
mounted: if the host CIFS mount was missing when the container started,
Docker binds the empty local directory instead. Verification therefore uses
``/proc/self/mountinfo`` to require that the configured mount point is a
mount of the expected filesystem type and source, and that every library root
and every destination directory lives on that same device. All filesystem
probes run with a timeout because a hung CIFS server blocks ``stat()``.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import logging
import os
import stat
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from .config import AppConfig, LibraryRoot
from .paths import DIR_FLAGS, PathRejected, is_within, open_dir_nofollow, relative_to_root

log = logging.getLogger(__name__)

T = TypeVar("T")


class StorageUnavailable(Exception):
    """Media storage identity or availability could not be established."""


class StorageTimeout(StorageUnavailable):
    """A storage probe did not complete within its time bound."""


class OutputExists(Exception):
    """The destination already exists; nothing was overwritten."""


# ---------------------------------------------------------------------------
# Bounded filesystem calls
# ---------------------------------------------------------------------------

_probe_threads: dict[str, threading.Thread] = {}
_probe_lock = threading.Lock()


def run_bounded(key: str, fn: Callable[[], T], timeout: float) -> T:
    """Run ``fn`` in a daemon thread and give up after ``timeout`` seconds.

    If a previous probe with the same key is still blocked (for example on a
    hung CIFS server), fail immediately instead of piling up blocked threads.
    """
    with _probe_lock:
        previous = _probe_threads.get(key)
        if previous is not None and previous.is_alive():
            raise StorageTimeout(
                "A previous storage check is still blocked; storage is unresponsive"
            )

    result: dict[str, Any] = {}

    def target() -> None:
        try:
            result["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised in caller thread
            result["error"] = exc

    thread = threading.Thread(target=target, name=f"storage-probe-{key}", daemon=True)
    with _probe_lock:
        _probe_threads[key] = thread
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise StorageTimeout(f"Storage did not respond within {timeout:.0f}s")
    with _probe_lock:
        if _probe_threads.get(key) is thread:
            del _probe_threads[key]
    if "error" in result:
        raise result["error"]
    return result["value"]


# ---------------------------------------------------------------------------
# mountinfo parsing
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MountEntry:
    mount_id: int
    parent_id: int
    device: str  # "major:minor"
    root: str
    mount_point: str
    fstype: str
    source: str


def _unescape(value: str) -> str:
    # mountinfo escapes space, tab, newline and backslash as \ooo octal.
    out: list[str] = []
    i = 0
    while i < len(value):
        if value[i] == "\\" and i + 4 <= len(value) and value[i + 1 : i + 4].isdigit():
            out.append(chr(int(value[i + 1 : i + 4], 8)))
            i += 4
        else:
            out.append(value[i])
            i += 1
    return "".join(out)


def parse_mountinfo(text: str) -> list[MountEntry]:
    entries: list[MountEntry] = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 10 or "-" not in fields:
            continue
        sep = fields.index("-")
        if sep < 6 or len(fields) < sep + 3:
            continue
        try:
            entries.append(
                MountEntry(
                    mount_id=int(fields[0]),
                    parent_id=int(fields[1]),
                    device=fields[2],
                    root=_unescape(fields[3]),
                    mount_point=_unescape(fields[4]),
                    fstype=fields[sep + 1],
                    source=_unescape(fields[sep + 2]),
                )
            )
        except ValueError:
            continue
    return entries


def mount_for(path: Path, entries: list[MountEntry]) -> MountEntry | None:
    """Return the mount that contains ``path`` (longest prefix; last mounted wins)."""
    best: MountEntry | None = None
    best_len = -1
    target = os.path.normpath(str(path))
    for entry in entries:
        point = os.path.normpath(entry.mount_point)
        if target == point or target.startswith(point.rstrip("/") + "/") or point == "/":
            length = len(point) if point != "/" else 0
            if length >= best_len:
                best, best_len = entry, length
    return best


def _device_string(st_dev: int) -> str:
    return f"{os.major(st_dev)}:{os.minor(st_dev)}"


# ---------------------------------------------------------------------------
# Storage status
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class RootStatus:
    key: str
    label: str
    kind: str
    path: str
    available: bool
    readable: bool
    writable: bool
    error: str | None = None


@dataclass(slots=True)
class StorageStatus:
    state: str  # ok | disabled | not_configured | unavailable | mismatch | timeout
    ok: bool
    message: str
    checked_at: float
    mount_point: str | None = None
    expected_fstype: str | None = None
    expected_source: str | None = None
    actual_fstype: str | None = None
    actual_source: str | None = None
    device: str | None = None
    roots: list[RootStatus] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class StorageMonitor:
    """Verifies media storage identity; caches results briefly."""

    CACHE_SECONDS = 5.0

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        # Serializes uncached checks: run_bounded fails fast when a probe with the
        # same key is still running, so two overlapping checks (worker + status
        # polling) would otherwise make one of them report the NAS as down.
        self._check_lock = threading.Lock()
        self._last: StorageStatus | None = None
        self._last_ok_device: str | None = None

    @property
    def last(self) -> StorageStatus | None:
        return self._last

    def _fresh(self) -> StorageStatus | None:
        last = self._last
        if last is not None and time.time() - last.checked_at < self.CACHE_SECONDS:
            return last
        return None

    def check(self, *, force: bool = False) -> StorageStatus:
        requested = time.time()
        with self._lock:
            if not force and (cached := self._fresh()) is not None:
                return cached
        with self._check_lock:
            with self._lock:
                last = self._last
                # A check that *started* after this call was made is as good as our own.
                if last is not None and last.checked_at >= requested:
                    return last
                if not force and (cached := self._fresh()) is not None:
                    return cached
            status = self._check_uncached()
            with self._lock:
                self._last = status
                if status.ok:
                    self._last_ok_device = status.device
        if not status.ok:
            log.warning("Media storage check failed: %s", status.message)
        return status

    def require_ok(self) -> StorageStatus:
        status = self.check(force=True)
        if not status.ok:
            raise StorageUnavailable(status.message)
        return status

    def _check_uncached(self) -> StorageStatus:
        identity = self.config.storage
        status = StorageStatus(
            state="ok",
            ok=True,
            message="",
            checked_at=time.time(),
            mount_point=str(identity.mount_point) if identity.mount_point else None,
            expected_fstype=identity.fstype,
            expected_source=identity.source,
        )

        if identity.mount_point is None:
            if identity.required:
                status.state, status.ok = "not_configured", False
                status.message = (
                    "Media storage identity is not configured (ST_NAS_MOUNT_POINT); "
                    "library operations are disabled."
                )
            else:
                status.state = "disabled"
                status.message = "Storage identity verification is disabled (development mode)."
            self._check_roots(status, expected_device=None)
            if status.ok and any(not root.available for root in status.roots):
                status.ok = False
                status.state = "unavailable"
                status.message = "One or more library roots are unavailable."
            return status

        timeout = self.config.storage_probe_timeout
        try:
            text = run_bounded(
                "mountinfo",
                lambda: self.config.mountinfo_path.read_text(encoding="utf-8"),
                timeout,
            )
        except (OSError, StorageUnavailable) as exc:
            status.state, status.ok = "unavailable", False
            status.message = f"Cannot read mount table: {exc}"
            return status

        entries = parse_mountinfo(text)
        entry = mount_for(identity.mount_point, entries)
        if entry is None or os.path.normpath(entry.mount_point) != os.path.normpath(
            str(identity.mount_point)
        ):
            status.state, status.ok = "mismatch", False
            found = f"{entry.fstype} at {entry.mount_point}" if entry else "nothing"
            status.message = (
                f"{identity.mount_point} is not a mount point (found {found}). "
                "The NAS was probably not mounted when the container started."
            )
            if entry:
                status.actual_fstype, status.actual_source = entry.fstype, entry.source
            return status

        status.actual_fstype, status.actual_source = entry.fstype, entry.source
        status.device = entry.device
        if identity.fstype and entry.fstype != identity.fstype:
            status.state, status.ok = "mismatch", False
            status.message = (
                f"{identity.mount_point} is {entry.fstype}, expected {identity.fstype}."
            )
            return status
        if identity.source and entry.source != identity.source:
            status.state, status.ok = "mismatch", False
            status.message = (
                f"{identity.mount_point} is mounted from {entry.source}, "
                f"expected {identity.source}."
            )
            return status

        try:
            mount_stat = run_bounded("mount-stat", lambda: os.stat(identity.mount_point), timeout)
        except StorageTimeout as exc:
            status.state, status.ok = "timeout", False
            status.message = f"NAS is not responding: {exc}"
            return status
        except OSError as exc:
            status.state, status.ok = "unavailable", False
            status.message = f"NAS mount is not accessible: {exc.strerror or exc}"
            return status

        if _device_string(mount_stat.st_dev) != entry.device:
            status.state, status.ok = "mismatch", False
            status.message = (
                "Mount point device does not match the mount table (stale bind mount?). "
                "Recreate the container after the NAS is mounted on the host."
            )
            return status

        self._check_roots(status, expected_device=entry.device)
        unavailable = [root for root in status.roots if not root.available]
        if unavailable:
            status.ok = False
            status.state = (
                "timeout"
                if any("respond" in (root.error or "") for root in unavailable)
                else "unavailable"
            )
            status.message = "; ".join(f"{root.label}: {root.error}" for root in unavailable)
            return status

        status.message = (
            f"{identity.mount_point} is {entry.fstype} from {entry.source}; all library roots "
            "are reachable."
        )
        return status

    def _check_roots(self, status: StorageStatus, *, expected_device: str | None) -> None:
        timeout = self.config.storage_probe_timeout
        for root in self.config.roots:
            root_status = RootStatus(
                key=root.key,
                label=root.label,
                kind=root.kind,
                path=str(root.path),
                available=False,
                readable=False,
                writable=False,
            )
            try:
                st = run_bounded(f"root-{root.key}", lambda r=root: os.lstat(r.path), timeout)
            except StorageTimeout as exc:
                root_status.error = f"did not respond ({exc})"
            except FileNotFoundError:
                root_status.error = "directory does not exist"
            except OSError as exc:
                root_status.error = exc.strerror or str(exc)
            else:
                if stat.S_ISLNK(st.st_mode):
                    root_status.error = "library root must not be a symlink"
                elif not stat.S_ISDIR(st.st_mode):
                    root_status.error = "library root is not a directory"
                elif expected_device is not None and _device_string(st.st_dev) != expected_device:
                    root_status.error = "library root is not on the verified NAS filesystem"
                else:
                    root_status.available = True
                    root_status.readable = os.access(root.path, os.R_OK | os.X_OK)
                    root_status.writable = os.access(root.path, os.W_OK)
                    if not root_status.readable:
                        root_status.available = False
                        root_status.error = "library root is not readable"
            status.roots.append(root_status)

    def root_for(self, path: Path) -> LibraryRoot | None:
        for root in self.config.roots:
            if is_within(path, root.path):
                return root
        return None

    def _open_destination_parent(self, destination: Path) -> tuple[int, StorageStatus]:
        root = self.root_for(destination)
        if root is None:
            raise StorageUnavailable("Destination is outside every authorized library root")
        status = self.require_ok()
        rel = relative_to_root(destination.parent, root.path)
        try:
            fd = run_bounded(
                "dest-open",
                lambda: open_dir_nofollow(root.path, rel),
                self.config.storage_probe_timeout,
            )
        except PathRejected:
            raise
        except OSError as exc:
            raise StorageUnavailable(
                f"Destination directory is unavailable: {exc.strerror or exc}"
            ) from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode):
                raise PathRejected("Destination directory is not a real directory")
            if status.device is not None and _device_string(st.st_dev) != status.device:
                raise StorageUnavailable(
                    "Destination directory is not on the verified NAS filesystem"
                )
            root_status = next((r for r in status.roots if r.key == root.key), None)
            if root_status is not None and not root_status.writable:
                raise StorageUnavailable(f"{root.label} is not writable by the application user")
        except BaseException:
            os.close(fd)
            raise
        return fd, status

    def open_destination_dir(self, destination: Path) -> int:
        """Verify storage and open the destination's directory without following symlinks.

        Publishing then happens relative to this descriptor, so the file lands in
        the directory that was validated inside the library root even if a path
        component is swapped for a symlink afterwards. The caller closes it.
        """
        fd, _status = self._open_destination_parent(destination)
        return fd

    def verify_destination_dir(self, destination: Path, dir_fd: int) -> None:
        """Re-verify storage and that ``dir_fd`` is still the directory at that path.

        Called right before the final rename (fail closed).
        """
        fresh, _status = self._open_destination_parent(destination)
        try:
            now, held = os.fstat(fresh), os.fstat(dir_fd)
        finally:
            os.close(fresh)
        if (now.st_dev, now.st_ino) != (held.st_dev, held.st_ino):
            raise PathRejected("Destination directory changed while publishing")


# ---------------------------------------------------------------------------
# No-clobber publication
# ---------------------------------------------------------------------------

_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_libc = None
with contextlib.suppress(OSError):
    _libc = ctypes.CDLL(None, use_errno=True)
_renameat2 = getattr(_libc, "renameat2", None) if _libc is not None else None


class _Unsupported(Exception):
    pass


def _rename_noreplace(src: Path | str, dst: Path | str, dir_fd: int | None = None) -> None:
    if _renameat2 is None:
        raise _Unsupported("renameat2 unavailable")
    fd = _AT_FDCWD if dir_fd is None else dir_fd
    result = _renameat2(
        ctypes.c_int(fd),
        os.fsencode(src),
        ctypes.c_int(fd),
        os.fsencode(dst),
        ctypes.c_uint(_RENAME_NOREPLACE),
    )
    if result == 0:
        return
    err = ctypes.get_errno()
    if err == errno.EEXIST:
        raise FileExistsError(err, os.strerror(err), str(dst))
    if err in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP, errno.ENOTSUP):
        raise _Unsupported(os.strerror(err))
    raise OSError(err, os.strerror(err), str(dst))


def publish_no_clobber(tmp: Path, dest: Path, *, dir_fd: int | None = None) -> str:
    """Atomically move ``tmp`` to ``dest`` without ever replacing an existing file.

    Strategy (first supported wins): ``renameat2(RENAME_NOREPLACE)``, then a
    hard link, then an ``O_EXCL`` reservation followed by a rename onto the
    placeholder this call created. There is no check-then-write fallback.
    With ``dir_fd`` both files are taken to live in that directory and every
    operation is relative to it (only their names are used). Returns the
    method used.
    """
    src, dst = (tmp, dest) if dir_fd is None else (tmp.name, dest.name)
    at = {"dir_fd": dir_fd}
    pair = {"src_dir_fd": dir_fd, "dst_dir_fd": dir_fd}

    def lstat_dest() -> os.stat_result:
        return os.stat(dst, follow_symlinks=False, **at)

    try:
        _rename_noreplace(src, dst, dir_fd)
        return "renameat2"
    except FileExistsError:
        raise OutputExists(f"Destination already exists: {dest.name}") from None
    except _Unsupported:
        pass

    try:
        os.link(src, dst, follow_symlinks=False, **pair)
    except FileExistsError:
        raise OutputExists(f"Destination already exists: {dest.name}") from None
    except OSError as exc:
        if exc.errno not in (
            errno.EPERM,
            errno.EOPNOTSUPP,
            errno.ENOTSUP,
            errno.EXDEV,
            errno.EMLINK,
            errno.ENOSYS,
            errno.EACCES,
        ):
            raise
    else:
        os.unlink(src, **at)
        return "link"

    try:
        fd = os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o664, **at)
    except FileExistsError:
        raise OutputExists(f"Destination already exists: {dest.name}") from None
    placeholder = os.fstat(fd)
    os.close(fd)
    try:
        current = lstat_dest()
        if (current.st_ino, current.st_dev) != (placeholder.st_ino, placeholder.st_dev) or (
            current.st_size != 0
        ):
            raise OutputExists(f"Destination changed while being reserved: {dest.name}")
        os.replace(src, dst, **pair)
    except BaseException:
        with contextlib.suppress(OSError):
            current = lstat_dest()
            if (current.st_ino, current.st_dev) == (
                placeholder.st_ino,
                placeholder.st_dev,
            ) and current.st_size == 0:
                os.unlink(dst, **at)
        raise
    return "exclusive-reserve"


class TempJournal:
    """Records application-owned temporary files created on media storage.

    Cleanup only ever deletes paths recorded here, so a bug can never remove
    files the application did not create.
    """

    def __init__(self, db: Any) -> None:
        self.db = db

    def add(self, path: Path, job_id: int | None) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO temp_journal(path, job_id, created_at) VALUES (?, ?, ?)",
                (str(path), job_id, time.time()),
            )

    def remove(self, path: Path) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM temp_journal WHERE path = ?", (str(path),))

    def cleanup(self, *, allowed: Callable[[Path], bool], created_before: float) -> list[str]:
        """Remove leftover journaled temp files. Returns removed paths.

        Only entries created before ``created_before`` (the process start) are
        considered, so files of jobs already running in this process are never
        touched.
        """
        removed: list[str] = []
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT path FROM temp_journal WHERE created_at < ?", (created_before,)
            ).fetchall()
        for row in rows:
            path = Path(row["path"])
            if not path.name.startswith(".") or ".stweb-" not in path.name:
                self.remove(path)
                continue
            if not allowed(path):
                continue
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                self.remove(path)
                continue
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                with contextlib.suppress(OSError):
                    os.unlink(path)
                    removed.append(str(path))
            self.remove(path)
        return removed


def temp_name_for(dest: Path) -> Path:
    return dest.parent / f".{dest.name}.stweb-{uuid.uuid4().hex[:12]}.tmp"


def read_back(name: str, dir_fd: int) -> bytes:
    """Read a regular file in ``dir_fd`` without following a symlink."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as handle:
        return handle.read()


def publish_bytes(
    data: bytes,
    dest: Path,
    *,
    journal: TempJournal,
    job_id: int | None,
    dir_fd: int | None = None,
    before_publish: Callable[[Path], None] | None = None,
) -> str:
    """Write ``data`` next to ``dest`` in a journaled temp file, verify it, publish.

    Every operation is relative to ``dir_fd``, the already-validated directory
    of ``dest`` (when omitted, ``dest.parent`` is opened without following a
    symlink). ``before_publish`` is called immediately before the final rename
    (used to re-verify storage identity).
    """
    own_fd = dir_fd is None
    if own_fd:
        dir_fd = os.open(dest.parent, DIR_FLAGS)
    assert dir_fd is not None
    tmp = temp_name_for(dest)
    expected = hashlib.sha256(data).hexdigest()
    journal.add(tmp, job_id)
    try:
        fd = os.open(
            tmp.name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o664,
            dir_fd=dir_fd,
        )
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        if hashlib.sha256(read_back(tmp.name, dir_fd)).hexdigest() != expected:
            raise OSError(errno.EIO, "Temporary file content verification failed", str(tmp))
        if before_publish is not None:
            before_publish(dest)
        return publish_no_clobber(tmp, dest, dir_fd=dir_fd)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp.name, dir_fd=dir_fd)
        journal.remove(tmp)
        if own_fd:
            os.close(dir_fd)


def ensure_app_dirs(config: AppConfig) -> None:
    for directory in (
        config.data_dir,
        config.checkpoint_dir,
        config.uploads_dir,
        config.outputs_dir,
        config.tmp_dir,
        config.backups_dir,
        config.sync_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(directory, 0o700)
