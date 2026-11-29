"""Models, languages and cost helpers built on the CLI's pricing table."""

from __future__ import annotations

import re
from typing import Any

from subtranslate import translator as cli_translator
from subtranslate.config import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_MODEL,
    DEFAULT_SOURCE_LANG,
    DEFAULT_TARGET_LANG,
    MODEL_PRICING,
)

__all__ = [
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_MODEL",
    "DEFAULT_SOURCE_LANG",
    "DEFAULT_TARGET_LANG",
    "MAX_BATCH_SIZE",
    "calculate_cost",
    "pricing_for",
    "supported_languages",
    "supported_models",
    "validate_language",
]

# The CLI's ``--batch-size`` option accepts 1..200.
MAX_BATCH_SIZE = 200

_LANGUAGES: list[tuple[str, str]] = [
    ("en", "English"),
    ("pt-BR", "Portuguese (Brazil)"),
    ("pt", "Portuguese"),
    ("es", "Spanish"),
    ("fr", "French"),
    ("de", "German"),
    ("it", "Italian"),
    ("nl", "Dutch"),
    ("ja", "Japanese"),
    ("ko", "Korean"),
    ("zh", "Chinese"),
]
_LANG_RE = re.compile(r"^[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})?$")


def supported_languages() -> list[dict[str, str]]:
    return [{"code": code, "name": name} for code, name in _LANGUAGES]


def validate_language(tag: str) -> str:
    tag = (tag or "").strip()
    if not _LANG_RE.match(tag):
        raise ValueError(f"Unsupported language tag: {tag!r}")
    return tag


def supported_models(extra_models: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    models: list[dict[str, Any]] = []
    for name, price in MODEL_PRICING.items():
        models.append(
            {
                "name": name,
                "pricing_known": True,
                "input_per_million": price["input"],
                "output_per_million": price["output"],
                "default": name == DEFAULT_MODEL,
            }
        )
    for name in extra_models:
        if name not in MODEL_PRICING:
            models.append(
                {
                    "name": name,
                    "pricing_known": False,
                    "input_per_million": None,
                    "output_per_million": None,
                    "default": False,
                }
            )
    return models


def model_allowed(model: str, extra_models: tuple[str, ...] = ()) -> bool:
    return model in MODEL_PRICING or model in extra_models


def pricing_for(model: str) -> dict[str, float] | None:
    price = MODEL_PRICING.get(model)
    return dict(price) if price else None


def calculate_cost(model: str, input_tokens: int, output_tokens: int) -> float | None:
    """CLI cost formula: USD per 1M tokens; ``None`` when pricing is unknown."""
    return cli_translator._calculate_cost(model, input_tokens, output_tokens)
