from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import MagicMock

import discord
import pytest

from charon.bot.cogs.indexing import channel_problem
from charon.services.messages import MessageData, is_trivial, skip_reason, to_document
from charon.settings import ChannelConfig, ServerConfig, Settings

MESSAGE = MessageData(
    message_id=1001,
    channel_id=10,
    channel_name="project-stack",
    jump_url="https://discord.com/channels/1/10/1001",
    author_id=42,
    author_name="Likhith",
    author_is_bot=False,
    is_system=False,
    content="We'll move the digest to Monday 10am.",
    created_at=datetime(2026, 12, 18, 9, 0, tzinfo=UTC),
)


@pytest.mark.parametrize("text", ["ok", "lol", "+1", "👍", "  thanks!  ", "merged"])
def test_trivial_messages(text: str) -> None:
    assert is_trivial(text)


@pytest.mark.parametrize(
    "text", ["https://github.com/x/y/pull/1", "Deploy is Friday at 6pm.", "see https://a.b"]
)
def test_useful_messages(text: str) -> None:
    assert not is_trivial(text)


def test_skip_reasons() -> None:
    assert skip_reason(MESSAGE, opted_out=False) is None
    assert skip_reason(replace(MESSAGE, author_is_bot=True), opted_out=False) == "bot author"
    assert skip_reason(replace(MESSAGE, is_system=True), opted_out=False) == "system message"
    assert skip_reason(MESSAGE, opted_out=True) == "author opted out"
    assert skip_reason(replace(MESSAGE, content="ok"), opted_out=False) == "too short"


def test_short_message_with_attachment_is_kept() -> None:
    message = replace(MESSAGE, content="", attachment_names=["design.pdf"])
    assert skip_reason(message, opted_out=False) is None
    assert to_document(message).text == "[attachments: design.pdf]"


def test_document_fields() -> None:
    doc = to_document(MESSAGE)
    assert doc.kind == "discord_message"
    assert doc.external_id == "1001"
    assert doc.url == MESSAGE.jump_url
    assert doc.author_id == "42"
    assert doc.channel_id == 10
    assert doc.strategy == "message"
    assert doc.title == "#project-stack · Likhith"


def test_thread_message_title_and_parent_channel() -> None:
    doc = to_document(replace(MESSAGE, thread_name="Auth flow"))
    assert doc.title == "#project-stack > Auth flow · Likhith"
    assert doc.channel_id == 10  # filters by the parent channel


def test_edit_changes_hash_so_it_reindexes() -> None:
    before = to_document(MESSAGE)
    after = to_document(replace(MESSAGE, content="We'll move the digest to Tuesday 10am."))
    assert before.content_hash != after.content_hash


# --- channel_problem ------------------------------------------------------------


def _settings(output: int | None = 999) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        discord_token="x",  # type: ignore[arg-type]
        discord_guild_id=1,
        server=ServerConfig(channels=ChannelConfig(output=output)),
    )


def _channel(*, public: bool = True, bot_can_read: bool = True, channel_id: int = 10) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    everyone = MagicMock(view_channel=public)
    mine = MagicMock(view_channel=bot_can_read, read_message_history=bot_can_read)
    channel.permissions_for.side_effect = lambda target: mine if target == "me" else everyone
    return channel


def test_public_readable_channel_is_ok() -> None:
    assert channel_problem(_channel(), _settings(), "me") is None  # type: ignore[arg-type]


def test_output_channel_refused() -> None:
    problem = channel_problem(_channel(channel_id=999), _settings(), "me")  # type: ignore[arg-type]
    assert problem is not None and "own channels" in problem


def test_private_channel_refused() -> None:
    problem = channel_problem(_channel(public=False), _settings(), "me")  # type: ignore[arg-type]
    assert problem is not None and "Private" in problem


def test_unreadable_channel_refused() -> None:
    problem = channel_problem(_channel(bot_can_read=False), _settings(), "me")  # type: ignore[arg-type]
    assert problem is not None and "Read Message History" in problem


def test_voice_channel_refused() -> None:
    voice = MagicMock(spec=discord.VoiceChannel)
    voice.id = 5
    problem = channel_problem(voice, _settings(), "me")  # type: ignore[arg-type]
    assert problem is not None and "Only text" in problem


def test_find_channel_matches_names_with_emoji_or_prefix() -> None:
    from charon.bot.channels import find_channel

    def channel(name: str, position: int, public: bool = True) -> MagicMock:
        c = MagicMock(spec=discord.TextChannel)
        c.name, c.position = name, position
        c.permissions_for.return_value = MagicMock(view_channel=public)
        return c

    guild = MagicMock()
    guild.text_channels = [
        channel("general", 0),
        channel("core-decisions", 1, public=False),  # private: never used
        channel("📌-decisions", 2),
        channel("dev-pull-requests", 3),
    ]
    found = find_channel(guild, "decision")
    assert found is not None and found.name == "📌-decisions"
    pr = find_channel(guild, "pr-feed", "pull-request")
    assert pr is not None and pr.name == "dev-pull-requests"
    assert find_channel(guild, "digest") is None
    assert find_channel(None, "digest") is None
