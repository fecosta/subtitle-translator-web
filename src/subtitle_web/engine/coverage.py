"""Effective subtitle coverage and the Brazilian Portuguese translation policy.

The CLI classifies *external* coverage (``subtranslate.coverage._classify``)
and normalizes embedded tracks from the language tag alone. This web-side
adapter adds what the CLI does not consider:

* the track title (``por`` + "Português (Brasil)" is Brazilian Portuguese,
  ``por`` + "Português" stays generic), with conflicting metadata reported
  instead of silently resolved;
* forced / SDH / commentary markers from dispositions *and* titles;
* playback availability (text or image codec) versus extraction eligibility
  (supported text codec);
* per-video evaluation, so an item is covered only when every video is.

Coverage is metadata-based: a track labelled Brazilian Portuguese is treated as
such. The one exception is an external subtitle whose text was verified
(``engine.language``, an explicit and cached action): a confident *mismatch*
(e.g. a ``.pt-BR.srt`` that is Polish) no longer counts for the language it
claims. Unverified and inconclusive files keep their metadata behavior and are
flagged "content unverified". Embedded tracks are never content-verified.

The result is a separate *effective* coverage view. CLI categories, CLI
eligibility rules and CLI reasons are left untouched and remain available.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Any

# Bump when normalization or policy rules change: stored inventory rows with an
# older version are re-evaluated from their stored metadata at startup.
RULES_VERSION = 3

BRAZILIAN_TARGET_TAGS = frozenset({"pt-br", "pob", "ptbr"})


def is_brazilian_target(tag: str | None) -> bool:
    """Whether a translation target is Brazilian Portuguese (every PT-BR spelling)."""
    value = (tag or "").strip().lower().replace("_", "-")
    return value in BRAZILIAN_TARGET_TAGS or _tag_language(tag) == "pt-BR"


class Effective:
    """Effective PT-BR coverage of one media item (string constants, like the CLI)."""

    PT_BR = "PT_BR"  # standard PT-BR available for every video (external and/or embedded)
    PT_BR_PARTIAL = "PT_BR_PARTIAL"  # standard PT-BR embedded in only some videos
    PT_BR_SPECIALIZED = "PT_BR_SPECIALIZED"  # only PT-BR SDH/HI/CC (accessibility) tracks
    GENERIC_PT = "GENERIC_PT"  # Portuguese present, not confirmed Brazilian
    AMBIGUOUS = "AMBIGUOUS"  # conflicting metadata or ambiguous association
    PROBE_FAILED = "PROBE_FAILED"  # embedded discovery failed
    NOT_INSPECTED = "NOT_INSPECTED"  # embedded discovery not performed yet
    NEEDS_TRANSLATION = "NEEDS_TRANSLATION"  # eligible English source, nothing Portuguese
    NEEDS_EXTRACTION = "NEEDS_EXTRACTION"  # embedded English only: extract before translating
    NO_SOURCE = "NO_SOURCE"  # no Portuguese and no usable English source
    # A subtitle's text is not in the language its name claims and nothing valid
    # replaces it: review, never an automatic replacement.
    LANGUAGE_MISMATCH = "LANGUAGE_MISMATCH"


EFFECTIVE_ORDER = [
    Effective.PT_BR,
    Effective.PT_BR_PARTIAL,
    Effective.PT_BR_SPECIALIZED,
    Effective.GENERIC_PT,
    Effective.AMBIGUOUS,
    Effective.LANGUAGE_MISMATCH,
    Effective.NEEDS_TRANSLATION,
    Effective.NEEDS_EXTRACTION,
    Effective.NO_SOURCE,
    Effective.PROBE_FAILED,
    Effective.NOT_INSPECTED,
]
REVIEW_STATUSES = frozenset(
    {
        Effective.PT_BR_PARTIAL,
        Effective.PT_BR_SPECIALIZED,
        Effective.GENERIC_PT,
        Effective.AMBIGUOUS,
        Effective.LANGUAGE_MISMATCH,
    }
)
DISCOVERY_STATUSES = frozenset({Effective.PROBE_FAILED, Effective.NOT_INSPECTED})


class Action:
    NONE = "none"
    EXTRACT_PT_BR = "extract_pt_br"
    EXTRACT_EN = "extract_en"
    TRANSLATE = "translate"
    REVIEW = "review"
    DISCOVER = "discover"
    REFRESH = "refresh"


# ---------------------------------------------------------------------------
# Track metadata normalization
# ---------------------------------------------------------------------------

_TAG_BR = frozenset({"pt-br", "pob", "ptbr", "por-br", "porbr"})
_TAG_EU = frozenset({"pt-pt", "por-pt", "ptpt"})
_TAG_PT = frozenset({"pt", "por"})
_TAG_EN = frozenset({"en", "eng", "english"})  # the CLI's English codes
_TAG_UNKNOWN = frozenset({"und", "unk", "mis", "mul", "zxx", "unknown", "none"})

_SEP = r"[\s\-–—:,/|()\[\]{}]*"
_PORTUGUESE = r"portugu(?:es|ese|esa)"
_TITLE_BR = re.compile(
    r"(?<![a-z0-9])(?:pt[-_ .]?br|por[-_]br)(?![a-z0-9])"
    r"|(?<![a-z0-9])pob(?![a-z0-9])"
    rf"|\b{_PORTUGUESE}{_SEP}(?:(?:do|da|of|from)\s+)?bra[sz]il(?:ian|eiro|eira)?\b"
    rf"|\b{_PORTUGUESE}{_SEP}br(?![a-z0-9-])"
    rf"|\bbra[sz]il(?:ian|eiro|eira){_SEP}{_PORTUGUESE}\b"
)
_TITLE_EU = re.compile(
    r"(?<![a-z0-9])(?:pt[-_ .]?pt|por[-_]pt)(?![a-z0-9])"
    rf"|\b{_PORTUGUESE}{_SEP}(?:(?:de|do|of|from)\s+)?"
    r"(?:portugal|europe|european|europeu|europeia)\b"
    # "Portuguese (PT)", but not "Portuguese (pt_BR)", "PT BR" or "pt.BR".
    rf"|\b{_PORTUGUESE}{_SEP}pt(?![a-z0-9_.-]|\s*br\b)"
    rf"|\beurop(?:ean|eu|eia){_SEP}{_PORTUGUESE}\b"
)
_TITLE_PT = re.compile(rf"\b{_PORTUGUESE}\b")
_TITLE_EN = re.compile(r"\benglish\b|\bingles\b")

# Bounded, word-delimited markers. Where the real dispositions are known they
# replace the CLI flags, whose title rules ignore negation and flag every "hi";
# probes cached by older versions keep the CLI flags (see normalize_track).
_FORCED_WORD = r"(?:forced|forcad[oa]s?)"
_COMMENTARY_WORD = r"(?:commentar(?:y|ies)|comentarios?)"
_NEGATOR = r"(?:non|not|no|nao|sem|sin|without)"
# Explicitly negated markers ("Non-Forced", "Not Forced", "não forçada",
# "sem comentários") describe a regular track; they are removed before matching.
_NEGATED_MARKER = re.compile(
    rf"\b{_NEGATOR}[\s-]*(?:{_FORCED_WORD}|{_COMMENTARY_WORD})\b|\bunforced\b"
)
# Wording that contradicts a remaining forced/commentary marker ("Full", "Completa",
# a negation elsewhere in the title): the variant is unclear and needs review.
_CONTRARY_WORDING = re.compile(rf"\b(?:{_NEGATOR}|full|complet[ao]s?|integral)\b")
_TITLE_FORCED = re.compile(rf"\b{_FORCED_WORD}\b")
# "hi" only as a standalone token, and not a technical release label
# ("Hi-Res", "Hi Res", "Hi-Fi", "Hi-Def"), which the CLI's own rule flags as SDH.
_TITLE_SDH = re.compile(
    r"\b(?:sdh|cc)\b|(?<![\w-])hi(?![\w-])(?!\s+(?:res|fi|def)\b)|\bhearing\b|\bdeaf\b"
    r"|\bsurdos?\b|\bclosed[\s-]*captions?\b"
)
_TITLE_COMMENTARY = re.compile(rf"\b{_COMMENTARY_WORD}\b")


def fold(text: str | None) -> str:
    """Case- and accent-insensitive form used for title matching."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(stripped.casefold().split())


