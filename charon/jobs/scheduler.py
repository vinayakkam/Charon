"""Scheduler for recurring work (GitHub sync, weekly digest).

Recurring jobs are re-registered on every start, so in-memory storage is fine for
them. One-off work that must survive a restart goes in the Postgres job queue
(added with the first feature that needs it), never here.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler


def create_scheduler(tz: ZoneInfo) -> AsyncIOScheduler:
    return AsyncIOScheduler(
        timezone=tz,
        job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 300},
    )


log = logging.getLogger(__name__)


def stop_quietly(job: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
    """Wrap a scheduled coroutine so shutting down mid-run logs one line instead of a
    cancellation traceback. The work resumes on the next run (every job is resumable)."""

    @functools.wraps(job)
    async def wrapper() -> None:
        try:
            await job()
        except asyncio.CancelledError:
            log.info("%s stopped by shutdown; it resumes on the next run", job.__qualname__)

    return wrapper
