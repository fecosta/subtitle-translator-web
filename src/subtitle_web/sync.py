"""Auto Sync (v1.3): reference sources, analysis jobs, stored results and apply plans.

Analysis never changes a library file. A ``sync_analyze`` job reads the target
subtitle, the chosen reference (a video's audio stream, another external
subtitle or an embedded text track) and runs FFsubsync in a bounded child
process (``engine/autosync.py``). Each analysis is recorded in
``sync_analyses`` with its measured evidence and conservative classification;
a candidate (the original file with every timestamp transformed by the
application's own ``transform_srt``, formatting and encoding preserved) is kept
in application storage for preview, download and review until it expires.

Replacing the library subtitle is a separate, explicitly confirmed
``sync_apply`` plan. Its job reuses the existing timing transaction (verified
backup, hash-checked replacement, recovery by hash) after recomputing the
candidate from the current file and checking that the subtitle, the reference
and the video are exactly the ones analyzed.

The browser only ever names an inventory item, a subtitle file name of that
item, a video file name of that item and stream indexes; never a path, URL or
engine option.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import stat
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import pysubs2

from .config import AppConfig
from .db import Database
from .engine import autosync as engine
from .engine import localized as local_check
from .engine.timing import (
    TimingError,
    decode_for_parsing,
    format_ms,
    transform_srt,
)
from .paths import PathRejected, safe_join
from .sanitize import safe_error, safe_message
from .speech import policy as speech_policy
from .subtitles import _subtitle_language, offset_text, read_library_file, sha256

log = logging.getLogger(__name__)

METHOD_LABELS = {
    "audio": "Video audio",
    "subtitle": "Reference subtitle",
    "embedded": "Embedded subtitle",
}
TARGET_LANGUAGES = {
    "pt-BR": "PT-BR",
    "pt": "Generic Portuguese",
    "en": "English",
    "und": "Unlabeled",
}
TARGET_VARIANTS = {"standard": "Regular", "sdh": "SDH / HI / CC", "forced": "Forced"}
_SDH_ATTRIBUTES = frozenset({"sdh", "hi", "cc"})
# Result lifecycle (``status``); the analysis verdict is ``outcome``.
RUNNING, FINISHED, APPLIED, DISCARDED, EXPIRED = (
    "running",
    "finished",
    "applied",
    "discarded",
    "expired",
)
# v1.4.1: a finished candidate that Advanced Speech Verification found a
# potential textual timing mismatch in. Preview and download only; releases
# before v1.4.1 offer replacement for ``finished`` analyses only, so they
# refuse it too (speech/policy.py).
BLOCKED = speech_policy.BLOCKED


class SyncError(Exception):
    """A request cannot be served (message is safe to show)."""


def _plan_error(message: str) -> Exception:
    from .planning import PlanError

    return PlanError(message)


def _variant(sub: dict[str, Any]) -> str:
    attrs = {a.lower() for a in sub.get("attributes") or []}
    if "forced" in attrs:
        return "forced"
    if attrs & _SDH_ATTRIBUTES:
        return "sdh"
    return "standard"


def _language_key(sub: dict[str, Any]) -> str | None:
    if sub.get("is_brazilian_portuguese"):
        return "pt-BR"
    if sub.get("is_generic_portuguese"):
        return "pt"
    if sub.get("is_english"):
        return "en"
    if sub.get("is_unlabeled"):
        return "und"
    return None


def _parse_entries(data: bytes) -> tuple[str, int]:
    """UTF-8 text of an SRT and its entry count (raises ``TimingError``)."""
    text, _encoding = decode_for_parsing(data)
    try:
        subs = pysubs2.SSAFile.from_string(text, format_="srt")
    except Exception as exc:  # noqa: BLE001 - untrusted content
        raise TimingError(f"The subtitle cannot be parsed: {safe_message(str(exc), 200)}") from None
    return text, len(subs.events)


def _same_content(a: str, b: str) -> bool:
    """Whether two decoded subtitles are the same file (encoding and line endings aside)."""

    def norm(text: str) -> str:
        return text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()

    return norm(a) == norm(b)


class SyncService:
    def __init__(
        self,
        *,
        db: Database,
        config: AppConfig,
        storage: Any,
        inventory: Any,
        planner: Any,
        subtitles: Any,
        ops: Any,
    ) -> None:
        self.db = db
        self.config = config
        self.storage = storage
        self.inventory = inventory
        self.planner = planner
        self.subtitles = subtitles
        self.ops = ops
        self.speech: Any = None  # SpeechService (v1.4.1), set by build_services

    @property
    def settings(self) -> Any:
        return self.config.autosync

    def require_enabled(self) -> None:
        if not self.settings.enabled:
            raise _plan_error("Auto Sync is disabled on this server (ST_SYNC_ENABLED)")

    # ================================================================ sources
    def _video_rel(self, item: dict[str, Any], name: str) -> str:
        if name not in (item.get("video_files") or []):
            raise _plan_error("Video is not part of this media item")
        return f"{item['rel_dir']}/{name}" if item["rel_dir"] else name

    def _probe_video(self, item: dict[str, Any], name: str) -> dict[str, Any]:
        root = self.config.root(item["library"])
        rel = self._video_rel(item, name)
        view: dict[str, Any] = {"name": name, "audio": [], "error": None}
        try:
            fd, st = engine.open_media(root.path, rel)
        except (OSError, PathRejected) as exc:
            view["error"] = f"The video cannot be opened: {safe_error(exc)}"
            return view
        try:
            info = engine.probe_media(fd)
        except engine.MediaError as exc:
            view["error"] = safe_message(str(exc), 400)
            return view
        finally:
            os.close(fd)
        view.update(
            identity=engine.identity(name, rel, st),
            size=st.st_size,
            format=info["format"],
            duration=info["duration"],
            audio=[{**a, "label": engine.audio_label(a)} for a in info["audio"]],
        )
        if not engine.format_allowed(info["format"]):
            view["error"] = f"Unsupported container ({', '.join(info['format']) or 'unknown'})"
        elif info["duration"] and info["duration"] > self.settings.max_media_seconds:
            view["error"] = (
                f"The video is longer than the configured maximum of "
                f"{self.settings.max_media_seconds / 3600:.1f} h"
            )
        return view

    @staticmethod
    def _external_refs(item: dict[str, Any], target: str) -> list[dict[str, Any]]:
        refs = []
        for sub in item.get("external") or []:
            name = sub["filename"]
            if name == target or not name.lower().endswith(".srt"):
                continue
            variant = _variant(sub)
            eligible, reason = True, None
            if variant == "forced":
                eligible, reason = False, "Forced subtitles cover only part of the dialogue"
            refs.append(
                {
                    "filename": name,
                    "language": _subtitle_language(item, name)["label"],
                    "language_tag": sub.get("language_tag"),
                    "variant": variant,
                    "eligible": eligible,
                    "reason": reason,
                }
            )
        return refs

    @staticmethod
    def _embedded_refs(item: dict[str, Any]) -> list[dict[str, Any]]:
        refs = []
        for track in item.get("embedded") or []:
            norm = track.get("normalized") or {}
            eligible, reason = True, None
            if not track.get("is_supported_text"):
                eligible, reason = False, "Image-based or unsupported subtitle codec"
            elif norm.get("variant") == "forced":
                eligible, reason = False, "Forced subtitles cover only part of the dialogue"
            elif norm.get("variant") == "commentary":
                eligible, reason = False, "Commentary subtitles do not follow the dialogue"
            refs.append(
                {
                    "video": track["video_file"],
                    "stream": track["subtitle_stream_index"],
                    "stream_index": track.get("stream_index"),
                    "tag": track.get("raw_language_tag"),
                    "codec": track.get("codec"),
                    "language": norm.get("language") or track.get("language_tag"),
                    "title": track.get("title") or None,
                    "variant": norm.get("variant") or "standard",
                    "eligible": eligible,
                    "reason": reason,
                }
            )
        return refs

    def sources(self, item_id: Any, filename: Any) -> dict[str, Any]:
        """Everything the Auto Sync dialog may offer for one external subtitle."""
        self.require_enabled()
        self.subtitles._require_storage()
        item, path, rel = self.subtitles.locate(item_id, filename)
        data = self.subtitles._read(path)
        target: dict[str, Any] = {"size": len(data), "sha256": sha256(data)}
        try:
            _text, entries = _parse_entries(data)
            target["entries"] = entries
        except TimingError as exc:
            target["entries"] = None
            target["error"] = str(exc)
        videos = [self._probe_video(item, name) for name in item.get("video_files") or []]
        external = self._external_refs(item, path.name)
        embedded = self._embedded_refs(item)
        default: dict[str, Any] | None = None
        notes: list[str] = []
        usable_videos = [v for v in videos if not v["error"] and v["audio"]]
        if len(usable_videos) == 1:
            chosen, why = engine.choose_audio(usable_videos[0]["audio"])
            if chosen is not None:
                default = {
                    "type": "audio",
                    "video": usable_videos[0]["name"],
                    "stream": chosen["index"],
                }
            elif why:
                notes.append(why)
        elif len(usable_videos) > 1:
            notes.append("This item has several video files; choose the one to analyze.")
        if default is None:
            eligible_ext = [r for r in external if r["eligible"] and r["variant"] == "standard"]
            if len(eligible_ext) == 1:
                default = {"type": "external", "filename": eligible_ext[0]["filename"]}
        if item.get("embedded") is None:
            notes.append(
                "Embedded subtitles of this item have not been discovered yet; run Discover "
                "embedded to use them as a reference."
            )
        return {
            "item_id": item["id"],
            "filename": path.name,
            "subtitle_rel": rel,
            "language": _subtitle_language(item, path.name),
            "target": target,
            "videos": videos,
            "references": {"external": external, "embedded": embedded},
            "default": default,
            "notes": notes,
            "limits": {
                "max_offset_seconds": self.settings.max_offset_seconds,
                "max_media_hours": round(self.settings.max_media_seconds / 3600, 2),
                "timeout_seconds": self.settings.timeout_seconds,
            },
            "previous": self.latest_view(item["library"], rel),
            "active_operation": self.subtitles._active_view(item["library"], rel),
        }

    # ========================================================= analysis plans
    def _reference_spec(
        self, item: dict[str, Any], target: str, reference: Any
    ) -> tuple[str, dict[str, Any]]:
        """Validate the browser's reference choice against the item. Returns (method, spec)."""
        if not isinstance(reference, dict):
            raise _plan_error("Choose a reference")
        kind = reference.get("type")
        if kind == "audio":
            video = str(reference.get("video") or "")
            self._video_rel(item, video)
            try:
                index = int(reference.get("stream"))
            except (TypeError, ValueError):
                raise _plan_error("Choose an audio stream") from None
            probed = self._probe_video(item, video)
            if probed["error"]:
                raise _plan_error(probed["error"])
            stream = next((a for a in probed["audio"] if a["index"] == index), None)
            if stream is None:
                raise _plan_error("The chosen audio stream no longer exists; reopen Auto Sync")
            return "audio", {
                "type": "audio",
                "video": probed["identity"],
                "stream": {
                    k: stream[k]
                    for k in ("index", "stream_index", "codec", "channels", "language", "title")
                },
                "label": f"{stream['label']} — {video}",
                "duration": probed["duration"],
            }
        if kind == "external":
            name = str(reference.get("filename") or "")
            ref = next(
                (r for r in self._external_refs(item, target) if r["filename"] == name), None
            )
            if ref is None:
                raise _plan_error("The reference subtitle is not an external SRT of this item")
            if not ref["eligible"]:
                raise _plan_error(ref["reason"])
            rel = f"{item['rel_dir']}/{name}" if item["rel_dir"] else name
            return "subtitle", {
                "type": "external",
                "filename": name,
                "rel": rel,
                "label": f"{name} ({ref['language']})",
            }
        if kind == "embedded":
            video = str(reference.get("video") or "")
            rel = self._video_rel(item, video)
            try:
                index = int(reference.get("stream"))
            except (TypeError, ValueError):
                raise _plan_error("Choose an embedded subtitle stream") from None
            ref = next(
                (
                    r
                    for r in self._embedded_refs(item)
                    if r["video"] == video and r["stream"] == index
                ),
                None,
            )
            if ref is None:
                raise _plan_error("The embedded subtitle is not part of this video; rediscover it")
            if not ref["eligible"]:
                raise _plan_error(ref["reason"])
            root = self.config.root(item["library"])
            try:
                st = engine.assert_video(root.path, rel)
            except (OSError, PathRejected) as exc:
                raise _plan_error(f"The video cannot be opened: {safe_error(exc)}") from exc
            title = f" “{ref['title']}”" if ref["title"] else ""
            return "embedded", {
                "type": "embedded",
                "video": engine.identity(video, rel, st),
                "stream": {
                    "index": index,
                    "stream_index": ref["stream_index"],
                    "tag": ref["tag"],
                    "codec": ref["codec"],
                    "language": ref["language"],
                },
                "label": (
                    f"Embedded subtitle {index + 1} ({ref['language'] or 'unknown'}){title}"
                    f" — {video}"
                ),
            }
        raise _plan_error("Unknown reference type")

    def _entry(
        self,
        seq: int,
        item: dict[str, Any],
        filename: str,
        rel: str,
        path: Path,
        *,
        status: str,
        reason: str,
        sync: dict[str, Any] | None,
    ) -> dict[str, Any]:
        return {
            "seq": seq,
            "label": f"{item['rel_path']} · {filename}",
            "status": status,
            "reason": reason,
            "library": item["library"],
            "item_id": item["id"],
            "item_key": item["item_key"],
            "source_kind": "library",
            "source_path": str(path),
            "filename": filename,
            "track": {"sync": sync} if sync else None,
            "method": (sync or {}).get("method"),
            "reference_label": ((sync or {}).get("reference") or {}).get("label"),
        }

    def analysis_plan(self, item_id: Any, filename: Any, reference: Any) -> dict[str, Any]:
        """Plan for analyzing one subtitle (read-only; started without a confirmation step)."""
        self.require_enabled()
        self.subtitles._require_storage()
        item, path, rel = self.subtitles.locate(item_id, filename)
        data = self.subtitles._read(path)
        method, spec = self._reference_spec(item, path.name, reference)
        self._housekeeping()
        sync = {
            "filename": path.name,
            "subtitle_rel": rel,
            "method": method,
            "reference": spec,
            "planned_sha256": sha256(data),
        }
        entry = self._entry(
            0, item, path.name, rel, path, status="ANALYZE", reason="Ready to analyze", sync=sync
        )
        body = {
            "kind": "sync_analyze",
            "library": item["library"],
            "subtitle": {"filename": path.name, "rel": rel},
            "method": method,
            "method_label": METHOD_LABELS[method],
            "reference_label": spec["label"],
            "entries": [entry],
            "totals": {"analyze": 1, "skipped": 0},
            "blockers": [],
            "warnings": [],
            "notes": self._analysis_notes(),
            "executable": True,
        }
        return self.planner.store_plan("sync_analyze", body)

    def _housekeeping(self) -> None:
        try:
            self.cleanup()
            if self.speech is not None:
                self.speech.cleanup()
        except Exception:  # noqa: BLE001 - best effort
            log.exception("Auto Sync result cleanup failed")

    def _analysis_notes(self) -> list[str]:
        return [
            "Analysis runs locally with FFsubsync. No OpenAI requests and no OpenSubtitles "
            "allowance are used.",
            "No library file is changed. Results are kept for review for "
            f"{self.settings.result_ttl_seconds // 3600} h; applying one is a separate, "
            "confirmed step that backs up the current subtitle first.",
        ]

    def batch_analysis_plan(
        self,
        *,
        library: str,
        item_ids: list[int] | None,
        scope: dict[str, Any],
        language: str,
        variant: str,
        method: str,
    ) -> dict[str, Any]:
        """Plan for analyzing one target subtitle per selected item (read-only)."""
        from .inventory import item_detail

        self.require_enabled()
        if language not in TARGET_LANGUAGES:
            raise _plan_error("Unsupported target language")
        if variant not in TARGET_VARIANTS:
            raise _plan_error("Unsupported subtitle variant")
        if method not in ("audio", "reference"):
            raise _plan_error("Unsupported synchronization method")
        self._housekeeping()
        rows = self.inventory.get_rows(library, item_ids)
        if not rows:
            raise _plan_error("No media items selected")
        if len(rows) > self.settings.max_batch_items:
            raise _plan_error(
                f"{len(rows)} items selected; Auto Sync analyzes at most "
                f"{self.settings.max_batch_items} per batch (ST_SYNC_MAX_BATCH_ITEMS)"
            )
        root = self.config.root(library)
        entries: list[dict[str, Any]] = []
        for seq, row in enumerate(rows):
            item = item_detail(row)
            matches = [
                s
                for s in item.get("external") or []
                if s["filename"].lower().endswith(".srt")
                and _language_key(s) == language
                and _variant(s) == variant
            ]
            if len(matches) != 1:
                reason = (
                    f"No {TARGET_LANGUAGES[language]} {TARGET_VARIANTS[variant].lower()} SRT"
                    if not matches
                    else f"{len(matches)} matching subtitles; analyze one individually"
                )
                label_name = matches[0]["filename"] if matches else "—"
                entries.append(
                    {
                        "seq": seq,
                        "label": f"{item['rel_path']} · {label_name}",
                        "status": "NO_TARGET" if not matches else "REVIEW",
                        "reason": reason,
                        "library": library,
                        "item_id": item["id"],
                        "item_key": item["item_key"],
                        "source_kind": "library",
                        "filename": None,
                    }
                )
                continue
            name = matches[0]["filename"]
            rel = f"{item['rel_dir']}/{name}" if item["rel_dir"] else name
            try:
                path = safe_join(root.path, rel, must_exist=False)
            except PathRejected as exc:
                entries.append(
                    self._entry(
                        seq, item, name, rel, root.path, status="SKIP", reason=str(exc), sync=None
                    )
                )
                continue
            spec, why = self._batch_reference(item, name, method)
            if spec is None:
                entries.append(
                    self._entry(seq, item, name, rel, path, status="REVIEW", reason=why, sync=None)
                )
                continue
            sync = {
                "filename": name,
                "subtitle_rel": rel,
                "method": spec.pop("method"),
                "reference": spec,
            }
            entries.append(
                self._entry(
                    seq,
                    item,
                    name,
                    rel,
                    path,
                    status="ANALYZE",
                    reason="Ready to analyze",
                    sync=sync,
                )
            )
        analyze = sum(e["status"] == "ANALYZE" for e in entries)
        blockers = [] if analyze else ["No selected item has a subtitle that can be analyzed."]
        body = {
            "kind": "sync_analyze",
            "library": library,
            "scope": scope,
            "batch": True,
            "target": {
                "language": language,
                "language_label": TARGET_LANGUAGES[language],
                "variant": variant,
                "variant_label": TARGET_VARIANTS[variant],
            },
            "method": method,
            "method_label": "Video audio" if method == "audio" else "Best reference subtitle",
            "entries": entries,
            "totals": {
                "items": len(entries),
                "analyze": analyze,
                "skipped": len(entries) - analyze,
            },
            "blockers": blockers,
            "warnings": [],
            "notes": self._analysis_notes()
            + [
                "Items without exactly one matching subtitle, or whose reference is ambiguous, "
                "are skipped and listed; analyze those individually."
            ],
            "executable": not blockers,
        }
        return self.planner.store_plan("sync_analyze", body)

    def _batch_reference(
        self, item: dict[str, Any], target: str, method: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        if method == "audio":
            videos = item.get("video_files") or []
            if len(videos) != 1:
                return None, f"{len(videos)} video files; analyze individually"
            video = videos[0]
            rel = f"{item['rel_dir']}/{video}" if item["rel_dir"] else video
            # The dialogue track is resolved when the analysis runs (needs ffprobe).
            return {
                "method": "audio",
                "type": "audio",
                "auto": True,
                "video": {"name": video, "rel": rel},
                "label": f"Default dialogue audio — {video}",
            }, None
        external = [r for r in self._external_refs(item, target) if r["eligible"]]
        embedded = [r for r in self._embedded_refs(item) if r["eligible"]]
        tiers = [
            [r for r in external if r["variant"] == "standard"],
            [r for r in external if r["variant"] == "sdh"],
            [r for r in embedded if r["variant"] == "standard"],
            [r for r in embedded if r["variant"] == "sdh"],
        ]
        for tier, refs in enumerate(tiers):
            if not refs:
                continue
            if len(refs) > 1:
                return None, (
                    f"{len(refs)} equally suitable reference subtitles; choose one individually"
                )
            ref = refs[0]
            if tier < 2:
                name = ref["filename"]
                rel = f"{item['rel_dir']}/{name}" if item["rel_dir"] else name
                return {
                    "method": "subtitle",
                    "type": "external",
                    "filename": name,
                    "rel": rel,
                    "label": f"{name} ({ref['language']})",
                }, None
            video = ref["video"]
            rel = f"{item['rel_dir']}/{video}" if item["rel_dir"] else video
            return {
                "method": "embedded",
                "type": "embedded",
                "video": {"name": video, "rel": rel},
                "stream": {
                    "index": ref["stream"],
                    "stream_index": ref["stream_index"],
                    "tag": ref["tag"],
                    "codec": ref["codec"],
                    "language": ref["language"],
                },
                "label": (
                    f"Embedded subtitle {ref['stream'] + 1} ({ref['language'] or 'unknown'})"
                    f" — {video}"
                ),
            }, None
        return None, "No usable reference subtitle (external or embedded text)"

    # ============================================================= execution
    def _insert(self, **fields: Any) -> None:
        columns = ", ".join(fields)
        with self.db.transaction() as conn:
            conn.execute(
                f"INSERT INTO sync_analyses({columns}) VALUES ({','.join('?' * len(fields))})",
                list(fields.values()),
            )

    def _update(self, analysis_id: str, **fields: Any) -> None:
        if fields.get("message"):
            fields["message"] = safe_message(fields["message"], 1500)
        for key in ("result_json", "reference_json"):
            if key in fields and not isinstance(fields[key], str):
                fields[key] = json.dumps(fields[key])
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE sync_analyses SET {assignments} WHERE analysis_id = ?",
                [*fields.values(), analysis_id],
            )

    def run_analysis(self, ctx: Any, job_item: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
        """Analyze one job item. Returns ``(item_status, reason, validation)``.

        Raises ``JobStop`` (pause/cancel/shutdown) after recording the stop.
        """
        from .jobs import store as js

        track = json.loads(job_item["track_json"]) if job_item.get("track_json") else {}
        params = (track or {}).get("sync")
        if not params:
            return js.ITEM_FAILED, "The job item has no Auto Sync parameters", {}
        library = job_item["library_key"]
        root = self.config.root(library)
        analysis_id = uuid.uuid4().hex
        now = time.time()
        reference = dict(params["reference"])
        with self.db.transaction() as conn:
            # An earlier attempt of this item that never finished (app stopped).
            conn.execute(
                "UPDATE sync_analyses SET status = ?, outcome = 'cancelled', finished_at = ?, "
                "message = 'The analysis was interrupted' WHERE job_item_id = ? AND status = ?",
                (FINISHED, now, job_item["id"], RUNNING),
            )
        self._insert(
            analysis_id=analysis_id,
            job_id=ctx.job_id,
            job_item_id=job_item["id"],
            library_key=library,
            item_key=job_item["item_key"],
            subtitle_rel=params["subtitle_rel"],
            filename=params["filename"],
            method=params["method"],
            reference_json=json.dumps(reference),
            status=RUNNING,
            engine=engine.ENGINE_NAME,
            created_at=now,
            expires_at=now + self.settings.result_ttl_seconds,
        )

        def settle(
            outcome: str, message: str, *, status: str = FINISHED, **fields: Any
        ) -> tuple[str, str, dict[str, Any]]:
            self._update(
                analysis_id,
                status=status,
                outcome=outcome,
                message=message,
                finished_at=time.time(),
                **fields,
            )
            label = engine.OUTCOMES[outcome]
            validation = {"analysis_id": analysis_id, "outcome": outcome, "label": label}
            if "offset_ms" in fields:
                validation.update(offset_ms=fields["offset_ms"], scale=fields.get("scale"))
            status = js.ITEM_FAILED if outcome == "failed" else js.ITEM_DONE
            return status, f"{label}: {message}" if message else label, validation

        work: Path | None = None
        media_fd: int | None = None
        try:
            # ---- target subtitle (read-only, bounded)
            path = safe_join(root.path, params["subtitle_rel"], must_exist=False)
            try:
                original = read_library_file(path)
            except FileNotFoundError:
                return settle("unsupported", "The subtitle no longer exists")
            except TimingError as exc:
                return settle("unsupported", str(exc))
            target_sha = sha256(original)
            self._update(analysis_id, target_sha256=target_sha, target_size=len(original))
            try:
                target_text, entries = _parse_entries(original)
            except TimingError as exc:
                return settle("unsupported", str(exc))
            try:
                transform_srt(original, 0)
            except TimingError as exc:
                return settle("unsupported", str(exc))

            work = Path(tempfile.mkdtemp(prefix="sync-", dir=self.config.tmp_dir))
            (work / "target.srt").write_text(target_text, encoding="utf-8")
            request: dict[str, Any] = {
                "mode": params["method"],
                "target": "target.srt",
                "max_offset_seconds": self.settings.max_offset_seconds,
                "max_media_seconds": self.settings.max_media_seconds,
                "memory_mb": self.settings.memory_mb,
                "max_file_mb": self.settings.max_temp_file_mb,
                "nice": self.settings.nice,
                "min_reference_seconds": engine.MIN_REFERENCE_SECONDS,
                "section_window_seconds": engine.SECTION_TOLERANCE_MS / 1000,
            }
            media_info: dict[str, Any] | None = None

            # ---- reference
            if reference["type"] == "external":
                ref_path = safe_join(root.path, reference["rel"], must_exist=False)
                try:
                    ref_bytes = read_library_file(ref_path)
                    ref_text, _n = _parse_entries(ref_bytes)
                except FileNotFoundError:
                    return settle("unsupported", "The reference subtitle no longer exists")
                except TimingError as exc:
                    return settle("unsupported", f"Reference subtitle: {exc}")
                if _same_content(ref_text, target_text):
                    return settle(
                        "unsupported",
                        "The reference subtitle is a copy of the subtitle being synchronized, "
                        "so it cannot show whether the timing is right. Choose another "
                        "reference or the video audio.",
                    )
                reference["sha256"] = sha256(ref_bytes)
                (work / "reference.srt").write_text(ref_text, encoding="utf-8")
                request["reference"] = "reference.srt"
            else:
                video = reference["video"]
                try:
                    media_fd, st = engine.open_media(root.path, video["rel"])
                except FileNotFoundError:
                    return settle("unsupported", "The video no longer exists")
                if "size" in video and not engine.same_file(video, st):
                    return settle(
                        "unsupported",
                        "The video changed since Auto Sync was opened; open it again",
                    )
                reference["video"] = engine.identity(video["name"], video["rel"], st)
                try:
                    media_info = engine.probe_media(media_fd)
                except engine.MediaError as exc:
                    return settle("unsupported", safe_message(str(exc), 400))
                if not engine.format_allowed(media_info["format"]):
                    return settle(
                        "unsupported",
                        f"Unsupported container ({', '.join(media_info['format']) or 'unknown'})",
                    )
                duration = media_info["duration"]
                if duration and duration > self.settings.max_media_seconds:
                    return settle(
                        "unsupported",
                        f"The video is longer than the configured maximum of "
                        f"{self.settings.max_media_seconds / 3600:.1f} h",
                    )
                request["media_fd"] = media_fd
                request["media_seconds"] = duration
                if reference["type"] == "audio":
                    audio = media_info["audio"]
                    if reference.get("auto"):
                        chosen, why = engine.choose_audio(audio)
                        if chosen is None:
                            return settle("needs_choice", why or "Choose the audio stream")
                    else:
                        wanted = reference["stream"]
                        chosen = next((a for a in audio if a["index"] == wanted["index"]), None)
                        if chosen is None or any(
                            chosen.get(k) != wanted.get(k)
                            for k in ("stream_index", "codec", "channels", "language")
                        ):
                            return settle(
                                "unsupported",
                                "The audio stream differs from the one chosen; "
                                "open Auto Sync again",
                            )
                    reference["stream"] = {
                        k: chosen[k]
                        for k in ("index", "stream_index", "codec", "channels", "language", "title")
                    }
                    reference["label"] = f"{engine.audio_label(chosen)} — {video['name']}"
                    request["stream"] = chosen["index"]
                else:
                    wanted = reference["stream"]
                    found = next(
                        (t for t in media_info["subtitles"] if t["index"] == int(wanted["index"])),
                        None,
                    )
                    if not engine.same_subtitle_stream(found, wanted):
                        return settle(
                            "unsupported",
                            "The embedded subtitle track differs from the one listed (was the "
                            "video replaced?); rescan the library and open Auto Sync again",
                        )
                    request["stream"] = int(wanted["index"])
                    request["reference"] = "reference.srt"
            self._update(analysis_id, reference_json=reference)

            # ---- engine (bounded child process)
            def on_event(event: dict[str, Any]) -> None:
                stage = event.get("stage")
                text = {
                    "speech": "detecting speech",
                    "reference": "reading the embedded subtitle",
                    "aligning": "aligning",
                    "evidence": "measuring the alignment",
                }.get(stage, "analyzing")
                done = event.get("processed_seconds")
                total = event.get("total_seconds")
                if done is not None:
                    text += f" {format_ms(int(done * 1000))[:8]}"
                    if total:
                        text += f" / {format_ms(int(total * 1000))[:8]}"
                ctx.progress(current_item=f"{job_item['label']} — {text}")

            try:
                raw = engine.run_engine(
                    request,
                    work_dir=work,
                    timeout=self.settings.timeout_seconds,
                    pass_fds=(media_fd,) if media_fd is not None else (),
                    should_stop=ctx.stopped,
                    on_event=on_event,
                )
            except engine.EngineStopped:
                self._update(
                    analysis_id,
                    status=FINISHED,
                    outcome="cancelled",
                    message="The analysis was stopped",
                    finished_at=time.time(),
                )
                ctx.check_control()  # raises the JobStop that stopped it
                raise
            except engine.EngineError as exc:
                return settle(exc.outcome, safe_message(str(exc), 800))

            # ---- candidate (the application's own transformation of the original)
            offset_ms = round(float(raw["offset_seconds"]) * 1000)
            scale = float(raw["scale"])
            candidate = None
            check: tuple[bool | None, str | None] = (None, None)
            try:
                candidate = transform_srt(original, offset_ms, scale, samples=True)
            except TimingError as exc:
                return settle("unsupported", str(exc))
            engine_out = work / "engine.srt"
            if candidate.data is not None and raw.get("engine_output") and engine_out.is_file():
                with contextlib.suppress(OSError):
                    check = engine.crosscheck(
                        engine_out.read_bytes()[: 64 * 1024 * 1024], candidate
                    )
            verdict = engine.assess(
                raw,
                entries=entries,
                candidate=candidate,
                offset_ms=offset_ms,
                max_offset_seconds=self.settings.max_offset_seconds,
                crosscheck_result=check,
            )
            timing = candidate.to_dict()
            # v1.4.0: localized consistency, judged separately from the global
            # assessment (audio method only; never promotes a rejected result).
            localized = (
                local_check.assess((raw.get("evidence") or {}).get("localized"))
                if params["method"] == "audio"
                else None
            )
            # v1.4.1: the analysis's speech timeline, kept with the result for
            # Advanced Speech Verification and never sent to the browser.
            speech_profile = self._speech_profile(work) if params["method"] == "audio" else None
            result = {
                "evidence": raw.get("evidence") or {},
                "localized": localized,
                "reasons": verdict.reasons,
                "warnings": verdict.warnings + self._timing_warnings(candidate),
                "displacement_ms": verdict.displacement_ms,
                "agreement": None if verdict.agreement is None else round(verdict.agreement, 3),
                "sync_was_successful": bool(raw.get("sync_was_successful")),
                "engine_seconds": raw.get("seconds"),
                "vad": raw.get("vad"),
                "samples": timing.get("samples") or [],
                "timing": {
                    k: timing.get(k)
                    for k in (
                        "entries",
                        "encoding",
                        "clamped",
                        "before_zero",
                        "first_start",
                        "last_end",
                        "blocked",
                    )
                },
                "media": {
                    "duration": media_info["duration"] if media_info else None,
                    "format": media_info["format"] if media_info else None,
                },
                "crosscheck": {"ok": check[0], "note": check[1]},
            }
            if speech_profile is not None:
                result["speech_profile"] = speech_profile
            fields: dict[str, Any] = {
                "engine_version": raw.get("engine_version"),
                "offset_ms": offset_ms,
                "scale": scale,
                "score": raw.get("score"),
                "result_json": result,
            }
            if verdict.outcome == "candidate" and candidate.data is not None:
                name = f"{analysis_id}.srt"
                self._store_candidate(name, candidate.data)
                fields.update(
                    candidate_name=name,
                    candidate_sha256=candidate.result_sha256,
                    candidate_size=len(candidate.data),
                )
                summary = f"{offset_text(offset_ms)}" + (
                    "" if scale == 1.0 else f"; {engine.scale_label(scale).lower()}"
                )
                # v1.4.1: the same synchronized version of the same subtitle and
                # video already showed a textual timing mismatch: it stays blocked.
                known = self._speech_mismatch(
                    {
                        "method": params["method"],
                        "library_key": library,
                        "subtitle_rel": params["subtitle_rel"],
                        "target_sha256": target_sha,
                        "candidate_sha256": candidate.result_sha256,
                        "reference_json": json.dumps(reference),
                    }
                )
                if known is not None:
                    summary += (
                        "; blocked: Advanced Speech Verification already found a potential "
                        "textual timing mismatch in this synchronized version"
                    )
                    return settle(verdict.outcome, summary, status=BLOCKED, **fields)
            elif verdict.outcome == "in_sync":
                summary = verdict.reasons[0] if verdict.reasons else ""
            else:
                summary = "; ".join(verdict.reasons[:2])
            return settle(verdict.outcome, summary, **fields)
        except (OSError, PathRejected) as exc:
            # Recorded, then handled by the runner (storage escalation, item failure).
            self._update(
                analysis_id,
                status=FINISHED,
                outcome="failed",
                message=safe_error(exc),
                finished_at=time.time(),
            )
            raise
        finally:
            if media_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(media_fd)
            if work is not None:
                shutil.rmtree(work, ignore_errors=True)
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE sync_analyses SET status = ?, outcome = COALESCE(outcome, 'failed'), "
                    "finished_at = ? WHERE analysis_id = ? AND status = ?",
                    (FINISHED, time.time(), analysis_id, RUNNING),
                )

    @staticmethod
    def _speech_profile(work: Path) -> dict[str, Any] | None:
        """The compressed speech timeline the analysis process left (bounded), or None."""
        path = work / "speech_profile.json"
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return None
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(4 * 1024 * 1024 + 1)
        if len(data) > 4 * 1024 * 1024:
            return None
        try:
            value = json.loads(data)
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    @staticmethod
    def _timing_warnings(candidate: Any) -> list[str]:
        warnings = []
        if candidate.clamped:
            warnings.append(
                f"{candidate.clamped} entr{'y starts' if candidate.clamped == 1 else 'ies start'} "
                "before 00:00:00,000 after the correction and will start at 00:00:00,000."
            )
        return warnings

    def _store_candidate(self, name: str, data: bytes) -> None:
        directory = self.config.sync_dir
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        if sha256(self._read_candidate_file(name)) != sha256(data):
            path.unlink(missing_ok=True)
            raise OSError("The stored candidate failed verification")

    def _read_candidate_file(self, name: str) -> bytes:
        if not name or "/" in name or not name.endswith(".srt") or len(name) != 36:
            raise SyncError("Invalid candidate name")
        fd = os.open(self.config.sync_dir / name, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise SyncError("The stored candidate is not a regular file")
            return handle.read()

    # ================================================================ results
    def _row(self, analysis_id: str) -> dict[str, Any] | None:
        if not isinstance(analysis_id, str) or len(analysis_id) != 32:
            return None
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM sync_analyses WHERE analysis_id = ?", (analysis_id,)
            ).fetchone()
        return dict(row) if row else None

    def get_row(self, analysis_id: str) -> dict[str, Any]:
        row = self._row(analysis_id)
        if row is None:
            raise SyncError("Analysis not found")
        return row

    def view(self, row: dict[str, Any], *, check_current: bool = False) -> dict[str, Any]:
        result = json.loads(row["result_json"] or "{}")
        reference = json.loads(row["reference_json"] or "{}")
        now = time.time()
        expired = row["expires_at"] < now or row["status"] == EXPIRED
        outcome = row["outcome"]
        view: dict[str, Any] = {
            "analysis_id": row["analysis_id"],
            "job_id": row["job_id"],
            "job_item_id": row["job_item_id"],
            "status": row["status"],
            "outcome": outcome,
            "outcome_label": engine.OUTCOMES.get(outcome or "", "Analyzing")
            if row["status"] != RUNNING
            else "Analyzing",
            "message": row["message"],
            "library": row["library_key"],
            "item_key": row["item_key"],
            "filename": row["filename"],
            "method": row["method"],
            "method_label": METHOD_LABELS.get(row["method"], row["method"]),
            "reference": {
                "type": reference.get("type"),
                "label": reference.get("label"),
                "filename": reference.get("filename"),
                "video": (reference.get("video") or {}).get("name"),
                "stream": reference.get("stream"),
            },
            "engine": row["engine"],
            "engine_version": row["engine_version"],
            "offset_ms": row["offset_ms"],
            "offset_text": offset_text(row["offset_ms"]) if row["offset_ms"] is not None else None,
            "scale": row["scale"],
            "scale_label": engine.scale_label(row["scale"]) if row["scale"] else None,
            "score": row["score"],
            "evidence": result.get("evidence") or {},
            "reasons": result.get("reasons") or [],
            "warnings": result.get("warnings") or [],
            "displacement_ms": result.get("displacement_ms") or {},
            "agreement": result.get("agreement"),
            "section_tolerance_ms": engine.SECTION_TOLERANCE_MS,
            "min_section_retained": engine.MIN_SECTION_RETAINED,
            "max_edge_spread_ms": engine.MAX_EDGE_SPREAD_MS,
            "samples": result.get("samples") or [],
            "timing": result.get("timing") or {},
            "media": result.get("media") or {},
            "engine_seconds": result.get("engine_seconds"),
            "crosscheck": result.get("crosscheck") or {},
            "target_sha256": row["target_sha256"],
            "has_candidate": bool(row["candidate_name"])
            and row["status"] in (FINISHED, APPLIED, BLOCKED)
            and not expired,
            "created_at": row["created_at"],
            "finished_at": row["finished_at"],
            "expires_at": row["expires_at"],
            "expired": expired,
            "applied_operation_id": row["applied_operation_id"],
        }
        view["applicable"] = outcome == "candidate" and row["status"] == FINISHED and not expired
        if check_current and row["target_sha256"] and row["status"] in (FINISHED, APPLIED):
            view["current"] = self._current_state(row)
            if view["current"].get("changed"):
                view["applicable"] = False
        if self.speech is not None and row["method"] == "audio":
            view["speech"] = self.speech.view(row, detail=check_current)
        view.update(self._review(row, result, view["applicable"]))
        if view["review"]["tier"] == local_check.BLOCKED:
            view["applicable"] = False
        return view

    def _speech_mismatch(self, row: dict[str, Any]) -> dict[str, Any] | None:
        """A textual mismatch recorded for this candidate (v1.4.1), or None."""
        key = speech_policy.candidate_key(row)
        if key is None:
            return None
        with self.db.connect() as conn:
            return speech_policy.mismatch_record(conn, key)

    def _review(
        self, row: dict[str, Any], result: dict[str, Any], applicable: bool
    ) -> dict[str, Any]:
        """Localized consistency and what it allows (v1.4.0 policy), decided by the server.

        ``review.tier``: ``ordinary`` (confirmed replacement, batch approval),
        ``individual`` (one at a time, with an explicit acknowledgment; never in
        a batch) or ``blocked`` (preview and download only). Only a globally
        accepted candidate has a tier; the localized result never makes any
        other outcome applicable.
        """
        # Only an accepted alignment is judged by the current policy; any other outcome
        # keeps whatever was stored (nothing, for analyses that failed or are running).
        local = (
            local_check.current(row["method"], result.get("localized"))
            if row["outcome"] in ("candidate", "in_sync")
            else result.get("localized")
        )
        review: dict[str, Any] = {"tier": None, "reason": None, "acknowledgment": None}
        if row["outcome"] == "candidate":
            review["tier"] = local_check.tier(row["method"], result.get("localized"))
            if review["tier"] == local_check.BLOCKED and local is not None:
                review["reason"] = local_check.blocked_reason(local)
            elif review["tier"] == local_check.INDIVIDUAL and local is not None:
                review["reason"] = (
                    f"{local['label']}: review this result on its own; it is never part of a "
                    "batch replacement"
                )
                review["acknowledgment"] = local_check.ACKNOWLEDGMENT[local["status"]]
            # v1.4.1: a textual timing mismatch only ever adds a block.
            mismatch = self._speech_mismatch(row)
            if mismatch is not None or row["status"] == BLOCKED:
                review.update(
                    tier=local_check.BLOCKED,
                    reason=speech_policy.blocked_reason(mismatch),
                    acknowledgment=None,
                    speech_blocked=True,
                )
        return {
            "localized": local,
            "review": review,
            "batch_eligible": applicable and review["tier"] == local_check.ORDINARY,
            "individual_review": applicable and review["tier"] == local_check.INDIVIDUAL,
        }

    def _current_state(self, row: dict[str, Any]) -> dict[str, Any]:
        try:
            root = self.config.root(row["library_key"])
            path = safe_join(root.path, row["subtitle_rel"], must_exist=False)
            current = sha256(read_library_file(path))
        except FileNotFoundError:
            return {"changed": True, "reason": "The subtitle no longer exists"}
        except (OSError, PathRejected, TimingError, KeyError) as exc:
            return {"changed": None, "reason": f"Not readable: {safe_error(exc)}"}
        if current == row["target_sha256"]:
            return {"changed": False}
        if row["candidate_sha256"] and current == row["candidate_sha256"]:
            return {"changed": True, "reason": "The subtitle already has this synchronized version"}
        return {"changed": True, "reason": "The subtitle changed since it was analyzed"}

    def latest_view(self, library: str, subtitle_rel: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM sync_analyses WHERE library_key = ? AND subtitle_rel = ? "
                "AND status != ? ORDER BY id DESC LIMIT 1",
                (library, subtitle_rel, DISCARDED),
            ).fetchone()
        return self.view(dict(row), check_current=True) if row else None

    def for_job(self, job_id: int) -> list[dict[str, Any]]:
        """The latest analysis of every item of an analysis job (batch review)."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_analyses WHERE id IN (SELECT MAX(id) FROM sync_analyses "
                "WHERE job_id = ? GROUP BY job_item_id) ORDER BY job_item_id",
                (job_id,),
            ).fetchall()
        return [self.view(dict(row)) for row in rows]

    def candidate(self, analysis_id: str) -> tuple[str, bytes]:
        """The stored synchronized copy (verified) and the original file name."""
        row = self.get_row(analysis_id)
        if not row["candidate_name"] or row["status"] not in (FINISHED, APPLIED, BLOCKED):
            raise SyncError("This analysis has no synchronized copy")
        if row["expires_at"] < time.time():
            raise SyncError("This analysis has expired; analyze the subtitle again")
        try:
            data = self._read_candidate_file(row["candidate_name"])
        except FileNotFoundError:
            raise SyncError("The synchronized copy is no longer stored") from None
        if sha256(data) != row["candidate_sha256"]:
            raise SyncError("The stored synchronized copy failed verification")
        return row["filename"], data

    def discard(self, analysis_id: str) -> dict[str, Any]:
        row = self.get_row(analysis_id)
        if row["status"] == RUNNING:
            raise SyncError("The analysis is still running; cancel its job instead")
        if row["status"] in (FINISHED, EXPIRED, BLOCKED):
            self._remove_candidate(row)
            self._update(analysis_id, status=DISCARDED)
            if self.speech is not None:
                self.speech.cleanup()  # its dialogue evidence goes with it
        return self.view(self.get_row(analysis_id))

    def _remove_candidate(self, row: dict[str, Any]) -> None:
        name = row.get("candidate_name")
        if name and len(name) == 36 and "/" not in name:
            with contextlib.suppress(FileNotFoundError):
                (self.config.sync_dir / name).unlink()

    def mark_applied(self, analysis_id: str, op_id: int) -> None:
        self._update(analysis_id, status=APPLIED, applied_operation_id=op_id)

    # ============================================================ apply plans
    def apply_plan(self, analysis_ids: list[str]) -> dict[str, Any]:
        """Immutable plan replacing each subtitle with its reviewed synchronized version."""
        self.require_enabled()
        ids = list(dict.fromkeys(analysis_ids))
        if not ids:
            raise _plan_error("Select at least one analysis")
        if len(ids) > self.settings.max_batch_items:
            raise _plan_error(f"At most {self.settings.max_batch_items} subtitles per apply plan")
        self.subtitles._require_storage()
        entries: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        libraries: set[str] = set()
        for seq, analysis_id in enumerate(ids):
            row = self._row(analysis_id)
            if row is None:
                raise _plan_error("Analysis not found")
            entries.append(self._apply_entry(seq, row, seen, single=len(ids) == 1))
            libraries.add(row["library_key"])
        if len(libraries) > 1:
            raise _plan_error("All subtitles of one apply plan must be in the same library")
        ready = [e for e in entries if e["status"] == "READY"]
        blockers = [] if ready else ["No selected synchronized version can be applied."]
        if len(entries) == 1 and not ready:
            blockers = [entries[0]["reason"]]
        review = [e["review"] for e in ready if e.get("review")]
        if review and len(ready) != 1:  # never reached: individual review is one subtitle per plan
            blockers.append("Results that need individual review are applied one at a time")
        first = entries[0]
        body = {
            "kind": "sync_apply",
            "library": first["library"],
            "subtitle": {"filename": first.get("filename"), "rel": first.get("subtitle_rel")}
            if len(entries) == 1
            else None,
            "entries": entries,
            "totals": {"apply": len(ready), "skipped": len(entries) - len(ready)},
            "blockers": blockers,
            "warnings": sorted({w for e in entries for w in e.get("warnings", [])}),
            "backup": {"location": "application storage (outside the media library)"},
            "notes": [
                "Each current subtitle is backed up and verified before it is replaced, and "
                "can be restored from its history. No OpenAI requests are made.",
                "Right before replacing, each file is checked again: it must still be exactly "
                "the analyzed version.",
            ],
            "executable": not blockers,
        }
        if review:
            # Confirming requires review_acknowledged in addition to confirm.
            body["review"] = review[0]
        return self.planner.store_plan("sync_apply", body)

    def _apply_entry(
        self, seq: int, row: dict[str, Any], seen: set[tuple[str, str]], *, single: bool
    ) -> dict[str, Any]:
        reference = json.loads(row["reference_json"] or "{}")
        entry: dict[str, Any] = {
            "seq": seq,
            "label": f"{row['item_key']} · {row['filename']}",
            "status": "SKIP",
            "reason": "",
            "library": row["library_key"],
            "item_key": row["item_key"],
            "source_kind": "library",
            "filename": row["filename"],
            "subtitle_rel": row["subtitle_rel"],
            "analysis_id": row["analysis_id"],
            "offset_ms": row["offset_ms"],
            "offset_text": offset_text(row["offset_ms"]) if row["offset_ms"] is not None else None,
            "scale": row["scale"],
            "scale_label": engine.scale_label(row["scale"]) if row["scale"] else None,
            "reference_label": reference.get("label"),
            "method": row["method"],
        }

        def skip(reason: str) -> dict[str, Any]:
            entry["reason"] = reason
            return entry

        why = self._state_blocker(row)
        if why:
            return skip(why)
        if self.speech is not None and self.speech.active_verification(row["analysis_id"]):
            return skip(
                "Advanced speech verification of this result is queued or running; apply it "
                "after it finishes"
            )
        result = json.loads(row["result_json"] or "{}")
        local = local_check.current(row["method"], result.get("localized"))
        review_tier = local_check.tier(row["method"], result.get("localized"))
        if review_tier == local_check.INDIVIDUAL and not single:
            return skip(
                f"Individual review required ({local['label'].lower()}): open this result and "
                "apply it on its own"
            )
        entry["localized"] = None if local is None else local["status"]
        key = (row["library_key"], row["subtitle_rel"])
        if key in seen:
            return skip("Another selected analysis replaces the same subtitle")
        seen.add(key)
        item = self.inventory.item_by_key(row["library_key"], row["item_key"])
        if item is None:
            return skip("The media item is no longer in the library; rescan it")
        entry["label"] = f"{item['rel_path']} · {row['filename']}"
        entry["item_id"] = item["id"]
        try:
            _item, path, rel = self.subtitles.locate(item["id"], row["filename"])
        except Exception as exc:  # noqa: BLE001 - PlanError and friends
            return skip(str(exc))
        if rel != row["subtitle_rel"]:
            return skip("The subtitle moved since it was analyzed")
        entry["source_path"] = str(path)
        try:
            current = read_library_file(path)
        except FileNotFoundError:
            return skip("The subtitle no longer exists")
        except (OSError, PathRejected, TimingError) as exc:
            return skip(f"The subtitle is not readable: {safe_error(exc)}")
        current_sha = sha256(current)
        entry["source_sha256"] = current_sha
        if current_sha != row["target_sha256"]:
            if current_sha == row["candidate_sha256"]:
                return skip("The subtitle already has this synchronized version")
            return skip("The subtitle changed since it was analyzed; analyze it again")
        why = self._candidate_blocker(row)
        if why:
            return skip(why)
        try:
            recomputed = transform_srt(current, int(row["offset_ms"]), float(row["scale"]))
        except TimingError as exc:
            return skip(str(exc))
        if not recomputed.ok or recomputed.result_sha256 != row["candidate_sha256"]:
            return skip("The synchronized version no longer matches the analysis; analyze again")
        why = self._reference_changed(row["library_key"], reference)
        if why:
            return skip(why)
        active = self.subtitles._active_view(row["library_key"], rel)
        if active is not None:
            return skip(
                f"Another operation on this subtitle is still {active['status']} "
                f"(job #{active['job_id']}); finish or cancel it first"
            )
        entry.update(
            status="READY",
            reason="Ready to apply",
            output_path=str(path),
            output_name=path.name,
            output_mode="replace",
            warnings=self._timing_warnings(recomputed),
            track={
                "sync": {
                    "analysis_id": row["analysis_id"],
                    "library": row["library_key"],
                    "item_key": row["item_key"],
                    "subtitle_rel": rel,
                    "offset_ms": int(row["offset_ms"]),
                    "scale": float(row["scale"]),
                    "original_sha256": current_sha,
                    "result_sha256": row["candidate_sha256"],
                    "method": row["method"],
                    "reference_label": reference.get("label"),
                    "engine": f"{row['engine']} {row['engine_version'] or ''}".strip(),
                    "localized": entry["localized"],
                    "localized_policy": local_check.POLICY_VERSION if local is not None else None,
                    "review_required": review_tier == local_check.INDIVIDUAL,
                }
            },
        )
        if review_tier == local_check.INDIVIDUAL:
            entry["review"] = {
                "analysis_id": row["analysis_id"],
                "status": local["status"],
                "label": local["label"],
                "summary": local["summary"],
                "statement": local_check.ACKNOWLEDGMENT[local["status"]],
                "policy": local_check.POLICY_VERSION,
            }
        return entry

    def _state_blocker(self, row: dict[str, Any]) -> str | None:
        """Why the analysis itself can no longer be applied (status, outcome, expiry)."""
        if row["status"] == BLOCKED:
            return speech_policy.blocked_reason(self._speech_mismatch(row))
        if row["status"] == APPLIED:
            return "This synchronized version was already applied"
        if row["status"] == DISCARDED:
            return "The analysis was discarded; analyze the subtitle again"
        if row["status"] != FINISHED:
            return f"The analysis is {row['status']}"
        if row["outcome"] != "candidate":
            return f"{engine.OUTCOMES.get(row['outcome'], row['outcome'])}: not applicable"
        if row["expires_at"] < time.time():
            return "The analysis has expired; analyze the subtitle again"
        result = json.loads(row["result_json"] or "{}")
        local = local_check.current(row["method"], result.get("localized"))
        if local_check.tier(row["method"], result.get("localized")) == local_check.BLOCKED:
            return local_check.blocked_reason(local or local_check.current("audio", None))
        mismatch = self._speech_mismatch(row)
        if mismatch is not None:
            return speech_policy.blocked_reason(mismatch)
        return None

    def _candidate_blocker(self, row: dict[str, Any]) -> str | None:
        """Why the stored synchronized copy can no longer be trusted, or None."""
        try:
            stored = self._read_candidate_file(row["candidate_name"])
        except (OSError, SyncError):
            return "The synchronized version is no longer stored; analyze again"
        if sha256(stored) != row["candidate_sha256"]:
            return "The stored synchronized version failed verification; analyze again"
        return None

    def apply_blocker(self, analysis_id: str, *, acknowledged: bool = False) -> str | None:
        """Why a confirmed apply must not replace the subtitle now, or None.

        The apply job calls this right before replacing, after the plan was
        confirmed: the analysis may have been discarded or have expired, the
        stored copy may be gone, or the reference may have changed meanwhile.
        A result that needs individual review is replaced only by a job whose
        confirmation acknowledged it (``acknowledged``).
        """
        row = self._row(analysis_id)
        if row is None:
            return "The analysis is no longer recorded; analyze the subtitle again"
        reference = json.loads(row["reference_json"] or "{}")
        result = json.loads(row["result_json"] or "{}")
        if (
            local_check.tier(row["method"], result.get("localized")) == local_check.INDIVIDUAL
            and not acknowledged
        ):
            return "This result needs individual review, and it was not acknowledged"
        return (
            self._state_blocker(row)
            or self._candidate_blocker(row)
            or self._reference_changed(row["library_key"], reference)
        )

    def _reference_changed(self, library: str, reference: dict[str, Any]) -> str | None:
        """Why the analyzed reference is no longer the same, or None."""
        try:
            root = self.config.root(library)
            if reference.get("type") == "external":
                path = safe_join(root.path, reference["rel"], must_exist=False)
                if sha256(read_library_file(path)) != reference.get("sha256"):
                    return "The reference subtitle changed since the analysis; analyze again"
                return None
            video = reference.get("video") or {}
            st = engine.assert_video(root.path, video["rel"])
            if not engine.same_file(video, st):
                return "The video changed since the analysis; analyze again"
        except FileNotFoundError:
            return "The analysis reference no longer exists; analyze again"
        except (OSError, PathRejected, TimingError, KeyError) as exc:
            return f"The analysis reference cannot be checked ({safe_error(exc)})"
        return None

    # ============================================================ maintenance
    def recover_after_restart(self) -> int:
        """Analyses left running by a stopped process are recorded as interrupted."""
        with self.db.transaction() as conn:
            return conn.execute(
                "UPDATE sync_analyses SET status = ?, outcome = 'cancelled', finished_at = ?, "
                "message = 'The application stopped during the analysis' WHERE status = ?",
                (FINISHED, time.time(), RUNNING),
            ).rowcount

    def cleanup(self) -> int:
        """Delete expired and discarded synchronized copies (application storage only).

        Never touches backups, the library or anything not recorded as a
        candidate; stray files in the results directory older than the TTL are
        removed too (a crash between writing and recording).
        """
        now = time.time()
        removed = 0
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT analysis_id, candidate_name, status FROM sync_analyses WHERE "
                "candidate_name IS NOT NULL AND (expires_at < ? OR status = ?)",
                (now, DISCARDED),
            ).fetchall()
        for row in rows:
            self._remove_candidate(dict(row))
            removed += 1
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE sync_analyses SET candidate_name = NULL, status = CASE WHEN status "
                    "IN (?, ?, ?) THEN ? ELSE status END WHERE analysis_id = ?",
                    (FINISHED, RUNNING, BLOCKED, EXPIRED, row["analysis_id"]),
                )
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE sync_analyses SET status = ? WHERE status IN (?, ?) AND expires_at < ?",
                (EXPIRED, FINISHED, BLOCKED, now),
            )
        directory = self.config.sync_dir
        with self.db.connect() as conn:
            known = {
                r["candidate_name"]
                for r in conn.execute(
                    "SELECT candidate_name FROM sync_analyses WHERE candidate_name IS NOT NULL"
                ).fetchall()
            }
        with contextlib.suppress(FileNotFoundError):
            for entry in os.scandir(directory):
                if entry.name in known or not entry.name.endswith(".srt"):
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                if (
                    entry.stat(follow_symlinks=False).st_mtime
                    < now - self.settings.result_ttl_seconds
                ):
                    with contextlib.suppress(OSError):
                        os.unlink(entry.path)
                        removed += 1
        return removed

    @staticmethod
    def clear_work_dirs(tmp_dir: Path) -> None:
        """Remove analysis work directories left by a crash (private local storage)."""
        for leftover in tmp_dir.glob("sync-*"):
            if leftover.is_dir() and not leftover.is_symlink():
                shutil.rmtree(leftover, ignore_errors=True)

    def usage(self) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(candidate_size), 0) AS bytes FROM "
                "sync_analyses WHERE candidate_name IS NOT NULL"
            ).fetchone()
        return {"stored_results": row["n"], "bytes": row["bytes"]}
