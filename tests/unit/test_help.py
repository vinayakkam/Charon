from __future__ import annotations

import discord
from discord import app_commands

from charon.bot.cogs.help import help_entries, leaf_commands


@app_commands.command(name="ask", description="Ask about DevNation projects.")
@app_commands.describe(question="What you want to know", repo="Limit to one repo")
async def ask(interaction: discord.Interaction, question: str, repo: str | None = None) -> None:
    pass


@app_commands.command(name="help", description="List commands.")
async def help_command(interaction: discord.Interaction) -> None:
    pass


admin = app_commands.Group(
    name="admin",
    description="Admin tools",
    default_permissions=discord.Permissions(manage_guild=True),
)


@admin.command(name="status", description="Health check.")
async def status(interaction: discord.Interaction) -> None:
    pass


TREE = [ask, help_command, admin]


def test_leaf_commands_flatten_groups() -> None:
    names = [c.qualified_name for c in leaf_commands(TREE)]
    assert names == ["ask", "help", "admin status"]


def test_usage_marks_optional_arguments() -> None:
    entries = {e.usage.split()[0]: e for e in help_entries(TREE, include_admin=True)}
    assert entries["/ask"].usage == "/ask question [repo]"


def test_admin_commands_hidden_from_members() -> None:
    usages = [e.usage for e in help_entries(TREE, include_admin=False)]
    assert "/admin status" not in usages
    assert usages == ["/ask question [repo]", "/help"]


def test_admin_commands_listed_last_for_admins() -> None:
    entries = help_entries(TREE, include_admin=True)
    assert entries[-1].usage == "/admin status"
    assert entries[-1].admin_only
