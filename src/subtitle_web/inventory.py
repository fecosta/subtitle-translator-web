"""Persistent library inventory: scanning, querying, coverage summaries and exports.

Scans never replace the stored inventory unless storage identity is verified
both before and after the walk, the library root itself could be listed,
and the result is not a suspicious empty library. A NAS outage therefore
leaves the previous inventory in place, flagged as stale.
"""

from __future__ import annotations

import csv
import io
import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from subtranslate.coverage import VIDEO_EXTENSIONS, CoverageStatus, EmbeddedSubtitleInventory
from subtranslate.extract import select_eligible_track

from .config import AppConfig, LibraryRoot
from .db import Database
from .engine.coverage import (
    DISCOVERY_STATUSES,
    EFFECTIVE_ORDER,
    REVIEW_STATUSES,
    RULES_VERSION,
    Action,
    Effective,
    evaluate_item,
    normalize_track,
    video_probes,
)
from .engine.decisions import (
    ExtractionStatus,
    TranslationDecision,
    default_ptbr_track,
    eligible_tracks,
    external_dicts,
    extraction_decisions,
    item_coverage,
    policy_decision,
    ptbr_candidates,
    translation_decision,
    usable_streams,
)
from .engine.library import (
    DirectoryState,
    ProbeCache,
    embedded_from_dict,
    parse_episode,
    probe_item_videos,
    read_directory,
)
from .engine.pricing import DEFAULT_TARGET_LANG
from .engine.translation import JobStop
from .paths import PathRejected, relative_to_root, safe_join
from .sanitize import safe_message
from .storage import StorageMonitor, StorageUnavailable
from .verification import VerificationStore

CATEGORIES = [
    CoverageStatus.HAS_PT_BR,
    CoverageStatus.HAS_GENERIC_PT,
    CoverageStatus.HAS_EN_ONLY,
    CoverageStatus.HAS_UNLABELED,
    CoverageStatus.HAS_SPECIALIZED_ONLY,
    CoverageStatus.NO_EXTERNAL_SUBS,
    CoverageStatus.AMBIGUOUS,
]

SORTS = {
    "title": "title COLLATE NOCASE, show_name COLLATE NOCASE, season, episode, display_name",
    "name": "display_name COLLATE NOCASE",
    "category": "category, title COLLATE NOCASE",
    "path": "rel_dir COLLATE NOCASE, display_name COLLATE NOCASE",
    "updated": "updated_at",
    "episode": "show_name COLLATE NOCASE, season, episode, display_name",
}


class ScanFailed(Exception):
    pass


UNKNOWN_SEASON = "unknown"


def parse_season(value: Any) -> int | str | None:
    """A season filter value: ``None`` (all), an int (0 = specials) or ``"unknown"``."""
    if value is None or value == "":
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        if value < 0:
            raise ValueError("Season must be zero or positive")
        return value
    text = str(value).strip().lower()
    if text == UNKNOWN_SEASON:
        return UNKNOWN_SEASON
    if text.isdigit() and len(text) <= 4:
        return int(text)
    raise ValueError("Season must be a number or 'unknown'")


def season_label(season: int | None) -> str:
    if season is None:
        return "Unknown season"
    if season == 0:
        return "Specials"
    return f"Season {season}"


