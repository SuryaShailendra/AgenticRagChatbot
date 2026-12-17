"""RAG pipeline: rewrite -> retrieve -> rerank -> generate -> cite.

Stage notes:

* **Rewrite** turns a follow-up ("what about its latency budget?") into a
  standalone query, because the retriever has no conversation history. Skipped on
  the first turn, where there is nothing to resolve — that saves a model call on
  the majority of queries.
* **Rerank** is Reciprocal Rank Fusion over the vector ranking plus a lexical
  score. A cross-encoder would be stronger, but RRF needs no second model, and
  the lexical signal is what rescues exact identifiers (a service name, an issue
  key) that embeddings blur together.
* **Cite** maps the [n] markers the model wrote back onto the chunks actually
  passed to it, and drops any marker that points nowhere, so a citation in the
  response always resolves to a real source.
"""

import logging
import re
import time
from dataclasses import dataclass, field

from app.embeddings import Embedder
from app.llm.router import LLMRouter
from app.vectorstore.base import SearchHit, VectorStore

logger = logging.getLogger(__name__)

# A token carrying a digit, hyphen, underscore or dot is identifier-shaped
# (service names, issue keys, versions) rather than ordinary prose.
_IDENTIFIER_RE = re.compile(r"[\d\-_.]")
IDENTIFIER_WEIGHT = 3.0

ANSWER_PROMPT = """You answer questions about an engineering organization's internal documentation.

Use only the numbered context below. Every factual sentence must carry a citation
marker like [1] or [2] naming the context item it came from. Cite the specific
item, not a range.

If the context does not contain the answer, say so plainly and name what is
missing. Do not fall back on general knowledge — an unsupported answer is worse
than no answer here.

Be concise: two or three sentences unless the question needs a list.

# Context
{context}"""

REWRITE_PROMPT = """Rewrite the user's latest message as a standalone search query.

Resolve pronouns and references against the conversation so the query makes sense
on its own. Keep identifiers (service names, issue keys, team names) exactly as
written. Return only the rewritten query, nothing else.

# Conversation
{history}"""


@dataclass
class Citation:
    marker: int
    chunk_id: str
    source: str
    source_id: str
    title: str
    url: str
    score: float


@dataclass
class RAGResult:
    answer: str
    citations: list[Citation] = field(default_factory=list)
    retrieved: int = 0
    rewritten_query: str | None = None
    usage: dict = field(default_factory=dict)
    timings_ms: dict = field(default_factory=dict)
    grounded: bool = True
    # The reranked chunks actually placed in the prompt. `citations` holds only
    # what the model chose to cite, which is a subset and sometimes empty, so it
    # cannot stand in for "what the model was shown" — which is what grounding
    # and context metrics have to be measured against.
    contexts: list[dict] = field(default_factory=list)


