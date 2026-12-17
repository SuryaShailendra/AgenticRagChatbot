import pytest

from app.embeddings.bedrock_embedder import HashEmbedder
from app.llm.base_provider import LLMResponse
from app.rag.pipeline import RAGPipeline
from app.vectorstore.base import Document, SearchHit
from app.vectorstore.local_store import LocalVectorStore


class StubRouter:
    """Stands in for LLMRouter: records calls, returns scripted answers."""

    def __init__(self, answers: dict[str, str] | None = None):
        self.answers = answers or {}
        self.calls: list[dict] = []
        self.guardrails = None

    async def generate(self, message, task_type, system_prompt="", json_schema=None):
        self.calls.append({"task_type": task_type, "message": message, "system_prompt": system_prompt})
        return LLMResponse(
            content=self.answers.get(task_type, "Answer grounded in context [1]."),
            model=f"stub-{task_type}",
            provider="stub",
            input_tokens=10,
            output_tokens=5,
            cost_usd=0.0001,
            latency_ms=1.0,
        )


@pytest.fixture
async def pipeline() -> RAGPipeline:
    embedder = HashEmbedder(dim=64)
    store = LocalVectorStore(dim=64)
    texts = {
        "P1": "checkout-api-001 targets 99.9 percent availability and is owned by Platform.",
        "P2": "payments-ledger-002 targets 99.95 percent availability and is owned by Payments.",
        "J1": "PLAT-00003 incident in search-indexer-003 resolved after a rollback.",
    }
    docs = []
    for i, (source_id, text) in enumerate(texts.items()):
        embedding = await embedder.embed_one(text)
        docs.append(
            Document(
                chunk_id=f"chunk-{source_id}",
                content=text,
                embedding=embedding,
                metadata={
                    "source": "jira" if source_id.startswith("J") else "confluence",
                    "source_id": source_id,
                    "title": f"Doc {source_id}",
                    "url": f"https://example/{source_id}",
                    "access_roles": ["engineering"],
                },
            )
        )
    store.index_documents(docs)
    return RAGPipeline(StubRouter(), embedder, store, top_k_retrieval=5, top_k_rerank=3)


async def test_answer_returns_citations_resolved_to_real_sources(pipeline) -> None:
    result = await pipeline.answer("availability target", access_roles=["engineering"])

    assert result.retrieved > 0
    assert result.grounded is True
    assert len(result.citations) == 1
    assert result.citations[0].marker == 1
    assert result.citations[0].url.startswith("https://example/")


async def test_no_hits_yields_an_honest_answer_not_a_guess(pipeline) -> None:
    # A role that matches nothing in the index.
    result = await pipeline.answer("anything", access_roles=["nobody"])

    assert result.retrieved == 0
    assert result.grounded is False
    assert "could not find" in result.answer.lower()
    assert result.citations == []


async def test_rewrite_is_skipped_on_the_first_turn(pipeline) -> None:
    await pipeline.answer("availability target", access_roles=["engineering"])
    task_types = [c["task_type"] for c in pipeline.router.calls]

    assert "query_rewrite" not in task_types, "nothing to resolve without history"
    assert task_types == ["rag_answer"]


async def test_rewrite_runs_when_history_is_present(pipeline) -> None:
    pipeline.router.answers["query_rewrite"] = "checkout-api-001 availability target"
    result = await pipeline.answer(
        "what about its availability?",
        history=[{"role": "user", "content": "tell me about checkout-api-001"}],
        access_roles=["engineering"],
    )

    assert [c["task_type"] for c in pipeline.router.calls] == ["query_rewrite", "rag_answer"]
    assert result.rewritten_query == "checkout-api-001 availability target"


async def test_rewrite_failure_falls_back_to_the_original_question(pipeline) -> None:
    class FailingRewrite(StubRouter):
        async def generate(self, message, task_type, system_prompt="", json_schema=None):
            if task_type == "query_rewrite":
                raise RuntimeError("model unavailable")
            return await super().generate(message, task_type, system_prompt, json_schema)

    pipeline.router = FailingRewrite()
    result = await pipeline.answer(
        "what about it?",
        history=[{"role": "user", "content": "checkout-api-001"}],
        access_roles=["engineering"],
    )

    assert result.answer, "a failed rewrite must not fail the question"
    assert result.rewritten_query is None


async def test_out_of_range_citation_markers_are_dropped(pipeline) -> None:
    pipeline.router.answers["rag_answer"] = "Claim one [1]. Claim two [9]."
    result = await pipeline.answer("availability target", access_roles=["engineering"])

    assert [c.marker for c in result.citations] == [1], "[9] points at no context item"


async def test_answer_without_citations_is_marked_ungrounded(pipeline) -> None:
    pipeline.router.answers["rag_answer"] = "An answer with no citation markers."
    result = await pipeline.answer("availability target", access_roles=["engineering"])

    assert result.grounded is False


async def test_source_filter_limits_retrieval(pipeline) -> None:
    result = await pipeline.answer(
        "incident rollback", access_roles=["engineering"], source_filter="jira"
    )
    context = pipeline.router.calls[-1]["system_prompt"]

    assert "PLAT-00003" in context
    assert "checkout-api-001" not in context


def test_rerank_promotes_exact_identifier_matches(pipeline) -> None:
    hits = [
        SearchHit("c1", "general availability guidance for services", 0.90, {"title": "Guide"}),
        SearchHit("c2", "checkout-api-001 targets 99.9 percent", 0.88, {"title": "checkout-api-001"}),
    ]
    reranked = pipeline.rerank("checkout-api-001 availability", hits)

    assert reranked[0].chunk_id == "c2", "the lexical signal must rescue the exact match"


def test_build_context_respects_the_character_budget(pipeline) -> None:
    pipeline.max_context_chars = 120
    hits = [SearchHit(f"c{i}", "x" * 100, 0.9, {"title": f"T{i}", "source": "s", "source_id": str(i)}) for i in range(5)]
    context, used = pipeline.build_context(hits)

    assert len(used) < 5
    assert len(context) <= 120
