"""CharonBot: the Discord client, cogs, guild command sync and error handling."""

from __future__ import annotations

import logging
from datetime import datetime

import discord
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from discord import app_commands
from discord.ext import commands
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from charon.bot import embeds
from charon.bot.alerts import Alerts
from charon.integrations.llm import FallbackChat
from charon.integrations.transcribe import FallbackTranscriber
from charon.jobs.queue import JobQueue, JobWorker
from charon.services.channels import ChannelStore
from charon.services.github_sync import GitHubSync
from charon.services.privacy import PrivacyService
from charon.services.search import Search
from charon.settings import Settings

log = logging.getLogger(__name__)

COGS = (
    "charon.bot.cogs.help",
    "charon.bot.cogs.ask",
    "charon.bot.cogs.indexing",
    "charon.bot.cogs.privacy",
    "charon.bot.cogs.meetings",
    "charon.bot.cogs.decisions",
    "charon.bot.cogs.pr_feed",
    "charon.bot.cogs.digest",
    "charon.bot.cogs.admin",
)


def build_intents() -> discord.Intents:
    intents = discord.Intents.default()
    intents.message_content = True  # read text in indexed channels (Phase 2)
    intents.members = True  # match meeting names to members (Phase 5)
    return intents


class CharonBot(commands.Bot):
    def __init__(
        self,
        settings: Settings,
        engine: AsyncEngine,
        sessions: async_sessionmaker[AsyncSession],
        scheduler: AsyncIOScheduler,
        search: Search | None,
        github: GitHubSync | None = None,
        chat: FallbackChat | None = None,
    ) -> None:
        # Charon never joins voice; skip discord.py's "voice not supported" warnings.
        discord.VoiceClient.warn_nacl = False
        discord.VoiceClient.warn_dave = False
        super().__init__(
            command_prefix=commands.when_mentioned,  # slash commands only; no text prefix
            intents=build_intents(),
            allowed_mentions=discord.AllowedMentions.none(),
            help_command=None,
        )
        self.settings = settings
        self.engine = engine
        self.sessions = sessions
        self.search = search
        self.github = github
        self.chat = chat
        self.jobs = JobWorker(JobQueue(sessions))  # main.py replaces this with the started one
        self.transcriber: FallbackTranscriber | None = None
        self.meeting_chat: FallbackChat | None = None  # main.py sets the meetings chain
        self.alerts = Alerts(self)
        self.channels = ChannelStore(sessions)
        self.privacy = PrivacyService(sessions)
        self.scheduler = scheduler
        self.started_at: datetime = discord.utils.utcnow()
        self.guild_object = discord.Object(id=settings.discord_guild_id)
        self.tree.error(self.on_app_command_error)

    async def setup_hook(self) -> None:
        self.jobs.on_any_final_failure = self.alerts.job_failed
        if self.github is not None:
            self.github.listeners.append(self.alerts.sync_report)
        # Allowlist and opt-outs are cached in memory before any message arrives.
        await self.channels.load()
        await self.privacy.load()
        for extension in COGS:
            await self.load_extension(extension)
        # Guild sync is instant; global sync can take up to an hour to show up.
        self.tree.copy_global_to(guild=self.guild_object)
        synced = await self.tree.sync(guild=self.guild_object)
        log.info("Synced %d commands to guild %s", len(synced), self.settings.discord_guild_id)

    async def on_ready(self) -> None:
        assert self.user is not None
        guild = self.get_guild(self.settings.discord_guild_id)
        if guild is None:
            log.error(
                "Logged in as %s but not in guild %s. Invite the bot with the install link.",
                self.user,
                self.settings.discord_guild_id,
            )
            return
        log.info("Online as %s in %s (%d members)", self.user, guild.name, guild.member_count or 0)

    @property
    def avatar_url(self) -> str | None:
        return self.user.display_avatar.url if self.user else None

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        now = discord.utils.utcnow()
        if isinstance(error, app_commands.MissingPermissions):
            embed = embeds.error(
                "You don't have permission to use this command.",
                "Ask a server admin if you need access.",
                now=now,
            )
        elif isinstance(error, app_commands.CommandOnCooldown):
            embed = embeds.error(
                "You're sending commands too fast.",
                f"Try again in {error.retry_after:.0f} seconds.",
                now=now,
            )
        elif isinstance(error, app_commands.NoPrivateMessage):
            embed = embeds.error(
                "This command only works inside the DevNation server.",
                "Run it from a channel there.",
                now=now,
            )
        else:
            name = interaction.command.qualified_name if interaction.command else "unknown"
            log.exception("Command /%s failed", name, exc_info=error)
            original = getattr(error, "original", error)
            await self.alerts.notify(
                f"command:{name}",
                f"/{name} failed",
                f"{type(original).__name__}: {str(original)[:400]}",
            )
            embed = embeds.error(
                "Something went wrong running this command.",
                "Try again in a minute. If it keeps failing, tell an admin.",
                now=now,
            )

        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)
