"""Ingestion pipeline: fetch -> clean -> chunk -> embed -> index.

Runs in batches so a large corpus never holds every embedding in memory at once,
and reports progress as it goes. The embed step dominates wall-clock, so batch
size is about how much work is in flight, not about the vector store.
"""

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field

from app.embeddings import Embedder
from app.ingestion.chunker import RecursiveChunker
from app.ingestion.corpus_simulator import SourceDocument
from app.vectorstore.base import Document, VectorStore

logger = logging.getLogger(__name__)


@dataclass
class IngestionStats:
    documents: int = 0
    chunks_created: int = 0
    chunks_indexed: int = 0
    chunks_failed: int = 0
    errors: int = 0
    duration_seconds: float = 0.0
    embed_seconds: float = 0.0
    index_seconds: float = 0.0
    by_source: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        data = asdict(self)
        if self.duration_seconds > 0:
            data["docs_per_second"] = round(self.documents / self.duration_seconds, 1)
            data["chunks_per_second"] = round(self.chunks_indexed / self.duration_seconds, 1)
        return data


class IngestionOrchestrator:
    def __init__(
        self,
        embedder: Embedder,
        vector_store: VectorStore,
        chunk_size: int = 512,
        chunk_overlap: int = 50,
        batch_size: int = 256,
    ):
        self.embedder = embedder
        self.vector_store = vector_store
        self.chunker = RecursiveChunker(chunk_size=chunk_size, chunk_overlap=chunk_overlap)
        self.batch_size = batch_size

    async def ingest(
        self,
        documents: Iterable[SourceDocument],
        progress: Callable[[IngestionStats], None] | None = None,
    ) -> IngestionStats:
        stats = IngestionStats()
        started = time.perf_counter()
        self.vector_store.ensure_index()

        pending: list[Document] = []
        pending_texts: list[str] = []

        async def flush() -> None:
            if not pending_texts:
                return

            embed_started = time.perf_counter()
            try:
                embeddings = await self.embedder.embed(pending_texts)
            except Exception:
                logger.exception("Embedding batch of %d failed", len(pending_texts))
                stats.errors += 1
                stats.chunks_failed += len(pending_texts)
                pending.clear()
                pending_texts.clear()
                return
            stats.embed_seconds += time.perf_counter() - embed_started

            for document, embedding in zip(pending, embeddings):
                document.embedding = embedding

            index_started = time.perf_counter()
            indexed, failed = self.vector_store.index_documents(pending)
            stats.index_seconds += time.perf_counter() - index_started
            stats.chunks_indexed += indexed
            stats.chunks_failed += failed

            pending.clear()
            pending_texts.clear()
            stats.duration_seconds = time.perf_counter() - started
            if progress:
                progress(stats)

        for source_document in documents:
            try:
                chunks = self.chunker.chunk_document(
                    source_document.text, source_document.to_chunk_metadata()
                )
            except Exception:
                logger.exception("Chunking %s failed", source_document.source_id)
                stats.errors += 1
                continue

            stats.documents += 1
            stats.chunks_created += len(chunks)
            stats.by_source[source_document.source] = (
                stats.by_source.get(source_document.source, 0) + 1
            )

            for chunk in chunks:
                pending.append(
                    Document(chunk_id=chunk.chunk_id, content=chunk.content, metadata=chunk.metadata)
                )
                pending_texts.append(chunk.content)

            if len(pending_texts) >= self.batch_size:
                await flush()

        await flush()

        stats.duration_seconds = round(time.perf_counter() - started, 2)
        stats.embed_seconds = round(stats.embed_seconds, 2)
        stats.index_seconds = round(stats.index_seconds, 2)
        logger.info("Ingestion complete: %s", stats.as_dict())
        return stats

    async def reingest_source(self, document: SourceDocument) -> IngestionStats:
        """Delete a source document's chunks, then index it again."""
        removed = self.vector_store.delete_by_source(document.source, document.source_id)
        logger.info("Deleted %d existing chunks for %s:%s", removed, document.source, document.source_id)
        return await self.ingest([document])
