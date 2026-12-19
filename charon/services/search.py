"""Builds the search stack (embeddings → indexer + retriever) from settings."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import Chunk, Source
from charon.integrations.embeddings import EmbeddingProvider, GeminiEmbeddings
from charon.integrations.ratelimit import RequestPacer
from charon.services.indexer import Indexer
from charon.services.retrieval import Retriever
from charon.settings import Settings


@dataclass(frozen=True)
class Search:
    embeddings: EmbeddingProvider
    indexer: Indexer
    retriever: Retriever


def build_search(
    settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    *,
    pacer: RequestPacer | None = None,
) -> Search | None:
    """None when no Gemini key is set: the bot still runs, search features stay off."""
    if settings.gemini_api_key is None:
        return None
    embeddings = GeminiEmbeddings(
        api_key=settings.gemini_api_key.get_secret_value(),
        model=settings.gemini_embedding_model,
        dimensions=settings.embedding_dimensions,
        batch_size=settings.embed_batch_size,
        # One pacer per process: indexing and /ask share the same Gemini quota.
        pacer=pacer or RequestPacer(settings.ai_requests_per_minute),
        max_retries=settings.ai_max_retries,
        timeout_seconds=settings.ai_timeout_seconds,
    )
    return Search(
        embeddings=embeddings,
        indexer=Indexer(sessions, embeddings),
        retriever=Retriever(sessions, embeddings),
    )


async def index_counts(sessions: async_sessionmaker[AsyncSession]) -> tuple[int, int]:
    async with sessions() as session:
        sources = await session.scalar(select(func.count()).select_from(Source))
        chunks = await session.scalar(select(func.count()).select_from(Chunk))
    return int(sources or 0), int(chunks or 0)
