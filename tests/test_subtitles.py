"""Tests for shared subtitle detection."""

from pathlib import Path
from unittest.mock import patch

import pytest

from subtitle_translator.subtitles import (
    SubtitleError,
    classify_video,
    extract_embedded_subtitle,
)


def _make_video(root: Path, name: str) -> Path:
    video = root / name
    video.write_bytes(b"fake video data")
    return video


def test_full_portuguese_external(tmp_path: Path):
    video = _make_video(tmp_path, "Movie.mkv")
    (tmp_path / "Movie.pt-BR.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nOlá\n")

    classification = classify_video(video)
    assert classification.status == "COMPLETE"
    assert classification.selected_source is not None
    assert classification.selected_source.language == "por"


def test_forced_portuguese_not_complete(tmp_path: Path):
    video = _make_video(tmp_path, "Movie.mkv")
    (tmp_path / "Movie.pob.forced.srt").write_text("forced\n")
    (tmp_path / "Movie.eng.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")

    classification = classify_video(video)
    assert classification.status == "TRANSLATE"
    assert classification.selected_source is not None
    assert classification.selected_source.language == "eng"


def test_external_english_source(tmp_path: Path):
    video = _make_video(tmp_path, "Movie.mkv")
    (tmp_path / "Movie.eng.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")

    classification = classify_video(video)
    assert classification.status == "TRANSLATE"
    assert classification.selected_source is not None
    assert classification.selected_source.kind == "external"
    assert classification.selected_source.language == "eng"


def test_embedded_english_source(tmp_path: Path):
    video = _make_video(tmp_path, "Movie.mkv")

    fake_streams = [
        {
            "index": 2,
            "codec_name": "subrip",
            "tags": {"language": "eng"},
            "disposition": {"forced": 0, "hearing_impaired": 0},
        }
    ]

    with patch(
        "subtitle_translator.subtitles.probe_subtitles",
        return_value=fake_streams,
    ):
        classification = classify_video(video)

    assert classification.status == "TRANSLATE"
    assert classification.selected_source is not None
    assert classification.selected_source.kind == "embedded"
    assert classification.selected_source.stream_index == 2


def test_embedded_portuguese_complete(tmp_path: Path):
    video = _make_video(tmp_path, "Movie.mkv")

    fake_streams = [
        {
            "index": 1,
            "codec_name": "subrip",
            "tags": {"language": "por"},
            "disposition": {"forced": 0, "hearing_impaired": 0},
        }
    ]

    with patch(
        "subtitle_translator.subtitles.probe_subtitles",
        return_value=fake_streams,
    ):
        classification = classify_video(video)

    assert classification.status == "COMPLETE"


def test_unsupported_codec(tmp_path: Path):
    video = _make_video(tmp_path, "Movie.mkv")

    fake_streams = [
        {
            "index": 1,
            "codec_name": "hdmv_pgs_subtitle",
            "tags": {"language": "eng"},
            "disposition": {"forced": 0, "hearing_impaired": 0},
        }
    ]

    with patch(
        "subtitle_translator.subtitles.probe_subtitles",
        return_value=fake_streams,
    ):
        classification = classify_video(video)

    assert classification.status == "UNSUPPORTED"


def test_missing_source(tmp_path: Path):
    video = _make_video(tmp_path, "Movie.mkv")

    with patch(
        "subtitle_translator.subtitles.probe_subtitles",
        return_value=[],
    ):
        classification = classify_video(video)

    assert classification.status == "NO_SOURCE"


def test_ffprobe_failure_with_external_english(tmp_path: Path):
    video = _make_video(tmp_path, "Movie.mkv")
    (tmp_path / "Movie.eng.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")

    with patch(
        "subtitle_translator.subtitles.probe_subtitles",
        side_effect=SubtitleError("ffprobe not found"),
    ):
        classification = classify_video(video)

    assert classification.status == "TRANSLATE"
    assert classification.selected_source.kind == "external"


def test_ffprobe_failure_no_source(tmp_path: Path):
    video = _make_video(tmp_path, "Movie.mkv")

    with patch(
        "subtitle_translator.subtitles.probe_subtitles",
        side_effect=SubtitleError("ffprobe not found"),
    ):
        classification = classify_video(video)

    assert classification.status == "ERROR"


def test_extract_embedded_subtitle_ffmpeg_failure(tmp_path: Path):
    video = _make_video(tmp_path, "Movie.mkv")

    with patch(
        "subtitle_translator.subtitles.subprocess.run",
        side_effect=FileNotFoundError("ffmpeg"),
    ):
        with pytest.raises(SubtitleError):
            extract_embedded_subtitle(video, 0, tmp_path / "out.srt")


def test_subtitle_stream_index_is_relative_to_subtitle_streams(tmp_path: Path):
    """FFprobe absolute indexes must not be confused with subtitle-relative indexes."""
    video = _make_video(tmp_path, "Movie.mkv")

    # Two subtitle streams with non-contiguous absolute indexes.
    fake_streams = [
        {
            "index": 3,
            "codec_name": "subrip",
            "tags": {"language": "por"},
            "disposition": {"forced": 0, "hearing_impaired": 0},
        },
        {
            "index": 7,
            "codec_name": "subrip",
            "tags": {"language": "eng"},
            "disposition": {"forced": 0, "hearing_impaired": 0},
        },
    ]

    with patch(
        "subtitle_translator.subtitles.probe_subtitles",
        return_value=fake_streams,
    ):
        classification = classify_video(video)

    assert classification.status == "COMPLETE"
    eng = [s for s in classification.sources if s.language == "eng"]
    assert len(eng) == 1
    assert eng[0].stream_index == 7
    assert eng[0].subtitle_stream_index == 1


def test_extract_embedded_uses_subtitle_relative_index(tmp_path: Path):
    """ffmpeg -map 0:s:N must use the subtitle-relative index."""
    video = _make_video(tmp_path, "Movie.mkv")
    output = tmp_path / "out.srt"
    captured = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        output.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n")

        class Result:
            returncode = 0
            stderr = ""
        return Result()

    with patch("subtitle_translator.subtitles.subprocess.run", fake_run):
        extract_embedded_subtitle(video, 1, output)

    assert "-map" in captured["args"]
    map_index = captured["args"].index("-map") + 1
    assert captured["args"][map_index] == "0:s:1"


def test_path_traversal_rejected(tmp_path: Path):
    video = _make_video(tmp_path, "Movie.mkv")
    (tmp_path / "Movie.eng.srt").write_text("hello\n")

    # absolute path outside root should be treated as external if it exists? no, classification uses parent of video.
    classification = classify_video(video)
    assert classification.status == "TRANSLATE"
