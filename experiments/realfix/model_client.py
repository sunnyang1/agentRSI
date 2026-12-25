"""OpenAI-compatible model calls and auditable resource accounting for RealFix."""

from __future__ import annotations

import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from experiments.realfix import RealFixError

MAX_ATTEMPTS = 3
RETRY_DELAYS = (4.0, 15.0)
_RETRYABLE_NAMES = {
    "APIConnectionError",
    "APITimeoutError",
    "InternalServerError",
    "RateLimitError",
}


def _is_retryable(exc: Exception) -> bool:
    """Classify by name so the client can stay import-agnostic."""
    return type(exc).__name__ in _RETRYABLE_NAMES


def _token_count(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise RealFixError("model usage token counts must be non-negative integers")
    return value


@dataclass(frozen=True)
class ModelUsage:
    """Token counts reported by the model provider, never locally estimated."""

    prompt_tokens: int
    completion_tokens: int
    total_tokens: int

    def __post_init__(self) -> None:
        values = (self.prompt_tokens, self.completion_tokens, self.total_tokens)
        for value in values:
            _token_count(value)
        if self.total_tokens != self.prompt_tokens + self.completion_tokens:
            raise RealFixError(
                "model usage total_tokens must equal prompt_tokens plus completion_tokens"
            )


@dataclass(frozen=True)
class ModelReply:
    """A text completion together with its measured usage and raw SDK response."""

    text: str
    usage: ModelUsage
    raw_response: dict[str, Any]


class OpenAICompatibleClient:
    """Minimal synchronous chat-completions client with deterministic decoding inputs."""

    def __init__(
        self,
        model: str,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 60.0,
        temperature: float = 0.0,
        top_p: float = 1.0,
        max_tokens: int = 1024,
        extra_body: Mapping[str, Any] | None = None,
        reasoning_effort: str | None = None,
        client: Any | None = None,
    ) -> None:
        if not isinstance(model, str) or not model.strip():
            raise RealFixError("model must be a non-empty string")
        self.model = model
        self.base_url = base_url
        self.timeout = timeout
        self.temperature = temperature
        self.top_p = top_p
        self.max_tokens = _positive_integer(max_tokens, "max_tokens")
        if extra_body is not None and not isinstance(extra_body, Mapping):
            raise RealFixError("extra_body must be a mapping or None")
        self.extra_body = dict(extra_body) if extra_body is not None else None
        if reasoning_effort is not None and reasoning_effort not in {"low", "high", "max"}:
            raise RealFixError("reasoning_effort must be one of low, high, max")
        self.reasoning_effort = reasoning_effort
        self._api_key = api_key
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                from openai import OpenAI
            except ImportError as exc:
                raise RealFixError(
                    "OpenAICompatibleClient requires the optional 'openai' package"
                ) from exc
            options: dict[str, Any] = {"timeout": self.timeout}
            if self.base_url is not None:
                options["base_url"] = self.base_url
            if self._api_key is not None:
                options["api_key"] = self._api_key
            self._client = OpenAI(**options)
        return self._client

    def _create_with_retries(self, options: dict[str, Any]) -> Any:
        """Retry transient provider failures; a retry is one logical model call."""
        last_error: Exception | None = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                return self._get_client().chat.completions.create(**options)
            except Exception as exc:  # noqa: BLE001 - classified by name below
                if not _is_retryable(exc) or attempt == MAX_ATTEMPTS - 1:
                    raise
                last_error = exc
                time.sleep(RETRY_DELAYS[attempt])
        assert last_error is not None
        raise last_error

    def generate(
        self,
        messages: Sequence[Mapping[str, Any]],
        seed: int,
        max_tokens: int | None = None,
        reasoning_effort: str | None = None,
    ) -> ModelReply:
        """Generate one reply and require complete, internally consistent provider usage.

        ``reasoning_effort`` overrides the client's configured effort for this
        call only; ``None`` keeps the configured effort.
        """
        completion_limit = (
            self.max_tokens if max_tokens is None else _positive_integer(max_tokens, "max_tokens")
        )
        if reasoning_effort is None:
            effort = self.reasoning_effort
        elif reasoning_effort in {"low", "high", "max"}:
            effort = reasoning_effort
        else:
            raise RealFixError("reasoning_effort must be one of low, high, max")
        options: dict[str, Any] = {
            "model": self.model,
            "messages": list(messages),
            "seed": seed,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "max_tokens": completion_limit,
        }
        if self.extra_body is not None:
            options["extra_body"] = self.extra_body
        if effort is not None:
            options["reasoning_effort"] = effort
        response = self._create_with_retries(options)

        try:
            text = response.choices[0].message.content
        except (AttributeError, IndexError, TypeError) as exc:
            raise RealFixError("model response did not contain a chat completion choice") from exc
        if not isinstance(text, str):
            raise RealFixError("model response message content must be text")

        raw_usage = getattr(response, "usage", None)
        if raw_usage is None:
            raise RealFixError("model response did not include token usage")
        usage = ModelUsage(
            prompt_tokens=_token_count(getattr(raw_usage, "prompt_tokens", None)),
            completion_tokens=_token_count(getattr(raw_usage, "completion_tokens", None)),
            total_tokens=_token_count(getattr(raw_usage, "total_tokens", None)),
        )
        raw_response = response.model_dump(mode="json")
        if not isinstance(raw_response, dict):
            raise RealFixError("model response model_dump() must return a dictionary")
        return ModelReply(text=text, usage=usage, raw_response=raw_response)


class UsageLedger:
    """Retain actual model usage and wall time while enforcing hard call and token caps."""

    def __init__(
        self,
        token_budget: int,
        model_call_budget: int,
        prompt_cost_per_million: float | None = None,
        completion_cost_per_million: float | None = None,
    ) -> None:
        self.token_budget = _positive_integer(token_budget, "token_budget")
        self.model_call_budget = _positive_integer(model_call_budget, "model_call_budget")
        self.prompt_cost_per_million = _optional_non_negative_number(
            prompt_cost_per_million, "prompt_cost_per_million"
        )
        self.completion_cost_per_million = _optional_non_negative_number(
            completion_cost_per_million, "completion_cost_per_million"
        )
        self._records: list[tuple[ModelUsage, float]] = []

    @property
    def records(self) -> tuple[tuple[ModelUsage, float], ...]:
        """Return immutable snapshots of each recorded call's usage and wall time."""
        return tuple(self._records)

    @property
    def calls(self) -> int:
        return len(self._records)

    @property
    def prompt_tokens(self) -> int:
        return sum(usage.prompt_tokens for usage, _ in self._records)

    @property
    def completion_tokens(self) -> int:
        return sum(usage.completion_tokens for usage, _ in self._records)

    @property
    def total_tokens(self) -> int:
        return sum(usage.total_tokens for usage, _ in self._records)

    @property
    def wall_time(self) -> float:
        return sum(wall_time for _, wall_time in self._records)

    @property
    def remaining_tokens(self) -> int:
        return max(0, self.token_budget - self.total_tokens)

    @property
    def budget_exceeded(self) -> bool:
        """Report actual overruns; reaching a cap exactly is not itself an overrun."""
        return self.total_tokens > self.token_budget or self.calls > self.model_call_budget

    @property
    def cost(self) -> float | None:
        """Compute cost only when both provider prices are known."""
        if self.prompt_cost_per_million is None or self.completion_cost_per_million is None:
            return None
        return (
            self.prompt_tokens * self.prompt_cost_per_million
            + self.completion_tokens * self.completion_cost_per_million
        ) / 1_000_000

    def assert_can_call(self) -> None:
        """Reject a new call once either actual resource cap has been reached."""
        if self.calls >= self.model_call_budget:
            raise RealFixError("RealFix model call budget exhausted")
        if self.total_tokens >= self.token_budget:
            raise RealFixError("RealFix token budget exhausted")

    def next_max_tokens(self, requested: int) -> int:
        """Cap a requested completion length by the remaining total-token budget."""
        requested_limit = _positive_integer(requested, "requested max_tokens")
        return min(requested_limit, self.remaining_tokens)

    def record(self, usage: ModelUsage, wall_time: float) -> None:
        """Record an actual call without truncating an over-budget result."""
        if not isinstance(usage, ModelUsage):
            raise RealFixError("recorded usage must be a ModelUsage instance")
        elapsed = _non_negative_number(wall_time, "wall_time")
        self._records.append((usage, elapsed))

    def summary(self) -> dict[str, Any]:
        """Return aggregate measured consumption, retaining any actual overrun."""
        return {
            "calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "wall_time": self.wall_time,
            "cost": self.cost,
            "budget_exceeded": self.budget_exceeded,
        }


def _positive_integer(value: Any, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise RealFixError(f"{name} must be a positive integer")
    return value


def _non_negative_number(value: Any, name: str) -> float:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(value)
        or value < 0
    ):
        raise RealFixError(f"{name} must be a finite non-negative number")
    return float(value)


def _optional_non_negative_number(value: Any, name: str) -> float | None:
    if value is None:
        return None
    return _non_negative_number(value, name)
