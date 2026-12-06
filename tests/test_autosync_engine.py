"""Auto Sync engine: real FFsubsync, WebRTC VAD and ffmpeg on synthetic fixtures.

Accuracy is measured against the exact timing of the committed recording:
every analysis's correction is applied with the application's own
``transform_srt`` and compared with the true start of the first, middle and
last entries.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from subtitle_web.engine import autosync as engine
from subtitle_web.engine import localized as local_check
from subtitle_web.engine.timing import decode_for_parsing, transform_srt

from .sync_fixtures import (
    dialogue,
    make_sparse_video,
    make_video,
    sparse_entries,
    srt_bytes,
    unrelated_entries,
)

pytestmark = pytest.mark.ffmpeg

AUDIO_TOLERANCE_MS = 100  # requirement: 250 ms; measured: 10 ms
# Sparse speech with real display tails: the fit is flat on the early side by up
# to the tail, so the requirement itself is the bound (measured: 10-130 ms).
SPARSE_TOLERANCE_MS = 250
REFERENCE_TOLERANCE_MS = 20  # requirement: 100 ms; measured: 0 ms
NTSC_FILM = 24000 / 1001  # the "23.976" frame rate


@pytest.fixture(scope="module")
def videos(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("sync-media")
    return {
        "plain": make_video(root / "plain.mkv"),
        "delayed": make_video(root / "delayed.mkv", audio_delay=2.0),
        "music": make_video(root / "music.mkv", music_bed=True),
        "silent": make_video(root / "silent.mkv", silent=True),
        "embedded": make_video(root / "embedded.mkv", embedded_srt=srt_bytes()),
        "mp4": make_video(root / "plain.mp4", container="mp4"),
    }


def analyze(
    tmp_path: Path,
    target: bytes,
    *,
    video: Path | None = None,
    mode: str = "audio",
    reference: bytes | None = None,
    stream: int = 0,
    timeout: float = 300,
    **request: Any,
) -> tuple[dict[str, Any], engine.Assessment, Any]:
    """Run one analysis exactly as the service does and classify it."""
    work = tmp_path / f"work-{time.monotonic_ns()}"
    work.mkdir(mode=0o700)
    text, _encoding = decode_for_parsing(target)
    (work / "target.srt").write_text(text, encoding="utf-8")
    body: dict[str, Any] = {
        "mode": mode,
        "target": "target.srt",
        "max_offset_seconds": 60,
        "max_media_seconds": 14400,
        "memory_mb": 1024,
        "max_file_mb": 64,
        "nice": 10,
        "min_reference_seconds": 30,
        "section_window_seconds": engine.SECTION_TOLERANCE_MS / 1000,
        **request,
    }
    fds: tuple[int, ...] = ()
    if mode == "subtitle":
        assert reference is not None
        (work / "reference.srt").write_bytes(reference)
        body["reference"] = "reference.srt"
    else:
        assert video is not None
        fd, _st = engine.open_media(video.parent, video.name)
        fds = (fd,)
        body.update(media_fd=fd, stream=stream)
        if mode == "embedded":
            body["reference"] = "reference.srt"
    try:
        raw = engine.run_engine(body, work_dir=work, timeout=timeout, pass_fds=fds)
    finally:
        for fd in fds:
            os.close(fd)
    offset_ms = round(raw["offset_seconds"] * 1000)
    candidate = transform_srt(target, offset_ms, raw["scale"], samples=True)
    check = engine.crosscheck((work / "engine.srt").read_bytes(), candidate)
    verdict = engine.assess(
        raw,
        entries=candidate.entries,
        candidate=candidate,
        offset_ms=offset_ms,
        max_offset_seconds=60,
        crosscheck_result=check,
    )
    return raw, verdict, candidate


def residual_ms(candidate: Any, shift: float = 0.0) -> int:
    """Largest error of the corrected sample entries against the true timing."""
    truth = dialogue()
    assert candidate.entries == len(truth)
    return max(
        abs(s.adjusted_start - round((truth[s.index - 1][0] + shift) * 1000))
        for s in candidate.samples
    )


@pytest.mark.parametrize(
    ("scale", "offset"),
    [
        (1.0, -1.5),  # subtitle late by 1.5 s
        (1.0, 2.0),  # subtitle early by 2 s
        (1.0, -5.0),
        (25 / NTSC_FILM, 0.0),  # PAL 25 fps subtitle on a 23.976 fps video
        (NTSC_FILM / 25, 0.0),
        (24 / NTSC_FILM, 0.0),
        (25 / 24, 0.0),
        (25 / NTSC_FILM, -3.2),  # drift and offset combined
    ],
)
def test_audio_reference_corrects_offset_and_drift(
    tmp_path: Path, videos: dict[str, Path], scale: float, offset: float
) -> None:
    raw, verdict, candidate = analyze(
        tmp_path, srt_bytes(scale=scale, offset=offset), video=videos["plain"]
    )
    assert verdict.outcome == "candidate", verdict.reasons
    # FFsubsync uses the nominal 23.976; true NTSC film is 24000/1001 (1 ppm apart).
    assert raw["scale"] == pytest.approx(scale, rel=1e-5)
    assert residual_ms(candidate) <= AUDIO_TOLERANCE_MS
    assert raw["vad"] == "webrtc"
    assert raw["engine_version"] == "0.5.1"
    assert raw["score"] > 0 and raw["sync_was_successful"]
    assert verdict.agreement is not None and verdict.agreement > 0.7
    assert set(verdict.displacement_ms) == {"beginning", "middle", "end"}


def test_subtitle_reference_is_exact(tmp_path: Path) -> None:
    raw, verdict, candidate = analyze(
        tmp_path,
        srt_bytes(scale=25 / NTSC_FILM, offset=-3.2),
        mode="subtitle",
        reference=srt_bytes(),
    )
    assert verdict.outcome == "candidate", verdict.reasons
    assert residual_ms(candidate) <= REFERENCE_TOLERANCE_MS
    assert raw["vad"] is None


def test_cues_longer_than_ten_seconds_keep_their_end(tmp_path: Path) -> None:
    # FFsubsync caps cues at 10 s in its own output; that is not a disagreement.
    entries = list(dialogue())
    start, _end, text = entries[10]
    entries[10] = (start, start + 14.0, text)  # a long lyric or narration cue
    raw, verdict, candidate = analyze(
        tmp_path, srt_bytes(entries, offset=-2.0), mode="subtitle", reference=srt_bytes()
    )
    assert verdict.outcome == "candidate", verdict.reasons
    assert candidate is not None and candidate.data is not None
    ends = re.findall(rb"--> (\d\d):(\d\d):(\d\d),(\d\d\d)", candidate.data)
    h, m, sec, ms = (int(x) for x in ends[10])
    assert abs((h * 3600 + m * 60 + sec + ms / 1000) - (start + 14.0)) < 0.01  # uncapped


def test_entries_pushed_before_zero_are_explained_for_auto_sync() -> None:
    # A correction that would move whole entries before 00:00:00 is never applied.
    data = srt_bytes(dialogue())
    candidate = transform_srt(data, -10_000, 1.0, samples=True)
    assert candidate.before_zero and not candidate.ok
    raw = {"scale": 1.0, "score": 100.0, "sync_was_successful": True, "evidence": {}}
    verdict = engine.assess(
        raw, entries=37, candidate=candidate, offset_ms=-10_000, max_offset_seconds=60.0
    )
    assert verdict.outcome != "candidate"  # all findings are listed; the worst one wins
    assert any("before the start of the video" in r for r in verdict.reasons)
    assert not any("smaller negative offset" in r for r in verdict.reasons)


def test_embedded_text_track_reference(tmp_path: Path, videos: dict[str, Path]) -> None:
    raw, verdict, candidate = analyze(
        tmp_path,
        srt_bytes(offset=4.0),
        video=videos["embedded"],
        mode="embedded",
        stream=0,
    )
    assert verdict.outcome == "candidate", verdict.reasons
    assert residual_ms(candidate) <= REFERENCE_TOLERANCE_MS


def test_music_bed_and_mp4_container(tmp_path: Path, videos: dict[str, Path]) -> None:
    for video in (videos["music"], videos["mp4"]):
        _raw, verdict, candidate = analyze(
            tmp_path, srt_bytes(scale=25 / NTSC_FILM, offset=-3.2), video=video
        )
        assert verdict.outcome == "candidate", verdict.reasons
        assert residual_ms(candidate) <= AUDIO_TOLERANCE_MS


def test_delayed_audio_stream_keeps_its_place_on_the_timeline(
    tmp_path: Path, videos: dict[str, Path]
) -> None:
    """The audio starts 2 s into the video: speech is at T + 2 on the video timeline."""
    raw, verdict, candidate = analyze(tmp_path, srt_bytes(offset=0.5), video=videos["delayed"])
    assert verdict.outcome == "candidate", verdict.reasons
    assert raw["offset_seconds"] == pytest.approx(2.5, abs=0.05)
    assert residual_ms(candidate, shift=2.0) <= AUDIO_TOLERANCE_MS


def test_formatting_encoding_and_line_endings_survive(
    tmp_path: Path, videos: dict[str, Path]
) -> None:
    target = srt_bytes(offset=-1.5, crlf=True, styled=True, encoding="cp1252")
    _raw, verdict, candidate = analyze(tmp_path, target, video=videos["plain"])
    assert verdict.outcome == "candidate", verdict.reasons
    data = candidate.data
    assert data.count(b"\r\n") == target.count(b"\r\n")
    assert b"<i>" in data and b'<font color="#ffff00">' in data
    assert "Ação".encode("cp1252") in data
    original_lines = [line for line in target.split(b"\r\n") if b"-->" not in line]
    result_lines = [line for line in data.split(b"\r\n") if b"-->" not in line]
    assert original_lines == result_lines  # only timing lines changed


def test_already_synchronized_subtitle(tmp_path: Path, videos: dict[str, Path]) -> None:
    _raw, verdict, _candidate = analyze(tmp_path, srt_bytes(), video=videos["plain"])
    assert verdict.outcome == "in_sync", verdict.reasons
    assert not verdict.applicable


@pytest.mark.parametrize("mode", ["audio", "subtitle"])
def test_unrelated_subtitle_is_never_a_candidate(
    tmp_path: Path, videos: dict[str, Path], mode: str
) -> None:
    target = srt_bytes(unrelated_entries())
    if mode == "audio":
        _raw, verdict, _c = analyze(tmp_path, target, video=videos["plain"])
    else:
        _raw, verdict, _c = analyze(tmp_path, target, mode="subtitle", reference=srt_bytes())
    assert verdict.outcome in ("low_quality", "ambiguous"), verdict.reasons
    assert verdict.reasons


# ---- v1.3.1: real-media-like sparse speech (docs/auto-sync.md, "Real-media evaluation")


@pytest.fixture(scope="module")
def sparse(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("sync-sparse")
    return {
        # Dialogue only in the centre channel, a louder music bed and noise in the others.
        "surround": make_sparse_video(root / "surround.mkv", layout="5.1", bed=0.2, noise=0.05),
        # One channel: the bed under the dialogue (background music).
        "music": make_sparse_video(root / "music.mkv", layout="mono", bed=0.08, noise=0.02),
    }


def sparse_residual_ms(candidate: Any) -> int:
    """Largest error of the corrected sample entries against the sparse fixture's true timing."""
    truth = sparse_entries()
    assert candidate.entries == len(truth)
    return max(
        abs(s.adjusted_start - round(truth[s.index - 1][0] * 1000)) for s in candidate.samples
    )


