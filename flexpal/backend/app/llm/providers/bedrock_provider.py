"""Amazon Bedrock provider.

Uses the official Anthropic SDK's Bedrock client rather than raw boto3/InvokeModel,
so structured outputs, adaptive thinking and effort are first-class instead of
hand-built JSON bodies. Credentials come from the standard AWS chain.
"""

import json
import logging
import time
from typing import AsyncIterator

import anthropic

from app.llm.base_provider import BaseLLMProvider, LLMRequest, LLMResponse

logger = logging.getLogger(__name__)


class BedrockProvider(BaseLLMProvider):
    def __init__(self, aws_region: str, timeout_seconds: float, cost_config: dict | None = None):
        super().__init__("bedrock")
        self.aws_region = aws_region
        self.cost_config = cost_config or {}
        self._client = anthropic.AsyncAnthropicBedrock(
            aws_region=aws_region,
            timeout=timeout_seconds,
        )

    def _build_kwargs(self, request: LLMRequest) -> dict:
        kwargs: dict = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "messages": request.messages,
        }

        # Adaptive thinking, and the effort that tunes it, are not accepted by
        # every model: Haiku 4.5 rejects the pair outright with HTTP 400
        # ("adaptive thinking is not supported on this model"). An empty effort
        # in the routing table means "send neither", which is what makes a model
        # without thinking usable as a fallback for one that has it.
        output_config: dict = {}
        if request.effort:
            kwargs["thinking"] = {"type": "adaptive"}
            output_config["effort"] = request.effort

        if request.json_schema is not None:
            output_config["format"] = {
                "type": "json_schema",
                "schema": request.json_schema,
            }
        if output_config:
            kwargs["output_config"] = output_config

        if request.system_prompt:
            kwargs["system"] = request.system_prompt
        return kwargs

    async def generate(self, request: LLMRequest) -> LLMResponse:
        started = time.perf_counter()
        response = await self._client.messages.create(**self._build_kwargs(request))
        latency_ms = (time.perf_counter() - started) * 1000

        content = next((b.text for b in response.content if b.type == "text"), "")
        parsed = None
        if request.json_schema is not None and content:
            try:
                parsed = json.loads(content)
            except json.JSONDecodeError:
                logger.warning("Model returned non-JSON content despite a json_schema format")

        input_tokens = response.usage.input_tokens
        output_tokens = response.usage.output_tokens

        return LLMResponse(
            content=content,
            # The inference profile ID we asked for, not response.model: Bedrock
            # echoes back a bare name ("claude-sonnet-4-6") that matches neither
            # the routing table nor the cost config, which would scatter usage
            # across two keys for the same model.
            model=request.model,
            provider=self.provider_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            cost_usd=self._calculate_cost(
                request.model, input_tokens, output_tokens, self.cost_config
            ),
            finish_reason=response.stop_reason or "stop",
            parsed=parsed,
            metadata={
                "region": self.aws_region,
                "request_id": response._request_id,
                "reported_model": response.model,
            },
        )

    async def generate_stream(self, request: LLMRequest) -> AsyncIterator[str]:
        async with self._client.messages.stream(**self._build_kwargs(request)) as stream:
            async for text in stream.text_stream:
                yield text

    async def health_check(self) -> bool:
        """Credential resolution only — deliberately makes no billable Bedrock call."""
        try:
            import boto3

            return boto3.session.Session(region_name=self.aws_region).get_credentials() is not None
        except Exception:
            logger.info("AWS credentials could not be resolved", exc_info=True)
            return False
