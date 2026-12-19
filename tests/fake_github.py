"""A tiny fake GitHub for tests: an httpx MockTransport serving canned responses."""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

import httpx

ORG = "test-org"
REPO = {
    "id": 9001,
    "name": "charon",
    "full_name": f"{ORG}/charon",
    "html_url": f"https://github.com/{ORG}/charon",
    "description": "Discord bot",
    "default_branch": "main",
    "fork": False,
    "archived": False,
    "private": False,
    "stargazers_count": 3,
    "created_at": "2026-11-01T00:00:00Z",
    "pushed_at": "2026-12-18T10:00:00Z",
}
FORK = {**REPO, "id": 9002, "name": "forked", "full_name": f"{ORG}/forked", "fork": True}

USER = {"login": "Khushi-DN", "type": "User"}
BOT = {"login": "dependabot[bot]", "type": "Bot"}

ISSUES = [
    {
        "number": 1, "title": "Digest posts twice", "body": "Weekly digest duplicated on Monday.",
        "state": "closed", "user": USER, "labels": [{"name": "bug"}], "comments": 1,
        "html_url": f"{REPO['html_url']}/issues/1", "created_at": "2026-12-01T09:00:00Z",
        "updated_at": "2026-12-02T09:00:00Z", "closed_at": "2026-12-02T09:00:00Z",
    },
    {
        "number": 2, "title": "Add hybrid retrieval", "body": "Vector plus full-text with RRF.",
        "state": "closed", "user": USER, "labels": [], "comments": 0,
        "html_url": f"{REPO['html_url']}/pull/2", "created_at": "2026-12-05T09:00:00Z",
        "updated_at": "2026-12-06T09:00:00Z", "closed_at": "2026-12-06T09:00:00Z",
        "pull_request": {"merged_at": "2026-12-06T09:00:00Z"},
    },
    {
        "number": 3, "title": "Bump httpx", "body": "Automated.", "state": "open", "user": BOT,
        "labels": [], "comments": 0, "html_url": f"{REPO['html_url']}/pull/3",
        "created_at": "2026-12-07T09:00:00Z", "updated_at": "2026-12-07T09:00:00Z",
        "closed_at": None, "pull_request": {"merged_at": None},
    },
]  # fmt: skip
COMMENTS = [
    {
        "issue_url": f"https://api.github.com/repos/{ORG}/charon/issues/1",
        "user": {"login": "likhith", "type": "User"},
        "body": "Fixed by storing the posted week in the digests table.",
    }
]


def _commit(sha: str, message: str, user: dict[str, Any] | None = USER) -> dict[str, Any]:
    return {
        "sha": sha,
        "html_url": f"{REPO['html_url']}/commit/{sha}",
        "author": user,
        "commit": {
            "message": message,
            "author": {"name": "Khushi", "date": "2026-12-06T09:00:00Z"},
        },
    }


COMMITS = [
    _commit("a" * 40, "feat(search): add hybrid retrieval with RRF merge"),
    _commit("b" * 40, "Merge pull request #2 from test-org/hybrid"),
    _commit("c" * 40, "wip"),
    _commit("d" * 40, "chore(deps): bump httpx to 0.28", BOT),
]
TREE = {
    "truncated": False,
    "tree": [
        {"path": "README.md", "type": "blob", "sha": "r1", "size": 120},
        {"path": "docs/setup.md", "type": "blob", "sha": "d1", "size": 80},
        {"path": "pyproject.toml", "type": "blob", "sha": "p1", "size": 60},
        {"path": "charon/main.py", "type": "blob", "sha": "m1", "size": 50},
        {"path": "node_modules/x/index.js", "type": "blob", "sha": "n1", "size": 10},
        {"path": "uv.lock", "type": "blob", "sha": "l1", "size": 10},
        {"path": "charon", "type": "tree", "sha": "t1"},
    ],
}
RAW = {
    "README.md": "# Charon\nDevNation's Discord bot.\n\n## Setup\nRun docker compose up.",
    "docs/setup.md": "Set DISCORD_TOKEN and GEMINI_API_KEY in .env.",
    "pyproject.toml": '[project]\nname = "charon"\ndependencies = ["discord.py"]',
    "charon/main.py": "def main():\n    return 0\n",
}


class FakeGitHub:
    """Serves the canned org. `requests` counts paths so tests can assert on calls."""

    def __init__(self) -> None:
        self.requests: Counter[str] = Counter()
        self.params: dict[str, dict[str, str]] = {}
        self.raw = dict(RAW)
        self.tree = json.loads(json.dumps(TREE))
        self.rate_limited = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests[f"{request.url.host}{path}"] += 1
        self.params[path] = dict(request.url.params)
        headers = {"x-ratelimit-limit": "5000", "x-ratelimit-remaining": "4999",
                   "x-ratelimit-reset": "1800000000"}  # fmt: skip

        if self.rate_limited:
            headers["x-ratelimit-remaining"] = "0"
            return httpx.Response(403, headers=headers, text="API rate limit exceeded")

        if request.url.host == "raw.githubusercontent.com":
            file_path = path.split("/main/", 1)[1]
            body = self.raw.get(file_path)
            return httpx.Response(200 if body else 404, text=body or "")

        routes: dict[str, Any] = {
            f"/orgs/{ORG}": {"login": ORG, "type": "Organization"},
            f"/orgs/{ORG}/repos": [REPO, FORK],
            "/users/solo-dev/repos": [{**REPO, "full_name": "solo-dev/charon"}],
            f"/repos/{ORG}/charon/languages": {"Python": 1200},
            f"/repos/{ORG}/charon/issues": ISSUES,
            f"/repos/{ORG}/charon/issues/comments": COMMENTS,
            f"/repos/{ORG}/charon/issues/1/comments": COMMENTS,
            f"/repos/{ORG}/charon/commits": COMMITS,
            f"/repos/{ORG}/charon/git/trees/main": self.tree,
        }
        if path not in routes:
            return httpx.Response(404, headers=headers, json={"message": "Not Found"})
        return httpx.Response(200, headers=headers, json=routes[path])

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)
