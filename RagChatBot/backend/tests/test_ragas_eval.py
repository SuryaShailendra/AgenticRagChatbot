"""Evaluator mechanics: the parts that must be right before any judging happens."""

import pytest

from app.eval.gold_set import GoldItem
from app.eval.ragas_eval import EvalReport, RagasEvaluator, bedrock_is_finished


class _Gen:
    def __init__(self, info=None, meta=None):
        self.generation_info = info
        self.message = type("M", (), {"response_metadata": meta or {}})()


class _Result:
    def __init__(self, *gens):
        self.generations = [list(gens)]


def test_bedrock_end_turn_counts_as_finished():
    """The whole reason the hook exists: ragas does not know 'end_turn'."""
    assert bedrock_is_finished(_Result(_Gen(meta={"finish_reason": "end_turn"})))


def test_normalized_reason_is_preferred():
    assert bedrock_is_finished(
        _Result(_Gen(meta={"finish_reason": "weird", "normalized_finish_reason": "stop"}))
    )


def test_truncation_is_still_reported_as_unfinished():
    assert not bedrock_is_finished(_Result(_Gen(meta={"finish_reason": "guardrail_intervened"})))


def test_missing_metadata_is_treated_as_finished():
    """No reason at all means the provider did not say; do not fail the run."""
    assert bedrock_is_finished(_Result(_Gen()))


def test_every_generation_must_be_finished():
    assert not bedrock_is_finished(
        _Result(_Gen(meta={"finish_reason": "end_turn"}), _Gen(meta={"finish_reason": "oops"}))
    )


# --- retrieval scoring, which must not involve a model -----------------------


class _FakeResult:
    def __init__(self, contexts, answer="an answer", grounded=True):
        self.answer = answer
        self.grounded = grounded
        self.retrieved = len(contexts)
        self.contexts = [{"content": f"text {s}", "source_id": s} for s in contexts]
        self.usage = {"total_cost_usd": 0.001}


class _FakePipeline:
    def __init__(self, contexts_by_question):
        self.contexts_by_question = contexts_by_question
        self.calls = []

    async def answer(self, question, history=None, access_roles=None, source_filter=None):
        self.calls.append(question)
        return _FakeResult(self.contexts_by_question[question])


def _item(source_id="C-1000:fnol"):
    return GoldItem(
        question="What is the current reserve on claim C-1000?",
        reference="EUR 0.00",
        claim="C-1000",
        field_name="reserve",
        source_id=source_id,
    )


def _evaluator(pipeline):
    return RagasEvaluator(pipeline=pipeline, judge_model_id="judge", embed_model_id="embed")


@pytest.mark.asyncio
async def test_hit_at_1_when_the_gold_document_ranks_first():
    item = _item()
    pipeline = _FakePipeline({item.question: ["C-1000:fnol", "C-1057:fnol"]})
    rows = await _evaluator(pipeline).collect([item])
    assert rows[0].hit_at_1 and rows[0].hit_at_k


@pytest.mark.asyncio
async def test_hit_at_k_but_not_at_1_when_it_ranks_lower():
    item = _item()
    pipeline = _FakePipeline({item.question: ["C-1057:fnol", "C-1000:fnol"]})
    rows = await _evaluator(pipeline).collect([item])
    assert not rows[0].hit_at_1
    assert rows[0].hit_at_k


@pytest.mark.asyncio
async def test_miss_when_the_gold_document_is_absent():
    """The live failure mode: near-identical claims crowd out the right one."""
    item = _item()
    pipeline = _FakePipeline({item.question: ["C-1057:fnol", "C-1021:fnol", "C-1035:fnol"]})
    rows = await _evaluator(pipeline).collect([item])
    assert not rows[0].hit_at_1
    assert not rows[0].hit_at_k


@pytest.mark.asyncio
async def test_a_failing_question_does_not_end_the_run():
    class _Exploding:
        async def answer(self, *a, **k):
            raise RuntimeError("bedrock exploded")

    rows = await _evaluator(_Exploding()).collect([_item()])
    assert rows[0].error is not None
    assert "bedrock exploded" in rows[0].error
    assert rows[0].hit_at_k is False


@pytest.mark.asyncio
async def test_errored_rows_are_not_sent_to_the_judge():
    class _Exploding:
        async def answer(self, *a, **k):
            raise RuntimeError("nope")

    evaluator = _evaluator(_Exploding())
    rows = await evaluator.collect([_item()])
    assert evaluator.score(rows) == {}


@pytest.mark.asyncio
async def test_run_reports_rates_over_every_question():
    items = [_item("C-1000:fnol"), _item("C-1001:fnol")]
    items[1].question = "What is the current reserve on claim C-1001?"
    pipeline = _FakePipeline(
        {
            items[0].question: ["C-1000:fnol"],
            items[1].question: ["C-9999:fnol"],
        }
    )
    evaluator = _evaluator(pipeline)
    evaluator.score = lambda rows: {"faithfulness": 1.0}
    report = await evaluator.run(items, {"items_built": 2})

    assert report.questions == 2
    assert report.answered == 2
    assert report.hit_at_1 == 0.5
    assert report.hit_at_k == 0.5
    assert report.ragas == {"faithfulness": 1.0}
    assert report.gold_set == {"items_built": 2}
    assert len(report.rows) == 2


