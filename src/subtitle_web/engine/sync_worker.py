"""Auto Sync analysis process (FFsubsync), run by the application as a child process.

``python -m subtitle_web.engine.sync_worker`` reads one JSON request from
stdin, writes JSON lines to stdout (``stage``, ``progress``, then exactly one
``result`` or ``error``) and exits. The web process never imports this module
or FFsubsync: numpy, the VAD and the aligner live only here, inside a process
that the application bounds (time, address space, file size, CPU priority,
thread counts) and kills as a whole process group on cancellation.

Inputs are prepared by the application and are never browser paths:

* ``target`` and ``reference`` are file names inside ``work_dir``, a private,
  application-owned directory (copies, UTF-8);
* media is never opened by path: the application passes a file descriptor it
  opened without following symlinks, and ffmpeg reads it through the ``fd``
  protocol with ``-protocol_whitelist fd,pipe`` (no files by name, no network).

Audio mode decodes only the selected audio stream (``-map 0:a:N``; video,
subtitles and data are disabled) to 48 kHz mono PCM on a pipe, padding the
start so that a delayed audio stream keeps its place on the video timeline
(``aresample=async=1:first_pts=0``), and feeds it to FFsubsync's WebRTC VAD
detector in bounded chunks. The speech track is saved as FFsubsync's
serialized-speech reference (``.npz``) and the normal FFsubsync pipeline
(``ffsubsync.ffsubsync.run``) aligns the subtitle against it. FFsubsync's
default VAD (``subs_then_webrtc``) would prefer an embedded subtitle stream
over the audio; it is never used.

Only a global transformation is searched: one offset plus one scale from the
fixed set of common frame-rate ratios (FFsubsync's ``FRAMERATE_RATIOS`` and
their inverses). Length-inferred ratios, golden-section search and piecewise
("split") alignment are disabled.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = 1
FRAME_RATE = 48000  # FFsubsync's DEFAULT_FRAME_RATE (Hz) for audio extraction
WINDOWS_PER_CHUNK = 10000  # 100 s of audio per read (FFsubsync's buffer size)
# Alignment candidates closer than this to the best one belong to the same peak.
RUNNER_UP_EXCLUSION_SECONDS = 2.0
# Audio method: the subtitle is also aligned in three parts of equal display time.
SECTIONS = ("beginning", "middle", "end")
# A section's edge: the latest offset keeping this share of its best above-baseline fit.
EDGE_SHARE = 0.9
MAX_REFERENCE_SUBTITLE_BYTES = 20 * 1024 * 1024
_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")


class AnalysisError(Exception):
    """A handled analysis failure, reported to the application as ``error``."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


# --------------------------------------------------------------------------- io


