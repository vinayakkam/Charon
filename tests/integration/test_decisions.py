"""Decision log against the real database, with a scripted AI and fake embeddings."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Callable
from datetime import date

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import Decision, OptOut, Source
from charon.db.session import check_db, create_engine, create_sessionmaker
from charon.integrations.llm import ChatRequest, ChatResult, ChatUnavailableError, FallbackChat
from charon.services.decisions import Candidate, DecisionService
from charon.services.indexer import Indexer
from charon.services.privacy import PrivacyService
from charon.services.retrieval import Retriever
from charon.settings import DatabaseSettings
from tests.fakes import FakeEmbeddings

pytestmark = pytest.mark.integration
REF = "test-dec:"


class RuleChat:
    """Replies by rule, so tests can see the earlier decisions it was shown."""

    name, model = "gemini", "m"

    def __init__(self, rule: Callable[[str], dict[str, object]] | None, *, down: bool = False):
        self.rule, self.down, self.requests = rule, down, []  # type: ignore[var-annotated]

    @property
    def available(self) -> bool:
        return True

    async def complete(self, request: ChatRequest) -> ChatResult:
        self.requests.append(request.user)
        if self.down or self.rule is None:
            raise ChatUnavailableError("down")
        return ChatResult(json.dumps(self.rule(request.user)), "gemini", "m")


def database_rule(user: str) -> dict[str, object]:
    new = user.split("EARLIER:")[0]
    earlier_ids = [int(i) for i in re.findall(r"- id (\d+)", user)]
    if "lol" in new:
        return {"is_decision": False, "topic": "", "statement": "", "supersedes": []}
    if "Supabase" in new:  # reverses the Neon choice; also tries a made-up id
        return {
            "is_decision": True,
            "topic": "Database",
            "supersedes": [*earlier_ids, 999999],
            "statement": "Use Supabase Postgres for production data.",
        }
    return {"is_decision": True, "topic": "database", "supersedes": [],
            "statement": "Use Neon Postgres for production data."}  # fmt: skip


def candidate(ref: str, text: str, day: date, author: str | None = "t-dec-1") -> Candidate:
    return Candidate(source_kind="discord", source_ref=REF + ref, text=text,
                     url=f"https://discord.com/channels/1/2/{ref}", decided_on=day,
                     author_id=author, author_name="Khushi")  # fmt: skip


@pytest.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(DatabaseSettings().database_url)
    if not (await check_db(engine)).ok:
        await engine.dispose()
        pytest.skip("database not reachable")
    maker = create_sessionmaker(engine)

    async def cleanup() -> None:
        async with maker() as session, session.begin():
            ids = list(await session.scalars(
                select(Decision.id).where(Decision.source_ref.like(REF + "%"))
            ))  # fmt: skip
            await session.execute(
                delete(Source).where(Source.external_id.in_([f"decision:{i}" for i in ids]))
            )
            await session.execute(delete(Decision).where(Decision.id.in_(ids)))
            await session.execute(delete(OptOut).where(OptOut.user_id.like("t-dec-%")))

    await cleanup()
    yield maker
    await cleanup()
    await engine.dispose()


def make(sessions: async_sessionmaker[AsyncSession], chat: RuleChat) -> DecisionService:
    embeddings = FakeEmbeddings()
    return DecisionService(sessions, chat=FallbackChat([chat]),
                           retriever=Retriever(sessions, embeddings),
                           indexer=Indexer(sessions, embeddings))  # fmt: skip


async def test_new_decision_supersedes_earlier_one(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    chat = RuleChat(database_rule)
    service = make(sessions, chat)
    first = await service.ingest(
        candidate("1", "We're going with Neon Postgres for prod data.", date(2026, 11, 2))
    )
    assert first.decision is not None
    assert (first.decision.topic, first.decision.statement) == (
        "database", "Use Neon Postgres for production data.")  # fmt: skip

    second = await service.ingest(
        candidate("2", "Switching the production database to Supabase Postgres.",
                  date(2026, 12, 14))
    )  # fmt: skip
    assert second.decision is not None
    assert second.superseded == [first.decision.id]  # the made-up id was dropped
    assert f"- id {first.decision.id}" in chat.requests[-1]  # it was shown the earlier one

    old = await service.get(first.decision.id)
    assert old is not None and old.superseded_by == second.decision.id

    results = await service.search("database")
    assert [d.id for d in results][:2] == [second.decision.id, first.decision.id]  # newest first


async def test_chatter_is_not_logged(sessions: async_sessionmaker[AsyncSession]) -> None:
    result = await make(sessions, RuleChat(database_rule)).ingest(
        candidate("3", "lol nice one, see you all at the meetup", date(2026, 12, 1))
    )
    assert result.decision is None and result.skipped_reason == "not a decision"


async def test_ai_down_stores_decision_as_written(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    service = make(sessions, RuleChat(None, down=True))
    result = await service.ingest(
        candidate("4", "Great question! We will deploy the website on Vercel.", date(2026, 12, 3))
    )
    assert result.decision is not None
    assert result.decision.topic == ""
    assert result.decision.statement == "We will deploy the website on Vercel."  # still cleaned


async def test_edit_updates_and_delete_removes(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    service = make(sessions, RuleChat(database_rule))
    first = await service.ingest(candidate("5", "Neon for prod.", date(2026, 12, 5)))
    again = await service.ingest(candidate("5", "Neon for prod, decided.", date(2026, 12, 5)))
    assert first.decision is not None and again.decision is not None
    assert first.decision.id == again.decision.id  # same message: updated, not duplicated
    assert await service.remove("discord", REF + "5")
    assert await service.get(first.decision.id) is None
    async with sessions() as session:
        indexed = await session.scalar(
            select(Source.id).where(Source.external_id == f"decision:{first.decision.id}")
        )
    assert indexed is None


async def test_opt_out_removes_decisions(sessions: async_sessionmaker[AsyncSession]) -> None:
    service = make(sessions, RuleChat(database_rule))
    result = await service.ingest(candidate("6", "Neon for prod.", date(2026, 12, 6), "t-dec-9"))
    assert result.decision is not None
    await PrivacyService(sessions).opt_out("t-dec-9")
    assert await service.get(result.decision.id) is None


async def test_since_filter(sessions: async_sessionmaker[AsyncSession]) -> None:
    service = make(sessions, RuleChat(database_rule))
    await service.ingest(candidate("7", "Neon for prod.", date(2026, 10, 1)))
    assert all(d.decided_on >= date(2026, 11, 1)
               for d in await service.search("database", since=date(2026, 11, 1)))  # fmt: skip
