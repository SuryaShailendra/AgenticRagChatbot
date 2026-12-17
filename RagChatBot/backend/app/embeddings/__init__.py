"""Embedder factory."""

from functools import lru_cache

from app.config import Settings
from app.embeddings.bedrock_embedder import BedrockEmbedder, Embedder, HashEmbedder

__all__ = ["Embedder", "BedrockEmbedder", "HashEmbedder", "get_embedder"]


@lru_cache(maxsize=2)
def _build_embedder(backend: str, model_id: str, dim: int, region: str, concurrency: int) -> Embedder:
    if backend == "hash":
        return HashEmbedder(dim=dim)
    return BedrockEmbedder(
        model_id=model_id, dim=dim, aws_region=region, max_concurrency=concurrency
    )


def get_embedder(settings: Settings) -> Embedder:
    return _build_embedder(
        settings.embedding_backend,
        settings.embedding_model_id,
        settings.embedding_dim,
        settings.aws_region,
        settings.embedding_concurrency,
    )
