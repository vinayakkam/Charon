"""/decisions and the intake that fills the decision log.

Sources:
- #decisions (channels.decisions in config/charon.toml): every human message, with
  edits and deletes followed, and history read once on start.
- Meetings: queued by the meetings cog after a summary is posted.
- GitHub issues and PRs labelled `decision`, checked every 30 minutes.

Each candidate is processed as a durable job, so nothing is lost on restart and a
slow AI call never blocks the gateway.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands
from sqlalchemy import select

from charon.bot import embeds
from charon.bot.channels import find_channel
from charon.bot.views import Paginator
from charon.db.models import Chunk, GhIssue, GhRepo, Source
from charon.jobs.scheduler import stop_quietly
from charon.services.decisions import JOB_KIND, Candidate, DecisionService
from charon.services.messages import is_trivial

if TYPE_CHECKING:
    from charon.bot.client import CharonBot

log = logging.getLogger(__name__)
HISTORY_LIMIT = 500


class Decisions(commands.Cog):
    def __init__(self, bot: CharonBot) -> None:
        self.bot = bot
        self.service = DecisionService(
            bot.sessions,
            chat=bot.chat,
            retriever=bot.search.retriever if bot.search else None,
            indexer=bot.search.indexer if bot.search else None,
        )
        self._history_read = False
        self._found_channel_id: int | None = None

    @property
    def channel_id(self) -> int | None:
        """channels.decisions from config, else a public channel named "decisions"."""
        return self.bot.settings.server.channels.decisions or self._found_channel_id

    def _discover_channel(self) -> None:
        guild = self.bot.get_guild(self.bot.settings.discord_guild_id)
        if guild is None or self.bot.settings.server.channels.decisions:
            return
        match = find_channel(guild, "decision")
        if match is not None:
            self._found_channel_id = match.id
            log.info(
                "Using #%s for decisions (set channels.decisions to choose another)", match.name
            )

    async def cog_load(self) -> None:
        self.bot.jobs.register(JOB_KIND, self._run_job)
        self.bot.scheduler.add_job(
            stop_quietly(self.periodic),
            "interval",
            minutes=30,
            id="decisions-periodic",
            replace_existing=True,
            next_run_time=datetime.now(self.bot.scheduler.timezone) + timedelta(minutes=2),
        )

    async def cog_unload(self) -> None:
        if self.bot.scheduler.get_job("decisions-periodic"):
            self.bot.scheduler.remove_job("decisions-periodic")

    async def _run_job(self, payload: dict[str, Any]) -> None:
        result = await self.service.ingest(Candidate.from_payload(payload))
        if result.decision is not None:
            log.info(
                "Decision #%s from %s%s",
                result.decision.id,
                payload["source_kind"],
                f", supersedes {result.superseded}" if result.superseded else "",
            )

    async def enqueue(self, candidate: Candidate) -> None:
        await self.bot.jobs.queue.enqueue(JOB_KIND, candidate.payload())
        self.bot.jobs.poke()

    # --- #decisions channel ----------------------------------------------------------

    def _candidate(self, message: discord.Message) -> Candidate | None:
        if self.channel_id is None or message.channel.id != self.channel_id:
            return None
        if message.author.bot or message.is_system():
            return None
        if self.bot.privacy.is_opted_out(message.author.id):
            return None
        text = message.clean_content.strip()
        if is_trivial(text):
            return None
        local_day = message.created_at.astimezone(self.bot.settings.tz).date()
        return Candidate(
            source_kind="discord",
            source_ref=str(message.id),
            text=text,
            url=message.jump_url,
            decided_on=local_day,
            author_id=str(message.author.id),
            author_name=message.author.display_name,
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        candidate = self._candidate(message)
        if candidate:
            await self.enqueue(candidate)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        if payload.channel_id != self.channel_id:
            return
        candidate = self._candidate(payload.message)
        if candidate:
            await self.enqueue(candidate)
        else:
            await self.service.remove("discord", str(payload.message_id))

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if payload.channel_id == self.channel_id:
            await self.service.remove("discord", str(payload.message_id))

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._history_read:
            return
        self._discover_channel()
        if self.channel_id is None:
            log.info("No decisions channel: set channels.decisions or create #decisions")
            return
        self._history_read = True
        channel = self.bot.get_channel(self.channel_id)
        if not isinstance(channel, discord.TextChannel):
            log.warning("Decisions channel %s not found or not a text channel", self.channel_id)
            return
        if not channel.permissions_for(channel.guild.default_role).view_channel:
            log.warning(
                "#%s is private; decisions are only read from public channels", channel.name
            )
            return
        known = await self.service.known_refs("discord")
        queued = 0
        try:
            async for message in channel.history(limit=HISTORY_LIMIT, oldest_first=False):
                if str(message.id) in known:
                    continue
                candidate = self._candidate(message)
                if candidate:
                    await self.enqueue(candidate)
                    queued += 1
        except discord.Forbidden:
            log.warning("Can't read history in #%s", channel.name)
        if queued:
            log.info("Queued %d past decisions from #%s", queued, channel.name)

    # --- GitHub labels + catch-up ----------------------------------------------------

    async def periodic(self) -> None:
        try:
            await self._github_decisions()
            indexed = await self.service.index_missing()
            if indexed:
                log.info("Indexed %d decisions saved while embeddings were paused", indexed)
        except Exception:
            log.exception("Decision catch-up failed")

    async def _github_decisions(self) -> None:
        known = await self.service.known_refs("github")
        async with self.bot.sessions() as session:
            rows = (
                await session.execute(
                    select(GhIssue, GhRepo.full_name).join(GhRepo, GhRepo.id == GhIssue.repo_id)
                )
            ).all()
            labelled = [
                (issue, full)
                for issue, full in rows
                if any(str(label).lower() == "decision" for label in issue.labels or [])
                and f"{full}#{issue.number}" not in known
            ]
            for issue, full in labelled:
                ref = f"{full}#{issue.number}"
                body = await session.scalar(
                    select(Chunk.text)
                    .join(Source, Source.id == Chunk.source_id)
                    .where(Source.external_id == ref, Chunk.ordinal == 0)
                )
                await self.enqueue(
                    Candidate(
                        source_kind="github",
                        source_ref=ref,
                        text=body or issue.title,
                        url=issue.html_url,
                        decided_on=(issue.closed_at or issue.created_at).date(),
                        author_id=f"gh:{issue.author_login.lower()}"
                        if issue.author_login
                        else None,
                        author_name=issue.author_login,
                    )
                )

    # --- /decisions --------------------------------------------------------------

    @app_commands.command(name="decisions", description="Search what DevNation has decided.")
    @app_commands.describe(topic="What it was about, e.g. database", since="YYYY-MM-DD")
    @app_commands.guild_only()
    @app_commands.checks.cooldown(5, 60.0, key=lambda i: i.user.id)
    async def decisions(
        self, interaction: discord.Interaction, topic: str | None = None, since: str | None = None
    ) -> None:
        now = discord.utils.utcnow()
        since_day: date | None = None
        if since:
            try:
                since_day = datetime.strptime(since.strip(), "%Y-%m-%d").date()
            except ValueError:
                await interaction.response.send_message(
                    embed=embeds.error(
                        f"“{since}” isn't a date in YYYY-MM-DD form.",
                        "Example: 2026-11-01.",
                        now=now,
                    ),
                    ephemeral=True,
                )
                return
        await interaction.response.defer(thinking=True)
        results = await self.service.search(topic, since=since_day)
        replaced_by = await self.service.by_ids(
            [d.superseded_by for d in results if d.superseded_by]
        )
        pages = embeds.decisions_pages(
            topic,
            results,
            replaced_by,
            asker=interaction.user.display_name,
            now=now,
            icon_url=self.bot.avatar_url,
        )
        if len(pages) == 1:
            await interaction.followup.send(embed=pages[0])
            return
        view = Paginator(pages, interaction.user.id)
        view.message = await interaction.followup.send(embed=pages[0], view=view, wait=True)


async def setup(bot: CharonBot) -> None:
    await bot.add_cog(Decisions(bot))
