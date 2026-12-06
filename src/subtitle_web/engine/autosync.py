"""Auto Sync engine adapter: runs the FFsubsync analysis process and judges its result.

The web process never imports FFsubsync. ``run_engine`` starts
``python -m subtitle_web.engine.sync_worker`` as a separate process group with
an argument array (no shell), a minimal environment (no secrets), single
threaded numerical libraries and a JSON request on stdin. It enforces a
wall-clock timeout, honours cancellation, kills the whole process group
(ffmpeg included) when stopping early, and keeps only a bounded tail of the
diagnostic log.

``assess`` turns the engine's numbers into a conservative classification.
FFsubsync's score is a raw cross-correlation value (agreements minus
disagreements in 10 ms samples); it is not a probability and is never shown as
one. The classification uses measured evidence instead (see
docs/auto-sync.md for the fixture measurements behind each threshold):

* the share of subtitle display time that overlaps detected speech (or the
  reference subtitle) after the correction, and the chance-corrected
  agreement ``(overlap - density) / (1 - density)``: 0 is what timing
  unrelated to the reference overlaps by chance, 1 is complete overlap.
  Unrelated subtitles measured 0.15–0.19; correct alignments 0.77–1.0;
* the peak margin: how much the best alignment stands out from the best
  alignment more than 2 s away, relative to the median of all candidates.
  Unrelated subtitles measured 1.03–1.40; correct alignments 2.5–8.7;
* the engine's own success flag and score sign, and the consistency between
  the offset FFsubsync reports and the cross-correlation peak.

The audio method (v1.3.1) is judged differently, because voice activity
detection finds only part of a real film's dialogue and real subtitles stay
on screen after the speech ends: overlap and agreement are measured against
the largest overlap the detected speech allows (``audio_agreement``), and
instead of the peak margin the beginning, middle and end of the subtitle,
each aligned on its own, must find the same correction (``_assess_audio``).
"""

from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import queue
import re
import signal
import stat
import subprocess
import sys
import threading
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pysubs2

from ..paths import PathRejected, open_dir_nofollow, validate_relative
from .timing import TimingResult, decode_for_parsing

ENGINE_NAME = "FFsubsync"
WORKER_MODULE = "subtitle_web.engine.sync_worker"
PROTOCOL_VERSION = 1

# Scale factors FFsubsync tries (constants.FRAMERATE_RATIOS, their inverses and 1).
_RATIOS = (24.0 / 23.976, 25.0 / 23.976, 25.0 / 24.0)
ALLOWED_SCALES = (1.0, *_RATIOS, *(1.0 / r for r in _RATIOS))

# Evidence thresholds (docs/auto-sync.md, "Quality assessment").
MIN_TARGET_ENTRIES = 10
MIN_REFERENCE_SECONDS = 30.0
MIN_SUBTITLE_SECONDS = 20.0
MIN_OVERLAP = 0.5
MIN_AGREEMENT = 0.4
MIN_PEAK_MARGIN = 2.0
# Audio method: within this of the proposed correction, each of the beginning,
# middle and end of the subtitle must keep this share of its own best
# above-chance fit (docs/auto-sync.md, "Quality assessment").
SECTION_TOLERANCE_MS = 300
MIN_SECTION_RETAINED = 0.9
# ... and the three must line up with the start of the speech at most this far
# apart: their plateaus' latest edges (correct alignments of real media: at most
# 0.23 s; one part off by 0.8 s or a 1.5 s drift: 0.37-1.1 s).
MAX_EDGE_SPREAD_MS = 400
# A correction whose largest displacement is at most this is "already in sync".
IN_SYNC_MS = 100
# Audio method: subtitles shown up to about 0.3 s before the speech on purpose
# are moved onto its start (measured: a 0.2 s lead-in gives +190 ms), so a
# correction this small may not fix an error and is flagged for a playback check.
AUDIO_SMALL_MS = 300
# FFsubsync's own output must agree with the application's transformation.
CROSSCHECK_TOLERANCE_MS = 2
# FFsubsync caps each cue at 10 s when it parses a subtitle (its default
# --max-subtitle-seconds), so its output shortens longer cues; the
# application keeps their real end. Ends are compared only for cues that are
# never capped: 10 s times the smallest allowed scale (0.959) is 9.59 s.
CROSSCHECK_MAX_END_MS = 9_500

