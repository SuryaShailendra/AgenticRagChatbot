"""Incremental document sync.

Compares what is in S3 against what is in the index and does the minimum work:

    in S3, not indexed            -> ingest
    in both, fingerprint differs  -> delete the old chunks, ingest the new
    indexed, no longer in S3      -> delete

There is no watermark. The index itself carries each document's source
fingerprint, so the comparison is against reality rather than against a
timestamp that can drift, be lost, or be written after a partial failure. That
also makes the job safe to re-run: a second run immediately after a successful
one finds nothing to do.

A full re-embed of an unchanged corpus is the failure mode this exists to
prevent -- at one Titan call per chunk, re-embedding daily is the difference
between cents and real money.
"""

import logging
import time
from dataclasses import dataclass, field

from app.ingestion.orchestrator import IngestionOrchestrator
from app.ingestion.s3_source import S3DocumentSource
from app.vectorstore.base import VectorStore

logger = logging.getLogger(__name__)


@dataclass
class SyncStats:
    scanned: int = 0
    added: int = 0
    updated: int = 0
    deleted: int = 0
    unchanged: int = 0
    failed: int = 0
    chunks_indexed: int = 0
    chunks_failed: int = 0
    chunks_deleted: int = 0
    duration_seconds: float = 0.0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "scanned": self.scanned,
            "added": self.added,
            "updated": self.updated,
            "deleted": self.deleted,
            "unchanged": self.unchanged,
            "failed": self.failed,
            "chunks_indexed": self.chunks_indexed,
            "chunks_failed": self.chunks_failed,
            "chunks_deleted": self.chunks_deleted,
            "duration_seconds": round(self.duration_seconds, 2),
            "errors": self.errors[:10],
        }


class DocumentSync:
    def __init__(
        self,
        source: S3DocumentSource,
        orchestrator: IngestionOrchestrator,
        vector_store: VectorStore,
        delete_removed: bool = True,
    ):
        self.source = source
        self.orchestrator = orchestrator
        self.vector_store = vector_store
        self.delete_removed = delete_removed

    async def run(self, dry_run: bool = False) -> SyncStats:
        started = time.perf_counter()
        stats = SyncStats()
        self.vector_store.ensure_index()

        objects = self.source.list_objects()
        stats.scanned = len(objects)
        logger.info("Found %d indexable objects in s3://%s/%s",
                    len(objects), self.source.bucket, self.source.prefix)

        # source_id -> fingerprint, per source system, so a document is only
        # ever compared against others from the same place.
        indexed: dict[tuple[str, str], str] = {}
        for source_name in {self.source._source_of(key) for key in objects} | self._indexed_sources():
            for source_id, fingerprint in self.vector_store.list_source_documents(source_name).items():
                indexed[(source_name, source_id)] = fingerprint

        seen: set[tuple[str, str]] = set()
        to_ingest = []

        for key, obj in sorted(objects.items()):
            identity = (self.source._source_of(key), self.source._source_id_of(key))
            seen.add(identity)
            existing = indexed.get(identity)

            if existing == obj.etag:
                stats.unchanged += 1
                continue

            try:
                document = self.source.fetch(obj)
            except Exception as exc:  # noqa: BLE001 — one bad object must not stop the run
                stats.failed += 1
                stats.errors.append(f"{key}: {type(exc).__name__}: {exc}")
                logger.warning("Failed to read %s: %s", key, exc)
                continue

            if document is None:
                stats.failed += 1
                stats.errors.append(f"{key}: unreadable or empty")
                continue

            if existing is None:
                stats.added += 1
                # A backend without upsert cannot overwrite by chunk_id, so a
                # document left half-indexed by an interrupted run would be
                # duplicated rather than replaced. Clearing first costs one
                # delete-by-query against a document that usually has no chunks.
                if not dry_run and not self.vector_store.supports_upsert:
                    stats.chunks_deleted += self.vector_store.delete_by_source(*identity)
            else:
                stats.updated += 1
                if not dry_run:
                    # Chunk count can shrink when a document is edited, so the
                    # old chunks must go rather than be partly overwritten --
                    # an upsert alone would strand the surplus tail.
                    stats.chunks_deleted += self.vector_store.delete_by_source(*identity)
            to_ingest.append(document)

        removed = [identity for identity in indexed if identity not in seen]
        if self.delete_removed:
            for source_name, source_id in removed:
                stats.deleted += 1
                if not dry_run:
                    stats.chunks_deleted += self.vector_store.delete_by_source(source_name, source_id)
                logger.info("Deleted %s:%s — no longer in S3", source_name, source_id)

        if to_ingest and not dry_run:
            result = await self.orchestrator.ingest(to_ingest)
            stats.chunks_indexed = result.chunks_indexed
            stats.chunks_failed = result.chunks_failed
            if result.chunks_failed:
                stats.errors.append(
                    f"{result.chunks_failed} chunks failed to index — see the vector store log"
                )

        stats.duration_seconds = time.perf_counter() - started
        return stats

    def _indexed_sources(self) -> set[str]:
        """Source systems already present in the index.

        Needed so a source whose every document was deleted from S3 is still
        examined -- otherwise its orphaned chunks would never be noticed, since
        nothing in the bucket points at it any more.
        """
        stats = self.vector_store.stats()
        by_source = stats.get("chunks_by_source") or {}
        return set(by_source.keys())
