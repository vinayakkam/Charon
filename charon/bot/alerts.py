"""Admin alerts: problems a person should know about, posted to an alerts channel.

The channel is `channels.alerts` from config, else a public channel whose name
contains "alert" or "bot-log". Each kind of alert (its key) is posted at most once
per MUTE window, so a recurring problem shows up once, not every 30 minutes.
Without a channel, alerts still go to the log.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Literal

import discord

from charon.bot import embeds
from charon.bot.channels import find_channel

if TYPE_CHECKING:
    from charon.bot.client import CharonBot
    from charon.services.github_sync import SyncReport

log = logging.getLogger(__name__)
MUTE_SECONDS = 6 * 60 * 60


class Alerts:
    def __init__(self, bot: CharonBot) -> None:
        self._bot = bot
        self._last_sent: dict[str, float] = {}

    def _channel(self) -> discord.abc.Messageable | None:
        configured = self._bot.settings.server.channels.alerts
        if configured:
            channel = self._bot.get_channel(configured)
            return channel if isinstance(channel, discord.abc.Messageable) else None
        guild = self._bot.get_guild(self._bot.settings.discord_guild_id)
        return find_channel(guild, "alert", "bot-log", "charon-log")

    async def notify(
        self,
        key: str,
        title: str,
        detail: str,
        *,
        severity: Literal["error", "warning"] = "error",
        clock: float | None = None,
    ) -> bool:
        """Post an alert unless the same key was posted recently. True if posted."""
        now = time.monotonic() if clock is None else clock
        if now - self._last_sent.get(key, float("-inf")) < MUTE_SECONDS:
            return False
        self._last_sent[key] = now
        (log.error if severity == "error" else log.warning)("Alert: %s: %s", title, detail)
        channel = self._channel()
        if channel is None or not self._bot.is_ready():
            return False
        try:
            await channel.send(
                embed=embeds.alert(title, detail, severity=severity, now=discord.utils.utcnow())
            )
        except discord.HTTPException:
            log.warning("Couldn't post alert %r to the alerts channel", key)
            return False
        return True

    # --- hooks ------------------------------------------------------------------------

    async def job_failed(self, kind: str, error: str) -> None:
        await self.notify(
            f"job:{kind}",
            "A background job failed",
            f"`{kind}` gave up after its retries.\n{error[:500]}",
        )

    async def sync_report(self, report: SyncReport) -> None:
        if report.embeddings_unavailable:
            await self.notify(
                "embeddings", "Indexing paused", report.embeddings_unavailable, severity="warning"
            )
        if report.failed:
            await self.notify(
                "sync-failed",
                "GitHub sync errors",
                f"These repos failed to sync: {', '.join(report.failed)}.\n"
                "The next run retries them; see the log for details.",
            )
        if report.rate_limited_until and not report.repos_synced:
            await self.notify(
                "github-rate",
                "GitHub rate limit reached",
                f"Nothing synced this run. GitHub resets at {report.rate_limited_until:%H:%M} UTC."
                + (
                    ""
                    if self._bot.github and self._bot.github.client.authenticated
                    else " Adding GITHUB_TOKEN raises the limit from 60 to 5,000 requests an hour."
                ),
                severity="warning",
            )
