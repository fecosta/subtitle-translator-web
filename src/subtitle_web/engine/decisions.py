"""CLI eligibility rules evaluated for one media item (one video stem in a directory).

Translation rules are those of ``subtranslate.scanner.scan_library``
(statuses, skip reasons and output naming are identical), applied to the
subtitles the CLI coverage logic associates with the video. English extraction
rules are those of ``subtranslate.extract.extract_embedded``.

Web additions, layered on top without changing the CLI rules:

* ``policy_decision``: the effective-coverage policy for Brazilian Portuguese
  (``engine.coverage``) can turn a CLI ``TRANSLATE`` into ``SKIP``.
* Brazilian Portuguese extraction (``ptbr_extraction_decisions``), which the
  CLI does not offer, following the same skip semantics as English.
* Tracks whose language metadata conflicts (e.g. tagged ``eng`` but titled
  "Português (Brasil)") are never extracted as English.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from subtranslate.coverage import EmbeddedSubtitleInventory
from subtranslate.extract import (
    PREFERRED_TEXT_CODECS,
    ExtractionSkipReason,
    ExtractionStatus,
    select_eligible_track,
)
from subtranslate.naming import parse_subtitle_name
from subtranslate.scanner import ScanStatus, _classify_group

from .coverage import (
    DISCOVERY_STATUSES,
    Effective,
    evaluate_item,
    is_brazilian_target,
    normalize_track,
)
from .library import (
    DirectoryState,
    VideoProbes,
    embedded_from_dict,
    embedded_to_dict,
    subtitle_to_dict,
)

__all__ = [
    "EXTRACTION_LANGUAGES",
    "ExtractionDecision",
    "ExtractionSkipReason",
    "ExtractionStatus",
    "PtBrSkipReason",
    "ScanStatus",
    "TranslationDecision",
    "eligible_tracks",
    "external_dicts",
    "extraction_decisions",
    "extraction_output_path",
    "policy_decision",
    "ptbr_candidates",
    "ptbr_extraction_decisions",
    "translation_decision",
]

PT_BR = "pt-BR"
EXTRACTION_LANGUAGES = ("en", PT_BR)


class PtBrSkipReason:
    HAS_EXTERNAL = "has external Brazilian Portuguese subtitle (both are kept)"
    NO_ELIGIBLE_TRACK = "no eligible embedded Brazilian Portuguese text track"
    IMAGE_ONLY = "Brazilian Portuguese track is image-based; SRT extraction would need OCR"
    GENERIC_ONLY = "only generic Portuguese tracks; not labelled Brazilian"
    CONFLICT = "conflicting language metadata; review required"
    SPECIALIZED_ONLY = "only forced/SDH Brazilian Portuguese tracks; select one explicitly"
    NOT_ELIGIBLE = "selected track is not an eligible Brazilian Portuguese text track"
    DUPLICATE_OUTPUT = "same output is already planned from another video of this item"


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
    language: str = "en"
    variant: str = "standard"
    disposition: dict[str, int] | None = None


def translation_decision(
    state: DirectoryState,
    stem: str,
    *,
    target_lang: str,
    include_variants: bool = False,
    verifications: Any | None = None,
) -> TranslationDecision:
    """The CLI translation decision for one item.

    Without ``verifications`` this is the raw CLI classification. With a
    ``VerificationStore`` (web effective layer), English files whose stored
    language verification is current and a confident ``mismatch`` are dropped
    before the CLI ambiguity/selection rules run, so a valid alternative can be
    chosen; if no English candidate remains the raw CLI result stands. Stale,
    inconclusive and unchecked records never exclude a file.
    """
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
    usable = [name for name in names if not _english_mismatch(name, verifications)]
    english, portuguese, _variants = _classify_group(usable, include_variants)
    if not english and len(usable) != len(names):
        # Nothing valid is left: keep the CLI decision (the mismatch is reported by coverage).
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


def _english_mismatch(sub: Any, verifications: Any | None) -> bool:
    """A file named as plain English whose current stored verification is a mismatch."""
    if verifications is None or not sub.is_source_language or sub.has_specialized_variant:
        return False
    found = verifications.lookup_path(sub.path, sub.language_tag)
    return bool(found) and not found.get("stale") and found["status"] == "mismatch"


_CLI_PORTUGUESE_REASONS = frozenset(
    {
        "Portuguese already exists",
        "Brazilian Portuguese subtitle already exists",
        "Generic Portuguese subtitle already exists",
    }
)


def policy_decision(
    cli: TranslationDecision, coverage: dict[str, Any] | None, *, target_lang: str
) -> TranslationDecision:
    """The CLI decision, unless effective PT-BR coverage blocks paid translation.

    Only Brazilian Portuguese targets are affected; CLI ambiguity and errors,
    and CLI skips already caused by external Portuguese, keep the CLI result.
    """
    if not is_brazilian_target(target_lang) or cli.status in (
        ScanStatus.AMBIGUOUS,
        ScanStatus.ERROR,
    ):
        return cli
    mismatch = (coverage or {}).get("status") == Effective.LANGUAGE_MISMATCH
    if cli.status == ScanStatus.SKIP and cli.reason in _CLI_PORTUGUESE_REASONS and not mismatch:
        return cli
    blocker = (coverage or {}).get("blocker")
    if blocker is None and cli.status == ScanStatus.TRANSLATE and cli.source is not None:
        for mismatch_file in (coverage or {}).get("language_mismatches") or []:
            if mismatch_file["file"] == cli.source.name and mismatch_file["role"] == "en":
                reason = (
                    f"{cli.source.name} is labelled English but its text is not English; "
                    "it is not used as a translation source"
                )
                return TranslationDecision(ScanStatus.SKIP, reason, cli.source, cli.output)
    if blocker is None:
        return cli
    if cli.status == ScanStatus.SKIP and blocker["status"] in DISCOVERY_STATUSES:
        # Not translatable whatever the embedded tracks hold; keep the CLI reason.
        return cli
    return TranslationDecision(ScanStatus.SKIP, blocker["reason"], cli.source, cli.output)


def external_dicts(
    state: DirectoryState, stem: str, verifications: Any | None = None
) -> list[dict[str, Any]]:
    """Associated external subtitles as dicts, with their stored language verification.

    ``verifications`` (``VerificationStore``) is consulted by size/mtime only:
    no subtitle is read.
    """
    result = []
    for sub in state.associated.get(stem, []):
        data = subtitle_to_dict(sub)
        if verifications is not None:
            data["verification"] = verifications.lookup_path(sub.path, sub.language_tag)
        result.append(data)
    return result


def item_coverage(
    state: DirectoryState, stem: str, probes: VideoProbes, verifications: Any | None = None
) -> dict[str, Any]:
    """Effective PT-BR coverage of one item from a fresh directory read and probes."""
    videos = sorted(state.videos.get(stem, []))
    raw = translation_decision(state, stem, target_lang=PT_BR)
    cli = translation_decision(state, stem, target_lang=PT_BR, verifications=verifications)
    return evaluate_item(
        videos=[video.name for video in videos],
        external=external_dicts(state, stem, verifications),
        tracks=probes.tracks,
        probes=probes.states,
        cli_status=cli.status,
        cli_reason=cli.reason,
        raw_cli=(raw.status, raw.reason),
    )


def extraction_output_path(video: Path, language: str = "en", variant: str = "standard") -> Path:
    """``<video stem>.en.srt`` (CLI naming) or ``<video stem>.pt-BR[.sdh|.forced].srt``."""
    if language == "en":
        return video.with_name(video.stem + ".en.srt")
    suffix = {"standard": "", "sdh": ".sdh", "forced": ".forced"}[variant]
    return video.with_name(f"{video.stem}.{PT_BR}{suffix}.srt")


def _conflicting(track: EmbeddedSubtitleInventory) -> bool:
    return normalize_track(embedded_to_dict(track))["conflict"] is not None


def usable_streams(embedded: list[EmbeddedSubtitleInventory]) -> list[EmbeddedSubtitleInventory]:
    """Tracks whose tag and title agree; conflicting ones need a human."""
    return [track for track in embedded if not _conflicting(track)]


def eligible_tracks(
    embedded: list[EmbeddedSubtitleInventory], video_file: str
) -> list[EmbeddedSubtitleInventory]:
    """All tracks that satisfy the CLI eligibility filter for ``video_file``."""
    return [
        track
        for track in usable_streams(embedded)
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
    usable = tuple(usable_streams(embedded))
    planned: set[str] = set()
    for video in videos:
        track = select_eligible_track(usable, video.name)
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
        if output.name.lower() in planned:
            # Web addition: two videos with one stem (Movie.mkv, Movie.mp4) map to
            # the same output; plan it once instead of reserving it twice.
            decisions.append(
                ExtractionDecision(
                    video,
                    ExtractionStatus.SKIPPED,
                    PtBrSkipReason.DUPLICATE_OUTPUT,
                    track=track,
                    output=output,
                )
            )
            continue
        planned.add(output.name.lower())
        decisions.append(
            ExtractionDecision(
                video, ExtractionStatus.WOULD_EXTRACT, "", track=track, output=output
            )
        )
    return decisions


# ---------------------------------------------------------------------------
# Brazilian Portuguese extraction (web addition)
# ---------------------------------------------------------------------------


def ptbr_candidates(
    tracks: list[dict[str, Any]], video_file: str
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Extractable PT-BR text tracks of one video: (track dict, normalized)."""
    result = []
    for track in tracks:
        if track.get("video_file") != video_file:
            continue
        normalized = normalize_track(track)
        if (
            normalized["language"] == PT_BR
            and normalized["extractable"]
            and normalized["variant"] in ("standard", "sdh", "forced")
        ):
            result.append((track, normalized))
    return result


