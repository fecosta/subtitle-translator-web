"""OpenSubtitles orchestration: identification, stored searches, plans, validation.

Searching never downloads and never consumes download allowance. Downloads
only happen in a confirmed ``provider_download`` job, one sequential
authorization at a time (see ``jobs/provider_jobs.py``).
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import pysubs2
from subtranslate.exceptions import SubtitleError
from subtranslate.srt import load_subtitles

from ..config import AppConfig
from ..db import Database
from ..engine.coverage import Effective
from ..engine.language import MISMATCH, declared_family, detect_language, language_name
from ..engine.timing import decode_for_parsing
from ..paths import PathRejected, safe_join
from ..sanitize import safe_message
from ..storage import StorageMonitor, run_bounded
from .matching import TIER_LABELS, MediaIdentity, build_params, identify, output_suffix, rank
from .moviehash import MoviehashUnavailable, moviehash
from .opensubtitles import (
    LANGUAGES,
    PROVIDER,
    OpenSubtitlesClient,
    ProviderError,
    ProviderStatus,
    supported_languages,
)

DEFAULT_LANGUAGE_KEY = "provider.opensubtitles.default_language"
SEARCH_OUTCOMES = ("match", "ambiguous", "none", "error")


class DownloadInvalid(Exception):
    """The downloaded content is not an acceptable subtitle."""


def language_label(language: str) -> str:
    return {"pt-BR": "PT-BR", "en": "English"}.get(language, language)


def validate_download(
    data: bytes, *, max_bytes: int, tmp_dir: Path, expected_language: str | None = None
) -> tuple[bytes, int]:
    """Untrusted provider content → UTF-8 SRT bytes and entry count, or ``DownloadInvalid``.

    With ``expected_language`` the text must not be confidently in another
    language (``engine.language``). An inconclusive result (short, mixed or
    unrecognized text) keeps the existing semantics: a structurally valid file
    the user confirmed is accepted.
    """
    if not data:
        raise DownloadInvalid("The download was empty")
    if len(data) > max_bytes:
        raise DownloadInvalid(f"The download exceeds the {max_bytes // 1024} KiB limit")
    head = data[:2048].lstrip().lower()
    if data[:2] == b"PK" or data[:2] == b"\x1f\x8b" or data[:4] in (b"Rar!", b"7z\xbc\xaf"):
        raise DownloadInvalid("The download is an archive; only plain SRT files are accepted")
    if b"\x00" in data:
        raise DownloadInvalid("The download contains binary data")
    if head.startswith((b"<!doctype", b"<html", b"<?xml", b"<head", b"<body")) or b"<html" in head:
        raise DownloadInvalid("The download is a web page, not a subtitle")
    if head.startswith((b"{", b"[")):
        try:
            json.loads(data.decode("utf-8", "strict"))
        except (UnicodeDecodeError, ValueError):
            pass
        else:
            raise DownloadInvalid("The download is an error response, not a subtitle")
    try:
        text, _encoding = decode_for_parsing(data)
    except UnicodeDecodeError as exc:
        raise DownloadInvalid("The subtitle encoding is not supported") from exc
    if "-->" not in text:
        raise DownloadInvalid("The download does not contain SRT timings")
    try:
        subs = pysubs2.SSAFile.from_string(text)
    except Exception as exc:  # noqa: BLE001 - untrusted content
        raise DownloadInvalid(f"The subtitle could not be parsed: {str(exc)[:160]}") from None
    if subs.format != "srt":
        raise DownloadInvalid(f"Unsupported subtitle format ({subs.format or 'unknown'})")
    events = list(subs.events)
    if not events:
        raise DownloadInvalid("The subtitle contains no entries")
    bad = [e for e in events if e.start < 0 or e.end < e.start]
    if bad:
        raise DownloadInvalid(f"{len(bad)} entr(ies) have invalid timestamps")
    if not any(e.text.strip() for e in events):
        raise DownloadInvalid("The subtitle contains no text")
    normalized = text.encode("utf-8")
    # Final check with the CLI's own loader (what translation would read later).
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="provider-", suffix=".srt", dir=tmp_dir)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(normalized)
        entries = load_subtitles(Path(name))
    except SubtitleError as exc:
        raise DownloadInvalid(f"The subtitle could not be loaded: {exc}") from None
    finally:
        Path(name).unlink(missing_ok=True)
    if expected_language:
        verdict = detect_language(normalized, expected_language)
        if verdict.status == MISMATCH:
            raise DownloadInvalid(
                f"The text is {language_name(verdict.detected)}, not "
                f"{language_name(declared_family(expected_language))}; it was not saved"
            )
    return normalized, len(entries)


def video_fingerprint(path: Path) -> str:
    st = os.stat(path, follow_symlinks=False)
    return f"{st.st_size}:{st.st_mtime_ns}"


class ProviderService:
    def __init__(
        self,
        *,
        db: Database,
        config: AppConfig,
        storage: StorageMonitor,
        inventory: Any,
        planner: Any,
        client: OpenSubtitlesClient,
        status: ProviderStatus,
    ) -> None:
        self.db = db
        self.config = config
        self.pconfig = config.opensubtitles
        self.storage = storage
        self.inventory = inventory
        self.planner = planner
        self.client = client
        self.status = status

    # ------------------------------------------------------------ settings
    @property
    def configured(self) -> bool:
        return self.pconfig.configured

    def default_language(self) -> str:
        value = self.db.get_setting(DEFAULT_LANGUAGE_KEY, "pt-BR")
        return value if value in LANGUAGES else "pt-BR"

    def set_default_language(self, language: str) -> None:
        if language not in LANGUAGES:
            raise ValueError("Unsupported language")
        self.db.set_settings({DEFAULT_LANGUAGE_KEY: language})

    def view(self) -> dict[str, Any]:
        """Provider status for settings/dashboard. Never includes credentials."""
        state = self.status.get()
        return {
            "provider": PROVIDER,
            "name": "OpenSubtitles.com",
            "enabled": self.pconfig.enabled,
            "api_key_configured": bool(self.pconfig.api_key),
            "account_configured": self.pconfig.account_configured,
            "configured": self.configured,
            "auth": state.get("auth")
            or ("not_used" if not self.pconfig.account_configured else "not_checked"),
            "level": state.get("level"),
            "vip": state.get("vip"),
            "allowance": {
                "allowed": state.get("allowed_downloads"),
                "remaining": state.get("remaining_downloads"),
                "reset_time_utc": state.get("reset_time_utc"),
                "updated_at": state.get("allowance_updated_at"),
                "known": state.get("remaining_downloads") is not None,
            },
            "last_success_at": state.get("last_success_at"),
            "last_error": state.get("last_error"),
            "last_error_kind": state.get("last_error_kind"),
            "last_error_at": state.get("last_error_at"),
            "default_language": self.default_language(),
            "languages": supported_languages(),
            "limits": {
                "max_batch_items": self.pconfig.max_batch_items,
                "max_batch_downloads": self.pconfig.max_batch_downloads,
                "max_download_kb": self.pconfig.max_download_bytes // 1024,
                "search_ttl_hours": round(self.pconfig.search_ttl_seconds / 3600, 1),
            },
            "recent_downloads": self.recent_downloads(),
        }

    def test_connection(self) -> dict[str, Any]:
        """Explicit check: authenticates (when an account is configured), no download."""
        if not self.configured:
            raise ProviderError("not_configured", "OpenSubtitles is not configured", sent=False)
        self.client.reset_credentials_state()
        try:
            if self.pconfig.account_configured:
                self.client.user_info()
                message = "Connected and authenticated; allowance refreshed"
            else:
                self.client.languages()
                message = (
                    "API reachable. No account is configured, so the download allowance "
                    "is not reported"
                )
        except ProviderError as exc:
            self.status.error(exc)
            raise
        return {"ok": True, "message": message, **self.view()}

    def refresh_allowance(self) -> dict[str, Any]:
        """Best effort, read-only: never consumes allowance."""
        if self.configured and self.pconfig.account_configured:
            with contextlib.suppress(ProviderError):
                self.client.user_info()
        return self.view()["allowance"]

    def recent_downloads(self, limit: int = 8) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT d.id, d.job_id, d.file_id, d.language, d.variant, d.release_name, "
                "d.status, d.message, d.updated_at, d.item_key, d.library_key FROM "
                "provider_downloads d ORDER BY d.id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                **{k: row[k] for k in row.keys() if k not in ("item_key", "library_key")},  # noqa: SIM118
                "label": (row["item_key"] or "").rpartition("/")[2],
            }
            for row in rows
        ]

    def job_downloads(self, job_id: int) -> dict[str, Any]:
        """Per-item download records and the allowance used by one job."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT job_item_id, status, message, remaining, authorized_at FROM "
                "provider_downloads WHERE job_id = ? ORDER BY id",
                (job_id,),
            ).fetchall()
        items: dict[int, dict[str, Any]] = {}
        authorized = uncertain = 0
        remaining = None
        for row in rows:
            items[row["job_item_id"]] = {"status": row["status"], "message": row["message"]}
            if row["authorized_at"] is not None:
                authorized += 1
            if row["status"] in ("uncertain", "authorizing"):
                uncertain += 1
            if row["remaining"] is not None:
                remaining = row["remaining"]
        return {
            "items": items,
            "summary": {"authorized": authorized, "uncertain": uncertain, "remaining": remaining},
        }

    # ------------------------------------------------------- identification
    def video_path(self, item: dict[str, Any]) -> Path:
        root = self.config.root(item["library"])
        videos = item.get("video_files") or []
        if not videos:
            raise PathRejected("The media item has no video file")
        rel = f"{item['rel_dir']}/{videos[0]}" if item["rel_dir"] else videos[0]
        return safe_join(root.path, rel)

    def identity(self, item: dict[str, Any], *, use_moviehash: bool = True) -> MediaIdentity:
        ident = identify(item)
        if not use_moviehash:
            ident.moviehash_note = "Not used for this search"
            return ident
        if not self.storage.check().ok:
            ident.moviehash_note = "Media storage unavailable; moviehash not computed"
            return ident
        try:
            path = self.video_path(item)
            ident.moviehash = run_bounded(
                "moviehash", lambda: moviehash(path), self.config.storage_probe_timeout
            )
        except MoviehashUnavailable as exc:
            ident.moviehash_note = f"Moviehash unavailable: {exc}"
        except (OSError, PathRejected) as exc:
            ident.moviehash_note = f"Moviehash unavailable: {safe_message(str(exc), 120)}"
        except Exception as exc:  # noqa: BLE001 - e.g. storage timeout
            ident.moviehash_note = f"Moviehash unavailable: {safe_message(str(exc), 120)}"
        return ident

    # ------------------------------------------------------------- searches
    def search(
        self,
        item: dict[str, Any],
        language: str,
        *,
        refine: dict[str, Any] | None = None,
        should_stop: Any = None,
        job_id: int | None = None,
    ) -> dict[str, Any]:
        """Search the provider for one item and store the ranked result."""
        if language not in LANGUAGES:
            raise ProviderError("rejected", "Unsupported language", sent=False)
        refine = refine or {}
        ident = self.identity(item, use_moviehash=refine.get("use_moviehash", True) is not False)
        refined = False
        if isinstance(refine.get("title"), str) and refine["title"].strip():
            ident.title = " ".join(refine["title"].split())[:200]
            ident.imdb_id = ident.tmdb_id = None
            refined = True
        if "year" in refine and refine["year"] not in (None, ""):
            ident.year = int(refine["year"])
            refined = True
        if ident.kind == "episode":
            if refine.get("season") not in (None, ""):
                ident.season = int(refine["season"])
                refined = True
            if refine.get("episode") not in (None, ""):
                ident.episode = int(refine["episode"])
                refined = True
        params = build_params(ident, language, use_moviehash=bool(ident.moviehash))
        try:
            data = self.client.search(params, should_stop=should_stop)
        except ProviderError as exc:
            self._store(item, language, params, ident, None, exc, job_id=job_id)
            raise
        ranked = rank(data.get("data") or [], ident, language)
        ranked["refined"] = refined
        return self._store(item, language, params, ident, ranked, None, job_id=job_id)

    def _store(
        self,
        item: dict[str, Any],
        language: str,
        params: dict[str, Any],
        ident: MediaIdentity,
        ranked: dict[str, Any] | None,
        error: ProviderError | None,
        *,
        job_id: int | None,
    ) -> dict[str, Any]:
        now = time.time()
        fingerprint = None
        with contextlib.suppress(OSError, PathRejected):
            fingerprint = video_fingerprint(self.video_path(item))
        query = {"params": params, "identity": ident.to_dict()}
        status = "error" if error is not None else "ok"
        outcome = "error" if error is not None else ranked["outcome"]  # type: ignore[index]
        results = (
            {
                "candidates": ranked["candidates"],
                "note": ranked["note"],
                "counts": ranked["counts"],
                "refined": ranked.get("refined", False),
            }
            if ranked is not None
            else {"error_kind": error.kind if error else None}
        )
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO provider_searches(provider, library_key, item_key, language, status, "
                "outcome, error, query_json, results_json, recommended_file_id, "
                "video_fingerprint, job_id, searched_at, expires_at) VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(provider, library_key, item_key, "
                "language) DO UPDATE SET status = excluded.status, outcome = excluded.outcome, "
                "error = excluded.error, query_json = excluded.query_json, results_json = "
                "excluded.results_json, recommended_file_id = excluded.recommended_file_id, "
                "video_fingerprint = excluded.video_fingerprint, job_id = excluded.job_id, "
                "searched_at = excluded.searched_at, expires_at = excluded.expires_at",
                (
                    PROVIDER,
                    item["library"],
                    item["item_key"],
                    language,
                    status,
                    outcome,
                    safe_message(str(error), 500) if error else None,
                    json.dumps(query),
                    json.dumps(results),
                    ranked["recommended_file_id"] if ranked else None,
                    fingerprint,
                    job_id,
                    now,
                    now + self.pconfig.search_ttl_seconds,
                ),
            )
        return self.latest(item["library"], item["item_key"], language)  # type: ignore[return-value]

    def latest(self, library: str, item_key: str, language: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM provider_searches WHERE provider = ? AND library_key = ? AND "
                "item_key = ? AND language = ?",
                (PROVIDER, library, item_key, language),
            ).fetchone()
        return self._search_view(row) if row else None

    def unknown_authorizations(self, library: str, item_keys: set[str]) -> dict[str, int]:
        """Items whose recent download authorization has an unknown result (key → job)."""
        if not item_keys:
            return {}
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT item_key, job_id FROM provider_downloads WHERE library_key = ? AND "
                "status IN ('authorizing', 'uncertain') AND created_at > ?",
                (library, time.time() - 24 * 3600),
            ).fetchall()
        return {row["item_key"]: row["job_id"] for row in rows if row["item_key"] in item_keys}

    def searches_for(self, library: str, item_keys: list[str], language: str) -> dict[str, Any]:
        found: dict[str, Any] = {}
        with self.db.connect() as conn:
            for start in range(0, len(item_keys), 500):
                chunk = item_keys[start : start + 500]
                rows = conn.execute(
                    "SELECT * FROM provider_searches WHERE provider = ? AND library_key = ? AND "
                    f"language = ? AND item_key IN ({','.join('?' * len(chunk))})",
                    [PROVIDER, library, language, *chunk],
                ).fetchall()
                for row in rows:
                    found[row["item_key"]] = self._search_view(row, compact=True)
        return found

    def _search_view(self, row: Any, *, compact: bool = False) -> dict[str, Any]:
        results = json.loads(row["results_json"] or "{}")
        query = json.loads(row["query_json"] or "{}")
        expired = row["expires_at"] < time.time()
        view = {
            "id": row["id"],
            "library": row["library_key"],
            "item_key": row["item_key"],
            "language": row["language"],
            "status": row["status"],
            "outcome": row["outcome"],
            "error": row["error"],
            # Failure class of an errored search (auth_failed, rate_limited, ...), for display.
            "error_kind": results.get("error_kind"),
            "recommended_file_id": row["recommended_file_id"],
            "searched_at": row["searched_at"],
            "expires_at": row["expires_at"],
            "expired": expired,
            "job_id": row["job_id"],
            "note": results.get("note"),
            "counts": results.get("counts"),
            # Size and mtime of the video when it was searched (local metadata only).
            "video_fingerprint": row["video_fingerprint"],
        }
        if not compact:
            view["candidates"] = results.get("candidates", [])
            view["refined"] = results.get("refined", False)
            view["identity"] = query.get("identity")
            view["sent"] = query.get("params")
            view["tiers"] = TIER_LABELS
        return view

    def candidate(self, search: dict[str, Any], file_id: int) -> dict[str, Any] | None:
        for cand in search.get("candidates") or []:
            if cand.get("file_id") == file_id:
                return cand
        return None

    def search_counts(self, library: str | None = None) -> dict[str, int]:
        clauses = ["provider = ?", "language = ?"]
        args: list[Any] = [PROVIDER, "pt-BR"]
        if library:
            clauses.append("library_key = ?")
            args.append(library)
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT outcome, (expires_at < ?) AS expired, COUNT(*) AS n FROM provider_searches "
                f"WHERE {' AND '.join(clauses)} GROUP BY outcome, expired",
                [time.time(), *args],
            ).fetchall()
        counts = {"match": 0, "ambiguous": 0, "none": 0, "error": 0, "expired": 0}
        for row in rows:
            if row["expired"]:
                counts["expired"] += row["n"]
            elif row["outcome"] in counts:
                counts[row["outcome"]] += row["n"]
        return counts

    # ------------------------------------------------------------- coverage
    @staticmethod
    def covered(item: dict[str, Any], language: str) -> str | None:
        """Why ``item`` already has suitable subtitles in ``language`` (or None)."""
        if language == "pt-BR":
            if item.get("coverage_status") == Effective.PT_BR:
                return "Standard PT-BR subtitles already exist (effective coverage)"
            return None
        if any(s.get("is_english") and not s.get("attributes") for s in item.get("external") or []):
            return "An English subtitle file already exists"
        return None

    # ---------------------------------------------------------------- plans
    def search_plan(
        self,
        items: list[dict[str, Any]],
        language: str,
        *,
        scope: dict[str, Any],
        include_covered: bool,
    ) -> dict[str, Any]:
        from ..planning import PlanError

        if language not in LANGUAGES:
            raise PlanError("Unsupported language")
        blockers: list[str] = []
        if not self.configured:
            blockers.append("OpenSubtitles is not configured on the server.")
        if len(items) > self.pconfig.max_batch_items:
            blockers.append(
                f"At most {self.pconfig.max_batch_items} items can be searched in one job; "
                "narrow the selection."
            )
        entries = []
        counts = {"search": 0, "covered": 0, "unidentified": 0}
        for seq, item in enumerate(items):
            reason = None if include_covered else self.covered(item, language)
            status = "SEARCH"
            if reason is not None:
                status = "SKIP"
                counts["covered"] += 1
            elif item["kind"] == "episode" and (item["season"] is None or item["episode"] is None):
                status, reason = "SKIP", "Season/episode could not be identified from the name"
                counts["unidentified"] += 1
            else:
                counts["search"] += 1
            entries.append(
                {
                    "seq": seq,
                    "label": item["rel_path"],
                    "status": status,
                    "reason": reason or "Will be searched",
                    "library": item["library"],
                    "item_id": item["id"],
                    "item_key": item["item_key"],
                    "source_kind": "provider",
                    "coverage_status": item.get("coverage_status"),
                }
            )
        if counts["search"] == 0:
            blockers.append("Nothing to search in this scope.")
        body = {
            "kind": "provider_search",
            "provider": PROVIDER,
            "language": language,
            "language_label": language_label(language),
            "library": items[0]["library"] if items else scope.get("library"),
            "scope": scope,
            "entries": entries,
            "totals": {"items": len(items), **counts},
            "job_params": {"language": language},
            "blockers": blockers,
            "warnings": [],
            "notes": [
                "Searching does not download anything and does not use download allowance.",
                "Sent to OpenSubtitles per item: language, media type, title, year, "
                "season/episode, explicit IMDb/TMDb tags and the moviehash. No paths, "
                "release names or full file names.",
            ],
            "executable": not blockers,
        }
        return self.planner.store_plan("provider_search", body)

    def download_plan(
        self,
        items: list[dict[str, Any]],
        language: str,
        *,
        scope: dict[str, Any],
        choices: dict[int, int],
        mode: str = "alongside",
        alternative: bool = False,
    ) -> dict[str, Any]:
        """Immutable download plan from stored search results.

        ``choices`` maps item id → provider file id (explicit selections);
        items without a choice use the conservative automatic recommendation.
        """
        from ..planning import PlanError

        if language not in LANGUAGES:
            raise PlanError("Unsupported language")
        if mode not in ("alongside", "app"):
            raise PlanError("Invalid destination mode")
        blockers: list[str] = []
        warnings: list[str] = []
        if not self.configured:
            blockers.append("OpenSubtitles is not configured on the server.")
        if mode == "alongside":
            status = self.storage.check(force=True)
            if not status.ok:
                raise PlanError(f"Media storage is unavailable: {status.message}")
        searches = self.searches_for(
            items[0]["library"] if items else "", [i["item_key"] for i in items], language
        )
        entries: list[dict[str, Any]] = []
        totals = {
            "download": 0,
            "covered": 0,
            "ambiguous": 0,
            "none": 0,
            "not_searched": 0,
            "errors": 0,
            "exists": 0,
            "exact": 0,
        }
        planned_destinations: set[str] = set()
        token = uuid.uuid4().hex[:12]
        for seq, item in enumerate(items):
            entry: dict[str, Any] = {
                "seq": seq,
                "label": item["rel_path"],
                "library": item["library"],
                "item_id": item["id"],
                "item_key": item["item_key"],
                "source_kind": "provider",
                "output_mode": mode,
            }
            entries.append(entry)

            def skip(reason: str, key: str, _entry=entry) -> None:
                _entry.update(status="SKIP", reason=reason)
                totals[key] += 1

            covered = self.covered(item, language)
            if covered and not alternative:
                skip(covered, "covered")
                continue
            compact = searches.get(item["item_key"])
            if compact is None:
                skip("Not searched yet", "not_searched")
                continue
            if compact["expired"]:
                skip("Search results expired; search again", "not_searched")
                continue
            if compact["status"] != "ok":
                skip(f"Search failed: {compact['error'] or 'provider error'}", "errors")
                continue
            chosen = choices.get(item["id"])
            file_id = chosen if chosen is not None else compact["recommended_file_id"]
            if file_id is None:
                if compact["outcome"] == "ambiguous":
                    skip("Ambiguous results: choose a subtitle manually", "ambiguous")
                else:
                    skip("No compatible result", "none")
                continue
            search = self.latest(item["library"], item["item_key"], language) or {}
            cand = self.candidate(search, int(file_id))
            if cand is None:
                skip("The selected subtitle is not among the stored search results", "errors")
                continue
            if cand["tier"] == "excluded":
                skip(f"Selected subtitle is not eligible: {cand['excluded_reason']}", "errors")
                continue
            try:
                video = self.video_path(item)
                fingerprint = video_fingerprint(video) if mode == "alongside" else None
            except (OSError, PathRejected) as exc:
                skip(f"Video is not accessible: {safe_message(str(exc), 200)}", "errors")
                continue
            if (
                mode == "alongside"
                and fingerprint != search.get("video_fingerprint")
                and (search.get("video_fingerprint") is not None)
            ):
                skip("The video changed since it was searched; search again", "not_searched")
                continue
            name = Path(video).stem + output_suffix(language, cand)
            if mode == "alongside":
                destination = video.parent / name
                if os.path.lexists(destination):
                    skip(
                        f"{name} already exists and is never overwritten; save this subtitle "
                        "for browser download instead",
                        "exists",
                    )
                    continue
            else:
                destination = self.config.outputs_dir / "opensubtitles" / token / name
            if str(destination) in planned_destinations:
                skip("Another selected subtitle has the same destination", "exists")
                continue
            planned_destinations.add(str(destination))
            totals["download"] += 1
            totals["exact"] += cand["tier"] == "exact_file"
            entry.update(
                status="DOWNLOAD",
                reason=cand["tier_label"],
                video_path=str(video),
                output_path=str(destination),
                output_name=name,
                provider={
                    "file_id": cand["file_id"],
                    "language": language,
                    "variant": "forced"
                    if cand["forced"]
                    else "sdh"
                    if cand["hearing_impaired"]
                    else "standard",
                    "release": cand["release"],
                    "tier": cand["tier"],
                    "tier_label": cand["tier_label"],
                    "hash_match": cand["hash_match"],
                    "explicit_choice": chosen is not None,
                    "alternative": alternative,
                    "warnings": cand["warnings"],
                    "search_id": search.get("id"),
                    "searched_at": search.get("searched_at"),
                    "video_fingerprint": fingerprint,
                },
            )
        count = totals["download"]
        if count == 0:
            blockers.append("No subtitle is ready to download in this selection.")
        if count > self.pconfig.max_batch_downloads:
            blockers.append(
                f"At most {self.pconfig.max_batch_downloads} downloads can be approved at once; "
                "reduce the selection."
            )
        unknown = self.unknown_authorizations(
            items[0]["library"] if items else "",
            {e["item_key"] for e in entries if e.get("status") == "DOWNLOAD"},
        )
        if unknown:
            jobs = ", ".join(str(j) for j in sorted(set(unknown.values())))
            warnings.append(
                f"{len(unknown)} planned item(s) had a download authorization with an unknown "
                f"result in the last 24 hours (job {jobs}). It may already have used allowance; "
                "confirming requests a new authorization."
            )
        allowance = self.refresh_allowance()
        remaining = allowance.get("remaining")
        if remaining is not None and count:
            if remaining <= 0:
                blockers.append(
                    "The provider reports no downloads remaining"
                    + (
                        f" until {allowance['reset_time_utc']}"
                        if allowance.get("reset_time_utc")
                        else ""
                    )
                    + "."
                )
            elif remaining < count:
                blockers.append(
                    f"The provider reports {remaining} download(s) remaining, fewer than the "
                    f"{count} planned. Reduce the selection to {remaining} or fewer."
                )
        elif count:
            warnings.append(
                "The remaining download allowance is unknown"
                + ("" if self.pconfig.account_configured else " (no account is configured)")
                + "; the job stops if the provider reports it exhausted."
            )
        body = {
            "kind": "provider_download",
            "provider": PROVIDER,
            "language": language,
            "language_label": language_label(language),
            "library": items[0]["library"] if items else scope.get("library"),
            "scope": scope,
            "mode": mode,
            "entries": entries,
            "totals": {"items": len(items), **totals},
            "allowance": allowance,
            "job_params": {"language": language, "mode": mode},
            "blockers": blockers,
            "warnings": warnings,
            "notes": [
                f"Each download uses 1 of the OpenSubtitles download allowance ({count} planned). "
                "OpenAI is not used.",
                "Downloads run one at a time, never overwrite an existing subtitle and are never "
                "replaced by a different subtitle if one fails.",
            ],
            "executable": not blockers,
        }
        return self.planner.store_plan("provider_download", body)