def _tag_language(raw: str | None) -> str | None:
    value = (raw or "").strip().lower().replace("_", "-")
    if not value or value in _TAG_UNKNOWN:
        return None
    if value in _TAG_BR:
        return "pt-BR"
    if value in _TAG_EU:
        return "pt-PT"
    if value in _TAG_PT:
        return "pt"
    if value in _TAG_EN:
        return "en"
    return "other"


def title_language(title: str | None) -> tuple[str | None, str | None]:
    """Language suggested by a track title: (code, conflict)."""
    folded = fold(title)
    if not folded:
        return None, None
    brazilian = bool(_TITLE_BR.search(folded))
    european = bool(_TITLE_EU.search(folded))
    if brazilian and european:
        return None, "title names both Brazilian and European Portuguese"
    if brazilian:
        return "pt-BR", None
    if european:
        return "pt-PT", None
    if _TITLE_PT.search(folded):
        return "pt", None
    if _TITLE_EN.search(folded):
        return "en", None
    return None, None


_PORTUGUESE_CODES = frozenset({"pt-BR", "pt-PT", "pt"})


def _combine(tag: str | None, titled: str | None) -> tuple[str | None, str | None, str | None]:
    """(language, basis, conflict) from the tag and title languages."""
    if titled is None:
        if tag is None:
            return None, None, None
        return tag, "tag", None
    if tag is None:
        return titled, "title", None
    if tag == titled:
        return tag, "tag+title", None
    if tag == "pt" and titled in ("pt-BR", "pt-PT"):
        # A generic Portuguese tag refined by an unambiguous variant title.
        return titled, "tag+title", None
    if tag in ("pt-BR", "pt-PT") and titled == "pt":
        return tag, "tag", None
    return None, None, f"language tag says {tag} but the title says {titled}"


