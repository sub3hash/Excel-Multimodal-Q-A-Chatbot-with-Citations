"""Splits long text into overlapping chunks, preferring sentence boundaries."""

from __future__ import annotations

import re


class TextChunker:
    """Character-based chunker with overlap."""

    def __init__(self, chunk_chars: int, overlap: int) -> None:
        """Set chunk size and overlap."""
        if overlap >= chunk_chars:
            raise ValueError("overlap must be smaller than chunk size")
        self._size = chunk_chars
        self._overlap = overlap

    def split(self, text: str) -> list[str]:
        """Return chunks covering the whole text."""
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) <= self._size:
            return [text] if text else []
        chunks, start = [], 0
        while start < len(text):
            end = min(start + self._size, len(text))
            if end < len(text):
                cut = max(text.rfind(". ", start, end), text.rfind("? ", start, end), text.rfind("! ", start, end))
                if cut > start + self._size // 2:
                    end = cut + 1
            chunks.append(text[start:end].strip())
            if end >= len(text):
                break
            start = end - self._overlap
        return chunks
