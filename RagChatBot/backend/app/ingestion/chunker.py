"""Recursive character chunker.

Splits on the largest natural boundary that fits — paragraphs, then lines, then
sentences, then words — so a chunk rarely cuts mid-sentence. Overlap carries a
tail of the previous chunk forward, which keeps an answer that straddles a
boundary retrievable from either side.
"""

import hashlib
import re
from dataclasses import dataclass, field

SEPARATORS = ["\n\n", "\n", ". ", " "]


@dataclass
class Chunk:
    chunk_id: str
    content: str
    metadata: dict = field(default_factory=dict)


class RecursiveChunker:
    def __init__(self, chunk_size: int = 512, chunk_overlap: int = 50):
        if chunk_overlap >= chunk_size:
            raise ValueError("chunk_overlap must be smaller than chunk_size")
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    def split_text(self, text: str) -> list[str]:
        """Split into chunks of at most chunk_size characters, overlap included."""
        text = re.sub(r"[ \t]+", " ", text).strip()
        if not text:
            return []
        if len(text) <= self.chunk_size:
            return [text]

        pieces = self._split_recursive(text, 0)

        # Pack into a budget that leaves room for the overlap prefix added below,
        # so no finished chunk can exceed chunk_size.
        budget = self.chunk_size - self.chunk_overlap
        packed: list[str] = []
        current = ""
        for piece in pieces:
            candidate = piece if not current else f"{current} {piece}"
            if len(candidate) <= budget or not current:
                current = candidate
            else:
                packed.append(current)
                current = piece
        if current:
            packed.append(current)

        if self.chunk_overlap <= 0 or len(packed) < 2:
            return packed

        with_overlap = [packed[0]]
        for i in range(1, len(packed)):
            # Take the tail at a word boundary so the overlap reads as text.
            tail = packed[i - 1][-self.chunk_overlap :]
            if " " in tail:
                tail = tail[tail.index(" ") + 1 :]
            with_overlap.append(f"{tail} {packed[i]}".strip()[: self.chunk_size])
        return with_overlap

    def _split_recursive(self, text: str, depth: int) -> list[str]:
        if len(text) <= self.chunk_size:
            return [text]
        if depth >= len(SEPARATORS):
            return [text[i : i + self.chunk_size] for i in range(0, len(text), self.chunk_size)]

        separator = SEPARATORS[depth]
        parts = text.split(separator)
        # Re-attach the delimiter so sentence punctuation is not lost.
        keep = separator.strip()
        parts = [
            (p + keep if keep and i < len(parts) - 1 else p).strip()
            for i, p in enumerate(parts)
        ]
        parts = [p for p in parts if p]
        if len(parts) <= 1:
            return self._split_recursive(text, depth + 1)

        out: list[str] = []
        for part in parts:
            if len(part) > self.chunk_size:
                out.extend(self._split_recursive(part, depth + 1))
            else:
                out.append(part)
        return out

    def chunk_document(self, text: str, metadata: dict) -> list[Chunk]:
        """Chunk one source document, stamping shared metadata onto each chunk."""
        source = metadata.get("source", "document")
        source_id = metadata.get("source_id", "unknown")

        chunks = []
        for index, content in enumerate(self.split_text(text)):
            # Content-addressed so re-ingesting unchanged text upserts in place
            # rather than creating a duplicate chunk.
            digest = hashlib.sha1(f"{source}:{source_id}:{index}".encode()).hexdigest()[:16]
            chunks.append(
                Chunk(
                    chunk_id=f"{source}-{source_id}-{index}-{digest}",
                    content=content,
                    metadata={**metadata, "chunk_index": index, "chunk_count": 0},
                )
            )

        for chunk in chunks:
            chunk.metadata["chunk_count"] = len(chunks)
        return chunks
