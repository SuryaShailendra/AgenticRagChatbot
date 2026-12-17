import hashlib
import logging

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from app.config import get_settings
from app.embeddings import get_embedder
from app.ingestion.corpus_simulator import CorpusSimulator
from app.ingestion.orchestrator import IngestionOrchestrator
from app.llm import get_router
from app.llm.router import LLMRouterError
from app.agent import Agent
from app.cache import get_response_cache
from app.rag.pipeline import ANSWER_PROMPT, RAGPipeline
from app.schemas import (
    ChatRequest,
    ChatResponse,
    IngestResponse,
    IngestSimulationRequest,
    SearchRequest,
    SearchResponse,
)
from app.tools import get_jira_tool
from app.vectorstore import get_vector_store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)
settings = get_settings()

# Short hash of the answer prompt, mixed into every cache key. The prompt is a
# module constant rather than versioned config, so this stands in for the
# version field the project does not have yet.
PROMPT_FINGERPRINT = hashlib.sha256(ANSWER_PROMPT.encode()).hexdigest()[:12]

app = FastAPI(title="FlexPal API", version="2.0.0", description="Agentic RAG over enterprise documentation")
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def build_pipeline() -> RAGPipeline:
    return RAGPipeline(
        router=get_router(settings),
        embedder=get_embedder(settings),
        vector_store=get_vector_store(settings),
        top_k_retrieval=settings.top_k_retrieval,
        top_k_rerank=settings.top_k_rerank,
        max_context_chars=settings.max_context_chars,
    )


def build_agent() -> Agent:
    return Agent(
        router=get_router(settings),
        pipeline=build_pipeline(),
        jira=get_jira_tool(settings),
    )


def build_orchestrator() -> IngestionOrchestrator:
    return IngestionOrchestrator(
        embedder=get_embedder(settings),
        vector_store=get_vector_store(settings),
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
        batch_size=settings.ingestion_batch_size,
    )


@app.get("/api/health")
async def health() -> dict[str, object]:
    """Liveness plus configuration. Makes no billable model call, so the load
    balancer and the browser can both poll it freely."""
    router = get_router(settings)
    store = get_vector_store(settings)
    jira = get_jira_tool(settings)
    cache = get_response_cache(settings)
    return {
        "status": "ok",
        "app": settings.app_name,
        "env": settings.app_env,
        "region": settings.aws_region,
        "providers": await router.health_check(),
        "answer_model": router.get_model_config("rag_answer")["model_id"],
        "embedding_backend": settings.embedding_backend,
        "vector_store": store.stats(),
        "tools": {"jira": {"configured": jira.enabled, "reachable": await jira.health_check()}},
        "cache": {**cache.stats(), "reachable": await cache.health_check()},
    }


@app.get("/api/models")
async def models() -> dict[str, object]:
    router = get_router(settings)
    return {
        "routing": router.get_available_models(),
        "fallback_chain": router.config["models"].get("fallback_chain", []),
    }


@app.get("/api/usage")
async def usage() -> dict[str, object]:
    tracker = get_router(settings).cost_tracker
    return {
        "total_cost_usd": round(tracker.get_total_cost(), 6),
        "per_model": tracker.get_model_usage(),
        "recent": tracker.get_recent(limit=10),
    }


@app.post("/api/chat", response_model=ChatResponse)
async def chat(request: ChatRequest) -> ChatResponse:
    router = get_router(settings)
    cache = get_response_cache(settings)
    history = [turn.model_dump() for turn in request.history]

    # Guardrails run before the cache on purpose: a blocked message must not be
    # able to populate the cache, and must stay blocked if the rules tighten.
    check = router.guardrails.check_input(request.message)
    if not check.passed:
        logger.info("Input guardrail blocked a message: %s", check.reason)
        return ChatResponse(answer=check.user_message, grounded=False)

    cache_key = cache.key(
        question=request.message,
        history=history,
        source_filter=request.source,
        access_roles=settings.access_roles,
        model=router.get_model_config("rag_answer")["model_id"],
        prompt_fingerprint=PROMPT_FINGERPRINT,
    )
    if (hit := await cache.get(cache_key)) is not None:
        logger.info("Cache hit, no model call made")
        return ChatResponse(**hit, cached=True)

    try:
        result, route, issues = await build_agent().answer(
            question=request.message,
            history=history,
            access_roles=settings.access_roles,
            source_filter=request.source,
        )
    except LLMRouterError as exc:
        logger.warning("Every model candidate failed: %s", exc)
        raise HTTPException(
            status_code=503,
            detail=(
                "No configured model could be reached. Check Bedrock model access and AWS "
                "credentials, then try again. Retrieval-only search is still available at /api/search."
            ),
        ) from exc

    safe_answer = router.guardrails.check_output(result.answer).modified_content
    response = ChatResponse(
        answer=safe_answer,
        citations=[c.__dict__ for c in result.citations],
        route=route,
        jira_issues=issues,
        retrieved=result.retrieved,
        rewritten_query=result.rewritten_query,
        grounded=result.grounded,
        usage=result.usage,
        timings_ms=result.timings_ms,
    )

    # Only retrieval answers are cacheable. A Jira answer is live tracker state,
    # and caching it would restore the staleness the tool exists to avoid. An
    # ungrounded answer is not worth keeping either.
    if route == "rag" and result.grounded:
        await cache.set(cache_key, response.model_dump(exclude={"cached"}))

    return response


@app.post("/api/search", response_model=SearchResponse)
async def search(request: SearchRequest) -> SearchResponse:
    """Retrieval only — no generation, so this costs one embedding call."""
    embedder = get_embedder(settings)
    store = get_vector_store(settings)
    embedding = await embedder.embed_one(request.query)
    hits = store.search(
        query_embedding=embedding,
        top_k=request.top_k,
        access_roles=settings.access_roles,
        source_filter=request.source,
    )
    return SearchResponse(
        query=request.query,
        hits=[
            {"chunk_id": h.chunk_id, "content": h.content, "score": round(h.score, 4), "metadata": h.metadata}
            for h in hits
        ],
    )


@app.post("/api/ingest/simulate", response_model=IngestResponse)
async def ingest_simulate(request: IngestSimulationRequest) -> IngestResponse:
    """Generate a synthetic corpus and run it through the real pipeline.

    Embedding every chunk is the expensive part: with EMBEDDING_BACKEND=bedrock
    this makes one Titan call per chunk. Prefer the CLI (`python -m app.cli
    ingest`) for a full 8,500-document run so the HTTP request does not time out.
    """
    store = get_vector_store(settings)
    if request.reset:
        store.reset()

    documents = CorpusSimulator(seed=request.seed).generate(request.documents)
    stats = await build_orchestrator().ingest(documents)
    return IngestResponse(stats=stats.as_dict(), index=store.stats())


@app.get("/api/index/stats")
async def index_stats() -> dict[str, object]:
    return get_vector_store(settings).stats()
