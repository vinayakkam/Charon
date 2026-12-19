"""Read side of search: hybrid vector + full-text retrieval, merged with RRF.

Lessons applied (PLAN.md §9):
- Filters and the opt-out check are part of the SQL of both searches, with pgvector's
  iterative HNSW scan on, so a filtered search keeps scanning until it has enough
  rows instead of returning an empty slice of an unfiltered result.
- Full-text terms are OR-ed. `plainto_tsquery`/default websearch AND every word,
  which makes almost any real question match nothing.
- Identical text from different sources (copied files) is kept once.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, and_, desc, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import Chunk, OptOut, Source
from charon.integrations.embeddings import EmbeddingError, EmbeddingProvider

RRF_K = 60
_TERM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.#+-]*")
_OPERATOR_WORDS = {"or", "and", "not"}
MAX_TERMS = 32


@dataclass(frozen=True)
class SearchFilters:
    kinds: Sequence[str] = ()
    repo: str | None = None
    channel_ids: Sequence[int] = ()
    since: datetime | None = None
    until: datetime | None = None


@dataclass(frozen=True)
class SearchHit:
    chunk_id: int
    source_id: int
    text: str
    kind: str
    url: str
    title: str | None
    repo: str | None
    channel_id: int | None
    author_name: str | None
    created_at: datetime | None
    score: float
    similarity: float | None  # cosine similarity, None if found by full-text only
    matched_by: frozenset[str] = field(default_factory=frozenset)


def fts_query_text(question: str) -> str:
    """Turn a question into an OR query for websearch_to_tsquery.

    Leading '-' would mean NOT and quotes would mean a phrase, so both are stripped;
    Postgres drops stopwords itself.
    """
    terms: list[str] = []
    for raw in _TERM.findall(question):
        term = raw.lstrip("-").rstrip(".").lower()  # keep "c++", drop NOT-prefix
        if len(term) < 2 or term in _OPERATOR_WORDS or term in terms:
            continue
        terms.append(term)
    return " or ".join(terms[:MAX_TERMS])


def rrf_merge(*rankings: Sequence[int], k: int = RRF_K) -> list[tuple[int, float]]:
    """Reciprocal rank fusion: score = Σ 1/(k + rank). Ties keep first-seen order."""
    scores: dict[int, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda pair: pair[1], reverse=True)


def _filter_clause(filters: SearchFilters) -> ColumnElement[bool]:
    clauses: list[ColumnElement[bool]] = [
        or_(Chunk.author_id.is_(None), Chunk.author_id.not_in(select(OptOut.user_id)))
    ]
    if filters.kinds:
        clauses.append(Chunk.kind.in_(list(filters.kinds)))
    if filters.repo:
        clauses.append(func.lower(Chunk.repo) == filters.repo.lower())
    if filters.channel_ids:
        clauses.append(Chunk.channel_id.in_(list(filters.channel_ids)))
    if filters.since:
        clauses.append(Chunk.created_at >= filters.since)
    if filters.until:
        clauses.append(Chunk.created_at < filters.until)
    return and_(*clauses)


class Retriever:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        embeddings: EmbeddingProvider,
        *,
        candidates: int = 30,
        ef_search: int = 100,
    ) -> None:
        self._sessions = sessions
        self._embeddings = embeddings
        self._candidates = candidates
        self._ef_search = ef_search

    async def search(
        self, question: str, filters: SearchFilters = SearchFilters(), *, limit: int = 8
    ) -> list[SearchHit]:
        """Hybrid search. If embeddings are unavailable (quota, outage) it degrades to
        full-text only; those hits have `similarity=None`."""
        try:
            query_vector: list[float] | None = await self._embeddings.embed_query(question)
        except EmbeddingError:
            query_vector = None
        where = _filter_clause(filters)

        async with self._sessions() as session, session.begin():
            await session.execute(text(f"SET LOCAL hnsw.ef_search = {int(self._ef_search)}"))
            await session.execute(text("SET LOCAL hnsw.iterative_scan = 'relaxed_order'"))

            vector_rows: list[Any] = []
            if query_vector is not None:
                distance = Chunk.embedding.cosine_distance(query_vector).label("distance")
                vector_rows = list(
                    (
                        await session.execute(
                            select(Chunk.id, distance)
                            .where(where)
                            .order_by(distance)
                            .limit(self._candidates)
                        )
                    ).all()
                )
            # relaxed_order can return near-sorted rows; restore exact order.
            vector_rows = sorted(vector_rows, key=lambda row: row.distance)
            similarity = {row.id: 1.0 - float(row.distance) for row in vector_rows}

            text_ids: list[int] = []
            or_query = fts_query_text(question)
            if or_query:
                tsquery = func.websearch_to_tsquery("english", or_query)
                rank = func.ts_rank_cd(Chunk.tsv, tsquery).label("rank")
                text_rows = await session.execute(
                    select(Chunk.id, rank)
                    .where(where, Chunk.tsv.op("@@")(tsquery))
                    .order_by(desc(rank))
                    .limit(self._candidates)
                )
                text_ids = [row.id for row in text_rows]

            vector_ids = [row.id for row in vector_rows]
            merged = rrf_merge(vector_ids, text_ids)
            if not merged:
                return []

            # Fetch a few extra so duplicates can be dropped without coming up short.
            wanted = [chunk_id for chunk_id, _ in merged[: limit * 2]]
            detail_rows = await session.execute(
                select(Chunk, Source)
                .join(Source, Source.id == Chunk.source_id)
                .where(Chunk.id.in_(wanted))
            )
            details = {chunk.id: (chunk, source) for chunk, source in detail_rows}

        vector_set, text_set = set(vector_ids), set(text_ids)
        hits: list[SearchHit] = []
        seen_text: set[str] = set()
        for chunk_id, score in merged:
            if chunk_id not in details:
                continue
            chunk, source = details[chunk_id]
            fingerprint = hashlib.sha256(" ".join(chunk.text.split()).encode()).hexdigest()
            if fingerprint in seen_text:
                continue
            seen_text.add(fingerprint)
            hits.append(
                SearchHit(
                    chunk_id=chunk.id,
                    source_id=source.id,
                    text=chunk.text,
                    kind=chunk.kind,
                    url=source.url,
                    title=source.title,
                    repo=source.repo,
                    channel_id=source.channel_id,
                    author_name=source.author_name,
                    created_at=source.created_at,
                    score=score,
                    similarity=similarity.get(chunk_id),
                    matched_by=frozenset(
                        name
                        for name, ids in (("vector", vector_set), ("text", text_set))
                        if chunk_id in ids
                    ),
                )
            )
            if len(hits) >= limit:
                break
        return hits

    async def get_sources(self, external_ids: Sequence[str]) -> list[SearchHit]:
        """Exact lookups (e.g. "PR #12 in gitpilot"): the named source's first chunks
        as evidence, ranked above anything search finds. Opt-outs still apply."""
        if not external_ids:
            return []
        async with self._sessions() as session:
            rows = await session.execute(
                select(Chunk, Source)
                .join(Source, Source.id == Chunk.source_id)
                .where(
                    Source.external_id.in_(list(external_ids)),
                    Chunk.ordinal < 3,
                    _filter_clause(SearchFilters()),
                )
                .order_by(Source.id, Chunk.ordinal)
            )
            grouped: dict[int, tuple[Source, list[Chunk]]] = {}
            for chunk, source in rows:
                grouped.setdefault(source.id, (source, []))[1].append(chunk)
        return [
            SearchHit(
                chunk_id=chunks[0].id,
                source_id=source.id,
                text="\n\n".join(c.text for c in chunks),
                kind=source.kind,
                url=source.url,
                title=source.title,
                repo=source.repo,
                channel_id=source.channel_id,
                author_name=source.author_name,
                created_at=source.created_at,
                score=1.0,
                similarity=1.0,
                matched_by=frozenset({"exact"}),
            )
            for source, chunks in grouped.values()
        ]
