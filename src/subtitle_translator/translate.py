"""Translation engine for English SRT to Brazilian Portuguese SRT."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Callable


CHECKPOINT_VERSION = 1

BLOCK_RE = re.compile(
    r"(?ms)^\s*(\d+)\s*\n"
    r"(\d{2}:\d{2}:\d{2},\d{3}\s+-->\s+"
    r"\d{2}:\d{2}:\d{2},\d{3}[^\n]*)\n"
    r"(.*?)(?=\n{2,}\d+\s*\n|\Z)"
)

TranslateFn = Callable[[str, str, str], str]


def parse_srt(text: str) -> list[dict]:
    entries = []
    for match in BLOCK_RE.finditer(text.strip()):
        entries.append(
            {
                "number": int(match.group(1)),
                "timestamp": match.group(2).strip(),
                "text": match.group(3).strip(),
            }
        )
    return entries


def render_srt(entries: list[dict]) -> str:
    chunks = []
    for entry in entries:
        chunks.append(
            f"{entry['number']}\n"
            f"{entry['timestamp']}\n"
            f"{entry['text']}"
        )
    return "\n\n".join(chunks) + "\n"


def split_chunks(entries: list[dict], size: int = 40):
    for i in range(0, len(entries), size):
        yield entries[i : i + size]


def make_translation_input(entries: list[dict]) -> str:
    parts = []
    for entry in entries:
        parts.append(f"[[ID:{entry['number']}]]\n{entry['text']}")
    return "\n\n".join(parts)


def source_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def checkpoint_path_for(output_path: Path) -> Path:
    return output_path.with_name(output_path.name + ".checkpoint.json")


def save_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=path.name + ".",
        suffix=".tmp",
        dir=str(path.parent),
        text=True,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def save_checkpoint(
    path: Path,
    source_sha256: str,
    model: str,
    chunk_size: int,
    translations: dict[int, str],
) -> None:
    data = {
        "version": CHECKPOINT_VERSION,
        "source_sha256": source_sha256,
        "model": model,
        "chunk_size": chunk_size,
        "translations": {
            str(entry_id): text for entry_id, text in sorted(translations.items())
        },
    }
    save_json_atomic(path, data)


def load_checkpoint(
    path: Path,
    source_sha256: str,
    model: str,
    chunk_size: int,
    valid_ids: set[int],
) -> dict[int, str]:
    if not path.exists():
        return {}

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}

    if data.get("version") != CHECKPOINT_VERSION:
        return {}
    if data.get("source_sha256") != source_sha256:
        return {}
    if data.get("model") != model:
        return {}
    if data.get("chunk_size") != chunk_size:
        return {}

    restored: dict[int, str] = {}
    for raw_id, text in data.get("translations", {}).items():
        try:
            entry_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if entry_id not in valid_ids:
            continue
        if not isinstance(text, str) or not text.strip():
            continue
        restored[entry_id] = text.strip()

    return restored


def parse_translation_output(text: str, expected_entries: list[dict]) -> dict[int, str]:
    pattern = re.compile(
        r"(?ms)^\[\[ID:(\d+)\]\]\s*\n"
        r"(.*?)(?=\n{2,}\[\[ID:\d+\]\]|\Z)"
    )

    expected_ids = {entry["number"] for entry in expected_entries}
    translated: dict[int, str] = {}
    duplicates = []
    unexpected = []

    for match in pattern.finditer(text.strip()):
        entry_id = int(match.group(1))
        translated_text = match.group(2).strip()

        if entry_id not in expected_ids:
            unexpected.append(entry_id)
            continue
        if entry_id in translated:
            duplicates.append(entry_id)
            continue
        translated[entry_id] = translated_text

    if duplicates:
        raise ValueError(f"Duplicate translation IDs: {sorted(set(duplicates))}")

    missing = sorted(expected_ids - set(translated))
    if missing:
        raise ValueError(f"Missing translation IDs: {missing}")

    return translated


INSTRUCTIONS = """
Translate the supplied English subtitle dialogue into natural Brazilian Portuguese.

Rules:
- Translate into Brazilian Portuguese (pt-BR), not European Portuguese.
- Preserve meaning, tone, humor, slang, profanity, and conversational style.
- Prefer natural spoken Brazilian Portuguese instead of overly literal translation.
- Keep character names and proper nouns unchanged unless there is a standard Portuguese form.
- Preserve formatting tags such as <i>, </i>, <b>, </b> when present.
- Preserve meaningful line breaks when practical.
- Do not translate the [[ID:number]] markers.
- Return every provided ID exactly once.
- Never invent, continue, predict, or output an ID that was not provided in the input.
- Stop immediately after translating the final provided ID.
- Do not add explanations, markdown fences, notes, titles, or commentary.
- Output only blocks in this exact format:

[[ID:123]]
Translated subtitle text

