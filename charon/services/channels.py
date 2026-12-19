"""The channel allowlist: which channels Charon reads, and how far it has read."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import IndexedChannel, Source


@dataclass(frozen=True)
class ChannelInfo:
    channel_id: int
    name: str
    cursor_message_id: int | None
    backfill_done: bool
    indexed_messages: int


class ChannelStore:
    """DB-backed allowlist with an in-memory copy of the ids, so the hot path
    (every Discord message) never queries the database to ask "is this indexed?"."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions
        self._ids: set[int] = set()

    async def load(self) -> set[int]:
        async with self._sessions() as session:
            self._ids = set(await session.scalars(select(IndexedChannel.channel_id)))
        return set(self._ids)

    def is_indexed(self, channel_id: int) -> bool:
        return channel_id in self._ids

    @property
    def ids(self) -> frozenset[int]:
        return frozenset(self._ids)

    async def add(self, *, channel_id: int, guild_id: int, name: str, added_by: int | None) -> bool:
        """True if newly added, False if it was already on the list (name refreshed)."""
        async with self._sessions() as session, session.begin():
            statement = insert(IndexedChannel).values(
                channel_id=channel_id, guild_id=guild_id, name=name, added_by=added_by
            )
            inserted = await session.scalar(
                statement.on_conflict_do_update(
                    index_elements=[IndexedChannel.channel_id],
                    set_={"name": name},
                    # added_at == now() only for a row inserted by this transaction;
                    # an existing row keeps its older added_at.
                ).returning(IndexedChannel.added_at == func.now())
            )
        self._ids.add(channel_id)
        return bool(inserted)

    async def remove(self, channel_id: int) -> int:
        """Stop reading a channel and delete what was indexed from it. Returns messages removed."""
        async with self._sessions() as session, session.begin():
            await session.execute(
                delete(IndexedChannel).where(IndexedChannel.channel_id == channel_id)
            )
            removed = await session.scalars(
                delete(Source)
                .where(Source.kind == "discord_message", Source.channel_id == channel_id)
                .returning(Source.id)
            )
            count = len(list(removed))
        self._ids.discard(channel_id)
        return count

    async def advance_cursor(self, channel_id: int, message_id: int) -> None:
        """Move the cursor forward only (live and backfill can finish out of order)."""
        async with self._sessions() as session, session.begin():
            await session.execute(
                update(IndexedChannel)
                .where(
                    IndexedChannel.channel_id == channel_id,
                    (IndexedChannel.cursor_message_id.is_(None))
                    | (IndexedChannel.cursor_message_id < message_id),
                )
                .values(cursor_message_id=message_id)
            )

    async def mark_backfill_done(self, channel_id: int) -> None:
        async with self._sessions() as session, session.begin():
            await session.execute(
                update(IndexedChannel)
                .where(IndexedChannel.channel_id == channel_id)
                .values(backfill_done=True)
            )

    async def get(self, channel_id: int) -> IndexedChannel | None:
        async with self._sessions() as session:
            return await session.get(IndexedChannel, channel_id)

    async def list(self) -> list[ChannelInfo]:
        counts = (
            select(Source.channel_id, func.count().label("n"))
            .where(Source.kind == "discord_message")
            .group_by(Source.channel_id)
            .subquery()
        )
        async with self._sessions() as session:
            rows = await session.execute(
                select(IndexedChannel, func.coalesce(counts.c.n, 0))
                .outerjoin(counts, counts.c.channel_id == IndexedChannel.channel_id)
                .order_by(IndexedChannel.name)
            )
            return [
                ChannelInfo(
                    channel_id=channel.channel_id,
                    name=channel.name,
                    cursor_message_id=channel.cursor_message_id,
                    backfill_done=channel.backfill_done,
                    indexed_messages=int(count),
                )
                for channel, count in rows
            ]
