"""Durable job queue in Postgres.

Work that must survive a restart (processing an uploaded meeting) is a row in
`jobs`. A worker claims one job at a time with `FOR UPDATE SKIP LOCKED`, so two
workers never run the same job. A claimed job carries a lock deadline; if the
process dies mid-job, the lock expires and the job is picked up again. Failures
retry with backoff up to `max_attempts`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import Job

log = logging.getLogger(__name__)

Handler = Callable[[dict[str, Any]], Awaitable[None]]
LOCK_MINUTES = 30  # longer than any job should take (an hour of audio ≈ a few minutes)
POLL_SECONDS = 5.0


class PermanentJobError(RuntimeError):
    """Retrying won't help (bad input). The job fails immediately."""


@dataclass(frozen=True)
class ClaimedJob:
    id: int
    kind: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int


class JobQueue:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def enqueue(self, kind: str, payload: dict[str, Any], *, max_attempts: int = 3) -> int:
        async with self._sessions() as session, session.begin():
            job = Job(kind=kind, payload=payload, max_attempts=max_attempts)
            session.add(job)
            await session.flush()
            return job.id

    async def claim(self, kinds: list[str]) -> ClaimedJob | None:
        async with self._sessions() as session, session.begin():
            row = (
                await session.execute(
                    text(
                        """
                        UPDATE jobs SET status = 'running', attempts = attempts + 1,
                               locked_until = now() + make_interval(mins => :lock)
                        WHERE id = (
                            SELECT id FROM jobs
                            WHERE kind = ANY(:kinds) AND run_at <= now() AND (
                                status = 'queued'
                                OR (status = 'running' AND locked_until < now())
                            )
                            ORDER BY run_at
                            FOR UPDATE SKIP LOCKED
                            LIMIT 1
                        )
                        RETURNING id, kind, payload, attempts, max_attempts
                        """
                    ),
                    {"kinds": kinds, "lock": LOCK_MINUTES},
                )
            ).first()
        if row is None:
            return None
        return ClaimedJob(row.id, row.kind, dict(row.payload), row.attempts, row.max_attempts)

    async def complete(self, job_id: int) -> None:
        async with self._sessions() as session, session.begin():
            await session.execute(
                update(Job)
                .where(Job.id == job_id)
                .values(status="done", finished_at=datetime.now(UTC), locked_until=None)
            )

    async def fail(self, job: ClaimedJob, error: str, *, permanent: bool = False) -> bool:
        """Record a failure. True if the job will be retried."""
        retry = not permanent and job.attempts < job.max_attempts
        values: dict[str, Any] = {"last_error": error[:2000], "locked_until": None}
        if retry:
            delay = timedelta(minutes=2 ** (job.attempts - 1))  # 1, 2, 4 minutes
            values |= {"status": "queued", "run_at": datetime.now(UTC) + delay}
        else:
            values |= {"status": "failed", "finished_at": datetime.now(UTC)}
        async with self._sessions() as session, session.begin():
            await session.execute(update(Job).where(Job.id == job.id).values(**values))
        return retry

    async def get(self, job_id: int) -> Job | None:
        async with self._sessions() as session:
            return await session.get(Job, job_id)

    async def pending_count(self) -> int:
        async with self._sessions() as session:
            rows = await session.scalars(
                select(Job.id).where(Job.status.in_(["queued", "running"]))
            )
            return len(list(rows))


class JobWorker:
    """Runs registered handlers for queued jobs, one at a time, until stopped."""

    def __init__(self, queue: JobQueue, *, poll_seconds: float = POLL_SECONDS) -> None:
        self.queue = queue
        self._handlers: dict[str, Handler] = {}
        self._failure_hooks: dict[str, Callable[[dict[str, Any], str], Awaitable[None]]] = {}
        self._poll = poll_seconds
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        # Called for any job that gives up (after its own hook); used for admin alerts.
        self.on_any_final_failure: Callable[[str, str], Awaitable[None]] | None = None

    def register(
        self,
        kind: str,
        handler: Handler,
        *,
        on_final_failure: Callable[[dict[str, Any], str], Awaitable[None]] | None = None,
    ) -> None:
        self._handlers[kind] = handler
        if on_final_failure:
            self._failure_hooks[kind] = on_final_failure

    def poke(self) -> None:
        """Check for work now instead of at the next poll."""
        self._wake.set()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="job-worker")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def run_once(self) -> bool:
        """Run one due job if there is one. True if a job ran."""
        if not self._handlers:
            return False
        job = await self.queue.claim(list(self._handlers))
        if job is None:
            return False
        try:
            await self._handlers[job.kind](job.payload)
        except asyncio.CancelledError:
            raise  # shutting down: the lock expires and the job runs again later
        except Exception as exc:
            permanent = isinstance(exc, PermanentJobError)
            message = f"{type(exc).__name__}: {exc}"
            retry = await self.queue.fail(job, message, permanent=permanent)
            log.warning("Job %s (%s) failed%s: %s", job.id, job.kind,
                        "; will retry" if retry else "", message)  # fmt: skip
            hook = self._failure_hooks.get(job.kind)
            if not retry and hook:
                try:
                    await hook(job.payload, message)
                except Exception:
                    log.exception("Failure hook for job %s raised", job.id)
            if not retry and self.on_any_final_failure is not None:
                try:
                    await self.on_any_final_failure(job.kind, message)
                except Exception:
                    log.exception("Final-failure listener for job %s raised", job.id)
        else:
            await self.queue.complete(job.id)
        return True

    async def _loop(self) -> None:
        while True:
            try:
                ran = await self.run_once()
            except Exception:
                log.exception("Job worker error")
                ran = False
            if ran:
                continue  # drain the queue before sleeping
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=self._poll)
