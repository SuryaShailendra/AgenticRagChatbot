"""LLM Router — multi-model routing engine.

Follows FlexPal's `src/llm/router.py`:

    message -> classify -> select model -> generate -> track cost -> return
                                 |  (on failure)
                                 +-> fallback chain

One deliberate difference: classification is rule-based, not a model call.
FlexPal spends a whole Haiku round-trip classifying each query, which it earns
back across a broad RAG workload. This app has two task types and knows which one
it is from the caller, so an extra round-trip would roughly double the cost and
latency of every chat message to learn something already known.
"""

import logging
from pathlib import Path

import yaml

from app.llm.base_provider import BaseLLMProvider, LLMRequest, LLMResponse
from app.llm.cost_tracker import CostTracker
from app.llm.guardrails import Guardrails
from app.llm.providers.bedrock_provider import BedrockProvider

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path(__file__).parent / "model_config.yaml"


class LLMRouterError(RuntimeError):
    """Every candidate model failed.

    `primary_error` is the exception from the first (preferred) model, which is
    what the caller should map to an HTTP status — the fallback failures are
    usually the same cause repeated.
    """

    def __init__(self, attempts: list[tuple[str, Exception]]):
        self.attempts = attempts
        self.primary_error = attempts[0][1] if attempts else None
        detail = "; ".join(f"{model}: {type(exc).__name__}" for model, exc in attempts)
        super().__init__(f"All LLM candidates failed — {detail}")


class LLMRouter:
    def __init__(
        self,
        aws_region: str,
        timeout_seconds: float,
        config_path: str | Path | None = None,
        publish_cloudwatch: bool = False,
        model_override: str = "",
    ):
        self.model_override = model_override
        with open(config_path or DEFAULT_CONFIG_PATH) as handle:
            self.config = yaml.safe_load(handle)

        cost_config = self.config.get("cost_per_1k_tokens", {})
        self.providers: dict[str, BaseLLMProvider] = {}
        self._init_providers(aws_region, timeout_seconds, cost_config)

        self.cost_tracker = CostTracker(cost_config, publish_cloudwatch=publish_cloudwatch)
        self.guardrails = Guardrails(self.config.get("guardrails", {}))

    def _init_providers(self, aws_region: str, timeout_seconds: float, cost_config: dict) -> None:
        try:
            self.providers["bedrock"] = BedrockProvider(
                aws_region=aws_region,
                timeout_seconds=timeout_seconds,
                cost_config=cost_config,
            )
            logger.info("Bedrock provider initialized (region=%s)", aws_region)
        except Exception as exc:
            logger.warning("Bedrock provider unavailable: %s", exc)

    def get_model_config(self, task_type: str) -> dict:
        routing = self.config["models"].get("routing", {})
        config = dict(routing.get(task_type, self.config["models"]["default"]))
        if self.model_override:
            # BEDROCK_MODEL_ID in .env wins over the routing table, so switching
            # models stays a one-line change. The fallback chain is unaffected.
            config["model_id"] = self.model_override
        return config

    def _candidates(self, task_type: str) -> list[dict]:
        """Primary model for this task, then the fallback chain, de-duplicated."""
        candidates = [self.get_model_config(task_type)]
        candidates.extend(self.config["models"].get("fallback_chain", []))

        seen: set[tuple[str, str]] = set()
        unique = []
        for candidate in candidates:
            key = (candidate["provider"], candidate["model_id"])
            if key not in seen:
                seen.add(key)
                unique.append(candidate)
        return unique

    async def generate(
        self,
        message: str,
        task_type: str,
        system_prompt: str = "",
        json_schema: dict | None = None,
    ) -> LLMResponse:
        """Route one message, with fallback, and record what it cost."""
        attempts: list[tuple[str, Exception]] = []

        for candidate in self._candidates(task_type):
            provider_key = candidate["provider"]
            model_id = candidate["model_id"]
            provider = self.providers.get(provider_key)
            if provider is None:
                continue

            request = LLMRequest(
                messages=[{"role": "user", "content": message}],
                model=model_id,
                max_tokens=candidate.get("max_tokens", 2000),
                effort=candidate.get("effort", "low"),
                system_prompt=system_prompt,
                json_schema=json_schema,
            )

            try:
                if attempts:
                    logger.info("Falling back to %s/%s", provider_key, model_id)
                response = await provider.generate(request)
            except Exception as exc:
                logger.warning("%s/%s failed: %s", provider_key, model_id, exc)
                attempts.append((model_id, exc))
                continue

            self.cost_tracker.track(
                provider=response.provider,
                model=response.model,
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                cost_usd=response.cost_usd,
                latency_ms=response.latency_ms,
                task_type=task_type,
            )
            return response

        raise LLMRouterError(attempts)

    async def health_check(self) -> dict[str, bool]:
        results = {}
        for name, provider in self.providers.items():
            try:
                results[name] = await provider.health_check()
            except Exception:
                results[name] = False
        return results

    def get_available_models(self) -> list[dict]:
        return [
            {
                "task_type": task_type,
                "provider": config["provider"],
                "model_id": config["model_id"],
                "description": config.get("description", ""),
            }
            for task_type, config in self.config["models"].get("routing", {}).items()
        ]
