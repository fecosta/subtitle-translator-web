"""Repeat the Auto Sync real-media evaluation locally (docs/auto-sync.md, "Real-media evaluation").

Nothing here writes to the library. Each video is opened read-only and its dialogue stream
is decoded once, with the analysis worker's own extraction. Each case is a copy of the
subtitle, transformed in memory. It is aligned with the worker's FFsubsync step and evidence,
and classified by the application's assessment, as an analysis would be.

    uv run python -m tests.realmedia_eval MEDIA.tsv OUT.jsonl [CASE ...]

MEDIA.tsv lists one medium per line: ``key<TAB>video path<TAB>subtitle path``, optionally
followed by ``<TAB>path of another episode's subtitle`` (a wrong-episode control). Keep the
list, the output and the media outside the repository. The subtitle of the next line
(cyclically) is the "unrelated subtitle" control. CASE limits the run to cases whose names
start with it.

Positive cases are the subtitle's own timing moved by a known amount. They are scored
against the correction found for the unchanged subtitle, whose own accuracy is not known
without watching the video. Negative cases must never become candidates. Boundary cases
are smaller misfits that one correction cannot fix (part of the subtitle off by under a
second, a short cut near the end); they measure where detection stops, and some are
accepted by design (docs/auto-sync.md, "Known limitations").

Localized cases (v1.4.0) move 4 % to 15 % of the entries by 4 s and must stay structurally
valid: unmoved entries that the moved ones would overlap are removed (as when a scene is
added or removed), so a structural safeguard cannot reject the copy in their place. Each
row reports the global outcome and, separately, the localized assessment
(``engine/localized.py``) and whether the copy has more overlapping entries than the
original (``new_overlaps``).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import pysubs2

from subtitle_web.engine import autosync as engine
from subtitle_web.engine import localized as local_check
from subtitle_web.engine import sync_worker as worker
from subtitle_web.engine.timing import transform_srt
from subtitle_web.sync import _parse_entries

MAX_OFFSET = 60.0
ACCEPTED = ("candidate", "in_sync")


def _edit(data: bytes, change: Callable[[list[pysubs2.SSAEvent]], list[pysubs2.SSAEvent]]) -> bytes:
    subs = pysubs2.SSAFile.from_string(_parse_entries(data)[0], format_="srt")
    subs.events = change(subs.events)
    return subs.to_string("srt").encode()


def _cut(at: float, extra_ms: int) -> Callable[[list], list]:
    """A different cut: entries from ``at`` of the subtitle on move ``extra_ms`` later."""

    def change(events: list) -> list:
        start = events[int(len(events) * at)].start
        for e in events:
            if e.start >= start:
                e.start, e.end = e.start + extra_ms, e.end + extra_ms
        return events

    return change


def _move(start: float, end: float, ms: int) -> Callable[[list], list]:
    """Entries whose index lies in [start, end) of the subtitle move by ``ms``."""

    def change(events: list) -> list:
        n = len(events)
        for i, e in enumerate(events):
            if start * n <= i < end * n:
                e.start, e.end = max(0, e.start + ms), max(0, e.end + ms)
        return events

    return change


def _shift_scene(start: float, end: float, ms: int) -> Callable[[list], list]:
    """Entries whose index lies in [start, end) move by ``ms``; unmoved entries they would
    overlap are removed, so the copy stays a plain sequence (structurally valid)."""

    def change(events: list) -> list:
        n = len(events)
        moved = [e for i, e in enumerate(events) if start * n <= i < end * n]
        if not moved:
            return events
        for e in moved:
            e.start, e.end = max(0, e.start + ms), max(0, e.end + ms)
        a, b = min(e.start for e in moved), max(e.end for e in moved)
        keep = [
            e
            for i, e in enumerate(events)
            if start * n <= i < end * n or e.end <= a or e.start >= b
        ]
        return sorted(keep, key=lambda e: e.start)

    return change


def overlaps(data: bytes) -> int:
    """Entries that start before an earlier entry (by start) has ended: a structural
    property of the copy."""
    subs = pysubs2.SSAFile.from_string(_parse_entries(data)[0], format_="srt")
    count, shown_until = 0, None
    for e in sorted(subs.events, key=lambda e: e.start):
        if shown_until is not None and e.start < shown_until:
            count += 1
        shown_until = e.end if shown_until is None else max(shown_until, e.end)
    return count


def _drift(factor: float) -> Callable[[list], list]:
    def change(events: list) -> list:
        for e in events:
            e.start, e.end = round(e.start * factor), round(e.end * factor)
        return events

    return change


def cases(
    data: bytes, other: bytes, seconds: float = 7200.0, wrong: bytes | None = None
) -> list[dict]:
    """(name, kind, subtitle bytes, (scale, offset) applied to the subtitle's own timing).

    ``seconds`` is the running time, for the boundary drift of 1.5 s over the whole video.
    """
    out = [{"case": "original", "kind": "positive", "data": data, "applied": (1.0, 0)}]
    for ms in (1500, -2000, 5000, -5000):
        out.append(
            {"case": f"shift {ms:+d} ms", "kind": "positive", "applied": (1.0, ms)}
            | {"data": transform_srt(data, ms).data}
        )
    rates = ((25 / 23.976, "25->23.976"), (25 / 24, "25->24"), (24 / 23.976, "24->23.976"))
    for rate, name in rates:
        out.append(
            {"case": f"frame rate {name}", "kind": "positive", "applied": (1 / rate, 0)}
            | {"data": transform_srt(data, 0, 1 / rate).data}
        )
    out.append(
        {"case": "frame rate 25->23.976 + shift +1200 ms", "kind": "positive"}
        | {"applied": (23.976 / 25, 1200), "data": transform_srt(data, 1200, 23.976 / 25).data}
    )
    negatives = {
        "unrelated subtitle": other,
        "different cut (+8 s from the middle)": _edit(data, _cut(0.5, 8000)),
        "different cut (+4 s for the last 30 %)": _edit(data, _cut(0.7, 4000)),
        "unsupported drift x1.004": _edit(data, _drift(1.004)),
        "sparse subtitle (12 entries)": _edit(
            data, lambda ev: [e for i, e in enumerate(ev) if i % max(1, len(ev) // 12) == 0]
        ),
        "forced-like (3 % of entries, one stretch)": _edit(
            data,
            lambda ev: ev[len(ev) // 3 : len(ev) // 3 + max(10, len(ev) * 3 // 100)],
        ),
    }
    out += [{"case": k, "kind": "negative", "data": v} for k, v in negatives.items()]
    boundary = {
        "cut: last 10 % +4 s": _cut(0.9, 4000),
        "cut: last 15 % +4 s": _cut(0.85, 4000),
        "block of 8 % mid-way +4 s": _move(0.46, 0.54, 4000),
        "last third 0.8 s earlier": _move(2 / 3, 1.01, -800),
        "last third 0.5 s later": _move(2 / 3, 1.01, 500),
        "first third 1.0 s earlier": _move(0.0, 1 / 3, -1000),
        "middle third 1.0 s later": _move(1 / 3, 2 / 3, 1000),
        "drift 1.5 s over the running time": _drift(1 + 1.5 / seconds),
    }
    out += [{"case": k, "kind": "boundary", "data": _edit(data, v)} for k, v in boundary.items()]
    localized = {
        "end cut: last 10 % -4 s": _shift_scene(0.9, 1.01, -4000),
        "end cut: last 15 % -4 s": _shift_scene(0.85, 1.01, -4000),
        "block 4 % beginning +4 s": _shift_scene(0.06, 0.10, 4000),
        "block 4 % beginning -4 s": _shift_scene(0.06, 0.10, -4000),
        "block 4 % middle +4 s": _shift_scene(0.48, 0.52, 4000),
        "block 4 % middle -4 s": _shift_scene(0.48, 0.52, -4000),
        "block 4 % near end +4 s": _shift_scene(0.92, 0.96, 4000),
        "block 4 % near end -4 s": _shift_scene(0.92, 0.96, -4000),
    }
    out += [{"case": k, "kind": "localized", "data": _edit(data, v)} for k, v in localized.items()]
    if wrong is not None:
        out.append({"case": "wrong episode (same series)", "kind": "negative", "data": wrong})
    return out


def speech(video: Path, work: Path) -> object:
    """The dialogue stream's speech activity, decoded once exactly as an analysis does."""
    before = video.stat()
    fd = os.open(video, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = engine.probe_media(fd)
        chosen, why = engine.choose_audio(info["audio"])
        if chosen is None:
            raise SystemExit(f"{video.name}: {why}")
        request = {
            "media_fd": fd,
            "stream": chosen["index"],
            "max_media_seconds": 6 * 3600,
            "media_seconds": info["duration"],
        }
        return worker.audio_speech(request, work)
    finally:
        os.close(fd)
        after = video.stat()
        assert (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)


def run_case(reference: object, data: bytes | None, work: Path) -> dict:
    """The worker's align and evidence steps, then the application's assessment."""
    if data is None:
        return {"error": "the copy cannot be made (it would start before 0 s)"}
    text, entries = _parse_entries(data)
    target = work / "target.srt"
    target.write_text(text, encoding="utf-8")
    output = work / "engine.srt"
    result, capture = worker.run_ffsubsync(
        work / "speech.npz", target, output, max_offset=MAX_OFFSET, ref_is_srt=False
    )
    offset, scale = result.get("offset_seconds"), result.get("framerate_scale_factor")
    if result.get("retval") or offset is None or scale is None:
        return {"error": "; ".join(capture.errors[-3:]) or "no alignment"}
    proof = worker.evidence(
        reference,
        worker._speech_from_subtitles(target, float(scale)),
        worker._speech_from_subtitles(target, 1.0),
        round(float(offset) * 100),
        int(MAX_OFFSET * 100),
        audio=True,
        section_window=round(engine.SECTION_TOLERANCE_MS / 10),
    )
    raw = {
        "mode": "audio",
        "offset_seconds": float(offset),
        "scale": float(scale),
        "score": capture.score,
        "sync_was_successful": bool(result.get("sync_was_successful")),
        "evidence": proof,
    }
    offset_ms = round(float(offset) * 1000)
    candidate = transform_srt(data, offset_ms, float(scale), samples=True)
    check = (
        engine.crosscheck(output.read_bytes(), candidate)
        if candidate.data and output.exists()
        else (None, None)
    )
    verdict = engine.assess(
        raw,
        entries=entries,
        candidate=candidate,
        offset_ms=offset_ms,
        max_offset_seconds=MAX_OFFSET,
        crosscheck_result=check,
    )
    # v1.4.0: the localized assessment, exactly as the worker and the application make it.
    measured = worker.localized(
        reference, worker.corrected_entries(target, offset_ms, float(scale))
    )
    local = local_check.assess(measured)
    return {
        "outcome": verdict.outcome,
        "reasons": verdict.reasons,
        "warnings": verdict.warnings,
        "offset_ms": offset_ms,
        "scale": float(scale),
        "agreement": verdict.agreement,
        "speech_fraction": proof["reference_speech_fraction"],
        "sections": [(s["section"], s["retained"]) for s in proof["sections"]],
        "edge_spread_seconds": (engine.edge_spread(proof["sections"]) or (None,))[0],
        "seconds": proof.get("reference_seconds"),
        "crosscheck": check[0],
        "localized": local["status"],
        "localized_sections": "".join(s["status"][0] for s in local["sections"]),
        "localized_windows": [
            local.get("windows"),
            local.get("measured"),
            local.get("disagreeing"),
        ],
        "localized_seconds": measured.get("seconds"),
        "review_tier": local_check.TIERS[local["status"]]
        if verdict.outcome == "candidate"
        else None,
    }


def error_ms(row: dict, base: dict, applied: tuple[float, int]) -> int:
    """Largest difference from the original's correction, at 5 min, mid-way and near the end."""
    scale, shift = applied
    worst = 0.0
    for t in (300_000, base["seconds"] * 500, base["seconds"] * 950):
        mine = row["scale"] * (scale * t + shift) + row["offset_ms"]
        worst = max(worst, abs(mine - (base["scale"] * t + base["offset_ms"])))
    return round(worst)


def main() -> None:
    listing, out, *only = sys.argv[1:]
    media = [line.split("\t") for line in Path(listing).read_text().splitlines() if line.strip()]
    worker._emit = lambda event: None  # no progress lines
    totals: Counter[str] = Counter()
    for n, (key, video, subtitle, *rest) in enumerate(media):
        other = Path(media[(n + 1) % len(media)][2]).read_bytes()
        wrong = Path(rest[0]).read_bytes() if rest and rest[0] else None
        work = Path(tempfile.mkdtemp(prefix="st-eval-"))
        try:
            reference = speech(Path(video), work)
            seconds = len(reference) / 100  # speech activity: 100 samples per second
            base = None
            original = Path(subtitle).read_bytes()
            for case in cases(original, other, seconds, wrong):
                if only and not case["case"].startswith(tuple(only)):
                    continue
                row = {"key": key, "case": case["case"], "kind": case["kind"]}
                if case["data"] is not None:
                    row["new_overlaps"] = overlaps(case["data"]) - overlaps(original)
                row |= run_case(reference, case["data"], work)
                if case["case"] == "original" and "error" not in row:
                    base = row
                if base and "applied" in case and "error" not in row:
                    row["error_vs_original_ms"] = error_ms(row, base, case["applied"])
                with open(out, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row) + "\n")
                if "error" in row:
                    totals["not run"] += 1
                elif case["kind"] in ("boundary", "localized"):
                    accepted = row["outcome"] in ACCEPTED
                    totals[f"boundary {'accepted' if accepted else 'rejected'}"] += 1
                else:
                    good = (row["outcome"] in ACCEPTED) == (case["kind"] == "positive")
                    totals[f"{case['kind']} {'as expected' if good else 'WRONG'}"] += 1
                print(
                    f"{key:12} {case['case']:42} {row.get('outcome', row.get('error')):12} "
                    f"{row.get('offset_ms', '')!s:>7} {row.get('error_vs_original_ms', '')!s:>5} "
                    f"{row.get('localized', '')}",
                    flush=True,
                )
        finally:
            shutil.rmtree(work, ignore_errors=True)
    print(dict(totals))


if __name__ == "__main__":
    main()
