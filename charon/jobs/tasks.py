"""Recurring jobs. Registered on every start (see scheduler.py for why that's fine)."""

from __future__ import annotations

from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from charon.jobs.scheduler import stop_quietly
from charon.services.github_sync import GitHubSync

GITHUB_INTERVAL_MINUTES = 30
GITHUB_FULL_HOUR = 3  # 03:00 in the configured timezone, when the server is quiet


def register_github_jobs(scheduler: AsyncIOScheduler, sync: GitHubSync) -> None:
    @stop_quietly
    async def incremental() -> None:
        await sync.run(full=False)

    @stop_quietly
    async def full() -> None:
        await sync.run(full=True)

    first_run = datetime.now(scheduler.timezone) + timedelta(minutes=1)
    scheduler.add_job(
        incremental,
        "interval",
        minutes=GITHUB_INTERVAL_MINUTES,
        next_run_time=first_run,
        id="github-incremental",
        replace_existing=True,
    )
    scheduler.add_job(
        full, "cron", hour=GITHUB_FULL_HOUR, minute=0, id="github-full", replace_existing=True
    )
