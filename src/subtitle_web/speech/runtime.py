"""The application's side of the speech worker (v1.4.1): extraction and the spool protocol.

Audio samples are cut by the application, which already opens library videos
safely (``engine.autosync.open_media``: no symlinks, a descriptor handed to
ffmpeg through the ``fd`` protocol). Each sample is one ffmpeg run that seeks
to the window (``-ss`` before the input), decodes only the selected audio
stream for 30 s and writes 16 kHz mono PCM WAV. The same resampling filter
as the analysis's full decode (``aresample=async=1:first_pts=0``) keeps a
delayed audio stream on the video timeline, so sample time ``t`` is media
time ``window start + t``. Nothing else of the video is read.

The samples go to the speech worker (``speech/worker.py``, its own container)
through the spool directory: the request is prepared in a staging directory
next to the spool (which the worker cannot see), then renamed into
``queue/<id>`` in one step; the worker claims it by renaming it to
``work/<id>`` and writes ``done.json`` last. Everything the worker writes is
treated as untrusted input: reached through directory descriptors that never
follow symlinks, regular files only, bounded sizes, tolerant JSON.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .worker import (
    MAX_OUTPUT_BYTES,
    MODEL_NAME,
    MODEL_SHA256,
    PROTOCOL_VERSION,
    WHISPER_COMMIT,
    WHISPER_VERSION,
)

SAMPLE_RATE = 16000
MAX_WAV_BYTES = 2 * 1024 * 1024
EXTRACT_TIMEOUT_SECONDS = 120.0
HEARTBEAT_MAX_AGE = 30.0
CANCEL_GRACE_SECONDS = 15.0
_ID = re.compile(r"^[0-9a-f]{32}$")


class SpeechError(Exception):
    """Speech verification could not run (message is safe to show)."""


class SpeechStopped(SpeechError):
    """Stopped because the job was cancelled, paused or the app is shutting down."""


# ------------------------------------------------------------------ helpers


def _kill_group(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5)


def read_regular(path: Path, limit: int) -> bytes:
    """A regular file written by the worker (no symlinks, at most ``limit`` bytes)."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise SpeechError("Unexpected file in the speech spool")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise SpeechError("The speech worker's output is too large")
    return data


# --------------------------------------------------------------- extraction


def extract_window(
    media_fd: int,
    stream: int,
    start_ms: int,
    duration_ms: int,
    out: Path,
    *,
    should_stop: Callable[[], bool] = lambda: False,
    timeout: float = EXTRACT_TIMEOUT_SECONDS,
    env: dict[str, str] | None = None,
) -> int:
    """Write one audio sample (16 kHz mono WAV) of the selected stream; returns its size."""
    if stream < 0 or duration_ms <= 0:
        raise SpeechError("Invalid audio sample")
    os.lseek(media_fd, 0, os.SEEK_SET)
    args = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "1",
        "-ss",
        f"{start_ms / 1000:.3f}",
        "-protocol_whitelist",
        "fd,pipe",
        "-fd",
        str(media_fd),
        "-i",
        "fd:",
        "-map",
        f"0:a:{stream}",
        "-vn",
        "-sn",
        "-dn",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "-af",
        "aresample=async=1:first_pts=0",
        "-t",
        f"{duration_ms / 1000:.3f}",
        "-c:a",
        "pcm_s16le",
        "-fs",
        str(MAX_WAV_BYTES),
        "-f",
        "wav",
        "-y",
        str(out),
    ]
    log_path = out.with_suffix(".ffmpeg.log")
    started = time.monotonic()
    log_fd = os.open(
        log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_TRUNC, 0o600
    )
    with os.fdopen(log_fd, "wb") as log:
        try:
            proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log,
                pass_fds=(media_fd,),
                env=env,
                start_new_session=True,
            )
        except OSError as exc:
            raise SpeechError(f"ffmpeg could not start ({exc.strerror})") from exc
        try:
            while proc.poll() is None:
                if should_stop():
                    raise SpeechStopped("Stopped while cutting the audio samples")
                if time.monotonic() - started > timeout:
                    raise SpeechError(f"Cutting an audio sample took longer than {timeout:.0f} s")
                time.sleep(0.1)
        finally:
            _kill_group(proc)
            with contextlib.suppress(OSError):
                os.lseek(media_fd, 0, os.SEEK_SET)
    if proc.returncode != 0:
        tail = log_path.read_bytes()[-400:].decode("utf-8", "replace").strip()
        tail = re.sub(r"/[^\s:]+", "<path>", tail)
        raise SpeechError(f"ffmpeg could not cut the audio sample: {tail or 'unknown error'}")
    with contextlib.suppress(OSError):
        log_path.unlink()
    size = os.lstat(out).st_size
    if size <= 44:
        raise SpeechError("The audio sample is empty (past the end of the audio?)")
    return size


