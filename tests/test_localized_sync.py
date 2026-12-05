"""Localized consistency (v1.4.0): the worker's 5 % windows and the application's classification.

Synthetic timelines (no media): speech is placed exactly where a seeded random
dialogue is spoken, and subtitles are that dialogue, displayed a little longer.
Localized errors keep the subtitle structurally valid (no new overlaps), so a
result can never come from a structural safeguard instead of the localized check.
"""

from __future__ import annotations

import random
from pathlib import Path

import numpy as np
import pytest

from subtitle_web.engine import localized as local_check
from subtitle_web.engine import sync_worker as worker
from subtitle_web.engine.timing import map_time


def dialogue(
    n: int = 400, *, seed: int = 4, gap: tuple[float, float] = (0.6, 4.0)
) -> list[tuple[int, int]]:
    """``n`` utterances (ms) with random lengths and pauses (no periodicity to confuse a fit)."""
    rng = random.Random(seed)
    t, out = 5000, []
    for _ in range(n):
        length = rng.randint(900, 3200)
        out.append((t, t + length))
        t += length + int(rng.uniform(*gap) * 1000)
    return out


def speech_of(spoken: list[tuple[int, int]], tail_ms: int = 20_000) -> np.ndarray:
    ref = np.zeros((spoken[-1][1] + tail_ms) // 10)
    for a, b in spoken:
        ref[a // 10 : b // 10] = 1
    return ref


def displayed(spoken: list[tuple[int, int]], linger: int = 400) -> list[tuple[int, int]]:
    """Subtitles of the dialogue: on screen a little after each line, never into the next one."""
    out = []
    for i, (a, b) in enumerate(spoken):
        limit = spoken[i + 1][0] - 80 if i + 1 < len(spoken) else b + linger
        out.append((a, min(b + linger, limit)))
    return out


def shifted(entries: list[tuple[int, int]], start: float, end: float, ms: int):
    """Entries with index in [start, end) moved by ``ms``; unmoved ones they overlap removed."""
    n = len(entries)
    moved = [(a + ms, b + ms) for i, (a, b) in enumerate(entries) if start * n <= i < end * n]
    lo, hi = min(a for a, _ in moved), max(b for _, b in moved)
    kept = [
        e
        for i, e in enumerate(entries)
        if not (start * n <= i < end * n) and (e[1] <= lo or e[0] >= hi)
    ]
    out = sorted(kept + moved)
    assert all(b[0] >= a[1] for a, b in zip(out, out[1:], strict=False)), "fixture overlaps"
    return out


def classify(ref: np.ndarray, entries: list[tuple[int, int]]) -> dict:
    return local_check.assess(worker.localized(ref, entries))


# --------------------------------------------------------------- measurement


def test_windows_and_sections_cover_the_entries_on_the_media_timeline() -> None:
    spoken = dialogue()
    entries = displayed(spoken)
    raw = worker.localized(speech_of(spoken), entries)
    assert raw["version"] == 1 and raw["entries"] == 400
    assert raw["window_entries"] == 20 and raw["step_entries"] == 10  # 5 %, overlapping by half
    windows = raw["windows"]
    assert [w["first"] for w in windows] == list(range(0, 390, 10))
    assert all(w["last"] - w["first"] + 1 == 20 for w in windows[:-1])
    # About 20 sections tile every entry exactly once, with their real media times.
    sections = raw["sections"]
    assert len(sections) == 20
    assert sections[0]["first"] == 0 and sections[-1]["last"] == 399
    assert all(b["first"] == a["last"] + 1 for a, b in zip(sections, sections[1:], strict=False))
    for s in sections:
        assert s["start_ms"] == entries[s["first"]][0]
        assert s["end_ms"] == max(e[1] for e in entries[s["first"] : s["last"] + 1])
    # Uneven distribution: sections follow the entries, not equal shares of the running time.
    lengths = [s["end_ms"] - s["start_ms"] for s in sections]
    assert max(lengths) != min(lengths)
    assert raw["seconds"] < 2


def test_short_subtitles_use_at_least_eight_entries_and_a_short_tail_joins() -> None:
    spoken = dialogue(37)
    raw = worker.localized(speech_of(spoken), displayed(spoken))
    assert raw["window_entries"] == 8 and raw["step_entries"] == 4
    assert [(s["first"], s["last"]) for s in raw["sections"]] == [
        (0, 7),
        (8, 15),
        (16, 23),
        (24, 31),
        (32, 36),
    ]
    raw = worker.localized(speech_of(spoken), displayed(spoken)[:34])  # tail of 2 < one step
    assert raw["sections"][-1] == {**raw["sections"][-1], "first": 24, "last": 33}


def test_corrected_entries_follow_the_application_transformation(tmp_path: Path) -> None:
    srt = tmp_path / "target.srt"
    srt.write_text(
        "1\n00:00:01,000 --> 00:00:02,500\nA\n\n"
        "2\n00:10:00,000 --> 00:10:03,000\nB\n\n"
        "3\n00:00:00,100 --> 00:00:00,900\nC\n",
        encoding="utf-8",
    )
    scale = 25 / 23.976
    got = worker.corrected_entries(srt, -500, scale)
    want = sorted(
        (max(0, map_time(a, scale, -500)), map_time(b, scale, -500))
        for a, b in ((1000, 2500), (600_000, 603_000), (100, 900))
    )
    assert got == want and got[0][0] == 0  # sorted by start; clamped at zero like the candidate


# ------------------------------------------------------------- classification


def test_correct_alignment_is_consistent() -> None:
    spoken = dialogue()
    result = classify(speech_of(spoken), displayed(spoken))
    assert result["status"] == "consistent", result["summary"]
    assert result["measured"] == result["windows"] and result["disagreeing"] == 0
    assert {s["status"] for s in result["sections"]} == {"consistent"}
    assert result["policy"] == local_check.POLICY_VERSION


@pytest.mark.parametrize(
    ("share", "ms"), [(0.10, 4000), (0.15, 4000), (0.10, -4000), (0.15, -4000)]
)
def test_end_cuts_are_potential_mismatches_in_the_right_place(share: float, ms: int) -> None:
    spoken = dialogue()
    entries = shifted(displayed(spoken), 1 - share, 1.01, ms)
    result = classify(speech_of(spoken), entries)
    assert result["status"] == "mismatch", result["summary"]
    flagged = [s for s in result["sections"] if s["status"] == "mismatch"]
    assert flagged and all(s["first_entry"] > 400 * (1 - share) - 25 for s in flagged)
    # The subtitle is late (+ms), so it fits the speech -ms away (and the other way round).
    assert all(s["deviation_seconds"] == pytest.approx(-ms / 1000, abs=0.5) for s in flagged)
    first = flagged[0]
    assert first["checkpoint_ms"] == first["start_ms"]
    assert "may not follow the correction" in result["summary"]
    assert all(s["status"] == "consistent" for s in result["sections"][:10])


def test_middle_shift_is_a_potential_mismatch() -> None:
    spoken = dialogue()
    result = classify(speech_of(spoken), shifted(displayed(spoken), 0.45, 0.55, 3000))
    assert result["status"] == "mismatch"
    flagged = [s["index"] for s in result["sections"] if s["status"] == "mismatch"]
    assert flagged and min(flagged) >= 9 and max(flagged) <= 12


def test_small_deviations_are_not_reported() -> None:
    """Under the 2 s floor: one correction may still fit; the global assessment judges that."""
    spoken = dialogue()
    result = classify(speech_of(spoken), shifted(displayed(spoken), 0.85, 1.01, 900))
    assert result["status"] != "mismatch"


def test_silence_alone_is_never_a_timing_error() -> None:
    spoken = dialogue()
    silent = np.zeros_like(speech_of(spoken))
    result = classify(silent, displayed(spoken))
    assert result["status"] == "insufficient"
    assert {s["status"] for s in result["sections"]} == {"insufficient"}
    # A long silent stretch (credits, music) inside otherwise good evidence: not a mismatch.
    ref = speech_of(spoken)
    ref[len(ref) // 2 : len(ref) // 2 + 6000] = 0
    assert classify(ref, displayed(spoken))["status"] != "mismatch"


def test_sparse_speech_needs_review_and_is_never_verified() -> None:
    """One line in forty heard: a window with one heard line can fit it to another line."""
    spoken = dialogue()
    ref = np.zeros_like(speech_of(spoken))
    for a, b in spoken[::40]:
        ref[a // 10 : b // 10] = 1
    result = classify(ref, displayed(spoken))
    assert result["status"] in ("insufficient", "ambiguous"), result["summary"]
    assert local_check.tier("audio", result) == local_check.INDIVIDUAL


def test_speech_heard_everywhere_is_insufficient_never_consistent() -> None:
    """Degenerate flat evidence (speech detected everywhere): no window fits any offset
    better than the others, so nothing is measured. Realistic dense dialogue is not
    this; on real media it gave *ambiguous* (research: E1), which synthetic speech
    does not reproduce."""
    spoken = dialogue(gap=(0.05, 0.2))
    ref = np.ones_like(speech_of(spoken))
    result = classify(ref, displayed(spoken))
    assert result["status"] == "insufficient"


def test_an_unmeasured_tail_cannot_hide_an_end_cut() -> None:
    """No speech detected in the last 40 %, and the last 15 % moved by 4 s: still more
    than half of the windows are measured, but those sections were never checked."""
    spoken = dialogue()
    ref = speech_of(spoken)
    ref[spoken[int(0.6 * len(spoken))][0] // 10 :] = 0
    entries = shifted(displayed(spoken), 0.85, 1.0, 4000)
    result = classify(ref, entries)
    assert result["measured"] >= 0.5 * result["windows"]
    assert result["status"] == "insufficient", result["summary"]
    assert result["unmeasured_sections"] >= 1 and "could not be checked" in result["summary"]
    assert local_check.tier("audio", result) == local_check.INDIVIDUAL
    assert result["sections"][-1]["status"] == "insufficient"


def test_entries_past_the_end_of_the_media_are_not_consistent() -> None:
    """A subtitle for a longer cut: the media ends at 70 % of its entries."""
    spoken = dialogue()
    entries = displayed(spoken)
    ref = speech_of(spoken)[: entries[int(0.7 * len(entries))][0] // 10]
    result = classify(ref, entries)
    assert result["status"] == "insufficient", result["summary"]
    assert local_check.tier("audio", result) != local_check.ORDINARY


def test_tiny_subtitles_have_no_windows_and_are_insufficient() -> None:
    spoken = dialogue(4)
    result = classify(speech_of(spoken), displayed(spoken))
    assert result["windows"] == 0 and result["status"] == "insufficient"


# ------------------------------------------------------ classification rules


def window(first: int, retained: float | None = 0.95, best: float = 0.0, usable: bool = True):
    return {
        "first": first,
        "last": first + 19,
        "start_ms": first * 3000,
        "end_ms": first * 3000 + 60_000,
        "usable": usable,
        "retained": retained,
        "best_s": best,
        "subtitle_seconds": 30.0,
        "speech_seconds": 20.0,
    }


def raw(windows: list[dict]) -> dict:
    n = windows[-1]["last"] + 1
    sections = [
        {"first": i, "last": min(n, i + 20) - 1, "start_ms": i * 3000, "end_ms": i * 3000 + 60_000}
        for i in range(0, n, 20)
    ]
    return {
        "version": 1,
        "entries": n,
        "window_entries": 20,
        "step_entries": 10,
        "search_seconds": 8.0,
        "windows": windows,
        "sections": sections,
        "seconds": 0.01,
    }


def test_isolated_disagreement_is_ambiguous_and_consecutive_is_mismatch() -> None:
    base = [window(i) for i in range(0, 390, 10)]
    one = [*base]
    one[20] = window(200, retained=0.1, best=3.5)
    result = local_check.assess(raw(one))
    assert result["status"] == "ambiguous"
    states = {s["index"]: s["status"] for s in result["sections"]}
    assert states[11] == "ambiguous" and states[1] == "consistent"
    assert result["sections"][10]["deviation_seconds"] == 3.5
    two = [*one]
    two[21] = window(210, retained=0.2, best=3.8)
    result = local_check.assess(raw(two))
    assert result["status"] == "mismatch"
    # The sections the two windows cover are mismatches, with the measured deviation.
    assert [s["index"] for s in result["sections"] if s["status"] == "mismatch"] == [11, 12]
    # A section's deviation comes from the consecutive run, not from a nearby isolated
    # window that happens to keep less of its fit.
    three = [*two]
    three[23] = window(230, retained=0.0, best=-6.0)  # isolated; also covers section 12
    result = local_check.assess(raw(three))
    by_index = {s["index"]: s for s in result["sections"]}
    assert by_index[12]["status"] == "mismatch" and by_index[12]["deviation_seconds"] > 0
    runs = [window(i) for i in range(0, 390, 10)]
    for i in (5, 6, 7):
        runs[i] = window(i * 10, retained=0.1, best=4.0)
    assert local_check.assess(raw(runs))["status"] == "mismatch"  # runs longer than two count


def test_a_disagreement_needs_both_a_lost_fit_and_a_distant_best() -> None:
    near = [window(i, retained=0.1, best=1.9) for i in range(0, 390, 10)]
    assert local_check.assess(raw(near))["status"] == "consistent"
    kept = [window(i, retained=0.35, best=5.0) for i in range(0, 390, 10)]
    assert local_check.assess(raw(kept))["status"] == "consistent"


def test_insufficient_when_fewer_than_half_are_measured_but_mismatch_is_never_hidden() -> None:
    sparse = [window(i, usable=i < 150) for i in range(0, 390, 10)]
    result = local_check.assess(raw(sparse))
    assert result["status"] == "insufficient"
    assert result["measured"] == 15 and result["windows"] == 39
    assert "15 of 39" in result["summary"]
    unmeasured = [window(i, retained=None) for i in range(0, 390, 10)]
    assert local_check.assess(raw(unmeasured))["status"] == "insufficient"
    # Two disagreeing windows are reported even when most others could not be measured.
    sparse[3] = window(30, retained=0.0, best=-4.0)
    sparse[4] = window(40, retained=0.0, best=-4.0)
    assert local_check.assess(raw(sparse))["status"] == "mismatch"


def test_not_evaluated_and_failed_assessments() -> None:
    for value in (None, {}, {"version": 1, "error": "MemoryError: x"}, {"version": 9}):
        result = local_check.assess(value)
        assert result["status"] == "not_evaluated" and result["sections"] == []
    assert local_check.assess({"version": 1, "windows": [], "sections": []})["status"] == (
        "insufficient"
    )
    # A stored record the policy does not recognize fails closed.
    ok = local_check.assess(raw([window(i) for i in range(0, 390, 10)]))
    unknown = {**ok, "status": "verified"}
    assert local_check.current("audio", unknown)["status"] == "not_evaluated"
    assert local_check.tier("audio", unknown) == local_check.BLOCKED


def test_policy_tiers_and_older_analyses() -> None:
    ok = local_check.assess(raw([window(i) for i in range(0, 390, 10)]))
    assert local_check.tier("audio", ok) == local_check.ORDINARY
    for status, expected in (
        ("ambiguous", local_check.INDIVIDUAL),
        ("insufficient", local_check.INDIVIDUAL),
        ("mismatch", local_check.BLOCKED),
        ("not_evaluated", local_check.BLOCKED),
    ):
        assert local_check.tier("audio", {**ok, "status": status}) == expected
    # Reference subtitles keep their v1.3 behaviour; the policy is audio only.
    assert local_check.tier("subtitle", None) == local_check.ORDINARY
    assert local_check.tier("embedded", None) == local_check.ORDINARY
    assert local_check.current("subtitle", ok) is None
    # Audio analyses made before v1.4.0, or under another policy, need a fresh analysis.
    old = local_check.current("audio", None)
    assert old["status"] == "not_evaluated" and "before localized verification" in old["summary"]
    assert local_check.tier("audio", None) == local_check.BLOCKED
    assert local_check.tier("audio", {**ok, "policy": 0}) == local_check.BLOCKED
