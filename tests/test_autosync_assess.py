"""Auto Sync quality assessment (v1.3.1): method-specific rules on measured evidence.

The evidence dictionaries below have the shape the analysis worker reports.
Their values are modelled on the real-media evaluation in docs/auto-sync.md
(a 136-minute film: 8.5 % of the audio detected as speech, subtitles shown for
a third of the running time), with no real media or subtitle content.
"""

from __future__ import annotations

from typing import Any

import pytest

from subtitle_web.engine import autosync as engine
from subtitle_web.engine.timing import transform_srt

from .sync_fixtures import srt_bytes

TARGET = srt_bytes()


def section(name: str, *, retained: float | None = 1.0, best: float = 0.11) -> dict[str, Any]:
    return {
        "section": name,
        "subtitle_seconds": 930.0,
        "speech_seconds": 180.0,
        "chance_seconds": 79.0,
        "best_offset_seconds": best,
        "speech_seconds_at_best": 180.0,
        "near_speech_seconds": 180.0,
        "retained": retained,
    }


def film_evidence(**changes: Any) -> dict[str, Any]:
    """A correct alignment on a real film: little speech detected, long display time."""
    ev = {
        "aligner_offset_samples": 11,
        "peak_margin": 1.91,
        "overlap_after": 0.1936,
        "overlap_before": 0.1924,
        "reference_speech_fraction": 0.0847,
        "reference_speech_seconds": 692.6,
        "reference_seconds": 8177.2,
        "subtitle_seconds": 2792.0,
        "subtitle_seconds_in_range": 2792.0,
        "overlap_seconds": 540.5,
        "overlap_seconds_before": 537.2,
        "sections": [section("beginning"), section("middle"), section("end")],
    }
    ev.update(changes)
    return ev


def judge(ev: dict[str, Any], *, mode: str = "audio", offset_ms: int = 110, **raw: Any):
    body = {
        "mode": mode,
        "offset_seconds": offset_ms / 1000,
        "scale": 1.0,
        "score": 304356.0,
        "sync_was_successful": True,
        "evidence": ev,
        **raw,
    }
    candidate = transform_srt(TARGET, offset_ms, 1.0, samples=True)
    return engine.assess(
        body,
        entries=candidate.entries,
        candidate=candidate,
        offset_ms=offset_ms,
        max_offset_seconds=60,
    )


def test_real_film_alignment_is_a_candidate_now_and_was_rejected_by_v130() -> None:
    ev = film_evidence()
    verdict = judge(ev)
    assert verdict.outcome == "candidate", verdict.reasons
    assert verdict.applicable
    assert verdict.agreement == pytest.approx(0.66, abs=0.01)
    # The v1.3.0 rules on the same measurements: "barely above chance", "ambiguous".
    found: dict[str, list[str]] = {key: [] for key in engine.OUTCOMES}
    old = engine._assess_overlap_and_peak({"mode": "audio"}, ev, found)
    assert old == pytest.approx(0.12, abs=0.01)
    assert found["low_quality"] and found["ambiguous"]


def test_agreement_is_unchanged_when_speech_covers_the_subtitles() -> None:
    """With at least as much speech as subtitle time, the v1.3.0 formula is the same."""
    ev = film_evidence(
        reference_speech_seconds=4000.0,
        reference_speech_fraction=4000.0 / 8177.2,
        overlap_seconds=2500.0,
        overlap_after=2500.0 / 2792.0,
    )
    _share, agreement = engine.audio_agreement(ev)
    density = ev["reference_speech_fraction"]
    assert agreement == pytest.approx((ev["overlap_after"] - density) / (1 - density), abs=1e-3)


def test_peak_margin_alone_does_not_reject_an_audio_alignment() -> None:
    """Display time after speech flattens the peak; the sections are checked instead."""
    assert judge(film_evidence(peak_margin=1.2)).outcome == "candidate"


def test_overlap_at_chance_is_low_quality() -> None:
    expected = 2792.0 * 692.6 / 8177.2  # what unrelated timing overlaps by chance
    verdict = judge(film_evidence(overlap_seconds=round(expected + 20, 1)))
    assert verdict.outcome == "low_quality"
    assert any("barely above what unrelated timing gives by chance" in r for r in verdict.reasons)
    assert not verdict.applicable


