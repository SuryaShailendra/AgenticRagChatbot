"""Bedrock embeddings (Amazon Titan).

Titan's InvokeModel takes one text per call, so a corpus of tens of thousands of
chunks is embedded with bounded concurrency rather than a serial loop. boto3's
adaptive retry mode handles the throttling that follows from pushing that hard.

A `hash` backend is also provided: deterministic pseudo-embeddings with no API
calls, used by the test suite and available to the simulation when you want to
exercise the pipeline without spending anything. It carries no semantics, so
retrieval quality under it is meaningless — it only proves the plumbing.
"""

import asyncio
import hashlib
import json
import logging
import struct
from abc import ABC, abstractmethod

logger = logging.getLogger(__name__)


class Embedder(ABC):
    dim: int

    @abstractmethod
    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch of texts, in order."""

    async def embed_one(self, text: str) -> list[float]:
        return (await self.embed([text]))[0]


class BedrockEmbedder(Embedder):
    def __init__(
        self,
        model_id: str = "amazon.titan-embed-text-v2:0",
        dim: int = 1024,
        aws_region: str = "us-east-1",
        max_concurrency: int = 16,
    ):
        import boto3
        from botocore.config import Config

        self.model_id = model_id
        self.dim = dim
        self.max_concurrency = max_concurrency
        self._client = boto3.client(
            "bedrock-runtime",
            region_name=aws_region,
            config=Config(
                retries={"max_attempts": 8, "mode": "adaptive"},
                # Must cover max_concurrency or urllib3 thrashes connections:
                # botocore defaults to 10, and every in-flight call above that
                # discards and reopens a TLS connection, which dominates runtime.
                max_pool_connections=max(max_concurrency, 10),
                connect_timeout=5,
                read_timeout=30,
            ),
        )

    def _invoke(self, text: str) -> list[float]:
        body: dict = {"inputText": text}
        if "titan-embed-text-v2" in self.model_id:
            # v2 supports output dimension reduction; v1 is fixed at 1536.
            body["dimensions"] = self.dim
            body["normalize"] = True
        response = self._client.invoke_model(modelId=self.model_id, body=json.dumps(body))
        return json.loads(response["body"].read())["embedding"]

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []

        semaphore = asyncio.Semaphore(self.max_concurrency)

        async def one(text: str) -> list[float]:
            async with semaphore:
                # boto3 is synchronous; a thread keeps the event loop free.
                return await asyncio.to_thread(self._invoke, text)

        return await asyncio.gather(*(one(text) for text in texts))


class HashEmbedder(Embedder):
    """Deterministic, offline, free. No semantic meaning — plumbing only."""

    def __init__(self, dim: int = 1024):
        self.dim = dim

    def _vector(self, text: str) -> list[float]:
        # Expand a digest into `dim` floats, then L2-normalize so cosine behaves.
        needed = self.dim * 4
        buffer = b""
        counter = 0
        while len(buffer) < needed:
            buffer += hashlib.sha256(f"{counter}:{text}".encode()).digest()
            counter += 1
        values = [
            struct.unpack("<I", buffer[i : i + 4])[0] / 2**32 - 0.5
            for i in range(0, needed, 4)
        ]
        norm = sum(v * v for v in values) ** 0.5 or 1.0
        return [v / norm for v in values]

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(text) for text in texts]
