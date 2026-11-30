"""The OpenSubtitles "moviehash" of a video file.

Algorithm (the one OpenSubtitles has always published for its hash): start
from the file size, add every 64-bit little-endian word of the first 64 KiB
and of the last 64 KiB, keep the low 64 bits, and format as 16 lowercase hex
digits. Only 128 KiB are read, whatever the file size; nothing is uploaded.

Files smaller than 128 KiB have no defined hash here (reference
implementations reject them), so ``MoviehashUnavailable`` is raised and the
search uses the other identifiers instead.
"""

from __future__ import annotations

import os
import stat
import struct
from pathlib import Path

CHUNK = 64 * 1024
MASK = 0xFFFFFFFFFFFFFFFF


class MoviehashUnavailable(Exception):
    pass


def moviehash_of_chunks(size: int, head: bytes, tail: bytes) -> str:
    if len(head) != CHUNK or len(tail) != CHUNK:
        raise MoviehashUnavailable("Could not read both 64 KiB blocks")
    value = size & MASK
    for chunk in (head, tail):
        for (word,) in struct.iter_unpack("<Q", chunk):
            value = (value + word) & MASK
    return f"{value:016x}"


def moviehash(path: Path) -> str:
    """Hash ``path`` (never following a symlink) with two bounded reads."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise MoviehashUnavailable("Not a regular file")
        size = st.st_size
        if size < 2 * CHUNK:
            raise MoviehashUnavailable("File is smaller than 128 KiB")
        head = os.pread(fd, CHUNK, 0)
        tail = os.pread(fd, CHUNK, size - CHUNK)
    finally:
        os.close(fd)
    return moviehash_of_chunks(size, head, tail)
