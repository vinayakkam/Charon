"""Charon entry point: `uv run python main.py`.

Runs the Discord bot, the HTTP API and the scheduler on one asyncio loop.
Ctrl+C (or SIGTERM on Linux) shuts all three down cleanly.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys
from collections.abc import Iterator

import discord
import uvicorn
from sqlalchemy.exc import DBAPIError, OperationalError

from charon import __version__
from charon.api.app import create_app
from charon.bot.client import CharonBot
from charon.db.session import (
    SchemaError,
    create_engine,
    create_sessionmaker,
    ensure_schema_current,
    ensure_vector_dimensions,
)
from charon.integrations.github import GitHubClient
from charon.integrations.ratelimit import RequestPacer
from charon.jobs.queue import JobQueue, JobWorker
from charon.jobs.scheduler import create_scheduler
from charon.jobs.tasks import register_github_jobs
from charon.logging_setup import configure_logging
from charon.services import embedding_guard
from charon.services.ai import build_chat, build_transcriber, close_chat, close_transcriber
from charon.services.github_sync import GitHubSync
from charon.services.pr_feed import JOB_KIND as PR_JOB
from charon.services.pr_feed import PrFeedService
from charon.services.search import build_search
from charon.settings import Settings, SettingsError, load_settings

log = logging.getLogger("charon")


class _ApiServer(uvicorn.Server):
    """Uvicorn without its own signal handlers; main() owns shutdown for all services."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


async def run(settings: Settings) -> int:
    engine = create_engine(settings.database_url)
    try:
        revision = await ensure_schema_current(engine)
        await ensure_vector_dimensions(engine, settings.embedding_dimensions)
    except SchemaError as exc:
        log.error("%s", exc)
        await engine.dispose()
        return 1
    except (OSError, OperationalError, DBAPIError) as exc:
        log.error(
            "Can't reach the database (%s). Is it running? Local: docker compose up -d db",
            type(exc).__name__,
        )
        await engine.dispose()
        return 1
    log.info("Database ready at revision %s", revision)
    try:
        embedding_model = await embedding_guard.check(create_sessionmaker(engine), settings)
    except embedding_guard.EmbeddingMismatchError as exc:
        log.error("%s", exc)
        await engine.dispose()
        return 1
    log.info("Search index model: %s", embedding_model)

    scheduler = create_scheduler(settings.tz)
    scheduler.start()

    sessions = create_sessionmaker(engine)
    # One pacer: chat and embeddings share the same Gemini project quota.
    pacer = RequestPacer(settings.ai_requests_per_minute)
    search = build_search(settings, sessions, pacer=pacer)
    chat = build_chat(settings, pacer)
    meeting_chat = build_chat(settings, pacer, settings.meeting_chat_chain)
    if chat is None:
        log.warning("No chat provider key set for CHAT_PROVIDERS; answers and summaries are off")
    else:
        log.info(
            "Answers: %s · Meetings: %s", chat.chain, meeting_chat.chain if meeting_chat else "off"
        )
    if search is None:
        log.warning("GEMINI_API_KEY is not set; search features are off")

    token = settings.github_token.get_secret_value() if settings.github_token else None
    github_client = GitHubClient(token)
    github: GitHubSync | None = None
    if search is not None:
        github = GitHubSync(
            github_client,
            sessions,
            search.indexer,
            org=settings.github_org,
            config=settings.server.github,
        )
        register_github_jobs(scheduler, github)
        if token is None:
            log.warning(
                "GITHUB_TOKEN is not set: GitHub allows 60 requests/hour, so indexing "
                "%s will be slow. Add a read-only token to .env.",
                settings.github_org,
            )

    transcriber = build_transcriber(settings)
    jobs = JobWorker(JobQueue(sessions))

    async def enqueue_pr(payload: dict[str, object]) -> None:
        await jobs.queue.enqueue(PR_JOB, payload)
        jobs.poke()

    bot = CharonBot(settings, engine, sessions, scheduler, search, github, chat)
    bot.jobs = jobs
    bot.transcriber = transcriber
    bot.meeting_chat = meeting_chat
    api = _ApiServer(
        uvicorn.Config(
            create_app(
                engine,
                webhook_secret=settings.github_webhook_secret.get_secret_value()
                if settings.github_webhook_secret
                else None,
                enqueue_pr=enqueue_pr,
                first_delivery=PrFeedService(sessions).first_delivery,
            ),
            host=settings.http_host,
            port=settings.http_port,
            log_config=None,  # use our logging setup
            access_log=False,
        )
    )

    stop = asyncio.Event()
    if sys.platform != "win32":
        # Windows has no add_signal_handler; Ctrl+C there cancels run() via asyncio.run.
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)

    jobs.start()  # handlers are registered by cogs; they wait for the bot to be ready
    bot_task = asyncio.create_task(bot.start(settings.discord_token.get_secret_value()), name="bot")
    api_task = asyncio.create_task(api.serve(), name="api")
    stop_task = asyncio.create_task(stop.wait(), name="stop")
    exit_code = 0

    try:
        done, _ = await asyncio.wait(
            {bot_task, api_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            if task is stop_task or task.cancelled():
                continue
            error = task.exception()
            if isinstance(error, discord.LoginFailure):
                log.error("Discord rejected DISCORD_TOKEN. Reset it in the Developer Portal.")
                exit_code = 1
            elif isinstance(error, discord.PrivilegedIntentsRequired):
                log.error(
                    "Enable Message Content and Server Members intents: "
                    "Developer Portal -> Bot -> Privileged Gateway Intents."
                )
                exit_code = 1
            elif error is not None:
                log.error("%s stopped with an error", task.get_name(), exc_info=error)
                exit_code = 1
            else:
                log.warning("%s stopped unexpectedly", task.get_name())
                exit_code = 1
    finally:
        log.info("Shutting down")
        stop_task.cancel()
        await jobs.stop()
        if scheduler.running:
            scheduler.shutdown(wait=False)
        if not bot.is_closed():
            await bot.close()
        api.should_exit = True
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await asyncio.wait_for(api_task, timeout=10)
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await bot_task
        await github_client.aclose()
        await close_chat(chat)
        await close_chat(meeting_chat)
        await close_transcriber(transcriber)
        await engine.dispose()
        log.info("Stopped")

    return exit_code


def main() -> int:
    try:
        settings = load_settings()
    except SettingsError as exc:
        print(exc, file=sys.stderr)
        return 2

    configure_logging(settings.log_level, json_output=settings.is_production)
    log.info("Charon v%s starting (%s)", __version__, settings.env)

    try:
        return asyncio.run(run(settings))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
