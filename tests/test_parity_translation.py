"""The web translation adapter must behave exactly like ``subtranslate translate``."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import subtranslate.checkpoint as cli_checkpoint
import subtranslate.translator as cli_translator
from subtranslate.config import Settings
from subtranslate.exceptions import TranslationError
from subtranslate.naming import default_output_path
from subtranslate.srt import load_subtitles

from subtitle_web.engine.meter import MeteredClient, RequestEstimate
from subtitle_web.engine.output import serialize_and_validate
from subtitle_web.engine.translation import (
    EngineHooks,
    checkpoint_file,
    dry_run,
    translate_entries,
)

from .helpers import FakeOpenAI, connection_error, srt_text, timeout_error, write_srt


class NullMeter:
    def __init__(self) -> None:
        self.events: list[tuple[str, int, int]] = []

    def before_request(self, estimate: RequestEstimate) -> int:
        return len(self.events)

    def after_request(
        self, token, *, outcome, estimate, input_tokens=0, output_tokens=0, error=None
    ):
        self.events.append((outcome, input_tokens, output_tokens))


def hooks() -> EngineHooks:
    return EngineHooks(
        check_control=lambda: None, check_budget=lambda _c: None, on_batch_done=lambda *_a: None
    )


def settings(batch_size: int = 4, model: str = "gpt-4.1-mini") -> Settings:
    return Settings(
        api_key="sk-test", model=model, source_lang="en", target_lang="pt-BR", batch_size=batch_size
    )


def run_cli(monkeypatch, tmp_path: Path, source: Path, fake: FakeOpenAI, s: Settings) -> Path:
    monkeypatch.setattr(cli_checkpoint, "CHECKPOINT_BASE_DIR", tmp_path / "cli-cp")
    monkeypatch.setattr(cli_translator.openai, "OpenAI", lambda **_kw: fake)
    output = tmp_path / "cli-out" / default_output_path(source, s.target_lang).name
    output.parent.mkdir(exist_ok=True)
    cli_translator.translate(source, output, s)
    return output


def run_web(tmp_path: Path, source: Path, fake: FakeOpenAI, s: Settings) -> bytes:
    meter = NullMeter()
    result = translate_entries(
        source,
        s,
        client=MeteredClient(fake, meter),
        checkpoint_dir=tmp_path / "web-cp",
        hooks=hooks(),
    )
    data, report = serialize_and_validate(result.entries, result.source_entries, tmp_path / "tmp")
    assert report.passed
    return data


def test_output_and_prompts_identical_to_cli(monkeypatch, tmp_path):
    source = write_srt(tmp_path / "Movie.en.srt")
    cli_fake, web_fake = FakeOpenAI(), FakeOpenAI()
    cli_out = run_cli(monkeypatch, tmp_path, source, cli_fake, settings())
    web_bytes = run_web(tmp_path, source, web_fake, settings())

    assert web_bytes == cli_out.read_bytes()
    # Same requests: system prompt, payload (ids, context flags, text), schema, temperature.
    assert web_fake.calls == cli_fake.calls
    assert web_fake.calls[0]["temperature"] == 0.3
    assert web_fake.calls[0]["response_format"]["type"] == "json_schema"
    assert (
        web_fake.calls[0]["messages"][0]["content"]
        == cli_translator.translate_batch.__globals__["SYSTEM_PROMPT"]
    )


def test_timestamps_order_and_ids_preserved(tmp_path):
    source = write_srt(tmp_path / "Movie.en.srt")
    data = run_web(tmp_path, source, FakeOpenAI(), settings(batch_size=3))
    out = tmp_path / "out.srt"
    out.write_bytes(data)
    original = load_subtitles(source)
    translated = load_subtitles(out)
    assert [(e.start, e.end) for e in translated] == [(e.start, e.end) for e in original]
    assert all(t.text == f"[pt-BR] {o.text}" for t, o in zip(translated, original, strict=True))


@pytest.mark.parametrize("script_len", [1, 3])
def test_transient_retry_parity(monkeypatch, tmp_path, script_len):
    source = write_srt(tmp_path / "Movie.en.srt", ["One.", "Two."])
    script = [timeout_error() for _ in range(script_len)]
    cli_fake = FakeOpenAI(script=copy.copy(script))
    web_fake = FakeOpenAI(script=copy.copy(script))
    cli_out = run_cli(monkeypatch, tmp_path, source, cli_fake, settings(batch_size=40))
    web_bytes = run_web(tmp_path, source, web_fake, settings(batch_size=40))
    assert web_bytes == cli_out.read_bytes()
    assert len(web_fake.calls) == len(cli_fake.calls) == script_len + 1


def test_retry_limit_parity(monkeypatch, tmp_path):
    source = write_srt(tmp_path / "Movie.en.srt", ["One.", "Two."])
    cli_fake = FakeOpenAI(script=[connection_error() for _ in range(10)])
    web_fake = FakeOpenAI(script=[connection_error() for _ in range(10)])
    monkeypatch.setattr(cli_checkpoint, "CHECKPOINT_BASE_DIR", tmp_path / "cli-cp")
    monkeypatch.setattr(cli_translator.openai, "OpenAI", lambda **_kw: cli_fake)
    with pytest.raises(TranslationError):
        cli_translator.translate(source, tmp_path / "x.pt-BR.srt", settings(batch_size=40))
    with pytest.raises(TranslationError):
        run_web(tmp_path, source, web_fake, settings(batch_size=40))
    assert len(web_fake.calls) == len(cli_fake.calls) == cli_translator.MAX_RETRIES + 1


def test_split_recovery_parity(monkeypatch, tmp_path):
    """A wrong-cardinality response triggers the CLI's split recovery identically."""
    source = write_srt(tmp_path / "Movie.en.srt")

    def short(payload):
        targets = [s for s in payload["subtitles"] if s["translate"]]
        return [f"x {s['text']}" for s in targets[:-1]]

    cli_fake = FakeOpenAI(script=[short])
    web_fake = FakeOpenAI(script=[short])
    cli_out = run_cli(monkeypatch, tmp_path, source, cli_fake, settings(batch_size=10))
    web_bytes = run_web(tmp_path, source, web_fake, settings(batch_size=10))
    assert web_bytes == cli_out.read_bytes()
    assert web_fake.calls == cli_fake.calls
    assert len(web_fake.calls) == 3  # failed batch, then two halves


