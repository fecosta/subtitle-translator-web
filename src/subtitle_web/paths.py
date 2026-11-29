"""Canonical path validation for server-authorized roots.

The browser never sends absolute paths. It references media by library key
plus a relative path, and every relative path is validated component by
component: no absolute paths, no ``..``, no NUL bytes, and no symlinks
anywhere between the authorized root and the target.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path, PurePosixPath


class PathRejected(ValueError):
    """Raised when a path is outside the authorized roots or otherwise unsafe."""


def validate_relative(rel: str) -> PurePosixPath:
    if not isinstance(rel, str):
        raise PathRejected("Path must be a string")
    if "\x00" in rel or "\\" in rel:
        raise PathRejected("Path contains forbidden characters")
    if len(rel) > 4096:
        raise PathRejected("Path is too long")
    pure = PurePosixPath(rel)
    if pure.is_absolute():
        raise PathRejected("Absolute paths are not accepted")
    for part in pure.parts:
        if part in ("..", "."):
            raise PathRejected("Relative path traversal is not accepted")
    return pure


def is_within(path: Path, root: Path) -> bool:
    """Lexical containment check (no filesystem access)."""
    path = Path(os.path.normpath(path))
    root = Path(os.path.normpath(root))
    return path == root or path.is_relative_to(root)


def safe_join(root: Path, rel: str, *, must_exist: bool = True) -> Path:
    """Join ``rel`` onto ``root`` rejecting traversal and symlinks at every level.

    When ``must_exist`` is false the final component may be missing (used for
    destination files), but every existing component is still checked.
    """
    pure = validate_relative(rel)
    try:
        root_stat = os.lstat(root)
    except OSError as exc:
        raise PathRejected(f"Library root is unavailable: {exc.strerror}") from exc
    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        raise PathRejected("Library root must be a real directory")

    current = Path(root)
    parts = pure.parts
    for index, part in enumerate(parts):
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            if not must_exist and index == len(parts) - 1:
                break
            raise PathRejected("Path does not exist") from None
        except OSError as exc:
            raise PathRejected(f"Path is not accessible: {exc.strerror}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise PathRejected("Symbolic links are not followed")
    real_root = os.path.realpath(root)
    real_target = os.path.realpath(current)
    if os.path.commonpath([real_root, real_target]) != real_root:
        raise PathRejected("Path escapes the authorized root")
    return current


DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def open_dir_nofollow(root: Path, rel: str) -> int:
    """Open ``root/rel`` as a directory file descriptor, one component at a time.

    Each component is opened relative to its parent's descriptor with
    ``O_NOFOLLOW``, so a directory swapped for a symlink at any level after
    validation cannot redirect the result outside ``root``. Raises
    ``PathRejected`` for symlinks and non-directories, ``OSError`` otherwise.
    """
    pure = validate_relative(rel) if rel else PurePosixPath()
    try:
        fd = os.open(root, DIR_FLAGS)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise PathRejected("Library root must be a real directory") from None
        raise
    try:
        for part in pure.parts:
            try:
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise PathRejected("Symbolic links are not followed") from None
                raise
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def relative_to_root(path: Path, root: Path) -> str:
    """Return ``path`` relative to ``root`` as a POSIX string, or raise."""
    if not is_within(path, root):
        raise PathRejected("Path is outside the authorized root")
    rel = Path(os.path.normpath(path)).relative_to(Path(os.path.normpath(root)))
    return rel.as_posix() if str(rel) != "." else ""


def assert_regular_file(path: Path) -> os.stat_result:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise PathRejected("Symbolic links are not followed")
    if not stat.S_ISREG(st.st_mode):
        raise PathRejected("Not a regular file")
    return st
