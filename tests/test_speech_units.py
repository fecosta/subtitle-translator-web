"""Advanced Speech Verification (v1.4.1): matching rule, sampling, relation, spool."""

from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np
import pytest

from subtitle_web.engine.sync_worker import speech_profile
from subtitle_web.speech import matching, relation, sampling
from subtitle_web.speech.matching import Entry, Word
from subtitle_web.speech.runtime import SpeechError, SpeechRuntime, read_regular
from subtitle_web.speech.worker import MODEL_SHA256, WHISPER_COMMIT, Worker, whisper_args

from .sync_fixtures import srt_bytes


def words_at(text: str, start_ms: float, step: int = 300) -> list[Word]:
    return [
        Word(w, matching.norm(w), start_ms + n * step, start_ms + (n + 1) * step, None, 0.9)
        for n, w in enumerate(text.split())
    ]


# ------------------------------------------------------------------ matching


def test_norm_removes_markup_accents_and_speaker_labels() -> None:
    assert matching.norm("<i>Ação,</i> [MUSIC] (laughs) don’t!") == "acao don't"
    assert matching.norm("JOHN: Where were you?", speaker_labels=True) == "where were you"
    assert matching.norm("JOHN: Where were you?") == "john where were you"


def test_words_from_json_joins_tokens_and_uses_dtw() -> None:
    doc = {
        "transcription": [
            {
                "tokens": [
                    {"text": "[_BEG_]", "offsets": {"from": 0, "to": 0}},
                    {"text": " Hel", "offsets": {"from": 100, "to": 200}, "p": 0.8, "t_dtw": 15},
                    {"text": "lo", "offsets": {"from": 200, "to": 300}, "p": 0.6, "t_dtw": 25},
                    {"text": " there", "offsets": {"from": 300, "to": 500}, "p": 0.9, "t_dtw": -1},
                ]
            }
        ]
    }
    words = matching.words_from_json(json.dumps(doc).encode(), base_ms=10_000)
    assert [w.norm for w in words] == ["hello", "there"]
    assert words[0].time_ms == 10_150 and words[0].end_ms == 10_300
    assert words[1].dtw_ms is None and words[1].time_ms == 10_300
    with pytest.raises(matching.TranscriptError):
        matching.words_from_json(b"not json", 0)
    # A token that splits a UTF-8 character does not break reading.
    assert matching.words_from_json(
        b'{"transcription": [{"tokens": [{"text": " caf\xc3", "offsets": {"from": 0, "to": 1}}]}]}',
        0,
    )


def test_match_window_is_ordered_and_exclusive() -> None:
    entries = [
        Entry(1, 1000, 2000, "Where were you last night?"),
        Entry(2, 3000, 4000, "Where were you last night?"),
        Entry(3, 5000, 6000, "Ok"),  # too short to match
    ]
    words = words_at("where were you last night", 1200)
    product = matching.match_window(words, entries, 0, 30_000)
    research = matching.match_window(words, entries, 0, 30_000, matching.RESEARCH)
    assert len(product) == 1  # the words are evidence for one line only
    assert len(research) == 2  # the research code could reuse overlapping runs
    assert product[0].diff_s == pytest.approx(0.2)


def _window(diffs: list[float]) -> list[matching.Match]:
    entry = Entry(1, 0, 1000, "some line here")
    return [matching.Match(entry, "x", "x", 1.0, d * 1000, 0, 1) for d in diffs]


