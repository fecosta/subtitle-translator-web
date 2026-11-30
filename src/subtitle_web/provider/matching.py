"""Media identification, provider query building and deterministic ranking.

Everything here is a pure function of the inventory item and the provider's
response, so ranking is reproducible and testable.

What is sent to OpenSubtitles (and nothing else): the target language, the
media type, the title (the show folder name for episodes, the movie folder or
file name for movies, without the year and id tags), the year, season and
episode numbers, IMDb/TMDb ids only when they are written in the folder or
file name as an explicit tag (``{imdb-tt0133093}``, ``[tmdbid-603]``), and
the moviehash. Local paths, the release file name, host names and inventory
data are never sent; the release name is compared locally.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass, field
from typing import Any

from .opensubtitles import internal_language, provider_language

# Explicit id tags (Jellyfin/Plex/Radarr/Sonarr conventions). A bare "tt123"
# inside a title is not trusted.
_IMDB_TAG = re.compile(r"[\[{(]\s*imdb(?:id)?[-=: ]\s*(tt\d{5,10})\s*[\]})]", re.IGNORECASE)
_TMDB_TAG = re.compile(r"[\[{(]\s*tmdb(?:id)?[-=: ]\s*(\d{1,10})\s*[\]})]", re.IGNORECASE)
_TAG = re.compile(r"[\[{]\s*(?:imdb|tmdb|tvdb)(?:id)?[-=: ][^\]}]*[\]}]", re.IGNORECASE)
_YEAR = re.compile(r"[(\[]\s*((?:19|20)\d{2})\s*[)\]]")
_BARE_YEAR = re.compile(r"(?:^|[ ._])((?:19|20)\d{2})(?:[ ._]|$)")
_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = frozenset({"the", "a", "an", "of", "and", "srt", "sub", "subs", "subtitle", "pt", "br"})

TIER_ORDER = (
    "exact_file",
    "release_exact",
    "release_similar",
    "identity_only",
    "uncertain_identity",
    "excluded",
)
TIER_LABELS = {
    "exact_file": "Exact file match (moviehash)",
    "release_exact": "Same release name (sync unverified)",
    "release_similar": "Similar release name (sync unverified)",
    "identity_only": "Same title/episode, different or unknown release (sync unverified)",
    "uncertain_identity": "Media identity uncertain",
    "excluded": "Not eligible",
}
AUTO_TIERS = frozenset({"exact_file", "release_exact"})
SIMILAR_THRESHOLD = 0.6
MAX_RESULTS_KEPT = 60


@dataclass(slots=True)
class MediaIdentity:
    kind: str  # movie | episode
    title: str
    year: int | None
    season: int | None
    episode: int | None
    imdb_id: str | None
    tmdb_id: str | None
    release: str  # local video stem (compared locally, never sent)
    moviehash: str | None = None
    moviehash_note: str | None = None
    sources: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _clean_title(text: str) -> str:
    text = _TAG.sub(" ", text)
    text = _YEAR.sub(" ", text)
    return " ".join(text.replace("_", " ").split()).strip(" -.")


# Release tags that end the title part of a file name ("Movie.2019.1080p.BluRay.x264-GRP").
_RELEASE_TAG = re.compile(
    r"(?i)^(?:\d{3,4}p|[48]k|uhd|blu-?ray|b[dr]-?rip|web(?:-?dl|-?rip)?|hdtv|hdrip|dvd(?:-?rip)?|"
    r"x26[45]|h26[45]|hevc|avc|xvid|divx|remux|hdr(?:10)?|dv|proper|repack|extended|unrated|"
    r"remastered|10bit|8bit|aac(?:2)?|ac3|dts|ddp?5|atmos|multi|dual)$"
)
_YEAR_TOKEN = re.compile(r"^[(\[]?((?:19|20)\d{2})[)\]]?$")


def _split_file_name(name: str) -> tuple[str, int | None]:
    """Title part and year of a video file name (title = before the year or a release tag).

    Used only for a movie file without its own folder, so that the rest of the
    file name (resolution, source, codec, group) is never sent to the provider.
    """
    kept: list[str] = []
    for token in re.split(r"[ ._]+", name):
        if not token:
            continue
        year = _YEAR_TOKEN.match(token)
        if kept and year:
            return _clean_title(" ".join(kept)), int(year.group(1))
        if _RELEASE_TAG.match(token.split("-")[0]):
            break
        kept.append(token)
    return _clean_title(" ".join(kept)), None


def _year(*texts: str) -> tuple[int | None, str | None]:
    for text in texts:
        match = _YEAR.search(text or "")
        if match:
            return int(match.group(1)), text
    return None, None


def identify(item: dict[str, Any]) -> MediaIdentity:
    """Identity of an inventory item from local metadata only."""
    rel_parts = [p for p in (item.get("rel_dir") or "").split("/") if p]
    video = (item.get("video_files") or [item.get("display_name") or ""])[0]
    release = video.rsplit(".", 1)[0] if "." in video else video
    sources: dict[str, str] = {}
    if item.get("kind") == "episode":
        folder = rel_parts[0] if rel_parts else item.get("show_name") or item.get("title") or ""
        title = _clean_title(folder) or _clean_title(item.get("show_name") or "")
        sources["title"] = "show folder name"
        year, _ = _year(folder)
        texts = [folder]
    else:
        folder = rel_parts[-1] if rel_parts else ""
        if folder:
            title = _clean_title(folder)
            year, _ = _year(folder, release)
        else:
            # A release-style name ("The.Matrix.1999.1080p") without a movie folder.
            title, year = _split_file_name(release)
            title = title or _clean_title(release)
        sources["title"] = (
            "movie folder name" if folder else "video file name (up to the year or release tags)"
        )
        texts = [folder, release]
    if year is not None:
        sources["year"] = "folder or file name"
    imdb = tmdb = None
    for text in texts:
        if imdb is None and (m := _IMDB_TAG.search(text or "")):
            imdb = m.group(1).lower()
            sources["imdb_id"] = "explicit tag in folder or file name"
        if tmdb is None and (m := _TMDB_TAG.search(text or "")):
            tmdb = m.group(1)
            sources["tmdb_id"] = "explicit tag in folder or file name"
    return MediaIdentity(
        kind="episode" if item.get("kind") == "episode" else "movie",
        title=title,
        year=year,
        season=item.get("season"),
        episode=item.get("episode"),
        imdb_id=imdb,
        tmdb_id=tmdb,
        release=release,
        sources=sources,
    )


def _numeric_id(value: str | None) -> str | None:
    if not value:
        return None
    digits = value.lower().removeprefix("tt").lstrip("0")
    return digits or None


def build_params(
    identity: MediaIdentity, language: str, *, use_moviehash: bool = True
) -> dict[str, Any]:
    """Provider query parameters (sorted and lower-cased by the client)."""
    params: dict[str, Any] = {"languages": provider_language(language)}
    if identity.kind == "episode":
        params["type"] = "episode"
        if identity.imdb_id:
            params["parent_imdb_id"] = _numeric_id(identity.imdb_id)
        elif identity.tmdb_id:
            params["parent_tmdb_id"] = _numeric_id(identity.tmdb_id)
        else:
            params["query"] = identity.title.lower()
        if identity.season is not None:
            params["season_number"] = identity.season
        if identity.episode is not None:
            params["episode_number"] = identity.episode
    else:
        params["type"] = "movie"
        if identity.imdb_id:
            params["imdb_id"] = _numeric_id(identity.imdb_id)
        elif identity.tmdb_id:
            params["tmdb_id"] = _numeric_id(identity.tmdb_id)
        else:
            params["query"] = identity.title.lower()
            if identity.year:
                params["year"] = identity.year
    if use_moviehash and identity.moviehash:
        params["moviehash"] = identity.moviehash
    return {k: v for k, v in params.items() if v not in (None, "")}


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return " ".join(_TOKEN.findall(text.lower()))


def release_tokens(text: str) -> set[str]:
    stem = re.sub(r"\.(srt|sub|ass|ssa|mkv|mp4|avi)$", "", (text or "").lower())
    return {t for t in _TOKEN.findall(stem) if t not in _STOP}


def release_similarity(local: str, remote: str) -> tuple[int, int]:
    """(shared tokens, tokens in either name) — shown as-is, never as a percentage."""
    a, b = release_tokens(local), release_tokens(remote)
    if not a or not b:
        return 0, len(a | b)
    return len(a & b), len(a | b)


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return None


def _float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    return None


def _str(value: Any, limit: int = 300) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text[:limit] or None


def candidate_from(raw: Any) -> dict[str, Any] | None:
    """A normalized candidate from one ``/subtitles`` result (None if unusable)."""
    if not isinstance(raw, dict) or not isinstance(raw.get("attributes"), dict):
        return None
    attrs = raw["attributes"]
    files = [f for f in attrs.get("files") or [] if isinstance(f, dict)]
    feature = attrs.get("feature_details") if isinstance(attrs.get("feature_details"), dict) else {}
    uploader = attrs.get("uploader") if isinstance(attrs.get("uploader"), dict) else {}
    file_id = _int(files[0].get("file_id")) if files else None
    return {
        "file_id": file_id,
        "file_count": len(files),
        "file_name": _str(files[0].get("file_name"), 255) if files else None,
        "subtitle_id": _str(attrs.get("subtitle_id") or raw.get("id"), 40),
        "language_raw": _str(attrs.get("language"), 20),
        "language": internal_language(attrs.get("language")),
        "release": _str(attrs.get("release"), 300),
        "format": "srt",  # downloads are requested as SRT
        "hash_match": attrs.get("moviehash_match") is True,
        "hearing_impaired": attrs.get("hearing_impaired") is True,
        "forced": attrs.get("foreign_parts_only") is True,
        "ai_translated": attrs.get("ai_translated") is True,
        "machine_translated": attrs.get("machine_translated") is True,
        "from_trusted": attrs.get("from_trusted") is True,
        "hd": attrs.get("hd") is True,
        "fps": _float(attrs.get("fps")),
        "download_count": _int(attrs.get("download_count")),
        "ratings": _float(attrs.get("ratings")),
        "votes": _int(attrs.get("votes")),
        "upload_date": _str(attrs.get("upload_date"), 40),
        "uploader": _str(uploader.get("name"), 80),
        "uploader_rank": _str(uploader.get("rank"), 40),
        "feature": {
            "type": _str(feature.get("feature_type"), 20),
            "title": _str(feature.get("title") or feature.get("movie_name"), 200),
            "parent_title": _str(feature.get("parent_title"), 200),
            "year": _int(feature.get("year")),
            "season": _int(feature.get("season_number")),
            "episode": _int(feature.get("episode_number")),
            "imdb_id": _int(feature.get("imdb_id")),
            "parent_imdb_id": _int(feature.get("parent_imdb_id")),
            "tmdb_id": _int(feature.get("tmdb_id")),
            "parent_tmdb_id": _int(feature.get("parent_tmdb_id")),
        },
    }


def _same_title(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    na, nb = _norm(_clean_title(a)), _norm(_clean_title(b))
    strip = re.compile(r"^(the|a|an) ")
    return strip.sub("", na) == strip.sub("", nb)


def evaluate(candidate: dict[str, Any], identity: MediaIdentity, language: str) -> dict[str, Any]:
    """Tier + human-readable evidence for one candidate (documented comparisons only)."""
    reasons: list[str] = []
    warnings: list[str] = []
    excluded: str | None = None
    feature = candidate["feature"]
    if candidate["file_id"] is None:
        excluded = "The provider returned no downloadable file"
    elif candidate["file_count"] != 1:
        excluded = f"Split across {candidate['file_count']} files (multi-part subtitles)"
    elif candidate["language"] != language:
        shown = candidate["language"] or candidate["language_raw"] or "unknown"
        excluded = f"Language is {shown}, not {language}"

    identity_ok = True
    identity_uncertain = False
    if identity.kind == "episode":
        if feature["season"] is None or feature["episode"] is None:
            excluded = excluded or "The provider did not report season and episode"
        elif (feature["season"], feature["episode"]) != (identity.season, identity.episode):
            excluded = excluded or (
                f"Different episode (S{feature['season']:02d}E{feature['episode']:02d})"
            )
        else:
            reasons.append(f"Season {feature['season']}, episode {feature['episode']} match")
        wanted_imdb = _int(_numeric_id(identity.imdb_id))
        if wanted_imdb and feature["parent_imdb_id"] and feature["parent_imdb_id"] != wanted_imdb:
            excluded = excluded or "Different show (IMDb id differs)"
        elif not (wanted_imdb and feature["parent_imdb_id"] == wanted_imdb):
            if not _same_title(identity.title, feature["parent_title"] or feature["title"]):
                identity_uncertain = True
                warnings.append(
                    f"Show title reported as “{feature['parent_title'] or feature['title'] or '?'}”"
                )
        else:
            reasons.append("Show IMDb id matches")
    else:
        wanted_imdb = _int(_numeric_id(identity.imdb_id))
        if wanted_imdb and feature["imdb_id"]:
            if feature["imdb_id"] != wanted_imdb:
                excluded = excluded or "Different movie (IMDb id differs)"
            else:
                reasons.append("IMDb id matches")
        else:
            if identity.year and feature["year"] and identity.year != feature["year"]:
                excluded = excluded or f"Different release year ({feature['year']})"
            elif identity.year and feature["year"] == identity.year:
                reasons.append(f"Year {identity.year} matches")
            elif not identity.year:
                identity_uncertain = True
                warnings.append("No local year to tell same-title movies apart")
            if not _same_title(identity.title, feature["title"]):
                identity_uncertain = True
                warnings.append(f"Title reported as “{feature['title'] or '?'}”")
            else:
                reasons.append("Title matches")
    identity_ok = not identity_uncertain

    shared, union = release_similarity(identity.release, candidate["release"] or "")
    if candidate["file_name"]:
        s2, u2 = release_similarity(identity.release, candidate["file_name"])
        if union == 0 or (u2 and s2 / u2 > shared / union):
            shared, union = s2, u2
    candidate["release_overlap"] = {"shared": shared, "total": union}
    release_exact = bool(
        candidate["release"] and _norm(candidate["release"]) == _norm(identity.release)
    ) or bool(
        candidate["file_name"]
        and _norm(re.sub(r"\.[a-z0-9]{2,4}$", "", candidate["file_name"].lower()))
        == _norm(identity.release)
    )
    release_similar = union > 0 and shared / union >= SIMILAR_THRESHOLD

    if excluded:
        tier = "excluded"
    elif candidate["hash_match"] and identity_ok:
        tier = "exact_file"
        reasons.insert(0, "Moviehash matches the local video file (exact file match)")
    elif candidate["hash_match"]:
        tier = "uncertain_identity"
        reasons.insert(0, "Moviehash matches, but the reported title differs")
    elif not identity_ok:
        tier = "uncertain_identity"
    elif release_exact:
        tier = "release_exact"
        reasons.append("Release name is the same as the local file")
    elif release_similar:
        tier = "release_similar"
        reasons.append(f"Release name shares {shared} of {union} tokens with the local file")
    else:
        tier = "identity_only"
    if tier != "exact_file" and tier != "excluded":
        warnings.append("Synchronization with the local file is not verified")
    if candidate["forced"]:
        warnings.append("Forced (foreign parts only): not a full subtitle")
    if candidate["hearing_impaired"]:
        warnings.append("Hearing impaired (SDH): saved with the .sdh attribute")
    if candidate["ai_translated"]:
        warnings.append("Marked as AI-translated by the provider")
    if candidate["machine_translated"]:
        warnings.append("Marked as machine-translated by the provider")
    candidate.update(
        tier=tier,
        tier_label=TIER_LABELS[tier],
        excluded_reason=excluded,
        reasons=reasons,
        warnings=warnings,
        standard=not (
            candidate["forced"]
            or candidate["hearing_impaired"]
            or candidate["ai_translated"]
            or candidate["machine_translated"]
        ),
    )
    return candidate


def _sort_key(c: dict[str, Any]) -> tuple:
    return (
        TIER_ORDER.index(c["tier"]),
        c["forced"],
        c["ai_translated"] or c["machine_translated"],
        c["hearing_impaired"],
        not c["from_trusted"],
        -(c["download_count"] or 0),
        -(c["ratings"] or 0.0),
        c["file_id"] or 0,
    )


def rank(raw_results: list[Any], identity: MediaIdentity, language: str) -> dict[str, Any]:
    """Ranked candidates and a conservative automatic recommendation (or why not)."""
    candidates: list[dict[str, Any]] = []
    seen: set[int] = set()
    for raw in raw_results:
        cand = candidate_from(raw)
        if cand is None:
            continue
        if cand["file_id"] is not None:
            if cand["file_id"] in seen:
                continue
            seen.add(cand["file_id"])
        candidates.append(evaluate(cand, identity, language))
    candidates.sort(key=_sort_key)
    candidates = candidates[:MAX_RESULTS_KEPT]
    eligible = [c for c in candidates if c["tier"] != "excluded"]
    auto = [c for c in eligible if c["tier"] in AUTO_TIERS and c["standard"]]
    recommended = None
    note: str
    if auto:
        best = auto[0]
        if best["tier"] == "release_exact" and any(
            c["tier"] == "release_exact"
            and _norm(c["release"] or "") != _norm(best["release"] or "")
            for c in auto[1:]
        ):
            note = "Several different releases match the local name; choose one manually"
        else:
            recommended = best["file_id"]
            note = (
                "Exact file match (moviehash). This identifies the file, it does not "
                "guarantee subtitle quality or perfect synchronization."
                if best["tier"] == "exact_file"
                else "Same release name as the local file; synchronization is not verified."
            )
    elif eligible:
        note = (
            "Compatible results exist, but none is an exact file or release match; review "
            "them and choose manually"
        )
    else:
        note = "No compatible result for this media item and language"
    if recommended is not None:
        outcome = "match"
    elif eligible:
        outcome = "ambiguous"
    else:
        outcome = "none"
    return {
        "outcome": outcome,
        "recommended_file_id": recommended,
        "note": note,
        "candidates": candidates,
        "counts": {
            "total": len(candidates),
            "eligible": len(eligible),
            "excluded": len(candidates) - len(eligible),
            "exact": sum(1 for c in candidates if c["tier"] == "exact_file"),
        },
    }


def output_suffix(language: str, candidate: dict[str, Any]) -> str:
    """``.pt-BR.srt`` / ``.en.sdh.srt`` … (server-side; the remote name is never used)."""
    if language not in ("pt-BR", "en"):
        raise ValueError(f"Unsupported language {language}")
    attrs = []
    if candidate.get("hearing_impaired"):
        attrs.append("sdh")
    if candidate.get("forced"):
        attrs.append("forced")
    return "." + ".".join([language, *attrs]) + ".srt"
