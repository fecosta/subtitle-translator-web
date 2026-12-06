"""Sampled English text verification (v1.4.1): research method E, ported.

The rule and its thresholds come from the Hybrid Auto Sync research
(docs/research/hybrid-auto-sync-feasibility.md, method E): chosen on the
calibration media only and evaluated unchanged on held-out media. They are not
recalibrated here.

* Subtitle lines are matched **in order** to the words whisper.cpp recognized
  in the same 30 s window: a line (normalized, at least 2 words and 8
  characters) is compared with every run of ``len - 1``, ``len`` or
  ``len + 1`` recognized words that starts within ``HORIZON_MS`` of the line,
  and the most similar run counts as a match when its character similarity is
  at least ``MIN_SIMILARITY``.
* A match's timing difference is the first matched word's DTW timestamp
  minus the line's start (positive: the speech comes later).
* A window with at least ``MIN_WINDOW_MATCHES`` matches is *usable*; its
  median difference is compared with the median of all matches.

Verdicts: fewer than ``MIN_MATCHES`` matches or fewer than ``MIN_USABLE``
usable windows: **insufficient**. A usable window whose median is at least
``MAX_DEVIATION_S`` from the overall median: **mismatch**. Otherwise, with at
least ``MIN_USABLE_SUPPORTED`` usable windows: **supported**; with fewer:
**insufficient**.

Three narrow departures from the research code, each a correctness
requirement of the product, each switchable for the evaluation (``Rules``):

1. ``exclusive_words``: a recognized word is never evidence for two lines
   (the research only required the next match to *start* after the previous
   one's first word, so overlapping runs could share words).
2. ``strip_speaker_labels``: a leading upper-case speaker label
   (``JOHN: ...``) is removed before matching, like the SDH notes the
   research already removed.
3. ``absolute_check``: the rule compares windows with each other, so a
   subtitle that is off by the same amount everywhere would look consistent.
   With enough evidence, an overall median at least ``MAX_DEVIATION_S`` from
   zero is also a mismatch. The research's correct alignments had overall
   medians of +0.20 to +0.40 s (DTW timestamps are late), far from the limit.

Nothing here is a probability. Matching is approximate by design: a match
means the words are similar enough to place the line in time, not that every
word was recognized or that the subtitle is a faithful transcript.
"""

from __future__ import annotations

import difflib
import json
import re
import statistics
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

ALGORITHM_VERSION = 1

MIN_SIMILARITY = 0.6
HORIZON_MS = 10_000
MIN_LINE_WORDS = 2
MIN_LINE_CHARS = 8
MIN_WINDOW_MATCHES = 2
MIN_MATCHES = 6
MIN_USABLE = 2
MIN_USABLE_SUPPORTED = 4
MAX_DEVIATION_S = 1.5

SUPPORTED, MISMATCH, INSUFFICIENT = "supported", "mismatch", "insufficient"

_PUNCT = re.compile(r"[^\w\s']", re.UNICODE)
_MARKUP = re.compile(r"<[^>]+>|\{[^}]+\}|\[[^\]]*\]|\([^)]*\)")
# A leading speaker label: upper-case name (letters, digits, spaces, . ' -) and a colon.
_SPEAKER = re.compile(r"^\s*[-–—]?\s*[A-Z][A-Z0-9 .'\-]{0,30}:\s+", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class Rules:
    """Switches for the three documented departures (all on in the product)."""

    exclusive_words: bool = True
    strip_speaker_labels: bool = True
    absolute_check: bool = True


PRODUCT = Rules()
RESEARCH = Rules(exclusive_words=False, strip_speaker_labels=False, absolute_check=False)


def norm(text: str, *, speaker_labels: bool = False) -> str:
    """Lower case, no accents, markup, SDH notes or punctuation (apostrophes kept)."""
    if speaker_labels:
        text = _SPEAKER.sub(" ", text)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = _MARKUP.sub(" ", text)  # tags, {\an8}, [music], (laughs)
    text = text.replace("’", "'")
    return " ".join(_PUNCT.sub(" ", text).split())


# ------------------------------------------------------------- whisper output


@dataclass(slots=True)
class Word:
    text: str
    norm: str
    start_ms: float  # token offsets (window-relative + base)
    end_ms: float
    dtw_ms: float | None  # DTW timestamp of the first token, when available
    probability: float

    @property
    def time_ms(self) -> float:
        return self.dtw_ms if self.dtw_ms is not None else self.start_ms


class TranscriptError(ValueError):
    """The recognizer's output cannot be read (message is safe to show)."""


def _no_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name}")  # NaN / Infinity are not whisper.cpp output


