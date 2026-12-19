"""Scheduler for recurring work (GitHub sync, weekly digest).

Recurring jobs are re-registered on every start, so in-memory storage is fine for
them. One-off work that must survive a restart goes in the Postgres job queue
(added with the first feature that needs it), never here.
"""

from __future__ import annotations

from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler


def create_scheduler(tz: ZoneInfo) -> AsyncIOScheduler:
    return AsyncIOScheduler(
        timezone=tz,
        job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 300},
    )
