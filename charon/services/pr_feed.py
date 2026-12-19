"""PR notifications: turn pull request changes into feed events, exactly once.

Webhooks and polling both feed `apply()`, which compares a PR's state with the last
one recorded and returns at most one event (opened, ready, merged, closed, reopened,
review). Because the stored state moves forward on every call, the same change
arriving twice (a webhook retry, a webhook plus a poll) is posted once.

The first poll of a repo records existing PRs without posting, so turning the feed on
never floods the channel with old pull requests.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import PrFeedRepo, PrPost, WebhookDelivery

log = logging.getLogger(__name__)

State = Literal["draft", "open", "merged", "closed"]
EventKind = Literal["opened", "ready", "merged", "closed", "reopened", "review"]
JOB_KIND = "pr.event"
EXCERPT_CHARS = 220


def pr_state(pr: dict[str, Any]) -> State:
    if pr.get("merged_at") or pr.get("merged"):
        return "merged"
    if pr.get("state") == "closed":
        return "closed"
    return "draft" if pr.get("draft") else "open"


def transition(old: str | None, new: State, hint: str | None = None) -> EventKind | None:
    """Which event (if any) a state change is. `hint` is the webhook action."""
    if hint == "review_requested" and new == "open":
        return "review"
    if old == new:
        return None
    if old is None:  # first time we see it
        return {"open": "opened", "merged": "merged"}.get(new)  # type: ignore[return-value]
    if new == "merged":
        return "merged"
    if new == "closed":
        return "closed"
    if new == "open":
        return "ready" if old == "draft" else "reopened" if old == "closed" else "opened"
    return None  # anything → draft: nothing to announce


_COMMENT = re.compile(r"<!--.*?-->", re.S)
_FENCE = re.compile(r"```.*?```", re.S)
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_TAG = re.compile(r"<[^>]+>")
_CHECKBOX = re.compile(r"^\s*[-*]\s*\[[ xX]\]\s*", re.M)
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*", re.M)


def excerpt(body: str | None, limit: int = EXCERPT_CHARS) -> str:
    """The start of a PR description as plain text: no templates, images or markup."""
    if not body:
        return ""
    text = _FENCE.sub(" ", _COMMENT.sub(" ", body))
    text = _IMAGE.sub(" ", text)
    text = _LINK.sub(r"\1", text)
    text = _TAG.sub(" ", text)
    text = _CHECKBOX.sub("", _HEADING.sub("", text))
    text = re.sub(r"[*_`>|]+", "", text)
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,.;:")
    return cut + "…"


@dataclass(frozen=True)
class PrEvent:
    kind: EventKind
    repo: str  # full name
    number: int
    title: str
    url: str
    author: str | None
    author_avatar: str | None
    author_url: str | None
    head: str | None
    base: str | None
    additions: int | None
    deletions: int | None
    changed_files: int | None
    reviewers: list[str] = field(default_factory=list)
    body: str = ""
    actor: str | None = None  # who merged/closed/requested review
    when: datetime | None = None
    reply_to: tuple[int, int] | None = None  # (channel_id, message_id) of the first card


def _ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def build_event(
    kind: EventKind,
    repo: str,
    pr: dict[str, Any],
    *,
    actor: str | None = None,
    reply_to: tuple[int, int] | None = None,
) -> PrEvent:
    user = pr.get("user") or {}
    when = {
        "merged": pr.get("merged_at"), "closed": pr.get("closed_at"),
    }.get(kind) or pr.get("updated_at") or pr.get("created_at")  # fmt: skip
    merged_by = (pr.get("merged_by") or {}).get("login")
    return PrEvent(
        kind=kind,
        repo=repo,
        number=int(pr["number"]),
        title=pr.get("title") or f"#{pr['number']}",
        url=pr["html_url"],
        author=user.get("login"),
        author_avatar=user.get("avatar_url"),
        author_url=user.get("html_url"),
        head=(pr.get("head") or {}).get("ref"),
        base=(pr.get("base") or {}).get("ref"),
        additions=pr.get("additions"),
        deletions=pr.get("deletions"),
        changed_files=pr.get("changed_files"),
        reviewers=[r.get("login") for r in pr.get("requested_reviewers") or [] if r.get("login")],
        body=excerpt(pr.get("body")),
        actor=actor or (merged_by if kind == "merged" else None),
        when=_ts(when),
        reply_to=reply_to,
    )


class PullSource(Protocol):
    async def get_json(self, path_or_url: str, params: dict[str, Any] | None = None) -> Any: ...


class PrFeedService:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], *, events: list[str] | None = None
    ) -> None:
        self._sessions = sessions
        self.events = set(events or ["opened", "ready", "merged", "closed", "reopened", "review"])

    # --- state --------------------------------------------------------------------

    async def apply(
        self, repo: str, pr: dict[str, Any], *, hint: str | None = None, actor: str | None = None
    ) -> PrEvent | None:
        """Record the PR's current state and return the event to post, if any."""
        new = pr_state(pr)
        number = int(pr["number"])
        async with self._sessions() as session, session.begin():
            row = await session.get(PrPost, (repo, number), with_for_update=True)
            old = row.state if row else None
            kind = transition(old, new, hint)
            if row is None:
                session.add(PrPost(repo_full_name=repo, number=number, state=new,
                                   title=pr.get("title") or ""))  # fmt: skip
            else:
                row.state, row.title, row.updated_at = (
                    new,
                    pr.get("title") or row.title,
                    datetime.now(UTC),
                )
            reply_to = (
                (row.channel_id, row.message_id) if row and row.channel_id and row.message_id
                else None
            )  # fmt: skip
        if kind is None or kind not in self.events:
            return None
        return build_event(kind, repo, pr, actor=actor, reply_to=reply_to)

    async def record_post(self, repo: str, number: int, channel_id: int, message_id: int) -> None:
        """Remember the first card so later events can reply to it."""
        async with self._sessions() as session, session.begin():
            row = await session.get(PrPost, (repo, number))
            if row is not None and row.message_id is None:
                row.channel_id, row.message_id = channel_id, message_id

    async def first_delivery(self, delivery_id: str) -> bool:
        """True the first time a webhook delivery id is seen (GitHub retries deliveries)."""
        async with self._sessions() as session, session.begin():
            inserted = await session.scalar(
                insert(WebhookDelivery)
                .values(id=delivery_id[:64])
                .on_conflict_do_nothing()
                .returning(WebhookDelivery.id)
            )
        return inserted is not None

    # --- polling ------------------------------------------------------------------

    async def _baselined(self, repo: str) -> bool:
        async with self._sessions() as session:
            return await session.get(PrFeedRepo, repo) is not None

    async def _baseline(self, repo: str, prs: list[dict[str, Any]]) -> None:
        async with self._sessions() as session, session.begin():
            for pr in prs:
                await session.execute(
                    insert(PrPost)
                    .values(repo_full_name=repo, number=int(pr["number"]), state=pr_state(pr),
                            title=pr.get("title") or "")
                    .on_conflict_do_nothing()  # keep anything a webhook already posted
                )  # fmt: skip
            await session.execute(
                insert(PrFeedRepo).values(full_name=repo).on_conflict_do_nothing()
            )
        log.info("PR feed: recorded %d existing PRs in %s without posting", len(prs), repo)

    async def poll(self, github: PullSource, repos: list[str]) -> list[PrEvent]:
        """Check each repo's most recently updated PRs. With a token, unchanged lists are
        answered from cache (HTTP 304) and don't count against the rate limit."""
        events: list[PrEvent] = []
        for repo in repos:
            # Query in the URL (not params) so the client can use ETag caching.
            prs = await github.get_json(
                f"/repos/{repo}/pulls?state=all&sort=updated&direction=desc&per_page=20"
            )
            if not isinstance(prs, list):
                continue
            if not await self._baselined(repo):
                await self._baseline(repo, prs)
                continue
            for pr in reversed(prs):  # oldest change first, so replies stay in order
                event = await self.apply(repo, pr)
                if event is None:
                    continue
                if event.additions is None:  # list results lack size; fetch it for the card
                    detail = await github.get_json(f"/repos/{repo}/pulls/{event.number}")
                    if isinstance(detail, dict):
                        event = build_event(event.kind, repo, detail, actor=event.actor,
                                            reply_to=event.reply_to)  # fmt: skip
                events.append(event)
        return events

    async def tracked(self, repo: str, number: int) -> PrPost | None:
        async with self._sessions() as session:
            return await session.scalar(
                select(PrPost).where(PrPost.repo_full_name == repo, PrPost.number == number)
            )
