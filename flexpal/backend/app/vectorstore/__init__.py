"""Vector store factory."""

import logging
from functools import lru_cache

from app.config import Settings
from app.vectorstore.base import Document, SearchHit, VectorStore

logger = logging.getLogger(__name__)

__all__ = ["Document", "SearchHit", "VectorStore", "get_vector_store"]


@lru_cache(maxsize=1)
def _build_store(
    backend: str, index_path: str, dim: int, host: str, port: int, index_name: str, region: str
) -> VectorStore:
    if backend == "opensearch":
        from app.vectorstore.opensearch_store import OpenSearchVectorStore

        store = OpenSearchVectorStore(
            host=host, port=port, index_name=index_name, dim=dim, aws_region=region
        )
    else:
        from app.vectorstore.local_store import LocalVectorStore

        store = LocalVectorStore(index_path=index_path, dim=dim)

    store.ensure_index()
    logger.info("Vector store ready: %s", store.stats())
    return store


def get_vector_store(settings: Settings) -> VectorStore:
    return _build_store(
        settings.vector_backend,
        settings.local_index_path,
        settings.embedding_dim,
        settings.opensearch_host,
        settings.opensearch_port,
        settings.opensearch_index,
        settings.aws_region,
    )