OUTCOMES = {
    "candidate": "Synchronization candidate available",
    "in_sync": "Already approximately synchronized",
    "low_quality": "Low-quality alignment",
    "ambiguous": "Ambiguous alignment",
    "insufficient": "Insufficient speech or reference data",
    "unsupported": "Unsupported input",
    "needs_choice": "Reference must be chosen individually",
    "failed": "Analysis failed",
    "cancelled": "Cancelled",
}

_WORKER_ERROR_OUTCOME = {
    "insufficient_data": "insufficient",
    "invalid_reference": "unsupported",
    "invalid_target": "unsupported",
    "unsupported": "unsupported",
    "decode_failed": "failed",
    "engine_failed": "failed",
    "resources": "failed",
    "invalid_request": "failed",
    "failed": "failed",
}


class EngineError(Exception):
    """The analysis process failed, timed out or was stopped."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind

    @property
    def outcome(self) -> str:
        if self.kind == "cancelled":
            return "cancelled"
        return _WORKER_ERROR_OUTCOME.get(self.kind, "failed")


class EngineStopped(EngineError):
    """Stopped because the job was cancelled, paused or the app is shutting down."""


# ---------------------------------------------------------------- availability

_status_cache: dict[str, Any] = {}


def engine_status(*, refresh: bool = False, timeout: float = 30.0) -> dict[str, Any]:
    """Whether FFsubsync, WebRTC VAD and ffmpeg work (checked in a child process)."""
    now = time.monotonic()
    if not refresh and _status_cache and now - _status_cache["checked"] < 600:
        return dict(_status_cache["status"])
    status: dict[str, Any] = {"engine": ENGINE_NAME, "available": False}
    try:
        proc = subprocess.run(
            [sys.executable, "-m", WORKER_MODULE, "--check"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_child_env(None),
            check=False,
        )
        info = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}
        status.update(info)
        status["available"] = bool(info.get("ok"))
        if not info:
            status["error"] = (proc.stderr or "no output")[-300:]
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError) as exc:
        status["error"] = f"{type(exc).__name__}: {exc}"[:300]
    _status_cache.update(checked=now, status=status)
    return dict(status)


# ------------------------------------------------------------------- execution


def _child_env(work_dir: Path | None) -> dict[str, str]:
    """No inherited secrets: only what the analysis needs."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONUNBUFFERED": "1",
        # Bound native numerical libraries to one thread each.
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "NUMEXPR_NUM_THREADS": "1",
        "VECLIB_MAXIMUM_THREADS": "1",
        # rich/tqdm: plain output, no terminal probing.
        "TERM": "dumb",
        "NO_COLOR": "1",
        "COLUMNS": "120",
    }
    if work_dir is not None:
        env["HOME"] = str(work_dir)
        env["TMPDIR"] = str(work_dir)
    return env


def _kill_group(proc: subprocess.Popen) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        proc.kill()


