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
through the spool directory: the request is written to ``staging/<id>``,
then renamed into ``queue/<id>`` in one step; the worker claims it by
renaming it to ``work/<id>`` and writes ``done.json`` last. Everything the
worker writes is treated as untrusted input: regular files only (never
symlinks), bounded sizes, tolerant JSON.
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


def _read_json(path: Path, limit: int = 256 * 1024) -> dict[str, Any] | None:
    try:
        value = json.loads(read_regular(path, limit).decode("utf-8", "replace"))
    except (OSError, ValueError, SpeechError):
        return None
    return value if isinstance(value, dict) else None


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
    with open(log_path, "wb") as log:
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


class SpeechRuntime:
    """The spool shared with the speech worker container."""

    def __init__(self, spool: Path, *, heartbeat_max_age: float = HEARTBEAT_MAX_AGE) -> None:
        self.spool = spool
        self.heartbeat_max_age = heartbeat_max_age

    @property
    def staging(self) -> Path:
        return self.spool / "staging"

    @property
    def queue(self) -> Path:
        return self.spool / "queue"

    @property
    def work(self) -> Path:
        return self.spool / "work"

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
        beat = _read_json(self.spool / "heartbeat.json", 64 * 1024)
        if beat is None:
            info["reason"] = "The speech worker is not running (no heartbeat)"
            return info
        age = time.time() - float(beat.get("time") or 0)
        model = beat.get("model") if isinstance(beat.get("model"), dict) else {}
        runtime = beat.get("runtime") if isinstance(beat.get("runtime"), dict) else {}
        info["busy"] = bool(beat.get("busy"))
        info["heartbeat_age_seconds"] = round(age, 1)
        info["threads"] = runtime.get("threads")
        if age > self.heartbeat_max_age:
            info["reason"] = "The speech worker is not responding"
        elif model.get("sha256") != MODEL_SHA256 or not model.get("verified"):
            info["reason"] = "The speech model is missing or does not match the pinned checksum"
        elif runtime.get("commit") != WHISPER_COMMIT or not runtime.get("available"):
            info["reason"] = "The speech worker does not run the pinned whisper.cpp build"
        elif beat.get("version") != PROTOCOL_VERSION or not beat.get("ready"):
            info["reason"] = "The speech worker is not ready"
        else:
            info["available"] = True
        return info

    # -- requests
    def new_request(self) -> Path:
        for directory in (self.staging, self.queue, self.work):
            directory.mkdir(mode=0o700, exist_ok=True)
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
        os.rename(request, self.queue / request.name)

    def _location(self, request_id: str) -> Path | None:
        for parent in (self.work, self.queue, self.staging):
            path = parent / request_id
            with contextlib.suppress(OSError):
                if stat.S_ISDIR(os.lstat(path).st_mode):
                    return path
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
        deadline = time.monotonic() + timeout
        last = (-1, -1)
        while True:
            where = self._location(request_id)
            if where is None:
                raise SpeechError("The speech request disappeared from the spool")
            done = _read_json(where / "done.json") if where.parent == self.work else None
            if done is not None:
                return where, done
            if where.parent == self.work:
                progress = _read_json(where / "progress.json") or {}
                current = (int(progress.get("current") or 0), int(progress.get("total") or 0))
                if current != last and current[1]:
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
        if not _ID.match(request_id):
            return
        with contextlib.suppress(OSError):
            os.rename(self.queue / request_id, self.staging / request_id)
            return
        claimed = self.work / request_id
        with contextlib.suppress(OSError):
            if stat.S_ISDIR(os.lstat(claimed).st_mode):
                fd = os.open(claimed / "cancel", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                os.close(fd)
                deadline = time.monotonic() + (CANCEL_GRACE_SECONDS if wait else 0.0)
                while time.monotonic() < deadline and not os.path.lexists(claimed / "done.json"):
                    time.sleep(0.1)

    def read_output(self, request: Path, name: str) -> bytes:
        if not re.match(r"^w[0-9]\.json$", name):
            raise SpeechError("Unexpected output name from the speech worker")
        return read_regular(request / name, MAX_OUTPUT_BYTES)

    def remove(self, request_id: str) -> None:
        """Delete a request directory wherever it is (never follows symlinks)."""
        if not _ID.match(request_id):
            return
        for parent in (self.work, self.queue, self.staging):
            path = parent / request_id
            with contextlib.suppress(OSError):
                if stat.S_ISDIR(os.lstat(path).st_mode):
                    shutil.rmtree(path, ignore_errors=True)

    def reset(self) -> int:
        """At application start: no request of an earlier run may continue."""
        removed = 0
        for parent in (self.staging, self.queue, self.work):
            try:
                names = [e.name for e in os.scandir(parent) if _ID.match(e.name)]
            except OSError:
                continue
            for name in names:
                if parent == self.work:
                    self.cancel(name, wait=False)
                self.remove(name)
                removed += 1
        return removed
