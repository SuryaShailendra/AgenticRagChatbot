"""FlexPal CLI.

    python -m app.cli sync                      # incremental S3 -> vector DB
    python -m app.cli ingest --documents 8500
    python -m app.cli eval --questions 50
    python -m app.cli ask "what is the SLO for checkout-api-003?"
    python -m app.cli stats

`ingest` is the 8,500-document simulation. With EMBEDDING_BACKEND=bedrock it
makes one Titan embedding call per chunk, so it costs real money (cents, at this
size) and takes minutes; EMBEDDING_BACKEND=hash runs it free and offline to
exercise the plumbing.
"""

import argparse
import asyncio
import json
import logging
import sys
import time

from app.config import get_settings
from app.embeddings import get_embedder
from app.ingestion.corpus_simulator import CorpusSimulator
from app.ingestion.orchestrator import IngestionOrchestrator
from app.ingestion.s3_source import S3DocumentSource
from app.ingestion.sync import DocumentSync
from app.llm import get_router
from app.rag.pipeline import RAGPipeline
from app.vectorstore import get_vector_store

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")


def _pipeline(settings):
    return RAGPipeline(
        router=get_router(settings),
        embedder=get_embedder(settings),
        vector_store=get_vector_store(settings),
        top_k_retrieval=settings.top_k_retrieval,
        top_k_rerank=settings.top_k_rerank,
        max_context_chars=settings.max_context_chars,
    )


async def cmd_ragas(args) -> int:
    """RAGAS evaluation against a gold set derived from the real corpus.

    Runs as a one-off ECS task: it needs the VPC to reach OpenSearch, has no
    15-minute ceiling to work around, and reuses the serving image's pipeline
    rather than a second copy of it.
    """
    from app.eval.gold_set import GoldSetBuilder
    from app.eval.ragas_eval import RagasEvaluator, publish_metrics, upload_report

    settings = get_settings()
    bucket = args.bucket or settings.documents_bucket
    if not bucket:
        print("No document bucket configured. Set DOCUMENTS_BUCKET or pass --bucket.")
        return 2

    source = S3DocumentSource(
        bucket=bucket,
        prefix=args.prefix if args.prefix is not None else settings.documents_prefix,
        aws_region=settings.aws_region,
        max_bytes=settings.documents_max_bytes,
    )
    builder = GoldSetBuilder(
        source=source,
        limit=args.questions or settings.eval_questions,
        seed=settings.eval_seed,
    )
    print("Building gold set from claim documents...")
    items, gold_stats = builder.build()
    print(
        f"  {gold_stats.documents_parsed}/{gold_stats.documents_scanned} documents parsed, "
        f"{gold_stats.claims_seen} claims, {gold_stats.items_built} facts, "
        f"{gold_stats.items_sampled} sampled"
    )
    print(f"  by field: {gold_stats.by_field}")
    if not items:
        print(
            "No gold items. The claims documents are missing or their "
            "'Claim number X' lines did not parse."
        )
        return 1

    if args.dry_run:
        for item in items[:10]:
            print(f"  [{item.field_name:12}] {item.question}  ->  {item.reference!r}")
        print(f"  ... {len(items)} items total (dry run: nothing was asked or judged)")
        return 0

    evaluator = RagasEvaluator(
        pipeline=_pipeline(settings),
        judge_model_id=args.judge_model or settings.eval_judge_model_id,
        embed_model_id=settings.embedding_model_id,
        aws_region=settings.aws_region,
        access_roles=settings.access_roles,
        max_concurrency=args.concurrency or settings.eval_concurrency,
    )
    print(f"Answering {len(items)} questions, then judging with {evaluator.judge_model_id}...")
    report = await evaluator.run(items, gold_stats.__dict__)

    print()
    print(f"  questions        {report.questions}")
    print(f"  answered         {report.answered}   errors {report.errors}")
    print(f"  grounded         {report.grounded}/{report.questions}")
    print(f"  hit@1            {report.hit_at_1:.0%}      (exact, no LLM)")
    print(f"  hit@k            {report.hit_at_k:.0%}      (exact, no LLM)")
    print(f"  claim hit@k      {report.claim_hit_at_k:.0%}      (right claim, any of its documents)")
    for name, value in (report.ragas or {}).items():
        shown = "n/a" if value is None else f"{value:.4f}"
        print(f"  {name:24} {shown}")
    print(f"  pipeline cost    ${report.pipeline_cost_usd:.4f}")
    print(f"  duration         {report.duration_s:.0f}s")

    results_bucket = args.results_bucket or settings.eval_results_bucket
    key = upload_report(report, results_bucket, settings.aws_region)
    if key:
        print(f"  report           s3://{results_bucket}/{key}")
    else:
        path = f"/tmp/ragas-{int(time.time())}.json"
        with open(path, "w") as fh:
            json.dump(report.to_dict(), fh, indent=2)
        print(f"  report           {path}  (set EVAL_RESULTS_BUCKET to keep it)")

    if not args.no_metrics:
        publish_metrics(report, settings.eval_metric_namespace, settings.aws_region)

    # A run where nothing could be answered is a failure, not a score of zero.
    if report.answered == 0:
        print("\nEvery question errored.")
        return 1
    return 0


