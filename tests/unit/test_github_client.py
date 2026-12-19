from __future__ import annotations

import httpx
import pytest

from charon.integrations.github import (
    GitHubClient,
    GitHubRateLimitedError,
    ReadOnlyViolationError,
)
from charon.services.github_files import classify, select_files
from charon.services.github_sync import author_id, is_noise_commit, issue_text
from tests.fake_github import ORG, TREE, FakeGitHub


async def test_non_get_requests_are_blocked() -> None:
    client = GitHubClient("t", transport=httpx.MockTransport(lambda r: httpx.Response(201)))
    for method in ("POST", "PATCH", "PUT", "DELETE"):
        with pytest.raises(ReadOnlyViolationError):
            await client._http.request(method, "https://api.github.com/repos/x/y/issues")
    await client.aclose()


async def test_pagination_follows_link_header() -> None:
    pages = {
        "1": ([{"n": 1}, {"n": 2}], '<https://api.github.com/items?page=2>; rel="next"'),
        "2": ([{"n": 3}], ""),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body, link = pages[request.url.params.get("page", "1")]
        return httpx.Response(200, json=body, headers={"link": link})

    client = GitHubClient(None, transport=httpx.MockTransport(handler))
    assert [i["n"] async for i in client.paginate("/items")] == [1, 2, 3]
    await client.aclose()


async def test_primary_rate_limit_raises_with_reset_time() -> None:
    fake = FakeGitHub()
    fake.rate_limited = True
    client = GitHubClient("t", transport=fake.transport())
    with pytest.raises(GitHubRateLimitedError) as caught:
        await client.get_json(f"/repos/{ORG}/charon/languages")
    assert caught.value.reset_at.year == 2027
    await client.aclose()


async def test_etag_304_reuses_cached_body() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, json={"a": 1}, headers={"etag": '"v1"'})

    client = GitHubClient("t", transport=httpx.MockTransport(handler))
    assert await client.get_json("/thing") == {"a": 1}
    assert await client.get_json("/thing") == {"a": 1}
    assert calls == 2
    await client.aclose()


async def test_404_is_none_and_rate_recorded() -> None:
    client = GitHubClient("t", transport=FakeGitHub().transport())
    assert await client.get_json("/repos/nobody/nothing") is None
    assert client.rate.remaining == 4999
    await client.aclose()


async def test_token_is_sent_only_when_set() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json={})

    for token in ("secret", None):
        client = GitHubClient(token, transport=httpx.MockTransport(handler))
        await client.get_json("/x")
        await client.aclose()
    assert seen == ["Bearer secret", None]


# --- file selection -------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("README.md", "github_readme"),
        ("docs/setup.md", "github_doc"),
        ("CONTRIBUTING.md", "github_doc"),
        ("docs/notes.txt", "github_doc"),
        ("package.json", "github_file"),
        ("requirements.txt", "github_file"),
        ("src/app/page.tsx", "github_file"),
    ],
)
def test_files_indexed(path: str, kind: str) -> None:
    selected = classify(path, 100, max_bytes=10_000, index_code=True)
    assert selected is not None and selected.kind == kind


@pytest.mark.parametrize(
    "path",
    [
        "node_modules/react/index.js",
        "package-lock.json",
        "dist/bundle.js",
        "static/app.min.js",
        "logo.png",
        "notes.txt",
        "src/style.css",
        "public/index.html",
    ],
)
def test_files_skipped(path: str) -> None:
    assert classify(path, 100, max_bytes=10_000, index_code=True) is None


def test_size_and_code_switch() -> None:
    assert classify("src/a.py", 20_000, max_bytes=10_000, index_code=True) is None
    assert classify("src/a.py", 100, max_bytes=10_000, index_code=False) is None
    assert classify("README.md", 100, max_bytes=10_000, index_code=False) is not None


def test_select_files_orders_and_caps() -> None:
    files = select_files(TREE["tree"], max_files=3, max_bytes=10_000, index_code=True)  # type: ignore[arg-type]
    assert [f.path for f in files] == ["README.md", "docs/setup.md", "pyproject.toml"]
    assert files[0].sha == "r1"


# --- text helpers ---------------------------------------------------------------


def test_issue_text_includes_human_comments_only() -> None:
    issue = {"title": "Digest posts twice", "body": "Duplicated."}
    comments = [
        {"user": {"login": "likhith", "type": "User"}, "body": "Fixed in #4."},
        {"user": {"login": "ci[bot]", "type": "Bot"}, "body": "Coverage 90%"},
    ]
    text = issue_text(issue, comments)
    assert "Comment by likhith: Fixed in #4." in text
    assert "Coverage" not in text


@pytest.mark.parametrize(
    ("message", "noise"),
    [
        ("wip", True),
        ("Merge pull request #2 from org/branch", True),
        ("Merge branch 'main' into feat", True),
        ("feat(search): add hybrid retrieval", False),
    ],
)
def test_noise_commits(message: str, noise: bool) -> None:
    assert is_noise_commit(message) is noise


def test_github_author_ids_are_namespaced() -> None:
    assert author_id("Khushi-DN") == "gh:khushi-dn"
    assert author_id(None) is None


async def test_org_or_personal_account_endpoint() -> None:
    from unittest.mock import MagicMock

    from charon.services.github_sync import GitHubSync
    from charon.settings import GitHubConfig

    client = GitHubClient("t", transport=FakeGitHub().transport())
    org_sync = GitHubSync(client, MagicMock(), MagicMock(), org=ORG, config=GitHubConfig())
    user_sync = GitHubSync(client, MagicMock(), MagicMock(), org="solo-dev", config=GitHubConfig())
    assert (await org_sync._repos_endpoint())[0] == f"/orgs/{ORG}/repos"
    assert await user_sync._repos_endpoint() == ("/users/solo-dev/repos", {"type": "owner"})
    await client.aclose()
