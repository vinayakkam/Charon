"""PrFeedService against the real database with a fake GitHub."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import PrFeedRepo, PrPost, WebhookDelivery
from charon.db.session import check_db, create_engine, create_sessionmaker
from charon.services.pr_feed import PrFeedService
from charon.settings import DatabaseSettings

pytestmark = pytest.mark.integration
REPO = "test-feed/charon"


def pr(number: int, **kw: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "number": number, "title": f"PR {number}", "state": "open", "draft": False,
        "merged_at": None, "html_url": f"https://github.com/{REPO}/pull/{number}",
        "user": {"login": "khushi-dn"}, "head": {"ref": "feat"}, "base": {"ref": "main"},
    }  # fmt: skip
    values.update(kw)
    return values


class FakePulls:
    def __init__(self) -> None:
        self.pulls: list[dict[str, Any]] = []
        self.detail_calls = 0

    async def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        if "/pulls?" in path:
            return list(reversed(self.pulls))  # newest first, as GitHub returns
        self.detail_calls += 1
        number = int(path.rsplit("/", 1)[-1])
        found = next(p for p in self.pulls if p["number"] == number)
        return {**found, "additions": 10, "deletions": 2, "changed_files": 1}


@pytest.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(DatabaseSettings().database_url)
    if not (await check_db(engine)).ok:
        await engine.dispose()
        pytest.skip("database not reachable")
    maker = create_sessionmaker(engine)

    async def cleanup() -> None:
        async with maker() as session, session.begin():
            await session.execute(delete(PrPost).where(PrPost.repo_full_name == REPO))
            await session.execute(delete(PrFeedRepo).where(PrFeedRepo.full_name == REPO))
            await session.execute(delete(WebhookDelivery).where(WebhookDelivery.id.like("t-%")))

    await cleanup()
    yield maker
    await cleanup()
    await engine.dispose()


async def test_first_poll_records_without_posting(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    github, feed = FakePulls(), PrFeedService(sessions)
    github.pulls = [pr(1), pr(2, state="closed", merged_at="2026-12-01T00:00:00Z")]
    assert await feed.poll(github, [REPO]) == []  # existing PRs: no flood
    assert await feed.poll(github, [REPO]) == []  # nothing changed


async def test_lifecycle_posts_once_and_threads_replies(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    github, feed = FakePulls(), PrFeedService(sessions)
    await feed.poll(github, [REPO])  # baseline (empty repo)

    github.pulls = [pr(7)]
    [opened] = await feed.poll(github, [REPO])
    assert opened.kind == "opened" and opened.reply_to is None
    assert (opened.additions, opened.changed_files) == (10, 1)  # detail fetched for the card
    await feed.record_post(REPO, 7, channel_id=111, message_id=222)

    assert await feed.poll(github, [REPO]) == []  # same state again: nothing

    github.pulls = [pr(7, state="closed", merged_at="2026-12-19T09:00:00Z",
                       merged_by={"login": "likhith"})]  # fmt: skip
    [merged] = await feed.poll(github, [REPO])
    assert merged.kind == "merged" and merged.reply_to == (111, 222)
    assert merged.actor == "likhith"


async def test_draft_waits_until_ready(sessions: async_sessionmaker[AsyncSession]) -> None:
    github, feed = FakePulls(), PrFeedService(sessions)
    await feed.poll(github, [REPO])
    github.pulls = [pr(8, draft=True)]
    assert await feed.poll(github, [REPO]) == []
    github.pulls = [pr(8, draft=False)]
    [ready] = await feed.poll(github, [REPO])
    assert ready.kind == "ready"


async def test_webhook_and_poll_dont_double_post(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    github, feed = FakePulls(), PrFeedService(sessions)
    await feed.poll(github, [REPO])
    event = await feed.apply(REPO, pr(9), hint="opened")  # webhook got there first
    assert event is not None and event.kind == "opened"
    github.pulls = [pr(9)]
    assert await feed.poll(github, [REPO]) == []  # the poll sees nothing new


async def test_review_request_and_event_filter(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    feed = PrFeedService(sessions, events=["opened", "merged"])  # reviews switched off
    await feed.apply(REPO, pr(10), hint="opened")
    assert await feed.apply(REPO, pr(10), hint="review_requested") is None
    full = PrFeedService(sessions)
    review = await full.apply(REPO, pr(10), hint="review_requested", actor="khushi-dn")
    assert review is not None and review.kind == "review"


async def test_delivery_dedupe(sessions: async_sessionmaker[AsyncSession]) -> None:
    feed = PrFeedService(sessions)
    assert await feed.first_delivery("t-123")
    assert not await feed.first_delivery("t-123")
