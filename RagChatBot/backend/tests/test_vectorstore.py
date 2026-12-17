import pytest

from app.vectorstore.base import Document
from app.vectorstore.local_store import LocalVectorStore


def doc(chunk_id: str, embedding: list[float], **metadata) -> Document:
    return Document(chunk_id=chunk_id, content=f"content {chunk_id}", embedding=embedding, metadata=metadata)


@pytest.fixture
def store() -> LocalVectorStore:
    s = LocalVectorStore(dim=3)
    s.index_documents([
        doc("a", [1.0, 0.0, 0.0], source="confluence", source_id="P1", access_roles=["engineering"]),
        doc("b", [0.0, 1.0, 0.0], source="jira", source_id="J1", access_roles=["support"]),
        doc("c", [0.9, 0.1, 0.0], source="confluence", source_id="P2", access_roles=["engineering", "finance"]),
    ])
    return s


def test_search_orders_by_cosine_similarity(store) -> None:
    hits = store.search([1.0, 0.0, 0.0], top_k=3)
    assert [h.chunk_id for h in hits] == ["a", "c", "b"]
    assert hits[0].score == pytest.approx(1.0, abs=1e-6)


def test_search_respects_top_k(store) -> None:
    assert len(store.search([1.0, 0.0, 0.0], top_k=2)) == 2


def test_rbac_filters_out_inaccessible_chunks(store) -> None:
    hits = store.search([0.0, 1.0, 0.0], top_k=5, access_roles=["engineering"])
    assert {h.chunk_id for h in hits} == {"a", "c"}, "the support-only chunk must not surface"


def test_role_intersection_is_enough(store) -> None:
    hits = store.search([1.0, 0.0, 0.0], top_k=5, access_roles=["finance"])
    assert [h.chunk_id for h in hits] == ["c"]


def test_source_filter(store) -> None:
    hits = store.search([1.0, 0.0, 0.0], top_k=5, source_filter="jira")
    assert [h.chunk_id for h in hits] == ["b"]


def test_reindexing_same_chunk_id_upserts(store) -> None:
    before = store.count()
    store.index_documents([doc("a", [0.0, 0.0, 1.0], source="confluence", source_id="P1")])

    assert store.count() == before, "an existing chunk_id must update in place"
    assert [h.chunk_id for h in store.search([0.0, 0.0, 1.0], top_k=1)] == ["a"]


def test_delete_by_source_removes_only_that_document(store) -> None:
    removed = store.delete_by_source("confluence", "P1")
    assert removed == 1
    assert {h.chunk_id for h in store.search([1.0, 1.0, 1.0], top_k=5)} == {"b", "c"}


def test_wrong_dimension_is_rejected_not_indexed(store) -> None:
    indexed, failed = store.index_documents([doc("bad", [1.0, 0.0])])
    assert (indexed, failed) == (0, 1)


def test_query_dimension_mismatch_returns_no_hits(store) -> None:
    assert store.search([1.0, 0.0], top_k=3) == []


def test_empty_store_returns_no_hits() -> None:
    assert LocalVectorStore(dim=3).search([1.0, 0.0, 0.0]) == []


def test_reset_empties_the_index(store) -> None:
    store.reset()
    assert store.count() == 0


def test_persist_and_reload_round_trips(tmp_path) -> None:
    path = tmp_path / "idx"
    first = LocalVectorStore(index_path=path, dim=3)
    first.index_documents([doc("a", [1.0, 0.0, 0.0], source="confluence", source_id="P1")])
    first.persist()

    second = LocalVectorStore(index_path=path, dim=3)
    assert second.count() == 1
    assert second.search([1.0, 0.0, 0.0], top_k=1)[0].chunk_id == "a"
