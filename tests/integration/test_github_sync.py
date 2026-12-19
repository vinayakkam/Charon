"""GitHubSync end to end: fake GitHub → real database, fake embeddings."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import GhCommit, GhIssue, GhRepo, Source
from charon.db.session import check_db, create_engine, create_sessionmaker
from charon.integrations.github import GitHubClient
from charon.services.github_sync import GitHubSync
from charon.services.indexer import Indexer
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
    yield maker
    await cleanup()
    await engine.dispose()


def make_sync(
    sessions: async_sessionmaker[AsyncSession], fake: FakeGitHub, embeddings: FakeEmbeddings
) -> GitHubSync:
    client = GitHubClient("token", transport=fake.transport())
    return GitHubSync(
        client, sessions, Indexer(sessions, embeddings), org=ORG, config=GitHubConfig()
    )


async def count(sessions: async_sessionmaker[AsyncSession], *where: object) -> int:
    async with sessions() as session:
        return int(
            await session.scalar(select(func.count()).select_from(Source).where(*where)) or 0  # type: ignore[arg-type]
        )


async def test_first_sync_fills_facts_and_index(sessions: async_sessionmaker[AsyncSession]) -> None:
    fake, embeddings = FakeGitHub(), FakeEmbeddings()
    report = await make_sync(sessions, fake, embeddings).run(full=False)
    assert report is not None
    assert report.repos_seen == 1  # fork skipped
    assert report.repos_synced == 1
    assert (report.issues, report.pull_requests, report.commits) == (1, 2, 4)
    assert report.failed == []

    async with sessions() as session:
        repo = await session.get(GhRepo, REPO["id"])
        assert repo is not None and repo.languages == {"Python": 1200}
        assert repo.synced_at is not None and repo.files_synced_at is not None
        prs = (
            await session.scalars(
                select(GhIssue).where(GhIssue.is_pr, GhIssue.repo_id == REPO["id"])
            )
        ).all()
        assert {p.number for p in prs} == {2, 3}
        merged = [p for p in prs if p.merged_at]
        assert [p.number for p in merged] == [2]
        bot_pr = next(p for p in prs if p.number == 3)
        assert bot_pr.author_is_bot  # counted as a fact...
        assert (
            await session.scalar(
                select(func.count()).select_from(GhCommit).where(GhCommit.repo_id == REPO["id"])
            )
            == 4
        )

    # ...but not indexed as text
    assert await count(sessions, Source.repo == FULL, Source.kind == "github_pr") == 1
    assert await count(sessions, Source.repo == FULL, Source.kind == "github_issue") == 1
    # only the meaningful human commit
    assert await count(sessions, Source.repo == FULL, Source.kind == "github_commit") == 1
    # readme, doc, config, code; not node_modules or lockfile
    assert await count(sessions, Source.repo == FULL, Source.kind == "github_readme") == 1
    assert await count(sessions, Source.repo == FULL, Source.kind == "github_doc") == 1
    assert await count(sessions, Source.repo == FULL, Source.kind == "github_file") == 2

    async with sessions() as session:
        issue = await session.scalar(select(Source).where(Source.external_id == f"{FULL}#1"))
        assert issue is not None
        assert issue.author_id == "gh:khushi-dn"
        assert issue.url.endswith("/issues/1")


async def test_comments_are_part_of_issue_text(sessions: async_sessionmaker[AsyncSession]) -> None:
    await make_sync(sessions, FakeGitHub(), FakeEmbeddings()).run()
    from charon.db.models import Chunk

    async with sessions() as session:
        text = await session.scalar(
            select(Chunk.text)
            .join(Source, Source.id == Chunk.source_id)
            .where(Source.external_id == f"{FULL}#1")
        )
    assert text is not None and "storing the posted week" in text


async def test_second_sync_is_incremental_and_skips_unchanged_files(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    fake, embeddings = FakeGitHub(), FakeEmbeddings()
    sync = make_sync(sessions, fake, embeddings)
    await sync.run()
    embedded = embeddings.documents_embedded
    raw_calls = sum(n for k, n in fake.requests.items() if k.startswith("raw."))

    await sync.run(full=True)  # full: file tree re-read, but blobs unchanged
    assert embeddings.documents_embedded == embedded
    assert sum(n for k, n in fake.requests.items() if k.startswith("raw.")) == raw_calls

    await sync.run(full=False)
    assert "since" in fake.params[f"/repos/{ORG}/charon/issues"]


async def test_changed_and_deleted_files(sessions: async_sessionmaker[AsyncSession]) -> None:
    fake, embeddings = FakeGitHub(), FakeEmbeddings()
    sync = make_sync(sessions, fake, embeddings)
    await sync.run()

    # docs/setup.md changes (new blob sha); charon/main.py is deleted upstream
    for entry in fake.tree["tree"]:
        if entry["path"] == "docs/setup.md":
            entry["sha"] = "d2"
    fake.tree["tree"] = [e for e in fake.tree["tree"] if e["path"] != "charon/main.py"]
    fake.raw["docs/setup.md"] = "Set DISCORD_TOKEN, GEMINI_API_KEY and GITHUB_TOKEN."

    report = await sync.run(full=True)
    assert report is not None
    assert report.index.updated == 1
    assert report.files_removed == 1
    assert await count(sessions, Source.external_id == f"{FULL}:charon/main.py") == 0


async def test_rate_limit_stops_run_without_moving_cursor(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    fake = FakeGitHub()
    sync = make_sync(sessions, fake, FakeEmbeddings())
    fake.rate_limited = True
    report = await sync.run()
    assert report is not None
    assert report.rate_limited_until is not None
    assert report.repos_synced == 0


async def test_runs_never_overlap(sessions: async_sessionmaker[AsyncSession]) -> None:
    import asyncio

    sync = make_sync(sessions, FakeGitHub(), FakeEmbeddings())
    first, second = await asyncio.gather(sync.run(), sync.run())
    assert (first is None) != (second is None)


async def test_sync_stops_when_embeddings_unavailable(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    from charon.integrations.embeddings import EmbeddingQuotaExhaustedError

    class QuotaGone(FakeEmbeddings):
        async def embed_documents(self, documents):  # type: ignore[no-untyped-def]
            from datetime import UTC, datetime

            raise EmbeddingQuotaExhaustedError(datetime(2026, 12, 20, 8, 5, tzinfo=UTC))

    fake = FakeGitHub()
    report = await make_sync(sessions, fake, QuotaGone()).run()
    assert report is not None
    assert report.repos_synced == 0
    assert report.embeddings_unavailable is not None
    assert report.failed == []  # stopped cleanly, not "failed" per repo
    async with sessions() as session:
        repo = await session.get(GhRepo, REPO["id"])
    assert repo is None or repo.synced_at is None  # cursor not moved