def normalize_track(track: dict[str, Any]) -> dict[str, Any]:
    """Normalized, display-ready metadata for one embedded track dict.

    ``track`` is an ``EmbeddedSubtitleInventory`` as a dict, optionally with a
    ``disposition`` mapping (absent for probe results cached by older versions).
    """
    title = track.get("title") or ""
    tag = _tag_language(track.get("raw_language_tag"))
    titled, title_conflict = title_language(title)
    language, basis, conflict = _combine(tag, titled)
    if title_conflict:
        language, basis, conflict = None, None, title_conflict

    disposition = track.get("disposition")
    known = isinstance(disposition, dict)
    disp = disposition if known else {}
    folded = fold(title)
    negated = bool(_NEGATED_MARKER.search(folded))
    remaining = _NEGATED_MARKER.sub(" ", folded)
    markers: list[str] = []
    unclear: str | None = None

    forced_title = bool(_TITLE_FORCED.search(remaining))
    cli_forced = bool(track.get("is_forced"))
    # Without dispositions (probes cached by older versions) the CLI flag may carry
    # the forced disposition, or only the CLI's title rule, which ignores negation.
    forced = forced_title or bool(disp.get("forced")) or (not known and cli_forced and not negated)
    if not known and cli_forced and negated and not forced_title:
        unclear = (
            "the forced flag of an older cached probe cannot be told apart from the "
            "title's negated wording; run Discover embedded"
        )
    if disp.get("forced"):
        markers.append("forced (disposition)")
    if forced_title:
        markers.append("forced (title)")
    if negated:
        markers.append("negated forced/commentary wording (title)")

    sdh_title = bool(_TITLE_SDH.search(folded))
    sdh_disp = bool(disp.get("hearing_impaired")) or bool(disp.get("captions"))
    # With real dispositions the CLI flag adds nothing but its broader title rule;
    # without them (probes cached by older versions) it is kept, conservatively.
    sdh = sdh_title or sdh_disp or (not known and bool(track.get("is_sdh")))
    if disp.get("hearing_impaired"):
        markers.append("hearing impaired (disposition)")
    if disp.get("captions"):
        markers.append("captions (disposition)")
    if sdh_title:
        markers.append("SDH/HI/CC (title)")
    if sdh and not (sdh_title or sdh_disp):
        markers.append("SDH/HI/CC (CLI rules)")
    if forced and not markers_has(markers, "forced"):
        markers.append("forced (CLI rules)")

    commentary_title = bool(_TITLE_COMMENTARY.search(remaining))
    commentary = commentary_title or bool(disp.get("comment"))
    if disp.get("comment"):
        markers.append("commentary (disposition)")
    if commentary_title:
        markers.append("commentary (title)")
    if (forced_title or commentary_title) and _CONTRARY_WORDING.search(remaining):
        unclear = "the title's forced/commentary wording is contradictory"
    if unclear is not None and conflict is None:
        # Never guess: a track whose variant is unclear neither covers PT-BR nor
        # lets paid translation through; it goes to review like a language conflict.
        language, basis, conflict = None, None, unclear

    if commentary:
        variant = "commentary"
    elif forced:
        variant = "forced"
    elif sdh:
        variant = "sdh"
    else:
        variant = "standard"

    kind = track.get("codec_kind") or "unknown"
    involves_pt = conflict is not None and (
        tag in _PORTUGUESE_CODES or titled in _PORTUGUESE_CODES or title_conflict is not None
    )
    return {
        "language": language,
        "language_basis": basis,
        "refined_by_title": basis == "tag+title" and tag == "pt" and language != "pt",
        "conflict": conflict,
        "conflict_involves_portuguese": involves_pt,
        "forced": forced,
        "sdh": sdh,
        "commentary": commentary,
        "variant": variant,
        "markers": markers,
        "disposition_known": known,
        "codec_kind": kind,
        "playback": True if kind in ("text", "image") else None,
        "extractable": bool(track.get("is_supported_text")),
    }


