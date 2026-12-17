"""Tracks token usage, cost and latency per model and per task type.

Follows FlexPal's `src/llm/cost_tracker.py`. Two changes for this app:

* CloudWatch publishing is opt-in (`CLOUDWATCH_METRICS=true`). Publishing on by
  default would put a billed PutMetricData call behind every chat message.
* Records are capped, so a long-running process cannot grow the list without bound.
"""

import logging
import time
from collections import defaultdict
from dataclasses import asdict, dataclass

logger = logging.getLogger(__name__)

# Must match the cloudwatch:namespace condition on the task role's IAM policy
# (infra/terraform/modules/ecs/main.tf). A mismatch is denied on every call.
METRIC_NAMESPACE = "FlexPal/LLM"

MAX_RECORDS = 1000


@dataclass
class UsageRecord:
    timestamp: float
    provider: str
    model: str
    task_type: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: float


class CostTracker:
    def __init__(self, cost_config: dict | None = None, publish_cloudwatch: bool = False):
        self.cost_config = cost_config or {}
        self.publish_cloudwatch = publish_cloudwatch
        self.records: list[UsageRecord] = []
        self.model_usage: dict[str, dict] = defaultdict(
            lambda: {
                "total_tokens": 0,
                "total_cost": 0.0,
                "request_count": 0,
                "avg_latency_ms": 0.0,
            }
        )
        self._cw_client = None
        self._publish_warned = False

    def track(
        self,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float,
        latency_ms: float,
        task_type: str = "unknown",
    ) -> UsageRecord:
        record = UsageRecord(
            timestamp=time.time(),
            provider=provider,
            model=model,
            task_type=task_type,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
        )
        self.records.append(record)
        if len(self.records) > MAX_RECORDS:
            del self.records[: len(self.records) - MAX_RECORDS]

        usage = self.model_usage[model]
        usage["total_tokens"] += input_tokens + output_tokens
        usage["total_cost"] += cost_usd
        usage["request_count"] += 1
        n = usage["request_count"]
        usage["avg_latency_ms"] = (usage["avg_latency_ms"] * (n - 1) + latency_ms) / n

        logger.info(
            "Usage tracked: model=%s task=%s tokens=%d cost=$%.6f latency=%.0fms",
            model,
            task_type,
            input_tokens + output_tokens,
            cost_usd,
            latency_ms,
        )

        if self.publish_cloudwatch:
            self._publish_cloudwatch_metric(record)
        return record

    def get_model_usage(self) -> dict:
        return {model: dict(usage) for model, usage in self.model_usage.items()}

    def get_total_cost(self) -> float:
        return sum(usage["total_cost"] for usage in self.model_usage.values())

    def get_recent(self, limit: int = 20) -> list[dict]:
        return [asdict(record) for record in self.records[-limit:]]

    def _publish_cloudwatch_metric(self, record: UsageRecord) -> None:
        try:
            if self._cw_client is None:
                import boto3

                self._cw_client = boto3.client("cloudwatch")
            self._cw_client.put_metric_data(
                Namespace=METRIC_NAMESPACE,
                MetricData=[
                    {
                        "MetricName": "TokenUsage",
                        "Dimensions": [
                            {"Name": "Model", "Value": record.model},
                            {"Name": "TaskType", "Value": record.task_type},
                        ],
                        "Value": record.input_tokens + record.output_tokens,
                        "Unit": "Count",
                    },
                    {
                        "MetricName": "CostUSD",
                        "Dimensions": [{"Name": "Model", "Value": record.model}],
                        "Value": record.cost_usd,
                        "Unit": "None",
                    },
                    {
                        "MetricName": "Latency",
                        "Dimensions": [{"Name": "Model", "Value": record.model}],
                        "Value": record.latency_ms,
                        "Unit": "Milliseconds",
                    },
                ],
            )
        except Exception as exc:
            # Warned once, not per call: a denied namespace or a missing
            # permission fails every publish, and at debug level the metrics
            # simply never appear with nothing in the log to say why.
            if not self._publish_warned:
                self._publish_warned = True
                logger.warning(
                    "CloudWatch publish to %s failed; metrics will not be recorded: %s",
                    METRIC_NAMESPACE, exc,
                )
