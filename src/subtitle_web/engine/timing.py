"""Timing transformation for external SRT subtitles.

Two callers share one implementation:

* the manual timing adjustment (v1.1): a constant offset, ``shift_srt``;
* Auto Sync (v1.3): a global linear transformation ``adjusted = scale × t +
  offset`` (``transform_srt``), where the scale corrects progressive drift
  such as a 25 fps ↔ 23.976 fps conversion. FFsubsync scales first and then
  shifts, so ``offset`` is applied to the scaled times.

The transformation rewrites only the timestamp lines, byte for byte, so the
text, formatting tags (including ones the SRT parser would drop, such as
``<font>``), cue numbers, line endings and the file's encoding are preserved
exactly. The result is then checked against the parser the CLI uses
(``pysubs2``): the same number of entries, the same text, and every timestamp
mapped by exactly the transformation (or clamped to zero, see below).
Transformed times are rounded half up to whole milliseconds; with a scale of
exactly 1 the result is identical to a plain integer shift.

Boundary rules (deterministic):

* a positive offset delays the subtitle, a negative offset advances it;
* no timestamp is ever earlier than zero: an entry that starts before zero but
  ends after zero starts at zero instead (it is "clamped" and reported);
* an entry that would end at or before zero blocks the whole operation:
  entries are never deleted;
* an entry whose duration is not positive (in the source or after clamping)
  blocks the operation, as does a timestamp beyond 99:59:59,999.

Nothing here touches the filesystem or calls OpenAI.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import asdict, dataclass, field
from typing import Any

import pysubs2

MAX_OFFSET_MS = 10 * 60 * 1000
MAX_TIMESTAMP_MS = 100 * 3_600_000 - 1  # 99:59:59,999
MAX_SUBTITLE_BYTES = 10 * 1024 * 1024
PREVIEW_ENTRIES = 6
# Auto Sync never scales by more than this (the largest common frame-rate
# conversion, 25 / 23.976, is about 4.3 %).
MAX_SCALE_DEVIATION = 0.05
# Entries shown from each of the beginning, middle and end of a transformed file.
SAMPLE_ENTRIES_PER_SECTION = 4

_TIMING = re.compile(
    rb"^(?P<lead>[ \t]*)"
    rb"(?P<h1>\d{1,3}):(?P<m1>\d{2}):(?P<s1>\d{2})(?P<sep1>[,.])(?P<ms1>\d{3})"
    rb"(?P<arrow>[ \t]*-->[ \t]*)"
    rb"(?P<h2>\d{1,3}):(?P<m2>\d{2}):(?P<s2>\d{2})(?P<sep2>[,.])(?P<ms2>\d{3})"
    rb"(?P<rest>.*)$"
)
# Anything the parser could treat as a cue timing line, even in a format the
# rewriter does not support: such files are refused rather than half-shifted.
_LOOSE_TIMING = re.compile(rb"\d+:\d+:\d+[,.:]\d+\s*-->")


class TimingError(ValueError):
    """The offset or the subtitle cannot be adjusted safely."""


@dataclass(slots=True)
class PreviewEntry:
    index: int
    original_start: int
    original_end: int
    adjusted_start: int
    adjusted_end: int
    text: str
    clamped: bool = False


@dataclass(slots=True)
class TimingResult:
    offset_ms: int
    entries: int
    encoding: str
    original_sha256: str
    result_sha256: str | None
    data: bytes | None = field(repr=False)
    clamped: int = 0
    before_zero: int = 0
    non_positive: int = 0
    beyond_max: int = 0
    blocked: str | None = None
    preview: list[PreviewEntry] = field(default_factory=list)
    boundary: list[PreviewEntry] = field(default_factory=list)
    first_start: int | None = None
    last_end: int | None = None
    scale: float = 1.0
    # Representative entries (beginning, middle and end), only when requested.
    samples: list[PreviewEntry] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.blocked is None and self.data is not None

    @property
    def changes(self) -> bool:
        return self.ok and (self.offset_ms != 0 or self.scale != 1.0)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("data")
        data["ok"] = self.ok
        data["direction"] = direction(self.offset_ms)
        return data


def direction(offset_ms: int) -> str:
    if offset_ms > 0:
        return "delay"
    if offset_ms < 0:
        return "advance"
    return "none"


def validate_scale(scale: Any) -> float:
    if isinstance(scale, bool) or not isinstance(scale, int | float) or not math.isfinite(scale):
        raise TimingError("Scale factor must be a finite number")
    scale = float(scale)
    if abs(scale - 1.0) > MAX_SCALE_DEVIATION:
        raise TimingError(
            f"Scale factor must be within ±{MAX_SCALE_DEVIATION:.0%} of 1 (got {scale:.6f})"
        )
    return scale


def map_time(value: int, scale: float, offset_ms: int) -> int:
    """``round_half_up(scale × value + offset)``; exact integer shift when scale == 1."""
    if scale == 1.0:
        return value + offset_ms
    return math.floor(scale * value + offset_ms + 0.5)


def sample_indices(count: int, per_section: int = SAMPLE_ENTRIES_PER_SECTION) -> list[int]:
    """Indices of the first, middle and last ``per_section`` entries (no duplicates)."""
    if count <= 0:
        return []
    middle = max(0, count // 2 - per_section // 2)
    picked = [
        *range(min(per_section, count)),
        *range(middle, min(count, middle + per_section)),
        *range(max(0, count - per_section), count),
    ]
    return sorted(set(picked))


def validate_offset(offset_ms: Any) -> int:
    if isinstance(offset_ms, bool) or not isinstance(offset_ms, int):
        raise TimingError("Offset must be a whole number of milliseconds")
    if abs(offset_ms) > MAX_OFFSET_MS:
        raise TimingError(f"Offset must be between -{MAX_OFFSET_MS} and {MAX_OFFSET_MS} ms")
    return offset_ms


def offset_text_short(offset_ms: int) -> str:
    """``+1.250 s`` / ``-0.100 s``."""
    return f"{'+' if offset_ms >= 0 else '-'}{abs(offset_ms) / 1000:.3f} s"


def format_ms(value: int) -> str:
    """``HH:MM:SS,mmm`` (for display)."""
    sign = "-" if value < 0 else ""
    value = abs(value)
    hours, rem = divmod(value, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{sign}{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def _to_ms(h: bytes, m: bytes, s: bytes, ms: bytes) -> int:
    minutes, seconds = int(m), int(s)
    if minutes > 59 or seconds > 59:
        raise TimingError("Subtitle contains an invalid timestamp (minutes or seconds above 59)")
    return int(h) * 3_600_000 + minutes * 60_000 + seconds * 1000 + int(ms)


def _encode_ms(value: int, hour_width: int, sep: bytes) -> bytes:
    hours, rem = divmod(value, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return (
        f"{hours:0{hour_width}d}:{minutes:02d}:{seconds:02d}".encode()
        + sep
        + (f"{millis:03d}".encode())
    )


def decode_for_parsing(data: bytes) -> tuple[str, str]:
    """Text and encoding label used only to *check* the file with the parser.

    The adjusted file keeps the original bytes and encoding; decoding never
    changes what is written.
    """
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", errors="strict"), "utf-8-sig"
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("cp1252"), "cp1252"
    except UnicodeDecodeError:
        return data.decode("latin-1"), "latin-1"


def _parse(text: str) -> list[pysubs2.SSAEvent]:
    try:
        subs = pysubs2.SSAFile.from_string(text, format_="srt")
    except Exception as exc:  # noqa: BLE001 - untrusted file content
        raise TimingError(f"Subtitle could not be parsed as SRT: {str(exc)[:200]}") from None
    return list(subs.events)


def shift_srt(data: bytes, offset_ms: int) -> TimingResult:
    """Compute the adjusted subtitle (pure function; nothing is written)."""
    return transform_srt(data, offset_ms)


def transform_srt(
    data: bytes, offset_ms: int, scale: float = 1.0, *, samples: bool = False
) -> TimingResult:
    """``adjusted = scale × t + offset_ms`` for every timestamp (pure; nothing is written).

    ``samples`` also collects representative beginning/middle/end entries.
    """
    offset_ms = validate_offset(offset_ms)
    scale = validate_scale(scale)
    original_sha = hashlib.sha256(data).hexdigest()
    if len(data) > MAX_SUBTITLE_BYTES:
        raise TimingError("Subtitle file is too large to adjust")
    if b"\x00" in data:
        raise TimingError("File contains binary data; it is not a text subtitle")
    try:
        text, encoding = decode_for_parsing(data)
    except UnicodeDecodeError as exc:
        raise TimingError("Subtitle encoding is not supported") from exc

    lines = data.splitlines(keepends=True)
    out: list[bytes] = []
    times: list[tuple[int, int, int, int, bool]] = []  # start, end, new_start, new_end, clamped
    for raw in lines:
        body = raw.rstrip(b"\r\n")
        ending = raw[len(body) :]
        match = _TIMING.match(body)
        if match is None:
            if _LOOSE_TIMING.search(body):
                raise TimingError(
                    "Subtitle contains a timing line in an unsupported format; it was not changed"
                )
            out.append(raw)
            continue
        start = _to_ms(match["h1"], match["m1"], match["s1"], match["ms1"])
        end = _to_ms(match["h2"], match["m2"], match["s2"], match["ms2"])
        new_start, new_end = map_time(start, scale, offset_ms), map_time(end, scale, offset_ms)
        clamped = False
        if new_start < 0 < new_end:
            new_start, clamped = 0, True
        times.append((start, end, new_start, new_end, clamped))
        if new_start < 0 or new_end <= 0 or new_end > MAX_TIMESTAMP_MS or new_end <= new_start:
            out.append(raw)  # result is discarded below (blocked)
            continue
        out.append(
            match["lead"]
            + _encode_ms(new_start, len(match["h1"]), match["sep1"])
            + match["arrow"]
            + _encode_ms(new_end, len(match["h2"]), match["sep2"])
            + match["rest"]
            + ending
        )

    if not times:
        raise TimingError("No subtitle entries were found")
    before_zero = sum(1 for _s, _e, _ns, ne, _c in times if ne <= 0)
    beyond = sum(1 for _s, _e, _ns, ne, _c in times if ne > MAX_TIMESTAMP_MS)
    non_positive = sum(1 for s, e, _ns, _ne, _c in times if e <= s)
    clamped_count = sum(1 for *_rest, c in times if c)

    events = _parse(text)
    result = TimingResult(
        offset_ms=offset_ms,
        entries=len(times),
        encoding=encoding,
        original_sha256=original_sha,
        result_sha256=None,
        data=None,
        clamped=clamped_count,
        before_zero=before_zero,
        non_positive=non_positive,
        beyond_max=beyond,
        first_start=min(ns for _s, _e, ns, _ne, _c in times),
        last_end=max(ne for _s, _e, _ns, ne, _c in times),
        scale=scale,
    )
    texts = [event.text for event in events]
    wanted = set(sample_indices(len(times))) if samples else set()
    for index, (start, end, new_start, new_end, clamped) in enumerate(times):
        entry = PreviewEntry(
            index=index + 1,
            original_start=start,
            original_end=end,
            adjusted_start=new_start,
            adjusted_end=new_end,
            text=_preview_text(texts[index] if index < len(texts) else ""),
            clamped=clamped,
        )
        if index < PREVIEW_ENTRIES:
            result.preview.append(entry)
        if index in wanted:
            result.samples.append(entry)
        if (clamped or new_end <= 0 or new_end > MAX_TIMESTAMP_MS or end <= start) and len(
            result.boundary
        ) < 20:
            result.boundary.append(entry)

    if len(events) != len(times):
        result.blocked = (
            f"The SRT parser found {len(events)} entries but {len(times)} timing lines were "
            "recognized; the file layout is not supported for safe adjustment"
        )
    elif before_zero:
        result.blocked = (
            f"{before_zero} entr{'y' if before_zero == 1 else 'ies'} would end at or before "
            "00:00:00,000 and would have to be deleted. Entries are never deleted: use a "
            "smaller negative offset"
        )
    elif non_positive:
        result.blocked = (
            f"{non_positive} entr{'y has' if non_positive == 1 else 'ies have'} an end time "
            "that is not after the start time; the subtitle cannot be adjusted safely"
        )
    elif beyond:
        result.blocked = "Adjusted timestamps would exceed 99:59:59,999"
    elif any(ns >= ne for _s, _e, ns, ne, _c in times):
        result.blocked = "An adjusted entry would have no duration; the subtitle cannot be changed"
    if result.blocked is not None:
        return result

    adjusted = b"".join(out)
    _verify(adjusted, encoding, events, offset_ms, scale)
    result.data = adjusted
    result.result_sha256 = hashlib.sha256(adjusted).hexdigest()
    return result


def _verify(
    adjusted: bytes,
    encoding: str,
    original: list[pysubs2.SSAEvent],
    offset: int,
    scale: float = 1.0,
) -> None:
    """The adjusted file must parse to the same entries, each mapped by the transformation."""
    raw = adjusted[3:] if encoding == "utf-8-sig" else adjusted
    text = raw.decode("utf-8" if encoding == "utf-8-sig" else encoding)
    events = _parse(text)
    if len(events) != len(original):
        raise TimingError("Adjusted subtitle failed validation (entry count changed)")
    for before, after in zip(original, events, strict=True):
        if after.text != before.text:
            raise TimingError("Adjusted subtitle failed validation (text changed)")
        start = map_time(before.start, scale, offset)
        if after.start != max(0, start) or after.end != map_time(before.end, scale, offset):
            raise TimingError("Adjusted subtitle failed validation (unexpected timestamps)")
        if after.end <= after.start or after.start < 0:
            raise TimingError("Adjusted subtitle failed validation (invalid duration)")


def _preview_text(text: str) -> str:
    plain = re.sub(r"\{[^}]*\}", "", text).replace("\\N", " / ").replace("\\n", " / ")
    plain = " ".join(plain.split())
    return plain[:160]
