"""Response cache: keying, and the rule that a cache failure is never an error."""

import pytest

from app.cache.response_cache import ResponseCache


@pytest.fixture
def cache():
    """Enabled, but with no real Redis behind it — _redis() is patched per test."""
    return ResponseCache(backend="redis", host="localhost", ttl_seconds=60)


def test_disabled_without_a_host():
    assert ResponseCache(backend="redis", host="").enabled is False
    assert ResponseCache(backend="none", host="redis.example").enabled is False
    assert ResponseCache(backend="redis", host="redis.example").enabled is True


async def test_a_disabled_cache_is_always_a_miss():
    disabled = ResponseCache(backend="none")
    assert await disabled.get("any-key") is None
    await disabled.set("any-key", {"answer": "x"})  # must not raise
    assert disabled.stats()["hits"] == 0


def test_the_same_question_keys_the_same(cache):
    a = cache.key("What is the retention policy?", model="m", prompt_fingerprint="p")
    b = cache.key("  what IS the   Retention policy?  ", model="m", prompt_fingerprint="p")
    assert a == b, "casing and whitespace must not fragment the cache"


def test_punctuation_still_counts(cache):
    """Normalisation collapses whitespace, not meaning."""
    assert cache.key("is it open") != cache.key("is it open?")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"source_filter": "jira"},
        {"access_roles": ["engineering"]},
        {"model": "different-model"},
        {"prompt_fingerprint": "different-prompt"},
        {"history": [{"role": "user", "content": "earlier turn"}]},
    ],
)
def test_anything_that_changes_the_answer_changes_the_key(cache, kwargs):
    base = cache.key("same question", model="m", prompt_fingerprint="p")
    varied = cache.key("same question", **{"model": "m", "prompt_fingerprint": "p", **kwargs})
    assert base != varied


def test_role_order_does_not_matter(cache):
    a = cache.key("q", access_roles=["support", "engineering"])
    b = cache.key("q", access_roles=["engineering", "support"])
    assert a == b


def test_a_read_failure_is_a_miss_not_an_exception(cache):
    class Exploding:
        async def get(self, key):
            raise ConnectionError("redis is gone")

    cache._client = Exploding()
    import asyncio

    assert asyncio.run(cache.get("k")) is None
    assert cache.errors == 1
    assert cache.hits == 0


def test_a_write_failure_is_swallowed(cache):
    class Exploding:
        async def set(self, key, value, ex=None):
            raise ConnectionError("redis is gone")

    cache._client = Exploding()
    import asyncio

    asyncio.run(cache.set("k", {"answer": "x"}))  # must not raise
    assert cache.errors == 1


async def test_a_corrupt_entry_is_discarded(cache):
    class Garbage:
        async def get(self, key):
            return "{not json"

    cache._client = Garbage()
    assert await cache.get("k") is None
    assert cache.errors == 1


async def test_a_hit_returns_the_stored_payload(cache):
    stored = {}

    class Fake:
        async def set(self, key, value, ex=None):
            stored[key] = value

        async def get(self, key):
            return stored.get(key)

    cache._client = Fake()
    await cache.set("k", {"answer": "cached answer", "route": "rag"})
    assert await cache.get("k") == {"answer": "cached answer", "route": "rag"}
    assert cache.hits == 1 and cache.misses == 0

    assert await cache.get("absent") is None
    assert cache.misses == 1
    assert cache.stats()["hit_rate"] == 0.5


def test_keys_are_namespaced_and_versioned(cache):
    key = cache.key("q")
    assert key.startswith("flexpal:chat:v1:")
