"""Indexer + retriever against the real database, with deterministic fake embeddings.

Needs: docker compose up -d db && uv run alembic upgrade head
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import OptOut, Source
from charon.db.session import check_db, create_engine, create_sessionmaker
from charon.services.indexer import Indexer, SourceDocument
from charon.services.retrieval import Retriever, SearchFilters
from charon.settings import DatabaseSettings
from tests.fakes import FakeEmbeddings

pytestmark = pytest.mark.integration
PREFIX = "test:"


def doc(slug: str, text: str, **kw: object) -> SourceDocument:
    values: dict[str, object] = {
        "kind": "smoke",
        "external_id": PREFIX + slug,
        "url": f"https://example.test/{slug}",
        "text": text,
    }
    values.update(kw)
    return SourceDocument(**values)  # type: ignore[arg-type]


CORPUS = [
    doc(
        "reminders",
        "Meeting reminders are stored in the jobs table and sent one hour "
        "before the meeting starts.",
        title="Reminder design",
        repo="Ajiet-DevNation/charon",
    ),
    doc(
        "digest",
        "The weekly digest posts every Monday at 10:00 IST in the output channel.",
        title="Digest schedule",
        repo="Ajiet-DevNation/charon",
    ),
    doc(
        "database",
        "We chose Neon Postgres with pgvector for search storage.",
        title="Database decision",
        repo="Ajiet-DevNation/charon",
    ),
    doc(
        "orbit-ui",
        "The dn-orbit website landing page uses a WebGL orbit animation.",
        title="Orbit UI",
        repo="Ajiet-DevNation/dn-orbit",
    ),
    doc(
        "orbit-deploy",
        "dn-orbit deploys to Vercel from the main branch.",
        title="Orbit deploy",
        repo="Ajiet-DevNation/dn-orbit",
    ),
    doc(
        "message",
        "Can someone review the webhook PR before Friday?",
        author_id="u-1",
        author_name="Likhith",
        channel_id=111,
        strategy="message",
        created_at=datetime(2026, 12, 10, tzinfo=UTC),
    ),
]


@pytest.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(DatabaseSettings().database_url)
    if not (await check_db(engine)).ok:
        await engine.dispose()
        pytest.skip("database not reachable")
    maker = create_sessionmaker(engine)

    async def cleanup() -> None:
        async with maker() as session, session.begin():
            await session.execute(delete(Source).where(Source.external_id.like(PREFIX + "%")))
            await session.execute(delete(OptOut).where(OptOut.user_id.like("u-%")))

    await cleanup()
    yield maker
    await cleanup()
    await engine.dispose()


async def test_index_then_find(sessions: async_sessionmaker[AsyncSession]) -> None:
    embeddings = FakeEmbeddings()
    result = await Indexer(sessions, embeddings).index(CORPUS)
    assert result.added == len(CORPUS)
    assert result.chunks_written == len(CORPUS)

    hits = await Retriever(sessions, embeddings).search(
        "When are meeting reminders sent?", SearchFilters(kinds=["smoke"]), limit=3
    )
    assert hits[0].url == "https://example.test/reminders"
    assert hits[0].matched_by == {"vector", "text"}
    assert hits[0].similarity is not None and hits[0].similarity > 0


async def test_unchanged_content_is_not_re_embedded(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    embeddings = FakeEmbeddings()
    indexer = Indexer(sessions, embeddings)
    await indexer.index(CORPUS)
    first = embeddings.documents_embedded

    again = await indexer.index(CORPUS)
    assert again.unchanged == len(CORPUS)
    assert embeddings.documents_embedded == first

    edited = [doc("digest", "The weekly digest now posts on Tuesday.", title="Digest schedule")]
    changed = await indexer.index(edited)
    assert changed.updated == 1
    assert embeddings.documents_embedded == first + 1


async def test_repo_filter_does_not_starve(sessions: async_sessionmaker[AsyncSession]) -> None:
    """A scoped query must return scoped results even when other repos match better."""
    embeddings = FakeEmbeddings()
    await Indexer(sessions, embeddings).index(CORPUS)
    hits = await Retriever(sessions, embeddings).search(
        "meeting reminders jobs table",  # matches a charon doc best
        SearchFilters(kinds=["smoke"], repo="ajiet-devnation/dn-orbit"),
        limit=5,
    )
    assert hits, "filtered search returned nothing"
    assert {h.repo for h in hits} == {"Ajiet-DevNation/dn-orbit"}


async def test_opted_out_author_is_never_returned(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    embeddings = FakeEmbeddings()
    await Indexer(sessions, embeddings).index(CORPUS)
    async with sessions() as session, session.begin():
        await session.execute(insert(OptOut).values(user_id="u-1"))

    hits = await Retriever(sessions, embeddings).search(
        "review the webhook PR before Friday", SearchFilters(kinds=["smoke"]), limit=10
    )
    assert all(h.url != "https://example.test/message" for h in hits)

    # ...and not re-indexed while opted out
    result = await Indexer(sessions, embeddings).index(
        [doc("message-2", "Another message", author_id="u-1", strategy="message")]
    )
    assert result.skipped_optout == 1


async def test_purge_author(sessions: async_sessionmaker[AsyncSession]) -> None:
    embeddings = FakeEmbeddings()
    indexer = Indexer(sessions, embeddings)
    await indexer.index(CORPUS)
    assert await indexer.purge_author("u-1") == 1
    hits = await Retriever(sessions, embeddings).search(
        "webhook PR review", SearchFilters(kinds=["smoke"]), limit=10
    )
    assert all(h.url != "https://example.test/message" for h in hits)


async def test_duplicate_text_returned_once(sessions: async_sessionmaker[AsyncSession]) -> None:
    embeddings = FakeEmbeddings()
    copy_text = "Shared lint config: ruff with line length 100."
    await Indexer(sessions, embeddings).index(
        [doc("copy-a", copy_text, repo="r/a"), doc("copy-b", copy_text, repo="r/b")]
    )
    hits = await Retriever(sessions, embeddings).search(
        "ruff line length", SearchFilters(kinds=["smoke"]), limit=5
    )
    assert sum(1 for h in hits if h.text == copy_text) == 1


async def test_date_and_channel_filters(sessions: async_sessionmaker[AsyncSession]) -> None:
    embeddings = FakeEmbeddings()
    await Indexer(sessions, embeddings).index(CORPUS)
    retriever = Retriever(sessions, embeddings)

    in_window = await retriever.search(
        "webhook PR",
        SearchFilters(kinds=["smoke"], channel_ids=[111], since=datetime(2026, 12, 1, tzinfo=UTC)),
    )
    assert [h.url for h in in_window] == ["https://example.test/message"]

    too_late = await retriever.search(
        "webhook PR",
        SearchFilters(kinds=["smoke"], channel_ids=[111], since=datetime(2026, 12, 15, tzinfo=UTC)),
    )
    assert too_late == []


async def test_delete_source(sessions: async_sessionmaker[AsyncSession]) -> None:
    embeddings = FakeEmbeddings()
    indexer = Indexer(sessions, embeddings)
    await indexer.index(CORPUS)
    assert await indexer.delete("smoke", PREFIX + "digest")
    assert not await indexer.delete("smoke", PREFIX + "digest")
