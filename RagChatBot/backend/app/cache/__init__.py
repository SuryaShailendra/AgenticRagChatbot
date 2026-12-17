"""Response caching."""

from functools import lru_cache

from app.cache.response_cache import ResponseCache
from app.config import Settings

__all__ = ["ResponseCache", "get_response_cache"]


# Cached on primitives, not on Settings, which pydantic does not make hashable --
# the same shape as get_router, get_vector_store and get_jira_tool.
@lru_cache(maxsize=1)
def _build_cache(
    backend: str, host: str, port: int, ttl_seconds: int, use_tls: bool, timeout_seconds: float
) -> ResponseCache:
    return ResponseCache(
        backend=backend,
        host=host,
        port=port,
        ttl_seconds=ttl_seconds,
        use_tls=use_tls,
        timeout_seconds=timeout_seconds,
    )


def get_response_cache(settings: Settings) -> ResponseCache:
    """One cache client per process. Disabled, not absent, when unconfigured."""
    return _build_cache(
        settings.cache_backend,
        settings.redis_host,
        settings.redis_port,
        settings.cache_ttl_seconds,
        settings.redis_tls,
        settings.redis_timeout_seconds,
    )
