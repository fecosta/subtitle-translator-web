"""Timing relationship between an English reference and a PT-BR candidate (v1.4.1).

Indirect verification checks the English reference's *words* against the
English audio and transfers the result to the PT-BR candidate only when the
two subtitles have the same timing, cue for cue. That is the case the
research found for 7 of 8 PT-BR subtitles (translations keep their source's
timing; every line start within 20 ms). It verifies timestamps, never
translation accuracy.

The relationship is measured between the **corrected PT-BR candidate** and
the **English reference as it is in the library**, over the complete
subtitle: the same number of cues, both in time order, and one deterministic
transformation (one offset and one of Auto Sync's own scales) that maps every
English start and every English end to the candidate's within
``TOLERANCE_MS``. Nothing is assumed about which of the two was corrected:

* the English file has the PT-BR file's original timing, so the candidate's
  correction maps it onto the candidate (offset and scale of the analysis);
* the English file already has the candidate's timing (offset 0, scale 1);
* any other single offset/scale found to fit every cue.

When no such transformation exists (missing or additional cues, a stretch
timed differently, another cut or episode), nothing is transferred. Filenames,
durations, language codes, cue counts or a few matching timestamps are never
enough on their own.

The verification then reads the English text at the candidate's own
timestamps (they differ from the mapped English ones by at most the
tolerance), so its evidence is about the candidate.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from typing import Any

import pysubs2

from ..engine.autosync import ALLOWED_SCALES
from ..engine.timing import TimingError, decode_for_parsing
from .matching import Entry

TOLERANCE_MS = 20
MAX_REFERENCE_BYTES = 5 * 1024 * 1024


@dataclass(slots=True)
class Cue:
    start: int
    end: int
    text: str


@dataclass(slots=True)
class Relation:
    related: bool
    reason: str
    cues: int = 0
    reference_cues: int = 0
    scale: float | None = None
    offset_ms: int | None = None
    max_start_diff_ms: int | None = None
    max_end_diff_ms: int | None = None
    kind: str | None = None  # same_as_original | same_as_candidate | transformed
    first_difference: dict[str, Any] | None = None
    entries: list[Entry] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "related": self.related,
            "reason": self.reason,
            "cues": self.cues,
            "reference_cues": self.reference_cues,
            "scale": self.scale,
            "offset_ms": self.offset_ms,
            "max_start_diff_ms": self.max_start_diff_ms,
            "max_end_diff_ms": self.max_end_diff_ms,
            "kind": self.kind,
            "first_difference": self.first_difference,
            "tolerance_ms": TOLERANCE_MS,
        }


def parse_cues(data: bytes) -> list[Cue]:
    """Cues in file order (raises ``TimingError`` for unreadable subtitles)."""
    if len(data) > MAX_REFERENCE_BYTES:
        raise TimingError("The subtitle is too large")
    if b"\x00" in data:
        raise TimingError("The file contains binary data; it is not a text subtitle")
    try:
        text, _encoding = decode_for_parsing(data)
        subs = pysubs2.SSAFile.from_string(text, format_="srt")
    except Exception as exc:  # noqa: BLE001 - untrusted content
        raise TimingError(f"The subtitle cannot be parsed: {str(exc)[:200]}") from None
    return [Cue(int(e.start), int(e.end), e.plaintext) for e in subs.events]


def _ordered(cues: list[Cue]) -> bool:
    return all(a.start <= b.start for a, b in zip(cues, cues[1:], strict=False))


def _fit(reference: list[Cue], candidate: list[Cue], scale: float) -> tuple[int, int, int]:
    """Offset (median) and the largest start and end differences after mapping."""
    offset = round(
        statistics.median(
            c.start - scale * r.start for r, c in zip(reference, candidate, strict=True)
        )
    )
    starts = max(
        abs(round(scale * r.start + offset) - c.start)
        for r, c in zip(reference, candidate, strict=True)
    )
    ends = max(
        abs(round(scale * r.end + offset) - c.end)
        for r, c in zip(reference, candidate, strict=True)
    )
    return offset, starts, ends


def relate(
    reference: list[Cue],
    candidate: list[Cue],
    *,
    analysis_offset_ms: int,
    analysis_scale: float,
) -> Relation:
    """Whether ``reference`` (English, as in the library) has ``candidate``'s timing."""
    n, m = len(candidate), len(reference)
    if n == 0 or m == 0:
        return Relation(False, "One of the subtitles has no cues", n, m)
    if n != m:
        return Relation(
            False,
            f"The English subtitle has {m} cues and the PT-BR subtitle {n}: missing or "
            "additional cues mean their timing cannot be matched cue for cue",
            n,
            m,
        )
    if not _ordered(reference) or not _ordered(candidate):
        return Relation(False, "The cues are not in time order in one of the subtitles", n, m)
    best: tuple[float, int, int, int] | None = None
    # Auto Sync's own scales only, the plain shift first.
    for scale in sorted(ALLOWED_SCALES, key=lambda s: abs(s - 1.0)):
        offset, starts, ends = _fit(reference, candidate, scale)
        if best is None or max(starts, ends) < max(best[2], best[3]):
            best = (scale, offset, starts, ends)
        if starts <= TOLERANCE_MS and ends <= TOLERANCE_MS:
            if scale == 1.0 and abs(offset) <= TOLERANCE_MS:
                kind = "same_as_candidate"
            elif (
                abs(scale - analysis_scale) < 1e-9
                and abs(offset - analysis_offset_ms) <= TOLERANCE_MS
            ):
                kind = "same_as_original"
            else:
                kind = "transformed"
            entries = [
                Entry(index=i + 1, start_ms=c.start, end_ms=c.end, text=r.text)
                for i, (r, c) in enumerate(zip(reference, candidate, strict=True))
                if r.text.strip()
            ]
            reason = {
                "same_as_candidate": "The English subtitle already has the synchronized PT-BR "
                "timing, cue for cue",
                "same_as_original": "The English subtitle has the PT-BR subtitle's original "
                "timing, cue for cue; the same correction gives the synchronized timing",
                "transformed": "One offset and scale map every English cue onto the "
                "synchronized PT-BR cue",
            }[kind]
            return Relation(
                True,
                reason,
                n,
                m,
                scale=scale,
                offset_ms=offset,
                max_start_diff_ms=starts,
                max_end_diff_ms=ends,
                kind=kind,
                entries=entries,
            )
    assert best is not None
    scale, offset, starts, ends = best
    first = next(
        (
            {
                "cue": i + 1,
                "start_diff_ms": round(scale * r.start + offset) - c.start,
                "end_diff_ms": round(scale * r.end + offset) - c.end,
                "at_ms": c.start,
            }
            for i, (r, c) in enumerate(zip(reference, candidate, strict=True))
            if abs(round(scale * r.start + offset) - c.start) > TOLERANCE_MS
            or abs(round(scale * r.end + offset) - c.end) > TOLERANCE_MS
        ),
        None,
    )
    differing = sum(
        1
        for r, c in zip(reference, candidate, strict=True)
        if abs(round(scale * r.start + offset) - c.start) > TOLERANCE_MS
        or abs(round(scale * r.end + offset) - c.end) > TOLERANCE_MS
    )
    return Relation(
        False,
        f"The timing differs: {differing} of {n} cues do not line up within {TOLERANCE_MS} ms "
        "under any single offset and scale",
        n,
        m,
        scale=scale,
        offset_ms=offset,
        max_start_diff_ms=starts,
        max_end_diff_ms=ends,
        first_difference=first,
    )