def run_engine(
    request: dict[str, Any],
    *,
    work_dir: Path,
    timeout: float,
    pass_fds: tuple[int, ...] = (),
    should_stop: Callable[[], bool] = lambda: False,
    on_event: Callable[[dict[str, Any]], None] = lambda _event: None,
    log_limit: int = 4000,
) -> dict[str, Any]:
    """Run one analysis; returns the worker's ``result`` event or raises ``EngineError``."""
    request = {"protocol": PROTOCOL_VERSION, **request, "work_dir": str(work_dir)}
    stderr_path = work_dir / "worker.log"
    with open(stderr_path, "wb") as stderr:
        try:
            proc = subprocess.Popen(
                [sys.executable, "-m", WORKER_MODULE],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                pass_fds=pass_fds,
                env=_child_env(work_dir),
                cwd=work_dir,
                start_new_session=True,
            )
        except OSError as exc:
            raise EngineError("failed", f"The analysis process could not start: {exc}") from exc
    lines: queue.Queue[bytes | None] = queue.Queue(maxsize=1000)

    def reader() -> None:
        assert proc.stdout is not None
        try:
            for line in iter(lambda: proc.stdout.readline(65536), b""):
                with contextlib.suppress(queue.Full):
                    lines.put(line, timeout=1)
        finally:
            lines.put(None)

    thread = threading.Thread(target=reader, name="sync-engine-reader", daemon=True)
    thread.start()
    final: dict[str, Any] | None = None
    deadline = time.monotonic() + timeout
    try:
        assert proc.stdin is not None
        try:
            proc.stdin.write(json.dumps(request).encode())
            proc.stdin.close()
        except BrokenPipeError:
            pass
        while True:
            try:
                line = lines.get(timeout=0.5)
            except queue.Empty:
                line = b""
            if line is None:
                break
            if line:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("event") in ("result", "error"):
                    final = event
                else:
                    with contextlib.suppress(Exception):
                        on_event(event)
            if should_stop():
                _kill_group(proc)
                raise EngineStopped("cancelled", "The analysis was stopped")
            if time.monotonic() > deadline:
                _kill_group(proc)
                raise EngineError(
                    "timeout", f"The analysis did not finish within {timeout:.0f} s and was stopped"
                )
    finally:
        if proc.poll() is None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
        # Nothing of the analysis may outlive it (ffmpeg included).
        _kill_group(proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)
        thread.join(timeout=5)
    if final is None:
        tail = _redact(_tail(stderr_path, log_limit), work_dir)
        raise EngineError(
            "failed",
            f"The analysis process ended without a result (exit code {proc.returncode})"
            + (f": {tail[-300:]}" if tail else ""),
        )
    if final.get("event") == "error":
        message = _redact(str(final.get("message") or ""), work_dir)
        raise EngineError(str(final.get("kind") or "failed"), message)
    return final


def _redact(text: str, work_dir: Path) -> str:
    """Hide the private working directory (and the data directory around it) from messages."""
    for path, label in ((work_dir, "<analysis directory>"), (work_dir.parent, "<data/tmp>")):
        text = text.replace(str(path), label)
    return text


def _tail(path: Path, limit: int) -> str:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            return handle.read().decode("utf-8", "replace")
    except OSError:
        return ""


# ----------------------------------------------------------------------- media

# Container formats accepted for analysis (ffprobe ``format_name`` components).
ALLOWED_FORMATS = frozenset(
    {
        "matroska",
        "webm",
        "mov",
        "mp4",
        "m4a",
        "3gp",
        "3g2",
        "mj2",
        "avi",
        "mpegts",
        "mpeg",
        "asf",
        "flv",
        "ogg",
    }
)
# Track titles that mean "not the dialogue" (matched without accents, so
# "Comentários" and "Audiodescrição" count). A bare "Director" is not enough:
# "Director's Cut 5.1" is a normal main track. "AD" counts only as an
# upper-case word ("English AD").
_DESCRIPTIVE_TITLE = re.compile(
    r"\b(?:commentar(?:y|ies)|comentarios?|kommentar(?:e)?|descriptive|described video|"
    r"audio ?descri(?:ption|cao|pcion))\b",
    re.IGNORECASE,
)
_AD_WORD = re.compile(r"(?<![A-Za-z])AD(?![A-Za-z])")