async def cmd_sync(args) -> int:
    """Incremental sync of the real S3 corpus into the vector store.

    This is what the daily scheduled task runs. It embeds only documents that
    are new or whose content changed, and removes documents deleted at source.
    """
    settings = get_settings()
    bucket = args.bucket or settings.documents_bucket
    if not bucket:
        print("No document bucket configured. Set DOCUMENTS_BUCKET or pass --bucket.")
        return 2

    store = get_vector_store(settings)
    source = S3DocumentSource(
        bucket=bucket,
        prefix=args.prefix if args.prefix is not None else settings.documents_prefix,
        aws_region=settings.aws_region,
        max_bytes=settings.documents_max_bytes,
    )
    orchestrator = IngestionOrchestrator(
        embedder=get_embedder(settings),
        vector_store=store,
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
        batch_size=settings.ingestion_batch_size,
    )
    # Deletion reconciliation compares the whole index against what was listed.
    # Narrowing the prefix narrows the listing but not the comparison, so every
    # document outside the prefix would look deleted. Refuse to do that.
    narrowed = args.prefix is not None and args.prefix != settings.documents_prefix
    delete_removed = settings.documents_delete_removed and not args.keep_removed
    if narrowed and delete_removed:
        print(
            f"--prefix {args.prefix!r} narrows the scope below DOCUMENTS_PREFIX "
            f"{settings.documents_prefix!r}; keeping removed documents so the rest "
            "of the index is not treated as deleted."
        )
        delete_removed = False

    sync = DocumentSync(
        source=source,
        orchestrator=orchestrator,
        vector_store=store,
        delete_removed=delete_removed,
    )

    print(f"Syncing s3://{bucket}/{source.prefix} -> {settings.vector_backend}")
    if args.dry_run:
        print("DRY RUN: nothing will be written\n")

    stats = await sync.run(dry_run=args.dry_run)
    print(json.dumps(stats.as_dict(), indent=2))

    # Non-zero on failure so the scheduled task shows as failed rather than
    # quietly succeeding with half the corpus missing. "Indexed nothing while
    # having work to do" counts: a run that read and embedded 2,000 documents
    # and wrote none of them is a failure, however cleanly it finished.
    wrote_nothing = (stats.added + stats.updated) > 0 and stats.chunks_indexed == 0
    if stats.failed or stats.chunks_failed or (wrote_nothing and not args.dry_run):
        print("\nSync FAILED: see the errors above.")
        return 1
    return 0


async def cmd_ingest(args) -> int:
    settings = get_settings()
    store = get_vector_store(settings)
    embedder = get_embedder(settings)

    if args.reset:
        store.reset()

    print(f"Generating {args.documents} documents (seed={args.seed})...")
    documents = CorpusSimulator(seed=args.seed).generate(args.documents)

    sources: dict[str, int] = {}
    for document in documents:
        sources[document.source] = sources.get(document.source, 0) + 1
    print(f"  mix: {sources}")
    print(f"Embedding backend: {settings.embedding_backend} ({settings.embedding_model_id})")
    print(f"Vector backend:    {settings.vector_backend}\n")

    orchestrator = IngestionOrchestrator(
        embedder=embedder,
        vector_store=store,
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
        batch_size=settings.ingestion_batch_size,
    )

    last = [time.perf_counter()]
    last_checkpoint = [0]
    can_persist = hasattr(store, "persist")

    def progress(stats) -> None:
        # Checkpoint periodically. Embedding a large corpus takes minutes and
        # costs real money; persisting only at the end means an interrupt throws
        # all of it away.
        if can_persist and stats.chunks_indexed - last_checkpoint[0] >= args.checkpoint_every:
            store.persist()
            last_checkpoint[0] = stats.chunks_indexed

        now = time.perf_counter()
        if now - last[0] < 2.0:
            return
        last[0] = now
        rate = stats.chunks_indexed / max(stats.duration_seconds, 0.001)
        print(
            f"  {stats.documents:>6}/{args.documents} docs | "
            f"{stats.chunks_indexed:>7} chunks | {rate:>6.0f} chunks/s",
            flush=True,
        )

    try:
        stats = await orchestrator.ingest(documents, progress=progress)
    except KeyboardInterrupt:
        if can_persist:
            store.persist()
            print(f"\nInterrupted. Persisted {store.count()} chunks.", file=sys.stderr)
        raise

    if can_persist:
        store.persist()

    print("\nIngestion complete:")
    print(json.dumps(stats.as_dict(), indent=2))
    print("\nIndex:")
    print(json.dumps(store.stats(), indent=2))
    return 0


