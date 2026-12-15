"""Subtitle content language detection (offline, deterministic, conservative).

The subtitle itself is never modified and its text is never stored or logged:
only the verdict and counts are kept.

Pipeline: decode (``decode_for_parsing``) → parse (pysubs2) → keep dialogue only
(no timestamps, cue numbers, markup, music notes, speaker labels, ``[sound]``
cues; repeated cues such as credits are counted once) → take up to
``MAX_WINDOWS`` samples spread evenly over the file → detect each sample with
py3langid (bundled model, no network) → decide by majority.

Policy (never a guess):

* a sample votes only when its language is identified with probability
  ``>= MIN_CONFIDENCE`` and a margin ``>= MIN_MARGIN`` over the runner-up;
* the dominant language must account for ``>= DOMINANT_SHARE`` of the sampled
  letters and win in ``>= 2`` samples, otherwise the file is *mixed*;
* too little dialogue, mixed, low confidence or an unparseable file is
  ``inconclusive``; an error is never a ``mismatch``;
* ``match`` / ``mismatch`` compare the detected *language family* with the
  declared one. Brazilian and European Portuguese are both ``pt``: this module
  never claims a Brazilian variant is proven.
"""

from __future__ import annotations

import hashlib
import io
import lzma
import re
import threading
from dataclasses import dataclass, field
from functools import lru_cache
from importlib import metadata
from typing import Any

import pysubs2

from .timing import MAX_SUBTITLE_BYTES, decode_for_parsing

__all__ = [
    "DETECTOR_VERSION",
    "MATCH",
    "MAX_DETECTOR_CHARS",
    "MAX_FILE_BYTES",
    "MISMATCH",
    "NOT_CHECKED",
    "INCONCLUSIVE",
    "Verdict",
    "content_sha256",
    "declared_family",
    "detect_language",
    "language_name",
]

NOT_CHECKED = "not_checked"
MATCH = "match"
MISMATCH = "mismatch"
INCONCLUSIVE = "inconclusive"

# --- explicit limits --------------------------------------------------------
# Largest subtitle read for verification (same bound as every other subtitle read).
MAX_FILE_BYTES = MAX_SUBTITLE_BYTES
# Samples taken from a file and the most text each one passes to the detector.
MAX_WINDOWS = 6
WINDOW_MAX_CHARS = 600
MAX_DETECTOR_CHARS = MAX_WINDOWS * WINDOW_MAX_CHARS
# Minimum usable dialogue: distinct cues, letters per sample, samples and letters overall.
MIN_CUES = 6
# A sample spans at least this many cues, so small files give fewer samples.
CUES_PER_WINDOW = 8
MIN_WINDOW_LETTERS = 40
MIN_WINDOWS = 2
MIN_TOTAL_LETTERS = 100
# Decision thresholds.
MIN_CONFIDENCE = 0.90
MIN_MARGIN = 0.50
DOMINANT_SHARE = 0.85
MIN_AGREEING_WINDOWS = 2

# Bump when the sampling or the decision policy changes: cached results are
# discarded and the inventory is re-evaluated.
POLICY_VERSION = 1

# Detected languages that are routinely confused with the declared one (Galician
# for Portuguese): never proof of a wrong file, so the result stays inconclusive.
_CONFUSABLE: dict[str, frozenset[str]] = {
    "pt": frozenset({"gl"}),
    "gl": frozenset({"pt", "es"}),
    "es": frozenset({"gl", "ca"}),
    "ca": frozenset({"es"}),
}

_ALIASES = {
    "por": "pt",
    "pob": "pt",
    "ptbr": "pt",
    "eng": "en",
    "english": "en",
    "spa": "es",
    "fra": "fr",
    "fre": "fr",
    "deu": "de",
    "ger": "de",
    "pol": "pl",
    "ita": "it",
    "nld": "nl",
    "dut": "nl",
    "rus": "ru",
}
_NAMES = {
    "en": "English",
    "pt": "Portuguese",
    "pl": "Polish",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "nl": "Dutch",
    "ru": "Russian",
    "gl": "Galician",
    "ca": "Catalan",
    "ro": "Romanian",
    "sv": "Swedish",
    "tr": "Turkish",
    "ja": "Japanese",
    "zh": "Chinese",
    "ko": "Korean",
    "ar": "Arabic",
}

_lock = threading.Lock()


@lru_cache(maxsize=1)
def _detector_version() -> str:
    try:
        version = metadata.version("py3langid")
    except metadata.PackageNotFoundError:  # pragma: no cover - dependency is required
        version = "unknown"
    return f"py3langid-{version}/policy-{POLICY_VERSION}"