def v130_findings(raw: dict[str, Any]) -> dict[str, list[str]]:
    """What the v1.3.0 rules (overlap of subtitle time, peak margin) would have found."""
    found: dict[str, list[str]] = {key: [] for key in engine.OUTCOMES}
    engine._assess_overlap_and_peak(raw, raw["evidence"], found)
    return {key: reasons for key, reasons in found.items() if reasons}


@pytest.mark.parametrize(
    ("scale", "offset", "outcome"),
    [
        (1.0, 0.0, "in_sync"),
        (1.0, -2.5, "candidate"),  # subtitle late by 2.5 s
        (25 / NTSC_FILM, 1.0, "candidate"),  # PAL subtitle, also early by 1 s
    ],
)
def test_sparse_surround_speech_with_display_tails(
    tmp_path: Path, sparse: dict[str, Path], scale: float, offset: float, outcome: str
) -> None:
    """The real-film failure of v1.3.0: little detected speech, subtitles shown longer than it."""
    target = srt_bytes(sparse_entries(), scale=scale, offset=offset)
    raw, verdict, candidate = analyze(tmp_path, target, video=sparse["surround"])
    ev = raw["evidence"]
    # Detected speech is short of the subtitle time, as on real films ...
    assert ev["reference_speech_fraction"] < 0.2
    assert ev["reference_speech_seconds"] < 0.6 * ev["subtitle_seconds"]
    # ... which v1.3.0 judged as a poor alignment ...
    assert set(v130_findings(raw)) & {"low_quality", "ambiguous"}
    # ... although the correction is right and every section confirms it.
    assert verdict.outcome == outcome, verdict.reasons
    assert raw["scale"] == pytest.approx(scale, rel=1e-5)
    assert sparse_residual_ms(candidate) <= SPARSE_TOLERANCE_MS
    assert verdict.agreement is not None and verdict.agreement >= 0.9
    assert [s["section"] for s in ev["sections"]] == ["beginning", "middle", "end"]
    assert all(s["retained"] >= engine.MIN_SECTION_RETAINED for s in ev["sections"])
    spread = engine.edge_spread(ev["sections"])
    assert spread is not None and spread[0] * 1000 <= engine.MAX_EDGE_SPREAD_MS / 2


