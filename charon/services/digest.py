"""What happened in a window of time, for /digest and the weekly post.

Everything listed is exact data from the database: merged PRs, PRs still in review, new issues,
commits per day, decisions, meetings, and the busiest conversations in indexed
channels. The only model-written part is up to three highlights, chosen from those
items by index; the link on each highlight is attached here from the item it names,
so a highlight can never point somewhere that wasn't in the digest.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ValidationError
from sqlalchemy import desc, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import (
    ActionItem,
    Decision,
    DigestPost,
    GhCommit,
    GhIssue,
    GhRepo,
    Meeting,
    Source,
)
from charon.integrations.llm import ChatRequest, ChatUnavailableError, FallbackChat
from charon.services.clean import banned_phrases, clean_answer

log = logging.getLogger(__name__)

LIST_LIMIT = 6
MAX_HIGHLIGHTS = 3


@dataclass(frozen=True)
class Item:
    text: str
    url: str
    repo: str | None = None
    when: datetime | None = None


@dataclass(frozen=True)
class Conversation:
    label: str  # "#project-stack" or "#project-stack > Auth flow"
    messages: int
    url: str  # the latest message


@dataclass(frozen=True)
class Highlight:
    text: str
    url: str


@dataclass(frozen=True)
class DigestReport:
    start: datetime  # inclusive, aware
    end: datetime  # exclusive, aware
    merged: list[Item]
    merged_total: int
    in_review: list[Item]  # opened in the window and still open
    in_review_total: int
    issues: list[Item]
    issues_total: int
    commits_by_day: list[tuple[date, int]]
    decisions: list[Item]
    meetings: list[Item]
    conversations: list[Conversation]
    messages_total: int
    highlights: list[Highlight] = field(default_factory=list)
    highlights_provider: str | None = None

    @property
    def commits_total(self) -> int:
        return sum(n for _, n in self.commits_by_day)

    @property
    def quiet(self) -> bool:
        return not (
            self.merged_total
            or self.in_review_total
            or self.issues_total
            or self.commits_total
            or self.decisions
            or self.meetings
            or self.messages_total
        )


def week_bounds(today: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """The previous Monday 00:00 to this Monday 00:00, local time."""
    this_monday = today - timedelta(days=today.weekday())
    last_monday = this_monday - timedelta(days=7)
    return (datetime.combine(last_monday, time(), tz), datetime.combine(this_monday, time(), tz))


def rolling_bounds(now: datetime, days: int, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """The last `days` whole days up to now, starting at local midnight."""
    local_today = now.astimezone(tz).date()
    start = datetime.combine(local_today - timedelta(days=days - 1), time(), tz)
    return start, now


class _Picked(BaseModel):
    item: int
    text: str


class _Highlights(BaseModel):
    highlights: list[_Picked]


HIGHLIGHTS_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "highlights": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"item": {"type": "integer"}, "text": {"type": "string"}},
                "required": ["item", "text"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["highlights"],
    "additionalProperties": False,
}
HIGHLIGHTS_PROMPT = f"""You pick the most important things from DevNation's activity list.
Reply with JSON: up to {MAX_HIGHLIGHTS} highlights, each naming one item by its number.

text: one short sentence saying what happened and why it matters, using only the item.
  Name the project. No links, no hype words, no "this week".