def test_rule_outcomes() -> None:
    good = [_window([0.3, 0.3, 0.2])] * 4
    assert matching.judge(good).status == matching.SUPPORTED
    assert matching.judge(good[:3]).status == matching.INSUFFICIENT  # < 4 usable
    assert matching.judge([_window([0.3])] * 6).status == matching.INSUFFICIENT  # none usable
    off = [*good[:3], _window([2.1, 2.0, 2.2])]
    verdict = matching.judge(off)
    assert verdict.status == matching.MISMATCH
    assert verdict.windows[3].inconsistent and verdict.windows[3].deviation_s >= 1.5
    # Even with too few samples for support, a deviating one is a mismatch.
    three = [good[0], good[0], _window([2.5, 2.5, 2.5])]
    assert matching.judge(three).status == matching.MISMATCH
    # The same offset everywhere is caught by the product's absolute check only.
    shifted = [_window([3.0, 3.1, 2.9])] * 4
    assert matching.judge(shifted).status == matching.MISMATCH
    assert matching.judge(shifted, matching.RESEARCH).status == matching.SUPPORTED


def test_rule_thresholds_are_the_research_ones() -> None:
    assert (matching.MIN_SIMILARITY, matching.HORIZON_MS, matching.MAX_DEVIATION_S) == (
        0.6,
        10_000,
        1.5,
    )
    assert (matching.MIN_MATCHES, matching.MIN_USABLE, matching.MIN_USABLE_SUPPORTED) == (6, 2, 4)
    assert (sampling.WINDOW_SECONDS, sampling.TARGETS) == (
        30.0,
        (0.05, 0.25, 0.50, 0.75, 0.90, 0.97),
    )


# ------------------------------------------------------------------ sampling


def test_profile_roundtrip_matches_numpy_packbits() -> None:
    rng = np.random.default_rng(3)
    speech = (rng.random(12_345) > 0.6).astype(float)
    profile = speech_profile(speech)
    decoded = sampling.decode_profile(profile)
    assert list(decoded) == [int(v) for v in speech]
    assert sampling.decode_profile(sampling.encode_profile(speech)) == decoded
    with pytest.raises(sampling.ProfileError):
        sampling.decode_profile({**profile, "zlib_b64": "!!"})
    with pytest.raises(sampling.ProfileError):
        sampling.decode_profile(None)