def specialized_sdh(title: str | None, disposition: dict[str, Any]) -> bool:
    """SDH/HI/CC from real dispositions and the bounded title rule."""
    return (
        bool(disposition.get("hearing_impaired"))
        or bool(disposition.get("captions"))
        or bool(_TITLE_SDH.search(fold(title)))
    )


def specialized_forced(title: str | None, disposition: dict[str, Any]) -> bool:
    """Forced from the real disposition and the negation-aware title rule."""
    remaining = _NEGATED_MARKER.sub(" ", fold(title))
    return bool(disposition.get("forced")) or bool(_TITLE_FORCED.search(remaining))


def markers_has(markers: Iterable[str], word: str) -> bool:
    return any(marker.startswith(word) for marker in markers)


# ---------------------------------------------------------------------------
# External subtitles
# ---------------------------------------------------------------------------

_ACCESSIBILITY = frozenset({"sdh", "hi", "cc"})


def _verification_status(sub: dict[str, Any]) -> str:
    return (sub.get("verification") or {}).get("status") or "not_checked"


def _claimed_role(sub: dict[str, Any]) -> str | None:
    """The language role a file's name claims: ``pt-BR``, ``pt`` or ``en`` (else ``None``).

    Only roles that coverage counts: forced/commentary files and other
    specialized variants keep their existing rules and are never excluded.
    """
    if sub.get("is_brazilian_portuguese") or sub.get("is_generic_portuguese"):
        if _external_variant(sub) not in ("standard", "sdh"):
            return None
        return "pt-BR" if sub.get("is_brazilian_portuguese") else "pt"
    if sub.get("is_english") and not sub.get("is_specialized_variant"):
        return "en"
    return None


