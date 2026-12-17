import pytest

from app.ingestion.chunker import RecursiveChunker


def test_short_text_is_one_chunk() -> None:
    chunks = RecursiveChunker(chunk_size=512).chunk_document("Short text.", {"source_id": "a"})
    assert len(chunks) == 1
    assert chunks[0].content == "Short text."


def test_no_chunk_exceeds_chunk_size_even_with_overlap() -> None:
    chunker = RecursiveChunker(chunk_size=200, chunk_overlap=40)
    text = "".join(f"Sentence number {i} with filler words to force a split. " for i in range(40))
    chunks = chunker.chunk_document(text, {"source_id": "a"})

    assert len(chunks) > 1
    assert max(len(c.content) for c in chunks) <= 200


def test_overlap_carries_context_between_chunks() -> None:
    chunker = RecursiveChunker(chunk_size=120, chunk_overlap=30)
    pieces = chunker.split_text("alpha bravo charlie delta echo foxtrot golf hotel " * 8)

    assert len(pieces) > 1
    # Some tail of chunk n must reappear at the head of chunk n+1.
    assert any(pieces[i].split()[0] in pieces[i - 1] for i in range(1, len(pieces)))


def test_text_without_separators_is_hard_split() -> None:
    chunks = RecursiveChunker(chunk_size=50, chunk_overlap=0).split_text("x" * 220)
    assert len(chunks) == 5
    assert all(len(c) <= 50 for c in chunks)


def test_overlap_must_be_smaller_than_chunk_size() -> None:
    with pytest.raises(ValueError):
        RecursiveChunker(chunk_size=100, chunk_overlap=100)


def test_chunk_ids_are_unique_and_stamped_with_count() -> None:
    chunker = RecursiveChunker(chunk_size=100, chunk_overlap=10)
    chunks = chunker.chunk_document(
        "A sentence that is long enough to split into several parts. " * 10,
        {"source": "confluence", "source_id": "ENG-1"},
    )

    assert len({c.chunk_id for c in chunks}) == len(chunks)
    assert all(c.metadata["chunk_count"] == len(chunks) for c in chunks)
    assert all(c.metadata["source"] == "confluence" for c in chunks)


def test_empty_text_produces_no_chunks() -> None:
    assert RecursiveChunker().chunk_document("   \n\n  ", {"source_id": "a"}) == []
