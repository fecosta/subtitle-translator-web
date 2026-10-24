"""Shared subtitle detection and classification."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".mov", ".webm"}

SUPPORTED_TEXT_CODECS = {
    "subrip",
    "srt",
    "ass",
    "ssa",
    "webvtt",
    "text",
    "mov_text",
}

PORTUGUESE_LANGUAGE_CODES = {"por", "pt", "pt-br", "pob"}
ENGLISH_LANGUAGE_CODES = {"eng", "en", "english"}


class SubtitleError(Exception):
    """Raised when subtitle detection fails."""


@dataclass(frozen=True, slots=True)
class SubtitleSource:
    kind: str  # "external" or "embedded"
    language: str  # normalized, e.g. "eng" or "por"
    path: Path | None = None  # for external
    stream_index: int | None = None  # for embedded
    codec: str = ""
    title: str = ""
    forced: bool = False
    sdh: bool = False  # hearing-impaired / deaf and hard-of-hearing
    usable: bool = True
    reason: str = ""  # why unusable, if applicable

    @property
    def is_complete(self) -> bool:
        return self.language in PORTUGUESE_LANGUAGE_CODES and not self.forced

    @property
    def label(self) -> str:
        parts = [self.language]
        if self.forced:
            parts.append("forced")
        if self.sdh:
            parts.append("SDH")
        tag = " ".join(parts)
        if self.kind == "external" and self.path:
            return f"{tag} - {self.path.name}"
        return f"{tag} - stream {self.stream_index} ({self.codec})"


@dataclass(frozen=True, slots=True)
class VideoClassification:
    video: Path
    status: str  # COMPLETE, TRANSLATE, NO_SOURCE, UNSUPPORTED, ERROR
    reason: str
    sources: list[SubtitleSource] = field(default_factory=list)
    selected_source: SubtitleSource | None = None


_LANGUAGE_RE = re.compile(
    r"\.([a-zA-Z]{2,3})(?:-[a-zA-Z0-9]+)?\.(?:forced|sdh|hi)?\.srt$",
    re.IGNORECASE,
)


def normalize_language(value: str | None) -> str:
    if not value:
        return ""
    return value.strip().lower().replace("_", "-")


def _language_from_filename(name: str) -> tuple[str, bool, bool]:
    """Return (language, forced, sdh) guessed from an external subtitle filename."""
    lower = name.lower()
    forced = ".forced." in lower or lower.endswith(".forced.srt")
    sdh = ".sdh." in lower or ".hi." in lower

    for code in ("pt-br", "pob"):
        if f".{code}" in lower or lower.startswith(f"{code}."):
            return "por", forced, sdh

    # Strip common suffixes/prefixes to find a two or three letter code.
    stem = Path(name).stem.lower()
    for suffix in (".forced", ".sdh", ".hi"):
        stem = stem.replace(suffix, "")

    parts = stem.rsplit(".", 1)
    code = parts[-1] if parts else ""

    if normalize_language(code) in ENGLISH_LANGUAGE_CODES | PORTUGUESE_LANGUAGE_CODES:
        return normalize_language(code), forced, sdh

    return "", forced, sdh


def _find_external_subtitles(video: Path) -> list[SubtitleSource]:
    folder = video.parent
    base = video.stem
    sources: list[SubtitleSource] = []

    # Portuguese external files.
    pt_patterns = [
        f"{base}.pt-BR.srt",
        f"{base}.pt-BR.*.srt",
        f"{base}.pob.srt",
        f"{base}.pob.*.srt",
    ]
    for pattern in pt_patterns:
        for path in sorted(folder.glob(pattern)):
            if not path.is_file():
                continue
            lang, forced, sdh = _language_from_filename(path.name)
            sources.append(
                SubtitleSource(
                    kind="external",
                    language=lang or "por",
                    path=path,
                    forced=forced,
                    sdh=sdh,
                )
            )

    # English external files.
    en_patterns = [
        f"{base}.eng.srt",
        f"{base}.eng.hi.srt",
        f"{base}.eng.sdh.srt",
        f"{base}.en.srt",
        f"{base}.en.hi.srt",
        f"{base}.en.sdh.srt",
    ]
    for pattern in en_patterns:
        for path in sorted(folder.glob(pattern)):
            if not path.is_file():
                continue
            lang, forced, sdh = _language_from_filename(path.name)
            sources.append(
                SubtitleSource(
                    kind="external",
                    language=lang or "eng",
                    path=path,
                    forced=forced,
                    sdh=sdh,
                )
            )

    # Deduplicate preserving order.
    seen: set[Path] = set()
    unique: list[SubtitleSource] = []
    for source in sources:
        assert source.path is not None
        if source.path in seen:
            continue
        seen.add(source.path)
        unique.append(source)
    return unique


def _title_implies_forced(title: str) -> bool:
    return "forced" in title.lower()


def _title_implies_sdh(title: str) -> bool:
    lower = title.lower()
    return any(tag in lower for tag in ("sdh", "hi", "hearing", "deaf"))


def probe_subtitles(video: Path) -> list[dict]:
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "s",
                "-show_entries",
                "stream=index,codec_name:stream_tags=language,title:stream_disposition=forced,hearing_impaired",
                "-of",
                "json",
                str(video),
            ],
            text=True,
            capture_output=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise SubtitleError(f"ffprobe not found: {exc}")
    except OSError as exc:
        raise SubtitleError(f"ffprobe could not be executed: {exc}")

    if result.returncode != 0:
        raise SubtitleError(
            f"ffprobe failed for {video.name}: {result.stderr.strip()}"
        )

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise SubtitleError(f"ffprobe output is not valid JSON: {exc}")

    return data.get("streams", [])


def _parse_embedded_subtitles(streams: list[dict]) -> list[SubtitleSource]:
    sources: list[SubtitleSource] = []

    for stream in streams:
        tags = stream.get("tags", {}) or {}
        language = normalize_language(tags.get("language"))
        title = tags.get("title", "") or ""
        codec = (stream.get("codec_name") or "").lower()

        if language not in ENGLISH_LANGUAGE_CODES | PORTUGUESE_LANGUAGE_CODES:
            continue

        disposition = stream.get("disposition", {}) or {}
        forced = bool(disposition.get("forced")) or _title_implies_forced(title)
        sdh = bool(disposition.get("hearing_impaired")) or _title_implies_sdh(title)
        usable = codec in SUPPORTED_TEXT_CODECS

        sources.append(
            SubtitleSource(
                kind="embedded",
                language=language,
                stream_index=stream.get("index"),
                codec=codec,
                title=title,
                forced=forced,
                sdh=sdh,
                usable=usable,
                reason="" if usable else f"unsupported codec: {codec}",
            )
        )

    return sources


def find_videos(root: Path) -> Iterable[Path]:
    if not root.exists():
        return

    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS:
            yield path


def classify_video(video: Path) -> VideoClassification:
    """Classify a single video for translation readiness."""
    external_sources = _find_external_subtitles(video)

    # Complete Portuguese subtitle present?
    complete_pt = [s for s in external_sources if s.is_complete]
    if complete_pt:
        return VideoClassification(
            video=video,
            status="COMPLETE",
            reason=f"external Portuguese: {complete_pt[0].path.name}",
            sources=external_sources,
            selected_source=complete_pt[0],
        )

    try:
        streams = probe_subtitles(video)
    except SubtitleError as exc:
        english_sources = [s for s in external_sources if s.language in ENGLISH_LANGUAGE_CODES]
        if english_sources:
            return VideoClassification(
                video=video,
                status="TRANSLATE",
                reason="external English",
                sources=external_sources,
                selected_source=english_sources[0],
            )
        return VideoClassification(
            video=video,
            status="ERROR",
            reason=str(exc),
            sources=external_sources,
        )

    embedded_sources = _parse_embedded_subtitles(streams)
    all_sources = external_sources + embedded_sources

    complete_pt = [s for s in embedded_sources if s.is_complete]
    if complete_pt:
        return VideoClassification(
            video=video,
            status="COMPLETE",
            reason=(
                f"embedded Portuguese stream={complete_pt[0].stream_index} "
                f"codec={complete_pt[0].codec}"
            ),
            sources=all_sources,
            selected_source=complete_pt[0],
        )

    english_sources = [s for s in external_sources if s.language in ENGLISH_LANGUAGE_CODES]
    if english_sources:
        return VideoClassification(
            video=video,
            status="TRANSLATE",
            reason="external English",
            sources=all_sources,
            selected_source=english_sources[0],
        )

    english_sources = [s for s in embedded_sources if s.language in ENGLISH_LANGUAGE_CODES]
    usable_english = [s for s in english_sources if s.usable]

    if not english_sources:
        return VideoClassification(
            video=video,
            status="NO_SOURCE",
            reason="no English subtitle found",
            sources=all_sources,
        )

    if not usable_english:
        first = english_sources[0]
        return VideoClassification(
            video=video,
            status="UNSUPPORTED",
            reason=f"embedded English stream={first.stream_index} codec={first.codec}",
            sources=all_sources,
            selected_source=first,
        )

    # Prefer non-forced, non-SDH English if multiple exist.
    preferred = [s for s in usable_english if not s.forced and not s.sdh] or usable_english
    selected = preferred[0]
    return VideoClassification(
        video=video,
        status="TRANSLATE",
        reason=(
            f"embedded English stream={selected.stream_index} "
            f"codec={selected.codec}"
        ),
        sources=all_sources,
        selected_source=selected,
    )


def extract_embedded_subtitle(
    video: Path,
    stream_index: int,
    output: Path,
) -> None:
    """Extract an embedded subtitle stream to an SRT file using ffmpeg."""
    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(video),
                "-map",
                f"0:s:{stream_index}",
                "-c:s",
                "srt",
                str(output),
            ],
            text=True,
            capture_output=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise SubtitleError(f"ffmpeg not found: {exc}")
    except OSError as exc:
        raise SubtitleError(f"ffmpeg could not be executed: {exc}")

    if result.returncode != 0:
        raise SubtitleError(
            f"ffmpeg extraction failed for stream {stream_index}: {result.stderr.strip()}"
        )

    if not output.exists() or output.stat().st_size == 0:
        raise SubtitleError("ffmpeg produced an empty subtitle file")
