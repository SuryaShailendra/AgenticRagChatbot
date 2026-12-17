"""In-process vector store.

Backs the 8,500-document simulation and the test suite: exact cosine similarity
over a NumPy matrix, with the same filtering semantics as the OpenSearch backend
(RBAC role intersection, source filter). Persists to a single .npz + JSON pair so
a simulated corpus survives a restart.

Exact search is O(n) per query. At simulation scale (~10^4-10^5 chunks) that is
a few milliseconds and avoids standing up a cluster; production uses OpenSearch,
whose HNSW index is approximate but scales past this.
"""

import json
import logging
import threading
from pathlib import Path

import numpy as np

from app.vectorstore.base import Document, SearchHit, VectorStore

logger = logging.getLogger(__name__)


class LocalVectorStore(VectorStore):
    def __init__(self, index_path: str | Path | None = None, dim: int = 1024):
        self.index_path = Path(index_path) if index_path else None
        self.dim = dim
        self._lock = threading.Lock()
        self._vectors: np.ndarray = np.zeros((0, dim), dtype=np.float32)
        self._records: list[dict] = []
        self._by_chunk_id: dict[str, int] = {}
        if self.index_path:
            self._load()

    # --- lifecycle ---------------------------------------------------------

    def ensure_index(self) -> None:
        if self.index_path:
            self.index_path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self) -> None:
        vectors_file = self.index_path.with_suffix(".npz")
        records_file = self.index_path.with_suffix(".json")
        if not (vectors_file.exists() and records_file.exists()):
            return
        try:
            self._vectors = np.load(vectors_file)["vectors"].astype(np.float32)
            self._records = json.loads(records_file.read_text())
            self._by_chunk_id = {r["chunk_id"]: i for i, r in enumerate(self._records)}
            if self._vectors.shape[0]:
                self.dim = self._vectors.shape[1]
            logger.info("Loaded %d chunks from %s", len(self._records), vectors_file)
        except Exception:
            logger.exception("Could not load local index; starting empty")
            self._vectors = np.zeros((0, self.dim), dtype=np.float32)
            self._records = []
            self._by_chunk_id = {}

    def persist(self) -> None:
        if not self.index_path:
            return
        self.ensure_index()
        np.savez_compressed(self.index_path.with_suffix(".npz"), vectors=self._vectors)
        self.index_path.with_suffix(".json").write_text(json.dumps(self._records))
        logger.info("Persisted %d chunks to %s", len(self._records), self.index_path)

    # --- writes ------------------------------------------------------------

    def index_documents(self, documents: list[Document]) -> tuple[int, int]:
        if not documents:
            return 0, 0

        indexed, failed = 0, 0
        new_vectors, new_records = [], []

        with self._lock:
            for doc in documents:
                if not doc.embedding or len(doc.embedding) != self.dim:
                    logger.warning(
                        "Skipping %s: embedding dim %d != index dim %d",
                        doc.chunk_id,
                        len(doc.embedding or []),
                        self.dim,
                    )
                    failed += 1
                    continue

                record = {
                    "chunk_id": doc.chunk_id,
                    "content": doc.content,
                    "metadata": doc.metadata,
                }
                vector = _l2_normalize(np.asarray(doc.embedding, dtype=np.float32))

                existing = self._by_chunk_id.get(doc.chunk_id)
                if existing is not None:
                    # Upsert, so re-ingesting a source does not duplicate chunks.
                    self._records[existing] = record
                    self._vectors[existing] = vector
                else:
                    new_records.append(record)
                    new_vectors.append(vector)
                indexed += 1

            if new_vectors:
                start = len(self._records)
                self._vectors = np.vstack([self._vectors, np.asarray(new_vectors, dtype=np.float32)])
                self._records.extend(new_records)
                for offset, record in enumerate(new_records):
                    self._by_chunk_id[record["chunk_id"]] = start + offset

        return indexed, failed

    def list_source_documents(self, source: str | None = None) -> dict[str, str]:
        with self._lock:
            found: dict[str, str] = {}
            for record in self._records:
                metadata = record["metadata"]
                if source is not None and metadata.get("source") != source:
                    continue
                source_id = metadata.get("source_id")
                if source_id:
                    # Every chunk of a document carries the same fingerprint, so
                    # the last one seen is as good as the first.
                    found[source_id] = metadata.get("source_fingerprint", "")
            return found

    def delete_by_source(self, source: str, source_id: str) -> int:
        with self._lock:
            keep = [
                i
                for i, r in enumerate(self._records)
                if not (
                    r["metadata"].get("source") == source
                    and str(r["metadata"].get("source_id")) == str(source_id)
                )
            ]
            removed = len(self._records) - len(keep)
            if removed:
                self._vectors = self._vectors[keep]
                self._records = [self._records[i] for i in keep]
                self._by_chunk_id = {r["chunk_id"]: i for i, r in enumerate(self._records)}
        return removed

    def reset(self) -> None:
        with self._lock:
            self._vectors = np.zeros((0, self.dim), dtype=np.float32)
            self._records = []
            self._by_chunk_id = {}
        logger.info("Local index reset")

    # --- reads -------------------------------------------------------------

    def search(
        self,
        query_embedding: list[float],
        top_k: int = 10,
        access_roles: list[str] | None = None,
        source_filter: str | None = None,
    ) -> list[SearchHit]:
        with self._lock:
            if not self._records:
                return []
            vectors = self._vectors
            records = self._records

            query = _l2_normalize(np.asarray(query_embedding, dtype=np.float32))
            if query.shape[0] != vectors.shape[1]:
                logger.warning(
                    "Query dim %d != index dim %d; no hits", query.shape[0], vectors.shape[1]
                )
                return []

            # Both sides are L2-normalized, so the dot product is cosine similarity.
            scores = vectors @ query

            allowed = set(access_roles) if access_roles else None
            candidates = []
            for i, record in enumerate(records):
                metadata = record["metadata"]
                if source_filter and metadata.get("source") != source_filter:
                    continue
                if allowed is not None:
                    roles = set(metadata.get("access_roles") or ["default"])
                    if not roles & allowed:
                        continue
                candidates.append(i)

            if not candidates:
                return []

            candidate_scores = scores[candidates]
            limit = min(top_k, len(candidates))
            # argpartition keeps this O(n) rather than sorting every candidate.
            top = np.argpartition(-candidate_scores, limit - 1)[:limit]
            top = top[np.argsort(-candidate_scores[top])]

            return [
                SearchHit(
                    chunk_id=records[candidates[j]]["chunk_id"],
                    content=records[candidates[j]]["content"],
                    score=float(candidate_scores[j]),
                    metadata=records[candidates[j]]["metadata"],
                )
                for j in top
            ]

    def count(self) -> int:
        return len(self._records)

    def stats(self) -> dict:
        sources: dict[str, int] = {}
        for record in self._records:
            source = record["metadata"].get("source", "unknown")
            sources[source] = sources.get(source, 0) + 1
        return {
            "backend": "local",
            "chunks": len(self._records),
            "dimension": self.dim,
            "chunks_by_source": sources,
            "index_path": str(self.index_path) if self.index_path else None,
        }


def _l2_normalize(vector: np.ndarray) -> np.ndarray:
    norm = np.linalg.norm(vector)
    return vector if norm == 0 else vector / norm