def test_singleton_context_strip_parity(monkeypatch, tmp_path):
    source = write_srt(tmp_path / "Movie.en.srt", ["A.", "B.", "C."])

    def empty(payload):
        return ["" for s in payload["subtitles"] if s["translate"]]

    cli_fake = FakeOpenAI(script=[None, empty])
    web_fake = FakeOpenAI(script=[None, empty])
    cli_out = run_cli(monkeypatch, tmp_path, source, cli_fake, settings(batch_size=1))
    web_bytes = run_web(tmp_path, source, web_fake, settings(batch_size=1))
    assert web_bytes == cli_out.read_bytes()
    assert web_fake.calls == cli_fake.calls
    stripped = web_fake.calls[2]["messages"][1]["content"]
    assert stripped.count('"id"') == 1  # context removed for the isolated retry


def test_checkpoint_identity_and_naming_match_cli(monkeypatch, tmp_path):
    source = write_srt(tmp_path / "Movie.en.srt")
    s = settings()
    monkeypatch.setattr(cli_checkpoint, "CHECKPOINT_BASE_DIR", tmp_path / "cli-cp")
    source_hash = cli_checkpoint.compute_source_hash(source)
    cli_path = cli_checkpoint.checkpoint_path(source, s, source_hash)
    web_path, identity = checkpoint_file(tmp_path / "web-cp", source, s, source_hash)
    assert web_path.name == cli_path.name
    assert identity == cli_checkpoint.build_identity(source, s, source_hash)
    # Different settings → different checkpoint (no incompatible sharing).
    other, _ = checkpoint_file(tmp_path / "web-cp", source, settings(batch_size=5), source_hash)
    assert other.name != web_path.name