[[ID:124]]
Translated subtitle text
""".strip()


def translate_chunk(
    model: str,
    entries: list[dict],
    translate_fn: TranslateFn,
) -> dict[int, str]:
    input_text = make_translation_input(entries)
    output = translate_fn(model, INSTRUCTIONS, input_text).strip()
    return parse_translation_output(output, entries)


def translate_chunk_resilient(
    model: str,
    entries: list[dict],
    translate_fn: TranslateFn,
    on_success: Callable[[dict[int, str]], None] | None = None,
) -> dict[int, str]:
    try:
        translations = translate_chunk(model, entries, translate_fn)
        if on_success:
            on_success(translations)
        return translations
    except ValueError as exc:
        if len(entries) <= 10:
            raise

        midpoint = len(entries) // 2
        left = entries[:midpoint]
        right = entries[midpoint:]

        translations: dict[int, str] = {}
        translations.update(
            translate_chunk_resilient(model, left, translate_fn, on_success=on_success)
        )
        translations.update(
            translate_chunk_resilient(model, right, translate_fn, on_success=on_success)
        )
        return translations


def validate(original_entries: list[dict], translated_entries: list[dict]) -> None:
    if len(original_entries) != len(translated_entries):
        raise ValueError(
            f"Entry count mismatch: original={len(original_entries)}, "
            f"translated={len(translated_entries)}"
        )

    for original, translated in zip(original_entries, translated_entries):
        if original["number"] != translated["number"]:
            raise ValueError(
                f"Sequence mismatch: {original['number']} != {translated['number']}"
            )
        if original["timestamp"] != translated["timestamp"]:
            raise ValueError(f"Timestamp changed at entry {original['number']}")
        if not translated["text"].strip():
            raise ValueError(f"Empty translated text at entry {original['number']}")


def output_path_for(input_path: Path) -> Path:
    name = input_path.name
    patterns = [
        r"\.eng\.hi\.srt$",
        r"\.eng\.sdh\.srt$",
        r"\.eng\.srt$",
    ]
    for pattern in patterns:
        if re.search(pattern, name, flags=re.IGNORECASE):
            new_name = re.sub(pattern, ".pt-BR.srt", name, flags=re.IGNORECASE)
            return input_path.with_name(new_name)
    return input_path.with_name(input_path.stem + ".pt-BR.srt")


def write_final_output(
    output_path: Path,
    translated_text: str,
    original_entries: list[dict],
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=output_path.name + ".",
        suffix=".tmp",
        dir=str(output_path.parent),
        text=True,
    )
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(translated_text)

        tmp_text = Path(tmp_name).read_text(encoding="utf-8")
        tmp_entries = parse_srt(tmp_text)
        validate(original_entries, tmp_entries)
        os.replace(tmp_name, output_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


class TranslationError(Exception):
    """Raised when translation cannot complete."""


def translate_srt_file(
    input_path: Path,
    output_path: Path,
    *,
    model: str,
    chunk_size: int,
    translate_fn: TranslateFn,
    progress_callback: Callable[[int, int], None] | None = None,
    force: bool = False,
) -> None:
    """Translate an English SRT file to Brazilian Portuguese.

    ``translate_fn`` receives (model, instructions, input_text) and returns the
    raw model output. This makes the engine testable without real API calls.
    """
    if input_path.suffix.lower() != ".srt":
        raise TranslationError("Input must be an .srt file.")
    if chunk_size <= 0:
        raise TranslationError("chunk_size must be greater than zero")

    if output_path.exists() and not force:
        raise TranslationError(
            f"Output already exists: {output_path}. "
            "Use force=True only if you intentionally want to replace it."
        )

    source_text = input_path.read_text(encoding="utf-8-sig", errors="strict")
    original_entries = parse_srt(source_text)
    if not original_entries:
        raise TranslationError("No valid SRT entries were found.")

    valid_ids = {entry["number"] for entry in original_entries}
    sha256 = source_hash(source_text)
    checkpoint_path = checkpoint_path_for(output_path)

    translated_by_id = load_checkpoint(
        checkpoint_path,
        sha256,
        model,
        chunk_size,
        valid_ids,
    )

    def checkpoint_success(new_translations: dict[int, str]) -> None:
        translated_by_id.update(new_translations)
        save_checkpoint(checkpoint_path, sha256, model, chunk_size, translated_by_id)
        if progress_callback:
            progress_callback(len(translated_by_id), len(original_entries))

    chunks = list(split_chunks(original_entries, chunk_size))
    try:
        for chunk in chunks:
            missing_entries = [
                entry for entry in chunk if entry["number"] not in translated_by_id
            ]
            if not missing_entries:
                if progress_callback:
                    progress_callback(len(translated_by_id), len(original_entries))
                continue

            translate_chunk_resilient(
                model,
                missing_entries,
                translate_fn,
                on_success=checkpoint_success,
            )
    except ValueError as exc:
        raise TranslationError(f"Translation failed: {exc}") from exc

    missing_final = [entry["number"] for entry in original_entries if entry["number"] not in translated_by_id]
    if missing_final:
        raise TranslationError(f"Translation finished with missing IDs: {missing_final}")

    translated_entries = []
    for original in original_entries:
        translated_entries.append(
            {
                "number": original["number"],
                "timestamp": original["timestamp"],
                "text": translated_by_id[original["number"]],
            }
        )

    validate(original_entries, translated_entries)
    translated_text = render_srt(translated_entries)
    write_final_output(output_path, translated_text, original_entries)

    try:
        checkpoint_path.unlink()
    except FileNotFoundError:
        pass


def make_openai_translate_fn(client: object) -> TranslateFn:
    """Build a translate_fn backed by the OpenAI Responses API."""

    def translate(model: str, instructions: str, input_text: str) -> str:
        response = client.responses.create(
            model=model,
            instructions=instructions,
            input=input_text,
            store=False,
        )
        return response.output_text

    return translate
