"""Media library scanning and browsing."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from subtitle_translator.subtitles import VideoClassification, classify_video, find_videos


@dataclass(frozen=True, slots=True)
class Movie:
    path: Path
    classification: VideoClassification

    @property
    def title(self) -> str:
        return self.path.stem


@dataclass(frozen=True, slots=True)
class Episode:
    path: Path
    show: str
    season: str
    episode_name: str
    classification: VideoClassification


@dataclass(frozen=True, slots=True)
class Season:
    name: str
    episodes: list[Episode] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Series:
    name: str
    seasons: list[Season] = field(default_factory=list)


def _episode_info(path: Path, root: Path) -> tuple[str, str, str]:
    try:
        relative = path.relative_to(root)
    except ValueError:
        return path.parent.name, "", path.stem

    parts = relative.parts
    show = parts[0] if parts else path.parent.name
    if len(parts) >= 3:
        season = parts[1]
        episode = path.stem
    elif len(parts) == 2:
        season = ""
        episode = path.stem
    else:
        season = ""
        episode = path.stem

    return show, season, episode


class LibraryService:
    def __init__(
        self,
        movie_path: Path,
        tv_path: Path,
        state_path: Path,
    ):
        self.movie_path = movie_path
        self.tv_path = tv_path
        self.state_path = state_path
        self._cache_path = state_path / "library_cache.json"
        self._movies: list[Movie] = []
        self._episodes: list[Episode] = []
        self._last_scan_error: str | None = None

    def _roots(self) -> Iterable[Path]:
        for path in (self.movie_path, self.tv_path):
            if path.exists() and path.is_dir():
                yield path

    def _load_cache(self) -> bool:
        if not self._cache_path.exists():
            return False
        try:
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
            self._movies = [
                Movie(
                    path=Path(m["path"]),
                    classification=VideoClassification(
                        video=Path(m["classification"]["video"]),
                        status=m["classification"]["status"],
                        reason=m["classification"]["reason"],
                    ),
                )
                for m in data.get("movies", [])
            ]
            self._episodes = [
                Episode(
                    path=Path(e["path"]),
                    show=e["show"],
                    season=e["season"],
                    episode_name=e["episode_name"],
                    classification=VideoClassification(
                        video=Path(e["classification"]["video"]),
                        status=e["classification"]["status"],
                        reason=e["classification"]["reason"],
                    ),
                )
                for e in data.get("episodes", [])
            ]
            return True
        except (json.JSONDecodeError, KeyError, OSError):
            return False

    def _save_cache(self) -> None:
        self.state_path.mkdir(parents=True, exist_ok=True)
        data = {
            "movies": [
                {
                    "path": str(m.path),
                    "classification": {
                        "video": str(m.classification.video),
                        "status": m.classification.status,
                        "reason": m.classification.reason,
                    },
                }
                for m in self._movies
            ],
            "episodes": [
                {
                    "path": str(e.path),
                    "show": e.show,
                    "season": e.season,
                    "episode_name": e.episode_name,
                    "classification": {
                        "video": str(e.classification.video),
                        "status": e.classification.status,
                        "reason": e.classification.reason,
                    },
                }
                for e in self._episodes
            ],
        }
        self._cache_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def load(self) -> None:
        self._load_cache()

    async def scan(self) -> dict[str, int]:
        """Scan configured media roots and cache results."""
        self.state_path.mkdir(parents=True, exist_ok=True)
        self._last_scan_error = None

        movies: list[Movie] = []
        episodes: list[Episode] = []

        try:
            if self.movie_path.exists() and self.movie_path.is_dir():
                for video in find_videos(self.movie_path):
                    classification = classify_video(video)
                    movies.append(Movie(path=video, classification=classification))

            if self.tv_path.exists() and self.tv_path.is_dir():
                for video in find_videos(self.tv_path):
                    show, season, episode_name = _episode_info(video, self.tv_path)
                    classification = classify_video(video)
                    episodes.append(
                        Episode(
                            path=video,
                            show=show,
                            season=season,
                            episode_name=episode_name,
                            classification=classification,
                        )
                    )
        except Exception as exc:
            self._last_scan_error = str(exc)
            raise

        self._movies = movies
        self._episodes = episodes
        self._save_cache()

        return {
            "movies": len(movies),
            "episodes": len(episodes),
        }

    @property
    def last_scan_error(self) -> str | None:
        return self._last_scan_error

    @property
    def movies(self) -> list[Movie]:
        return self._movies

    @property
    def episodes(self) -> list[Episode]:
        return self._episodes

    def get_movie(self, path: Path) -> Movie | None:
        for movie in self._movies:
            if movie.path == path:
                return movie
        return None

    def get_episode(self, path: Path) -> Episode | None:
        for episode in self._episodes:
            if episode.path == path:
                return episode
        return None

    def list_shows(self) -> list[Series]:
        shows: dict[str, dict[str, list[Episode]]] = {}
        for episode in self._episodes:
            shows.setdefault(episode.show, {}).setdefault(
                episode.season or "Unknown Season", []
            ).append(episode)

        series_list: list[Series] = []
        for show_name in sorted(shows):
            seasons = []
            for season_name in sorted(shows[show_name]):
                episodes = sorted(shows[show_name][season_name], key=lambda e: e.path.name)
                seasons.append(Season(name=season_name, episodes=episodes))
            series_list.append(Series(name=show_name, seasons=seasons))
        return series_list

    def get_show(self, name: str) -> Series | None:
        for series in self.list_shows():
            if series.name == name:
                return series
        return None

    def statistics(self) -> dict[str, int]:
        movie_counts: dict[str, int] = {"total": 0, "complete": 0, "translate": 0, "no_source": 0, "unsupported": 0, "error": 0}
        episode_counts: dict[str, int] = {"total": 0, "complete": 0, "translate": 0, "no_source": 0, "unsupported": 0, "error": 0}

        for movie in self._movies:
            movie_counts["total"] += 1
            movie_counts.setdefault(movie.classification.status.lower(), 0)
            movie_counts[movie.classification.status.lower()] += 1

        for episode in self._episodes:
            episode_counts["total"] += 1
            episode_counts.setdefault(episode.classification.status.lower(), 0)
            episode_counts[episode.classification.status.lower()] += 1

        return {
            "movies_total": movie_counts["total"],
            "movies_complete": movie_counts.get("complete", 0),
            "movies_translate": movie_counts.get("translate", 0),
            "movies_no_source": movie_counts.get("no_source", 0),
            "movies_unsupported": movie_counts.get("unsupported", 0),
            "movies_error": movie_counts.get("error", 0),
            "episodes_total": episode_counts["total"],
            "episodes_complete": episode_counts.get("complete", 0),
            "episodes_translate": episode_counts.get("translate", 0),
            "episodes_no_source": episode_counts.get("no_source", 0),
            "episodes_unsupported": episode_counts.get("unsupported", 0),
            "episodes_error": episode_counts.get("error", 0),
        }