def test_resume_from_checkpoint_only_requests_missing(tmp_path):
    source = write_srt(tmp_path / "Movie.en.srt")
    s = settings(batch_size=4)
    cp_dir = tmp_path / "web-cp"
    source_hash = cli_checkpoint.compute_source_hash(source)
    cp_path, identity = checkpoint_file(cp_dir, source, s, source_hash)
    entries = load_subtitles(source)
    done = {e.id: f"[pt-BR] {e.text}" for e in entries[:4]}
    cp_dir.mkdir()
    cli_checkpoint.save_checkpoint(cp_path, identity, done)

    fake = FakeOpenAI()
    result = translate_entries(
        source, s, client=MeteredClient(fake, NullMeter()), checkpoint_dir=cp_dir, hooks=hooks()
    )
    assert result.resumed_entries == 4
    requested = sum(
        sum(
            1
            for sub in __import__("json").loads(c["messages"][1]["content"])["subtitles"]
            if sub["translate"]
        )
        for c in fake.calls
    )
    assert requested == len(entries) - 4


def test_changed_source_invalidates_checkpoint(tmp_path):
    source = write_srt(tmp_path / "Movie.en.srt")
    s = settings()
    cp_dir = tmp_path / "cp"
    cp_dir.mkdir()
    old_hash = cli_checkpoint.compute_source_hash(source)
    cp_path, identity = checkpoint_file(cp_dir, source, s, old_hash)
    cli_checkpoint.save_checkpoint(cp_path, identity, {1: "stale"})
    source.write_text(srt_text(["Changed."]), encoding="utf-8")
    fake = FakeOpenAI()
    result = translate_entries(
        source, s, client=MeteredClient(fake, NullMeter()), checkpoint_dir=cp_dir, hooks=hooks()
    )
    assert result.resumed_entries == 0
    assert result.entries[0].text == "[pt-BR] Changed."


def test_dry_run_estimate_matches_cli(tmp_path):
    source = write_srt(tmp_path / "Movie.en.srt")
    s = settings()
    assert dry_run(source, s) == cli_translator.get_dry_run_info(source, s)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("movie.en.srt", "movie.pt-BR.srt"),
        ("movie.eng.srt", "movie.pt-BR.srt"),
        ("movie.english.srt", "movie.pt-BR.srt"),
        ("movie.srt", "movie.pt-BR.srt"),
        ("movie.en.forced.srt", "movie.pt-BR.forced.srt"),
        ("movie.eng.sdh.srt", "movie.pt-BR.sdh.srt"),
        ("Show.S01E02.EN.srt", "Show.S01E02.pt-BR.srt"),
        ("Hi.Hello.en.hi.srt", "Hi.Hello.pt-BR.hi.srt"),
    ],
)
def test_output_naming_matches_cli_table(tmp_path, name, expected):
    assert default_output_path(tmp_path / name, "pt-BR").name == expected


def test_metering_counts_usage_of_responses_that_fail_validation(tmp_path):
    """The CLI discards usage of invalid responses; the web meter records it."""
    source = write_srt(tmp_path / "Movie.en.srt", ["A.", "B."])

    def wrong(payload):
        return ["only one"]

    meter = NullMeter()
    fake = FakeOpenAI(script=[wrong])
    translate_entries(
        source,
        settings(batch_size=40),
        client=MeteredClient(fake, meter),
        checkpoint_dir=tmp_path / "cp",
        hooks=hooks(),
    )
    assert [e[0] for e in meter.events] == ["response", "response", "response"]
