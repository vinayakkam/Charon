"""/optout and /optin. Opting out deletes what was indexed and blocks future intake;
retrieval also filters opted-out authors in SQL, so nothing slips through a race."""

from __future__ import annotations

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import Decision, OptOut, Source


class PrivacyService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions
        self._opted_out: set[str] = set()

    async def load(self) -> None:
        async with self._sessions() as session:
            self._opted_out = set(await session.scalars(select(OptOut.user_id)))

    def is_opted_out(self, user_id: int | str) -> bool:
        """In-memory check for the message hot path; the DB is the source of truth."""
        return str(user_id) in self._opted_out

    async def indexed_count(self, user_id: int | str) -> int:
        async with self._sessions() as session:
            count = await session.scalar(
                select(func.count()).select_from(Source).where(Source.author_id == str(user_id))
            )
        return int(count or 0)

    async def opt_out(self, user_id: int | str) -> int:
        """Record the opt-out and delete everything indexed from this member, in one
        transaction. Returns how many items were removed. Safe to repeat."""
        uid = str(user_id)
        async with self._sessions() as session, session.begin():
            await session.execute(
                insert(OptOut)
                .values(user_id=uid)
                .on_conflict_do_nothing(index_elements=[OptOut.user_id])
            )
            removed = await session.scalars(
                delete(Source).where(Source.author_id == uid).returning(Source.id)
            )
            count = len(list(removed))
            # Their decisions go too (the decision log is part of what was indexed).
            await session.execute(delete(Decision).where(Decision.author_id == uid))
        self._opted_out.add(uid)
        return count

    async def opt_in(self, user_id: int | str) -> bool:
        """True if the member was opted out. Only messages from now on are indexed;
        removed history is not restored."""
        uid = str(user_id)
        async with self._sessions() as session, session.begin():
            deleted = await session.scalar(
                delete(OptOut).where(OptOut.user_id == uid).returning(OptOut.user_id)
            )
        self._opted_out.discard(uid)
        return deleted is not None