DETECTOR_VERSION = _detector_version()


def declared_family(tag: str | None) -> str | None:
    """Language family of a declared tag (``pt-BR``, ``por``, ``en`` …), or ``None``."""
    value = (tag or "").strip().lower().replace("_", "-")
    if not value or value in {"und", "unk", "mis", "mul", "zxx", "unknown", "none"}:
        return None
    primary = value.split("-")[0]
    return _ALIASES.get(value) or _ALIASES.get(primary) or primary


def language_name(code: str | None) -> str:
    if not code:
        return "unknown"
    return _NAMES.get(code, code.upper())


def content_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@lru_cache(maxsize=1)
def _identifier() -> Any:
    """The bundled model, unpacked in memory.

    py3langid's own loader (``from_model_file``) unpacks it through a temporary file of
    65 MiB, which does not fit the container's 64 MiB ``/tmp``. Same arrays and same
    constructor as that loader; py3langid is pinned to an exact version.
    """
    import numpy as np
    from py3langid.langid import MODEL_DIR, MODEL_FILE, LanguageIdentifier
    from py3langid.modelio import _to_array

    with lzma.open(MODEL_DIR / MODEL_FILE) as packed:
        unpacked = io.BytesIO(packed.read())
    with np.load(unpacked, allow_pickle=False) as model:
        return LanguageIdentifier(
            model["ptc"],
            model["pc"],
            model["classes"].tolist(),
            _to_array(model["nextmove"]),
            model["out_feat"].tolist(),
            norm_probs=True,
            tk_row=_to_array(model["nextmove_row"]),
        )


def _rank(text: str) -> list[tuple[str, float]]:
    """Languages and probabilities for ``text``, best first (the one detector call)."""
    with _lock:  # the identifier is not documented as thread-safe
        return [(lang, float(prob)) for lang, prob in _identifier().rank(text)[:3]]


# ---------------------------------------------------------------------------
# Dialogue extraction
# ---------------------------------------------------------------------------

_HTML = re.compile(r"<[^>]{0,200}>")
_BRACKETED = re.compile(r"\[[^\]]{0,200}\]|\([^)]{0,200}\)|\{[^}]{0,200}\}")
_SPEAKER = re.compile(r"^\s*[-–]?\s*[A-ZÀ-Ý0-9][A-ZÀ-Ý0-9 .'_-]{0,24}:\s+")
_MUSIC = re.compile(r"[♪♫♬#*]+")


class UnreadableSubtitle(Exception):
    """The file could not be read as an SRT (a verification error, never a mismatch)."""


def dialogue_cues(data: bytes) -> tuple[list[str], str]:
    """Distinct dialogue cues in file order, and the encoding used to read them."""
    if len(data) > MAX_FILE_BYTES:
        raise UnreadableSubtitle("The subtitle is too large to verify")
    if b"\x00" in data:
        raise UnreadableSubtitle("The subtitle contains binary data")
    text, encoding = decode_for_parsing(data)
    try:
        events = pysubs2.SSAFile.from_string(text, format_="srt").events
    except Exception as exc:  # noqa: BLE001 - untrusted file content
        raise UnreadableSubtitle(
            f"The subtitle could not be parsed ({type(exc).__name__})"
        ) from None
    cues: list[str] = []
    seen: set[str] = set()
    for event in events:
        lines = []
        for raw in event.plaintext.splitlines():
            line = _MUSIC.sub(" ", _BRACKETED.sub(" ", _HTML.sub(" ", raw)))
            line = _SPEAKER.sub("", line).strip(" -–\t")
            if sum(ch.isalpha() for ch in line) >= 2:
                lines.append(" ".join(line.split()))
        cue = " ".join(lines)
        key = cue.casefold()
        if cue and key not in seen:
            seen.add(key)
            cues.append(cue)
    return cues, encoding


