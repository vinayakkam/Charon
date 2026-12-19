"""Deterministic stand-ins for external services. No network in tests."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence

from charon.integrations.embeddings import DocumentText

_WORD = re.compile(r"[a-z0-9]+")
_STOP = {
    "the",
    "a",
    "an",
    "is",
    "of",
    "to",
    "in",
    "and",
    "or",
    "for",
    "on",
    "how",
    "what",
    "does",
    "do",
    "we",
    "it",
    "be",
    "with",
    "which",
    "who",
    "are",
    "was",
    "title",
    "text",
    "none",
    "task",
    "question",
    "answering",
    "query",
}


class FakeEmbeddings:
    """Hashed bag-of-words vectors: texts sharing words are close. Counts calls."""

    def __init__(self, dimensions: int = 768) -> None:
        self._dimensions = dimensions
        self.documents_embedded = 0
        self.queries_embedded = 0

    @property
    def dimensions(self) -> int:
        return self._dimensions

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * self._dimensions
        for word in _WORD.findall(text.lower()):
            if word in _STOP:
                continue
            stem = word[:6]  # crude stemming: "reminders" ~ "reminder"
            index = int(hashlib.md5(stem.encode()).hexdigest(), 16) % self._dimensions
            vector[index] += 1.0
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        return [v / norm for v in vector]

    async def embed_documents(self, documents: Sequence[DocumentText]) -> list[list[float]]:
        self.documents_embedded += len(documents)
        return [self._vector(f"{d.title or ''} {d.text}") for d in documents]

    async def embed_query(self, question: str) -> list[float]:
        self.queries_embedded += 1
        return self._vector(question)
