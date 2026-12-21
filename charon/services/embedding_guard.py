"""Never mix vectors from two embedding models in one index.

The model that built the index is recorded in `app_meta`. If settings name a different
model, Charon refuses to start until `scripts.switch_embeddings` has cleared the index
and queued a full re-index, because search across mixed vectors silently returns junk.
"""

from __future__ import annotations

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import AppMeta, Chunk, GhRepo, IndexedChannel, Source
from charon.settings import Settings

KEY = "embedding_model"
LEGACY_GEMINI = "gemini:gemini-embedding-2:768"  # what built indexes before this was recorded


class EmbeddingMismatchError(RuntimeError):
    pass


async def _get(session: AsyncSession) -> str | None:
    row = await session.get(AppMeta, KEY)
    return row.value if row else None


async def _set(session: AsyncSession, value: str) -> None:
    statement = insert(AppMeta).values(key=KEY, value=value)
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[AppMeta.key], set_={"value": value, "updated_at": func.now()}
        )
    )


async def check(sessions: async_sessionmaker[AsyncSession], settings: Settings) -> str:
    """Record the model on first use; raise if the index was built with another one."""
    wanted = settings.embedding_model_id
    async with sessions() as session, session.begin():
        recorded = await _get(session)
        if recorded is None:
            has_vectors = (await session.scalar(select(func.count()).select_from(Chunk))) or 0
            recorded = LEGACY_GEMINI if has_vectors else wanted
            await _set(session, recorded)
    if recorded != wanted:
        raise EmbeddingMismatchError(
            f"The search index was built with {recorded}, but settings ask for {wanted}. "
            "Run `uv run python -m scripts.switch_embeddings --yes` to re-index with the new "
            "model, or change the settings back."
        )
    return recorded


async def switch(sessions: async_sessionmaker[AsyncSession], settings: Settings) -> dict[str, int]:
    """Clear the search index and rewind sync cursors so everything is re-embedded.

    Only derived data is removed: meetings, action items, decisions, GitHub facts and
    channel settings stay. GitHub, channels, decisions and meeting transcripts are
    re-indexed automatically after the next start.
    """
    async with sessions() as session, session.begin():
        chunks = (await session.scalar(select(func.count()).select_from(Chunk))) or 0
        sources = len(list(await session.scalars(delete(Source).returning(Source.id))))
        repos = len(
            list(
                await session.scalars(
                    update(GhRepo).values(synced_at=None, files_synced_at=None).returning(GhRepo.id)
                )
            )
        )
        channels = len(
            list(
                await session.scalars(
                    update(IndexedChannel)
                    .values(cursor_message_id=None, backfill_done=False)
                    .returning(IndexedChannel.channel_id)
                )
            )
        )
        await _set(session, settings.embedding_model_id)
    return {"sources": sources, "chunks": chunks, "repos": repos, "channels": channels}
