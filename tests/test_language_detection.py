"""Subtitle content language detection: policy, sampling, encodings (offline, real detector)."""

from __future__ import annotations

from typing import Any

import pytest

from subtitle_web.engine import language as lang
from subtitle_web.engine.language import (
    INCONCLUSIVE,
    MATCH,
    MISMATCH,
    detect_language,
    dialogue_cues,
    sample_windows,
)

from .helpers import srt_text
from .language_corpus import CORPUS, EN, PL, PT_BR, PT_PT


def srt(texts: list[str]) -> bytes:
    return srt_text(texts).encode("utf-8")


# ------------------------------------------------------------ real detector


@pytest.mark.parametrize("declared", ["pt-BR", "pt", "pt-PT", "por"])
@pytest.mark.parametrize("corpus", [PT_BR, PT_PT])
def test_portuguese_matches_any_portuguese_declaration_without_a_variant_claim(
    declared: str, corpus: list[str]
) -> None:
    verdict = detect_language(srt(corpus), declared)
    assert verdict.status == MATCH and verdict.detected == "pt"
    # The detector never reports a Brazilian/European variant.
    assert "BR" not in (verdict.detected or "") and "PT" not in (verdict.detected or "")


def test_polish_declared_brazilian_portuguese_is_a_mismatch() -> None:
    verdict = detect_language(srt(PL), "pt-BR")
    assert verdict.status == MISMATCH and verdict.detected == "pl"
    assert "Polish" in verdict.reason and verdict.confidence and verdict.confidence > 0.9


def test_english_declared_english_matches() -> None:
    assert detect_language(srt(EN), "en").status == MATCH


@pytest.mark.parametrize("corpus", [PL, PT_BR, PT_PT])
def test_other_language_declared_english_is_a_mismatch(corpus: list[str]) -> None:
    assert detect_language(srt(corpus), "en").status == MISMATCH


@pytest.mark.parametrize("code", ["es", "fr", "de", "pl", "en"])
def test_each_corpus_language_is_identified(code: str) -> None:
    verdict = detect_language(srt(CORPUS[code]), code)
    assert verdict.status == MATCH and verdict.detected == code


def test_detection_is_deterministic() -> None:
    first = detect_language(srt(PL), "pt-BR")
    assert all(detect_language(srt(PL), "pt-BR").to_dict() == first.to_dict() for _ in range(3))


# ---------------------------------------------------------- inconclusive


def test_empty_short_and_text_free_files_are_inconclusive() -> None:
    assert detect_language(b"", "en").status == INCONCLUSIVE
    assert detect_language(srt(["Hello."]), "en").status == INCONCLUSIVE
    assert detect_language(srt(PL[:3]), "pt-BR").status == INCONCLUSIVE  # too little dialogue
    assert detect_language(srt(["♪♪", "[music]", "..."] * 5), "en").status == INCONCLUSIVE


def test_mixed_language_file_is_never_a_mismatch() -> None:
    alternating = [line for pair in zip(EN, PL, strict=True) for line in pair]
    for declared in ("en", "pt-BR", "pl"):
        verdict = detect_language(srt(alternating), declared)
        assert verdict.status == INCONCLUSIVE, declared
    half = EN[:10] + PL[:10]  # a confident prediction exists, but not a clear majority
    assert detect_language(srt(half), "en").status == INCONCLUSIVE


@pytest.mark.parametrize(
    "garbage",
    [b"\x00\x01\x02binary" * 200, b"this is not an srt file at all " * 50, b"1\n2\n3\n" * 40],
)
def test_malformed_files_are_inconclusive_not_errors(garbage: bytes) -> None:
    verdict = detect_language(garbage, "pt-BR")
    assert verdict.status == INCONCLUSIVE and verdict.status != MISMATCH


def test_oversized_file_is_inconclusive() -> None:
    verdict = detect_language(b"x" * (lang.MAX_FILE_BYTES + 1), "en")
    assert verdict.status == INCONCLUSIVE and "too large" in verdict.reason


def test_no_declared_language_is_never_a_verdict() -> None:
    verdict = detect_language(srt(PL), None)
    assert verdict.status == INCONCLUSIVE and verdict.detected == "pl"
    assert detect_language(srt(PL), "und").status == INCONCLUSIVE


def _fake_rank(monkeypatch: pytest.MonkeyPatch, ranking: list[tuple[str, float]]) -> None:
    monkeypatch.setattr(lang, "_rank", lambda _text: ranking)


