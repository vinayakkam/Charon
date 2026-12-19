"""ChannelStore and PrivacyService against the real database."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import IndexedChannel, OptOut, Source
from charon.db.session import check_db, create_engine, create_sessionmaker
from charon.services.channels import ChannelStore
from charon.services.indexer import Indexer, SourceDocument
from charon.services.privacy import PrivacyService
from charon.settings import DatabaseSettings
from tests.fakes import FakeEmbeddings

pytestmark = pytest.mark.integration
CHANNEL = 9_000_000_001
OTHER = 9_000_000_002
GUILD = 9_000_000_000


def message(mid: int, author: str, channel: int = CHANNEL) -> SourceDocument:
    return SourceDocument(
        kind="discord_message",
        external_id=f"test:{mid}",
        url=f"https://discord.test/{mid}",
        text=f"Message number {mid} about the release plan.",
        author_id=author,
        channel_id=channel,
        strategy="message",
    )


@pytest.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(DatabaseSettings().database_url)
    if not (await check_db(engine)).ok:
        await engine.dispose()
        pytest.skip("database not reachable")
    maker = create_sessionmaker(engine)

    async def cleanup() -> None:
        async with maker() as session, session.begin():
            await session.execute(delete(Source).where(Source.external_id.like("test:%")))
            await session.execute(delete(IndexedChannel).where(IndexedChannel.guild_id == GUILD))
            await session.execute(delete(OptOut).where(OptOut.user_id.like("t-%")))

    await cleanup()
    yield maker
    await cleanup()
    await engine.dispose()


async def test_add_list_remove_channel(sessions: async_sessionmaker[AsyncSession]) -> None:
    store = ChannelStore(sessions)
    assert await store.add(channel_id=CHANNEL, guild_id=GUILD, name="release", added_by=1)
    assert not await store.add(channel_id=CHANNEL, guild_id=GUILD, name="release-2", added_by=1)
    assert store.is_indexed(CHANNEL)

    await Indexer(sessions, FakeEmbeddings()).index(
        [message(1, "t-a"), message(2, "t-b"), message(3, "t-a", channel=OTHER)]
    )
    [info] = [c for c in await store.list() if c.channel_id == CHANNEL]
    assert info.name == "release-2"
    assert info.indexed_messages == 2
    assert not info.backfill_done

    assert await store.remove(CHANNEL) == 2
    assert not store.is_indexed(CHANNEL)
    async with sessions() as session:
        left = await session.scalars(
            select(Source.external_id).where(Source.external_id.like("test:%"))
        )
        assert list(left) == ["test:3"]  # other channel untouched


async def test_cursor_only_moves_forward(sessions: async_sessionmaker[AsyncSession]) -> None:
    store = ChannelStore(sessions)
    await store.add(channel_id=CHANNEL, guild_id=GUILD, name="release", added_by=None)
    await store.advance_cursor(CHANNEL, 500)
    await store.advance_cursor(CHANNEL, 300)  # late backfill batch must not rewind
    row = await store.get(CHANNEL)
    assert row is not None and row.cursor_message_id == 500
    await store.mark_backfill_done(CHANNEL)
    row = await store.get(CHANNEL)
    assert row is not None and row.backfill_done


async def test_load_restores_allowlist(sessions: async_sessionmaker[AsyncSession]) -> None:
    await ChannelStore(sessions).add(channel_id=CHANNEL, guild_id=GUILD, name="r", added_by=None)
    fresh = ChannelStore(sessions)
    assert not fresh.is_indexed(CHANNEL)
    await fresh.load()
    assert fresh.is_indexed(CHANNEL)


async def test_opt_out_purges_and_blocks(sessions: async_sessionmaker[AsyncSession]) -> None:
    embeddings = FakeEmbeddings()
    indexer = Indexer(sessions, embeddings)
    await indexer.index([message(1, "t-a"), message(2, "t-a"), message(3, "t-b")])

    privacy = PrivacyService(sessions)
    assert await privacy.indexed_count("t-a") == 2
    assert await privacy.opt_out("t-a") == 2
    assert privacy.is_opted_out("t-a")
    assert await privacy.indexed_count("t-a") == 0
    assert await privacy.indexed_count("t-b") == 1
    assert await privacy.opt_out("t-a") == 0  # repeat is harmless

    blocked = await indexer.index([message(4, "t-a")])
    assert blocked.skipped_optout == 1

    reloaded = PrivacyService(sessions)
    await reloaded.load()
    assert reloaded.is_opted_out("t-a")


async def test_opt_in(sessions: async_sessionmaker[AsyncSession]) -> None:
    privacy = PrivacyService(sessions)
    assert not await privacy.opt_in("t-c")
    await privacy.opt_out("t-c")
    assert await privacy.opt_in("t-c")
    assert not privacy.is_opted_out("t-c")
    result = await Indexer(sessions, FakeEmbeddings()).index([message(5, "t-c")])
    assert result.added == 1