def _move(entries: list, start: float, end: float, seconds: float) -> list:
    """Entries whose index lies in [start, end) of the subtitle move by ``seconds``."""
    n = len(entries)
    return [
        (s + seconds, e + seconds, t) if start * n <= i < end * n else (s, e, t)
        for i, (s, e, t) in enumerate(entries)
    ]


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda entries: _move(entries, 2 / 3, 1.01, -0.8), id="end third 0.8 s early"),
        pytest.param(lambda entries: _move(entries, 0.0, 1 / 3, -1.0), id="first third 1 s early"),
        pytest.param(
            lambda entries: [(s * 1.004, e * 1.004, t) for s, e, t in entries], id="drift x1.004"
        ),
    ],
)
def test_sparse_speech_part_off_by_a_second_is_not_a_candidate(
    tmp_path: Path, sparse: dict[str, Path], change: Any
) -> None:
    """Within each third's display-time plateau, but not where the other thirds start.

    The first v1.3.1 check (each third keeps its best fit near the correction)
    accepted these: subtitles shown after the speech make that fit about a
    second wide. The thirds' onset edges are about a second apart instead.
    """
    target = srt_bytes(change(sparse_entries()), offset=-2.5)
    raw, verdict, _c = analyze(tmp_path, target, video=sparse["surround"])
    assert verdict.outcome == "ambiguous", verdict.reasons
    assert any("line up with the speech" in r for r in verdict.reasons)
    spread = engine.edge_spread(raw["evidence"]["sections"])
    assert spread is not None and spread[0] >= 0.5


