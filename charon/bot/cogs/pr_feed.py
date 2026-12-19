"""PR notifications in Discord.

Two ways in, one way out:
- Polling (works anywhere): every few minutes, each active repo's recent PRs.
- Webhooks (needs a public URL): POST /webhooks/github queues a `pr.event` job.
Both go through PrFeedService.apply(), so a change is posted once. The first card
for a PR is posted to the feed channel; later events reply to it.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands
from sqlalchemy import select

from charon.bot import embeds
from charon.bot.channels import find_channel
from charon.bot.views import LinkButtons
from charon.db.models import GhRepo
from charon.jobs.scheduler import stop_quietly
from charon.services.pr_feed import JOB_KIND, PrEvent, PrFeedService

if TYPE_CHECKING:
    from charon.bot.client import CharonBot

log = logging.getLogger(__name__)
CHANNEL_KEYWORDS = ("pr-feed", "pull-request", "pr-updates", "github")
ACTIVE_DAYS = 60  # repos without a push in this long aren't polled


class PrFeed(commands.Cog):
    def __init__(self, bot: CharonBot) -> None:
        self.bot = bot
        config = bot.settings.server.pr_feed
        self.config = config
        self.service = PrFeedService(bot.sessions, events=config.events)
        self._found_channel_id: int | None = None

    @property
    def channel_id(self) -> int | None:
        return self.bot.settings.server.channels.pr_feed or self._found_channel_id

    async def cog_load(self) -> None:
        self.bot.jobs.register(JOB_KIND, self._run_job)
        if not self.config.enabled or self.bot.github is None:
            return
        # Without a token GitHub allows 60 requests/hour, so poll far less often.
        minutes = self.config.poll_minutes if self.bot.github.client.authenticated else 30
        self.bot.scheduler.add_job(
            stop_quietly(self.poll),
            "interval",
            minutes=max(1, minutes),
            id="pr-feed-poll",
            replace_existing=True,
            next_run_time=datetime.now(self.bot.scheduler.timezone) + timedelta(minutes=1),
        )

    async def cog_unload(self) -> None:
        if self.bot.scheduler.get_job("pr-feed-poll"):
            self.bot.scheduler.remove_job("pr-feed-poll")

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self.bot.settings.server.channels.pr_feed or self._found_channel_id:
            return
        guild = self.bot.get_guild(self.bot.settings.discord_guild_id)
        match = find_channel(guild, *CHANNEL_KEYWORDS)
        if match is not None:
            self._found_channel_id = match.id
            log.info("PR feed posts to #%s (set channels.pr_feed to choose another)", match.name)
            return
        log.info("No PR feed channel: set channels.pr_feed or create #pr-feed")

    # --- intake -------------------------------------------------------------------

    async def _repos(self) -> list[str]:
        cutoff = datetime.now(UTC) - timedelta(days=ACTIVE_DAYS)
        async with self.bot.sessions() as session:
            rows = await session.execute(
                select(GhRepo.name, GhRepo.full_name).where(
                    GhRepo.is_archived.is_(False), GhRepo.pushed_at >= cutoff
                )
            )
        wanted = {r.lower() for r in self.config.repos}
        return [full for name, full in rows if not wanted or name.lower() in wanted]

    async def poll(self) -> None:
        if self.channel_id is None or self.bot.github is None:
            return
        try:
            events = await self.service.poll(self.bot.github.client, await self._repos())
        except Exception as exc:
            log.exception("PR feed poll failed")
            await self.bot.alerts.notify(
                "pr-feed", "PR feed check failed", f"{type(exc).__name__}: {str(exc)[:400]}"
            )
            return
        for event in events:
            await self.post(event)

    async def _run_job(self, payload: dict[str, Any]) -> None:
        """A webhook delivery, queued by the API."""
        await self.bot.wait_until_ready()
        event = await self.service.apply(
            payload["repo"], payload["pr"], hint=payload.get("action"), actor=payload.get("actor")
        )
        if event is not None:
            await self.post(event)

    # --- output -------------------------------------------------------------------

    async def post(self, event: PrEvent) -> None:
        if self.channel_id is None:
            return
        channel = self.bot.get_channel(self.channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            log.warning("PR feed channel %s isn't available", self.channel_id)
            return
        buttons = LinkButtons(
            [("Open pull request", event.url), ("Files changed", f"{event.url}/files")]
        )
        reply_to = event.reply_to
        if reply_to and reply_to[0] == self.channel_id:
            reference = discord.MessageReference(
                message_id=reply_to[1], channel_id=reply_to[0], fail_if_not_exists=False
            )
            await channel.send(
                embed=embeds.pr_card(event, compact=True), reference=reference, mention_author=False
            )
            return
        message = await channel.send(embed=embeds.pr_card(event), view=buttons)
        await self.service.record_post(event.repo, event.number, message.channel.id, message.id)


async def setup(bot: CharonBot) -> None:
    await bot.add_cog(PrFeed(bot))
