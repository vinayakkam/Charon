"""Finding a feature's channel when its ID isn't set in config/charon.toml."""

from __future__ import annotations

import discord


def find_channel(guild: discord.Guild | None, *keywords: str) -> discord.TextChannel | None:
    """The first public text channel whose name contains one of `keywords`, in order.

    Matches names like "decisions", "📌-decisions" or "team-decisions", so channels with
    emoji or prefixes are found without configuring an ID.
    """
    if guild is None:
        return None
    public = [c for c in guild.text_channels if c.permissions_for(guild.default_role).view_channel]
    for keyword in keywords:
        for channel in sorted(public, key=lambda c: c.position):
            if keyword in channel.name.lower():
                return channel
    return None