def sample_windows(cues: list[str]) -> list[str]:
    """Up to ``MAX_WINDOWS`` samples taken at evenly spaced positions (deterministic)."""
    count = min(MAX_WINDOWS, max(1, len(cues) // CUES_PER_WINDOW))
    size = len(cues) / count
    windows = []
    for index in range(count):
        chunk = cues[int(index * size) : int((index + 1) * size)]
        windows.append(" ".join(chunk)[:WINDOW_MAX_CHARS])
    return windows


# ---------------------------------------------------------------------------
# Decision
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Verdict:
    status: str
    declared: str | None
    detected: str | None
    confidence: float | None
    reason: str
    evidence: dict[str, Any] = field(default_factory=dict)
    detector_version: str = DETECTOR_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "declared": self.declared,
            "detected": self.detected,
            "confidence": self.confidence,
            "reason": self.reason,
            "evidence": self.evidence,
            "detector_version": self.detector_version,
        }


def _verdict(
    status: str,
    declared: str | None,
    detected: str | None,
    reason: str,
    confidence: float | None = None,
    **evidence: Any,
) -> Verdict:
    return Verdict(
        status,
        declared,
        detected,
        None if confidence is None else round(confidence, 4),
        reason,
        evidence,
    )


def detect_language(data: bytes, declared: str | None) -> Verdict:
    """The language verdict for subtitle ``data`` claimed to be ``declared``."""
    family = declared_family(declared)
    try:
        cues, encoding = dialogue_cues(data)
    except UnreadableSubtitle as exc:
        return _verdict(INCONCLUSIVE, declared, None, str(exc), error="unreadable")
    if len(cues) < MIN_CUES:
        return _verdict(
            INCONCLUSIVE,
            declared,
            None,
            "Too little dialogue to identify the language",
            cues=len(cues),
            encoding=encoding,
        )

    letters_by_lang: dict[str, int] = {}
    wins_by_lang: dict[str, int] = {}
    prob_by_lang: dict[str, float] = {}
    total_letters = 0
    counted = 0
    unsure_letters = 0
    windows = sample_windows(cues)
    for window in windows:
        letters = sum(ch.isalpha() for ch in window)
        if letters < MIN_WINDOW_LETTERS:
            continue
        counted += 1
        total_letters += letters
        ranked = _rank(window)
        top, prob = ranked[0]
        margin = prob - (ranked[1][1] if len(ranked) > 1 else 0.0)
        if prob < MIN_CONFIDENCE or margin < MIN_MARGIN:
            unsure_letters += letters
            continue
        letters_by_lang[top] = letters_by_lang.get(top, 0) + letters
        wins_by_lang[top] = wins_by_lang.get(top, 0) + 1
        prob_by_lang[top] = prob_by_lang.get(top, 0.0) + prob * letters

    stats: dict[str, Any] = {
        "cues": len(cues),
        "windows": counted,
        "letters": total_letters,
        "encoding": encoding,
        "shares": {
            lang: round(n / total_letters, 3)
            for lang, n in sorted(letters_by_lang.items(), key=lambda kv: -kv[1])[:3]
        }
        if total_letters
        else {},
    }
    # One sample is enough only when it is the whole file (nothing left unsampled).
    whole_file = len(windows) == 1 and len(" ".join(cues)) <= WINDOW_MAX_CHARS
    if counted < (1 if whole_file else MIN_WINDOWS) or total_letters < MIN_TOTAL_LETTERS:
        return _verdict(
            INCONCLUSIVE, declared, None, "Too little dialogue to identify the language", **stats
        )
    if not letters_by_lang:
        return _verdict(
            INCONCLUSIVE,
            declared,
            None,
            "The language could not be identified confidently",
            **stats,
        )
    dominant = max(letters_by_lang, key=lambda lang: (letters_by_lang[lang], lang))
    share = letters_by_lang[dominant] / total_letters
    confidence = prob_by_lang[dominant] / letters_by_lang[dominant]
    if share < DOMINANT_SHARE or wins_by_lang[dominant] < (
        1 if whole_file else MIN_AGREEING_WINDOWS
    ):
        return _verdict(
            INCONCLUSIVE, declared, None, "Mixed or unclear languages; not identified", **stats
        )
    stats["share"] = round(share, 3)
    if family is None:
        return _verdict(
            INCONCLUSIVE,
            declared,
            dominant,
            "No declared language to compare with",
            confidence,
            **stats,
        )
    if dominant == family:
        return _verdict(MATCH, declared, dominant, "Language consistent", confidence, **stats)
    if dominant in _CONFUSABLE.get(family, frozenset()):
        return _verdict(
            INCONCLUSIVE,
            declared,
            dominant,
            "Closely related language; not conclusive",
            confidence,
            **stats,
        )
    if dominant not in _NAMES or family not in _NAMES:
        # Outside the languages this policy has been checked against: never a verdict.
        return _verdict(
            INCONCLUSIVE,
            declared,
            dominant,
            "Language outside the verified set; not conclusive",
            confidence,
            **stats,
        )
    return _verdict(
        MISMATCH,
        declared,
        dominant,
        f"Declared {language_name(family)}, but the text is {language_name(dominant)}",
        confidence,
        **stats,
    )
