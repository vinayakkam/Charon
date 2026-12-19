"""DigestService against the real database, seeded through the fake GitHub sync."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import DigestPost, GhRepo, Source
from charon.db.session import check_db, create_engine, create_sessionmaker
from charon.integrations.github import GitHubClient
from charon.services.digest import DigestService
from charon.services.github_sync import GitHubSync
from charon.services.indexer import Indexer
from charon.settings import DatabaseSettings, GitHubConfig
from tests.fake_github import ORG, FakeGitHub
from tests.fakes import FakeEmbeddings

pytestmark = pytest.mark.integration
IST = ZoneInfo("Asia/Kolkata")
TEST_WEEK = date(1999, 1, 4)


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
            await session.execute(delete(DigestPost).where(DigestPost.week_start == TEST_WEEK))

    await cleanup()
    client = GitHubClient("t", transport=FakeGitHub().transport())
    await GitHubSync(client, maker, Indexer(maker, FakeEmbeddings()), org=ORG,
                     config=GitHubConfig()).run()  # fmt: skip
    yield maker
    await cleanup()
    await engine.dispose()


async def test_digest_lists_window_activity(sessions: async_sessionmaker[AsyncSession]) -> None:
    service = DigestService(sessions, chat=None, tz=IST)
    report = await service.build(
        datetime(2026, 12, 1, tzinfo=IST), datetime(2026, 12, 8, tzinfo=IST)
    )
    merged = [i.text for i in report.merged]
    assert "#2 Add hybrid retrieval" in merged  # the fixture PR merged on 6 Dec
    assert all("Bump httpx" not in t for t in merged + [i.text for i in report.in_review])  # bots
    assert "#2 Add hybrid retrieval" not in [i.text for i in report.in_review]  # merged
    assert "#1 Digest posts twice" in [i.text for i in report.issues]
    assert len(report.commits_by_day) == 7
    assert dict(report.commits_by_day)[date(2026, 12, 6)] >= 4
    assert not report.quiet and report.highlights == []  # no chat: no highlights


async def test_week_is_posted_once(sessions: async_sessionmaker[AsyncSession]) -> None:
    service = DigestService(sessions, chat=None, tz=IST)
    assert await service.claim_week(TEST_WEEK)
    assert not await service.claim_week(TEST_WEEK)
    await service.release_week(TEST_WEEK)  # posting failed: free it for a retry
    assert await service.claim_week(TEST_WEEK)
    await service.record_week(TEST_WEEK, channel_id=1, message_id=2)
    await service.release_week(TEST_WEEK)  # posted weeks are never released
    assert not await service.claim_week(TEST_WEEK)