async def cmd_eval(args) -> int:
    """Retrieval accuracy against documents whose answer location is known."""
    settings = get_settings()
    store = get_vector_store(settings)
    embedder = get_embedder(settings)

    if store.count() == 0:
        print("Index is empty. Run `python -m app.cli ingest` first.", file=sys.stderr)
        return 1

    simulator = CorpusSimulator(seed=args.seed)
    documents = simulator.generate(args.corpus)
    questions = simulator.eval_questions(documents, count=args.questions)

    pipeline = _pipeline(settings)
    hit_at_1 = hit_at_5 = 0
    latencies = []

    print(f"Evaluating retrieval on {len(questions)} questions...\n")
    for i, item in enumerate(questions, start=1):
        started = time.perf_counter()
        hits = await pipeline.retrieve(item["question"], settings.access_roles, None)
        reranked = pipeline.rerank(item["question"], hits)
        latencies.append((time.perf_counter() - started) * 1000)

        ranked_ids = [h.metadata.get("source_id") for h in reranked]
        gold = item["gold_source_id"]
        if ranked_ids[:1] == [gold]:
            hit_at_1 += 1
        if gold in ranked_ids:
            hit_at_5 += 1

        if i <= 3 or gold not in ranked_ids:
            status = "HIT " if gold in ranked_ids else "MISS"
            print(f"  [{status}] {item['question'][:70]}")
            print(f"          gold={gold} got={ranked_ids[:3]}")

    total = len(questions)
    latencies.sort()
    print(f"\n  hit@1            {hit_at_1}/{total}  ({hit_at_1 / total:.0%})")
    print(f"  hit@{args.questions and pipeline.top_k_rerank}            {hit_at_5}/{total}  ({hit_at_5 / total:.0%})")
    print(f"  retrieval p50    {latencies[len(latencies) // 2]:.0f} ms")
    print(f"  retrieval p95    {latencies[int(len(latencies) * 0.95)]:.0f} ms")
    return 0


async def cmd_ask(args) -> int:
    settings = get_settings()
    result = await _pipeline(settings).answer(
        question=args.question, access_roles=settings.access_roles, source_filter=args.source
    )
    print(f"\n{result.answer}\n")
    if result.rewritten_query:
        print(f"(rewritten: {result.rewritten_query})")
    for citation in result.citations:
        print(f"  [{citation.marker}] {citation.title}  <{citation.url}>  score={citation.score}")
    print(f"\nretrieved={result.retrieved} grounded={result.grounded} timings={result.timings_ms}")
    if result.usage:
        print(f"cost=${result.usage.get('total_cost_usd', 0):.6f} tokens={result.usage.get('total_tokens', 0)}")
    return 0


async def cmd_stats(args) -> int:
    print(json.dumps(get_vector_store(get_settings()).stats(), indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="flexpal", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_ingest = sub.add_parser("ingest", help="generate and ingest a synthetic corpus")
    p_ingest.add_argument("--documents", type=int, default=8500)
    p_ingest.add_argument("--seed", type=int, default=1337)
    p_ingest.add_argument("--no-reset", dest="reset", action="store_false")
    p_ingest.add_argument(
        "--checkpoint-every",
        type=int,
        default=2000,
        help="persist the index every N chunks so an interrupt does not lose the run",
    )
    p_ingest.set_defaults(func=cmd_ingest, reset=True)

    p_sync = sub.add_parser("sync", help="incremental S3 -> vector DB sync (the scheduled job)")
    p_sync.add_argument("--bucket", default=None, help="Overrides DOCUMENTS_BUCKET.")
    p_sync.add_argument("--prefix", default=None, help="Overrides DOCUMENTS_PREFIX.")
    p_sync.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would change without embedding, writing or deleting anything.",
    )
    p_sync.add_argument(
        "--keep-removed",
        action="store_true",
        help="Leave documents indexed after they disappear from S3.",
    )
    p_sync.set_defaults(func=cmd_sync)

    p_eval = sub.add_parser("eval", help="measure retrieval accuracy")
    p_eval.add_argument("--questions", type=int, default=50)
    p_eval.add_argument("--corpus", type=int, default=8500)
    p_eval.add_argument("--seed", type=int, default=1337)
    p_eval.set_defaults(func=cmd_eval)

    p_ragas = sub.add_parser("ragas", help="RAGAS evaluation against a real gold set")
    p_ragas.add_argument("--bucket", default=None, help="document bucket (default DOCUMENTS_BUCKET)")
    p_ragas.add_argument("--prefix", default=None, help="restrict the documents scanned")
    p_ragas.add_argument("--questions", type=int, default=None, help="gold set size")
    p_ragas.add_argument("--concurrency", type=int, default=None, help="parallel pipeline calls")
    p_ragas.add_argument("--judge-model", default=None, help="override the judge model id")
    p_ragas.add_argument("--results-bucket", default=None, help="where to write the report")
    p_ragas.add_argument("--dry-run", action="store_true", help="show the gold set and stop")
    p_ragas.add_argument("--no-metrics", action="store_true", help="skip the CloudWatch publish")
    p_ragas.set_defaults(func=cmd_ragas)

    p_ask = sub.add_parser("ask", help="ask one question end to end")
    p_ask.add_argument("question")
    p_ask.add_argument("--source", default=None)
    p_ask.set_defaults(func=cmd_ask)

    sub.add_parser("stats", help="index statistics").set_defaults(func=cmd_stats)

    args = parser.parse_args()
    return asyncio.run(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
