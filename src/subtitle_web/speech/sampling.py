"""Where to listen: six 30 s audio samples on the candidate's timeline (v1.4.1).

The research's window strategy (docs/research/hybrid-auto-sync-feasibility.md,
"Sampled windows"), unchanged: around 5, 25, 50, 75, 90 and 97 % of the
subtitle's dialogue lines, choose the start (two seconds before a line within
±2 % of the lines) whose 30 s hold at least 5 complete lines and 5 s of
detected speech and maximize detected speech × subtitle time. When no start
near a target qualifies, the search widens to −6 % … +3 % of the lines; when
still none does, the first candidate is kept and marked, so the limitation is
reported instead of hidden. Windows never extend past the end of the media.

Detected speech is the analysis's own WebRTC VAD timeline (100 samples per
second), stored with the analysis as a compressed bit mask
(``speech_profile``); nothing is decoded again to choose the windows. The
subtitle lines are the candidate's (corrected) ones, so every position is on
the media timeline.
"""

from __future__ import annotations

import base64
import zlib
from array import array
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .matching import Entry

TARGETS = (0.05, 0.25, 0.50, 0.75, 0.90, 0.97)
WINDOW_SECONDS = 30.0
LEAD_SECONDS = 2.0
SEARCH_SHARE = 0.02
WIDE_BEFORE, WIDE_AFTER = 0.06, 0.03
MIN_LINES = 5
MIN_SPEECH_SECONDS = 5.0
RATE = 100  # VAD samples per second
PROFILE_VERSION = 1
MAX_PROFILE_SAMPLES = 6 * 3600 * RATE  # 6 h, far above ST_SYNC_MAX_MEDIA_MINUTES


# ----------------------------------------------------------- speech profile


def encode_profile(speech: Sequence[float] | Any) -> dict[str, Any]:
    """Compress a 100 Hz speech timeline (values >= 0.5 are speech) into a stored profile."""
    bits = bytearray(1 if float(v) >= 0.5 else 0 for v in speech)
    packed = bytearray((len(bits) + 7) // 8)
    for i, bit in enumerate(bits):
        if bit:
            packed[i >> 3] |= 0x80 >> (i & 7)
    return {
        "version": PROFILE_VERSION,
        "rate": RATE,
        "samples": len(bits),
        "zlib_b64": base64.b64encode(zlib.compress(bytes(packed), 9)).decode("ascii"),
    }


class ProfileError(ValueError):
    pass


def decode_profile(profile: dict[str, Any] | None) -> bytearray:
    """The stored speech timeline as one byte (0/1) per 10 ms sample."""
    if not isinstance(profile, dict) or profile.get("version") != PROFILE_VERSION:
        raise ProfileError("No speech timeline is stored with this analysis")
    if profile.get("rate") != RATE:
        raise ProfileError("Unexpected speech timeline rate")
    samples = profile.get("samples")
    if not isinstance(samples, int) or not 0 < samples <= MAX_PROFILE_SAMPLES:
        raise ProfileError("Unexpected speech timeline length")
    try:
        decompressor = zlib.decompressobj()
        packed = decompressor.decompress(
            base64.b64decode(profile["zlib_b64"], validate=True), (samples + 7) // 8 + 1
        )
    except (KeyError, ValueError, TypeError, zlib.error):
        raise ProfileError("The stored speech timeline is damaged") from None
    if len(packed) != (samples + 7) // 8:
        raise ProfileError("The stored speech timeline is damaged")
    out = bytearray(samples)
    for i in range(samples):
        if packed[i >> 3] & (0x80 >> (i & 7)):
            out[i] = 1
    return out


def _prefix(values: Sequence[int] | bytearray) -> array:
    sums = array("I", [0]) * (len(values) + 1)
    total = 0
    for i, v in enumerate(values):
        total += v
        sums[i + 1] = total
    return sums


# ------------------------------------------------------------------- windows


@dataclass(slots=True)
class Window:
    target: float
    start_ms: int
    duration_ms: int
    lines: int
    speech_seconds: float
    subtitle_seconds: float
    expanded: bool
    qualified: bool  # at least MIN_LINES lines and MIN_SPEECH_SECONDS of speech

    @property
    def end_ms(self) -> int:
        return self.start_ms + self.duration_ms

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "lines": self.lines,
            "speech_seconds": self.speech_seconds,
            "subtitle_seconds": self.subtitle_seconds,
            "expanded": self.expanded,
            "qualified": self.qualified,
        }


def select_windows(entries: Sequence[Entry], speech: bytearray) -> list[Window]:
    """Six windows chosen as in the research (``windows.py``), on the media timeline.

    ``entries`` are the candidate's dialogue lines (non-empty text) sorted by
    start; ``speech`` the analysis's VAD timeline. A target with no possible
    start (the media ends first) gets no window.
    """
    ev = sorted(entries, key=lambda e: e.start_ms)
    n = len(ev)
    length = len(speech)
    if n == 0 or length == 0:
        return []
    sub = bytearray(length)
    for e in ev:
        lo, hi = max(0, e.start_ms // 10), min(length, e.end_ms // 10)
        if hi > lo:
            sub[lo:hi] = b"\x01" * (hi - lo)
    speech_sum, sub_sum = _prefix(speech), _prefix(sub)
    starts = [e.start_ms for e in ev]
    ends = [e.end_ms for e in ev]

    def score(e: Entry) -> tuple[float, float, int, float, float] | None:
        a = max(0.0, e.start_ms / 1000 - LEAD_SECONDS)
        b = a + WINDOW_SECONDS
        if b * RATE > length:
            return None
        i, j = int(a * RATE), int(b * RATE)
        lines = sum(1 for s, t in zip(starts, ends, strict=True) if a <= s / 1000 and t / 1000 <= b)
        sp = (speech_sum[j] - speech_sum[i]) / RATE
        sc = (sub_sum[j] - sub_sum[i]) / RATE
        value = sp * sc if lines >= MIN_LINES and sp >= MIN_SPEECH_SECONDS else 0.0
        return value, a, lines, sp, sc

    windows: list[Window] = []
    for p in TARGETS:
        lo, hi = max(0, int((p - SEARCH_SHARE) * n)), min(n - 1, int((p + SEARCH_SHARE) * n))
        best = None
        for e in ev[lo : hi + 1]:
            s = score(e)
            if s is not None and (best is None or s[0] > best[0]):
                best = s
        expanded = False
        if best is None or best[0] == 0:
            expanded = True
            for e in ev[max(0, int((p - WIDE_BEFORE) * n)) : min(n, int((p + WIDE_AFTER) * n))]:
                s = score(e)
                if s is not None and (best is None or s[0] > best[0]):
                    best = s
        if best is None:
            continue  # no 30 s window fits before the end of the media
        value, a, lines, sp, sc = best
        windows.append(
            Window(
                target=p,
                start_ms=int(round(a * 1000)),
                duration_ms=int(WINDOW_SECONDS * 1000),
                lines=lines,
                speech_seconds=round(sp, 1),
                subtitle_seconds=round(sc, 1),
                expanded=expanded,
                qualified=value > 0,
            )
        )
    return windows
