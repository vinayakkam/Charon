"""Client-side request pacing and retry with backoff, shared by AI clients."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable


class RequestPacer:
    """Spaces requests evenly so we stay under a requests-per-minute limit.

    Even spacing (rather than bursting then waiting) keeps a long indexing run from
    tripping the provider's per-minute limit at the start of every minute.
    """

    def __init__(self, requests_per_minute: int, *, clock: Callable[[], float] = time.monotonic):
        if requests_per_minute <= 0:
            raise ValueError("requests_per_minute must be positive")
        self.interval = 60.0 / requests_per_minute
        self._clock = clock
        self._next_at = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            now = self._clock()
            delay = self._next_at - now
            if delay > 0:
                await asyncio.sleep(delay)
                now = self._clock()
            self._next_at = max(now, self._next_at) + self.interval


def backoff_seconds(attempt: int, *, base: float = 2.0, cap: float = 60.0) -> float:
    """Exponential backoff with full jitter: attempt 0 → up to 2s, 1 → 4s, … capped."""
    return random.uniform(0, min(cap, base * (2**attempt)))  # noqa: S311 - not crypto


async def with_retries[T](
    call: Callable[[], Awaitable[T]],
    *,
    is_retryable: Callable[[BaseException], bool],
    max_retries: int,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    delay_for: Callable[[BaseException, int], float | None] | None = None,
) -> T:
    """Retry `call`. `delay_for` may return the provider's own wait (e.g. retry-after);
    None falls back to exponential backoff."""
    attempt = 0
    while True:
        try:
            return await call()
        except Exception as exc:
            if attempt >= max_retries or not is_retryable(exc):
                raise
            wait = delay_for(exc, attempt) if delay_for else None
            await sleep(backoff_seconds(attempt) if wait is None else wait)
            attempt += 1
