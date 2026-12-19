from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from charon.bot.alerts import MUTE_SECONDS, Alerts


def fake_bot(*, with_channel: bool = True) -> tuple[SimpleNamespace, MagicMock]:
    channel = MagicMock(spec=discord.TextChannel)
    channel.send = AsyncMock()
    settings = SimpleNamespace(
        server=SimpleNamespace(channels=SimpleNamespace(alerts=1 if with_channel else None)),
        discord_guild_id=9,
    )
    bot = SimpleNamespace(
        settings=settings,
        get_channel=lambda _id: channel,
        get_guild=lambda _id: None,
        is_ready=lambda: True,
        github=None,
    )
    return bot, channel


async def test_same_alert_is_muted_for_a_while() -> None:
    bot, channel = fake_bot()
    alerts = Alerts(bot)  # type: ignore[arg-type]
    assert await alerts.notify("k", "Title", "detail", clock=0)
    assert not await alerts.notify("k", "Title", "detail", clock=60)  # muted
    assert await alerts.notify("other", "Other", "detail", clock=60)  # different problem
    assert await alerts.notify("k", "Title", "detail", clock=MUTE_SECONDS + 1)  # mute expired
    assert channel.send.await_count == 3
    embed = channel.send.await_args.kwargs["embed"]
    assert embed.author.name == "Alert" and embed.title == "Title"


async def test_no_channel_still_logs_without_crashing() -> None:
    bot, _ = fake_bot(with_channel=False)
    assert not await Alerts(bot).notify("k", "T", "d", clock=0)  # type: ignore[arg-type]


async def test_sync_report_alerts() -> None:
    from charon.services.github_sync import SyncReport

    bot, channel = fake_bot()
    alerts = Alerts(bot)  # type: ignore[arg-type]
    report = SyncReport(embeddings_unavailable="Gemini daily quota used up", failed=["gitpilot"])
    await alerts.sync_report(report)
    titles = [call.kwargs["embed"].title for call in channel.send.await_args_list]
    assert titles == ["Indexing paused", "GitHub sync errors"]
