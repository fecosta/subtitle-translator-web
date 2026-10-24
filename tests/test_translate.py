"""Tests for the SRT translation engine."""

from pathlib import Path

import pytest

from subtitle_translator.translate import (
    TranslationError,
    output_path_for,
    parse_srt,
    render_srt,
    translate_srt_file,
)


def _english_srt() -> str:
    return """1
00:00:01,000 --> 00:00:04,000
Hello, world.

2
00:00:05,000 --> 00:00:08,000
This is a test subtitle.
"""


def _mock_translate(model: str, instructions: str, input_text: str) -> str:
    import re

    blocks = []
    for match in re.finditer(r"\[\[ID:(\d+)\]\]\n(.*?)(?=\n\n\[\[ID:|$)", input_text, re.S):
        blocks.append(f"[[ID:{match.group(1)}]]\nTradução: {match.group(2).strip()}")
    return "\n\n".join(blocks)


def test_source_selection_and_output_naming(tmp_path: Path):
    input_path = tmp_path / "Movie.eng.srt"
    input_path.write_text(_english_srt())

    output_path = output_path_for(input_path)
    assert output_path.name == "Movie.pt-BR.srt"


def test_existing_output_protection(tmp_path: Path):
    input_path = tmp_path / "Movie.eng.srt"
    input_path.write_text(_english_srt())
    output_path = tmp_path / "Movie.pt-BR.srt"
    output_path.write_text("existing\n")

    with pytest.raises(TranslationError, match="already exists"):
        translate_srt_file(
            input_path,
            output_path,
            model="mock",
            chunk_size=40,
            translate_fn=_mock_translate,
        )


def test_translation_produces_valid_srt(tmp_path: Path):
    input_path = tmp_path / "Movie.eng.srt"
    input_path.write_text(_english_srt())
    output_path = tmp_path / "Movie.pt-BR.srt"

    translate_srt_file(
        input_path,
        output_path,
        model="mock",
        chunk_size=40,
        translate_fn=_mock_translate,
    )

    text = output_path.read_text(encoding="utf-8")
    entries = parse_srt(text)
    assert len(entries) == 2
    assert entries[0]["text"].startswith("Tradução:")
    assert "1\n00:00:01,000 --> 00:00:04,000" in text


def test_checkpoint_and_resume(tmp_path: Path):
    source_text = """1
00:00:01,000 --> 00:00:04,000
Hello.

2
00:00:05,000 --> 00:00:08,000
World.

3
00:00:09,000 --> 00:00:12,000
Test.
"""
    input_path = tmp_path / "Movie.eng.srt"
    input_path.write_text(source_text)
    output_path = tmp_path / "Movie.pt-BR.srt"
    checkpoint_path = output_path.with_name(output_path.name + ".checkpoint.json")

    calls = []

    def flaky_translate(model: str, instructions: str, input_text: str) -> str:
        calls.append(input_text)
        # First call translates IDs 1,2 successfully.
        if len(calls) == 1:
            return _mock_translate(model, instructions, input_text)
        # Subsequent calls fail (ID 3 chunk).
        raise ValueError("API failure")

    with pytest.raises(TranslationError):
        translate_srt_file(
            input_path,
            output_path,
            model="mock",
            chunk_size=2,
            translate_fn=flaky_translate,
        )

    # A checkpoint should exist with IDs 1 and 2 translated.
    assert checkpoint_path.exists()

    # Resume with a working translator.
    translate_srt_file(
        input_path,
        output_path,
        model="mock",
        chunk_size=2,
        translate_fn=_mock_translate,
    )

    assert output_path.exists()
    assert not checkpoint_path.exists()
    text = output_path.read_text(encoding="utf-8")
    assert text.count("Tradução:") == 3


def test_failure_handling_empty_response(tmp_path: Path):
    input_path = tmp_path / "Movie.eng.srt"
    input_path.write_text(_english_srt())

    def empty_translate(*args, **kwargs) -> str:
        return ""

    with pytest.raises(TranslationError):
        translate_srt_file(
            input_path,
            tmp_path / "Movie.pt-BR.srt",
            model="mock",
            chunk_size=40,
            translate_fn=empty_translate,
        )
