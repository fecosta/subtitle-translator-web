"""CLI eligibility rules evaluated for one media item (one video stem in a directory).

Translation rules are those of ``subtranslate.scanner.scan_library``
(statuses, skip reasons and output naming are identical), applied to the
subtitles the CLI coverage logic associates with the video. Extraction rules
are those of ``subtranslate.extract.extract_embedded``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from subtranslate.coverage import EmbeddedSubtitleInventory
from subtranslate.extract import ExtractionSkipReason, ExtractionStatus, select_eligible_track
from subtranslate.naming import parse_subtitle_name
from subtranslate.scanner import ScanStatus, _classify_group

from .library import DirectoryState

__all__ = [
    "ExtractionDecision",
    "ExtractionSkipReason",
    "ExtractionStatus",
    "ScanStatus",
    "TranslationDecision",
    "eligible_tracks",
    "extraction_decisions",
    "extraction_output_path",
    "translation_decision",
]


@dataclass(slots=True)
class TranslationDecision:
    status: str  # ScanStatus.*
    reason: str
    source: Path | None = None
    output: Path | None = None


@dataclass(slots=True)
class ExtractionDecision:
    video: Path
    status: str  # ExtractionStatus.* (would_extract / skipped)
    reason: str
    track: EmbeddedSubtitleInventory | None = None
    output: Path | None = None


def translation_decision(
    state: DirectoryState,
    stem: str,
    *,
    target_lang: str,
    include_variants: bool = False,
) -> TranslationDecision:
    ambiguous = state.ambiguous.get(stem) or []
    if ambiguous:
        # Web addition: never translate when coverage cannot attribute the
        # subtitles to exactly one video.
        return TranslationDecision(
            ScanStatus.AMBIGUOUS, "Ambiguous subtitle association: " + "; ".join(ambiguous)
        )

    names = sorted(
        (parse_subtitle_name(inv.path) for inv in state.associated.get(stem, [])),
        key=lambda name: name.path.name,
    )
    english, portuguese, _variants = _classify_group(names, include_variants)

    if portuguese:
        pt = portuguese[0]
        reason = "Portuguese already exists"
        if pt.is_brazilian_portuguese:
            reason = "Brazilian Portuguese subtitle already exists"
        elif pt.is_generic_portuguese:
            reason = "Generic Portuguese subtitle already exists"
        return TranslationDecision(ScanStatus.SKIP, reason)

    if not english:
        if any(name.is_source_language and name.has_specialized_variant for name in names):
            reason = "English source is a specialized variant (forced/sdh/hi/cc)"
        else:
            reason = "No recognized English subtitle"
        return TranslationDecision(ScanStatus.SKIP, reason)

    if len(english) > 1:
        return TranslationDecision(ScanStatus.AMBIGUOUS, "Multiple English candidates")

    source = english[0]
    output = source.output_path(target_lang)
    if state.has_name(output.name) or output.exists():
        return TranslationDecision(
            ScanStatus.SKIP, "Output file already exists", source.path, output
        )
    return TranslationDecision(
        ScanStatus.TRANSLATE, "English found, Portuguese missing", source.path, output
    )


def extraction_output_path(video: Path) -> Path:
    """CLI naming: ``<video stem>.en.srt`` next to the video."""
    return video.with_name(video.stem + ".en.srt")


def eligible_tracks(
    embedded: list[EmbeddedSubtitleInventory], video_file: str
) -> list[EmbeddedSubtitleInventory]:
    """All tracks that satisfy the CLI eligibility filter for ``video_file``."""
    return [
        track
        for track in embedded
        if track.video_file == video_file
        and track.is_english
        and track.is_supported_text
        and not track.is_forced
        and not track.is_sdh
    ]


def extraction_decisions(
    state: DirectoryState,
    stem: str,
    embedded: list[EmbeddedSubtitleInventory] | None,
    probe_error: str | None,
    *,
    track_override: dict[str, int] | None = None,
) -> list[ExtractionDecision]:
    """Decisions for every video of the item, in CLI order of precedence.

    ``track_override`` maps a video filename to a subtitle-relative stream
    index chosen explicitly by the user; it is honoured only when that track
    is in the CLI-eligible set.
    """
    videos = sorted(state.videos.get(stem, []))
    if embedded is None:
        return [
            ExtractionDecision(video, ExtractionStatus.SKIPPED, "embedded tracks not probed yet")
            for video in videos
        ]
    if probe_error:
        return [
            ExtractionDecision(video, ExtractionStatus.SKIPPED, ExtractionSkipReason.PROBE_ERROR)
            for video in videos
        ]
    if state.ambiguous.get(stem):
        return [
            ExtractionDecision(video, ExtractionStatus.SKIPPED, ExtractionSkipReason.AMBIGUOUS)
            for video in videos
        ]
    if any(
        sub.is_english and not sub.is_specialized_variant for sub in state.associated.get(stem, [])
    ):
        return [
            ExtractionDecision(
                video, ExtractionStatus.SKIPPED, ExtractionSkipReason.HAS_EXTERNAL_ENGLISH
            )
            for video in videos
        ]

    decisions: list[ExtractionDecision] = []
    for video in videos:
        track = select_eligible_track(tuple(embedded), video.name)
        if track_override and video.name in track_override:
            wanted = track_override[video.name]
            chosen = next(
                (
                    t
                    for t in eligible_tracks(embedded, video.name)
                    if t.subtitle_stream_index == wanted
                ),
                None,
            )
            if chosen is None:
                decisions.append(
                    ExtractionDecision(
                        video,
                        ExtractionStatus.SKIPPED,
                        "selected track is not an eligible English text track",
                    )
                )
                continue
            track = chosen
        if track is None:
            decisions.append(
                ExtractionDecision(
                    video, ExtractionStatus.SKIPPED, ExtractionSkipReason.NO_ELIGIBLE_TRACK
                )
            )
            continue
        output = extraction_output_path(video)
        if state.has_name(output.name) or output.exists():
            decisions.append(
                ExtractionDecision(
                    video,
                    ExtractionStatus.SKIPPED,
                    ExtractionSkipReason.OUTPUT_EXISTS,
                    track=track,
                    output=output,
                )
            )
            continue
        decisions.append(
            ExtractionDecision(
                video, ExtractionStatus.WOULD_EXTRACT, "", track=track, output=output
            )
        )
    return decisions