class Inventory:
    def __init__(
        self,
        db: Database,
        config: AppConfig,
        storage: StorageMonitor,
        probe_cache: ProbeCache,
    ) -> None:
        self.db = db
        self.config = config
        self.storage = storage
        self.probe_cache = probe_cache
        # Stored language verifications, looked up by size/mtime only (never reads subtitles).
        self.verifications = VerificationStore(db, config)

    # ------------------------------------------------------------------ config
    def library_prefs(self, key: str) -> dict[str, Any]:
        return {
            "enabled": bool(self.db.get_setting(f"library.{key}.enabled", True)),
            "subpath": str(self.db.get_setting(f"library.{key}.subpath", "")),
        }

    def scan_base(self, root: LibraryRoot) -> Path:
        subpath = self.library_prefs(root.key)["subpath"]
        if not subpath:
            return root.path
        return safe_join(root.path, subpath)

    def libraries(self) -> list[dict[str, Any]]:
        result = []
        for root in self.config.roots:
            prefs = self.library_prefs(root.key)
            with self.db.connect() as conn:
                last = conn.execute(
                    "SELECT * FROM scans WHERE library_key = ? ORDER BY id DESC LIMIT 1",
                    (root.key,),
                ).fetchone()
                last_ok = conn.execute(
                    "SELECT * FROM scans WHERE library_key = ? AND status IN "
                    "('complete','partial') ORDER BY id DESC LIMIT 1",
                    (root.key,),
                ).fetchone()
                count = conn.execute(
                    "SELECT COUNT(*) AS n FROM media_items WHERE library_key = ?", (root.key,)
                ).fetchone()["n"]
            result.append(
                {
                    "key": root.key,
                    "kind": root.kind,
                    "label": root.label,
                    "path": str(root.path),
                    "enabled": prefs["enabled"],
                    "subpath": prefs["subpath"],
                    "items": count,
                    "last_scan": _scan_dict(last),
                    "last_successful_scan": _scan_dict(last_ok),
                    "freshness": self._freshness(last, last_ok),
                }
            )
        return result

    def _freshness(self, last: Any, last_ok: Any) -> str:
        if last_ok is None:
            return "unavailable"
        status = self.storage.last
        if status is not None and not status.ok:
            return "stale"
        if (
            last is not None
            and last["status"] in ("failed", "running")
            and last["id"] != last_ok["id"]
        ):
            return "stale" if last["status"] == "failed" else "refreshing"
        if last_ok["status"] == "partial":
            return "partial"
        return "current"

    # ------------------------------------------------------------------- scan
    def scan_root(
        self,
        root: LibraryRoot,
        *,
        job_id: int | None,
        probe: bool,
        reprobe: bool = False,
        progress: Callable[[dict[str, Any]], None] = lambda _p: None,
        should_stop: Callable[[], None] = lambda: None,
    ) -> dict[str, Any]:
        kind = "coverage" if probe else "library"
        started = time.time()
        with self.db.transaction() as conn:
            scan_id = conn.execute(
                "INSERT INTO scans(library_key, job_id, kind, status, started_at) "
                "VALUES (?, ?, ?, 'running', ?)",
                (root.key, job_id, kind, started),
            ).lastrowid

        try:
            summary = self._scan(
                root,
                scan_id,
                probe=probe,
                reprobe=reprobe,
                progress=progress,
                should_stop=should_stop,
            )
        except JobStop as stop:
            self._finish_scan(
                scan_id,
                "failed",
                message=f"Scan stopped ({stop.reason}); previous inventory preserved",
            )
            raise
        except (ScanFailed, StorageUnavailable, PathRejected, OSError) as exc:
            self._finish_scan(scan_id, "failed", message=safe_message(str(exc)))
            raise ScanFailed(str(exc)) from exc
        return summary

    def _finish_scan(self, scan_id: int, status: str, *, message: str, **counts: Any) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE scans SET status = ?, finished_at = ?, message = ?, "
                "directories = COALESCE(?, directories), videos = COALESCE(?, videos), "
                "items = COALESCE(?, items), probed = COALESCE(?, probed), "
                "errors_json = COALESCE(?, errors_json) WHERE id = ?",
                (
                    status,
                    time.time(),
                    message,
                    counts.get("directories"),
                    counts.get("videos"),
                    counts.get("items"),
                    counts.get("probed"),
                    counts.get("errors_json"),
                    scan_id,
                ),
            )

    def _scan(
        self,
        root: LibraryRoot,
        scan_id: int,
        *,
        probe: bool,
        reprobe: bool,
        progress: Callable[[dict[str, Any]], None],
        should_stop: Callable[[], None],
    ) -> dict[str, Any]:
        self.storage.require_ok()
        base = self.scan_base(root)

        walk_errors: list[tuple[str, str]] = []
        root_failed: list[str] = []

        def on_error(error: OSError) -> None:
            name = error.filename or ""
            if os.path.normpath(str(name)) == os.path.normpath(str(base)):
                root_failed.append(error.strerror or str(error))
            walk_errors.append((self._rel(root, Path(name)), error.strerror or str(error)))

        directories: list[tuple[Path, list[str]]] = []
        total_videos = 0
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False, onerror=on_error):
            should_stop()
            dirnames.sort()
            directories.append((Path(dirpath), sorted(filenames)))
            total_videos += sum(
                1 for name in filenames if os.path.splitext(name)[1].lower() in VIDEO_EXTENSIONS
            )
            if len(directories) % 50 == 0:
                progress({"phase": "listing", "directories": len(directories)})
        if root_failed:
            raise ScanFailed(f"Library root could not be listed: {root_failed[0]}")

        items: list[dict[str, Any]] = []
        processed_videos = 0
        probed = 0
        for dirpath, filenames in directories:
            should_stop()
            try:
                state = read_directory(dirpath, filenames)
            except OSError as exc:
                walk_errors.append((self._rel(root, dirpath), exc.strerror or str(exc)))
                continue
            for path, reason in state.errors:
                walk_errors.append((self._rel(root, path), reason))
            for stem in sorted(state.videos):
                should_stop()
                item, did_probe = self._build_item(root, state, stem, probe=probe, reprobe=reprobe)
                probed += did_probe
                if item["probe_error"]:
                    walk_errors.append((item["rel_path"], item["probe_error"]))
                items.append(item)
                processed_videos += len(state.videos[stem])
                progress(
                    {
                        "phase": "probing" if probe else "indexing",
                        "current": item["rel_path"],
                        "processed": processed_videos,
                        "total": max(total_videos, processed_videos),
                    }
                )

        # Re-verify storage before replacing anything: a NAS that vanished
        # mid-walk must not produce a truncated inventory.
        self.storage.require_ok()
        with self.db.connect() as conn:
            previous = conn.execute(
                "SELECT COUNT(*) AS n FROM media_items WHERE library_key = ?", (root.key,)
            ).fetchone()["n"]
        if not items and previous > 0:
            raise ScanFailed(
                "The library returned no media although the previous inventory had "
                f"{previous} items; the previous inventory was preserved. Verify the NAS."
            )

        status = "partial" if walk_errors else "complete"
        now = time.time()
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM media_items WHERE library_key = ?", (root.key,))
            for item in items:
                _insert_item(conn, root.key, item, scan_id, now)
            conn.execute(
                "UPDATE scans SET status = ?, finished_at = ?, directories = ?, videos = ?, "
                "items = ?, probed = ?, errors_json = ?, message = ? WHERE id = ?",
                (
                    status,
                    now,
                    len(directories),
                    processed_videos,
                    len(items),
                    probed,
                    json.dumps(
                        [{"path": p, "reason": safe_message(r, 500)} for p, r in walk_errors][:500]
                    ),
                    f"{len(items)} media items indexed"
                    + (f"; {len(walk_errors)} problems" if walk_errors else ""),
                    scan_id,
                ),
            )
        return {
            "library": root.key,
            "status": status,
            "directories": len(directories),
            "videos": processed_videos,
            "items": len(items),
            "probed": probed,
            "errors": len(walk_errors),
        }

    def _rel(self, root: LibraryRoot, path: Path) -> str:
        try:
            return relative_to_root(path, root.path)
        except PathRejected:
            return path.name

    def _build_item(
        self,
        root: LibraryRoot,
        state: DirectoryState,
        stem: str,
        *,
        probe: bool,
        reprobe: bool,
    ) -> tuple[dict[str, Any], int]:
        videos = sorted(state.videos[stem])
        rel_dir = self._rel(root, state.path)
        display = state.display_names[stem]

        # Background discovery also upgrades probes cached by earlier versions
        # (which lack dispositions); plain library scans only read the cache.
        probes = probe_item_videos(
            videos,
            self.probe_cache,
            use_cache=not reprobe,
            allow_probe=probe,
            refresh_legacy=probe,
        )
        did_probe = probes.fresh
        probe_error = probes.probe_error
        # Unknown (not probed) only when nothing failed; a probe error is a
        # definite result that the CLI rules treat as "skip".
        embedded = probes.embedded

        category = state.category(stem)
        coverage = item_coverage(state, stem, probes, self.verifications)
        tdecision = policy_decision(
            translation_decision(
                state, stem, target_lang=DEFAULT_TARGET_LANG, verifications=self.verifications
            ),
            coverage,
            target_lang=DEFAULT_TARGET_LANG,
        )
        edecisions = extraction_decisions(state, stem, embedded, probe_error)
        would = [d for d in edecisions if d.status == ExtractionStatus.WOULD_EXTRACT]
        extract_status = "ELIGIBLE" if would else "SKIP"
        extract_reason = (
            f"{len(would)} track(s) can be extracted"
            if would
            else (edecisions[0].reason if edecisions else "no video")
        )
        if embedded is None:
            extract_status, extract_reason = "UNKNOWN", "embedded tracks not probed yet"

        embedded_dicts: list[dict[str, Any]] | None = None
        if embedded is not None:
            embedded_dicts = []
            usable = tuple(usable_streams(embedded))
            for video in videos:
                selected = select_eligible_track(usable, video.name)
                eligible = {t.subtitle_stream_index for t in eligible_tracks(embedded, video.name)}
                for data in probes.tracks:
                    if data["video_file"] != video.name:
                        continue
                    track = embedded_from_dict(data)
                    data = dict(data)
                    data["eligible"] = track.subtitle_stream_index in eligible
                    data["selected"] = selected is not None and (
                        selected.subtitle_stream_index == track.subtitle_stream_index
                    )
                    data["ineligible_reason"] = _ineligible_reason(track)
                    embedded_dicts.append(data)

        info = parse_episode(rel_dir, display) if root.kind == "tv" else None
        title = info.show if info else (rel_dir.split("/")[-1] if rel_dir else display)
        item = {
            "item_key": f"{rel_dir}/{stem}" if rel_dir else stem,
            "kind": "episode" if root.kind == "tv" else "movie",
            "rel_dir": rel_dir,
            "rel_path": f"{rel_dir}/{display}" if rel_dir else display,
            "display_name": display,
            "title": title,
            "show_name": info.show if info else None,
            "season": info.season if info else None,
            "episode": info.episode if info else None,
            "episode_code": info.code if info else None,
            "video_files": [v.name for v in videos],
            "category": category,
            "ambiguous": list(state.ambiguous.get(stem, [])),
            "external": external_dicts(state, stem, self.verifications),
            "embedded": embedded_dicts,
            "probe_status": "not_probed"
            if embedded is None
            else ("error" if probe_error else "ok"),
            "probe_error": safe_message(probe_error, 500) if probe_error else None,
            "eligible_tracks": len(would),
            "translate_status": tdecision.status,
            "translate_reason": tdecision.reason,
            "extract_status": extract_status,
            "extract_reason": extract_reason,
            "coverage": coverage,
        }
        return item, did_probe

    # -------------------------------------------------------------- coverage
    def backfill_coverage(self) -> int:
        """Evaluate effective coverage for rows stored without it (or with old rules).

        Uses only the metadata already in the inventory: no filesystem access,
        no probing. Rows written before this feature get coverage at startup,
        so an upgrade needs no rescan.
        """
        updated = 0
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT id, video_files_json, external_json, embedded_json, probe_status, "
                "probe_error, translate_status, translate_reason, coverage_json FROM media_items"
            ).fetchall()
        changes: list[tuple[Any, ...]] = []
        for row in rows:
            previous = json.loads(row["coverage_json"]) if row["coverage_json"] else None
            if previous is not None and previous.get("rules_version") == RULES_VERSION:
                continue
            videos = json.loads(row["video_files_json"])
            tracks = json.loads(row["embedded_json"]) if row["embedded_json"] else []
            if previous is not None:
                cli = previous["cli_translate"]
                states = {
                    v["video"]: {"state": v["probe"], "error": v["error"]}
                    for v in previous["videos"]
                }
            else:
                cli = {"status": row["translate_status"], "reason": row["translate_reason"]}
                states = video_probes(videos, tracks, row["probe_status"], row["probe_error"])
            coverage = evaluate_item(
                videos=videos,
                external=json.loads(row["external_json"]),
                tracks=tracks,
                probes=states,
                cli_status=cli["status"],
                cli_reason=cli["reason"] or "",
            )
            decision = policy_decision(
                TranslationDecision(cli["status"], cli["reason"] or ""),
                coverage,
                target_lang=DEFAULT_TARGET_LANG,
            )
            changes.append(
                (
                    decision.status,
                    decision.reason,
                    *_coverage_columns(coverage),
                    row["id"],
                )
            )
        if changes:
            with self.db.transaction() as conn:
                conn.executemany(
                    "UPDATE media_items SET translate_status = ?, translate_reason = ?, "
                    "coverage_status = ?, coverage_action = ?, ptbr_external = ?, "
                    "ptbr_embedded = ?, generic_pt = ?, coverage_json = ? WHERE id = ?",
                    changes,
                )
            updated = len(changes)
        return updated

    def refresh_item(
        self, library_key: str, item_key: str, *, probe: bool = False, reprobe: bool = False
    ) -> bool:
        """Re-evaluate one item after the app wrote a subtitle next to it.

        With ``probe`` the item's videos are inspected (scoped coverage
        discovery). Returns False when the item could not be refreshed.
        """
        try:
            root = self.config.root(library_key)
            rel_dir, _, stem = item_key.rpartition("/")
            directory = safe_join(root.path, rel_dir) if rel_dir else root.path
            state = read_directory(directory)
        except (KeyError, OSError, PathRejected):
            return False
        if stem not in state.videos:
            return False
        item, _ = self._build_item(root, state, stem, probe=probe, reprobe=reprobe)
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT id, scan_id FROM media_items WHERE library_key = ? AND item_key = ?",
                (library_key, item_key),
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                "DELETE FROM media_items WHERE library_key = ? AND item_key = ?",
                (library_key, item_key),
            )
            # Same row id: open detail views and selections stay valid after a refresh.
            _insert_item(conn, library_key, item, row["scan_id"], time.time(), item_id=row["id"])
        return True

    def item_by_key(self, library_key: str, item_key: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM media_items WHERE library_key = ? AND item_key = ?",
                (library_key, item_key),
            ).fetchone()
        return item_detail(row) if row else None

    # ------------------------------------------------------------------ query
    def _filters(self, params: dict[str, Any]) -> tuple[str, list[Any]]:
        clauses = ["library_key = ?"]
        args: list[Any] = [params["library"]]
        query = (params.get("q") or "").strip()
        if query:
            like = f"%{query.replace('%', r'\%').replace('_', r'\_')}%"
            clauses.append(
                "(display_name LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\' "
                "OR rel_dir LIKE ? ESCAPE '\\')"
            )
            args += [like, like, like]
        categories = [c for c in params.get("categories") or [] if c in CATEGORIES]
        if categories:
            clauses.append(f"category IN ({','.join('?' * len(categories))})")
            args += categories
        if params.get("missing_ptbr"):
            # Effective coverage: determined not to have standard PT-BR (unknowns excluded).
            clauses.append("coverage_status NOT IN (?, ?, ?)")
            args += [Effective.PT_BR, Effective.NOT_INSPECTED, Effective.PROBE_FAILED]
        if params.get("ptbr_available"):
            clauses.append("coverage_status = ?")
            args.append(Effective.PT_BR)
        if params.get("ptbr_embedded"):
            clauses.append("ptbr_embedded = 1")
        if params.get("ptbr_external"):
            clauses.append("ptbr_external = 1")
        if params.get("generic_pt"):
            clauses.append("generic_pt = 1")
        if params.get("needs_review"):
            review = sorted(REVIEW_STATUSES)
            clauses.append(f"coverage_status IN ({','.join('?' * len(review))})")
            args += review
        if params.get("not_inspected"):
            clauses.append("coverage_status = ?")
            args.append(Effective.NOT_INSPECTED)
        if params.get("discovery_incomplete"):
            # Not inspected or inspection failed: the dashboard's "Discovery incomplete".
            pending = sorted(DISCOVERY_STATUSES)
            clauses.append(f"coverage_status IN ({','.join('?' * len(pending))})")
            args += pending
        if params.get("extract_ptbr"):
            clauses.append("coverage_action = ?")
            args.append(Action.EXTRACT_PT_BR)
        if params.get("ambiguous"):
            clauses.append("(category = ? OR translate_status = 'AMBIGUOUS')")
            args.append(CoverageStatus.AMBIGUOUS)
        if params.get("extractable"):
            clauses.append("eligible_tracks > 0")
        if params.get("translatable"):
            clauses.append("translate_status = 'TRANSLATE'")
        if params.get("probe_error"):
            clauses.append("probe_status = 'error'")
        if params.get("show"):
            clauses.append("show_name = ?")
            args.append(params["show"])
        season = parse_season(params.get("season"))
        if season == UNKNOWN_SEASON:
            clauses.append("season IS NULL")
        elif season is not None:
            clauses.append("season = ?")
            args.append(season)
        if params.get("provider_match"):
            # Items with a known, current provider download recommendation.
            clauses.append(
                "EXISTS (SELECT 1 FROM provider_searches p WHERE p.library_key = "
                "media_items.library_key AND p.item_key = media_items.item_key AND "
                "p.language = ? AND p.status = 'ok' AND p.recommended_file_id IS NOT NULL "
                "AND p.expires_at > ?)"
            )
            args += [DEFAULT_TARGET_LANG, time.time()]
        return " AND ".join(clauses), args

    def seasons(self, library_key: str, show: str | None) -> list[dict[str, Any]]:
        """Seasons present in the inventory (optionally for one show), unknown last."""
        clauses = ["library_key = ?"]
        args: list[Any] = [library_key]
        if show:
            clauses.append("show_name = ?")
            args.append(show)
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT season, COUNT(*) AS episodes, SUM(coverage_status = ?) AS pt_br "
                f"FROM media_items WHERE {' AND '.join(clauses)} GROUP BY season "
                "ORDER BY season IS NULL, season",
                [Effective.PT_BR, *args],
            ).fetchall()
        return [
            {
                "season": row["season"],
                "key": UNKNOWN_SEASON if row["season"] is None else str(row["season"]),
                "label": season_label(row["season"]),
                "episodes": row["episodes"],
                "pt_br": row["pt_br"] or 0,
            }
            for row in rows
        ]

    def scope_mismatches(
        self,
        library_key: str,
        item_ids: list[int],
        show: str | None,
        season: Any,
        item_keys: dict[str, str] | None = None,
    ) -> list[int]:
        """Ids among ``item_ids`` that are missing or outside the given show/season.

        With ``item_keys`` ({id: item_key} as seen by the browser), an id that now
        belongs to a different item (ids can be reused after a rescan) also counts.
        """
        wanted = parse_season(season)
        rows = {row["id"]: row for row in self.get_rows(library_key, item_ids)}
        outside: list[int] = []
        for item_id in item_ids:
            row = rows.get(item_id)
            if row is None:
                outside.append(item_id)
                continue
            if item_keys is not None and item_keys.get(str(item_id)) != row["item_key"]:
                outside.append(item_id)
                continue
            if (
                show
                and row["show_name"] != show
                or wanted == UNKNOWN_SEASON
                and row["season"] is not None
                or isinstance(wanted, int)
                and row["season"] != wanted
            ):
                outside.append(item_id)
        return outside

    def list_items(self, params: dict[str, Any]) -> dict[str, Any]:
        where, args = self._filters(params)
        order = SORTS.get(params.get("sort") or "title", SORTS["title"])
        direction = "DESC" if params.get("order") == "desc" else "ASC"
        order_sql = ", ".join(f"{part.strip()} {direction}" for part in order.split(","))
        page = max(1, int(params.get("page") or 1))
        size = min(200, max(10, int(params.get("page_size") or 50)))
        with self.db.connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS n FROM media_items WHERE {where}",
                args,
            ).fetchone()["n"]
            rows = conn.execute(
                f"SELECT * FROM media_items WHERE {where} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                [*args, size, (page - 1) * size],
            ).fetchall()
        return {
            "items": [item_summary(row) for row in rows],
            "total": total,
            "page": page,
            "page_size": size,
            "pages": max(1, (total + size - 1) // size),
        }

    def all_ids(self, params: dict[str, Any]) -> list[int]:
        where, args = self._filters(params)
        with self.db.connect() as conn:
            rows = conn.execute(
                f"SELECT id FROM media_items WHERE {where} ORDER BY id",
                args,
            ).fetchall()
        return [row["id"] for row in rows]

    def get_item(self, item_id: int) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM media_items WHERE id = ?", (item_id,)).fetchone()
        return item_detail(row) if row else None

    def get_rows(self, library_key: str, item_ids: list[int] | None) -> list[Any]:
        with self.db.connect() as conn:
            if item_ids is None:
                return conn.execute(
                    "SELECT * FROM media_items WHERE library_key = ? "
                    "ORDER BY rel_dir, display_name",
                    (library_key,),
                ).fetchall()
            rows = []
            for chunk_start in range(0, len(item_ids), 500):
                chunk = item_ids[chunk_start : chunk_start + 500]
                rows += conn.execute(
                    f"SELECT * FROM media_items WHERE library_key = ? AND id IN "
                    f"({','.join('?' * len(chunk))}) ORDER BY rel_dir, display_name",
                    [library_key, *chunk],
                ).fetchall()
            return rows

    def shows(self, library_key: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT show_name, COUNT(*) AS episodes, "
                "SUM(coverage_status = ?) AS pt_br, "
                "SUM(translate_status = 'TRANSLATE') AS translatable, "
                "SUM(eligible_tracks > 0) AS extractable "
                "FROM media_items WHERE library_key = ? GROUP BY show_name "
                "ORDER BY show_name COLLATE NOCASE",
                (Effective.PT_BR, library_key),
            ).fetchall()
        return [dict(row) for row in rows]

    def summary(self, library_key: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT category, COUNT(*) AS n FROM media_items WHERE library_key = ? "
                "GROUP BY category",
                (library_key,),
            ).fetchall()
            extra = conn.execute(
                "SELECT COUNT(*) AS total, "
                "COALESCE(SUM(eligible_tracks > 0), 0) AS extractable, "
                "COALESCE(SUM(translate_status = 'TRANSLATE'), 0) AS translatable, "
                "COALESCE(SUM(translate_status = 'AMBIGUOUS' OR category = 'AMBIGUOUS'), 0) "
                "AS ambiguous, "
                "COALESCE(SUM(probe_status = 'error'), 0) AS probe_errors, "
                "COALESCE(SUM(probe_status = 'not_probed'), 0) AS not_probed, "
                # The external/embedded split of "PT-BR available" (partial items,
                # PT-BR in only some videos, are not available and not split).
                "COALESCE(SUM(ptbr_external = 1 AND coverage_status = ?), 0) AS ptbr_external, "
                "COALESCE(SUM(ptbr_embedded = 1 AND coverage_status = ?), 0) AS ptbr_embedded, "
                "COALESCE(SUM(ptbr_external = 1 AND ptbr_embedded = 1 AND coverage_status = ?), 0) "
                "AS ptbr_both, "
                "COALESCE(SUM(generic_pt = 1), 0) AS generic_pt, "
                "COALESCE(SUM(coverage_action = ?), 0) AS extract_ptbr "
                "FROM media_items WHERE library_key = ?",
                (
                    Effective.PT_BR,
                    Effective.PT_BR,
                    Effective.PT_BR,
                    Action.EXTRACT_PT_BR,
                    library_key,
                ),
            ).fetchone()
            effective_rows = conn.execute(
                "SELECT coverage_status, COUNT(*) AS n FROM media_items WHERE library_key = ? "
                "GROUP BY coverage_status",
                (library_key,),
            ).fetchall()
        counts = dict.fromkeys(CATEGORIES, 0)
        for row in rows:
            counts[row["category"]] = row["n"]
        effective = dict.fromkeys(EFFECTIVE_ORDER, 0)
        for row in effective_rows:
            if row["coverage_status"] in effective:
                effective[row["coverage_status"]] = row["n"]
        total = extra["total"]
        discovery = sum(effective[s] for s in DISCOVERY_STATUSES)
        return {
            "total": total,
            "categories": counts,
            "effective": effective,
            # Each item counts once, whether its PT-BR is external, embedded or both.
            "ptbr_effective": effective[Effective.PT_BR],
            "ptbr_external": extra["ptbr_external"],
            "ptbr_embedded": extra["ptbr_embedded"],
            "ptbr_both": extra["ptbr_both"],
            "generic_pt": extra["generic_pt"],
            "needs_review": sum(effective[s] for s in REVIEW_STATUSES),
            "discovery_incomplete": discovery,
            "extract_ptbr": extra["extract_ptbr"],
            "missing_pt_br": total - effective[Effective.PT_BR] - discovery,
            "english_only": counts[CoverageStatus.HAS_EN_ONLY],
            "extractable": extra["extractable"],
            "translatable": extra["translatable"],
            "ambiguous": extra["ambiguous"],
            "probe_errors": extra["probe_errors"],
            "not_probed": extra["not_probed"],
        }

    # ----------------------------------------------------------------- export
    def export(self, params: dict[str, Any], fmt: str) -> tuple[str, str]:
        where, args = self._filters(params)
        with self.db.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM media_items WHERE {where} ORDER BY rel_dir, display_name",
                args,
            ).fetchall()
        root = self.config.root(params["library"])
        libraries = {lib["key"]: lib for lib in self.libraries()}
        lib = libraries[root.key]
        if fmt == "json":
            payload = {
                "library": root.key,
                "library_path": str(root.path),
                "exported_at": time.time(),
                "last_successful_scan": lib["last_successful_scan"],
                "freshness": lib["freshness"],
                "summary": self.summary(root.key),
                "items": [item_detail(row) for row in rows],
            }
            return json.dumps(payload, ensure_ascii=False, indent=2), "application/json"
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(
            [
                "path",
                "kind",
                "title",
                "show",
                "season",
                "episode",
                "category",
                "effective_ptbr_coverage",
                "recommended_action",
                "coverage_reason",
                "ptbr_external",
                "ptbr_embedded",
                "generic_portuguese",
                "external_subtitles",
                "embedded_tracks",
                "eligible_embedded_tracks",
                "translate_status",
                "translate_reason",
                "extract_status",
                "extract_reason",
                "probe_status",
                "probe_error",
                "ambiguous_reasons",
            ]
        )
        for row in rows:
            detail = item_detail(row)
            writer.writerow(
                [
                    _csv_safe(detail["rel_path"]),
                    detail["kind"],
                    _csv_safe(detail["title"]),
                    _csv_safe(detail["show_name"] or ""),
                    detail["season"] if detail["season"] is not None else "",
                    detail["episode"] if detail["episode"] is not None else "",
                    detail["category"],
                    detail["coverage_status"] or "",
                    detail["coverage_action"] or "",
                    _csv_safe(detail["coverage_reason"] or ""),
                    int(detail["ptbr_external"]),
                    int(detail["ptbr_embedded"]),
                    int(detail["generic_pt"]),
                    _csv_safe("; ".join(s["filename"] for s in detail["external"])),
                    len(detail["embedded"] or []),
                    detail["eligible_tracks"],
                    detail["translate_status"],
                    _csv_safe(detail["translate_reason"] or ""),
                    detail["extract_status"],
                    _csv_safe(detail["extract_reason"] or ""),
                    detail["probe_status"],
                    _csv_safe(detail["probe_error"] or ""),
                    _csv_safe("; ".join(detail["ambiguous"])),
                ]
            )
        return buffer.getvalue(), "text/csv"


