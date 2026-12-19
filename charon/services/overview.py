"""A full picture of one repo: what it is, how it's built, stack, people, activity.

Facts come from GitHub itself: the repo API (stars, license, topics, release, recent
commits, contributors, weekly activity) when a client is available, the facts tables
otherwise. Dependency files are found anywhere in the top two folder levels, so a
Tauri app's `src-tauri/Cargo.toml` counts. Only the two prose lines ("what it is",
"how it's built") are written by the model, from the README, which is linked.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, Protocol

from pydantic import BaseModel, ValidationError
from sqlalchemy import ColumnElement, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import GhCommit, GhIssue, GhRepo
from charon.integrations.llm import ChatRequest, ChatUnavailableError, FallbackChat
from charon.services.clean import clean_answer
from charon.services.github_files import SKIP_DIRS

log = logging.getLogger(__name__)

CACHE_SECONDS = 30 * 60
README_CHARS = 12_000
ACTIVITY_WEEKS = 12

_OVERVIEW = re.compile(
    r"\b(tell me (?:about|more)|about (?:it|this|the repo|the project)|overview|what is|what's|"
    r"whats|describe|explain (?:it|the (?:repo|project))|summar\w+|introduce|info(?:rmation)? on|"
    r"details? (?:on|about)|give me context|full context|everything about)\b"
)

MANIFEST_NAMES = ("package.json", "pyproject.toml", "requirements.txt", "go.mod", "Cargo.toml")
README_NAMES = ("README.md", "readme.md", "Readme.md", "README.rst", "README")

# Package name → how people say it. Well-known frameworks and tools only; the rest are
# counted, not listed. "" means "known, but not worth naming".
KNOWN = {
    "next": "Next.js", "react": "React", "react-dom": "", "vue": "Vue", "nuxt": "Nuxt",
    "svelte": "Svelte", "@sveltejs/kit": "SvelteKit", "@angular/core": "Angular",
    "express": "Express", "fastify": "Fastify", "@nestjs/core": "NestJS", "hono": "Hono",
    "electron": "Electron", "@tauri-apps/api": "Tauri", "tauri": "Tauri",
    "react-native": "React Native", "expo": "Expo", "vite": "Vite", "typescript": "TypeScript",
    "tailwindcss": "Tailwind CSS", "prisma": "Prisma", "@prisma/client": "",
    "drizzle-orm": "Drizzle", "mongoose": "MongoDB", "pg": "PostgreSQL", "mysql2": "MySQL",
    "redis": "Redis", "socket.io": "Socket.IO", "three": "Three.js", "discord.js": "discord.js",
    "firebase": "Firebase", "@supabase/supabase-js": "Supabase", "jest": "Jest",
    "vitest": "Vitest", "django": "Django", "flask": "Flask", "fastapi": "FastAPI",
    "discord.py": "discord.py", "py-cord": "Pycord", "sqlalchemy": "SQLAlchemy",
    "pydantic": "Pydantic", "torch": "PyTorch", "tensorflow": "TensorFlow",
    "scikit-learn": "scikit-learn", "pandas": "pandas", "numpy": "NumPy",
    "streamlit": "Streamlit", "pyqt5": "PyQt", "pyqt6": "PyQt", "pyside6": "PySide",
    "requests": "", "httpx": "", "uvicorn": "", "pytest": "pytest", "yfinance": "yfinance",
    "matplotlib": "Matplotlib", "selenium": "Selenium", "opencv-python": "OpenCV",
    "langchain": "LangChain", "openai": "OpenAI SDK", "google-genai": "Gemini SDK",
    "anthropic": "Anthropic SDK", "gin": "Gin", "tokio": "Tokio", "actix-web": "Actix",
    "axum": "Axum", "serde": "", "git2": "libgit2", "reqwest": "", "sqlx": "SQLx",
}  # fmt: skip


def is_overview_question(question: str, repo_name: str | None) -> bool:
    text = " ".join(question.lower().split())
    if _OVERVIEW.search(text):
        return True
    return bool(repo_name) and text.strip(" ?!.") == (repo_name or "").lower()


def _requirement_name(spec: str) -> str:
    return re.split(r"[\s<>=!~;\[]", spec.strip(), maxsplit=1)[0]


def parse_dependencies(path: str, text: str) -> list[str]:
    """Package names declared in a manifest (by file name). Malformed files give []."""
    name = PurePosixPath(path).name
    names: list[str] = []
    try:
        if name == "package.json":
            data = json.loads(text)
            for key in ("dependencies", "devDependencies", "peerDependencies"):
                names += list((data.get(key) or {}).keys())
        elif name == "pyproject.toml":
            data = tomllib.loads(text)
            deps = list(data.get("project", {}).get("dependencies", []))
            for group in (data.get("dependency-groups") or {}).values():
                deps += [d for d in group if isinstance(d, str)]
            poetry = data.get("tool", {}).get("poetry", {}).get("dependencies", {})
            deps += [k for k in poetry if k.lower() != "python"]
            names += [_requirement_name(d) for d in deps]
        elif name == "requirements.txt":
            for line in text.splitlines():
                line = line.split("#", 1)[0].strip()
                if line and not line.startswith("-"):
                    names.append(_requirement_name(line))
        elif name == "go.mod":
            names += re.findall(r"^\s*(?:require\s+)?([\w./-]+\.[\w./-]+)\s+v", text, re.M)
        elif name == "Cargo.toml":
            data = tomllib.loads(text)
            for key in ("dependencies", "build-dependencies"):
                names += list(data.get(key, {}).keys())
    except (ValueError, tomllib.TOMLDecodeError, AttributeError):
        return []
    return [n.lower() for n in names if n]


def frameworks(dependencies: list[str]) -> tuple[list[str], int]:
    """Recognised framework labels (first-seen order) and how many other packages."""
    labels: list[str] = []
    unique = list(dict.fromkeys(dependencies))
    known = 0
    for dep in unique:
        key = dep.rsplit("/", 1)[-1] if dep.count("/") > 1 else dep  # go module paths
        label = KNOWN.get(dep, KNOWN.get(key))
        if label is not None:
            known += 1
            if label and label not in labels:
                labels.append(label)
    return labels, len(unique) - known


def find_manifests(tree: list[dict[str, Any]]) -> list[str]:
    """Manifest paths at the root or one/two folders down, root first."""
    found = []
    for entry in tree:
        path = str(entry.get("path", ""))
        parts = PurePosixPath(path).parts
        if (
            entry.get("type") == "blob"
            and parts
            and parts[-1] in MANIFEST_NAMES
            and len(parts) <= 3
            and not any(p in SKIP_DIRS for p in parts[:-1])
        ):
            found.append(path)
    return sorted(found, key=lambda p: (p.count("/"), p))[:6]


class GitHubSource(Protocol):
    """The slice of GitHubClient the overview uses (kept small for tests)."""

    authenticated: bool

    async def get_json(self, path_or_url: str, params: dict[str, Any] | None = None) -> Any: ...

    async def get_raw(self, owner: str, repo: str, ref: str, path: str) -> str | None: ...


class _Prose(BaseModel):
    what: str
    how_built: str


PROSE_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {"what": {"type": "string"}, "how_built": {"type": "string"}},
    "required": ["what", "how_built"],
    "additionalProperties": False,
}
PROSE_PROMPT = """You describe a software repository for DevNation's Discord, using only its README
and dependency list. Reply with JSON.

