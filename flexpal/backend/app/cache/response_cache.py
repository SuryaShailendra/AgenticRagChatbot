"""Exact-match response cache.

Sits between the input guardrail and routing: a repeated question is answered
from Redis without an embedding call, a retrieval, or a generation. At roughly
$0.004 per cited answer that is the whole saving, and it removes about 2.5s of
latency.

Two things this deliberately does NOT do.

It does not cache the Jira branch. Those answers are live tracker state, and the
entire reason that branch exists is that an indexed snapshot goes stale; serving
"which P0s are open right now" from a cache would reintroduce exactly the
staleness the tool was built to avoid. The caller decides what is cacheable,
so this class never has to know about routes.

It does not match semantically. A near-duplicate question gets a full answer.
Semantic matching needs a similarity threshold, and a threshold set even
slightly loose serves a confident answer to a question nobody asked. Exact match
is the version that cannot be wrong.
"""

import hashlib
import json
import logging

logger = logging.getLogger(__name__)

# Bumped when the cached payload's shape changes, so an old entry written by a
# previous deploy can never be deserialised into the current response model.
SCHEMA_VERSION = "v1"


class ResponseCache:
    """Redis-backed, with a no-op mode so the app runs unchanged without it."""

    def __init__(
        self,
        backend: str = "none",
        host: str = "",
        port: int = 6379,
        ttl_seconds: int = 3600,
        use_tls: bool = False,
        timeout_seconds: float = 2.0,
        namespace: str = "flexpal",
    ):
        self.backend = backend
        self.enabled = backend == "redis" and bool(host)
        self.ttl_seconds = ttl_seconds
        self.namespace = namespace
        self._host = host
        self._port = port
        self._use_tls = use_tls
        self._timeout = timeout_seconds
        self._client = None
        self.hits = 0
        self.misses = 0
        self.errors = 0

    def _redis(self):
        if self._client is None:
            import redis.asyncio as redis

            self._client = redis.Redis(
                host=self._host,
                port=self._port,
                ssl=self._use_tls,
                socket_timeout=self._timeout,
                socket_connect_timeout=self._timeout,
                decode_responses=True,
                # The cache must never be the reason a request fails, so a
                # health check that cannot reach Redis is a miss, not an error.
                retry_on_timeout=False,
            )
        return self._client

    def key(
        self,
        question: str,
        history: list[dict] | None = None,
        source_filter: str | None = None,
        access_roles: list[str] | None = None,
        model: str = "",
        prompt_fingerprint: str = "",
    ) -> str:
        """Everything that can change the answer goes into the key.

        The model and prompt fingerprint are in here for a specific reason:
        without them, changing the answer prompt or routing to a different model
        would keep serving answers produced by the old one until the TTL expired,
        which is the kind of bug that looks like the model ignoring a prompt
        change. RBAC roles are in here because retrieval filters on them — two
        users with different roles can legitimately get different answers, and
        collapsing them would leak a chunk one of them cannot see.
        """
        payload = {
            "schema": SCHEMA_VERSION,
            # Normalised, so trailing whitespace and casing do not fragment the
            # cache. Internal punctuation is kept: it changes meaning.
            "question": " ".join(question.lower().split()),
            "history": [
                {"role": turn["role"], "content": " ".join(turn["content"].lower().split())}
                for turn in (history or [])[-6:]
            ],
            "source": source_filter or "",
            "roles": sorted(access_roles or []),
            "model": model,
            "prompt": prompt_fingerprint,
        }
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return f"{self.namespace}:chat:{SCHEMA_VERSION}:{digest}"

    async def get(self, key: str) -> dict | None:
        if not self.enabled:
            return None
        try:
            raw = await self._redis().get(key)
        except Exception as exc:  # noqa: BLE001 — a cache failure is a miss
            self.errors += 1
            logger.warning("Cache read failed, treating as a miss: %s", exc)
            return None

        if raw is None:
            self.misses += 1
            return None

        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            self.errors += 1
            logger.warning("Discarding an unreadable cache entry at %s", key)
            return None

        self.hits += 1
        return value

    async def set(self, key: str, value: dict) -> None:
        if not self.enabled:
            return
        try:
            await self._redis().set(
                key, json.dumps(value, separators=(",", ":")), ex=self.ttl_seconds
            )
        except Exception as exc:  # noqa: BLE001 — a write failure is not an error
            self.errors += 1
            logger.warning("Cache write failed, answer served uncached: %s", exc)

    def stats(self) -> dict:
        total = self.hits + self.misses
        return {
            "backend": self.backend,
            "enabled": self.enabled,
            "ttl_seconds": self.ttl_seconds if self.enabled else 0,
            "hits": self.hits,
            "misses": self.misses,
            "errors": self.errors,
            "hit_rate": round(self.hits / total, 3) if total else 0.0,
        }

    async def health_check(self) -> bool:
        if not self.enabled:
            return False
        try:
            return bool(await self._redis().ping())
        except Exception:
            return False