def _csv_safe(value: str) -> str:
    """Neutralize spreadsheet formula injection from filenames."""
    if value and value[0] in "=+-@\t\r":
        return "'" + value
    return value


def _ineligible_reason(track: EmbeddedSubtitleInventory) -> str | None:
    """Why a track is not an English extraction candidate (CLI rules + conflicts)."""
    if track.is_image:
        return "image-based codec (needs OCR)"
    if not track.is_supported_text:
        return "unknown codec"
    if not usable_streams([track]):
        return "conflicting language metadata"
    if track.is_unknown_language:
        return "unknown language"
    if not track.is_english:
        return "not English"
    if track.is_forced:
        return "forced track"
    if track.is_sdh:
        return "hearing-impaired track"
    return None


def _coverage_columns(coverage: dict[str, Any]) -> tuple[Any, ...]:
    return (
        coverage["status"],
        coverage["action"],
        int(coverage["pt_br_external"]),
        int(coverage["pt_br_embedded"]),
        int(coverage["generic_pt"]),
        json.dumps(coverage, ensure_ascii=False),
    )


def _insert_item(
    conn: Any,
    library_key: str,
    item: dict[str, Any],
    scan_id: int,
    now: float,
    *,
    item_id: int | None = None,
) -> None:
    conn.execute(
        "INSERT INTO media_items(id, library_key, item_key, kind, rel_dir, display_name, title, "
        "show_name, season, episode, episode_code, video_files_json, category, ambiguous_json, "
        "external_json, embedded_json, probe_status, probe_error, probed_at, eligible_tracks, "
        "translate_status, translate_reason, extract_status, extract_reason, scan_id, "
        "updated_at, coverage_status, coverage_action, ptbr_external, ptbr_embedded, generic_pt, "
        "coverage_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            item_id,
            library_key,
            item["item_key"],
            item["kind"],
            item["rel_dir"],
            item["display_name"],
            item["title"],
            item["show_name"],
            item["season"],
            item["episode"],
            item["episode_code"],
            json.dumps(item["video_files"]),
            item["category"],
            json.dumps(item["ambiguous"]),
            json.dumps(item["external"]),
            None if item["embedded"] is None else json.dumps(item["embedded"]),
            item["probe_status"],
            item["probe_error"],
            now if item["probe_status"] != "not_probed" else None,
            item["eligible_tracks"],
            item["translate_status"],
            item["translate_reason"],
            item["extract_status"],
            item["extract_reason"],
            scan_id,
            now,
            *_coverage_columns(item["coverage"]),
        ),
    )


