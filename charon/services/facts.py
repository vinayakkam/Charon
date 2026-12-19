"""Questions answered straight from the GitHub facts tables, never by the LLM.

Counts, lists, "latest …", languages and contributors are exact data; a model
would only get them wrong. `match_intent` recognises those questions; anything it
doesn't recognise goes to retrieval + LLM instead.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import GhCommit, GhIssue, GhRepo

Item = Literal["pr", "issue"]
State = Literal["open", "closed", "merged", "any"]
LIST_LIMIT = 10


@dataclass(frozen=True)
class Intent:
    kind: Literal["count", "list", "latest_pr", "latest_commit", "languages", "contributors",
                  "repos"]  # fmt: skip
    item: Item | None = None
    state: State = "any"


@dataclass(frozen=True)
class FactLine:
    text: str
    url: str | None = None
    when: datetime | None = None


@dataclass(frozen=True)
class FactAnswer:
    title: str
    summary: str  # one plain sentence with the number
    lines: list[FactLine] = field(default_factory=list)
    url: str | None = None  # repo page, for the title link


@dataclass(frozen=True)
class NeedsRepo:
    """The question only makes sense for one repo, and none was named."""

    question_kind: str


_ITEM = r"(?P<item>prs?|pull requests?|issues?|bugs?)"
_STATE = r"(?P<state>open|closed|merged)?\s*"
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(rf"\bhow many\s+{_STATE}{_ITEM}"), "count"),
    (re.compile(rf"\b(?:number|count) of\s+{_STATE}{_ITEM}"), "count"),
    (
        re.compile(rf"\b(?:list|show(?: me)?|which|what are)\s+(?:the\s+|all\s+)?{_STATE}{_ITEM}"),
        "list",
    ),
    (re.compile(rf"\b{_STATE}{_ITEM}\s+(?:are\s+)?(?:still\s+)?open\b"), "list_open"),
    (
        re.compile(
            r"\b(?:latest|last|newest|most recent|recent)\s+(?:merged\s+)?(?:pr|pull request)s?\b"
        ),
        "latest_pr",
    ),
    (re.compile(r"\b(?:latest|last|newest|most recent|recent)\s+commits?\b"), "latest_commit"),
    (re.compile(r"\b(?:tech stack|languages?|written in|built with|what stack)\b"), "languages"),
    (
        re.compile(
            r"\b(?:who (?:has |have )?(?:contributed|worked on|built|wrote)|contributors?)\b"
        ),
        "contributors",
    ),
    (
        re.compile(
            r"\b(?:list|which|what|how many)\s+(?:the\s+|all\s+)?(?:repos|repositories|projects)\b"
        ),
        "repos",
    ),
]


def _item(word: str | None) -> Item | None:
    if not word:
        return None
    return "pr" if word.startswith(("pr", "pull")) else "issue"


def match_intent(question: str) -> Intent | None:
    text = " ".join(question.lower().split())
    for pattern, kind in _PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        groups = match.groupdict()
        item = _item(groups.get("item"))
        state: State = groups.get("state") or "any"  # type: ignore[assignment]
        if kind == "list_open":
            return Intent("list", item, "open")
        if kind == "list" and state == "any":
            state = "open"  # "list PRs" means the ones still open
        return Intent(kind, item, state)  # type: ignore[arg-type]
    return None


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


class FactsService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def repo_names(self) -> list[tuple[str, str]]:
        """(name, full_name) for every synced repo, for autocomplete and detection."""
        async with self._sessions() as session:
            rows = await session.execute(
                select(GhRepo.name, GhRepo.full_name).order_by(GhRepo.name)
            )
            return [(name, full) for name, full in rows]

    async def resolve_repo(self, question: str, explicit: str | None) -> GhRepo | None:
        """The repo from the `repo` option, else one named in the question."""
        async with self._sessions() as session:
            if explicit:
                name = explicit.split("/")[-1].lower()
                return await session.scalar(select(GhRepo).where(func.lower(GhRepo.name) == name))
            repos = (await session.scalars(select(GhRepo))).all()
        lowered = question.lower()
        # Longest name first, so "dn-orbit-api" wins over "dn-orbit".
        for repo in sorted(repos, key=lambda r: len(r.name), reverse=True):
            if re.search(rf"(?<![\w-]){re.escape(repo.name.lower())}(?![\w-])", lowered):
                return repo
        return None

    async def answer(self, intent: Intent, repo: GhRepo | None) -> FactAnswer | NeedsRepo:
        if intent.kind in ("languages", "contributors") and repo is None:
            return NeedsRepo(intent.kind)
        async with self._sessions() as session:
            if intent.kind == "count":
                return await self._count(session, intent, repo)
            if intent.kind == "list":
                return await self._list(session, intent, repo)
            if intent.kind == "latest_pr":
                return await self._latest_prs(session, repo)
            if intent.kind == "latest_commit":
                return await self._latest_commits(session, repo)
            if intent.kind == "languages":
                assert repo is not None
                return self._languages(repo)
            if intent.kind == "contributors":
                assert repo is not None
                return await self._contributors(session, repo)
            return await self._repos(session)

    # --- queries ---------------------------------------------------------------

    @staticmethod
    def _issue_filter(intent: Intent, repo: GhRepo | None) -> list[object]:
        where: list[object] = [GhIssue.author_is_bot.is_(False)]
        if intent.item is not None:
            where.append(GhIssue.is_pr.is_(intent.item == "pr"))
        if intent.state == "merged":
            where.append(GhIssue.merged_at.is_not(None))
        elif intent.state in ("open", "closed"):
            where.append(GhIssue.state == intent.state)
        if repo is not None:
            where.append(GhIssue.repo_id == repo.id)
        return where

    @staticmethod
    def _noun(intent: Intent) -> str:
        noun = {"pr": "pull request", "issue": "issue", None: "issue or pull request"}[intent.item]
        return noun if intent.state == "any" else f"{intent.state} {noun}"

    @staticmethod
    def _scope(repo: GhRepo | None) -> str:
        return f"in {repo.name}" if repo else "across all repos"

    async def _count(
        self, session: AsyncSession, intent: Intent, repo: GhRepo | None
    ) -> FactAnswer:
        total = await session.scalar(
            select(func.count()).select_from(GhIssue).where(*self._issue_filter(intent, repo))  # type: ignore[arg-type]
        )
        n = int(total or 0)
        noun = self._noun(intent)
        return FactAnswer(
            title=f"{noun.capitalize()}s {self._scope(repo)}",
            summary=f"{_plural(n, noun)} {self._scope(repo)}.",
            url=repo.html_url if repo else None,
        )

    async def _list(self, session: AsyncSession, intent: Intent, repo: GhRepo | None) -> FactAnswer:
        where = self._issue_filter(intent, repo)
        total = int(
            await session.scalar(select(func.count()).select_from(GhIssue).where(*where)) or 0  # type: ignore[arg-type]
        )
        rows = await session.execute(
            select(GhIssue, GhRepo.name)
            .join(GhRepo, GhRepo.id == GhIssue.repo_id)
            .where(*where)  # type: ignore[arg-type]
            .order_by(desc(GhIssue.created_at))
            .limit(LIST_LIMIT)
        )
        lines = [
            FactLine(
                text=f"{'' if repo else name + ' '}#{issue.number} {issue.title}",
                url=issue.html_url,
                when=issue.created_at,
            )
            for issue, name in rows
        ]
        noun = self._noun(intent)
        shown = f", newest {len(lines)} shown" if total > len(lines) else ""
        return FactAnswer(
            title=f"{noun.capitalize()}s {self._scope(repo)}",
            summary=f"{_plural(total, noun)} {self._scope(repo)}{shown}.",
            lines=lines,
            url=repo.html_url if repo else None,
        )

    async def _latest_prs(self, session: AsyncSession, repo: GhRepo | None) -> FactAnswer:
        where: list[object] = [GhIssue.is_pr.is_(True), GhIssue.merged_at.is_not(None)]
        if repo is not None:
            where.append(GhIssue.repo_id == repo.id)
        rows = await session.execute(
            select(GhIssue, GhRepo.name)
            .join(GhRepo, GhRepo.id == GhIssue.repo_id)
            .where(*where)  # type: ignore[arg-type]
            .order_by(desc(GhIssue.merged_at))
            .limit(5)
        )
        lines = [
            FactLine(
                text=f"{'' if repo else name + ' '}#{pr.number} {pr.title} · "
                f"{pr.author_login or 'unknown'}",
                url=pr.html_url,
                when=pr.merged_at,
            )
            for pr, name in rows
        ]
        summary = (
            f"Latest merged: {lines[0].text}."
            if lines
            else f"No merged pull requests {self._scope(repo)}."
        )
        return FactAnswer(
            title=f"Recently merged pull requests {self._scope(repo)}",
            summary=summary,
            lines=lines,
            url=repo.html_url if repo else None,
        )

    async def _latest_commits(self, session: AsyncSession, repo: GhRepo | None) -> FactAnswer:
        query = select(GhCommit, GhRepo.name).join(GhRepo, GhRepo.id == GhCommit.repo_id)
        if repo is not None:
            query = query.where(GhCommit.repo_id == repo.id)
        rows = await session.execute(
            query.order_by(desc(GhCommit.committed_at).nulls_last()).limit(5)
        )
        lines = [
            FactLine(
                text=f"{'' if repo else name + ' '}`{c.sha[:7]}` {c.message_title} · "
                f"{c.author_login or c.author_name or 'unknown'}",
                url=c.html_url,
                when=c.committed_at,
            )
            for c, name in rows
        ]
        summary = f"Latest commit: {lines[0].text}." if lines else "No commits indexed yet."
        return FactAnswer(
            title=f"Recent commits {self._scope(repo)}",
            summary=summary,
            lines=lines,
            url=repo.html_url if repo else None,
        )

    @staticmethod
    def _languages(repo: GhRepo) -> FactAnswer:
        total = sum(repo.languages.values()) or 1
        ranked = sorted(repo.languages.items(), key=lambda kv: kv[1], reverse=True)
        lines = [FactLine(f"{lang} · {bytes_ * 100 / total:.0f}%") for lang, bytes_ in ranked[:8]]
        top = ", ".join(lang for lang, _ in ranked[:3])
        return FactAnswer(
            title=f"Languages in {repo.name}",
            summary=f"{repo.name} is mostly {top}."
            if ranked
            else f"No language data for {repo.name}.",
            lines=lines,
            url=repo.html_url,
        )

    async def _contributors(self, session: AsyncSession, repo: GhRepo) -> FactAnswer:
        who = func.coalesce(GhCommit.author_login, GhCommit.author_name)
        rows = await session.execute(
            select(who.label("who"), func.count().label("n"))
            .where(GhCommit.repo_id == repo.id, who.is_not(None))
            .group_by(who)
            .order_by(desc("n"))
            .limit(LIST_LIMIT)
        )
        people = [(str(name), int(n)) for name, n in rows]
        lines = [
            FactLine(f"{name} · {_plural(n, 'commit')}", url=f"https://github.com/{name}")
            for name, n in people
        ]
        return FactAnswer(
            title=f"Contributors to {repo.name}",
            summary=f"{len(people)} {'person' if len(people) == 1 else 'people'} committed to "
            f"{repo.name}'s default branch."
            if people
            else f"No commit authors indexed for {repo.name}.",
            lines=lines,
            url=repo.html_url,
        )

    async def _repos(self, session: AsyncSession) -> FactAnswer:
        repos = (await session.scalars(select(GhRepo).order_by(desc(GhRepo.pushed_at)))).all()
        lines = [
            FactLine(
                f"{r.name}" + (f" · {r.description}" if r.description else ""),
                url=r.html_url,
                when=r.pushed_at,
            )
            for r in repos[:LIST_LIMIT]
        ]
        shown = f", {len(lines)} most recently active shown" if len(repos) > len(lines) else ""
        return FactAnswer(
            title="Repositories",
            summary=f"{_plural(len(repos), 'repo')} indexed{shown}.",
            lines=lines,
        )