def words_from_json(data: bytes, base_ms: float) -> list[Word]:
    """Words of a whisper.cpp ``-ojf`` transcript, on the media timeline.

    A token whose text begins with a space starts a new word; special tokens
    (``[_BEG_]``, ``[_TT_…]``) are skipped. Times are window-relative in the
    output and moved by ``base_ms`` (the window's start). The JSON may contain
    invalid UTF-8 where a token splits a multi-byte character, so it is
    decoded tolerantly. Words that normalize to nothing (``[Music]``) are
    dropped.
    """
    try:
        doc = json.loads(data.decode("utf-8", "replace"), parse_constant=_no_constant)
    except ValueError:
        raise TranscriptError("The transcript is not valid JSON") from None
    segments = doc.get("transcription") if isinstance(doc, dict) else None
    if not isinstance(segments, list):
        raise TranscriptError("The transcript has no segments")
    out: list[dict[str, Any]] = []
    for segment in segments:
        tokens = segment.get("tokens") if isinstance(segment, dict) else None
        if not isinstance(tokens, list):
            continue
        for token in tokens:
            if not isinstance(token, dict):
                continue
            text = token.get("text")
            offsets = token.get("offsets") or {}
            if not isinstance(text, str) or text.startswith("[_") or not text.strip():
                continue
            try:
                start = base_ms + float(offsets["from"])
                end = base_ms + float(offsets["to"])
                p = float(token.get("p", 0.0))
            except (KeyError, TypeError, ValueError):
                continue
            dtw = token.get("t_dtw", -1)
            dtw_ms = (
                base_ms + float(dtw) * 10
                if isinstance(dtw, (int, float)) and not isinstance(dtw, bool) and dtw >= 0
                else None
            )
            if text.startswith(" ") or not out:
                out.append({"w": text.strip(), "start": start, "end": end, "dtw": dtw_ms, "p": [p]})
            else:
                out[-1]["w"] += text
                out[-1]["end"] = end
                out[-1]["p"].append(p)
    words = []
    for w in out:
        n = norm(w["w"])
        if n:
            words.append(
                Word(
                    text=w["w"],
                    norm=n,
                    start_ms=w["start"],
                    end_ms=w["end"],
                    dtw_ms=w["dtw"],
                    probability=sum(w["p"]) / len(w["p"]),
                )
            )
    return words


# ------------------------------------------------------------------- matching


@dataclass(frozen=True, slots=True)
class Entry:
    """One subtitle line on the candidate's (media) timeline."""

    index: int  # 1-based cue number in the subtitle
    start_ms: int
    end_ms: int
    text: str


@dataclass(slots=True)
class Match:
    entry: Entry
    line: str  # normalized subtitle text
    heard: str  # recognized words of the match (normalized)
    ratio: float
    heard_ms: float
    first_word: int
    word_count: int

    @property
    def diff_s(self) -> float:
        return round((self.heard_ms - self.entry.start_ms) / 1000, 2)

    @property
    def exact(self) -> bool:
        return self.ratio >= 0.999


def matchable(text: str, rules: Rules = PRODUCT) -> str | None:
    line = norm(text, speaker_labels=rules.strip_speaker_labels)
    tokens = line.split()
    if len(tokens) < MIN_LINE_WORDS or len(line) < MIN_LINE_CHARS:
        return None
    return line


