"""Abstract base class for LLM providers.

Mirrors FlexPal's `src/llm/base_provider.py` so the two codebases share a shape.
Two deliberate differences, both forced by current Claude models:

* No `temperature`. Claude 4.6+ either ignores it or rejects a non-default value
  outright (HTTP 400), and on API version 2026-10-21 every model rejects it.
  Thinking depth is controlled with `effort` instead, and an empty `effort`
  omits it entirely for models that do not support adaptive thinking.
* `json_schema` and `parsed`. This app needs schema-constrained JSON back, so the
  request carries a schema and the response carries the parsed object.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import AsyncIterator


@dataclass
class LLMResponse:
    """Standardized response from any LLM provider."""

    content: str
    model: str
    provider: str
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: float = 0.0
    cost_usd: float = 0.0
    finish_reason: str = "stop"
    parsed: dict | None = None
    metadata: dict = field(default_factory=dict)


@dataclass
class LLMRequest:
    """Standardized request to any LLM provider."""

    messages: list[dict]
    model: str = ""
    max_tokens: int = 2000
    # low | medium | high | max — trades thinking depth against cost.
    # Empty means the model is sent no thinking or effort configuration at all,
    # which is required for models that do not support adaptive thinking.
    effort: str = "low"
    system_prompt: str = ""
    # When set, the provider constrains the model to return exactly this schema.
    json_schema: dict | None = None
    metadata: dict = field(default_factory=dict)


class BaseLLMProvider(ABC):
    """Abstract base class for LLM providers."""

    def __init__(self, provider_name: str):
        self.provider_name = provider_name

    @abstractmethod
    async def generate(self, request: LLMRequest) -> LLMResponse:
        """Generate a response from the LLM."""

    @abstractmethod
    async def generate_stream(self, request: LLMRequest) -> AsyncIterator[str]:
        """Stream a response from the LLM."""

    @abstractmethod
    async def health_check(self) -> bool:
        """Check if the provider is available."""

    def _calculate_cost(
        self, model: str, input_tokens: int, output_tokens: int, cost_config: dict
    ) -> float:
        """Cost in USD from token usage. Unknown model -> 0.0 rather than a guess."""
        if model not in cost_config:
            return 0.0
        costs = cost_config[model]
        return (input_tokens / 1000 * costs.get("input", 0)) + (
            output_tokens / 1000 * costs.get("output", 0)
        )
