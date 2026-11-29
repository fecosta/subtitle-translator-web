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

import os
import re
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


def embedded_to_dict(track: EmbeddedSubtitleInventory) -> dict[str, Any]:
    return asdict(track)


def embedded_from_dict(data: dict[str, Any]) -> EmbeddedSubtitleInventory:
    fields = EmbeddedSubtitleInventory.__dataclass_fields__
    return EmbeddedSubtitleInventory(**{key: data[key] for key in fields})


# ---------------------------------------------------------------------------
# Probe cache
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ProbeResult:
    streams: list[EmbeddedSubtitleInventory]
    error: str | None
    cached: bool


class ProbeCache:
    """ffprobe results keyed by (path, size, mtime) so rescans are cheap."""

    def __init__(self, db: Any) -> None:
        self.db = db

    def get(self, video: Path, st: os.stat_result) -> ProbeResult | None:
        import json

        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM probe_cache WHERE path = ?", (str(video),)).fetchone()
        if row is None or row["size"] != st.st_size or row["mtime_ns"] != st.st_mtime_ns:
            return None
        streams = [embedded_from_dict(item) for item in json.loads(row["streams_json"])]
        return ProbeResult(streams=streams, error=row["error"], cached=True)

    def put(self, video: Path, st: os.stat_result, result: ProbeResult) -> None:
        import json

        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO probe_cache(path, size, mtime_ns, streams_json, error, "
                "probed_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    str(video),
                    st.st_size,
                    st.st_mtime_ns,
                    json.dumps([embedded_to_dict(s) for s in result.streams]),
                    result.error,
                    time.time(),
                ),
            )


def probe_video(
    video: Path,
    cache: ProbeCache | None,
    *,
    use_cache: bool = True,
    allow_probe: bool = True,
    prober: Callable[[Path], tuple[list[EmbeddedSubtitleInventory], str | None]] | None = None,
) -> ProbeResult | None:
    """Return probe results from cache, or run the CLI's ffprobe integration."""
    st = os.stat(video)
    if cache is not None and use_cache:
        cached = cache.get(video, st)
        # A cached failure (e.g. a transient NAS hiccup) is retried whenever
        # probing is allowed; only successful probes are reused.
        if cached is not None and (cached.error is None or not allow_probe):
            return cached
    if not allow_probe:
        return None
    streams, error = (prober or cli_coverage.probe_video_subtitles)(video)
    result = ProbeResult(streams=streams, error=error, cached=False)
    if cache is not None:
        cache.put(video, st, result)
    return result
