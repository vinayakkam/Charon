"""/ask: answers about DevNation's projects, with links to the sources."""

from __future__ import annotations

import asyncio
import io
import logging
from typing import TYPE_CHECKING, Literal

import discord
from discord import app_commands
from discord.ext import commands

from charon.bot import embeds
from charon.bot.views import LinkButtons
from charon.services.ask import AskService, NotFound, ProseAnswer, Unavailable
from charon.services.facts import FactAnswer, FactsService, NeedsRepo
from charon.services.overview import OverviewService, RepoOverview

if TYPE_CHECKING:
    from charon.bot.client import CharonBot

log = logging.getLogger(__name__)


def _per_member_cooldown(interaction: discord.Interaction) -> app_commands.Cooldown | None:
    bot = interaction.client
    rate = getattr(getattr(bot, "settings", None), "ask_rate_limit_per_minute", 5)
    return app_commands.Cooldown(rate, 60.0)


class Ask(commands.Cog):
    def __init__(self, bot: CharonBot) -> None:
        self.bot = bot
        settings = bot.settings
        self.facts = FactsService(bot.sessions)
        self.service = AskService(
            retriever=bot.search.retriever if bot.search else None,
            chat=bot.chat,
            facts=self.facts,
            overview=OverviewService(
                bot.sessions, chat=bot.chat, github=bot.github.client if bot.github else None
            ),
            min_similarity=settings.ask_min_similarity,
            max_sentences=settings.ask_max_sentences,
            max_chars=settings.ask_max_chars,
            max_sources=settings.ask_max_sources,
            cache_seconds=settings.ask_cache_minutes * 60,
        )

    @app_commands.command(
        name="ask", description="Ask about DevNation's projects. Answers link to sources."
    )
    @app_commands.describe(
        question="What you want to know",
        repo="Only look in this repo",
        source="Only look in GitHub, Discord or meetings",
    )
    @app_commands.guild_only()
    @app_commands.checks.dynamic_cooldown(_per_member_cooldown, key=lambda i: i.user.id)
    async def ask(
        self,
        interaction: discord.Interaction,
        question: app_commands.Range[str, 3, 300],
        repo: str | None = None,
        source: Literal["github", "discord", "meetings"] | None = None,
    ) -> None:
        await interaction.response.defer(thinking=True)
        outcome = await self.service.ask(question, repo=repo, source=source)
        now = discord.utils.utcnow()
        asker = interaction.user.display_name
        icon = self.bot.avatar_url

        if isinstance(outcome, ProseAnswer):
            embed = embeds.ask_answer(question, outcome, asker=asker, now=now, icon_url=icon)
        elif isinstance(outcome, RepoOverview):
            await self._send_overview(interaction, outcome, asker=asker, icon=icon)
            return
        elif isinstance(outcome, FactAnswer):
            embed = embeds.ask_facts(question, outcome, asker=asker, now=now, icon_url=icon)
        elif isinstance(outcome, NotFound):
            embed = embeds.ask_not_found(question, outcome, asker=asker, now=now, icon_url=icon)
        elif isinstance(outcome, NeedsRepo):
            embed = embeds.ask_needs_repo(outcome.question_kind, now=now)
        else:
            assert isinstance(outcome, Unavailable)
            embed = embeds.error(outcome.reason, "Try again in a few minutes.", now=now)
        await interaction.followup.send(embed=embed)

    async def _send_overview(
        self,
        interaction: discord.Interaction,
        overview: RepoOverview,
        *,
        asker: str,
        icon: str | None,
    ) -> None:
        from charon.bot.banner import render_repo_banner  # Pillow only when needed

        try:
            banner: bytes | None = await asyncio.to_thread(render_repo_banner, overview)
        except Exception:
            log.exception("Banner for %s failed; sending the card without it", overview.name)
            banner = None
        embed = embeds.repo_overview(
            overview,
            asker=asker,
            now=discord.utils.utcnow(),
            icon_url=icon,
            has_banner=banner is not None,
        )
        links = [("Open on GitHub", overview.url)]
        if overview.readme_url:
            links.append(("README", overview.readme_url))
        if overview.release:
            links.append(("Latest release", overview.release.url))
        if overview.homepage:
            links.append(("Website", overview.homepage))
        view = LinkButtons(links)
        if banner is None:
            await interaction.followup.send(embed=embed, view=view)
        else:
            file = discord.File(io.BytesIO(banner), filename=embeds.BANNER_FILENAME)
            await interaction.followup.send(embed=embed, view=view, file=file)

    @ask.autocomplete("repo")
    async def repo_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        needle = current.lower()
        names = await self.facts.repo_names()
        matches = [name for name, _ in names if needle in name.lower()]
        matches.sort(key=lambda n: (not n.lower().startswith(needle), n.lower()))
        return [app_commands.Choice(name=n, value=n) for n in matches[:25]]


async def setup(bot: CharonBot) -> None:
    await bot.add_cog(Ask(bot))