@pytest.mark.parametrize(("offset", "outcome"), [(0.0, "in_sync"), (-2.5, "candidate")])
def test_sparse_speech_under_background_music(
    tmp_path: Path, sparse: dict[str, Path], offset: float, outcome: str
) -> None:
    raw, verdict, candidate = analyze(
        tmp_path, srt_bytes(sparse_entries(), offset=offset), video=sparse["music"]
    )
    assert verdict.outcome == outcome, verdict.reasons
    assert sparse_residual_ms(candidate) <= SPARSE_TOLERANCE_MS


def test_sparse_speech_unrelated_subtitle_is_rejected(
    tmp_path: Path, sparse: dict[str, Path]
) -> None:
    unrelated = [(s + 1.0, e + 1.0, t) for s, e, t in unrelated_entries(seed=5)]
    unrelated += [(s + 200.0, e + 200.0, t) for s, e, t in unrelated_entries(seed=6)]
    _raw, verdict, _c = analyze(tmp_path, srt_bytes(unrelated), video=sparse["surround"])
    assert verdict.outcome == "low_quality", verdict.reasons
    assert not verdict.applicable


def test_sparse_speech_different_cut_is_not_a_candidate(
    tmp_path: Path, sparse: dict[str, Path]
) -> None:
    """A release with 4 s more footage in its last third: no single correction fits."""
    entries = sparse_entries()
    cut = entries[2 * len(entries) // 3][0]
    moved = [(s + 4.0, e + 4.0, t) if s >= cut else (s, e, t) for s, e, t in entries]
    raw, verdict, _c = analyze(tmp_path, srt_bytes(moved), video=sparse["surround"])
    assert verdict.outcome == "ambiguous", verdict.reasons
    assert any("The end of the subtitle fits clearly better" in r for r in verdict.reasons)
    end = raw["evidence"]["sections"][-1]
    assert end["retained"] < engine.MIN_SECTION_RETAINED
    assert abs(end["best_offset_seconds"] - raw["offset_seconds"] + 4.0) < 1.5


def test_silent_audio_is_insufficient(tmp_path: Path, videos: dict[str, Path]) -> None:
    with pytest.raises(engine.EngineError) as caught:
        analyze(tmp_path, srt_bytes(offset=-1.5), video=videos["silent"])
    assert caught.value.outcome == "insufficient"
    assert "speech" in str(caught.value)


def test_missing_audio_stream_fails_cleanly(tmp_path: Path, videos: dict[str, Path]) -> None:
    with pytest.raises(engine.EngineError) as caught:
        analyze(tmp_path, srt_bytes(), video=videos["plain"], stream=3)
    assert caught.value.outcome == "failed"


def test_audio_of_unknown_length_is_never_truncated_silently(
    tmp_path: Path, videos: dict[str, Path]
) -> None:
    # No duration from ffprobe (media_seconds absent) and a 3-minute clip over a 1-minute cap.
    with pytest.raises(engine.EngineError) as caught:
        analyze(tmp_path, srt_bytes(), video=videos["plain"], max_media_seconds=60)
    assert caught.value.outcome == "unsupported"
    assert "longer than the 1-minute limit" in str(caught.value)
    # A known duration was checked beforehand, so the cap only bounds the read.
    _raw, verdict, _c = analyze(
        tmp_path, srt_bytes(offset=-1.5), video=videos["plain"], media_seconds=180.0
    )
    assert verdict.outcome == "candidate", verdict.reasons


def test_timeout_kills_the_analysis(tmp_path: Path, videos: dict[str, Path]) -> None:
    with pytest.raises(engine.EngineError) as caught:
        analyze(tmp_path, srt_bytes(offset=-1.5), video=videos["plain"], timeout=0.3)
    assert caught.value.kind == "timeout"
    _assert_no_children()


def test_cancellation_kills_the_process_group(tmp_path: Path, videos: dict[str, Path]) -> None:
    work = tmp_path / "cancel"
    work.mkdir(mode=0o700)
    (work / "target.srt").write_bytes(srt_bytes())
    fd, _st = engine.open_media(videos["plain"].parent, videos["plain"].name)
    started = time.monotonic()
    seen: list[dict[str, Any]] = []
    try:
        with pytest.raises(engine.EngineStopped):
            engine.run_engine(
                {
                    "mode": "audio",
                    "target": "target.srt",
                    "media_fd": fd,
                    "stream": 0,
                    "max_offset_seconds": 60,
                    "max_media_seconds": 14400,
                    "memory_mb": 1024,
                    "max_file_mb": 64,
                },
                work_dir=work,
                timeout=300,
                pass_fds=(fd,),
                should_stop=lambda: bool(seen),
                on_event=seen.append,
            )
    finally:
        os.close(fd)
    assert time.monotonic() - started < 30
    _assert_no_children()


def _assert_no_children() -> None:
    """No analysis process (Python worker or ffmpeg) outlives a stop."""
    time.sleep(0.2)
    out = subprocess.run(
        ["ps", "-o", "pid=,args=", "--ppid", str(os.getpid())],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    assert "sync_worker" not in out and "ffmpeg" not in out, out


def test_child_environment_carries_no_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("ST_OPENSUBTITLES_PASSWORD", "nope")
    env = engine._child_env(Path("/tmp/x"))
    assert "OPENAI_API_KEY" not in env and "ST_OPENSUBTITLES_PASSWORD" not in env
    assert env["OMP_NUM_THREADS"] == "1" and env["HOME"] == "/tmp/x"


@pytest.mark.parametrize(
    "bad",
    [
        {"target": "../etc/passwd"},
        {"target": "/etc/passwd"},
        {"mode": "shell"},
        {"reference": "../../x.srt", "mode": "subtitle"},
        {"protocol": 99},
    ],
)
def test_worker_rejects_unsafe_requests(tmp_path: Path, bad: dict[str, Any]) -> None:
    work = tmp_path / "w"
    work.mkdir(mode=0o700)
    (work / "target.srt").write_bytes(srt_bytes())
    request = {
        "mode": "subtitle",
        "target": "target.srt",
        "reference": "target.srt",
        "max_offset_seconds": 60,
        "max_media_seconds": 100,
        "memory_mb": 1024,
        "max_file_mb": 64,
        **bad,
    }
    if bad.get("protocol"):
        # The adapter always sends its own protocol version: talk to the worker directly.
        import json
        import sys

        proc = subprocess.run(
            [sys.executable, "-m", engine.WORKER_MODULE],
            input=json.dumps({**request, "work_dir": str(work)}),
            capture_output=True,
            text=True,
            env=engine._child_env(work),
            check=False,
            timeout=60,
        )
        assert '"event":"error"' in proc.stdout
        return
    with pytest.raises(engine.EngineError) as caught:
        engine.run_engine(request, work_dir=work, timeout=60)
    assert caught.value.kind == "invalid_request"


def test_media_is_opened_without_following_symlinks(
    tmp_path: Path, videos: dict[str, Path]
) -> None:
    root = tmp_path / "lib"
    (root / "Movie").mkdir(parents=True)
    os.symlink(videos["plain"], root / "Movie" / "link.mkv")
    os.symlink(videos["plain"].parent, root / "linked-dir")
    from subtitle_web.paths import PathRejected

    with pytest.raises(PathRejected):
        engine.open_media(root, "Movie/link.mkv")
    with pytest.raises(PathRejected):
        engine.open_media(root, "linked-dir/plain.mkv")
    with pytest.raises(PathRejected):
        engine.open_media(root, "../plain.mkv")
    fifo = root / "Movie" / "pipe.mkv"
    os.mkfifo(fifo)
    with pytest.raises(PathRejected):
        engine.open_media(root, "Movie/pipe.mkv")


def test_probe_reports_audio_streams_and_dispositions(tmp_path: Path) -> None:
    video = make_video(
        tmp_path / "multi.mkv", commentary_track=True, second_dialogue=True, default_audio=0
    )
    fd, _st = engine.open_media(video.parent, video.name)
    try:
        info = engine.probe_media(fd)
    finally:
        os.close(fd)
    assert "matroska" in info["format"] and engine.format_allowed(info["format"])
    assert info["duration"] == pytest.approx(180, abs=1)
    audio = info["audio"]
    assert [a["index"] for a in audio] == [0, 1, 2]
    assert audio[1]["commentary"] and not audio[0]["commentary"]
    assert audio[2]["language"] == "por"
    chosen, why = engine.choose_audio(audio)
    assert chosen is not None and chosen["index"] == 0 and why is None
    # Without a single default, two dialogue tracks must be chosen by a person.
    no_default = [{**a, "default": False} for a in audio]
    chosen, why = engine.choose_audio(no_default)
    assert chosen is None and "choose one" in why


@pytest.mark.parametrize(
    "title, expected",
    [
        ("Director's Commentary", True),
        ("Comentários do diretor", True),
        ("Comentario", True),
        ("Audiodescrição", True),
        ("Audio Description", True),
        ("English AD", True),
        ("Director's Cut 5.1", False),
        ("Português 5.1", False),
        ("Dolby Digital Stereo", False),
        ("Headroom", False),
        ("", False),
    ],
)
def test_commentary_and_description_titles(title: str, expected: bool) -> None:
    assert engine.descriptive_title(title) is expected


def test_embedded_reference_stream_is_reidentified() -> None:
    listed = {"index": 0, "stream_index": 2, "tag": "eng", "codec": "subrip"}
    probed = {"index": 0, "stream_index": 2, "tag": "eng", "codec": "subrip", "forced": False}
    assert engine.same_subtitle_stream(probed, listed)
    assert engine.same_subtitle_stream(probed, {"index": 0, "codec": "SubRip"})  # older plans
    assert not engine.same_subtitle_stream(None, listed)
    for change in ({"forced": True}, {"codec": "ass"}, {"stream_index": 3}, {"tag": "por"}):
        assert not engine.same_subtitle_stream({**probed, **change}, listed), change


def test_worker_messages_do_not_reveal_internal_paths(tmp_path: Path) -> None:
    work = tmp_path / "data" / "tmp" / "sync-abc123"
    text = f"failed to sync {work}/target.srt (see {work.parent}/other)"
    redacted = engine._redact(text, work)
    assert str(tmp_path) not in redacted
    assert "<analysis directory>/target.srt" in redacted and "<data/tmp>/other" in redacted


def _alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, IndexError):
        return False
    return state != "Z"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux parent-death signal")
def test_worker_dies_with_the_application() -> None:
    read_end, write_end = os.pipe()  # kept open here, so the worker waits for its request
    script = (
        "import subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-m', 'subtitle_web.engine.sync_worker'], "
        f"stdin={read_end}, pass_fds=({read_end},))\n"
        "print(p.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    app = subprocess.Popen(
        [sys.executable, "-c", script], stdout=subprocess.PIPE, pass_fds=(read_end,)
    )
    os.close(read_end)
    try:
        assert app.stdout is not None
        worker = int(app.stdout.readline())
        time.sleep(1.5)  # the worker has started and armed the signal
        assert _alive(worker)
        os.kill(app.pid, signal.SIGKILL)  # a hard-killed application
        app.wait()
        deadline = time.monotonic() + 5
        while _alive(worker) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _alive(worker)
    finally:
        os.close(write_end)
        if app.poll() is None:
            app.kill()
            app.wait()


def test_engine_status_reports_the_installed_engine() -> None:
    status = engine.engine_status(refresh=True)
    assert status["available"], status
    assert status["engine_version"] == "0.5.1" and status["vad"] == "webrtc"


def test_auditok_is_never_imported_by_the_worker(tmp_path: Path) -> None:
    """auditok (GPLv3, FFsubsync's optional VAD) is installed but must stay unused."""
    import sys

    code = (
        "import sys, subtitle_web.engine.sync_worker as w, ffsubsync.ffsubsync, "
        "ffsubsync.speech_transformers; print('auditok' in sys.modules)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60
    ).stdout
    assert out.strip() == "False"


@pytest.mark.skipif(shutil.which("ps") is None, reason="needs ps")
def test_no_zombie_after_many_runs(tmp_path: Path) -> None:
    for _ in range(3):
        analyze(tmp_path, srt_bytes(offset=1.0), mode="subtitle", reference=srt_bytes())
    _assert_no_children()
    assert signal.SIGKILL  # process groups are killed with SIGKILL (see run_engine)


def test_real_media_evaluation_tool(
    tmp_path: Path, sparse: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """tests/realmedia_eval.py (docs/auto-sync.md) gives the analysis' own classification."""
    from . import realmedia_eval as tool

    monkeypatch.setattr(tool.worker, "_emit", lambda event: None)
    subtitle = srt_bytes(sparse_entries(), offset=-2.5)
    cases = {c["case"]: c for c in tool.cases(subtitle, srt_bytes(unrelated_entries()))}
    assert len(cases) == 31
    assert sum(c["kind"] == "boundary" for c in cases.values()) == 8
    # v1.4.0: localized cases stay structurally valid (no overlaps the original lacks).
    localized = [c for c in cases.values() if c["kind"] == "localized"]
    assert len(localized) == 8
    assert all(tool.overlaps(c["data"]) <= tool.overlaps(subtitle) for c in localized)
    wrong = tool.cases(subtitle, srt_bytes(unrelated_entries()), wrong=srt_bytes(offset=9.0))
    assert wrong[-1]["case"] == "wrong episode (same series)" and wrong[-1]["kind"] == "negative"
    assert cases["shift -5000 ms"]["data"] is not None
    reference = tool.speech(sparse["surround"], tmp_path)
    late = tool.run_case(reference, cases["original"]["data"], tmp_path)
    assert late["outcome"] == "candidate" and abs(late["offset_ms"] + 2500) <= 250
    # The localized assessment is reported separately from the global outcome.
    assert late["localized"] in local_check.STATUSES and late["localized_seconds"] < 1
    assert late["review_tier"] == local_check.TIERS[late["localized"]]
    shifted = tool.run_case(reference, cases["shift +1500 ms"]["data"], tmp_path)
    assert tool.error_ms(shifted, late, cases["shift +1500 ms"]["applied"]) <= 20
    cut = tool.run_case(
        reference, cases["different cut (+4 s for the last 30 %)"]["data"], tmp_path
    )
    assert cut["outcome"] not in tool.ACCEPTED
    early = tool.run_case(reference, cases["last third 0.8 s earlier"]["data"], tmp_path)
    assert early["outcome"] == "ambiguous" and early["edge_spread_seconds"] >= 0.5


def test_sections_do_not_wrap_around_on_short_media() -> None:
    """A search window longer than the media must not alias far offsets onto near ones."""
    import numpy as np

    from subtitle_web.engine import sync_worker as worker

    lines = [(10, 21), (42, 9), (67, 9), (113, 22), (164, 6), (181, 12), (217, 17), (259, 11)]
    lines += [(283, 19), (337, 6), (355, 14), (391, 22), (440, 13), (476, 18), (523, 9)]
    lines += [(567, 20), (630, 20), (668, 12), (711, 18)]
    speech = np.zeros(800)
    subtitle = np.zeros(800)
    for start, length in lines:  # 8 s of irregular dialogue
        speech[start : start + length] = 1.0
        subtitle[start + 30 : start + 38 + length] = 1.0  # shown 0.3 s late and for longer
    # 30 s window: before the fix, an offset ~20 s away aliased onto the correction.
    found = worker.sections(speech, subtitle, offset_samples=-30, max_offset=3000, window=30)
    assert [s["section"] for s in found] == ["beginning", "middle", "end"]
    for part in found:
        assert part["best_offset_seconds"] == pytest.approx(-0.3, abs=0.1)
        assert part["retained"] == 1.0
        assert -0.4 <= part["edge_offset_seconds"] <= 0.0
    assert engine.edge_spread(found)[0] <= 0.1