def _emit(event: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(event, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _apply_limits(request: dict[str, Any]) -> None:
    import resource

    memory = int(request["memory_mb"]) * 1024 * 1024
    file_size = int(request["max_file_mb"]) * 1024 * 1024
    for limit, value in (
        (resource.RLIMIT_AS, memory),
        (resource.RLIMIT_FSIZE, file_size),
        (resource.RLIMIT_CORE, 0),
    ):
        soft, hard = resource.getrlimit(limit)
        target = value if hard == resource.RLIM_INFINITY else min(value, hard)
        resource.setrlimit(limit, (target, hard))
    with contextlib.suppress(OSError):
        os.nice(int(request.get("nice", 0)))


def _name(request: dict[str, Any], key: str) -> str:
    value = request.get(key)
    if not isinstance(value, str) or not _NAME.match(value) or ".." in value:
        raise AnalysisError("invalid_request", f"Invalid {key} name")
    return value


def _work_dir(request: dict[str, Any]) -> Path:
    raw = request.get("work_dir")
    if not isinstance(raw, str) or not os.path.isabs(raw):
        raise AnalysisError("invalid_request", "work_dir must be absolute")
    path = Path(raw)
    st = os.lstat(path)
    import stat

    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise AnalysisError("invalid_request", "work_dir is not a private directory")
    return path


# --------------------------------------------------------------------- reference


def _ffmpeg_input(fd: int) -> list[str]:
    return ["-protocol_whitelist", "fd,pipe", "-fd", str(fd), "-i", "fd:"]


def audio_speech(request: dict[str, Any], work: Path) -> Any:
    """Speech activity (100 samples/s) of one audio stream, via FFsubsync's WebRTC VAD."""
    import numpy as np
    from ffsubsync.constants import DEFAULT_NON_SPEECH_LABEL, SAMPLE_RATE
    from ffsubsync.speech_transformers import _make_webrtcvad_detector

    fd = int(request["media_fd"])
    stream = int(request["stream"])
    if stream < 0:
        raise AnalysisError("invalid_request", "Invalid audio stream")
    limit = float(request["max_media_seconds"])
    total = request.get("media_seconds")
    args = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "1",
        *_ffmpeg_input(fd),
        "-map",
        f"0:a:{stream}",
        "-vn",
        "-sn",
        "-dn",
        "-ac",
        "1",
        "-ar",
        str(FRAME_RATE),
        "-af",
        "aresample=async=1:first_pts=0",
        "-t",
        f"{limit:.3f}",
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        "pipe:1",
    ]
    detector = _make_webrtcvad_detector(SAMPLE_RATE, FRAME_RATE, DEFAULT_NON_SPEECH_LABEL)
    bytes_per_window = 2 * FRAME_RATE // SAMPLE_RATE
    chunk = bytes_per_window * WINDOWS_PER_CHUNK
    log_path = work / "ffmpeg.log"
    parts: list[Any] = []
    processed = 0.0
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log, pass_fds=(fd,)
        )
        try:
            assert proc.stdout is not None
            while True:
                data = proc.stdout.read(chunk)
                if not data:
                    break
                parts.append(detector(data))
                processed += len(data) / 2 / FRAME_RATE
                _emit(
                    {
                        "event": "progress",
                        "stage": "speech",
                        "processed_seconds": round(processed, 1),
                        "total_seconds": total,
                    }
                )
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
    if proc.returncode != 0:
        tail = log_path.read_bytes()[-600:].decode("utf-8", "replace").strip()
        raise AnalysisError(
            "decode_failed", f"ffmpeg could not decode the audio stream: {tail or 'unknown error'}"
        )
    if not parts:
        raise AnalysisError("insufficient_data", "The selected audio stream contains no audio")
    if not total and processed >= limit - 1.0:
        # The container reported no duration, so the length check could not run
        # beforehand; never analyze silently truncated audio.
        raise AnalysisError(
            "unsupported",
            f"The audio is longer than the {limit / 60:.0f}-minute limit "
            "(ST_SYNC_MAX_MEDIA_MINUTES); its duration was not known in advance",
        )
    speech = np.concatenate(parts)
    np.savez_compressed(work / "speech.npz", speech=speech)
    return speech


def embedded_reference(request: dict[str, Any], work: Path, name: str) -> Path:
    """Extract one embedded text subtitle stream to ``work/name`` (never into the library)."""
    fd = int(request["media_fd"])
    stream = int(request["stream"])
    if stream < 0:
        raise AnalysisError("invalid_request", "Invalid subtitle stream")
    args = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        *_ffmpeg_input(fd),
        "-map",
        f"0:s:{stream}",
        "-c:s",
        "srt",
        "-f",
        "srt",
        "pipe:1",
    ]
    proc = subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        pass_fds=(fd,),
        check=False,
    )
    if proc.returncode != 0:
        tail = proc.stderr[-600:].decode("utf-8", "replace").strip()
        raise AnalysisError("decode_failed", f"The embedded subtitle could not be read: {tail}")
    if len(proc.stdout) > MAX_REFERENCE_SUBTITLE_BYTES:
        raise AnalysisError("unsupported", "The embedded subtitle is too large")
    path = work / name
    path.write_bytes(proc.stdout)
    return path


# --------------------------------------------------------------------- alignment