def test_little_of_the_detected_speech_under_the_subtitles_is_low_quality() -> None:
    verdict = judge(film_evidence(overlap_seconds=300.0))
    assert verdict.outcome == "low_quality"
    assert "Only 43% of the detected speech falls within the corrected subtitle time" in (
        verdict.reasons
    )


def test_a_section_that_fits_clearly_better_elsewhere_is_ambiguous() -> None:
    """A different cut: the end fits 4 s earlier, so one correction does not fit it all."""
    parts = [section("beginning"), section("middle"), section("end", retained=0.3, best=-3.9)]
    verdict = judge(film_evidence(sections=parts))
    assert verdict.outcome == "ambiguous"
    assert verdict.reasons == [
        "The end of the subtitle fits clearly better 4.01 s earlier than the proposed "
        "correction (the correction keeps 30% of that fit), so one correction does not fit "
        "the whole subtitle"
    ]
    assert not verdict.applicable


def test_a_nearly_equal_fit_elsewhere_does_not_count_against_the_correction() -> None:
    """Flat tops (subtitles shown after the speech) keep almost all of the best fit."""
    parts = [section("beginning"), section("middle", retained=0.95, best=-0.7), section("end")]
    assert judge(film_evidence(sections=parts)).outcome == "candidate"


def test_a_section_without_detected_speech_is_insufficient() -> None:
    parts = [section("beginning"), section("middle"), section("end", retained=None)]
    verdict = judge(film_evidence(sections=parts))
    assert verdict.outcome == "insufficient"
    assert "The end of the subtitle has too little detected speech under it" in verdict.reasons[0]


def test_sections_that_could_not_be_measured_are_insufficient() -> None:
    assert judge(film_evidence(sections=[])).outcome == "insufficient"


def test_small_audio_correction_asks_for_a_playback_check() -> None:
    """A deliberate lead-in (subtitle before the speech) looks like a small correction."""
    small = judge(film_evidence())  # 110 ms
    assert small.outcome == "candidate"
    assert any("small correction (110 ms)" in w for w in small.warnings)
    large = judge(film_evidence(aligner_offset_samples=-99), offset_ms=-990)
    assert large.outcome == "candidate" and not large.warnings
    reference = {
        "aligner_offset_samples": 11,
        "peak_margin": 2.6,
        "overlap_after": 1.0,
        "reference_speech_fraction": 0.35,
        "subtitle_seconds": 2792.0,
    }
    assert not judge(reference, mode="subtitle").warnings  # reference subtitles: unchanged


def test_already_synchronized_audio_alignment() -> None:
    verdict = judge(film_evidence(aligner_offset_samples=4), offset_ms=40)
    assert verdict.outcome == "in_sync"
    assert not verdict.applicable


def test_worst_finding_still_wins_for_audio() -> None:
    at_limit = judge(film_evidence(aligner_offset_samples=5996), offset_ms=59_960)
    assert at_limit.outcome == "low_quality"
    assert any("search limit" in r for r in at_limit.reasons)
    mismatch = judge(film_evidence(aligner_offset_samples=50))
    assert mismatch.outcome == "failed"
    unsuccessful = judge(film_evidence(), sync_was_successful=False, score=-5.0)
    assert unsuccessful.outcome == "low_quality"


def test_reference_subtitles_keep_the_v130_rules() -> None:
    """Same measurements, reference-subtitle method: peak margin and plain agreement apply."""
    verdict = judge(film_evidence(), mode="subtitle")
    assert verdict.outcome == "low_quality"
    assert any("chance-corrected agreement 0.12" in r for r in verdict.reasons)
    assert any("peak margin 1.91" in r for r in verdict.reasons)
    good = {
        "aligner_offset_samples": 11,
        "peak_margin": 2.6,
        "overlap_after": 1.0,
        "reference_speech_fraction": 0.35,
        "subtitle_seconds": 2792.0,
    }
    assert judge(good, mode="subtitle").outcome == "candidate"
    assert judge(dict(good, peak_margin=1.9), mode="subtitle").outcome == "ambiguous"


def test_audio_analyses_recorded_by_v130_keep_their_rules() -> None:
    """Evidence without the v1.3.1 fields (an older analysis) is judged as before."""
    ev = film_evidence()
    for key in ("overlap_seconds", "subtitle_seconds_in_range", "sections"):
        ev.pop(key)
    assert judge(ev).outcome == "low_quality"
