"""/admin: server-admin tools. Hidden from members by default (Manage Server)."""

from __future__ import annotations

import asyncio
import logging
import math
from typing import TYPE_CHECKING, Literal

import discord
from discord import app_commands
from discord.ext import commands

from charon import __version__
from charon.bot import embeds
from charon.bot.cogs.help import leaf_commands
from charon.bot.cogs.indexing import Indexing, channel_problem
from charon.bot.views import ConfirmView, Paginator
from charon.db.session import alembic_head, check_db
from charon.services.search import index_counts
from charon.services.status import StatusReport

if TYPE_CHECKING:
    from charon.bot.client import CharonBot

log = logging.getLogger(__name__)


@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
class Admin(commands.GroupCog, group_name="admin", group_description="Charon admin tools"):
    def __init__(self, bot: CharonBot) -> None:
        self.bot = bot
        super().__init__()

    async def collect_status(self, guild_name: str) -> StatusReport:
        settings = self.bot.settings
        db, expected = await asyncio.gather(
            check_db(self.bot.engine), asyncio.to_thread(alembic_head)
        )
        sources, chunks = await index_counts(self.bot.sessions) if db.ok else (0, 0)
        github = self.bot.github
        github_repos = await github.repo_count() if github and db.ok else 0
        latency = self.bot.latency
        return StatusReport(
            version=__version__,
            environment=settings.env,
            uptime=discord.utils.utcnow() - self.bot.started_at,
            gateway_latency_ms=latency * 1000 if math.isfinite(latency) else None,
            guild_name=guild_name,
            command_count=len(
                leaf_commands(self.bot.tree.get_commands(guild=self.bot.guild_object))
            ),
            db_ok=db.ok,
            db_latency_ms=db.latency_ms,
            db_revision=db.revision,
            db_expected_revision=expected,
            db_error=db.error,
            scheduler_running=self.bot.scheduler.running,
            scheduled_jobs=len(self.bot.scheduler.get_jobs()),
            ai_provider=settings.ai_provider,
            ai_key_configured=settings.gemini_api_key is not None,
            ai_chat_model=settings.gemini_chat_model,
            ai_embedding_model=settings.gemini_embedding_model,
            ai_paused_until=getattr(
                self.bot.search.embeddings if self.bot.search else None, "paused_until", None
            ),
            ai_chat_chain=self.bot.chat.chain if self.bot.chat else "off",
            ai_fallbacks=self.bot.chat.stats.fallbacks if self.bot.chat else 0,
            ai_meeting_chain=self.bot.meeting_chat.chain if self.bot.meeting_chat else "off",
            index_sources=sources,
            index_chunks=chunks,
            github_auth=(
                "off" if github is None else "token" if github.client.authenticated else "anonymous"
            ),
            github_repos=github_repos,
            github_running=github.running if github else False,
            github_last_sync=github.last_finished_at if github else None,
            github_last_summary=github.last_report.summary()
            if github and github.last_report
            else None,
            github_rate_remaining=github.client.rate.remaining if github else None,
            github_rate_limit=github.client.rate.limit if github else None,
        )

    @app_commands.command(
        name="status", description="Health of the bot, database, scheduler and AI."
    )
    @app_commands.checks.has_permissions(manage_guild=True)
    async def status(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild_name = interaction.guild.name if interaction.guild else "unknown server"
        report = await self.collect_status(guild_name)
        embed = embeds.status(report, now=discord.utils.utcnow(), icon_url=self.bot.avatar_url)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="reindex", description="Re-read GitHub or Discord now.")
    @app_commands.checks.cooldown(1, 300.0, key=lambda i: i.guild_id)  # one full sync at a time
    @app_commands.describe(target="What to re-read")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def reindex(
        self, interaction: discord.Interaction, target: Literal["github", "discord"]
    ) -> None:
        now = discord.utils.utcnow()
        if target == "github":
            github = self.bot.github
            if github is None:
                embed = embeds.error(
                    "GitHub indexing is off because GEMINI_API_KEY is not set.",
                    "Add the key to .env and restart Charon.",
                    now=now,
                )
            elif github.running:
                embed = embeds.error(
                    "A GitHub sync is already running.",
                    "Check progress with `/admin status`.",
                    now=now,
                )
            else:
                task = asyncio.create_task(github.run(full=True), name="github-full-manual")
                task.add_done_callback(_log_task_error)
                embed = embeds.success(
                    "GitHub sync started",
                    f"Re-reading every public {github.org} repo. Unchanged content is skipped. "
                    "`/admin status` shows when it finishes.",
                    now=now,
                )
        else:
            indexing = self.bot.get_cog("Indexing")
            channel_ids = sorted(self.bot.channels.ids)
            if not isinstance(indexing, Indexing) or not indexing.enabled or not channel_ids:
                embed = embeds.error(
                    "Nothing to re-read: no indexed channels, or indexing is off.",
                    "Add a channel with `/admin channels add`.",
                    now=now,
                )
            else:
                for channel_id in channel_ids:
                    indexing.start_backfill(channel_id)
                embed = embeds.success(
                    "Discord catch-up started",
                    f"Checking {len(channel_ids)} channel(s) for messages not yet indexed.",
                    now=now,
                )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    channels = app_commands.Group(name="channels", description="Which channels Charon reads")

    @channels.command(name="add", description="Start indexing a channel (public channels only).")
    @app_commands.describe(channel="Text, announcement or forum channel")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def channels_add(
        self, interaction: discord.Interaction, channel: discord.TextChannel | discord.ForumChannel
    ) -> None:
        now = discord.utils.utcnow()
        assert interaction.guild is not None
        problem = channel_problem(channel, self.bot.settings, interaction.guild.me)
        if problem:
            await interaction.response.send_message(
                embed=embeds.error(f"Can't index {channel.mention}.", problem, now=now),
                ephemeral=True,
            )
            return
        if self.bot.search is None:
            await interaction.response.send_message(
                embed=embeds.error(
                    "Indexing is off because GEMINI_API_KEY is not set.",
                    "Add the key to .env and restart Charon.",
                    now=now,
                ),
                ephemeral=True,
            )
            return

        added = await self.bot.channels.add(
            channel_id=channel.id,
            guild_id=interaction.guild.id,
            name=channel.name,
            added_by=interaction.user.id,
        )
        indexing = self.bot.get_cog("Indexing")
        if added and isinstance(indexing, Indexing):
            indexing.start_backfill(channel.id)
        await interaction.response.send_message(
            embed=embeds.channel_added(channel.id, already=not added, now=now), ephemeral=True
        )

    @channels.command(name="remove", description="Stop indexing a channel and delete its data.")
    @app_commands.describe(channel="A channel Charon currently reads")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def channels_remove(
        self, interaction: discord.Interaction, channel: discord.TextChannel | discord.ForumChannel
    ) -> None:
        now = discord.utils.utcnow()
        if not self.bot.channels.is_indexed(channel.id):
            await interaction.response.send_message(
                embed=embeds.error(
                    f"{channel.mention} isn't indexed.",
                    "See indexed channels with `/admin channels list`.",
                    now=now,
                ),
                ephemeral=True,
            )
            return

        view = ConfirmView(interaction.user.id, confirm_label="Remove and delete")
        confirm = embeds.base(
            "Channels",
            f"Remove #{channel.name}?",
            embeds.Color.WARN,
            now=now,
            description="Charon will stop reading it and delete everything indexed from it.",
        )
        await interaction.response.send_message(embed=confirm, view=view, ephemeral=True)
        await view.wait()
        if not view.result:
            await interaction.edit_original_response(
                embed=embeds.optout_cancelled(now=discord.utils.utcnow()), view=None
            )
            return

        removed = await self.bot.channels.remove(channel.id)
        await interaction.edit_original_response(
            embed=embeds.channel_removed(channel.id, removed, now=discord.utils.utcnow()),
            view=None,
        )

    @channels.command(name="list", description="Channels Charon reads, with message counts.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def channels_list(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        pages = embeds.channels_pages(
            await self.bot.channels.list(), now=discord.utils.utcnow(), icon_url=self.bot.avatar_url
        )
        if len(pages) == 1:
            await interaction.followup.send(embed=pages[0], ephemeral=True)
            return
        view = Paginator(pages, interaction.user.id)
        view.message = await interaction.followup.send(
            embed=pages[0], view=view, ephemeral=True, wait=True
        )


def _log_task_error(task: asyncio.Task[object]) -> None:
    if not task.cancelled() and task.exception():
        log.error("%s failed", task.get_name(), exc_info=task.exception())


async def setup(bot: CharonBot) -> None:
    await bot.add_cog(Admin(bot))