# ------------------------------------------------------------------ the spool

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _open_dir(name: str | Path, dir_fd: int | None = None) -> int:
    """A directory descriptor; never through a symlink in the last component."""
    return os.open(name, _DIR_FLAGS, dir_fd=dir_fd)


def _read_at(dir_fd: int, name: str, limit: int) -> bytes:
    """A regular file in a directory descriptor (no symlinks, at most ``limit`` bytes)."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise SpeechError("Unexpected file in the speech spool")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise SpeechError("The speech worker's output is too large")
    return data


def _json_at(dir_fd: int, name: str, limit: int = 256 * 1024) -> dict[str, Any] | None:
    try:
        value = json.loads(_read_at(dir_fd, name, limit).decode("utf-8", "replace"))
    except (OSError, ValueError, SpeechError):
        return None
    return value if isinstance(value, dict) else None


def _number(value: Any, default: float = 0.0) -> float:
    """A finite number from untrusted JSON (``default`` otherwise)."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if number == number and abs(number) != float("inf") else default


class SpeechRuntime:
    """The spool shared with the speech worker container.

    The worker can write anything in the spool, under the same uid, so the
    application never writes there except by renaming a finished request in
    and creating ``cancel``, and it reaches every entry through directory
    descriptors opened without following symlinks. Samples and the request
    are prepared in a sibling staging directory the worker cannot see (same
    filesystem, so the final rename is atomic).
    """

    def __init__(
        self,
        spool: Path,
        *,
        staging: Path | None = None,
        heartbeat_max_age: float = HEARTBEAT_MAX_AGE,
    ) -> None:
        self.spool = spool
        self.staging = staging or spool.with_name(spool.name + ".staging")
        self.heartbeat_max_age = heartbeat_max_age

    @property
    def queue(self) -> Path:
        return self.spool / "queue"

    @property
    def work(self) -> Path:
        return self.spool / "work"

    @contextlib.contextmanager
    def _dir(self, *names: str):
        """Descriptor of ``spool/<names...>``, each step without following symlinks."""
        fds = [_open_dir(self.spool)]
        try:
            for name in names:
                fds.append(_open_dir(name, fds[-1]))
            yield fds[-1]
        finally:
            for fd in fds:
                os.close(fd)

    def status(self) -> dict[str, Any]:
        """Whether the worker runs, with the pinned model verified (from its heartbeat)."""
        info: dict[str, Any] = {
            "available": False,
            "model": {"name": MODEL_NAME, "sha256": MODEL_SHA256},
            "runtime": {
                "engine": "whisper.cpp",
                "version": WHISPER_VERSION,
                "commit": WHISPER_COMMIT,
            },
        }
        try:
            st = os.lstat(self.spool)
        except OSError:
            info["reason"] = "The speech spool directory does not exist"
            return info
        if not stat.S_ISDIR(st.st_mode):
            info["reason"] = "The speech spool is not a directory"
            return info
        try:
            with self._dir() as spool:
                beat = _json_at(spool, "heartbeat.json", 64 * 1024)
        except OSError:
            beat = None
        if beat is None:
            info["reason"] = "The speech worker is not running (no heartbeat)"
            return info
        age = time.time() - _number(beat.get("time"))
        model = beat.get("model") if isinstance(beat.get("model"), dict) else {}
        runtime = beat.get("runtime") if isinstance(beat.get("runtime"), dict) else {}
        threads = runtime.get("threads")
        info["busy"] = bool(beat.get("busy"))
        info["heartbeat_age_seconds"] = round(age, 1)
        info["threads"] = threads if isinstance(threads, int) and 0 < threads < 1000 else None
        if not 0 <= age <= self.heartbeat_max_age:
            info["reason"] = "The speech worker is not responding"
        elif model.get("sha256") != MODEL_SHA256 or model.get("verified") is not True:
            info["reason"] = "The speech model is missing or does not match the pinned checksum"
        elif runtime.get("commit") != WHISPER_COMMIT or runtime.get("available") is not True:
            info["reason"] = "The speech worker does not run the pinned whisper.cpp build"
        elif beat.get("version") != PROTOCOL_VERSION or beat.get("ready") is not True:
            info["reason"] = "The speech worker is not ready"
        else:
            info["available"] = True
        return info

    # -- requests
    def new_request(self) -> Path:
        """A new, private request directory in staging (outside the worker's reach)."""
        with self._dir() as spool:
            for name in ("queue", "work"):
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, 0o700, dir_fd=spool)
        self.staging.mkdir(mode=0o700, exist_ok=True)
        if not stat.S_ISDIR(os.lstat(self.staging).st_mode):
            raise SpeechError("The speech staging directory is not a directory")
        path = self.staging / uuid.uuid4().hex
        path.mkdir(mode=0o700)
        return path

    def submit(self, request: Path, files: list[str]) -> None:
        body = {
            "version": PROTOCOL_VERSION,
            "language": "en",
            "windows": [{"file": name} for name in files],
        }
        tmp = request / ".request.json"
        tmp.write_text(json.dumps(body), encoding="utf-8")
        os.replace(tmp, request / "request.json")
        staging = _open_dir(self.staging)
        try:
            with self._dir("queue") as queue:
                os.rename(request.name, request.name, src_dir_fd=staging, dst_dir_fd=queue)
        finally:
            os.close(staging)

    def _where(self, request_id: str) -> str | None:
        """``work``, ``queue`` or ``staging``: where the request directory is now."""
        for parent in ("work", "queue"):
            with contextlib.suppress(OSError), self._dir(parent, request_id):
                return parent
        with contextlib.suppress(OSError):
            os.close(_open_dir(self.staging / request_id))
            return "staging"
        return None

    def wait(
        self,
        request_id: str,
        *,
        timeout: float,
        should_stop: Callable[[], bool],
        on_progress: Callable[[int, int], None],
        poll: float = 0.25,
    ) -> tuple[Path, dict[str, Any]]:
        """Wait for ``done.json``; returns the request directory and its content."""
        if not _ID.fullmatch(request_id):
            raise SpeechError("Invalid speech request")
        deadline = time.monotonic() + timeout
        last = (-1, -1)
        while True:
            where = self._where(request_id)
            if where is None:
                raise SpeechError("The speech request disappeared from the spool")
            if where == "work":
                done = progress = None
                with contextlib.suppress(OSError), self._dir("work", request_id) as fd:
                    done = _json_at(fd, "done.json")
                    progress = _json_at(fd, "progress.json")
                if done is not None:
                    return self.work / request_id, done
                progress = progress or {}
                current = (
                    int(_number(progress.get("current"))),
                    int(_number(progress.get("total"))),
                )
                if current != last and 0 < current[1] <= 100:
                    last = current
                    with contextlib.suppress(Exception):
                        on_progress(*current)
            if should_stop():
                self.cancel(request_id)
                raise SpeechStopped("The verification was stopped")
            if time.monotonic() > deadline:
                self.cancel(request_id)
                raise SpeechError(f"The speech worker did not finish within {timeout:.0f} s")
            if not self.status().get("available"):
                self.cancel(request_id)
                raise SpeechError("The speech worker stopped responding")
            time.sleep(poll)

    def cancel(self, request_id: str, *, wait: bool = True) -> None:
        """Take a waiting request back, or ask the worker to stop a claimed one."""
        if not _ID.fullmatch(request_id):
            return
        with contextlib.suppress(OSError), self._dir("queue") as queue:
            staging = _open_dir(self.staging)
            try:
                os.rename(request_id, request_id, src_dir_fd=queue, dst_dir_fd=staging)
                return
            finally:
                os.close(staging)
        with contextlib.suppress(OSError), self._dir("work", request_id) as claimed:
            with contextlib.suppress(FileExistsError):
                os.close(
                    os.open(
                        "cancel",
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o600,
                        dir_fd=claimed,
                    )
                )
            deadline = time.monotonic() + (CANCEL_GRACE_SECONDS if wait else 0.0)
            while time.monotonic() < deadline:
                try:
                    os.lstat("done.json", dir_fd=claimed)
                    break
                except OSError:
                    time.sleep(0.1)

    def read_output(self, request: Path, name: str) -> bytes:
        if not re.fullmatch(r"w[0-9]\.json", name) or request.parent != self.work:
            raise SpeechError("Unexpected output name from the speech worker")
        if not _ID.fullmatch(request.name):
            raise SpeechError("Invalid speech request")
        with self._dir("work", request.name) as fd:
            return _read_at(fd, name, MAX_OUTPUT_BYTES)

    def remove(self, request_id: str) -> None:
        """Delete a request directory wherever it is (never follows symlinks)."""
        if not _ID.fullmatch(request_id):
            return
        for parent in ("work", "queue"):
            with contextlib.suppress(OSError), self._dir(parent) as fd:
                shutil.rmtree(request_id, dir_fd=fd, ignore_errors=True)
        with contextlib.suppress(OSError):
            fd = _open_dir(self.staging)
            try:
                shutil.rmtree(request_id, dir_fd=fd, ignore_errors=True)
            finally:
                os.close(fd)

    def reset(self) -> int:
        """At application start: no request of an earlier run may continue."""
        removed = 0
        for parent in ("staging", "queue", "work"):
            try:
                if parent == "staging":
                    names = [e.name for e in os.scandir(self.staging) if _ID.fullmatch(e.name)]
                else:
                    with self._dir(parent) as fd:
                        names = [e.name for e in os.scandir(fd) if _ID.fullmatch(e.name)]
            except OSError:
                continue
            for name in names:
                if parent == "work":
                    self.cancel(name, wait=False)
                self.remove(name)
                removed += 1
        return removed
