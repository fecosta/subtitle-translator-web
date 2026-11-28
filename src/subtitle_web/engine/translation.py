"""Translation adapter: the CLI engine with web-job hooks.

``translate_entries`` follows ``subtranslate.translator.translate`` step by
step (load, batch, checkpoint identity, resume, per-batch recursive
translation with the CLI's retry/split/singleton recovery, completeness
check, rebuild with original ids and timestamps). The differences are
limited to what a background job needs:

* the OpenAI client is supplied by the caller (a metered client);
* checkpoints live in the application's data directory;
* between batches the job's pause/cancel/shutdown state and remaining budget
  are checked;
* publication of the output is left to the caller (storage-safe publish).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from subtranslate import translator as cli_translator
from subtranslate.batching import make_batches
from subtranslate.checkpoint import (
    _settings_hash,
    build_identity,
    compute_source_hash,
    load_checkpoint,
    remove_checkpoint,
)
from subtranslate.config import Settings
from subtranslate.exceptions import SubtitleError, TranslationError
from subtranslate.models import Batch, SubtitleEntry
from subtranslate.srt import load_subtitles
from subtranslate.translator import DryRunInfo, get_dry_run_info

from .pricing import calculate_cost

__all__ = [
    "BudgetExceeded",
    "DryRunInfo",
    "EngineHooks",
    "EngineResult",
    "JobStop",
    "SourceChanged",
    "checkpoint_file",
    "dry_run",
    "make_settings",
    "remove_checkpoint",
    "translate_entries",
]


class JobStop(Exception):  # noqa: N818 - control-flow signal, not an error
    """Cooperative stop requested (``pause``, ``cancel`` or ``shutdown``).

    Deliberately not a ``ValueError``/``TranslationError`` subclass so the CLI
    retry and recovery code never swallows it.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class BudgetExceeded(Exception):  # noqa: N818 - control-flow signal
    """The next unit of paid work would exceed the authorized estimated budget."""


class SourceChanged(Exception):  # noqa: N818
    """The source subtitle no longer matches the approved plan."""


def make_settings(
    *,
    model: str,
    source_lang: str,
    target_lang: str,
    batch_size: int,
    api_key: str = "",
) -> Settings:
    return Settings(
        api_key=api_key,
        model=model,
        source_lang=source_lang,
        target_lang=target_lang,
        batch_size=batch_size,
    )


def dry_run(path: Path, settings: Settings) -> DryRunInfo:
    """CLI dry-run estimate (no API calls)."""
    return get_dry_run_info(path, settings)


def checkpoint_file(
    checkpoint_dir: Path, source_path: Path, settings: Settings, source_hash: str
) -> tuple[Path, dict[str, Any]]:
    """CLI checkpoint naming (``<sha256>-<settings hash>.json``) in the app data dir."""
    identity = build_identity(source_path, settings, source_hash)
    return checkpoint_dir / f"{source_hash}-{_settings_hash(identity)}.json", identity


def estimate_batch_cost(batch: Batch, model: str) -> float | None:
    """CLI heuristics applied to the entries actually sent for one batch."""
    input_tokens = (
        sum(cli_translator._estimate_tokens(entry.text) for entry in batch.entries)
        + cli_translator.PROMPT_OVERHEAD_TOKENS
    )
    output_tokens = (
        sum(len(entry.text) for entry in batch.entries if entry.id in batch.target_ids) // 3
    )
    return calculate_cost(model, input_tokens, output_tokens)


@dataclass(slots=True)
class EngineHooks:
    check_control: Callable[[], None]
    check_budget: Callable[[float | None], None]
    on_batch_done: Callable[[int, int, int], None]
    on_retry: Callable[[int, int], None] | None = None
    on_start: Callable[[int, int, int], None] | None = None


@dataclass(slots=True)
class EngineResult:
    entries: list[SubtitleEntry]
    source_entries: list[SubtitleEntry]
    total_entries: int
    batch_count: int
    resumed_entries: int
    duration_seconds: float
    checkpoint_path: Path


def translate_entries(
    source_path: Path,
    settings: Settings,
    *,
    client: Any,
    checkpoint_dir: Path,
    hooks: EngineHooks,
    expected_sha256: str | None = None,
) -> EngineResult:
    entries = load_subtitles(source_path)
    source_hash = compute_source_hash(source_path)
    if expected_sha256 is not None and source_hash != expected_sha256:
        raise SourceChanged("Source subtitle changed since the plan was approved")

    batches = make_batches(entries, settings.batch_size)
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    cp_path, identity = checkpoint_file(checkpoint_dir, source_path, settings, source_hash)
    expected_ids = {entry.id for entry in entries}
    translations: dict[int, str] = load_checkpoint(cp_path, identity, expected_ids)
    resumed = len(translations)

    if hooks.on_start is not None:
        hooks.on_start(len(entries), len(batches), resumed)

    start = time.perf_counter()
    try:
        for index, batch in enumerate(batches):
            missing_targets = batch.target_ids - translations.keys()
            if not missing_targets:
                hooks.on_batch_done(index + 1, len(batches), len(translations))
                continue

            hooks.check_control()
            batch_to_translate = batch
            if missing_targets != batch.target_ids:
                batch_to_translate = Batch(entries=batch.entries, target_ids=missing_targets)
            hooks.check_budget(estimate_batch_cost(batch_to_translate, settings.model))

            cli_translator._translate_batch_recursive(
                client,
                settings,
                batch_to_translate,
                index,
                len(batches),
                cp_path,
                identity,
                translations,
                retry_callback=hooks.on_retry,
            )
            hooks.on_batch_done(index + 1, len(batches), len(translations))
    except (JobStop, BudgetExceeded, TranslationError, SubtitleError):
        raise
    except Exception as exc:  # noqa: BLE001 - CLI parity: wrap unexpected errors
        raise TranslationError(f"Translation failed: {exc}") from exc

    if len(translations) != len(entries):
        raise TranslationError(
            f"Incomplete translation: {len(translations)}/{len(entries)} entries received."
        )

    return EngineResult(
        entries=cli_translator._build_translated_entries(entries, translations),
        source_entries=entries,
        total_entries=len(entries),
        batch_count=len(batches),
        resumed_entries=resumed,
        duration_seconds=time.perf_counter() - start,
        checkpoint_path=cp_path,
    )