class RAGPipeline:
    def __init__(
        self,
        router: LLMRouter,
        embedder: Embedder,
        vector_store: VectorStore,
        top_k_retrieval: int = 10,
        top_k_rerank: int = 5,
        max_context_chars: int = 8000,
    ):
        self.router = router
        self.embedder = embedder
        self.vector_store = vector_store
        self.top_k_retrieval = top_k_retrieval
        self.top_k_rerank = top_k_rerank
        self.max_context_chars = max_context_chars

    # --- stages ------------------------------------------------------------

    async def rewrite(self, question: str, history: list[dict]) -> tuple[str, dict | None]:
        if not history:
            return question, None

        transcript = "\n".join(
            f"{turn['role']}: {turn['content']}" for turn in history[-6:]
        )
        transcript += f"\nuser: {question}"

        try:
            response = await self.router.generate(
                message=question,
                task_type="query_rewrite",
                system_prompt=REWRITE_PROMPT.format(history=transcript),
            )
            rewritten = response.content.strip().strip('"')
            return (rewritten or question), _usage_of(response)
        except Exception:
            # A failed rewrite must not fail the question.
            logger.warning("Query rewrite failed; using the original question", exc_info=True)
            return question, None

    async def retrieve(
        self, query: str, access_roles: list[str] | None, source_filter: str | None
    ) -> list[SearchHit]:
        embedding = await self.embedder.embed_one(query)
        return self.vector_store.search(
            query_embedding=embedding,
            top_k=self.top_k_retrieval,
            access_roles=access_roles,
            source_filter=source_filter,
        )

    def rerank(self, query: str, hits: list[SearchHit]) -> list[SearchHit]:
        """Reciprocal Rank Fusion of the vector ranking and a lexical ranking."""
        if len(hits) <= 1:
            return hits[: self.top_k_rerank]

        terms = {t for t in re.findall(r"[a-z0-9][a-z0-9\-_.]{2,}", query.lower())}

        # Weight terms by how much they narrow the search. Counting every term
        # equally makes "availability" worth as much as "checkout-api-001", so a
        # generic page matching the common word ties with the one page that names
        # the service. Identifier-shaped tokens — digits, hyphens, dots, the shape
        # of service names and issue keys — are what actually pin an answer to a
        # document in this corpus, so they carry more weight.
        def term_weight(term: str) -> float:
            return IDENTIFIER_WEIGHT if _IDENTIFIER_RE.search(term) else 1.0

        total_weight = sum(term_weight(t) for t in terms)

        def lexical_score(hit: SearchHit) -> float:
            if not terms:
                return 0.0
            haystack = f"{hit.metadata.get('title', '')} {hit.content}".lower()
            matched = sum(term_weight(t) for t in terms if t in haystack)
            return matched / total_weight

        vector_rank = {hit.chunk_id: i for i, hit in enumerate(hits)}
        lexical_rank = {
            hit.chunk_id: i
            for i, hit in enumerate(sorted(hits, key=lexical_score, reverse=True))
        }

        k = 60  # RRF damping; standard choice, keeps any single ranker from dominating.

        def fused_score(hit: SearchHit) -> tuple[float, float]:
            rrf = 1.0 / (k + vector_rank[hit.chunk_id] + 1) + 1.0 / (
                k + lexical_rank[hit.chunk_id] + 1
            )
            # With few candidates the two rankings can produce identical RRF
            # scores; without a tiebreaker the stable sort just returns the
            # vector order, which is the ranking the lexical signal exists to
            # correct. The raw lexical score breaks the tie.
            return (rrf, lexical_score(hit))

        return sorted(hits, key=fused_score, reverse=True)[: self.top_k_rerank]

    def build_context(self, hits: list[SearchHit]) -> tuple[str, list[SearchHit]]:
        """Numbered context, truncated to the character budget."""
        blocks, used, budget = [], [], self.max_context_chars
        for index, hit in enumerate(hits, start=1):
            metadata = hit.metadata
            header = (
                f"[{index}] {metadata.get('title', 'Untitled')} "
                f"({metadata.get('source', 'unknown')}:{metadata.get('source_id', '?')})"
            )
            block = f"{header}\n{hit.content}"
            if len(block) > budget:
                break
            blocks.append(block)
            used.append(hit)
            budget -= len(block)
        return "\n\n".join(blocks), used

    def extract_citations(self, answer: str, hits: list[SearchHit]) -> list[Citation]:
        """Resolve [n] markers against the context actually sent."""
        citations = []
        for marker in sorted({int(m) for m in re.findall(r"\[(\d+)\]", answer)}):
            if not 1 <= marker <= len(hits):
                # The model invented a marker; drop it rather than mislead.
                logger.debug("Dropping out-of-range citation marker [%d]", marker)
                continue
            hit = hits[marker - 1]
            metadata = hit.metadata
            citations.append(
                Citation(
                    marker=marker,
                    chunk_id=hit.chunk_id,
                    source=metadata.get("source", "unknown"),
                    source_id=str(metadata.get("source_id", "")),
                    title=metadata.get("title", "Untitled"),
                    url=metadata.get("url", ""),
                    score=round(hit.score, 4),
                )
            )
        return citations

    # --- orchestration -------------------------------------------------------

    async def answer(
        self,
        question: str,
        history: list[dict] | None = None,
        access_roles: list[str] | None = None,
        source_filter: str | None = None,
    ) -> RAGResult:
        history = history or []
        timings: dict[str, float] = {}
        usage_records = []

        started = time.perf_counter()
        query, rewrite_usage = await self.rewrite(question, history)
        timings["rewrite"] = round((time.perf_counter() - started) * 1000)
        if rewrite_usage:
            usage_records.append(rewrite_usage)

        started = time.perf_counter()
        hits = await self.retrieve(query, access_roles, source_filter)
        timings["retrieve"] = round((time.perf_counter() - started) * 1000)

        if not hits:
            return RAGResult(
                answer=(
                    "I could not find anything in the indexed documentation that answers "
                    "that. It may not be ingested yet, or your role may not have access to it."
                ),
                retrieved=0,
                rewritten_query=query if query != question else None,
                grounded=False,
                timings_ms=timings,
                usage={"calls": usage_records},
                contexts=[],
            )

        started = time.perf_counter()
        reranked = self.rerank(query, hits)
        timings["rerank"] = round((time.perf_counter() - started) * 1000)

        context, used = self.build_context(reranked)

        started = time.perf_counter()
        response = await self.router.generate(
            message=query,
            task_type="rag_answer",
            system_prompt=ANSWER_PROMPT.format(context=context),
        )
        timings["generate"] = round((time.perf_counter() - started) * 1000)
        usage_records.append(_usage_of(response))

        answer_text = response.content.strip()
        citations = self.extract_citations(answer_text, used)

        return RAGResult(
            answer=answer_text,
            citations=citations,
            retrieved=len(hits),
            rewritten_query=query if query != question else None,
            grounded=bool(citations),
            timings_ms=timings,
            contexts=[
                {
                    "chunk_id": hit.chunk_id,
                    "content": hit.content,
                    "score": hit.score,
                    "source": hit.metadata.get("source", ""),
                    "source_id": hit.metadata.get("source_id", ""),
                    "title": hit.metadata.get("title", ""),
                }
                for hit in used
            ],
            usage={
                "calls": usage_records,
                "total_cost_usd": round(sum(u["cost_usd"] for u in usage_records), 6),
                "total_tokens": sum(u["input_tokens"] + u["output_tokens"] for u in usage_records),
            },
        )


def _usage_of(response) -> dict:
    return {
        "stage_model": response.model,
        "input_tokens": response.input_tokens,
        "output_tokens": response.output_tokens,
        "cost_usd": response.cost_usd,
        "latency_ms": round(response.latency_ms),
    }