def match_window(
    words: Sequence[Word],
    entries: Iterable[Entry],
    a_ms: float,
    b_ms: float,
    rules: Rules = PRODUCT,
) -> list[Match]:
    """Ordered approximate matching of the lines starting in ``[a_ms, b_ms)``."""
    out: list[Match] = []
    j0 = 0
    for entry in entries:
        s = entry.start_ms
        if not (a_ms <= s < b_ms):
            continue
        line = matchable(entry.text, rules)
        if line is None:
            continue
        size = len(line.split())
        best: tuple[float, int, int] | None = None
        for j in range(j0, len(words)):
            w = words[j]
            if w.start_ms < s - HORIZON_MS:
                continue
            if w.start_ms > s + HORIZON_MS:
                break
            for length in (size - 1, size, size + 1):
                if length < 1 or j + length > len(words):
                    continue
                candidate = " ".join(x.norm for x in words[j : j + length])
                ratio = difflib.SequenceMatcher(None, line, candidate, autojunk=False).ratio()
                if best is None or ratio > best[0]:
                    best = (ratio, j, length)
        if best and best[0] >= MIN_SIMILARITY:
            ratio, j, length = best
            out.append(
                Match(
                    entry=entry,
                    line=line,
                    heard=" ".join(x.norm for x in words[j : j + length]),
                    ratio=round(ratio, 3),
                    heard_ms=words[j].time_ms,
                    first_word=j,
                    word_count=length,
                )
            )
            # Ordered: the next line matches after this one (and, in the
            # product, after every word this match used).
            j0 = j + length if rules.exclusive_words else j + 1
    return out


# ---------------------------------------------------------------------- rule


@dataclass(slots=True)
class WindowResult:
    matches: list[Match]
    median_s: float | None  # None: fewer than MIN_WINDOW_MATCHES matches (not usable)
    deviation_s: float | None = None  # from the overall median, for usable windows
    inconsistent: bool = False

    @property
    def usable(self) -> bool:
        return self.median_s is not None


@dataclass(slots=True)
class Verdict:
    status: str
    reason: str
    matches: int
    usable: int
    overall_median_s: float | None
    windows: list[WindowResult]


def judge(windows: list[list[Match]], rules: Rules = PRODUCT) -> Verdict:
    """The research rule (``rules.text``) over the matches of each window."""
    results: list[WindowResult] = []
    diffs: list[float] = []
    for matches in windows:
        d = [m.diff_s for m in matches]
        diffs += d
        median = statistics.median(d) if len(d) >= MIN_WINDOW_MATCHES else None
        results.append(WindowResult(matches=matches, median_s=median))
    usable = [r for r in results if r.usable]
    if len(diffs) < MIN_MATCHES or len(usable) < MIN_USABLE:
        return Verdict(
            INSUFFICIENT,
            f"{len(diffs)} matched line(s) in {len(usable)} usable sample(s); at least "
            f"{MIN_MATCHES} lines in {MIN_USABLE} samples are needed",
            len(diffs),
            len(usable),
            statistics.median(diffs) if diffs else None,
            results,
        )
    overall = statistics.median(diffs)
    for r in usable:
        r.deviation_s = round(r.median_s - overall, 2)  # type: ignore[operator]
        r.inconsistent = abs(r.median_s - overall) >= MAX_DEVIATION_S  # type: ignore[operator]
    flagged = [r for r in usable if r.inconsistent]
    if flagged:
        return Verdict(
            MISMATCH,
            f"{len(flagged)} sampled part(s) differ by at least {MAX_DEVIATION_S} s from the "
            "timing of the other matched lines",
            len(diffs),
            len(usable),
            overall,
            results,
        )
    if rules.absolute_check and abs(overall) >= MAX_DEVIATION_S:
        return Verdict(
            MISMATCH,
            f"The matched dialogue is {abs(overall):.1f} s "
            f"{'later' if overall > 0 else 'earlier'} than the subtitle in every sampled part",
            len(diffs),
            len(usable),
            overall,
            results,
        )
    if len(usable) < MIN_USABLE_SUPPORTED:
        return Verdict(
            INSUFFICIENT,
            f"Only {len(usable)} of the samples had enough matched lines; "
            f"{MIN_USABLE_SUPPORTED} are needed to support the timing",
            len(diffs),
            len(usable),
            overall,
            results,
        )
    return Verdict(
        SUPPORTED,
        f"{len(diffs)} matched lines in {len(usable)} samples follow the subtitle's timing",
        len(diffs),
        len(usable),
        overall,
        results,
    )