what: 1-2 sentences. What it is and what it does for its users.
how_built: 1-2 sentences. Architecture and main technologies, and how it is run or shipped
  if the README says so.
Plain statements, no marketing words, no preamble, no URLs. If the README doesn't say,
write "" for that field."""


@dataclass(frozen=True)
class Contributor:
    login: str
    commits: int


@dataclass(frozen=True)
class RecentCommit:
    sha: str
    title: str
    author: str | None
    url: str
    when: datetime | None


@dataclass(frozen=True)
class Release:
    tag: str
    url: str
    when: datetime | None


@dataclass(frozen=True)
class RepoStats:
    open_prs: int
    merged_prs: int
    open_issues: int
    commits: int
    contributors: list[Contributor]
    contributor_total: int
    latest_commit: tuple[str, str, str, datetime | None] | None  # sha, title, url, date


@dataclass(frozen=True)
class RepoOverview:
    name: str
    full_name: str
    url: str
    what: str
    how_built: str
    languages: list[tuple[str, int]]  # (language, percent), biggest first
    frameworks: list[str]
    other_packages: int
    stats: RepoStats
    pushed_at: datetime | None
    sources: list[tuple[str, str]] = field(default_factory=list)  # (label, url)
    prose_provider: str | None = None
    stars: int = 0
    forks: int = 0
    license: str | None = None
    topics: list[str] = field(default_factory=list)
    homepage: str | None = None
    created_at: datetime | None = None
    avatar_url: str | None = None
    release: Release | None = None
    recent_commits: list[RecentCommit] = field(default_factory=list)
    weekly_commits: list[int] = field(default_factory=list)  # oldest → newest
    readme_url: str | None = None


def _ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def _is_bot(user: dict[str, Any] | None) -> bool:
    if not user:
        return False
    return user.get("type") == "Bot" or str(user.get("login", "")).endswith("[bot]")


class OverviewService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        chat: FallbackChat | None,
        github: GitHubSource | None,
    ) -> None:
        self._sessions = sessions
        self._chat = chat
        self._github = github
        self._cache: dict[int, tuple[float, RepoOverview]] = {}

    async def build(self, repo: GhRepo) -> RepoOverview:
        cached = self._cache.get(repo.id)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        overview = await self._build(repo)
        self._cache[repo.id] = (time.monotonic() + CACHE_SECONDS, overview)
        return overview

    async def _api(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GitHub API call that never breaks the overview: failures just leave gaps."""
        if self._github is None:
            return None
        try:
            return await self._github.get_json(path, params)
        except Exception as exc:
            log.info("Overview: GitHub %s unavailable (%s)", path, type(exc).__name__)
            return None

    async def _raw(self, repo: GhRepo, path: str) -> str | None:
        if self._github is None:
            return None
        owner, name = repo.full_name.split("/", 1)
        try:
            return await self._github.get_raw(owner, name, repo.default_branch, path)
        except Exception:
            return None

    async def _build(self, repo: GhRepo) -> RepoOverview:
        full, branch = repo.full_name, repo.default_branch
        blob = f"{repo.html_url}/blob/{branch}"
        sources: list[tuple[str, str]] = []

        meta = await self._api(f"/repos/{full}") or {}
        readme, readme_url = None, None
        for name in README_NAMES:
            readme = await self._raw(repo, name)
            if readme:
                readme_url = f"{blob}/{name}"
                sources.append((name, readme_url))
                break

        tree = await self._api(f"/repos/{full}/git/trees/{branch}", {"recursive": "1"})
        manifest_paths = (
            find_manifests(tree.get("tree", [])) if isinstance(tree, dict) else list(MANIFEST_NAMES)
        )
        dependencies: list[str] = []
        for path in manifest_paths:
            text = await self._raw(repo, path)
            found = parse_dependencies(path, text) if text else []
            if found:
                dependencies += found
                sources.append((path, f"{blob}/{path}"))
        labels, others = frameworks(dependencies)

        what = repo.description or meta.get("description") or ""
        how_built, provider = "", None
        if readme and self._chat is not None:
            prose = await self._prose(repo, readme, labels)
            if prose:
                what = prose[0] or what
                how_built, provider = prose[1], prose[2]

        async with self._sessions() as session:
            stats = await self._db_stats(session, repo)
        stats, recent = await self._live_activity(repo, stats)

        release_data = await self._api(f"/repos/{full}/releases/latest")
        release = None
        if isinstance(release_data, dict) and release_data.get("tag_name"):
            release = Release(
                release_data["tag_name"],
                release_data["html_url"],
                _ts(release_data.get("published_at")),
            )
        weekly = await self._api(f"/repos/{full}/stats/commit_activity")
        if not isinstance(weekly, list) and self._github is not None:
            # GitHub computes these stats lazily and answers 202 ("try again") at first.
            await asyncio.sleep(2)
            weekly = await self._api(f"/repos/{full}/stats/commit_activity")
        weekly_commits = (
            [int(w.get("total", 0)) for w in weekly][-ACTIVITY_WEEKS:]
            if isinstance(weekly, list)
            else []
        )

        total = sum(repo.languages.values()) or 1
        languages = [
            (lang, round(size * 100 / total))
            for lang, size in sorted(repo.languages.items(), key=lambda kv: kv[1], reverse=True)
        ]
        license_info = meta.get("license") or {}
        spdx = license_info.get("spdx_id")
        return RepoOverview(
            name=repo.name,
            full_name=full,
            url=repo.html_url,
            what=what,
            how_built=how_built,
            languages=[lp for lp in languages if lp[1] >= 1][:6],
            frameworks=labels,
            other_packages=others,
            stats=stats,
            pushed_at=_ts(meta.get("pushed_at")) or repo.pushed_at,
            sources=sources,
            prose_provider=provider if readme else None,
            stars=int(meta.get("stargazers_count") or repo.stars or 0),
            forks=int(meta.get("forks_count") or 0),
            license=spdx if spdx and spdx != "NOASSERTION" else license_info.get("name"),
            topics=list(meta.get("topics") or [])[:8],
            homepage=meta.get("homepage") or None,
            created_at=_ts(meta.get("created_at")) or repo.created_at,
            avatar_url=(meta.get("owner") or {}).get("avatar_url"),
            release=release,
            recent_commits=recent,
            weekly_commits=weekly_commits,
            readme_url=readme_url,
        )

    async def _live_activity(
        self, repo: GhRepo, stats: RepoStats
    ) -> tuple[RepoStats, list[RecentCommit]]:
        """Recent commits and contributors straight from GitHub, so the overview is
        complete even for a repo the sync hasn't finished."""
        full = repo.full_name
        recent: list[RecentCommit] = []
        commits = await self._api(
            f"/repos/{full}/commits", {"sha": repo.default_branch, "per_page": 10}
        )
        for item in commits if isinstance(commits, list) else []:
            detail = item.get("commit") or {}
            git_author = detail.get("author") or {}
            message = (detail.get("message") or "").strip()
            if len(item.get("parents") or []) > 1 or message.startswith("Merge "):
                continue  # merge commits say nothing a reader can use
            if len(recent) == 3:
                break
            recent.append(
                RecentCommit(
                    sha=item["sha"],
                    title=message.splitlines()[0] if message else "(no message)",
                    author=(item.get("author") or {}).get("login") or git_author.get("name"),
                    url=item["html_url"],
                    when=_ts(git_author.get("date")),
                )
            )

        contributors, contributor_total = stats.contributors, stats.contributor_total
        commit_total = stats.commits
        people = await self._api(f"/repos/{full}/contributors", {"per_page": 30})
        if isinstance(people, list) and people:
            humans = [p for p in people if not _is_bot(p)]
            contributors = [Contributor(p["login"], int(p["contributions"])) for p in humans[:5]]
            contributor_total = len(humans)
            commit_total = max(commit_total, sum(int(p["contributions"]) for p in people))

        latest = stats.latest_commit
        if recent:
            first = recent[0]
            latest = (first.sha, first.title, first.url, first.when)
        updated = RepoStats(
            open_prs=stats.open_prs,
            merged_prs=stats.merged_prs,
            open_issues=stats.open_issues,
            commits=commit_total,
            contributors=contributors,
            contributor_total=contributor_total,
            latest_commit=latest,
        )
        return updated, recent

    async def _prose(
        self, repo: GhRepo, readme: str, labels: list[str]
    ) -> tuple[str, str, str] | None:
        assert self._chat is not None
        request = ChatRequest(
            system=PROSE_PROMPT,
            user=f"Repository: {repo.full_name}\nDependencies: {', '.join(labels) or 'unknown'}\n\n"
            f"README:\n{readme[:README_CHARS]}",
            temperature=0.1,
            max_tokens=400,
            json_schema=PROSE_SCHEMA,
            schema_name="repo_overview",
        )
        try:
            result = await self._chat.complete(request)
            prose = _Prose.model_validate(json.loads(result.text))
        except (ChatUnavailableError, json.JSONDecodeError, ValidationError) as exc:
            log.info("Overview prose for %s skipped: %s", repo.name, exc)
            return None
        what = clean_answer(prose.what, max_sentences=2, max_chars=350)
        how_built = clean_answer(prose.how_built, max_sentences=2, max_chars=350)
        return what, how_built, result.provider

    async def _db_stats(self, session: AsyncSession, repo: GhRepo) -> RepoStats:
        async def count_issues(*where: ColumnElement[bool]) -> int:
            total = await session.scalar(
                select(func.count())
                .select_from(GhIssue)
                .where(GhIssue.repo_id == repo.id, GhIssue.author_is_bot.is_(False), *where)
            )
            return int(total or 0)

        open_prs = await count_issues(GhIssue.is_pr.is_(True), GhIssue.state == "open")
        merged = await count_issues(GhIssue.is_pr.is_(True), GhIssue.merged_at.is_not(None))
        open_issues = await count_issues(GhIssue.is_pr.is_(False), GhIssue.state == "open")
        commits = await session.scalar(
            select(func.count()).select_from(GhCommit).where(GhCommit.repo_id == repo.id)
        )
        who = func.coalesce(GhCommit.author_login, GhCommit.author_name)
        people = (
            await session.execute(
                select(who, func.count().label("n"))
                .where(GhCommit.repo_id == repo.id, who.is_not(None))
                .group_by(who)
                .order_by(desc("n"))
            )
        ).all()
        latest = await session.scalar(
            select(GhCommit)
            .where(GhCommit.repo_id == repo.id)
            .order_by(desc(GhCommit.committed_at).nulls_last())
            .limit(1)
        )
        return RepoStats(
            open_prs=open_prs,
            merged_prs=merged,
            open_issues=open_issues,
            commits=int(commits or 0),
            contributors=[Contributor(str(name), int(n)) for name, n in people[:5]],
            contributor_total=len(people),
            latest_commit=(latest.sha, latest.message_title, latest.html_url, latest.committed_at)
            if latest
            else None,
        )
