"""Incremental sync: the four cases, and that a re-run does nothing.

These run against the real LocalVectorStore and the real orchestrator with the
hash embedder, so the reconciliation is exercised end to end rather than mocked.
"""

import pytest

from app.config import get_settings
from app.embeddings import get_embedder
from app.ingestion.orchestrator import IngestionOrchestrator
from app.ingestion.s3_source import S3Object
from app.ingestion.sync import DocumentSync
from app.vectorstore.local_store import LocalVectorStore


class FakeSource:
    """An in-memory S3: a dict of key -> (etag, body)."""

    def __init__(self, documents: dict[str, tuple[str, str]]):
        self.bucket = "test-bucket"
        self.prefix = ""
        self.documents = documents
        self.fetched: list[str] = []
        self.enabled = True

    # The sync calls these two statics through the instance.
    from app.ingestion.s3_source import S3DocumentSource as _impl

    _source_of = staticmethod(_impl._source_of)
    _source_id_of = staticmethod(_impl._source_id_of)

    def list_objects(self):
        return {
            key: S3Object(key=key, etag=etag, size=len(body), last_modified="2026-01-01T00:00:00")
            for key, (etag, body) in self.documents.items()
        }

    def fetch(self, obj):
        self.fetched.append(obj.key)
        etag, body = self.documents[obj.key]
        from app.ingestion.corpus_simulator import SourceDocument

        return SourceDocument(
            source=self._source_of(obj.key),
            source_id=self._source_id_of(obj.key),
            title=obj.key,
            text=body,
            url=f"s3://test-bucket/{obj.key}",
            metadata={
                "source": self._source_of(obj.key),
                "source_id": self._source_id_of(obj.key),
                "source_fingerprint": etag,
                "access_roles": ["engineering"],
            },
        )


@pytest.fixture
def store():
    # Empty index path keeps it purely in memory.
    s = LocalVectorStore(index_path="", dim=get_settings().embedding_dim)
    s.ensure_index()
    return s


@pytest.fixture
def make_sync(store):
    settings = get_settings()

    def build(documents):
        source = FakeSource(documents)
        orchestrator = IngestionOrchestrator(
            embedder=get_embedder(settings),
            vector_store=store,
            chunk_size=settings.chunk_size,
            chunk_overlap=settings.chunk_overlap,
        )
        return source, DocumentSync(source, orchestrator, store)

    return build


async def test_a_first_run_adds_everything(make_sync, store):
    source, sync = make_sync({
        "confluence/a.md": ("etag-a", "# A\n" + "alpha content. " * 20),
        "claims/b.md": ("etag-b", "# B\n" + "beta content. " * 20),
    })
    stats = await sync.run()

    assert stats.scanned == 2
    assert stats.added == 2
    assert stats.updated == 0 and stats.deleted == 0 and stats.unchanged == 0
    assert stats.chunks_indexed > 0
    assert store.count() > 0


async def test_a_second_run_does_nothing(make_sync, store):
    """The property the whole design exists for: no re-embedding of an unchanged
    corpus. A watermark that was lost or written early would break this."""
    documents = {"confluence/a.md": ("etag-a", "# A\n" + "alpha content. " * 20)}
    source, sync = make_sync(documents)
    await sync.run()
    chunks_after_first = store.count()

    source.fetched.clear()
    stats = await sync.run()

    assert stats.unchanged == 1
    assert stats.added == 0 and stats.updated == 0 and stats.deleted == 0
    assert source.fetched == [], "an unchanged document must not even be fetched"
    assert store.count() == chunks_after_first


async def test_a_changed_fingerprint_reindexes(make_sync, store):
    documents = {"confluence/a.md": ("etag-v1", "# A\n" + "original text. " * 20)}
    source, sync = make_sync(documents)
    await sync.run()

    documents["confluence/a.md"] = ("etag-v2", "# A\n" + "revised text. " * 20)
    stats = await sync.run()

    assert stats.updated == 1
    assert stats.added == 0 and stats.unchanged == 0
    assert store.list_source_documents("confluence")["a"] == "etag-v2"


