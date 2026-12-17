"""RAGAS evaluation of the deployed pipeline, run as a one-off ECS task.

Runs each gold question through the real `RAGPipeline`, then scores the results
with RAGAS using Claude on Bedrock as the judge and Titan as the judge's
embedding model.

Two things here are deliberate and worth reading before changing them:

**Retrieval is also scored without an LLM.** Every gold item records the document
its answer came from, so `hit@1` and `hit@k` are computed by comparing source
ids. That number is exact and free, where LLM-judged scores are neither. When a
judged metric and hit@k disagree, trust hit@k.

**The judge is Haiku, not Sonnet.** The judging work is classification against
supplied text -- is this statement supported, is this chunk relevant -- not
open-ended reasoning, and it runs 6-12 times per question. Sonnet would multiply
the bill several-fold for a verdict on a question that has a known answer.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# Bedrock's Converse API reports a completed generation as "end_turn".
# RAGAS 0.4 only recognises {"stop", "STOP", "MAX_TOKENS", "eos_token"} and
# raises LLMDidNotFinishException on anything else, so every judge call fails
# with a message telling you to raise max_tokens -- which is not the problem and
# does not help. LangchainLLMWrapper takes this hook for exactly this case.
BEDROCK_FINISHED = frozenset(
    {"end_turn", "stop", "stop_sequence", "max_tokens", "tool_use", "content_filtered"}
)


def bedrock_is_finished(result) -> bool:
    for generations in result.generations:
        for generation in generations:
            meta = dict(generation.generation_info or {})
            message = getattr(generation, "message", None)
            meta.update(getattr(message, "response_metadata", {}) or {})
            reason = (
                meta.get("normalized_finish_reason")
                or meta.get("finish_reason")
                or meta.get("stopReason")
            )
            if reason is not None and str(reason).lower() not in BEDROCK_FINISHED:
                return False
    return True


# Columns of the RAGAS dataframe that are inputs, not scores.
RAGAS_INPUT_COLUMNS = frozenset(
    {"user_input", "retrieved_contexts", "reference_contexts", "response", "reference"}
)


def aggregate_scores(frame, rows: list["EvalRow"]) -> dict:
    """Mean of each metric column, and how many samples that mean is over.

    Taken from the dataframe rather than from `dict(result)`: EvaluationResult
    indexes by integer position, so dict() iterates it as a sequence of samples
    and raises KeyError: 0.
    """
    metric_columns = [c for c in frame.columns if c not in RAGAS_INPUT_COLUMNS]

    # Per-row scores, so a bad aggregate can be traced back to a question.
    for row, (_, record) in zip(rows, frame.iterrows()):
        row.scores = {
            c: (None if record[c] != record[c] else float(record[c])) for c in metric_columns
        }

    aggregates: dict = {}
    for column in metric_columns:
        values = frame[column].dropna()
        # A metric every sample failed reports None, not 0.0: those mean
        # different things, and 0.0 would read as "the pipeline is broken".
        aggregates[column] = round(float(values.mean()), 4) if len(values) else None
        aggregates[f"{column}__scored"] = int(len(values))
    return aggregates


def _claim_of(source_id: str) -> str:
    """Claim ids are 'C-1001:C-1001-fnol'. Confluence ids carry no claim."""
    return source_id.split(":", 1)[0] if ":" in source_id else ""


@dataclass
class EvalRow:
    question: str
    reference: str
    claim: str
    field_name: str
    gold_source_id: str
    answer: str
    contexts: list[str] = field(default_factory=list)
    context_source_ids: list[str] = field(default_factory=list)
    grounded: bool = False
    retrieved: int = 0
    hit_at_1: bool = False
    hit_at_k: bool = False
    # Document-level hit is strict: a fact like "claim status" appears in the
    # FNOL, the adjuster report and the settlement letter, so retrieving the
    # right claim's settlement letter when the gold document is its FNOL is
    # scored a miss even though the answer was there. Claim-level hit separates
    # "found the claim, wrong document" from "found the wrong claim entirely" --
    # different defects needing different fixes.
    claim_hit_at_k: bool = False
    latency_ms: int = 0
    cost_usd: float = 0.0
    error: str | None = None
    scores: dict = field(default_factory=dict)


@dataclass
class EvalReport:
    started_at: str = ""
    finished_at: str = ""
    duration_s: float = 0.0
    questions: int = 0
    answered: int = 0
    errors: int = 0
    grounded: int = 0
    hit_at_1: float = 0.0
    hit_at_k: float = 0.0
    claim_hit_at_k: float = 0.0
    pipeline_cost_usd: float = 0.0
    judge_model: str = ""
    ragas: dict = field(default_factory=dict)
    gold_set: dict = field(default_factory=dict)
    rows: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_s": round(self.duration_s, 1),
            "questions": self.questions,
            "answered": self.answered,
            "errors": self.errors,
            "grounded": self.grounded,
            "hit_at_1": round(self.hit_at_1, 4),
            "hit_at_k": round(self.hit_at_k, 4),
            "claim_hit_at_k": round(self.claim_hit_at_k, 4),
            "pipeline_cost_usd": round(self.pipeline_cost_usd, 6),
            "judge_model": self.judge_model,
            "ragas": self.ragas,
            "gold_set": self.gold_set,
            "rows": self.rows,
        }


class RagasEvaluator:
    def __init__(
        self,
        pipeline,
        judge_model_id: str,
        embed_model_id: str,
        aws_region: str = "us-east-1",
        access_roles: list[str] | None = None,
        max_concurrency: int = 4,
    ):
        self.pipeline = pipeline
        self.judge_model_id = judge_model_id
        self.embed_model_id = embed_model_id
        self.aws_region = aws_region
        self.access_roles = access_roles
        self.max_concurrency = max_concurrency

    # ---- stage 1: run the real pipeline -------------------------------------

    async def collect(self, items) -> list[EvalRow]:
        import asyncio

        semaphore = asyncio.Semaphore(self.max_concurrency)

        async def one(item) -> EvalRow:
            row = EvalRow(
                question=item.question,
                reference=item.reference,
                claim=item.claim,
                field_name=item.field_name,
                gold_source_id=item.source_id,
                answer="",
            )
            async with semaphore:
                started = time.perf_counter()
                try:
                    result = await self.pipeline.answer(
                        item.question, history=[], access_roles=self.access_roles
                    )
                except Exception as exc:  # noqa: BLE001 - one bad question must not end the run
                    row.error = f"{type(exc).__name__}: {exc}"
                    logger.warning("pipeline failed on %r: %s", item.question, exc)
                    return row
                row.latency_ms = round((time.perf_counter() - started) * 1000)

            row.answer = result.answer
            row.grounded = result.grounded
            row.retrieved = result.retrieved
            row.contexts = [c["content"] for c in result.contexts]
            row.context_source_ids = [c.get("source_id", "") for c in result.contexts]
            row.cost_usd = float(result.usage.get("total_cost_usd", 0.0) or 0.0)
            row.hit_at_1 = bool(row.context_source_ids[:1] == [item.source_id])
            row.hit_at_k = item.source_id in row.context_source_ids
            row.claim_hit_at_k = item.claim in {
                _claim_of(source_id) for source_id in row.context_source_ids
            }
            return row

        return list(await asyncio.gather(*(one(item) for item in items)))

    # ---- stage 2: judge ------------------------------------------------------

    def _judge(self):
        from langchain_aws import BedrockEmbeddings, ChatBedrockConverse
        from ragas.embeddings import LangchainEmbeddingsWrapper
        from ragas.llms import LangchainLLMWrapper

        llm = LangchainLLMWrapper(
            ChatBedrockConverse(
                model=self.judge_model_id,
                region_name=self.aws_region,
                temperature=0,
                max_tokens=4096,
            ),
            is_finished_parser=bedrock_is_finished,
        )
        embeddings = LangchainEmbeddingsWrapper(
            BedrockEmbeddings(model_id=self.embed_model_id, region_name=self.aws_region)
        )
        return llm, embeddings

    def score(self, rows: list[EvalRow]) -> dict:
        """Score the rows that produced an answer. Returns aggregate metrics."""
        from ragas import EvaluationDataset, SingleTurnSample, evaluate
        from ragas.metrics import (
            Faithfulness,
            LLMContextPrecisionWithReference,
            LLMContextRecall,
            ResponseRelevancy,
        )

        scorable = [r for r in rows if r.error is None and r.contexts]
        if not scorable:
            logger.warning("nothing to score: every question errored or retrieved nothing")
            return {}

        dataset = EvaluationDataset(
            samples=[
                SingleTurnSample(
                    user_input=r.question,
                    retrieved_contexts=r.contexts,
                    response=r.answer,
                    reference=r.reference,
                )
                for r in scorable
            ]
        )

        llm, embeddings = self._judge()
        result = evaluate(
            dataset=dataset,
            metrics=[
                Faithfulness(),
                ResponseRelevancy(),
                LLMContextRecall(),
                LLMContextPrecisionWithReference(),
            ],
            llm=llm,
            embeddings=embeddings,
            # One judge failure must not discard a whole run's worth of calls.
            raise_exceptions=False,
        )

        return aggregate_scores(result.to_pandas(), scorable)

    # ---- orchestration -------------------------------------------------------

    async def run(self, items, gold_stats: dict | None = None) -> EvalReport:
        report = EvalReport(
            started_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            questions=len(items),
            judge_model=self.judge_model_id,
            gold_set=gold_stats or {},
        )
        started = time.perf_counter()

        rows = await self.collect(items)
        report.answered = sum(1 for r in rows if r.error is None)
        report.errors = sum(1 for r in rows if r.error is not None)
        report.grounded = sum(1 for r in rows if r.grounded)
        report.pipeline_cost_usd = sum(r.cost_usd for r in rows)
        if rows:
            report.hit_at_1 = sum(r.hit_at_1 for r in rows) / len(rows)
            report.hit_at_k = sum(r.hit_at_k for r in rows) / len(rows)
            report.claim_hit_at_k = sum(r.claim_hit_at_k for r in rows) / len(rows)

        report.ragas = self.score(rows)

        report.duration_s = time.perf_counter() - started
        report.finished_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        report.rows = [
            {
                "question": r.question,
                "reference": r.reference,
                "answer": r.answer,
                "claim": r.claim,
                "field": r.field_name,
                "gold_source_id": r.gold_source_id,
                "context_source_ids": r.context_source_ids,
                "grounded": r.grounded,
                "hit_at_1": r.hit_at_1,
                "hit_at_k": r.hit_at_k,
                "claim_hit_at_k": r.claim_hit_at_k,
                "latency_ms": r.latency_ms,
                "cost_usd": round(r.cost_usd, 6),
                "error": r.error,
                "scores": r.scores,
            }
            for r in rows
        ]
        return report


def publish_metrics(report: EvalReport, namespace: str, aws_region: str) -> bool:
    """Send the aggregates to CloudWatch so runs are comparable over time."""
    import boto3

    data = [
        {"MetricName": "HitAt1", "Value": report.hit_at_1, "Unit": "None"},
        {"MetricName": "HitAtK", "Value": report.hit_at_k, "Unit": "None"},
        {"MetricName": "ClaimHitAtK", "Value": report.claim_hit_at_k, "Unit": "None"},
        {
            "MetricName": "GroundedRate",
            "Value": (report.grounded / report.questions) if report.questions else 0.0,
            "Unit": "None",
        },
    ]
    for name, value in (report.ragas or {}).items():
        if value is None:
            continue
        metric = "".join(part.title() for part in str(name).split("_"))
        data.append({"MetricName": metric, "Value": float(value), "Unit": "None"})

    try:
        boto3.client("cloudwatch", region_name=aws_region).put_metric_data(
            Namespace=namespace, MetricData=data
        )
        return True
    except Exception as exc:  # noqa: BLE001 - a results file on disk is the real output
        logger.warning("CloudWatch publish to %s failed: %s", namespace, exc)
        return False


def upload_report(report: EvalReport, bucket: str, aws_region: str) -> str | None:
    """Write the report to S3. Returns the key, or None if there is no bucket."""
    if not bucket:
        return None
    import boto3

    key = f"runs/{time.strftime('%Y/%m/%d', time.gmtime())}/ragas-{int(time.time())}.json"
    boto3.client("s3", region_name=aws_region).put_object(
        Bucket=bucket,
        Key=key,
        Body=json.dumps(report.to_dict(), indent=2).encode("utf-8"),
        ContentType="application/json",
    )
    return key