def _ptbr_sort_key(item: tuple[dict[str, Any], dict[str, Any]]) -> tuple[int, int]:
    track = item[0]
    return (0 if track.get("codec") in PREFERRED_TEXT_CODECS else 1, track["subtitle_stream_index"])


def default_ptbr_track(
    tracks: list[dict[str, Any]], video_file: str
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """The track a PT-BR extraction picks when none is chosen: standard text only."""
    standard = sorted(
        (c for c in ptbr_candidates(tracks, video_file) if c[1]["variant"] == "standard"),
        key=_ptbr_sort_key,
    )
    return standard[0] if standard else None


def _ptbr_unavailable_reason(tracks: list[dict[str, Any]], video_file: str) -> str:
    mine = [(t, normalize_track(t)) for t in tracks if t.get("video_file") == video_file]
    if any(n["language"] == PT_BR and n["variant"] in ("standard", "sdh") for _t, n in mine):
        if any(n["language"] == PT_BR and n["codec_kind"] == "image" for _t, n in mine):
            return PtBrSkipReason.IMAGE_ONLY
        return PtBrSkipReason.NO_ELIGIBLE_TRACK
    if any(n["conflict_involves_portuguese"] for _t, n in mine):
        return PtBrSkipReason.CONFLICT
    if ptbr_candidates(tracks, video_file):
        return PtBrSkipReason.SPECIALIZED_ONLY
    if any(n["language"] in ("pt", "pt-PT") for _t, n in mine):
        return PtBrSkipReason.GENERIC_ONLY
    return PtBrSkipReason.NO_ELIGIBLE_TRACK


def ptbr_extraction_decisions(
    state: DirectoryState,
    stem: str,
    tracks: list[dict[str, Any]] | None,
    probe_error: str | None,
    *,
    track_override: dict[str, int] | None = None,
) -> list[ExtractionDecision]:
    """Brazilian Portuguese extraction decisions for every video of the item.

    Default selection takes standard (non-forced, non-SDH, non-commentary)
    tracks only, SubRip first, then the lowest subtitle stream index. An
    explicitly selected forced or SDH track is extracted with that attribute
    in the filename. Generic Portuguese is never written as ``pt-BR``.
    """
    videos = sorted(state.videos.get(stem, []))

    def skipped(video: Path, reason: str, **extra: Any) -> ExtractionDecision:
        return ExtractionDecision(video, ExtractionStatus.SKIPPED, reason, language=PT_BR, **extra)

    if tracks is None:
        return [skipped(v, "embedded tracks not probed yet") for v in videos]
    if probe_error:
        return [skipped(v, ExtractionSkipReason.PROBE_ERROR) for v in videos]
    if state.ambiguous.get(stem):
        return [skipped(v, ExtractionSkipReason.AMBIGUOUS) for v in videos]
    existing = [
        sub
        for sub in state.associated.get(stem, [])
        if sub.is_brazilian_portuguese and not sub.is_specialized_variant
    ]

    decisions: list[ExtractionDecision] = []
    planned: set[str] = set()
    for video in videos:
        candidates = ptbr_candidates(tracks, video.name)
        explicit = bool(track_override and video.name in track_override)
        if explicit:
            wanted = track_override[video.name]  # type: ignore[index]
            chosen = next((c for c in candidates if c[0]["subtitle_stream_index"] == wanted), None)
            if chosen is None:
                decisions.append(skipped(video, PtBrSkipReason.NOT_ELIGIBLE))
                continue
        else:
            if existing:
                decisions.append(
                    skipped(video, f"{PtBrSkipReason.HAS_EXTERNAL}: {existing[0].path.name}")
                )
                continue
            default = default_ptbr_track(tracks, video.name)
            if default is None:
                decisions.append(skipped(video, _ptbr_unavailable_reason(tracks, video.name)))
                continue
            chosen = default
        track_dict, normalized = chosen
        track = embedded_from_dict(track_dict)
        variant = normalized["variant"]
        output = extraction_output_path(video, PT_BR, variant)
        extra = {"track": track, "output": output, "variant": variant}
        extra["disposition"] = track_dict.get("disposition")
        if state.has_name(output.name) or output.exists():
            decisions.append(skipped(video, ExtractionSkipReason.OUTPUT_EXISTS, **extra))
            continue
        if output.name.lower() in planned:
            decisions.append(skipped(video, PtBrSkipReason.DUPLICATE_OUTPUT, **extra))
            continue
        planned.add(output.name.lower())
        decisions.append(
            ExtractionDecision(video, ExtractionStatus.WOULD_EXTRACT, "", language=PT_BR, **extra)
        )
    return decisions


def extraction_decisions_for(
    language: str,
    state: DirectoryState,
    stem: str,
    *,
    streams: list[EmbeddedSubtitleInventory] | None,
    tracks: list[dict[str, Any]] | None,
    probe_error: str | None,
    track_override: dict[str, int] | None = None,
) -> list[ExtractionDecision]:
    if language == PT_BR:
        return ptbr_extraction_decisions(
            state, stem, tracks, probe_error, track_override=track_override
        )
    return extraction_decisions(state, stem, streams, probe_error, track_override=track_override)
