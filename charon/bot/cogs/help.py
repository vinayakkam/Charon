"""/help: built from the live command tree, so it can't drift from what exists."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from charon.bot import embeds

if TYPE_CHECKING:
    from charon.bot.client import CharonBot

AppCommand = app_commands.Command[Any, ..., Any]
TreeItem = AppCommand | app_commands.Group | app_commands.ContextMenu


def _usage(command: AppCommand) -> str:
    parts = [f"/{command.qualified_name}"]
    for param in command.parameters:
        parts.append(param.display_name if param.required else f"[{param.display_name}]")
    return " ".join(parts)


def _is_admin(command: AppCommand) -> bool:
    root = command.root_parent
    perms = root.default_permissions if root is not None else command.default_permissions
    return perms is not None and perms.value != 0


def leaf_commands(
    tree_commands: Iterable[TreeItem],
) -> list[AppCommand]:
    leaves: list[AppCommand] = []
    for command in tree_commands:
        if isinstance(command, app_commands.Group):
            leaves.extend(leaf_commands(command.commands))
        elif isinstance(command, app_commands.Command):
            leaves.append(command)
        # Context-menu commands have no slash usage; /help skips them.
    return leaves


def help_entries(
    tree_commands: Iterable[TreeItem], *, include_admin: bool
) -> list[embeds.HelpEntry]:
    entries = [
        embeds.HelpEntry(usage=_usage(c), description=c.description, admin_only=_is_admin(c))
        for c in leaf_commands(tree_commands)
    ]
    entries = [e for e in entries if include_admin or not e.admin_only]
    return sorted(entries, key=lambda e: (e.admin_only, e.usage))


class Help(commands.Cog):
    def __init__(self, bot: CharonBot) -> None:
        self.bot = bot

    @app_commands.command(name="help", description="List Charon's commands.")
    @app_commands.guild_only()
    async def help(self, interaction: discord.Interaction) -> None:
        include_admin = interaction.permissions.manage_guild
        entries = help_entries(
            self.bot.tree.get_commands(guild=self.bot.guild_object), include_admin=include_admin
        )
        embed = embeds.help_menu(entries, now=discord.utils.utcnow(), icon_url=self.bot.avatar_url)
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: CharonBot) -> None:
    await bot.add_cog(Help(bot))
