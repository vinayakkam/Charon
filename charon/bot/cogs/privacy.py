"""/optout and /optin. Replies are ephemeral: privacy choices aren't announced."""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from charon.bot import embeds
from charon.bot.views import ConfirmView

if TYPE_CHECKING:
    from charon.bot.client import CharonBot


class Privacy(commands.Cog):
    def __init__(self, bot: CharonBot) -> None:
        self.bot = bot

    @app_commands.command(
        name="optout", description="Stop Charon indexing your messages and delete what it has."
    )
    @app_commands.guild_only()
    async def optout(self, interaction: discord.Interaction) -> None:
        privacy = self.bot.privacy
        user_id = interaction.user.id
        if privacy.is_opted_out(user_id):
            await interaction.response.send_message(
                embed=embeds.optout_already(now=discord.utils.utcnow()), ephemeral=True
            )
            return

        indexed = await privacy.indexed_count(user_id)
        view = ConfirmView(user_id, confirm_label="Opt out")
        await interaction.response.send_message(
            embed=embeds.optout_confirm(indexed, now=discord.utils.utcnow()),
            view=view,
            ephemeral=True,
        )
        await view.wait()

        if view.result:
            removed = await privacy.opt_out(user_id)
            embed = embeds.optout_done(removed, now=discord.utils.utcnow())
        else:
            embed = embeds.optout_cancelled(now=discord.utils.utcnow())
        await interaction.edit_original_response(embed=embed, view=None)

    @app_commands.command(name="optin", description="Let Charon index your new messages again.")
    @app_commands.guild_only()
    async def optin(self, interaction: discord.Interaction) -> None:
        was_opted_out = await self.bot.privacy.opt_in(interaction.user.id)
        await interaction.response.send_message(
            embed=embeds.optin_done(was_opted_out=was_opted_out, now=discord.utils.utcnow()),
            ephemeral=True,
        )


async def setup(bot: CharonBot) -> None:
    await bot.add_cog(Privacy(bot))