def descriptive_title(title: str) -> bool:
    """Whether an audio track title marks commentary or audio description."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", title) if not unicodedata.combining(c))
    return bool(_DESCRIPTIVE_TITLE.search(plain) or _AD_WORD.search(plain))


PROBE_TIMEOUT_SECONDS = 60.0


class MediaError(Exception):
    """The video cannot be used for analysis (message is safe to show)."""


def open_media(root: Path, rel: str) -> tuple[int, os.stat_result]:
    """Open a library video read-only without following any symlink.

    Every directory between the library root and the file is opened component
    by component with ``O_NOFOLLOW`` and the file itself is opened relative to
    its directory descriptor, so the descriptor handed to ffmpeg refers to the
    validated file. The caller closes it.
    """
    pure = validate_relative(rel)
    parent = pure.parent.as_posix()
    dir_fd = open_dir_nofollow(root, "" if parent == "." else parent)
    try:
        try:
            fd = os.open(
                pure.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=dir_fd,
            )
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise PathRejected("Symbolic links are not followed") from None
            raise
    finally:
        os.close(dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PathRejected("The video is not a regular file")
        os.set_blocking(fd, True)
    except BaseException:
        os.close(fd)
        raise
    return fd, st


def assert_video(root: Path, rel: str) -> os.stat_result:
    """Identity of a library video (opened without following symlinks)."""
    fd, st = open_media(root, rel)
    os.close(fd)
    return st


def identity(name: str, rel: str, st: os.stat_result) -> dict[str, Any]:
    return {"name": name, "rel": rel, "size": st.st_size, "mtime_ns": st.st_mtime_ns}


def same_file(recorded: dict[str, Any] | None, st: os.stat_result) -> bool:
    return bool(recorded) and (
        recorded.get("size") == st.st_size and recorded.get("mtime_ns") == st.st_mtime_ns
    )


def probe_media(fd: int, *, timeout: float = PROBE_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Container, duration and audio streams of an open video (ffprobe via the descriptor)."""
    os.lseek(fd, 0, os.SEEK_SET)
    args = [
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "fd",
        "-fd",
        str(fd),
        "-show_entries",
        "format=format_name,duration,start_time:stream=index,codec_type,codec_name,channels,"
        "channel_layout,sample_rate,start_time:stream_tags=language,title:stream_disposition",
        "-of",
        "json",
        "fd:",
    ]
    try:
        proc = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            pass_fds=(fd,),
            timeout=timeout,
            check=False,
            env=_child_env(None),
        )
    except FileNotFoundError as exc:
        raise MediaError("ffprobe is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"ffprobe did not answer within {timeout:.0f} s") from exc
    finally:
        os.lseek(fd, 0, os.SEEK_SET)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()[-300:]
        raise MediaError(f"The video could not be read: {detail or 'ffprobe failed'}")
    try:
        data = json.loads(proc.stdout)
        fmt = data.get("format") or {}
        names = [n for n in str(fmt.get("format_name") or "").split(",") if n]
        duration = _float(fmt.get("duration"))
        audio: list[dict[str, Any]] = []
        subtitles: list[dict[str, Any]] = []
        for stream in data.get("streams") or []:
            if stream.get("codec_type") == "subtitle":
                tags = stream.get("tags") or {}
                disp = stream.get("disposition") or {}
                subtitles.append(
                    {
                        "index": len(subtitles),
                        "stream_index": int(stream.get("index", -1)),
                        "codec": str(stream.get("codec_name") or "").lower()[:40],
                        "tag": str(tags.get("language") or "")[:20] or None,
                        "forced": bool(disp.get("forced")),
                    }
                )
                continue
            if stream.get("codec_type") != "audio":
                continue
            tags = stream.get("tags") or {}
            disp = stream.get("disposition") or {}
            title = str(tags.get("title") or "")[:200]
            commentary = bool(disp.get("comment")) or descriptive_title(title)
            descriptive = bool(disp.get("visual_impaired")) or bool(disp.get("descriptions"))
            audio.append(
                {
                    "index": len(audio),
                    "stream_index": int(stream.get("index", -1)),
                    "codec": str(stream.get("codec_name") or "unknown")[:40],
                    "channels": int(stream.get("channels") or 0),
                    "layout": str(stream.get("channel_layout") or "")[:40] or None,
                    "sample_rate": int(stream.get("sample_rate") or 0) or None,
                    "language": str(tags.get("language") or "")[:20] or None,
                    "title": title or None,
                    "default": bool(disp.get("default")),
                    "commentary": commentary,
                    "descriptive": descriptive,
                    "start_time": _float(stream.get("start_time")),
                }
            )
    except (ValueError, TypeError, AttributeError) as exc:
        raise MediaError(f"ffprobe output has an unexpected shape ({exc})") from exc
    return {"format": names, "duration": duration, "audio": audio, "subtitles": subtitles}


def same_subtitle_stream(found: dict[str, Any] | None, wanted: dict[str, Any]) -> bool:
    """Whether a probed subtitle stream is still the embedded reference that was listed.

    Inventory data can be stale (a replaced video not rescanned yet), so the
    stream at that position must still have the same codec, absolute index and
    raw language tag, and must not be forced.
    """
    if found is None or found["forced"] or found["codec"] != (wanted.get("codec") or "").lower():
        return False
    if "stream_index" in wanted and found["stream_index"] != wanted["stream_index"]:
        return False
    return "tag" not in wanted or found["tag"] == wanted["tag"]


def _float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def format_allowed(names: list[str]) -> bool:
    return any(name in ALLOWED_FORMATS for name in names)


def audio_label(stream: dict[str, Any]) -> str:
    parts = [f"Audio {stream['index'] + 1}"]
    if stream.get("language"):
        parts.append(stream["language"])
    detail = stream.get("codec", "").upper()
    if stream.get("layout"):
        detail += f" {stream['layout']}"
    elif stream.get("channels"):
        detail += f" {stream['channels']} ch"
    parts.append(detail.strip())
    if stream.get("title"):
        parts.append(f"“{stream['title']}”")
    if stream.get("default"):
        parts.append("default")
    if stream.get("commentary"):
        parts.append("commentary")
    if stream.get("descriptive"):
        parts.append("audio description")
    return " · ".join(p for p in parts if p)


def choose_audio(audio: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str | None]:
    """The dialogue track to analyze, or ``(None, why)`` when it must be chosen by a person.

    Commentary and audio-description tracks are never chosen automatically.
    One remaining track is used; several are resolved only by a single
    default-disposition track.
    """
    if not audio:
        return None, "The video has no audio stream"
    usable = [a for a in audio if not a["commentary"] and not a["descriptive"]]
    if not usable:
        return None, "Every audio stream is marked as commentary or audio description"
    if len(usable) == 1:
        return usable[0], None
    defaults = [a for a in usable if a["default"]]
    if len(defaults) == 1:
        return defaults[0], None
    return None, (
        f"The video has {len(usable)} possible dialogue audio streams and none is the single "
        "default; choose one individually"
    )


_SCALE_NAMES = {
    24.0 / 23.976: ("24", "23.976"),
    25.0 / 23.976: ("25", "23.976"),
    25.0 / 24.0: ("25", "24"),
}


def scale_label(scale: float) -> str:
    """Human description of a scale factor (frame-rate conversion it corrects)."""
    if abs(scale - 1.0) < 1e-12:
        return "No speed correction"
    for ratio, (a, b) in _SCALE_NAMES.items():
        if abs(scale - ratio) < 1e-9:
            return f"Speed corrected ×{scale:.6f} (subtitle timed for {a} fps, video {b} fps)"
        if abs(scale - 1.0 / ratio) < 1e-9:
            return f"Speed corrected ×{scale:.6f} (subtitle timed for {b} fps, video {a} fps)"
    return f"Speed corrected ×{scale:.6f}"


# ------------------------------------------------------------------ assessment


@dataclass(slots=True)
class Assessment:
    outcome: str
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    displacement_ms: dict[str, int] = field(default_factory=dict)
    agreement: float | None = None

    @property
    def applicable(self) -> bool:
        return self.outcome == "candidate"

    @property
    def label(self) -> str:
        return OUTCOMES[self.outcome]


def is_allowed_scale(scale: float) -> bool:
    return any(abs(scale - allowed) < 1e-9 for allowed in ALLOWED_SCALES)


def displacements(candidate: TimingResult | None) -> dict[str, int]:
    """How far the computed correction moves the first, a middle and the last entry (ms)."""
    if candidate is None or not candidate.samples:
        return {}
    samples = candidate.samples
    picks = {"beginning": samples[0], "middle": samples[len(samples) // 2], "end": samples[-1]}
    return {key: e.adjusted_start - e.original_start for key, e in picks.items()}


def crosscheck(engine_srt: bytes, candidate: TimingResult) -> tuple[bool | None, str | None]:
    """Compare FFsubsync's own output with the application's transformation.

    ``(True, None)``: same timings (± 2 ms). ``(False, why)``: they disagree, so
    the reported offset/scale do not describe what FFsubsync did. ``(None,
    why)``: not comparable (FFsubsync re-serializes the file and may drop
    entries the application keeps); the application's own validation stands.
    """
    if candidate.data is None:
        return None, "no candidate"
    try:
        engine = pysubs2.SSAFile.from_string(engine_srt.decode("utf-8", "replace"), format_="srt")
        text, _enc = decode_for_parsing(candidate.data)
        ours = pysubs2.SSAFile.from_string(text, format_="srt")
    except Exception as exc:  # noqa: BLE001 - untrusted content
        return None, f"FFsubsync output could not be parsed ({str(exc)[:100]})"
    if len(engine.events) != len(ours.events):
        return None, (
            f"FFsubsync's own output has {len(engine.events)} entries and the subtitle "
            f"{len(ours.events)}; timings were not compared entry by entry"
        )
    worst = 0
    for a, b in zip(engine.events, ours.events, strict=True):
        if b.start == 0:  # clamped at zero by the application's boundary rule
            continue
        worst = max(worst, abs(a.start - b.start))
        if b.end - b.start <= CROSSCHECK_MAX_END_MS:  # longer cues are capped by FFsubsync
            worst = max(worst, abs(a.end - b.end))
    if worst > CROSSCHECK_TOLERANCE_MS:
        return False, f"FFsubsync's output differs from the reported correction by {worst} ms"
    return True, None


def _assess_overlap_and_peak(
    raw: dict[str, Any], ev: dict[str, Any], found: dict[str, list[str]]
) -> float | None:
    """Reference subtitles (and audio analyses recorded before v1.3.1): v1.3.0 rules."""
    overlap = ev.get("overlap_after")
    density = ev.get("reference_speech_fraction")
    agreement = None
    if overlap is None:
        found["low_quality"].append("The corrected subtitle does not overlap the reference")
    else:
        if overlap < MIN_OVERLAP:
            found["low_quality"].append(
                f"Only {overlap:.0%} of the corrected subtitle time overlaps "
                + ("detected speech" if raw.get("mode") == "audio" else "the reference subtitles")
            )
        if density is not None and density < 1.0:
            agreement = (overlap - density) / (1.0 - density)
            if agreement < MIN_AGREEMENT:
                found["low_quality"].append(
                    f"The overlap is barely above what unrelated timing gives by chance "
                    f"(chance-corrected agreement {agreement:.2f})"
                )
    margin = ev.get("peak_margin")
    if margin is None or margin < MIN_PEAK_MARGIN:
        found["ambiguous"].append(
            "Other offsets fit almost as well as the chosen one"
            + (f" (peak margin {margin:.2f})" if margin is not None else "")
        )
    return agreement


def audio_agreement(ev: dict[str, Any]) -> tuple[float | None, float | None]:
    """``(overlap share, agreement)`` of an audio analysis, measured against what is reachable.

    Voice activity detection finds only part of the dialogue (on real films
    8–30 % of the running time, less than the subtitles' display time), so
    even a perfect alignment cannot put every subtitle second on detected
    speech. The overlap is therefore taken as a share of the shorter of the
    two (detected speech or subtitle time), and agreement is chance-corrected
    against that reachable maximum: ``(overlap - expected) / (shorter -
    expected)``, where ``expected`` is what unrelated timing overlaps by
    chance. When the detected speech is at least as long as the subtitle
    time this is exactly the v1.3.0 chance-corrected agreement.
    """
    subtitle = float(ev.get("subtitle_seconds_in_range") or 0.0)
    speech = float(ev.get("reference_speech_seconds") or 0.0)
    total = float(ev.get("reference_seconds") or 0.0)
    both = float(ev.get("overlap_seconds") or 0.0)
    shorter = min(subtitle, speech)
    if shorter <= 0 or total <= 0:
        return None, None
    expected = subtitle * speech / total
    agreement = (both - expected) / (shorter - expected) if shorter > expected else None
    return both / shorter, agreement


def _assess_audio(ev: dict[str, Any], offset_ms: int, found: dict[str, list[str]]) -> float | None:
    """Audio method (v1.3.1): reachable overlap, agreement and the three sections.

    The peak margin is not required here: subtitles stay on screen after the
    speech ends, which flattens the alignment peak, so correct alignments of
    real films measure about 2 (docs/auto-sync.md). The sections check instead
    that each third of the subtitle, aligned on its own, keeps its best fit at
    the correction and lines up with the start of the speech where the others
    do. Misfits smaller than that, or confined to a small part of one third
    (a cut affecting only the last tenth), can still pass.
    """
    share, agreement = audio_agreement(ev)
    speech_shorter = float(ev.get("reference_speech_seconds") or 0.0) <= float(
        ev.get("subtitle_seconds_in_range") or 0.0
    )
    if share is None:
        found["low_quality"].append("The corrected subtitle does not overlap detected speech")
    elif share < MIN_OVERLAP:
        found["low_quality"].append(
            f"Only {share:.0%} of the detected speech falls within the corrected subtitle time"
            if speech_shorter
            else f"Only {share:.0%} of the corrected subtitle time overlaps detected speech"
        )
    if share is not None and (agreement is None or agreement < MIN_AGREEMENT):
        found["low_quality"].append(
            "The overlap is barely above what unrelated timing gives by chance"
            + (f" (agreement {agreement:.2f})" if agreement is not None else "")
        )
    parts = ev.get("sections") or []
    if len(parts) < 3:
        found["insufficient"].append(
            "The beginning, middle and end of the subtitle could not be checked separately"
        )
    for part in parts:
        retained = part.get("retained")
        if retained is None:
            if not float(part.get("speech_seconds_at_best") or 0.0):
                found["insufficient"].append(
                    f"No detected speech falls under the {part['section']} of the subtitle at any "
                    "offset searched, so the correction cannot be confirmed there"
                )
            else:
                found["low_quality"].append(
                    f"The {part['section']} of the subtitle fits no offset better than unrelated "
                    "offsets do"
                )
        elif retained < MIN_SECTION_RETAINED:
            delta = round(float(part["best_offset_seconds"]) * 1000) - offset_ms
            found["ambiguous"].append(
                f"The {part['section']} of the subtitle fits clearly better "
                f"{abs(delta) / 1000:.2f} s {'later' if delta > 0 else 'earlier'} than the "
                f"proposed correction (the correction keeps {max(retained, 0):.0%} of that fit), "
                "so one correction does not fit the whole subtitle"
            )
    spread = edge_spread(parts)
    if spread is not None and spread[0] * 1000 > MAX_EDGE_SPREAD_MS:
        gap, first, last = spread
        found["ambiguous"].append(
            f"The {first} and the {last} of the subtitle line up with the speech {gap:.2f} s "
            f"apart (at most {MAX_EDGE_SPREAD_MS / 1000:.1f} s), so one correction does not fit "
            "the whole subtitle"
        )
    return agreement


def edge_spread(parts: list[dict[str, Any]]) -> tuple[float, str, str] | None:
    """How far apart the sections line up with the start of the speech.

    ``(seconds, earliest section, latest section)`` from each section's
    ``edge_offset_seconds``, or None when a section has none (analyses
    recorded before the edge was measured, or a section without speech).
    """
    edges = [(p.get("edge_offset_seconds"), p.get("section", "")) for p in parts]
    if len(edges) < 2 or any(edge is None for edge, _ in edges):
        return None
    edges.sort(key=lambda item: float(item[0]))
    (low, first), (high, last) = edges[0], edges[-1]
    return round(float(high) - float(low), 2), first, last


def assess(
    raw: dict[str, Any],
    *,
    entries: int,
    candidate: TimingResult | None,
    offset_ms: int,
    max_offset_seconds: float,
    crosscheck_result: tuple[bool | None, str | None] = (None, None),
) -> Assessment:
    """Conservative classification of one analysis (precedence: worst finding wins)."""
    ev = raw.get("evidence") or {}
    scale = float(raw.get("scale") or 0.0)
    score = raw.get("score")
    found: dict[str, list[str]] = {key: [] for key in OUTCOMES}
    warnings: list[str] = []

    expected_samples = round(float(raw.get("offset_seconds") or 0.0) * 100)
    if (
        ev.get("aligner_offset_samples") is not None
        and abs(int(ev["aligner_offset_samples"]) - expected_samples) > 1
    ):
        found["failed"].append(
            "FFsubsync's reported offset does not match the strongest alignment it measured"
        )
    ok, why = crosscheck_result
    if ok is False:
        found["failed"].append(why or "FFsubsync's output does not match the reported correction")
    elif ok is None and why:
        warnings.append(why)
    if not is_allowed_scale(scale):
        found["unsupported"].append(
            f"Scale factor {scale:.6f} is not one of the supported frame-rate corrections"
        )
    if candidate is None or candidate.data is None:
        blocked = candidate.blocked if candidate is not None else None
        if candidate is not None and candidate.before_zero:
            # The shared message advises a smaller manual offset; Auto Sync has none.
            count = candidate.before_zero
            blocked = (
                f"The correction would move {count} entr{'y' if count == 1 else 'ies'} to "
                "before the start of the video, and entries are never deleted. Check that "
                "the subtitle and the reference belong together."
            )
        found["unsupported"].append(blocked or "The corrected subtitle would not be valid")
    if entries < MIN_TARGET_ENTRIES:
        found["insufficient"].append(
            f"The subtitle has only {entries} entr{'y' if entries == 1 else 'ies'}; at least "
            f"{MIN_TARGET_ENTRIES} are needed"
        )
    subtitle_seconds = ev.get("subtitle_seconds") or 0.0
    if subtitle_seconds < MIN_SUBTITLE_SECONDS:
        found["insufficient"].append(
            f"The subtitle is displayed for only {subtitle_seconds:.0f} s in total"
        )
    if not raw.get("sync_was_successful") or (score is not None and score <= 0):
        found["low_quality"].append(
            "FFsubsync reported the alignment as unsuccessful (non-positive score)"
        )
    if score is None:
        warnings.append("FFsubsync did not report an alignment score")
    if raw.get("mode") == "audio" and "overlap_seconds" in ev:
        agreement = _assess_audio(ev, offset_ms, found)
    else:
        agreement = _assess_overlap_and_peak(raw, ev, found)
    if abs(float(raw.get("offset_seconds") or 0.0)) >= max_offset_seconds - 0.05:
        found["low_quality"].append(
            f"The offset is at the {max_offset_seconds:.0f} s search limit; the true offset "
            "may be larger"
        )

    span = displacements(candidate)
    # A poor or ambiguous alignment explains a blocked candidate, not the reverse.
    severity = ("failed", "insufficient", "low_quality", "ambiguous", "unsupported")
    for outcome in severity:
        if found[outcome]:
            reasons = [reason for key in severity for reason in found[key]]
            return Assessment(outcome, reasons, warnings, span, agreement)
    largest = max((abs(v) for v in span.values()), default=abs(offset_ms))
    if largest <= IN_SYNC_MS:
        return Assessment(
            "in_sync",
            [f"The largest correction would be {largest} ms (at most {IN_SYNC_MS} ms)"],
            warnings,
            span,
            agreement,
        )
    if raw.get("mode") == "audio" and largest <= AUDIO_SMALL_MS:
        warnings.append(
            f"This is a small correction ({largest} ms). Subtitles are often shown slightly "
            "before the speech on purpose, and audio alignment moves them onto its start, so "
            "this may not fix an error. Check in playback before applying it."
        )
    return Assessment("candidate", [], warnings, span, agreement)