async def test_shrinking_a_document_strands_no_chunks(make_sync, store):
    """An upsert alone would leave the surplus tail of the old, longer version
    retrievable — so the old chunks are deleted before the new ones land."""
    documents = {"confluence/a.md": ("v1", "# A\n" + "long content. " * 400)}
    source, sync = make_sync(documents)
    await sync.run()
    long_count = store.count()
    assert long_count > 1

    documents["confluence/a.md"] = ("v2", "# A\nshort.")
    await sync.run()

    assert store.count() < long_count


async def test_a_document_deleted_from_s3_is_removed(make_sync, store):
    documents = {
        "confluence/a.md": ("etag-a", "# A\n" + "alpha. " * 20),
        "confluence/b.md": ("etag-b", "# B\n" + "beta. " * 20),
    }
    source, sync = make_sync(documents)
    await sync.run()

    del documents["confluence/b.md"]
    stats = await sync.run()

    assert stats.deleted == 1
    assert stats.unchanged == 1
    assert set(store.list_source_documents("confluence")) == {"a"}


async def test_keep_removed_leaves_it_indexed(make_sync, store):
    documents = {"confluence/a.md": ("e", "# A\n" + "alpha. " * 20)}
    source, sync = make_sync(documents)
    sync.delete_removed = False
    await sync.run()

    documents.clear()
    stats = await sync.run()

    assert stats.deleted == 0
    assert set(store.list_source_documents("confluence")) == {"a"}


async def test_a_dry_run_writes_nothing(make_sync, store):
    source, sync = make_sync({"confluence/a.md": ("e", "# A\n" + "alpha. " * 20)})
    stats = await sync.run(dry_run=True)

    assert stats.added == 1
    assert store.count() == 0, "a dry run must not index"


async def test_one_unreadable_document_does_not_stop_the_run(make_sync, store):
    source, sync = make_sync({
        "confluence/good.md": ("e1", "# Good\n" + "content. " * 20),
        "confluence/bad.md": ("e2", "# Bad\n" + "content. " * 20),
    })

    original = source.fetch

    def fetch(obj):
        if obj.key == "confluence/bad.md":
            raise OSError("S3 read failed")
        return original(obj)

    source.fetch = fetch
    stats = await sync.run()

    assert stats.failed == 1
    assert stats.added == 1
    assert any("bad.md" in error for error in stats.errors)
    assert set(store.list_source_documents("confluence")) == {"good"}


async def test_index_failures_are_reported_not_swallowed(make_sync, store, monkeypatch):
    """The bug this pins: a run read and embedded 2,000 documents, every bulk
    write was rejected, and it still reported success with chunks_indexed 0.
    Index failures must reach the caller so the scheduled task fails."""
    source, sync = make_sync({"confluence/a.md": ("e", "# A\n" + "alpha. " * 20)})

    real_index = store.index_documents
    monkeypatch.setattr(
        store, "index_documents", lambda docs: (0, len(docs))  # everything fails
    )

    stats = await sync.run()

    assert stats.added == 1
    assert stats.chunks_indexed == 0
    assert stats.chunks_failed > 0
    assert any("failed to index" in error for error in stats.errors)
    assert real_index is not None  # keeps the reference meaningful to linters


async def test_a_store_without_upsert_is_cleared_before_indexing(make_sync, store):
    """OpenSearch Serverless rejects a custom _id, so there is no upsert. An
    interrupted run would otherwise leave chunks that the next run duplicates."""
    source, sync = make_sync({"confluence/a.md": ("e", "# A\n" + "alpha. " * 20)})
    store.supports_upsert = False

    deleted: list[tuple[str, str]] = []
    original = store.delete_by_source

    def tracking_delete(source_name, source_id):
        deleted.append((source_name, source_id))
        return original(source_name, source_id)

    store.delete_by_source = tracking_delete
    await sync.run()

    assert ("confluence", "a") in deleted, "a new document must be cleared first"
