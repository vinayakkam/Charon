"""Sync Ajiet-DevNation's public repositories into facts tables and the search index.

Per repo:
1. metadata + languages → gh_repos
2. issues and PRs updated since the last sync → gh_issues + searchable text (with comments)
3. commits on the default branch since the last sync → gh_commits + searchable messages
4. files (README, docs, config, code), only when the repo was pushed since the last
   file sync; unchanged files (same blob sha) are not downloaded again

A repo's cursor moves only after all of it succeeds, so a rate limit mid-way just
means the next run repeats that repo (cheaply: unchanged content is skipped).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import GhCommit, GhIssue, GhRepo
from charon.integrations.embeddings import EmbeddingError
from charon.integrations.github import GitHubClient, GitHubError, GitHubRateLimitedError
from charon.services.github_files import select_files
from charon.services.indexer import Indexer, IndexResult, SourceDocument
from charon.settings import GitHubConfig

log = logging.getLogger(__name__)

FILE_KINDS = ("github_readme", "github_doc", "github_file")
OVERLAP = timedelta(minutes=5)  # re-read a little before the cursor; content hash dedupes
MAX_COMMENT_CHARS = 2000
MAX_ISSUE_CHARS = 20_000
MIN_COMMIT_CHARS = 15
RAW_CONCURRENCY = 6


def _ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def _is_bot(user: dict[str, Any] | None) -> bool:
    if not user:
        return False
    return user.get("type") == "Bot" or str(user.get("login", "")).endswith("[bot]")


def author_id(login: str | None) -> str | None:
    # Namespaced so a GitHub login can never collide with a Discord user id.
    return f"gh:{login.lower()}" if login else None


def issue_text(issue: dict[str, Any], comments: list[dict[str, Any]]) -> str:
    parts = [issue.get("title") or "", (issue.get("body") or "").strip()]
    for comment in comments:
        if _is_bot(comment.get("user")):
            continue
        body = (comment.get("body") or "").strip()[:MAX_COMMENT_CHARS]
        if body:
            login = (comment.get("user") or {}).get("login", "someone")
            parts.append(f"Comment by {login}: {body}")
    return "\n\n".join(p for p in parts if p)[:MAX_ISSUE_CHARS]


def is_noise_commit(message: str) -> bool:
    title = message.strip().splitlines()[0] if message.strip() else ""
    return len(message.strip()) < MIN_COMMIT_CHARS or title.startswith(
        ("Merge pull request #", "Merge branch ", "Merge remote-tracking")
    )


@dataclass
class SyncReport:
    full: bool = False
    repos_seen: int = 0
    repos_synced: int = 0
    issues: int = 0
    pull_requests: int = 0
    commits: int = 0
    files_checked: int = 0
    files_removed: int = 0
    index: IndexResult = field(default_factory=IndexResult)
    rate_limited_until: datetime | None = None
    embeddings_unavailable: str | None = None
    failed: list[str] = field(default_factory=list)
    seconds: float = 0.0

    def summary(self) -> str:
        text = (
            f"{self.repos_synced}/{self.repos_seen} repos, {self.issues} issues, "
            f"{self.pull_requests} PRs, {self.commits} commits, "
            f"{self.files_checked} files checked; "
            f"indexed {self.index.added} new, {self.index.updated} changed in {self.seconds:.0f}s"
        )
        if self.rate_limited_until:
            text += f"; paused by rate limit until {self.rate_limited_until:%H:%M} UTC"
        if self.embeddings_unavailable:
            text += f"; stopped: {self.embeddings_unavailable}"
        if self.failed:
            text += f"; failed: {', '.join(self.failed)}"
        return text


class GitHubSync:
    def __init__(
        self,
        client: GitHubClient,
        sessions: async_sessionmaker[AsyncSession],
        indexer: Indexer,
        *,
        org: str,
        config: GitHubConfig,
    ) -> None:
        self.client = client
        self._sessions = sessions
        self._indexer = indexer
        self.org = org
        self._config = config
        self._lock = asyncio.Lock()
        self.last_report: SyncReport | None = None
        self.listeners: list[Callable[[SyncReport], Awaitable[None]]] = []
        self.last_finished_at: datetime | None = None

    @property
    def running(self) -> bool:
        return self._lock.locked()

    async def run(self, *, full: bool = False) -> SyncReport | None:
        """None if a sync is already running (runs never overlap)."""
        if self._lock.locked():
            log.info("GitHub sync already running; skipped")
            return None
        async with self._lock:
            report = SyncReport(full=full)
            started = time.monotonic()
            try:
                await self._run(report, full)
            finally:
                report.seconds = time.monotonic() - started
                self.last_report = report
                self.last_finished_at = datetime.now(UTC)
            log.info("GitHub sync (%s): %s", "full" if full else "incremental", report.summary())
            for listener in self.listeners:
                try:
                    await listener(report)
                except Exception:
                    log.exception("GitHub sync listener failed")
            return report

    async def _repos_endpoint(self) -> tuple[str, dict[str, Any]]:
        """GITHUB_ORG may name an organization or a personal account."""
        if await self.client.get_json(f"/orgs/{self.org}") is not None:
            return f"/orgs/{self.org}/repos", {"type": "public"}
        return f"/users/{self.org}/repos", {"type": "owner"}

    def _wanted(self, repo: dict[str, Any]) -> bool:
        name = repo["name"]
        if repo.get("private") or name in self._config.skip:
            return False
        is_side_repo = bool(repo.get("fork") or repo.get("archived"))
        return not is_side_repo or name in self._config.include

    async def _run(self, report: SyncReport, full: bool) -> None:
        try:
            repos = [r async for r in self.client.paginate(*await self._repos_endpoint())]
        except GitHubRateLimitedError as exc:
            report.rate_limited_until = exc.reset_at
            log.warning("GitHub rate limit hit before listing repos; nothing synced")
            return
        repos = [r for r in repos if self._wanted(r)]
        report.repos_seen = len(repos)
        for repo in repos:
            try:
                await self._sync_repo(repo, report, full)
                report.repos_synced += 1
            except GitHubRateLimitedError as exc:
                report.rate_limited_until = exc.reset_at
                log.warning("GitHub rate limit hit during %s; stopping this run", repo["name"])
                return
            except EmbeddingError as exc:
                # Without embeddings every remaining repo would fail too; stop and keep
                # their cursors where they are so the next run redoes them.
                report.embeddings_unavailable = str(exc)
                log.warning("Stopping GitHub sync at %s: %s", repo["name"], exc)
                return
            except Exception:
                log.exception("GitHub sync of %s failed", repo["full_name"])
                report.failed.append(repo["name"])

    # --- per repo ------------------------------------------------------------------

    async def _sync_repo(self, repo: dict[str, Any], report: SyncReport, full: bool) -> None:
        run_started = datetime.now(UTC)
        async with self._sessions() as session:
            stored = await session.get(GhRepo, repo["id"])
        since = None if full or stored is None or stored.synced_at is None else stored.synced_at

        languages = stored.languages if stored and not full else None
        if languages is None or (stored and stored.pushed_at != _ts(repo.get("pushed_at"))):
            languages = await self.client.get_json(f"/repos/{repo['full_name']}/languages") or {}
        await self._upsert_repo(repo, languages)

        await self._sync_issues(repo, since, report)
        await self._sync_commits(repo, since, report)

        pushed = _ts(repo.get("pushed_at"))
        files_stale = (
            full
            or stored is None
            or stored.files_synced_at is None
            or (pushed is not None and pushed > stored.files_synced_at)
        )
        if files_stale:
            await self._sync_files(repo, report)

        async with self._sessions() as session, session.begin():
            row = await session.get(GhRepo, repo["id"])
            assert row is not None
            row.synced_at = run_started - OVERLAP
            if files_stale:
                row.files_synced_at = run_started

    async def _upsert_repo(self, repo: dict[str, Any], languages: dict[str, int]) -> None:
        values = {
            "id": repo["id"],
            "name": repo["name"],
            "full_name": repo["full_name"],
            "description": repo.get("description"),
            "html_url": repo["html_url"],
            "default_branch": repo.get("default_branch") or "main",
            "is_fork": bool(repo.get("fork")),
            "is_archived": bool(repo.get("archived")),
            "languages": languages,
            "stars": int(repo.get("stargazers_count") or 0),
            "created_at": _ts(repo.get("created_at")),
            "pushed_at": _ts(repo.get("pushed_at")),
        }
        statement = insert(GhRepo).values(**values)
        statement = statement.on_conflict_do_update(
            index_elements=[GhRepo.id],
            set_={k: statement.excluded[k] for k in values if k != "id"},
        )
        async with self._sessions() as session, session.begin():
            await session.execute(statement)

    async def _sync_issues(
        self, repo: dict[str, Any], since: datetime | None, report: SyncReport
    ) -> None:
        full_name = repo["full_name"]
        params: dict[str, Any] = {"state": "all", "sort": "updated", "direction": "asc"}
        if since:
            params["since"] = since.isoformat()
        issues = [i async for i in self.client.paginate(f"/repos/{full_name}/issues", params)]
        if not issues:
            return

        # First sync: one repo-wide comment listing beats one call per issue.
        # Later syncs: only the few updated issues that have comments.
        comments: dict[int, list[dict[str, Any]]] = defaultdict(list)
        if since is None:
            async for comment in self.client.paginate(f"/repos/{full_name}/issues/comments"):
                number = int(str(comment.get("issue_url", "")).rsplit("/", 1)[-1] or 0)
                comments[number].append(comment)
        else:
            for issue in issues:
                if issue.get("comments"):
                    comments[issue["number"]] = [
                        c
                        async for c in self.client.paginate(
                            f"/repos/{full_name}/issues/{issue['number']}/comments"
                        )
                    ]

        rows, documents = [], []
        for issue in issues:
            is_pr = "pull_request" in issue
            user = issue.get("user") or {}
            rows.append(
                {
                    "repo_id": repo["id"],
                    "number": issue["number"],
                    "is_pr": is_pr,
                    "title": issue.get("title") or "",
                    "state": issue.get("state") or "open",
                    "author_login": user.get("login"),
                    "author_is_bot": _is_bot(user),
                    "labels": [label.get("name") for label in issue.get("labels") or []],
                    "comments": int(issue.get("comments") or 0),
                    "html_url": issue["html_url"],
                    "created_at": _ts(issue["created_at"]),
                    "updated_at": _ts(issue["updated_at"]),
                    "closed_at": _ts(issue.get("closed_at")),
                    "merged_at": _ts((issue.get("pull_request") or {}).get("merged_at")),
                }
            )
            if is_pr:
                report.pull_requests += 1
            else:
                report.issues += 1
            if _is_bot(user):
                continue
            label = "PR" if is_pr else "Issue"
            documents.append(
                SourceDocument(
                    kind="github_pr" if is_pr else "github_issue",
                    external_id=f"{full_name}#{issue['number']}",
                    url=issue["html_url"],
                    title=f"{repo['name']} {label} #{issue['number']}: {issue.get('title') or ''}",
                    text=issue_text(issue, comments.get(issue["number"], [])),
                    author_id=author_id(user.get("login")),
                    author_name=user.get("login"),
                    repo=full_name,
                    created_at=_ts(issue["created_at"]),
                    upstream_version=issue["updated_at"],
                )
            )

        await self._upsert_rows(GhIssue, rows, ["repo_id", "number"])
        report.index.merge(await self._indexer.index(documents))

    async def _sync_commits(
        self, repo: dict[str, Any], since: datetime | None, report: SyncReport
    ) -> None:
        full_name = repo["full_name"]
        params: dict[str, Any] = {"sha": repo.get("default_branch") or "main"}
        if since:
            params["since"] = since.isoformat()
        try:
            commits = [c async for c in self.client.paginate(f"/repos/{full_name}/commits", params)]
        except GitHubError as exc:
            if exc.status == 409:  # empty repository
                return
            raise

        rows, documents = [], []
        for commit in commits:
            detail = commit.get("commit") or {}
            message = (detail.get("message") or "").strip()
            user = commit.get("author") or {}
            login = user.get("login")
            git_author = detail.get("author") or {}
            committed = _ts(git_author.get("date"))
            rows.append(
                {
                    "repo_id": repo["id"],
                    "sha": commit["sha"],
                    "author_login": login,
                    "author_name": git_author.get("name"),
                    "message_title": message.splitlines()[0] if message else "",
                    "html_url": commit["html_url"],
                    "committed_at": committed,
                }
            )
            report.commits += 1
            if _is_bot(user) or is_noise_commit(message):
                continue
            documents.append(
                SourceDocument(
                    kind="github_commit",
                    external_id=f"{full_name}@{commit['sha']}",
                    url=commit["html_url"],
                    title=f"{repo['name']} commit {commit['sha'][:7]}",
                    text=message,
                    author_id=author_id(login),
                    author_name=login or git_author.get("name"),
                    repo=full_name,
                    created_at=committed,
                    strategy="message",
                    upstream_version=commit["sha"],
                )
            )

        await self._upsert_rows(GhCommit, rows, ["repo_id", "sha"])
        report.index.merge(await self._indexer.index(documents))

    async def _sync_files(self, repo: dict[str, Any], report: SyncReport) -> None:
        full_name, branch = repo["full_name"], repo.get("default_branch") or "main"
        tree = await self.client.get_json(
            f"/repos/{full_name}/git/trees/{branch}", {"recursive": "1"}
        )
        if not tree:
            return
        if tree.get("truncated"):
            log.warning(
                "File tree of %s is truncated by GitHub; indexing what was listed", full_name
            )

        files = select_files(
            tree.get("tree", []),
            max_files=self._config.max_files_per_repo,
            max_bytes=self._config.max_file_kb * 1024,
            index_code=self._config.index_code,
        )
        report.files_checked += len(files)
        ids = {f.path: f"{full_name}:{f.path}" for f in files}
        known = await self._indexer.known_versions(FILE_KINDS, list(ids.values()))
        changed = [f for f in files if known.get(ids[f.path]) != f.sha]

        owner, name = full_name.split("/", 1)
        semaphore = asyncio.Semaphore(RAW_CONCURRENCY)

        async def fetch(path: str) -> str | None:
            async with semaphore:
                return await self.client.get_raw(owner, name, branch, path)

        for start in range(0, len(changed), 40):
            batch = changed[start : start + 40]
            texts = await asyncio.gather(*(fetch(f.path) for f in batch))
            documents = [
                SourceDocument(
                    kind=f.kind,
                    external_id=ids[f.path],
                    url=f"{repo['html_url']}/blob/{branch}/{f.path}",
                    title=f"{repo['name']}/{f.path}",
                    text=text,
                    repo=full_name,
                    created_at=_ts(repo.get("pushed_at")),
                    strategy=f.strategy,
                    path=f"{repo['name']}/{f.path}",
                    upstream_version=f.sha,
                )
                for f, text in zip(batch, texts, strict=True)
                if text and text.strip()
            ]
            report.index.merge(await self._indexer.index(documents))

        report.files_removed += await self._indexer.delete_missing(
            repo=full_name, kinds=FILE_KINDS, keep=set(ids.values())
        )

    async def _upsert_rows(
        self, model: type[GhIssue] | type[GhCommit], rows: list[dict[str, Any]], keys: list[str]
    ) -> None:
        if not rows:
            return
        async with self._sessions() as session, session.begin():
            for start in range(0, len(rows), 500):
                statement = insert(model).values(rows[start : start + 500])
                statement = statement.on_conflict_do_update(
                    index_elements=keys,
                    set_={c: statement.excluded[c] for c in rows[0] if c not in keys},
                )
                await session.execute(statement)

    async def repo_count(self) -> int:
        async with self._sessions() as session:
            return int(await session.scalar(select(func.count()).select_from(GhRepo)) or 0)
