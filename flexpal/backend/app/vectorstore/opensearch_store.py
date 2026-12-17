"""OpenSearch vector store — the production backend.

Uses k-NN (HNSW) with a cosine space, and filters on RBAC roles inside the query
so a user never retrieves a chunk their role cannot see. Imported lazily by the
factory: the simulation does not need opensearch-py installed.
"""

import logging
from typing import Any

from app.vectorstore.base import Document, SearchHit, VectorStore

logger = logging.getLogger(__name__)


class OpenSearchVectorStore(VectorStore):
    def __init__(
        self,
        host: str,
        port: int = 443,
        index_name: str = "flexpal-docs",
        dim: int = 1024,
        use_ssl: bool = True,
        aws_region: str | None = None,
        username: str | None = None,
        password: str | None = None,
    ):
        self.index_name = index_name
        self.dim = dim
        # Serverless vector collections reject a custom document _id outright,
        # so every bulk action carrying one fails. Without an _id there is no
        # upsert, and the caller has to delete before re-indexing instead.
        self.is_serverless = "aoss" in host
        self.supports_upsert = not self.is_serverless
        self._client = self._build_client(host, port, use_ssl, aws_region, username, password)

    def _build_client(self, host, port, use_ssl, aws_region, username, password) -> Any:
        from opensearchpy import OpenSearch, RequestsHttpConnection

        kwargs: dict[str, Any] = {
            "hosts": [{"host": host, "port": port}],
            "use_ssl": use_ssl,
            "verify_certs": use_ssl,
            "connection_class": RequestsHttpConnection,
            "timeout": 30,
            "max_retries": 3,
            "retry_on_timeout": True,
        }

        if aws_region:
            # SigV4 against OpenSearch Serverless / managed domains with IAM auth.
            import boto3
            from opensearchpy import AWSV4SignerAuth

            credentials = boto3.Session().get_credentials()
            service = "aoss" if "aoss" in host else "es"
            kwargs["http_auth"] = AWSV4SignerAuth(credentials, aws_region, service)
        elif username:
            kwargs["http_auth"] = (username, password)

        return OpenSearch(**kwargs)

    def ensure_index(self) -> None:
        if self._client.indices.exists(index=self.index_name):
            logger.info("OpenSearch index %s already exists", self.index_name)
            return
        logger.info("Creating OpenSearch index %s (dim=%d)", self.index_name, self.dim)
        self._client.indices.create(
            index=self.index_name,
            body={
                "settings": {"index": {"knn": True, "knn.algo_param.ef_search": 100}},
                "mappings": {
                    "properties": {
                        "chunk_id": {"type": "keyword"},
                        "content": {"type": "text"},
                        "embedding": {
                            "type": "knn_vector",
                            "dimension": self.dim,
                            "method": {
                                "name": "hnsw",
                                "space_type": "cosinesimil",
                                "engine": "faiss",
                                "parameters": {"ef_construction": 128, "m": 24},
                            },
                        },
                        "source": {"type": "keyword"},
                        "source_id": {"type": "keyword"},
                        "title": {"type": "text"},
                        "url": {"type": "keyword"},
                        "access_roles": {"type": "keyword"},
                        # The source system's version marker for the document
                        # this chunk came from, used to drive incremental sync.
                        "source_fingerprint": {"type": "keyword"},
                    }
                },
            },
        )
        logger.info("Created OpenSearch index %s (dim=%d)", self.index_name, self.dim)

    def index_documents(self, documents: list[Document]) -> tuple[int, int]:
        if not documents:
            return 0, 0
        from opensearchpy.helpers import bulk

        actions = []
        for doc in documents:
            action: dict[str, Any] = {
                "_index": self.index_name,
                "_source": {
                    "chunk_id": doc.chunk_id,
                    "content": doc.content,
                    "embedding": doc.embedding,
                    **doc.metadata,
                },
            }
            if not self.is_serverless:
                action["_id"] = doc.chunk_id
            actions.append(action)

        indexed, errors = bulk(self._client, actions, stats_only=False, raise_on_error=False)
        if errors:
            # The count alone is useless for diagnosis -- a whole run can fail
            # for one reason and leave nothing to say what it was. Log the first
            # error in full; they are almost always identical.
            logger.warning(
                "OpenSearch bulk index: %d of %d failed. First error: %s",
                len(errors), len(actions), errors[0],
            )
        return indexed, len(errors)

    def search(
        self,
        query_embedding: list[float],
        top_k: int = 10,
        access_roles: list[str] | None = None,
        source_filter: str | None = None,
    ) -> list[SearchHit]:
        knn: dict[str, Any] = {"vector": query_embedding, "k": top_k}
        filters = []
        if access_roles:
            filters.append({"terms": {"access_roles": access_roles}})
        if source_filter:
            filters.append({"term": {"source": source_filter}})
        if filters:
            knn["filter"] = {"bool": {"must": filters}}

        response = self._client.search(
            index=self.index_name,
            body={"size": top_k, "query": {"knn": {"embedding": knn}}},
        )

        hits = []
        for hit in response["hits"]["hits"]:
            source = dict(hit["_source"])
            content = source.pop("content", "")
            source.pop("embedding", None)
            hits.append(
                SearchHit(
                    chunk_id=source.get("chunk_id", hit["_id"]),
                    content=content,
                    score=float(hit["_score"]),
                    metadata=source,
                )
            )
        return hits

    def list_source_documents(self, source: str | None = None) -> dict[str, str]:
        """Composite aggregation over source_id, paged.

        A composite agg rather than a plain terms agg because a terms agg is
        capped and would silently omit documents past the cap -- which would
        make the sync job treat indexed documents as new and re-embed them.
        """
        if not self._client.indices.exists(index=self.index_name):
            return {}

        query: dict[str, Any] = (
            {"term": {"source": source}} if source else {"match_all": {}}
        )
        found: dict[str, str] = {}
        after: dict | None = None

        while True:
            composite: dict[str, Any] = {
                "size": 1000,
                "sources": [{"source_id": {"terms": {"field": "source_id"}}}],
            }
            if after:
                composite["after"] = after

            response = self._client.search(
                index=self.index_name,
                body={
                    "size": 0,
                    "query": query,
                    "aggs": {
                        "docs": {
                            "composite": composite,
                            "aggs": {
                                "fingerprint": {
                                    "terms": {"field": "source_fingerprint", "size": 1}
                                }
                            },
                        }
                    },
                },
            )

            buckets = response["aggregations"]["docs"]["buckets"]
            for bucket in buckets:
                prints = bucket["fingerprint"]["buckets"]
                found[bucket["key"]["source_id"]] = prints[0]["key"] if prints else ""

            after = response["aggregations"]["docs"].get("after_key")
            if not after or not buckets:
                return found

    def delete_by_source(self, source: str, source_id: str) -> int:
        from opensearchpy.exceptions import NotFoundError

        try:
            if self.is_serverless:
                return self._delete_by_search_and_bulk(source, source_id)
            return self._delete_by_query(source, source_id)
        except NotFoundError:
            # The index does not exist yet, so there is nothing to delete and a
            # sync that is about to create these documents should carry on.
            return 0

    def _delete_by_source_query(self, source: str, source_id: str) -> dict:
        return {
            "bool": {
                "must": [
                    {"term": {"source": source}},
                    {"term": {"source_id": str(source_id)}},
                ]
            }
        }

    def _delete_by_search_and_bulk(self, source: str, source_id: str) -> int:
        """Serverless has no _delete_by_query, so find the ids and bulk delete.

        Serverless also refuses a custom _id on write, which means the ids are
        generated and cannot be derived from chunk_id -- they have to be read
        back. Without this, editing a document would leave the previous
        version's chunks retrievable alongside the new ones, and deleting a
        document at source would never remove it from the index at all.
        """
        from opensearchpy.helpers import bulk

        deleted = 0
        # Bounded because Serverless is eventually consistent: a search run
        # immediately after a delete can still return what was just removed,
        # which would otherwise loop forever.
        for _ in range(20):
            response = self._client.search(
                index=self.index_name,
                body={
                    "size": 1000,
                    "_source": False,
                    "query": self._delete_by_source_query(source, source_id),
                },
            )
            hits = response["hits"]["hits"]
            if not hits:
                break

            actions = [
                {"_op_type": "delete", "_index": self.index_name, "_id": hit["_id"]}
                for hit in hits
            ]
            succeeded, errors = bulk(
                self._client, actions, stats_only=False, raise_on_error=False
            )
            deleted += succeeded
            if errors:
                logger.warning(
                    "Deleting %s:%s — %d of %d failed. First error: %s",
                    source, source_id, len(errors), len(actions), errors[0],
                )
                break
            if len(hits) < 1000:
                break

        return deleted

    def _delete_by_query(self, source: str, source_id: str) -> int:
        response = self._client.delete_by_query(
            index=self.index_name,
            body={"query": self._delete_by_source_query(source, source_id)},
        )
        return int(response.get("deleted", 0))

    def reset(self) -> None:
        if self._client.indices.exists(index=self.index_name):
            self._client.indices.delete(index=self.index_name)
            logger.info("Deleted OpenSearch index %s", self.index_name)
        self.ensure_index()

    def count(self) -> int:
        return int(self._client.count(index=self.index_name)["count"])

    def stats(self) -> dict:
        # chunks_by_source matches what LocalVectorStore reports, so /api/health
        # reads the same on both backends -- and the sync job uses it to find a
        # source whose every document has been deleted from S3, which nothing in
        # the bucket points at any more.
        by_source: dict[str, int] = {}
        try:
            if self._client.indices.exists(index=self.index_name):
                response = self._client.search(
                    index=self.index_name,
                    body={
                        "size": 0,
                        "aggs": {"sources": {"terms": {"field": "source", "size": 50}}},
                    },
                )
                by_source = {
                    bucket["key"]: bucket["doc_count"]
                    for bucket in response["aggregations"]["sources"]["buckets"]
                }
        except Exception as exc:  # noqa: BLE001 — stats must not fail a health check
            logger.warning("Could not aggregate chunks by source: %s", exc)

        return {
            "backend": "opensearch",
            "index": self.index_name,
            "chunks": self.count(),
            "dimension": self.dim,
            "chunks_by_source": by_source,
        }