def test_policy_with_mocked_detector_results(monkeypatch: pytest.MonkeyPatch) -> None:
    data = srt(EN)
    _fake_rank(monkeypatch, [("pl", 0.99), ("sk", 0.005)])
    assert detect_language(data, "pt-BR").status == MISMATCH
    _fake_rank(monkeypatch, [("pl", 0.6), ("sk", 0.3)])  # low confidence
    assert detect_language(data, "pt-BR").status == INCONCLUSIVE
    _fake_rank(monkeypatch, [("pl", 0.93), ("sk", 0.6)])  # small margin
    assert detect_language(data, "pt-BR").status == INCONCLUSIVE
    _fake_rank(monkeypatch, [("xx", 0.99), ("yy", 0.001)])  # outside the verified set
    verdict = detect_language(data, "pt-BR")
    assert verdict.status == INCONCLUSIVE and verdict.detected == "xx"
    _fake_rank(monkeypatch, [("gl", 0.99), ("pt", 0.005)])  # Galician is confusable with pt
    assert detect_language(data, "pt-BR").status == INCONCLUSIVE
    _fake_rank(monkeypatch, [("pt", 0.99), ("gl", 0.005)])
    assert detect_language(data, "pt-BR").status == MATCH


def test_declared_family_normalization() -> None:
    for tag in ("pt-BR", "pt_br", "PT", "pt-PT", "por", "pob"):
        assert lang.declared_family(tag) == "pt"
    assert lang.declared_family("eng") == lang.declared_family("EN") == "en"
    assert lang.declared_family(None) is None and lang.declared_family("und") is None


# ----------------------------------------------------- content preparation


def test_timestamps_numbers_markup_music_and_labels_are_not_detected_text() -> None:
    texts = [
        "<i>Onde você estava ontem à noite?</i>",
        "{\\an8}Eu liguei para você três vezes.",
        "♪ la la la ♪",
        "[música tocando]",
        "NARRADOR: Eu fiquei no escritório até tarde.",
        "(suspira) Eu sei, e sinto muito.",
        "- Você quer café?\n- Não, obrigado.",
    ]
    cues, _ = dialogue_cues(srt(texts))
    joined = " ".join(cues)
    for forbidden in ("<i>", "an8", "♪", "música tocando", "NARRADOR", "suspira", "-->", "00:00"):
        assert forbidden not in joined
    assert "Onde você estava" in joined and "Eu fiquei no escritório" in joined


def test_repeated_credit_cues_count_once() -> None:
    cues, _ = dialogue_cues(srt(["Legendas por Alguém"] * 30 + PT_BR))
    assert sum(c == "Legendas por Alguém" for c in cues) == 1


def test_utf8_bom_and_legacy_encodings() -> None:
    text = srt_text(PT_BR)
    for data, encoding in (
        (b"\xef\xbb\xbf" + text.encode("utf-8"), "utf-8-sig"),
        (text.encode("cp1252"), "cp1252"),
        (text.encode("latin-1"), None),
    ):
        verdict = detect_language(data, "pt-BR")
        assert verdict.status == MATCH, (encoding, verdict)
    assert detect_language(srt_text(PL).encode("utf-8-sig"), "pt-BR").status == MISMATCH


def test_sampling_is_bounded_distributed_and_deterministic(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def spy(text: str) -> list[tuple[str, float]]:
        seen.append(text)
        return [("pt", 0.99), ("gl", 0.001)]

    monkeypatch.setattr(lang, "_rank", spy)
    # 5000 distinct Portuguese cues, far more than any sample: the cost stays bounded.
    many = [f"{line} Número {n}." for n in range(250) for line in PT_BR]
    data = srt(many)
    assert detect_language(data, "pt-BR").status == MATCH
    assert len(seen) <= lang.MAX_WINDOWS
    assert all(len(window) <= lang.WINDOW_MAX_CHARS for window in seen)
    assert sum(map(len, seen)) <= lang.MAX_DETECTOR_CHARS
    first = list(seen)
    seen.clear()
    detect_language(data, "pt-BR")
    assert seen == first
    # Windows start at evenly spaced places, so the end of the file is represented.
    cues, _ = dialogue_cues(data)
    windows = sample_windows(cues)
    assert (
        windows[0].startswith(cues[0])
        and cues[len(cues) * (len(windows) - 1) // len(windows)][:8] in windows[-1]
    )


def test_a_foreign_tail_is_sampled() -> None:
    """A file that turns Polish halfway is not accepted on its opening alone."""
    verdict = detect_language(srt(PT_BR[:6] + PL * 6), "pt-BR")
    assert verdict.status in (MISMATCH, INCONCLUSIVE) and verdict.status != MATCH


def test_verdict_never_contains_subtitle_text() -> None:
    verdict: Any = detect_language(srt(PL), "pt-BR")
    dumped = str(verdict.to_dict())
    assert not any(line[:20] in dumped for line in PL)


def test_model_loads_without_temporary_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """The container's /tmp (64 MiB) is smaller than the unpacked model (65 MiB)."""
    import tempfile

    from py3langid.langid import MODEL_FILE, LanguageIdentifier

    reference = LanguageIdentifier.from_model_file(MODEL_FILE, norm_probs=True)

    def full(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError(28, "No space left on device")

    for name in ("TemporaryFile", "NamedTemporaryFile", "mkstemp"):
        monkeypatch.setattr(tempfile, name, full)
    loaded = lang._identifier.__wrapped__()
    for cues in CORPUS.values():
        assert loaded.rank(" ".join(cues)) == reference.rank(" ".join(cues))
