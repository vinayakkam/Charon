"""/digest on demand, and the weekly digest posted on its own.

The weekly post covers the previous Monday to Sunday. Its week is claimed in the
database before posting, so it's posted once even across restarts; if Charon was
offline at the scheduled time, it catches up when it starts.
"""

from __future__ import annotations

import asyncio
import io
import logging
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from charon.bot import embeds
from charon.bot.channels import find_channel
from charon.jobs.scheduler import stop_quietly
from charon.services.digest import DigestReport, DigestService, rolling_bounds, week_bounds

if TYPE_CHECKING:
    from charon.bot.client import CharonBot

log = logging.getLogger(__name__)
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


class Digest(commands.Cog):
    def __init__(self, bot: CharonBot) -> None:
        self.bot = bot
        self.config = bot.settings.server.digest
        self._found_channel_id: int | None = None
        self._caught_up = False

    def _service(self) -> DigestService:
        return DigestService(
            self.bot.sessions,
            chat=self.bot.chat,
            tz=self.bot.settings.tz,
            indexed_channel_ids=self.bot.channels.ids,
        )

    @property
    def channel_id(self) -> int | None:
        channels = self.bot.settings.server.channels
        return channels.digest or channels.output or self._found_channel_id

    async def cog_load(self) -> None:
        if not self.config.enabled:
            return
        self.bot.scheduler.add_job(
            stop_quietly(self.post_weekly),
            "cron",
            day_of_week=self.config.weekday[:3],
            hour=self.config.hour,
            minute=0,
            id="weekly-digest",
            replace_existing=True,
        )

    async def cog_unload(self) -> None:
        if self.bot.scheduler.get_job("weekly-digest"):
            self.bot.scheduler.remove_job("weekly-digest")

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._caught_up:
            return
        self._caught_up = True
        guild = self.bot.get_guild(self.bot.settings.discord_guild_id)
        if self.channel_id is None and guild is not None:
            match = find_channel(guild, "digest")
            if match is not None:
                self._found_channel_id = match.id
        if self.config.enabled and self._scheduled_time_passed(datetime.now(self.bot.settings.tz)):
            await self.post_weekly()  # claims the week, so this is a no-op once posted

    def _scheduled_time_passed(self, now: datetime) -> bool:
        """Has this week's scheduled post time already gone by?"""
        monday = now.date() - timedelta(days=now.weekday())
        scheduled_day = monday + timedelta(days=WEEKDAYS.index(self.config.weekday))
        scheduled = datetime.combine(scheduled_day, time(self.config.hour), now.tzinfo)
        return now >= scheduled

    # --- rendering ------------------------------------------------------------------

    async def _send(
        self,
        destination: discord.abc.Messageable | discord.Webhook,
        report: DigestReport,
        *,
        weekly: bool,
        context: str,
    ) -> discord.Message | None:
        from charon.bot.banner import render_digest_chart

        title = embeds.digest_range(report, self.bot.settings.tz)
        chart: bytes | None = None
        if not report.quiet:
            try:
                chart = await asyncio.to_thread(render_digest_chart, report, title=title)
            except Exception:
                log.exception("Digest chart failed; sending the digest without it")
        embed = embeds.digest(
            report,
            title=title,
            weekly=weekly,
            context=context,
            now=discord.utils.utcnow(),
            icon_url=self.bot.avatar_url,
            has_chart=chart is not None,
        )
        files = (
            [discord.File(io.BytesIO(chart), filename=embeds.DIGEST_CHART_FILENAME)]
            if chart is not None
            else []
        )
        if isinstance(destination, discord.Webhook):  # an interaction follow-up
            return await destination.send(embed=embed, files=files, wait=True)
        return await destination.send(embed=embed, files=files)

    # --- weekly ---------------------------------------------------------------------

    async def post_weekly(self) -> None:
        if self.channel_id is None:
            log.info("Weekly digest skipped: set channels.digest or create #digest")
            return
        channel = self.bot.get_channel(self.channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            log.warning("Digest channel %s isn't available", self.channel_id)
            return
        tz = self.bot.settings.tz
        start, end = week_bounds(datetime.now(tz).date(), tz)
        week_start: date = start.date()
        service = self._service()
        if not await service.claim_week(week_start):
            return  # already posted
        try:
            report = await service.build(start, end)
            iso = week_start.isocalendar()
            message = await self._send(
                channel, report, weekly=True, context=f"Week {iso.week}, {iso.year}"
            )
        except Exception as exc:
            await service.release_week(week_start)  # let the next attempt post it
            log.exception("Weekly digest failed")
            await self.bot.alerts.notify(
                "weekly-digest",
                "Weekly digest failed",
                f"{type(exc).__name__}: {str(exc)[:400]}\nIt will be retried on the next start.",
            )
            return
        if message is not None:
            await service.record_week(week_start, message.channel.id, message.id)
            log.info("Posted the weekly digest for the week of %s", week_start)

    # --- /digest ---------------------------------------------------------------------

    @app_commands.command(name="digest", description="What happened across DevNation lately.")
    @app_commands.describe(days="How many days back (1-30, default 7)")
    @app_commands.guild_only()
    @app_commands.checks.cooldown(2, 60.0, key=lambda i: i.user.id)  # builds query and AI calls
    async def digest(
        self, interaction: discord.Interaction, days: app_commands.Range[int, 1, 30] = 7
    ) -> None:
        await interaction.response.defer(thinking=True)
        tz = self.bot.settings.tz
        start, end = rolling_bounds(discord.utils.utcnow(), days, tz)
        report = await self._service().build(start, end)
        window = "Today" if days == 1 else f"Last {days} days"
        await self._send(
            interaction.followup,
            report,
            weekly=False,
            context=f"{window} · Asked by {interaction.user.display_name}",
        )


async def setup(bot: CharonBot) -> None:
    await bot.add_cog(Digest(bot))
