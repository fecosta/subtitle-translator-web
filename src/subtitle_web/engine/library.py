"""Library discovery built from the CLI's coverage primitives.

``read_directory`` reproduces the per-directory logic of
``subtranslate.coverage.scan_coverage``: videos are grouped by their stem,
external SRT files are associated only when their parsed movie name (or the
legacy ``Movie.eng.pt-BR`` base) matches exactly one video stem in the same
directory, and anything matching several videos is reported as ambiguous.
Directory proximity alone never associates a subtitle.

Because grouping is per video stem, every TV episode file is its own media
item even when a whole season shares a directory.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from subtranslate import coverage as cli_coverage
from subtranslate.coverage import (
    EmbeddedSubtitleInventory,
    SubtitleInventory,
    _associate_subtitles,
    _candidate_movie_names,
    _classify,
    _is_srt_file,
    _is_video_file,
)
from subtranslate.naming import SubtitleName, parse_subtitle_name

from .coverage import specialized_forced, specialized_sdh

# ---------------------------------------------------------------------------
# Directory state (CLI coverage association)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class DirectoryState:
    path: Path
    videos: dict[str, list[Path]]
    display_names: dict[str, str]
    srts: list[tuple[Path, SubtitleName, frozenset[str]]]
    associated: dict[str, list[SubtitleInventory]]
    ambiguous: dict[str, list[str]]
    file_names_lower: set[str]
    errors: list[tuple[Path, str]] = field(default_factory=list)

    def category(self, stem: str) -> str:
        return _classify(tuple(self.associated.get(stem, ())), tuple(self.ambiguous.get(stem, ())))

    def has_name(self, name: str) -> bool:
        """Case-insensitive existence check against the directory listing."""
        return name.lower() in self.file_names_lower


def read_directory(path: Path, files: list[str] | None = None) -> DirectoryState:
    errors: list[tuple[Path, str]] = []
    if files is None:
        files = []
        with os.scandir(path) as iterator:
            for entry in iterator:
                if entry.is_symlink() or entry.is_file(follow_symlinks=False):
                    files.append(entry.name)
    files = sorted(files)

    videos: dict[str, list[Path]] = defaultdict(list)
    display_names: dict[str, str] = {}
    srts: list[tuple[Path, SubtitleName, frozenset[str]]] = []
    for filename in files:
        file_path = path / filename
        if _is_video_file(file_path):
            key = file_path.stem.lower()
            videos[key].append(file_path)
            display_names.setdefault(key, file_path.stem)
        elif _is_srt_file(file_path):
            try:
                parsed = parse_subtitle_name(file_path)
            except Exception as exc:  # noqa: BLE001 - CLI parity
                errors.append((file_path, str(exc)))
                continue
            srts.append((file_path, parsed, _candidate_movie_names(parsed)))

    associated, ambiguous = _associate_subtitles(set(videos), srts)
    return DirectoryState(
        path=path,
        videos=dict(videos),
        display_names=display_names,
        srts=srts,
        associated=associated,
        ambiguous=ambiguous,
        file_names_lower={name.lower() for name in files},
        errors=errors,
    )


# ---------------------------------------------------------------------------
# TV metadata (web-specific adapter)
# ---------------------------------------------------------------------------

_SXXEYY = re.compile(r"(?i)(?<![a-z0-9])s(\d{1,2})[ ._-]?e(\d{1,3})(?:[ ._-]?-?e(\d{1,3}))?")
_NXNN = re.compile(r"(?<![0-9])(\d{1,2})x(\d{2,3})(?![0-9])")
_SEASON_DIR = re.compile(r"(?i)^(?:season|temporada|series|s)[ ._-]*(\d{1,3})$")


@dataclass(frozen=True, slots=True)
class EpisodeInfo:
    show: str
    season: int | None
    episode: int | None
    code: str | None


def parse_episode(rel_dir: str, stem: str) -> EpisodeInfo:
    parts = [part for part in rel_dir.split("/") if part]
    show = parts[0] if parts else re.split(r"[ ._-][Ss]\d", stem)[0].replace(".", " ").strip()
    season: int | None = None
    episode: int | None = None
    code: str | None = None

    match = _SXXEYY.search(stem)
    if match:
        season, episode = int(match.group(1)), int(match.group(2))
        code = f"S{season:02d}E{episode:02d}"
        if match.group(3):
            code += f"-E{int(match.group(3)):02d}"
    else:
        alt = _NXNN.search(stem)
        if alt:
            season, episode = int(alt.group(1)), int(alt.group(2))
            code = f"S{season:02d}E{episode:02d}"
    if season is None:
        for part in reversed(parts[1:]):
            dir_match = _SEASON_DIR.match(part)
            if dir_match:
                season = int(dir_match.group(1))
                break
            if part.lower() in {"specials", "extras"}:
                season = 0
                break
    return EpisodeInfo(show=show or stem, season=season, episode=episode, code=code)


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------


def subtitle_to_dict(sub: SubtitleInventory) -> dict[str, Any]:
    data = asdict(sub)
    data["filename"] = sub.path.name
    data.pop("path", None)
    data["attributes"] = list(sub.attributes)
    return data


def embedded_to_dict(
    track: EmbeddedSubtitleInventory, disposition: dict[str, int] | None = None
) -> dict[str, Any]:
    data = asdict(track)
    if disposition is not None:
        data["disposition"] = dict(disposition)
    return data


def embedded_from_dict(data: dict[str, Any]) -> EmbeddedSubtitleInventory:
    fields = EmbeddedSubtitleInventory.__dataclass_fields__
    return EmbeddedSubtitleInventory(**{key: data[key] for key in fields})


# ---------------------------------------------------------------------------
# ffprobe (web adapter around the CLI parser)
# ---------------------------------------------------------------------------

# Every disposition flag, not only forced/hearing_impaired as in the CLI call,
# so commentary and caption flags are visible to the coverage rules.
FFPROBE_ENTRIES = "stream=index,codec_name:stream_tags=language,title:stream_disposition"
_DISPOSITIONS = (
    "default",
    "forced",
    "hearing_impaired",
    "visual_impaired",
    "comment",
    "captions",
    "descriptions",
)

ProbeOutput = tuple[list[EmbeddedSubtitleInventory], str | None, dict[int, dict[str, int]] | None]


def disposition_of(stream: dict[str, Any]) -> dict[str, int]:
    raw = stream.get("disposition") or {}
    return {key: int(bool(raw.get(key))) for key in _DISPOSITIONS}


def probe_subtitle_streams(video: Path) -> ProbeOutput:
    """``subtranslate.coverage.probe_video_subtitles`` plus raw dispositions.

    Streams are parsed with the CLI's ``_parse_embedded_stream`` so every CLI
    field is identical; error messages match the CLI's. Returns
    ``(streams, error, dispositions by subtitle stream index)``.
    """
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "s",
                "-show_entries",
                FFPROBE_ENTRIES,
                "-of",
                "json",
                str(video),
            ],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=cli_coverage.FFPROBE_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as exc:
        return [], f"ffprobe not found: {exc}", None
    except subprocess.TimeoutExpired:
        timeout = cli_coverage.FFPROBE_TIMEOUT_SECONDS
        return [], f"ffprobe timed out after {timeout}s for {video.name}", None
    except OSError as exc:
        return [], f"ffprobe could not be executed: {exc}", None
    if result.returncode != 0:
        return [], f"ffprobe failed for {video.name}: {result.stderr.strip()}", None
    try:
        data = json.loads(result.stdout)
        streams = data.get("streams", []) or []
        parsed = [
            cli_coverage._parse_embedded_stream(stream, index, video)
            for index, stream in enumerate(streams)
        ]
        dispositions = {index: disposition_of(stream) for index, stream in enumerate(streams)}
    except json.JSONDecodeError as exc:
        return [], f"ffprobe output is not valid JSON for {video.name}: {exc}", None
    except (AttributeError, TypeError, ValueError) as exc:
        return [], f"ffprobe output has an unexpected shape for {video.name}: {exc}", None
    return parsed, None, dispositions


# ---------------------------------------------------------------------------
# Probe cache
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ProbeResult:
    streams: list[EmbeddedSubtitleInventory]
    error: str | None
    cached: bool
    # Raw dispositions by subtitle stream index; None when unknown (a probe
    # cached by an earlier version, which stored only the CLI fields).
    dispositions: dict[int, dict[str, int]] | None = None

    def track_dicts(self) -> list[dict[str, Any]]:
        known = self.dispositions
        return [
            embedded_to_dict(
                track, known.get(track.subtitle_stream_index) if known is not None else None
            )
            for track in self.streams
        ]


class ProbeCache:
    """ffprobe results keyed by (path, size, mtime) so rescans are cheap.

    The row format is unchanged from earlier versions (a JSON list of CLI
    stream dicts); dispositions travel as an extra key that older versions
    ignore, so the database stays readable by the previous release.
    """

    def __init__(self, db: Any) -> None:
        self.db = db

    def get(self, video: Path, st: os.stat_result) -> ProbeResult | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM probe_cache WHERE path = ?", (str(video),)).fetchone()
        if row is None or row["size"] != st.st_size or row["mtime_ns"] != st.st_mtime_ns:
            return None
        items = json.loads(row["streams_json"])
        streams = [embedded_from_dict(item) for item in items]
        dispositions: dict[int, dict[str, int]] | None = None
        if all("disposition" in item for item in items):
            dispositions = {
                int(item["subtitle_stream_index"]): dict(item["disposition"]) for item in items
            }
        return ProbeResult(
            streams=streams, error=row["error"], cached=True, dispositions=dispositions
        )

    def put(self, video: Path, st: os.stat_result, result: ProbeResult) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO probe_cache(path, size, mtime_ns, streams_json, error, "
                "probed_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    str(video),
                    st.st_size,
                    st.st_mtime_ns,
                    json.dumps(result.track_dicts()),
                    result.error,
                    time.time(),
                ),
            )


Prober = Callable[[Path], tuple[Any, ...]]


def probe_video(
    video: Path,
    cache: ProbeCache | None,
    *,
    use_cache: bool = True,
    allow_probe: bool = True,
    refresh_legacy: bool = False,
    prober: Prober | None = None,
) -> ProbeResult | None:
    """Return probe results from cache, or run ffprobe (CLI parser, all dispositions).

    ``refresh_legacy`` re-probes cache entries written by earlier versions
    (no dispositions) when probing is allowed; background discovery uses it.
    """
    st = os.stat(video)
    if cache is not None and use_cache:
        cached = cache.get(video, st)
        # A cached failure (e.g. a transient NAS hiccup) is retried whenever
        # probing is allowed; only successful probes are reused.
        if cached is not None and (
            not allow_probe
            or (cached.error is None and not (refresh_legacy and cached.dispositions is None))
        ):
            return cached
    if not allow_probe:
        return None
    output = (prober or probe_subtitle_streams)(video)
    streams, error = output[0], output[1]
    dispositions = output[2] if len(output) > 2 else None
    if dispositions is not None:
        streams = [
            _refine_specialized(s, dispositions.get(s.subtitle_stream_index, {})) for s in streams
        ]
    result = ProbeResult(streams=streams, error=error, cached=False, dispositions=dispositions)
    if cache is not None:
        cache.put(video, st, result)
    return result


def _refine_specialized(
    track: EmbeddedSubtitleInventory, disposition: dict[str, Any]
) -> EmbeddedSubtitleInventory:
    """Re-derive ``is_sdh`` and ``is_forced`` with the web's title rules (coverage.py).

    The CLI flags any title containing the token "hi" or the word "forced", so
    "Hi-Res" looks hearing-impaired and "Non-Forced" looks forced. Only possible
    when the real dispositions are known; the rest of the CLI parse is kept.
    """
    sdh = specialized_sdh(track.title, disposition)
    forced = specialized_forced(track.title, disposition)
    if sdh == track.is_sdh and forced == track.is_forced:
        return track
    return dataclasses.replace(track, is_sdh=sdh, is_forced=forced)


@dataclass(slots=True)
class VideoProbes:
    """Probe outcome for every video of one media item."""

    tracks: list[dict[str, Any]]
    states: dict[str, dict[str, Any]]
    streams: list[EmbeddedSubtitleInventory]
    probe_error: str | None
    not_probed: bool
    fresh: int

    @property
    def embedded(self) -> list[EmbeddedSubtitleInventory] | None:
        """CLI view: ``None`` when unknown (not probed and nothing failed)."""
        return None if self.not_probed and self.probe_error is None else self.streams


def probe_item_videos(
    videos: list[Path],
    cache: ProbeCache | None,
    *,
    use_cache: bool = True,
    allow_probe: bool = True,
    refresh_legacy: bool = False,
    max_fresh: int | None = None,
) -> VideoProbes:
    """Probe (or read cached probes for) every video of one media item.

    ``max_fresh`` caps the number of new ffprobe runs; videos beyond it stay
    "not probed" (planning budget).
    """
    tracks: list[dict[str, Any]] = []
    states: dict[str, dict[str, Any]] = {}
    streams: list[EmbeddedSubtitleInventory] = []
    probe_error: str | None = None
    not_probed = False
    fresh = 0
    for video in sorted(videos):
        try:
            result = probe_video(
                video,
                cache,
                use_cache=use_cache,
                allow_probe=allow_probe and (max_fresh is None or fresh < max_fresh),
                refresh_legacy=refresh_legacy,
            )
        except OSError as exc:
            message = f"cannot read {video.name}: {exc.strerror or exc}"
            probe_error = probe_error or message
            states[video.name] = {"state": "error", "error": message}
            continue
        if result is None:
            not_probed = True
            states[video.name] = {"state": "not_probed", "error": None}
            continue
        fresh += 0 if result.cached else 1
        streams.extend(result.streams)
        tracks.extend(result.track_dicts())
        if result.error:
            probe_error = probe_error or result.error
            states[video.name] = {"state": "error", "error": result.error}
        else:
            states[video.name] = {"state": "ok", "error": None}
    return VideoProbes(
        tracks=tracks,
        states=states,
        streams=streams,
        probe_error=probe_error,
        not_probed=not_probed,
        fresh=fresh,
    )