class _Capture(logging.Handler):
    """Collects FFsubsync's own log records (bounded): score and diagnostics."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.score: float | None = None
        self.lines: list[str] = []
        self.errors: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.msg == "score: %.3f" and record.args:
            with contextlib.suppress(TypeError, ValueError, IndexError):
                self.score = float(record.args[0])  # type: ignore[index]
        with contextlib.suppress(Exception):
            message = record.getMessage()[:300]
            if len(self.lines) < 200:
                self.lines.append(message)
            if record.levelno >= logging.ERROR and len(self.errors) < 10:
                self.errors.append(message)


def run_ffsubsync(
    reference: Path, target: Path, output: Path, *, max_offset: float, ref_is_srt: bool
):
    from ffsubsync.ffsubsync import make_parser, run

    argv = [
        str(reference),
        "-i",
        str(target),
        "-o",
        str(output),
        "--max-offset-seconds",
        f"{max_offset:g}",
        "--skip-infer-framerate-ratio",
        "--encoding",
        "utf-8",
        "--output-encoding",
        "utf-8",
    ]
    if ref_is_srt:
        argv += ["--reference-encoding", "utf-8"]
    args = make_parser().parse_args(argv)
    capture = _Capture()
    logger = logging.getLogger("ffsubsync")
    logger.addHandler(capture)
    try:
        result = run(args)
    finally:
        logger.removeHandler(capture)
    return result, capture


def _speech_from_subtitles(path: Path, scale: float) -> Any:
    from ffsubsync.speech_transformers import make_subtitle_speech_pipeline

    pipe = make_subtitle_speech_pipeline(fmt="srt", encoding="utf-8", scale_factor=scale)
    pipe.fit(str(path))
    return pipe.transform(str(path))


def correlation(reference: Any, subtitle: Any) -> tuple[Any, Any]:
    """FFsubsync's FFT cross-correlation, keeping every offset (``FFTAligner.fit``).

    Returns ``(offsets, scores)`` in samples, where a positive offset moves the
    subtitle later; ``scores`` equals FFsubsync's alignment score.
    """
    import math

    import numpy as np

    ref = 2 * np.asarray(reference, dtype=float) - 1
    sub = 2 * np.asarray(subtitle, dtype=float) - 1
    total_bits = math.log(len(sub) + len(ref), 2)
    total_length = int(2 ** math.ceil(total_bits))
    extra = total_length - len(sub) - len(ref)
    subft = np.fft.fft(np.append(np.zeros(extra + len(ref)), sub))
    refft = np.fft.fft(np.flip(np.append(ref, np.zeros(len(sub) + extra)), 0))
    convolve = np.real(np.fft.ifft(subft * refft))
    indices = np.arange(len(convolve))
    offsets = len(convolve) - 1 - indices - len(sub)
    return offsets, convolve


def sections(
    reference: Any, target_scaled: Any, offset_samples: int, max_offset: int, window: int
) -> list[dict[str, Any]]:
    """Each third of the subtitle aligned on its own against the detected speech.

    The subtitle's display time is split into three equal shares (beginning,
    middle, end). For each one this measures, over the same search window as
    the whole analysis, how much detected speech falls under that section's
    entries at every offset, and reports:

    * ``speech_seconds`` at the proposed correction and ``baseline_seconds``,
      the median over all offsets: what the section overlaps at unrelated
      offsets, measured where its own entries fall (dense music or effects
      raise it);
    * ``best_offset_seconds`` and ``speech_seconds_at_best``: the offset that
      fits the section best (of equally good ones, the nearest to the
      correction), and ``near_speech_seconds``, the best within ``window``
      samples of the correction;
    * ``retained``: the share of the section's best above-baseline fit that is
      reached within ``window`` of the correction. Subtitles stay on screen
      after the speech ends, so a section's best fit is a plateau up to a
      second wide; ``retained`` stays near 1 on such a plateau and drops when
      another offset fits the section clearly better (a cut, an edit, drift);
    * ``edge_offset_seconds``: the latest offset that keeps ``EDGE_SHARE`` of
      that fit, where the section's subtitles start losing the beginning of
      the speech. On a plateau it marks where the speech starts, so the edges
      of the three sections show whether they need the same correction even
      when each plateau contains the proposed one.

    It reuses the speech already detected: nothing is decoded again.
    """
    import math

    import numpy as np
    from ffsubsync.constants import SAMPLE_RATE

    ref = (np.asarray(reference, dtype=float) >= 0.5).astype(float)
    sub = np.asarray(target_scaled, dtype=float) >= 0.5
    on = np.nonzero(sub)[0]
    if len(ref) == 0 or len(on) < len(SECTIONS):
        return []
    # Long enough that no shift within +-max_offset wraps around the circular correlation.
    size = 1 << math.ceil(math.log2(max(len(sub), len(ref)) + max_offset + 1))
    ref_ft = np.fft.rfft(ref, size)
    shifts = np.arange(-max_offset, max_offset + 1)
    near = np.abs(shifts - offset_samples) <= window
    found = []
    for name, part in zip(SECTIONS, np.array_split(on, len(SECTIONS)), strict=True):
        mask = np.zeros(len(sub))
        mask[part] = 1.0
        # hits[k]: speech samples under the section when it moves by shifts[k] samples
        hits = np.rint(np.fft.irfft(ref_ft * np.conj(np.fft.rfft(mask, size)), size)[shifts % size])
        top = float(hits.max())
        ties = np.flatnonzero(hits == top)
        best = int(ties[np.argmin(np.abs(shifts[ties] - offset_samples))])
        baseline = float(np.median(hits))
        close = float(hits[near].max())
        at = offset_samples + max_offset
        above = top > baseline
        edge = (
            int(shifts[np.flatnonzero(hits >= baseline + EDGE_SHARE * (top - baseline)).max()])
            if above
            else None
        )
        found.append(
            {
                "section": name,
                "subtitle_seconds": round(len(part) / SAMPLE_RATE, 2),
                "speech_seconds": round(float(hits[at]) / SAMPLE_RATE, 2)
                if 0 <= at < len(hits)
                else None,
                "baseline_seconds": round(baseline / SAMPLE_RATE, 2),
                "best_offset_seconds": round(int(shifts[best]) / SAMPLE_RATE, 2),
                "speech_seconds_at_best": round(top / SAMPLE_RATE, 2),
                "near_speech_seconds": round(close / SAMPLE_RATE, 2),
                "retained": round((close - baseline) / (top - baseline), 4) if above else None,
                "edge_offset_seconds": None if edge is None else round(edge / SAMPLE_RATE, 2),
            }
        )
    return found


# Localized consistency (v1.4.0): the method of the hybrid-sync research
# (docs/research/hybrid-auto-sync-feasibility.md, method B), unchanged.
LOCAL_SEARCH = 800  # each window is searched over +-8 s (10 ms samples)
LOCAL_ENTRY_SHARE = 0.05  # windows of 5 % of the entries, overlapping by half
LOCAL_MIN_ENTRIES = 8  # ... and never fewer entries than this
LOCAL_NEAR = 30  # "at the correction": within +-0.3 s
LOCAL_MIN_SUBTITLE = 300  # a window needs 3 s of subtitle time to be measured
LOCAL_MIN_COVER = 0.5  # ... and half of its subtitle time inside the media at most shifts


def corrected_entries(path: Path, offset_ms: int, scale: float) -> list[tuple[int, int]]:
    """``(start, end)`` in ms of every entry after the correction, as the candidate has them.

    The same arithmetic as the application's ``transform_srt`` (half-up
    rounding, starts clamped at zero), so the windows are measured on the
    timeline of the synchronized copy, i.e. on the media's own timeline.
    """
    import pysubs2

    from .timing import map_time

    subs = pysubs2.SSAFile.from_string(path.read_text(encoding="utf-8"), format_="srt")
    out = [
        (max(0, map_time(e.start, scale, offset_ms)), map_time(e.end, scale, offset_ms))
        for e in subs.events
    ]
    return sorted(out)


def _window_fit(ref: Any, entries: list[tuple[int, int]], a: int, b: int) -> dict[str, Any] | None:
    """Fit of the entries starting in samples ``[a, b)`` at every shift within ``LOCAL_SEARCH``.

    ``fit(d)`` is the share of the window's subtitle time that falls on
    detected speech when the window moves by ``d`` samples (positive: later),
    counting only subtitle time that stays inside the media. Reports the best
    fit, the median fit over all shifts (what unrelated offsets give), the
    shift of the best fit (of equally good ones, the nearest to the
    correction), ``retained`` (the share of the best above-median fit reached
    within ``LOCAL_NEAR`` of the correction) and the right end of the plateau
    around the best fit.
    """
    import numpy as np

    sel = [e for e in entries if a <= e[0] // 10 < b]
    if not sel:
        return None
    d = LOCAL_SEARCH
    lo = max(0, min(e[0] for e in sel) // 10 - d - 1)
    hi = min(len(ref), max(e[1] for e in sel) // 10 + d + 1)
    if hi - lo <= 2 * d:
        return None
    sub = np.zeros(hi - lo)
    for s, t in sel:
        sub[max(0, s // 10 - lo) : max(0, min(hi, t // 10) - lo)] = 1
    r = ref[lo:hi]
    known = np.ones(hi - lo)
    shifts = np.arange(-d, d + 1)
    size = 1 << int(np.ceil(np.log2(2 * len(sub) + 1)))
    sf = np.conj(np.fft.rfft(sub, size))
    hits = np.rint(np.fft.irfft(np.fft.rfft(r, size) * sf, size)[shifts % size])
    cover = np.rint(np.fft.irfft(np.fft.rfft(known, size) * sf, size)[shifts % size])
    total = float(sub.sum())
    base_info = {
        "lines": len(sel),
        "subtitle_seconds": round(total / 100, 1),
        "speech_seconds": round(float(r[sub > 0].sum()) / 100, 1),
    }
    ok = cover >= LOCAL_MIN_COVER * total
    if ok.sum() < len(shifts) * 0.5 or total < LOCAL_MIN_SUBTITLE:
        return {**base_info, "usable": False}
    f = np.where(ok, hits / np.maximum(cover, 1), np.nan)
    top = float(np.nanmax(f))
    base = float(np.nanmedian(f))
    ties = np.flatnonzero(f >= top - 1e-9)
    best = int(shifts[ties[np.argmin(np.abs(shifts[ties]))]])
    near = float(np.nanmax(f[np.abs(shifts) <= LOCAL_NEAR]))
    at = f[d]
    edge = None
    if top > base:
        good = np.nan_to_num(f, nan=-1) >= base + EDGE_SHARE * (top - base)
        i = int(np.flatnonzero(shifts == best)[0])
        while i + 1 < len(shifts) and good[i + 1]:
            i += 1
        edge = int(shifts[i])
    return {
        **base_info,
        "usable": True,
        "fit_at_correction": None if np.isnan(at) else round(float(at), 3),
        "top": round(top, 3),
        "base": round(base, 3),
        "best_s": best / 100,
        "edge_s": None if edge is None else edge / 100,
        "retained": round((near - base) / (top - base), 3) if top > base else None,
    }


def localized(reference: Any, entries: list[tuple[int, int]]) -> dict[str, Any]:
    """Each run of 5 % of the corrected entries aligned on its own against the detected speech.

    Windows hold ``max(8, 5 %)`` consecutive entries and overlap by half. Each
    records its entries (``first``, ``last``, 0-based), its span on the media
    timeline (``start_ms``, ``end_ms``, from the corrected entries) and its
    fit (``_window_fit``). The classification is the application's
    (``engine/localized.py``). It reuses the speech already detected.
    """
    import numpy as np

    started = time.monotonic()
    ref = (np.asarray(reference, dtype=float) >= 0.5).astype(float)
    n = len(entries)
    size = max(LOCAL_MIN_ENTRIES, int(LOCAL_ENTRY_SHARE * n))
    step = max(1, size // 2)
    windows = []
    for i in range(0, max(0, n - size // 2), step):
        part = entries[i : i + size]
        if not part:
            break
        fit = _window_fit(ref, entries, part[0][0] // 10, part[-1][0] // 10 + 1)
        windows.append(
            {
                "first": i,
                "last": i + len(part) - 1,
                "start_ms": int(part[0][0]),
                "end_ms": int(max(e[1] for e in part)),
                **(fit or {"usable": False}),
            }
        )
    # Sections shown to people: consecutive runs of two steps (about 5 % of the
    # entries each), with their span on the media timeline.
    sections = []
    for i in range(0, n, 2 * step):
        part = entries[i : i + 2 * step]
        if sections and len(part) < step:  # a short tail joins the previous section
            sections[-1].update(
                last=n - 1, end_ms=max(sections[-1]["end_ms"], *(int(e[1]) for e in part))
            )
            break
        sections.append(
            {
                "first": i,
                "last": i + len(part) - 1,
                "start_ms": int(part[0][0]),
                "end_ms": int(max(e[1] for e in part)),
            }
        )
    return {
        "version": 1,
        "entries": n,
        "window_entries": size,
        "step_entries": step,
        "sections": sections,
        "search_seconds": LOCAL_SEARCH / 100,
        "windows": windows,
        "seconds": round(time.monotonic() - started, 3),
    }


def evidence(
    reference: Any,
    target_scaled: Any,
    target_original: Any,
    offset_samples: int,
    max_offset: int,
    *,
    audio: bool = False,
    section_window: int = 30,
) -> dict[str, Any]:
    """Measured alignment evidence. None of these values is a probability.

    ``audio`` adds what the audio method is judged on (docs/auto-sync.md,
    "Quality assessment"): the overlap in seconds, so that agreement can be
    measured against the largest overlap the detected speech allows, and the
    beginning, middle and end aligned separately (``sections``).
    """
    import numpy as np
    from ffsubsync.constants import SAMPLE_RATE

    ref = np.asarray(reference, dtype=float) >= 0.5
    offsets, scores = correlation(reference, target_scaled)
    window = np.abs(offsets) <= max_offset
    w_offsets, w_scores = offsets[window], scores[window]
    best_index = int(np.argmax(w_scores))
    best_offset = int(w_offsets[best_index])
    best = float(w_scores[best_index])
    exclusion = int(RUNNER_UP_EXCLUSION_SECONDS * SAMPLE_RATE)
    others = np.abs(w_offsets - best_offset) > exclusion
    runner_up = float(w_scores[others].max()) if others.any() else None
    median = float(np.median(w_scores))
    margin = None
    if runner_up is not None and best > median:
        margin = (best - median) / max(runner_up - median, 1e-9)

    def overlap(mask: Any, shift: int) -> tuple[float | None, float, int, int]:
        """(share of subtitle time on the reference, subtitle seconds, samples in range, hits)."""
        sub = np.asarray(mask, dtype=float) >= 0.5
        positions = np.nonzero(sub)[0] + shift
        on = len(positions)
        if on == 0:
            return None, 0.0, 0, 0
        inside = positions[(positions >= 0) & (positions < len(ref))]
        hits = int(ref[inside].sum())
        return hits / on, on / SAMPLE_RATE, len(inside), hits

    after, subtitle_seconds, in_range, hits_after = overlap(target_scaled, offset_samples)
    before, _, _, hits_before = overlap(target_original, 0)
    extra: dict[str, Any] = {}
    if audio:
        extra = {
            # Seconds (10 ms samples) inside the reference timeline at the correction.
            "subtitle_seconds_in_range": round(in_range / SAMPLE_RATE, 2),
            "overlap_seconds": round(hits_after / SAMPLE_RATE, 2),
            "overlap_seconds_before": round(hits_before / SAMPLE_RATE, 2),
            "sections": sections(
                reference, target_scaled, offset_samples, max_offset, section_window
            ),
        }
    return {
        "aligner_offset_samples": best_offset,
        "aligner_score": best,
        "runner_up_score": runner_up,
        "median_score": median,
        "peak_margin": None if margin is None else round(margin, 3),
        "overlap_after": None if after is None else round(after, 4),
        "overlap_before": None if before is None else round(before, 4),
        "reference_speech_fraction": round(float(ref.mean()), 4) if len(ref) else None,
        "reference_speech_seconds": round(float(ref.sum()) / SAMPLE_RATE, 1),
        "reference_seconds": round(len(ref) / SAMPLE_RATE, 1),
        "subtitle_seconds": round(subtitle_seconds, 1),
        **extra,
    }


def speech_profile(reference: Any) -> dict[str, Any]:
    """The 100 Hz speech timeline as a zlib-compressed bit mask (``speech/sampling.py``)."""
    import base64
    import zlib

    import numpy as np

    bits = np.asarray(reference, dtype=float) >= 0.5
    packed = np.packbits(bits.astype(np.uint8), bitorder="big").tobytes()
    return {
        "version": 1,
        "rate": 100,
        "samples": int(len(bits)),
        "zlib_b64": base64.b64encode(zlib.compress(packed, 9)).decode("ascii"),
    }


# -------------------------------------------------------------------------- main


def analyze(request: dict[str, Any]) -> dict[str, Any]:
    import numpy as np
    from ffsubsync.constants import SAMPLE_RATE
    from ffsubsync.version import get_version

    started = time.monotonic()
    work = _work_dir(request)
    mode = request.get("mode")
    if mode not in ("audio", "subtitle", "embedded"):
        raise AnalysisError("invalid_request", "Unknown synchronization method")
    target = work / _name(request, "target")
    max_offset = float(request["max_offset_seconds"])
    min_speech = float(request.get("min_reference_seconds", 30.0))

    if mode == "audio":
        _emit({"event": "stage", "stage": "speech"})
        reference_speech = audio_speech(request, work)
        reference_path = work / "speech.npz"
    else:
        if mode == "embedded":
            _emit({"event": "stage", "stage": "reference"})
            reference_path = embedded_reference(request, work, _name(request, "reference"))
        else:
            reference_path = work / _name(request, "reference")
        try:
            reference_speech = _speech_from_subtitles(reference_path, 1.0)
        except Exception as exc:  # noqa: BLE001 - untrusted subtitle content
            raise AnalysisError(
                "invalid_reference", f"The reference subtitle cannot be read: {str(exc)[:200]}"
            ) from None
    speech_seconds = float((np.asarray(reference_speech) >= 0.5).sum()) / SAMPLE_RATE
    if speech_seconds < min_speech:
        raise AnalysisError(
            "insufficient_data",
            f"Only {speech_seconds:.0f} s of "
            + ("speech was detected in the audio" if mode == "audio" else "reference subtitles")
            + f"; at least {min_speech:.0f} s are needed for a trustworthy alignment",
        )

    _emit({"event": "stage", "stage": "aligning"})
    output = work / "engine.srt"
    result, capture = run_ffsubsync(
        reference_path, target, output, max_offset=max_offset, ref_is_srt=mode != "audio"
    )
    offset = result.get("offset_seconds")
    scale = result.get("framerate_scale_factor")
    if result.get("retval") or offset is None or scale is None:
        detail = "; ".join(capture.errors[-3:]) or "no alignment was produced"
        raise AnalysisError("engine_failed", f"FFsubsync could not align the subtitle: {detail}")

    _emit({"event": "stage", "stage": "evidence"})
    try:
        scaled = _speech_from_subtitles(target, float(scale))
        original = _speech_from_subtitles(target, 1.0)
    except Exception as exc:  # noqa: BLE001
        raise AnalysisError(
            "invalid_target", f"The subtitle cannot be read: {str(exc)[:200]}"
        ) from None
    offset_samples = int(round(float(offset) * SAMPLE_RATE))
    proof = evidence(
        reference_speech,
        scaled,
        original,
        offset_samples,
        int(max_offset * SAMPLE_RATE),
        audio=mode == "audio",
        section_window=round(float(request.get("section_window_seconds", 0.3)) * SAMPLE_RATE),
    )
    if mode == "audio":
        # Never fails the analysis: without it the result is "not evaluated".
        try:
            proof["localized"] = localized(
                reference_speech,
                corrected_entries(target, round(float(offset) * 1000), float(scale)),
            )
        except Exception as exc:  # noqa: BLE001 - reported, never raised
            proof["localized"] = {"version": 1, "error": type(exc).__name__}  # no paths
        # v1.4.1: the detected speech, compressed, so Advanced Speech
        # Verification can choose its samples later without decoding again.
        # A file in the work directory: the result line stays small.
        with contextlib.suppress(Exception):
            (work / "speech_profile.json").write_text(
                json.dumps(speech_profile(reference_speech)), encoding="utf-8"
            )
    return {
        "protocol": PROTOCOL_VERSION,
        "engine": "ffsubsync",
        "engine_version": get_version(),
        "mode": mode,
        "offset_seconds": float(offset),
        "scale": float(scale),
        "score": capture.score,
        "sync_was_successful": bool(result.get("sync_was_successful")),
        "engine_output": output.name if output.exists() else None,
        "evidence": proof,
        "vad": "webrtc" if mode == "audio" else None,
        "seconds": round(time.monotonic() - started, 2),
        "log": capture.lines[-40:],
    }


def check() -> int:
    """Report whether the engine and its native pieces load (Settings → System)."""
    info: dict[str, Any] = {"ok": False}
    try:
        import importlib.metadata as md
        import shutil

        import numpy  # noqa: F401
        import webrtcvad

        vad = webrtcvad.Vad(3)
        vad.is_speech(b"\x00\x00" * 480, 48000)
        from ffsubsync.version import get_version

        info.update(
            ok=bool(shutil.which("ffmpeg")) and bool(shutil.which("ffprobe")),
            engine_version=get_version(),
            webrtcvad=md.version("webrtcvad-wheels"),
            numpy=md.version("numpy"),
            ffmpeg=bool(shutil.which("ffmpeg")),
            ffprobe=bool(shutil.which("ffprobe")),
            vad="webrtc",
        )
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        info["error"] = f"{type(exc).__name__}: {exc}"[:300]
    _emit(info)
    return 0


def _die_with_parent(parent: int) -> None:
    """Linux: end this analysis if the application dies (no orphan keeps running).

    In the container the init process already ends everything when the app
    exits; this covers a hard-killed app run directly on a host.
    """
    if not sys.platform.startswith("linux"):
        return
    import ctypes
    import signal

    with contextlib.suppress(OSError, AttributeError):
        ctypes.CDLL(None, use_errno=True).prctl(1, int(signal.SIGKILL))  # PR_SET_PDEATHSIG
    if os.getppid() != parent:  # the parent died before the signal was armed
        os._exit(1)


def main() -> int:
    parent = os.getppid()
    if sys.argv[1:] == ["--check"]:
        return check()
    _die_with_parent(parent)
    raw = sys.stdin.read(65536)
    try:
        request = json.loads(raw)
        if not isinstance(request, dict) or request.get("protocol") != PROTOCOL_VERSION:
            raise AnalysisError("invalid_request", "Unsupported request")
        _apply_limits(request)
        _emit({"event": "result", **analyze(request)})
    except AnalysisError as exc:
        _emit({"event": "error", "kind": exc.kind, "message": str(exc)[:800]})
    except MemoryError:
        _emit({"event": "error", "kind": "resources", "message": "The analysis ran out of memory"})
    except (ValueError, KeyError, TypeError, OSError) as exc:
        _emit({"event": "error", "kind": "failed", "message": f"{type(exc).__name__}: {exc}"[:800]})
    return 0


if __name__ == "__main__":
    sys.exit(main())
