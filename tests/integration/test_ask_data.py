"""FactsService and Retriever extras against the real database."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import GhRepo, Source
from charon.db.session import check_db, create_engine, create_sessionmaker
from charon.integrations.embeddings import EmbeddingQuotaExhaustedError
from charon.integrations.github import GitHubClient
from charon.services.facts import FactsService, Intent, NeedsRepo
from charon.services.github_sync import GitHubSync
from charon.services.indexer import Indexer
from charon.services.retrieval import Retriever, SearchFilters
from charon.settings import DatabaseSettings, GitHubConfig
from tests.fake_github import ORG, REPO, FakeGitHub
from tests.fakes import FakeEmbeddings

pytestmark = pytest.mark.integration
FULL = REPO["full_name"]


@pytest.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(DatabaseSettings().database_url)
    if not (await check_db(engine)).ok:
        await engine.dispose()
        pytest.skip("database not reachable")
    maker = create_sessionmaker(engine)

    async def cleanup() -> None:
        async with maker() as session, session.begin():
            await session.execute(delete(Source).where(Source.repo.like(f"{ORG}/%")))
            await session.execute(delete(GhRepo).where(GhRepo.full_name.like(f"{ORG}/%")))

    await cleanup()
    client = GitHubClient("t", transport=FakeGitHub().transport())
    await GitHubSync(
        client, maker, Indexer(maker, FakeEmbeddings()), org=ORG, config=GitHubConfig()
    ).run()
    yield maker
    await cleanup()
    await engine.dispose()


async def repo(sessions: async_sessionmaker[AsyncSession]) -> GhRepo:
    async with sessions() as session:
        row = await session.get(GhRepo, REPO["id"])
    assert row is not None
    return row


async def test_resolve_repo_from_option_or_question(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    facts = FactsService(sessions)
    assert (await facts.resolve_repo("anything", "charon")) is not None
    found = await facts.resolve_repo("how many PRs does Charon have?", None)
    # Matched by name, case-insensitively. (A real "Charon" repo may also exist in the
    # database alongside this fixture; either is a correct match for the name.)
    assert found is not None and found.name.lower() == "charon"
    assert await facts.resolve_repo("how many PRs does charonx have?", None) is None


async def test_counts_exclude_bots(sessions: async_sessionmaker[AsyncSession]) -> None:
    facts = FactsService(sessions)
    r = await repo(sessions)
    prs = await facts.answer(Intent("count", "pr"), r)
    assert not isinstance(prs, NeedsRepo)
    assert prs.summary == "1 pull request in charon."  # dependabot PR not counted
    merged = await facts.answer(Intent("count", "pr", "merged"), r)
    assert not isinstance(merged, NeedsRepo) and merged.summary.startswith("1 merged")


async def test_list_latest_languages_contributors(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    facts = FactsService(sessions)
    r = await repo(sessions)
    issues = await facts.answer(Intent("list", "issue", "closed"), r)
    assert not isinstance(issues, NeedsRepo)
    assert [line.text for line in issues.lines] == ["#1 Digest posts twice"]

    latest = await facts.answer(Intent("latest_pr"), r)
    assert not isinstance(latest, NeedsRepo)
    assert latest.lines[0].text.startswith("#2 Add hybrid retrieval")

    languages = await facts.answer(Intent("languages"), r)
    assert not isinstance(languages, NeedsRepo)
    assert languages.lines[0].text == "Python · 100%"

    people = await facts.answer(Intent("contributors"), r)
    assert not isinstance(people, NeedsRepo)
    assert people.lines[0].text.startswith("Khushi-DN")


async def test_repo_specific_question_without_repo(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    assert isinstance(await FactsService(sessions).answer(Intent("languages"), None), NeedsRepo)


async def test_exact_source_lookup(sessions: async_sessionmaker[AsyncSession]) -> None:
    retriever = Retriever(sessions, FakeEmbeddings())
    [pr] = await retriever.get_sources([f"{FULL}#2"])
    assert pr.url.endswith("/pull/2")
    assert pr.matched_by == {"exact"}
    assert await retriever.get_sources([f"{FULL}#404"]) == []


async def test_keyword_only_when_embeddings_paused(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    class Paused(FakeEmbeddings):
        async def embed_query(self, question: str) -> list[float]:
            raise EmbeddingQuotaExhaustedError(datetime(2026, 12, 20, tzinfo=UTC))

    hits = await Retriever(sessions, Paused()).search(
        "hybrid retrieval RRF", SearchFilters(repo=FULL), limit=3
    )
    assert hits, "keyword search should still find the PR"
    assert all(h.similarity is None for h in hits)
    assert any("pull/2" in h.url for h in hits)