def _scan_dict(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    data["errors"] = json.loads(data.pop("errors_json") or "[]")
    return data


def _embedded_languages(embedded: list[dict[str, Any]] | None) -> list[str]:
    """Distinct track languages: normalized where recognized, otherwise the raw tag."""
    if not embedded:
        return []
    seen: dict[str, None] = {}
    for track in embedded:
        normalized = normalize_track(track)
        label = normalized["language"] or (
            "conflict" if normalized["conflict"] else (track.get("raw_language_tag") or "und")
        )
        seen.setdefault(label, None)
    priority = {"pt-BR": 0, "pt": 1, "pt-PT": 2, "en": 3, "conflict": 4}
    return sorted(seen, key=lambda value: (priority.get(value, 9), value))


def item_summary(row: Any) -> dict[str, Any]:
    external = json.loads(row["external_json"])
    embedded = json.loads(row["embedded_json"]) if row["embedded_json"] is not None else None
    coverage = json.loads(row["coverage_json"]) if row["coverage_json"] else {}
    return {
        "id": row["id"],
        "library": row["library_key"],
        "item_key": row["item_key"],
        "kind": row["kind"],
        "display_name": row["display_name"],
        "title": row["title"],
        "rel_dir": row["rel_dir"],
        "rel_path": f"{row['rel_dir']}/{row['display_name']}"
        if row["rel_dir"]
        else row["display_name"],
        "show_name": row["show_name"],
        "season": row["season"],
        "episode": row["episode"],
        "episode_code": row["episode_code"],
        "category": row["category"],
        "external_count": len(external),
        "external_tags": sorted(
            {
                (s["language_tag"] or "unlabeled")
                + ("." + ".".join(s["attributes"]) if s["attributes"] else "")
                for s in external
            }
        ),
        "embedded_count": None if embedded is None else len(embedded),
        "eligible_tracks": row["eligible_tracks"],
        "probe_status": row["probe_status"],
        "translate_status": row["translate_status"],
        "translate_reason": row["translate_reason"],
        "extract_status": row["extract_status"],
        "extract_reason": row["extract_reason"],
        "ambiguous": bool(json.loads(row["ambiguous_json"])),
        "updated_at": row["updated_at"],
        "coverage_status": row["coverage_status"],
        "coverage_action": row["coverage_action"],
        "coverage_reason": coverage.get("reason"),
        "ptbr_external": bool(row["ptbr_external"]),
        "ptbr_embedded": bool(row["ptbr_embedded"]),
        "generic_pt": bool(row["generic_pt"]),
        "embedded_languages": _embedded_languages(embedded),
    }


def _annotate_tracks(embedded: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """Add current normalized metadata and PT-BR extraction eligibility for display."""
    if embedded is None:
        return None
    result = []
    defaults: dict[str, int] = {}
    for video in dict.fromkeys(t["video_file"] for t in embedded):
        default = default_ptbr_track(embedded, video)
        if default is not None:
            defaults[video] = default[0]["subtitle_stream_index"]
    for track in embedded:
        data = dict(track)
        data["normalized"] = normalize_track(track)
        candidates = {
            t["subtitle_stream_index"] for t, _n in ptbr_candidates(embedded, track["video_file"])
        }
        data["ptbr_eligible"] = track["subtitle_stream_index"] in candidates
        data["ptbr_selected"] = defaults.get(track["video_file"]) == track["subtitle_stream_index"]
        result.append(data)
    return result


def item_detail(row: Any) -> dict[str, Any]:
    data = item_summary(row)
    embedded = json.loads(row["embedded_json"]) if row["embedded_json"] is not None else None
    data.update(
        {
            "item_key": row["item_key"],
            "video_files": json.loads(row["video_files_json"]),
            "external": json.loads(row["external_json"]),
            "embedded": _annotate_tracks(embedded),
            "ambiguous": json.loads(row["ambiguous_json"]),
            "probe_error": row["probe_error"],
            "probed_at": row["probed_at"],
            "scan_id": row["scan_id"],
            "coverage": json.loads(row["coverage_json"]) if row["coverage_json"] else None,
        }
    )
    return data
