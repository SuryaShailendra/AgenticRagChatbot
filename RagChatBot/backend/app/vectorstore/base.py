"""Vector store interface.

Two backends implement it: LocalVectorStore (in-process, used by the corpus
simulation and the tests) and OpenSearchVectorStore (production). The RAG
pipeline only ever sees this interface, so swapping backends is a config change.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class Document:
    """One indexed chunk."""

    chunk_id: str
    content: str
    embedding: list[float] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)


@dataclass
class SearchHit:
    chunk_id: str
    content: str
    score: float
    metadata: dict = field(default_factory=dict)


class VectorStore(ABC):
    # Whether index_documents overwrites an existing chunk with the same
    # chunk_id. False means the caller must delete a document's chunks before
    # re-indexing it, or the old and new versions both end up retrievable.
    supports_upsert: bool = True

    @abstractmethod
    def ensure_index(self) -> None:
        """Create the index if it does not exist. Safe to call repeatedly."""

    @abstractmethod
    def index_documents(self, documents: list[Document]) -> tuple[int, int]:
        """Bulk index. Returns (indexed, failed)."""

    @abstractmethod
    def search(
        self,
        query_embedding: list[float],
        top_k: int = 10,
        access_roles: list[str] | None = None,
        source_filter: str | None = None,
    ) -> list[SearchHit]:
        """k-NN search, filtered by RBAC role and optionally by source."""

    @abstractmethod
    def delete_by_source(self, source: str, source_id: str) -> int:
        """Delete every chunk belonging to one source document."""

    @abstractmethod
    def list_source_documents(self, source: str | None = None) -> dict[str, str]:
        """Map source_id -> source_fingerprint for everything indexed.

        This is what makes an incremental sync possible without a watermark.
        The fingerprint is the source system's own version marker (for S3, the
        object ETag), so comparing it against the source tells the job exactly
        which documents are new, which changed, and which were deleted. Keeping
        that state in the index rather than in a separate watermark means it
        cannot drift out of step with what is actually indexed, and an
        out-of-order or repeated upload is handled correctly.

        A document indexed without a fingerprint maps to "".
        """

    @abstractmethod
    def reset(self) -> None:
        """Drop every indexed chunk. Used before a fresh corpus load."""

    @abstractmethod
    def count(self) -> int:
        """Number of indexed chunks."""

    @abstractmethod
    def stats(self) -> dict:
        """Backend-reported index statistics."""