@pytest.mark.asyncio
async def test_concurrency_is_bounded():
    import asyncio

    live = 0
    peak = 0

    class _Counting:
        async def answer(self, question, **kwargs):
            nonlocal live, peak
            live += 1
            peak = max(peak, live)
            await asyncio.sleep(0.01)
            live -= 1
            return _FakeResult(["C-1000:fnol"])

    items = []
    for n in range(10):
        item = _item()
        item.question = f"q{n}"
        items.append(item)

    evaluator = RagasEvaluator(
        pipeline=_Counting(), judge_model_id="j", embed_model_id="e", max_concurrency=3
    )
    await evaluator.collect(items)
    assert peak <= 3


def test_report_serialises_for_s3():
    report = EvalReport(questions=2, answered=2, hit_at_1=0.5, ragas={"faithfulness": 0.9})
    payload = report.to_dict()
    assert payload["hit_at_1"] == 0.5
    assert payload["ragas"]["faithfulness"] == 0.9


# --- aggregation, which must not depend on EvaluationResult's indexing -------


class _Col:
    """The slice of the pandas Series API that aggregate_scores uses."""

    def __init__(self, values):
        self.values = values

    def dropna(self):
        return _Col([v for v in self.values if v == v])

    def mean(self):
        return sum(self.values) / len(self.values)

    def __len__(self):
        return len(self.values)


class _Frame:
    def __init__(self, data):
        self.data = data
        self.columns = list(data)

    def __getitem__(self, column):
        return _Col(self.data[column])

    def iterrows(self):
        rows = len(next(iter(self.data.values())))
        for i in range(rows):
            yield i, {c: self.data[c][i] for c in self.columns}


def _row():
    from app.eval.ragas_eval import EvalRow

    return EvalRow(question="q", reference="r", claim="C-1", field_name="f",
                   gold_source_id="s", answer="a")


def test_aggregate_averages_each_metric():
    from app.eval.ragas_eval import aggregate_scores

    frame = _Frame({"user_input": ["q", "q"], "faithfulness": [1.0, 0.0],
                    "context_recall": [1.0, 1.0]})
    rows = [_row(), _row()]
    out = aggregate_scores(frame, rows)
    assert out["faithfulness"] == 0.5
    assert out["context_recall"] == 1.0
    assert "user_input" not in out


def test_aggregate_reports_how_many_samples_were_scored():
    from app.eval.ragas_eval import aggregate_scores

    nan = float("nan")
    out = aggregate_scores(_Frame({"faithfulness": [1.0, nan, 0.5]}), [_row() for _ in range(3)])
    assert out["faithfulness"] == 0.75           # mean of the two that scored
    assert out["faithfulness__scored"] == 2


def test_a_metric_that_failed_everywhere_is_none_not_zero():
    """0.0 would read as 'the pipeline is broken' rather than 'the judge failed'."""
    from app.eval.ragas_eval import aggregate_scores

    nan = float("nan")
    out = aggregate_scores(_Frame({"faithfulness": [nan, nan]}), [_row(), _row()])
    assert out["faithfulness"] is None
    assert out["faithfulness__scored"] == 0


def test_aggregate_attaches_per_row_scores():
    from app.eval.ragas_eval import aggregate_scores

    rows = [_row(), _row()]
    aggregate_scores(_Frame({"faithfulness": [1.0, 0.0]}), rows)
    assert rows[0].scores["faithfulness"] == 1.0
    assert rows[1].scores["faithfulness"] == 0.0


# --- claim-level hit, which separates two different retrieval defects --------


@pytest.mark.asyncio
async def test_right_claim_wrong_document_is_a_claim_hit_only():
    """The live case: the C-1005 settlement letter when the gold is its FNOL."""
    item = _item("C-1005:C-1005-fnol")
    item.claim = "C-1005"
    pipeline = _FakePipeline({item.question: ["C-1005:C-1005-settlement-letter"]})
    rows = await _evaluator(pipeline).collect([item])
    assert not rows[0].hit_at_k
    assert rows[0].claim_hit_at_k


@pytest.mark.asyncio
async def test_wrong_claim_entirely_is_not_a_claim_hit():
    item = _item("C-1005:C-1005-fnol")
    item.claim = "C-1005"
    pipeline = _FakePipeline({item.question: ["C-1057:C-1057-fnol", "C-1021:C-1021-fnol"]})
    rows = await _evaluator(pipeline).collect([item])
    assert not rows[0].claim_hit_at_k


@pytest.mark.asyncio
async def test_confluence_chunks_carry_no_claim():
    """A Confluence id has no claim prefix and must not be read as one."""
    item = _item("C-1005:C-1005-fnol")
    item.claim = "C-1005"
    pipeline = _FakePipeline({item.question: ["dsid_abc__some-runbook-page"]})
    rows = await _evaluator(pipeline).collect([item])
    assert not rows[0].claim_hit_at_k
