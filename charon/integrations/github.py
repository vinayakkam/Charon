"""Read-only GitHub REST client.

Charon never writes to GitHub. This client enforces it in code: every request goes
through an httpx event hook that rejects any method other than GET, so even a future
mistake can't create an issue or push a comment.

Rate limits follow GitHub's guidance: stop when `x-ratelimit-remaining` hits 0 until
`x-ratelimit-reset`; honour `retry-after` on secondary limits. Conditional requests
(ETag) are used so unchanged endpoints return 304, which with a token does not count
against the limit.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

log = logging.getLogger(__name__)

API = "https://api.github.com"
RAW = "https://raw.githubusercontent.com"
_NEXT = re.compile(r'<([^>]+)>;\s*rel="next"')
MAX_RETRY_AFTER = 120  # wait inline up to this long; longer limits stop the run


class ReadOnlyViolationError(RuntimeError):
    """Something tried to send a non-GET request to GitHub."""


class GitHubRateLimitedError(RuntimeError):
    def __init__(self, reset_at: datetime) -> None:
        super().__init__(f"GitHub rate limit reached; resets at {reset_at.isoformat()}")
        self.reset_at = reset_at


class GitHubError(RuntimeError):
    def __init__(self, status: int, url: str) -> None:
        super().__init__(f"GitHub returned {status} for {url}")
        self.status = status


@dataclass
class RateState:
    limit: int | None = None
    remaining: int | None = None
    reset_at: datetime | None = None


async def _only_get(request: httpx.Request) -> None:
    if request.method != "GET":
        raise ReadOnlyViolationError(f"Blocked {request.method} {request.url}: Charon is read-only")


class GitHubClient:
    def __init__(
        self,
        token: str | None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 30.0,
    ) -> None:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "charon-devnation-bot",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.authenticated = token is not None
        self._http = httpx.AsyncClient(
            headers=headers,
            timeout=timeout,
            transport=transport,
            event_hooks={"request": [_only_get]},
            follow_redirects=True,
        )
        self._etags: dict[str, tuple[str, Any]] = {}
        self.rate = RateState()

    async def aclose(self) -> None:
        await self._http.aclose()

    def _record_rate(self, response: httpx.Response) -> None:
        headers = response.headers
        if "x-ratelimit-remaining" in headers:
            self.rate.limit = int(headers.get("x-ratelimit-limit", 0))
            self.rate.remaining = int(headers["x-ratelimit-remaining"])
            self.rate.reset_at = datetime.fromtimestamp(
                int(headers.get("x-ratelimit-reset", 0)), UTC
            )

    async def _send(
        self, url: str, params: dict[str, Any] | None, accept: str | None
    ) -> httpx.Response:
        headers: dict[str, str] = {}
        if accept:
            headers["Accept"] = accept
        cached = self._etags.get(url) if params is None else None
        if cached:
            headers["If-None-Match"] = cached[0]

        for attempt in range(4):
            response = await self._http.get(url, params=params, headers=headers)
            self._record_rate(response)
            if response.status_code not in (403, 429):
                return response
            if self.rate.remaining == 0 and self.rate.reset_at:
                raise GitHubRateLimitedError(self.rate.reset_at)
            if response.status_code == 403 and "rate limit" not in response.text.lower():
                return response  # a real permission error; the caller reports it
            # Secondary limit: honour retry-after, else back off from one minute.
            wait = int(response.headers.get("retry-after") or 60 * (2**attempt))
            if wait > MAX_RETRY_AFTER:
                raise GitHubRateLimitedError(datetime.now(UTC) + timedelta(seconds=wait))
            log.warning("GitHub secondary rate limit; waiting %ds", wait)
            await asyncio.sleep(wait)
        raise GitHubRateLimitedError(datetime.now(UTC) + timedelta(minutes=5))

    async def get_json(self, path_or_url: str, params: dict[str, Any] | None = None) -> Any:
        url = path_or_url if path_or_url.startswith("http") else f"{API}{path_or_url}"
        response = await self._send(url, params, None)
        if response.status_code == 304 and url in self._etags:
            return self._etags[url][1]
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise GitHubError(response.status_code, url)
        data = response.json()
        etag = response.headers.get("etag")
        if etag and params is None:
            self._etags[url] = (etag, data)
        return data

    async def paginate(
        self, path: str, params: dict[str, Any] | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        url: str | None = f"{API}{path}"
        query: dict[str, Any] | None = {"per_page": 100, **(params or {})}
        while url:
            response = await self._send(url, query, None)
            if response.status_code == 404:
                return
            if response.status_code >= 400:
                raise GitHubError(response.status_code, url)
            for item in response.json():
                yield item
            match = _NEXT.search(response.headers.get("link", ""))
            url, query = (match.group(1), None) if match else (None, None)

    async def get_raw(self, owner: str, repo: str, ref: str, path: str) -> str | None:
        """File contents from raw.githubusercontent.com (doesn't use the API quota)."""
        url = f"{RAW}/{owner}/{repo}/{ref}/{path}"
        response = await self._http.get(url)
        if response.status_code != 200:
            return None
        try:
            return response.content.decode("utf-8")
        except UnicodeDecodeError:
            return None  # binary file

    async def rate_limit(self) -> RateState:
        data = await self.get_json("/rate_limit")
        if data:
            core = data["resources"]["core"]
            self.rate = RateState(
                limit=core["limit"],
                remaining=core["remaining"],
                reset_at=datetime.fromtimestamp(core["reset"], UTC),
            )
        return self.rate
