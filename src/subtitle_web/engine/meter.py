"""A metering wrapper around the OpenAI client used by the CLI engine.

The CLI calls ``client.chat.completions.create(...)``. This wrapper sits in
front of that call so the web job can, for every single HTTP request:

* refuse to start it (pause/cancel/shutdown, or the budget would be exceeded),
* durably record that it is in flight (so a crash leaves evidence of
  possibly-billed work instead of silently repeating it), and
* durably record reported token usage before the CLI validates the response
  (so usage from responses that later fail validation is still counted).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol

import openai

from .pricing import calculate_cost


@dataclass(frozen=True, slots=True)
class RequestEstimate:
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float | None
    target_count: int


class MeterHooks(Protocol):
    def before_request(self, estimate: RequestEstimate) -> int: ...

    def after_request(
        self,
        token: int,
        *,
        outcome: str,
        estimate: RequestEstimate,
        input_tokens: int = 0,
        output_tokens: int = 0,
        error: BaseException | None = None,
    ) -> None: ...


def estimate_request(kwargs: dict[str, Any]) -> RequestEstimate:
    """Estimate one chat request with the CLI's heuristics (chars/4 in, chars/3 out)."""
    model = str(kwargs.get("model", ""))
    messages = kwargs.get("messages") or []
    prompt_chars = sum(len(str(message.get("content", ""))) for message in messages)
    # The serialized prompt already contains the system prompt and JSON framing,
    # so chars/4 covers what the CLI models as PROMPT_OVERHEAD_TOKENS.
    input_tokens = max(1, prompt_chars // 4)
    output_chars = 0
    target_count = 0
    try:
        payload = json.loads(messages[-1]["content"])
        for item in payload.get("subtitles", []):
            if item.get("translate"):
                target_count += 1
                output_chars += len(str(item.get("text", "")))
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        output_chars = prompt_chars // 2
    output_tokens = max(1, output_chars // 3)
    return RequestEstimate(
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=calculate_cost(model, input_tokens, output_tokens),
        target_count=target_count,
    )


def _is_schema_violation(exc: openai.BadRequestError) -> bool:
    from subtranslate.translator import _is_schema_output_violation

    return _is_schema_output_violation(exc)


class _MeteredCompletions:
    def __init__(self, inner: Any, hooks: MeterHooks) -> None:
        self._inner = inner
        self._hooks = hooks

    def create(self, **kwargs: Any) -> Any:
        estimate = estimate_request(kwargs)
        token = self._hooks.before_request(estimate)
        try:
            response = self._inner.chat.completions.create(**kwargs)
        except openai.APIConnectionError as exc:  # includes APITimeoutError
            # The request may have reached OpenAI and been billed.
            self._hooks.after_request(token, outcome="uncertain", estimate=estimate, error=exc)
            raise
        except openai.BadRequestError as exc:
            outcome = "uncertain" if _is_schema_violation(exc) else "failed"
            self._hooks.after_request(token, outcome=outcome, estimate=estimate, error=exc)
            raise
        except openai.APIStatusError as exc:
            self._hooks.after_request(token, outcome="failed", estimate=estimate, error=exc)
            raise
        except BaseException as exc:
            self._hooks.after_request(token, outcome="uncertain", estimate=estimate, error=exc)
            raise
        usage = getattr(response, "usage", None)
        input_tokens = int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
        output_tokens = int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0
        self._hooks.after_request(
            token,
            outcome="response" if usage else "response_no_usage",
            estimate=estimate,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
        return response


class _Chat:
    def __init__(self, completions: _MeteredCompletions) -> None:
        self.completions = completions


class MeteredClient:
    """Duck-typed stand-in for ``openai.OpenAI`` exposing ``chat.completions.create``."""

    def __init__(self, inner: Any, hooks: MeterHooks) -> None:
        self.chat = _Chat(_MeteredCompletions(inner, hooks))


def make_openai_client(api_key: str, timeout_seconds: float) -> openai.OpenAI:
    # SDK-level retries are disabled so the CLI's own bounded retry loop is the
    # only retry layer and every HTTP attempt passes through the meter.
    return openai.OpenAI(api_key=api_key, timeout=timeout_seconds, max_retries=0)