Prefer shipped work and decisions over routine activity. Fewer is fine; [] is fine."""


class DigestService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        chat: FallbackChat | None,
        tz: ZoneInfo,
        indexed_channel_ids: frozenset[int] = frozenset(),
    ) -> None:
        self._sessions = sessions
        self._chat = chat
        self._tz = tz
        self._channels = indexed_channel_ids

    async def build(self, start: datetime, end: datetime) -> DigestReport:
        async with self._sessions() as session:
            merged, merged_total = await self._prs(session, start, end, merged=True)
            in_review, in_review_total = await self._prs(session, start, end, merged=False)
            issues, issues_total = await self._issues(session, start, end)
            commits = await self._commits_by_day(session, start, end)
            decisions = await self._decisions(session, start, end)
            meetings = await self._meetings(session, start, end)
            conversations, messages = await self._conversations(session, start, end)
        report = DigestReport(
            start=start,
            end=end,
            merged=merged,
            merged_total=merged_total,
            in_review=in_review,
            in_review_total=in_review_total,
            issues=issues,
            issues_total=issues_total,
            commits_by_day=commits,
            decisions=decisions,
            meetings=meetings,
            conversations=conversations,
            messages_total=messages,
        )
        if report.quiet:
            return report
        highlights, provider = await self._highlights(report)
        return replace(report, highlights=highlights, highlights_provider=provider)

    # --- data -----------------------------------------------------------------------

    def _first_day(self, start: datetime) -> date:
        return start.astimezone(self._tz).date()

    def _last_day(self, end: datetime) -> date:
        """`end` is exclusive: the last day included is the one just before it."""
        return (end - timedelta(microseconds=1)).astimezone(self._tz).date()

    async def _prs(
        self, session: AsyncSession, start: datetime, end: datetime, *, merged: bool
    ) -> tuple[list[Item], int]:
        column = GhIssue.merged_at if merged else GhIssue.created_at
        where = [
            GhIssue.is_pr.is_(True),
            GhIssue.author_is_bot.is_(False),
            column >= start,
            column < end,
        ]
        if not merged:  # in review: opened in the window, not merged or closed yet
            where.append(GhIssue.state == "open")
        total = await session.scalar(select(func.count()).select_from(GhIssue).where(*where))
        rows = await session.execute(
            select(GhIssue, GhRepo.name)
            .join(GhRepo, GhRepo.id == GhIssue.repo_id)
            .where(*where)
            .order_by(desc(column))
            .limit(LIST_LIMIT)
        )
        items = [
            Item(
                f"#{pr.number} {pr.title}",
                pr.html_url,
                name,
                pr.merged_at if merged else pr.created_at,
            )
            for pr, name in rows
        ]
        return items, int(total or 0)

    async def _issues(
        self, session: AsyncSession, start: datetime, end: datetime
    ) -> tuple[list[Item], int]:
        where = [
            GhIssue.is_pr.is_(False),
            GhIssue.author_is_bot.is_(False),
            GhIssue.created_at >= start,
            GhIssue.created_at < end,
        ]
        total = await session.scalar(select(func.count()).select_from(GhIssue).where(*where))
        rows = await session.execute(
            select(GhIssue, GhRepo.name)
            .join(GhRepo, GhRepo.id == GhIssue.repo_id)
            .where(*where)
            .order_by(desc(GhIssue.created_at))
            .limit(LIST_LIMIT)
        )
        return [
            Item(f"#{i.number} {i.title}", i.html_url, name, i.created_at) for i, name in rows
        ], int(total or 0)

    async def _commits_by_day(
        self, session: AsyncSession, start: datetime, end: datetime
    ) -> list[tuple[date, int]]:
        rows = await session.scalars(
            select(GhCommit.committed_at).where(
                GhCommit.committed_at >= start, GhCommit.committed_at < end
            )
        )
        counts = Counter(moment.astimezone(self._tz).date() for moment in rows if moment)
        first, last = self._first_day(start), self._last_day(end)
        days = (last - first).days + 1
        return [
            (first + timedelta(days=i), counts.get(first + timedelta(days=i), 0))
            for i in range(days)
        ]

    async def _decisions(self, session: AsyncSession, start: datetime, end: datetime) -> list[Item]:
        rows = await session.scalars(
            select(Decision)
            .where(
                Decision.decided_on >= self._first_day(start),
                Decision.decided_on <= self._last_day(end),
            )
            .order_by(desc(Decision.decided_on))
            .limit(LIST_LIMIT)
        )
        return [Item(d.statement, d.url) for d in rows]

    async def _meetings(self, session: AsyncSession, start: datetime, end: datetime) -> list[Item]:
        open_actions = func.count(ActionItem.id).filter(ActionItem.status == "open")
        rows = await session.execute(
            select(Meeting, open_actions)
            .outerjoin(ActionItem, ActionItem.meeting_id == Meeting.id)
            .where(
                Meeting.held_on >= self._first_day(start),
                Meeting.held_on <= self._last_day(end),
                Meeting.status.in_(["done", "needs_review"]),
            )
            .group_by(Meeting.id)
            .order_by(desc(Meeting.held_on))
            .limit(LIST_LIMIT)
        )
        items = []
        for meeting, open_count in rows:
            url = (
                f"https://discord.com/channels/{meeting.guild_id}/{meeting.posted_channel_id}/"
                f"{meeting.posted_message_id}"
                if meeting.posted_message_id
                else ""
            )
            suffix = (
                f", {open_count} open action{'s' if open_count != 1 else ''}" if open_count else ""
            )
            items.append(Item(f"{meeting.title}{suffix}", url))
        return items

    async def _conversations(
        self, session: AsyncSession, start: datetime, end: datetime
    ) -> tuple[list[Conversation], int]:
        where = [
            Source.kind == "discord_message",
            Source.created_at >= start,
            Source.created_at < end,
        ]
        if self._channels:
            where.append(Source.channel_id.in_(list(self._channels)))
        rows = (
            await session.execute(
                select(Source.title, Source.url, Source.created_at)
                .where(*where)
                .order_by(Source.created_at)
            )
        ).all()
        counts: Counter[str] = Counter()
        latest: dict[str, str] = {}
        for title, url, _ in rows:
            label = (title or "#unknown").split(" · ")[0]  # "#chan > thread · author"
            counts[label] += 1
            latest[label] = url
        top = [Conversation(label, n, latest[label]) for label, n in counts.most_common(3)]
        return top, len(rows)

    # --- highlights -----------------------------------------------------------------

    async def _highlights(self, report: DigestReport) -> tuple[list[Highlight], str | None]:
        if self._chat is None:
            return [], None
        pool: list[Item] = [
            *[Item(f"Merged in {i.repo}: {i.text}", i.url) for i in report.merged],
            *[Item(f"Decision: {i.text}", i.url) for i in report.decisions],
            *[Item(f"Meeting: {i.text}", i.url) for i in report.meetings if i.url],
            *[Item(f"New issue in {i.repo}: {i.text}", i.url) for i in report.issues[:3]],
            *[Item(f"In review in {i.repo}: {i.text}", i.url) for i in report.in_review[:3]],
        ]
        if not pool:
            return [], None
        listing = "\n".join(f"{n}. {item.text}" for n, item in enumerate(pool, start=1))
        request = ChatRequest(
            system=HIGHLIGHTS_PROMPT,
            user=listing,
            temperature=0.2,
            max_tokens=400,
            json_schema=HIGHLIGHTS_SCHEMA,
            schema_name="digest_highlights",
        )
        try:
            result = await self._chat.complete(request)
            picked = _Highlights.model_validate(json.loads(result.text)).highlights
        except (ChatUnavailableError, json.JSONDecodeError, ValidationError) as exc:
            log.info("Digest highlights skipped: %s", exc)
            return [], None
        highlights: list[Highlight] = []
        used: set[int] = set()
        for choice in picked:
            index = choice.item - 1
            if not 0 <= index < len(pool) or index in used:
                continue  # a number that isn't on the list can't become a link
            text = clean_answer(choice.text, max_sentences=1, max_chars=200)
            if text and not banned_phrases(text):
                highlights.append(Highlight(text, pool[index].url))
                used.add(index)
            if len(highlights) == MAX_HIGHLIGHTS:
                break
        return highlights, result.provider

    # --- weekly bookkeeping -------------------------------------------------------------

    async def claim_week(self, week_start: date) -> bool:
        """True if this week hasn't been posted (and is now reserved for posting)."""
        async with self._sessions() as session, session.begin():
            claimed = await session.scalar(
                insert(DigestPost)
                .values(week_start=week_start)
                .on_conflict_do_nothing()
                .returning(DigestPost.week_start)
            )
        return claimed is not None

    async def record_week(self, week_start: date, channel_id: int, message_id: int) -> None:
        async with self._sessions() as session, session.begin():
            row = await session.get(DigestPost, week_start)
            if row is not None:
                row.channel_id, row.message_id = channel_id, message_id

    async def release_week(self, week_start: date) -> None:
        """Undo a claim when posting failed, so the next attempt can post it."""
        async with self._sessions() as session, session.begin():
            row = await session.get(DigestPost, week_start)
            if row is not None and row.message_id is None:
                await session.delete(row)
