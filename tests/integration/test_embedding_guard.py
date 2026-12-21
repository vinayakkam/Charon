"""The guard that keeps one embedding model per index."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import AppMeta
from charon.db.session import check_db, create_engine, create_sessionmaker
from charon.services import embedding_guard
from charon.settings import DatabaseSettings, Settings

pytestmark = pytest.mark.integration


def settings(**kw: object) -> Settings:
    return Settings(_env_file=None, discord_token="x", discord_guild_id=1, **kw)  # type: ignore[arg-type]


@pytest.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(DatabaseSettings().database_url)
    if not (await check_db(engine)).ok:
        await engine.dispose()
        pytest.skip("database not reachable")
    maker = create_sessionmaker(engine)
    async with maker() as session:
        saved = await session.get(AppMeta, embedding_guard.KEY)
        original = saved.value if saved else None
    yield maker
    async with maker() as session, session.begin():  # put the real value back
        await session.execute(delete(AppMeta).where(AppMeta.key == embedding_guard.KEY))
        if original is not None:
            session.add(AppMeta(key=embedding_guard.KEY, value=original))
    await engine.dispose()


async def test_mismatch_refuses_and_matching_passes(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions() as session, session.begin():
        await session.execute(delete(AppMeta).where(AppMeta.key == embedding_guard.KEY))
        session.add(AppMeta(key=embedding_guard.KEY, value="gemini:gemini-embedding-2:768"))

    assert await embedding_guard.check(sessions, settings()) == "gemini:gemini-embedding-2:768"
    cloudflare = settings(embedding_provider="cloudflare")
    with pytest.raises(embedding_guard.EmbeddingMismatchError, match="switch_embeddings"):
        await embedding_guard.check(sessions, cloudflare)

    async with sessions() as session, session.begin():  # what switch() records
        row = await session.get(AppMeta, embedding_guard.KEY)
        assert row is not None
        row.value = cloudflare.embedding_model_id
    assert await embedding_guard.check(sessions, cloudflare) == (
        "cloudflare:@cf/google/embeddinggemma-2:768"
    )
    async with sessions() as session:
        assert await session.scalar(select(AppMeta.value).where(AppMeta.key == "embedding_model"))