def test_select_windows_follows_dialogue_and_skips_the_end() -> None:
    entries = [
        Entry(n + 1, 10_000 + n * 4000, 12_000 + n * 4000, f"line {n} here") for n in range(400)
    ]
    speech = bytearray(170 * 60 * 100)
    for e in entries:
        speech[e.start_ms // 10 : e.end_ms // 10] = b"\x01" * ((e.end_ms - e.start_ms) // 10)
    windows = sampling.select_windows(entries, speech)
    assert len(windows) == 6
    assert all(w.duration_ms == 30_000 and w.qualified for w in windows)
    assert [w.start_ms for w in windows] == sorted(w.start_ms for w in windows)
    assert all(w.end_ms <= len(speech) * 10 for w in windows)
    # Media shorter than the dialogue: windows past the end are left out.
    short = sampling.select_windows(entries, speech[: 10 * 60 * 100])
    assert len(short) < 6 and all(w.end_ms <= 10 * 60 * 1000 for w in short)


# ------------------------------------------------------------------ relation


def test_relation_requires_every_cue_to_line_up() -> None:
    from subtitle_web.engine.autosync import ALLOWED_SCALES
    from subtitle_web.engine.timing import map_time

    scale = ALLOWED_SCALES[2]  # 25 fps subtitle for a 23.976 fps release
    original = relation.parse_cues(srt_bytes(scale=scale, offset=-3.2))
    candidate = [
        relation.Cue(map_time(c.start, scale, 3200), map_time(c.end, scale, 3200), "pt")
        for c in original
    ]
    found = relation.relate(original, candidate, analysis_offset_ms=3200, analysis_scale=scale)
    assert found.related and found.kind == "same_as_original"
    assert (
        found.entries[0].text == original[0].text
        and found.entries[0].start_ms == candidate[0].start
    )
    same = relation.relate(candidate, candidate, analysis_offset_ms=3200, analysis_scale=scale)
    assert same.related and same.kind == "same_as_candidate"
    # One cue timed differently is enough to refuse.
    moved = [*candidate]
    moved[10] = relation.Cue(moved[10].start + 500, moved[10].end + 500, "pt")
    refused = relation.relate(candidate, moved, analysis_offset_ms=0, analysis_scale=1.0)
    assert not refused.related and refused.first_difference is not None
    assert not refused.entries
    fewer = relation.relate(candidate[:-1], candidate, analysis_offset_ms=0, analysis_scale=1.0)
    assert not fewer.related and "cues" in fewer.reason


# --------------------------------------------------------------- spool/worker


def test_whisper_arguments_are_the_research_configuration(tmp_path: Path) -> None:
    args = whisper_args(tmp_path / "m.bin", tmp_path / "w0.wav", tmp_path / "w0", "en")
    for flag in ("-ojf", "-ng", "-nfa"):
        assert flag in args
    assert args[args.index("--dtw") + 1] == "base" and args[args.index("-l") + 1] == "en"
    assert args[args.index("-bs") + 1] == "1" and args[args.index("-bo") + 1] == "1"


def test_runtime_status_requires_a_fresh_verified_heartbeat(tmp_path: Path) -> None:
    import time

    runtime = SpeechRuntime(tmp_path / "missing")
    assert not runtime.status()["available"]
    spool = tmp_path / "spool"
    spool.mkdir()
    runtime = SpeechRuntime(spool)
    beat = {
        "version": 1,
        "time": time.time(),
        "ready": True,
        "model": {"sha256": MODEL_SHA256, "verified": True},
        "runtime": {"commit": WHISPER_COMMIT, "available": True},
    }
    (spool / "heartbeat.json").write_text(json.dumps(beat))
    assert runtime.status()["available"]
    (spool / "heartbeat.json").write_text(json.dumps({**beat, "time": time.time() - 120}))
    assert "not responding" in runtime.status()["reason"]
    (spool / "heartbeat.json").write_text(
        json.dumps({**beat, "model": {"sha256": "0" * 64, "verified": True}})
    )
    assert "checksum" in runtime.status()["reason"]


def test_spool_never_follows_links_and_resets(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    runtime = SpeechRuntime(spool)
    request = runtime.new_request()
    secret = tmp_path / "secret"
    secret.write_text("x")
    os.symlink(secret, request / "w0.json")
    with pytest.raises(OSError):
        read_regular(request / "w0.json", 100)
    with pytest.raises(SpeechError):
        runtime.read_output(request, "../w0.json")
    (request / "w0.wav").write_bytes(b"RIFF")
    runtime.submit(request, ["w0.wav"])
    assert (spool / "queue" / request.name / "request.json").exists()
    assert runtime.reset() == 1
    assert not any((spool / "queue").iterdir()) and secret.exists()


def test_worker_rejects_bad_requests_and_marks_leftovers(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    worker = Worker(spool=spool, model=tmp_path / "missing.bin")
    (spool / "work").mkdir()
    leftover = spool / "work" / ("a" * 32)
    leftover.mkdir()
    worker.prepare()
    assert json.loads((leftover / "done.json").read_text())["status"] == "failed"
    assert not worker.ready()  # no model: never runs anything
    beat = json.loads((spool / "heartbeat.json").read_text())
    assert beat["ready"] is False and beat["model"]["verified"] is False
    request = spool / "work" / ("b" * 32)
    request.mkdir()
    (request / "request.json").write_text(json.dumps({"version": 1, "language": "pt"}))
    worker.model = {"verified": True}
    worker.runtime = {"available": True}
    worker.process(request)
    done = json.loads((request / "done.json").read_text())
    assert done["status"] == "failed" and "Invalid request" in done["error"]
    # Window names are fixed, so nothing outside the request can be named.
    (request / "done.json").unlink()
    (request / "request.json").write_text(
        json.dumps({"version": 1, "language": "en", "windows": [{"file": "../x.wav"}]})
    )
    worker.process(request)
    assert json.loads((request / "done.json").read_text())["status"] == "failed"