def _mismatch_view(sub: dict[str, Any]) -> dict[str, Any]:
    verification = sub.get("verification") or {}
    return {
        "file": sub["filename"],
        "role": _claimed_role(sub),
        "declared": verification.get("declared"),
        "detected": verification.get("detected"),
        "confidence": verification.get("confidence"),
    }


def _mismatch_note(sub: dict[str, Any]) -> str:
    from .language import language_name

    verification = sub.get("verification") or {}
    role = {"pt-BR": "Brazilian Portuguese", "pt": "Portuguese", "en": "English"}[
        _claimed_role(sub) or "en"
    ]
    return (
        f"{sub['filename']} is labelled {role} but its text is "
        f"{language_name(verification.get('detected'))}; it does not count as {role}"
    )


def _external_variant(sub: dict[str, Any]) -> str:
    attributes = {a.lower() for a in sub.get("attributes") or []}
    if "forced" in attributes:
        return "forced"
    if attributes & _ACCESSIBILITY:
        return "sdh"
    return "standard"


def _english_eligible(track: dict[str, Any], normalized: dict[str, Any]) -> bool:
    """CLI extraction eligibility, minus tracks whose metadata conflicts."""
    return (
        bool(track.get("is_english"))
        and bool(track.get("is_supported_text"))
        and not track.get("is_forced")
        and not track.get("is_sdh")
        and normalized["conflict"] is None
    )


def _describe(track: dict[str, Any]) -> str:
    title = f" '{track['title']}'" if track.get("title") else ""
    return f"{track.get('video_file')} stream #{track.get('stream_index')}{title}"


def evidence_key(kind: str, **parts: Any) -> str:
    return ":".join([kind, *(str(parts[k]) for k in sorted(parts))])


# ---------------------------------------------------------------------------
# Item evaluation
# ---------------------------------------------------------------------------


