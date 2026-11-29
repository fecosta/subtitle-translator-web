"""Embedded subtitle extraction with the CLI's ffmpeg invocation.

The argument array is identical to ``subtranslate.extract._extract_track``.
Differences: ffmpeg writes into the application's private temp directory
(never into the media library), the process is cancellable, and the result
is published by the caller with the no-clobber publisher.
"""

from __future__ import annotations

import contextlib
import subprocess
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from subtranslate.coverage import EmbeddedSubtitleInventory
from subtranslate.exceptions import SubtitleError
from subtranslate.extract import FFMPEG_TIMEOUT_SECONDS, ExtractionFailedError
from subtranslate.models import SubtitleEntry
from subtranslate.srt import load_subtitles

__all__ = ["ExtractionFailedError", "extract_track_entries", "ffmpeg_extract_args"]


def ffmpeg_extract_args(video: Path, subtitle_stream_index: int, output: Path) -> list[str]:
    if not video.is_absolute() or not output.is_absolute():
        raise ValueError("ffmpeg paths must be absolute")
    if not isinstance(subtitle_stream_index, int) or subtitle_stream_index < 0:
        raise ValueError("Invalid subtitle stream index")
    return [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-n",
        "-i",
        str(video),
        "-map",
        f"0:s:{subtitle_stream_index}",
        "-c:s",
        "srt",
        str(output),
    ]


def extract_track_entries(
    video: Path,
    track: EmbeddedSubtitleInventory,
    tmp_dir: Path,
    *,
    should_stop: Callable[[], bool] = lambda: False,
    timeout: float = FFMPEG_TIMEOUT_SECONDS,
) -> list[SubtitleEntry]:
    tmp_dir.mkdir(parents=True, exist_ok=True)
    output = tmp_dir / f"extract-{uuid.uuid4().hex}.srt"
    args = ffmpeg_extract_args(video, track.subtitle_stream_index, output)
    try:
        try:
            proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except FileNotFoundError as exc:
            raise ExtractionFailedError(f"ffmpeg not found: {exc}") from exc
        except OSError as exc:
            raise ExtractionFailedError(f"ffmpeg could not be executed: {exc}") from exc

        deadline = time.monotonic() + timeout
        stderr = ""
        while True:
            try:
                _stdout, stderr = proc.communicate(timeout=1.0)
                break
            except subprocess.TimeoutExpired:
                if should_stop():
                    proc.kill()
                    proc.communicate()
                    raise InterruptedError("Extraction stopped") from None
                if time.monotonic() > deadline:
                    proc.kill()
                    proc.communicate()
                    raise ExtractionFailedError(f"ffmpeg timed out after {timeout:.0f}s") from None

        if proc.returncode != 0:
            raise ExtractionFailedError(f"ffmpeg failed: {(stderr or '').strip()[:1000]}")
        try:
            entries = load_subtitles(output)
        except SubtitleError as exc:
            raise ExtractionFailedError(f"extracted subtitle is invalid: {exc}") from exc
        if not entries:
            raise ExtractionFailedError("extracted subtitle is empty")
        return entries
    finally:
        with contextlib.suppress(OSError):
            output.unlink(missing_ok=True)
