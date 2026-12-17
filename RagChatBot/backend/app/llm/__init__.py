"""LLM layer: provider abstraction, routing, cost tracking and guardrails."""

from functools import lru_cache

from app.config import Settings
from app.llm.router import LLMRouter, LLMRouterError

__all__ = ["LLMRouter", "LLMRouterError", "get_router"]


@lru_cache(maxsize=1)
def _build_router(
    aws_region: str, timeout_seconds: float, model_override: str, publish_cloudwatch: bool
) -> LLMRouter:
    return LLMRouter(
        aws_region=aws_region,
        timeout_seconds=timeout_seconds,
        model_override=model_override,
        publish_cloudwatch=publish_cloudwatch,
    )


def get_router(settings: Settings) -> LLMRouter:
    """One router per process. Holds the providers, cost tracker and guardrails."""
    return _build_router(
        settings.aws_region,
        settings.bedrock_timeout_seconds,
        settings.bedrock_model_id,
        settings.cloudwatch_metrics,
    )