def evaluate_item(
    *,
    videos: list[str],
    external: list[dict[str, Any]],
    tracks: list[dict[str, Any]],
    probes: dict[str, dict[str, Any]],
    cli_status: str,
    cli_reason: str,
    raw_cli: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """Effective PT-BR coverage of one media item.

    ``videos``: video filenames of the item. ``external``: associated SRTs as
    ``subtitle_to_dict`` dicts. ``tracks``: embedded tracks as dicts (with
    ``video_file``). ``probes``: per video ``{"state": ok|error|not_probed,
    "error": str|None}``. ``cli_status``/``cli_reason``: the CLI translation
    decision for the item (external subtitles only); ``raw_cli`` is the same
    decision before verified-mismatch candidates were removed (reported as-is).

    Returns a JSON-serializable dict; ``blocker`` is set whenever automatic
    paid PT-BR translation must not be authorized.
    """
    # Verified content language (engine.language): a confident mismatch removes
    # the file from the language it claims. Everything else keeps the metadata rules.
    raw_cli_status, raw_cli_reason = raw_cli or (cli_status, cli_reason)
    mismatched = [s for s in external if _verification_status(s) == "mismatch" and _claimed_role(s)]
    external = [s for s in external if s not in mismatched]
    ext_std_br = [
        s
        for s in external
        if s.get("is_brazilian_portuguese") and _external_variant(s) == "standard"
    ]
    ext_br_access = [
        s for s in external if s.get("is_brazilian_portuguese") and _external_variant(s) == "sdh"
    ]
    ext_generic = [
        s
        for s in external
        if s.get("is_generic_portuguese") and _external_variant(s) in ("standard", "sdh")
    ]
    ext_en = [s for s in external if s.get("is_english") and not s.get("is_specialized_variant")]
    unverified = [
        {"file": s["filename"], "status": _verification_status(s)}
        for s in ext_std_br + ext_br_access + ext_generic + ext_en
        if _verification_status(s) != "match"
    ]

    normalized = [(t, normalize_track(t)) for t in tracks]
    evidence: list[dict[str, Any]] = []
    keys: list[str] = []

    def note(kind: str, key: str, **data: Any) -> None:
        if key not in keys:
            keys.append(key)
            evidence.append({"kind": kind, **data})

    for sub in ext_std_br + ext_br_access + ext_generic:
        label = "pt-BR" if sub.get("is_brazilian_portuguese") else "pt"
        variant = _external_variant(sub)
        note(
            "external",
            evidence_key("ext", file=sub["filename"].lower(), lang=label, variant=variant),
            file=sub["filename"],
            language=label,
            variant=variant,
            content=_verification_status(sub),
        )

    per_video: list[dict[str, Any]] = []
    br_text_tracks: list[dict[str, Any]] = []
    br_std_tracks: list[dict[str, Any]] = []
    std_br_any = False
    br_access: list[dict[str, Any]] = []
    br_partial_only: list[dict[str, Any]] = []
    generic: list[dict[str, Any]] = []
    european = False
    conflicts: list[dict[str, Any]] = []
    unknown_codec_br: list[dict[str, Any]] = []
    en_embedded: list[dict[str, Any]] = []
    image_only_br: list[str] = []

    for video in videos:
        probe = probes.get(video) or {"state": "not_probed", "error": None}
        mine = [(t, n) for t, n in normalized if t.get("video_file") == video]
        std_br = [
            (t, n)
            for t, n in mine
            if n["language"] == "pt-BR" and n["variant"] == "standard" and n["playback"]
        ]
        for t, n in mine:
            if n["language"] == "pt-BR" and n["variant"] == "sdh" and n["playback"]:
                br_access.append(t)
            if n["language"] == "pt-BR" and n["variant"] in ("forced", "commentary"):
                br_partial_only.append(t)
            if (
                n["language"] == "pt-BR"
                and n["variant"] in ("standard", "sdh")
                and not n["playback"]
            ):
                unknown_codec_br.append(t)
            if n["language"] in ("pt", "pt-PT") and n["variant"] in ("standard", "sdh"):
                generic.append(t)
                european = european or n["language"] == "pt-PT"
            if n["conflict_involves_portuguese"]:
                conflicts.append(t)
            if _english_eligible(t, n):
                en_embedded.append(t)
        text = [t for t, n in std_br if n["extractable"]]
        br_text_tracks += text
        br_std_tracks += [t for t, _n in std_br]
        if std_br and not text:
            image_only_br.append(video)
        std_br_any = std_br_any or bool(std_br)
        for t, n in std_br:
            note(
                "embedded",
                evidence_key(
                    "emb",
                    video=video,
                    stream=t.get("stream_index"),
                    codec=t.get("codec"),
                    lang="pt-BR",
                    variant=n["variant"],
                ),
                video=video,
                stream_index=t.get("stream_index"),
                subtitle_stream_index=t.get("subtitle_stream_index"),
                language="pt-BR",
                variant=n["variant"],
                codec=t.get("codec"),
                codec_kind=n["codec_kind"],
                title=t.get("title") or "",
                raw_language_tag=t.get("raw_language_tag"),
                basis=n["language_basis"],
            )
        if probe["state"] != "ok":
            note(
                "probe",
                evidence_key("probe", video=video, state=probe["state"]),
                video=video,
                state=probe["state"],
                error=probe.get("error"),
            )
        per_video.append(
            {
                "video": video,
                "probe": probe["state"],
                "error": probe.get("error"),
                "pt_br": "external"
                if ext_std_br
                else ("embedded" if text else ("embedded_image" if std_br else None)),
                "pt_br_tracks": [t.get("stream_index") for t, _n in std_br],
            }
        )

    for t in br_access + generic + conflicts + unknown_codec_br:
        n = normalize_track(t)
        note(
            "embedded",
            evidence_key(
                "emb",
                video=t.get("video_file"),
                stream=t.get("stream_index"),
                codec=t.get("codec"),
                lang=n["language"] or "conflict",
                variant=n["variant"],
            ),
            video=t.get("video_file"),
            stream_index=t.get("stream_index"),
            subtitle_stream_index=t.get("subtitle_stream_index"),
            language=n["language"],
            variant=n["variant"],
            codec=t.get("codec"),
            codec_kind=n["codec_kind"],
            title=t.get("title") or "",
            raw_language_tag=t.get("raw_language_tag"),
            basis=n["language_basis"],
            conflict=n["conflict"],
        )

    covered = [v for v in per_video if v["pt_br"]]
    failed = [v for v in per_video if v["probe"] == "error"]
    unprobed = [v for v in per_video if v["probe"] == "not_probed"]
    notes: list[str] = []
    if image_only_br:
        notes.append(
            "Brazilian Portuguese is embedded as an image-based track in "
            + ", ".join(image_only_br)
            + ": it plays, but cannot be converted to SRT without OCR."
        )
    if br_partial_only:
        notes.append(
            "Forced or commentary Brazilian Portuguese tracks are present; they do not count as "
            "full-dialogue coverage."
        )
    # The CLI picked its English source from the file name; when every English
    # file's text is not English there is no source left, whatever the name says.
    if (
        cli_status == "TRANSLATE"
        and not ext_en
        and any(_claimed_role(s) == "en" for s in mismatched)
    ):
        cli_status = "SKIP"
    mismatch_notes = [_mismatch_note(s) for s in mismatched]
    notes += mismatch_notes
    # Recognized from metadata (tags, titles, flags) plus verified file content.
    status: str
    blocker: dict[str, str] | None = None
    action = Action.NONE

    if videos and len(covered) == len(videos):
        status = Effective.PT_BR
        if ext_std_br:
            reason = f"Brazilian Portuguese subtitle already exists ({ext_std_br[0]['filename']})"
            if std_br_any:
                reason += "; also embedded in the video"
        else:
            first = br_text_tracks[0] if br_text_tracks else br_std_tracks[0]
            reason = f"Brazilian Portuguese subtitle embedded in the video ({_describe(first)}"
            reason += ")" if br_text_tracks else ", image-based)"
            if br_text_tracks:
                action = Action.EXTRACT_PT_BR
        blocker = {"status": status, "reason": reason}
    elif covered:
        status = Effective.PT_BR_PARTIAL
        names = ", ".join(v["video"] for v in covered)
        reason = (
            f"Brazilian Portuguese is embedded in only {len(covered)} of {len(videos)} videos "
            f"({names}); extract it or review"
        )
        action = Action.EXTRACT_PT_BR if br_text_tracks else Action.REVIEW
        blocker = {"status": status, "reason": reason}
    elif ext_br_access or br_access:
        status = Effective.PT_BR_SPECIALIZED
        what = ext_br_access[0]["filename"] if ext_br_access else _describe(br_access[0])
        reason = (
            f"Only a Brazilian Portuguese SDH/hearing-impaired subtitle exists ({what}); "
            "review it before paying to replace it"
        )
        action = Action.REVIEW
        blocker = {"status": status, "reason": reason}
    elif ext_generic or generic:
        status = Effective.GENERIC_PT
        what = ext_generic[0]["filename"] if ext_generic else _describe(generic[0])
        kind = "European Portuguese" if european and not ext_generic else "Portuguese"
        reason = (
            f"{kind} subtitle exists but is not labelled Brazilian ({what}); "
            "review the variant before translating"
        )
        action = Action.REVIEW
        blocker = {"status": status, "reason": reason}
    elif conflicts or unknown_codec_br:
        status = Effective.AMBIGUOUS
        if conflicts:
            n = normalize_track(conflicts[0])
            reason = (
                f"Conflicting subtitle language metadata ({_describe(conflicts[0])}: "
                f"{n['conflict']}); manual review required"
            )
        else:
            reason = (
                f"Brazilian Portuguese track with an unrecognized codec "
                f"({_describe(unknown_codec_br[0])}, {unknown_codec_br[0].get('codec') or '?'}); "
                "manual review required"
            )
        action = Action.REVIEW
        blocker = {"status": status, "reason": reason}
    elif failed:
        status = Effective.PROBE_FAILED
        error = failed[0]["error"] or "unknown error"
        reason = (
            f"Embedded subtitle discovery failed for {failed[0]['video']} ({error}); existing "
            "subtitles cannot be ruled out. Refresh discovery or review manually"
        )
        action = Action.REFRESH
        blocker = {"status": status, "reason": reason}
    elif unprobed:
        status = Effective.NOT_INSPECTED
        reason = (
            "Embedded subtitles have not been inspected yet; run Discover embedded before "
            "translating"
        )
        action = Action.DISCOVER
        blocker = {"status": status, "reason": reason}
    elif cli_status == "TRANSLATE":
        status, reason, action = Effective.NEEDS_TRANSLATION, cli_reason, Action.TRANSLATE
    elif cli_status == "AMBIGUOUS":
        status, reason, action = Effective.AMBIGUOUS, cli_reason, Action.REVIEW
    elif not ext_en and en_embedded:
        status = Effective.NEEDS_EXTRACTION
        reason = (
            f"No external English subtitle; extract the embedded English track first "
            f"({_describe(en_embedded[0])}), at no cost"
        )
        action = Action.EXTRACT_EN
    else:
        status, reason = Effective.NO_SOURCE, cli_reason

    pt_mismatch = any(_claimed_role(s) in ("pt-BR", "pt") for s in mismatched)
    if (
        mismatched
        and blocker is None
        and (
            status == Effective.NO_SOURCE
            or (pt_mismatch and status in (Effective.NEEDS_TRANSLATION, Effective.NEEDS_EXTRACTION))
        )
    ):
        # No valid file or track replaces the mismatched one: review, never an
        # automatic replacement. (An embedded English track is a valid alternative
        # to a mismatched English file, so that case keeps NEEDS_EXTRACTION.)
        status, action = Effective.LANGUAGE_MISMATCH, Action.REVIEW
        reason = mismatch_notes[0] + "; review it before translating or replacing"
        blocker = {"status": status, "reason": reason}

    return {
        "rules_version": RULES_VERSION,
        "status": status,
        "reason": reason,
        "action": action,
        "blocker": blocker,
        "pt_br_external": bool(ext_std_br),
        "pt_br_embedded": std_br_any,
        "pt_br_specialized": bool(ext_br_access or br_access),
        "generic_pt": bool(ext_generic or generic),
        "en_external": bool(ext_en),
        "en_embedded": bool(en_embedded),
        "pt_br_text_tracks": len(br_text_tracks),
        "videos": per_video,
        "evidence": evidence,
        "evidence_keys": keys,
        "notes": notes,
        "cli_translate": {"status": raw_cli_status, "reason": raw_cli_reason},
        "language_mismatches": [_mismatch_view(s) for s in mismatched],
        "content_unverified": unverified,
    }


def video_probes(
    videos: list[str],
    tracks: list[dict[str, Any]] | None,
    item_probe_status: str,
    item_probe_error: str | None,
) -> dict[str, dict[str, Any]]:
    """Per-video probe states reconstructed from an item-level status.

    Used for inventory rows written before per-video states were recorded:
    a video with tracks was evidently probed; otherwise the item status applies.
    """
    with_tracks = {t.get("video_file") for t in tracks or []}
    result: dict[str, dict[str, Any]] = {}
    for video in videos:
        if video in with_tracks:
            result[video] = {"state": "ok", "error": None}
        else:
            result[video] = {
                "state": item_probe_status,
                "error": item_probe_error if item_probe_status == "error" else None,
            }
    return result


def override_allows(approved: Iterable[str] | None, current: Iterable[str]) -> bool:
    """An approved retranslation stays valid only while no new target coverage appeared."""
    if approved is None:
        return False
    return set(current) <= set(approved)
