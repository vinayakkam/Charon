from __future__ import annotations

from datetime import datetime, timedelta

import discord
import pytest

from charon.bot import embeds
from charon.services.status import StatusReport


def make_report(**overrides: object) -> StatusReport:
    values: dict[str, object] = {
        "version": "0.1.0",
        "environment": "development",
        "uptime": timedelta(hours=4, minutes=12, seconds=9),
        "gateway_latency_ms": 42.4,
        "guild_name": "DevNation",
        "command_count": 2,
        "db_ok": True,
        "db_latency_ms": 3.2,
        "db_revision": "0001",
        "db_expected_revision": "0001",
        "db_error": None,
        "scheduler_running": True,
        "scheduled_jobs": 0,
        "ai_provider": "gemini",
        "ai_key_configured": True,
        "ai_chat_model": "gemini-3.8-flash",
        "ai_embedding_model": "gemini-embedding-2",
    }
    values.update(overrides)
    return StatusReport(**values)  # type: ignore[arg-type]


HELP = [
    embeds.HelpEntry("/help", "List Charon's commands."),
    embeds.HelpEntry("/admin status", "Health of the bot, database, scheduler and AI.", True),
]


def test_help_member_view(now: datetime, golden: object) -> None:
    embed = embeds.help_menu([e for e in HELP if not e.admin_only], now=now)
    golden("help_member", embed.to_dict())  # type: ignore[operator]
    assert all(field.name != "Admin" for field in embed.fields)


def test_help_admin_view(now: datetime, golden: object) -> None:
    embed = embeds.help_menu(HELP, now=now)
    golden("help_admin", embed.to_dict())  # type: ignore[operator]
    assert embed.fields[-1].name == "Admin"


def test_status_healthy(now: datetime, golden: object) -> None:
    embed = embeds.status(make_report(), now=now)
    golden("status_healthy", embed.to_dict())  # type: ignore[operator]
    assert embed.colour == embeds.Color.SUCCESS
    assert embed.title == "Operational"


def test_status_degraded_when_schema_behind(now: datetime, golden: object) -> None:
    embed = embeds.status(make_report(db_revision=None, ai_key_configured=False), now=now)
    golden("status_degraded", embed.to_dict())  # type: ignore[operator]
    assert embed.colour == embeds.Color.WARN
    assert "expected 0001" in (embed.fields[1].value or "")


def test_status_db_unreachable(now: datetime) -> None:
    embed = embeds.status(
        make_report(
            db_ok=False, db_latency_ms=None, db_revision=None, db_error="ConnectionRefused"
        ),
        now=now,
    )
    assert "Unreachable (ConnectionRefused)" in (embed.fields[1].value or "")


def test_error_is_red_two_sentences(now: datetime, golden: object) -> None:
    embed = embeds.error("Nothing indexed matches.", "Add a repo name and try again.", now=now)
    golden("error", embed.to_dict())  # type: ignore[operator]
    assert embed.colour == embeds.Color.ERROR
    assert embed.description == "Nothing indexed matches.\nAdd a repo name and try again."


def test_author_line_names_feature(now: datetime) -> None:
    embed = embeds.base("Answer", "Q", embeds.Color.BRAND, now=now)
    assert embed.author.name == "Charon · Answer"


def test_long_title_is_shortened_on_word_boundary(now: datetime) -> None:
    title = "word " * 100
    embed = embeds.base("Answer", title, embeds.Color.BRAND, now=now)
    assert embed.title is not None
    assert len(embed.title) <= embeds.Limit.TITLE
    assert embed.title.endswith("…")
    assert not embed.title.endswith(" …")


def test_oversized_description_raises_instead_of_truncating(now: datetime) -> None:
    embed = embeds.base("Answer", "Q", embeds.Color.BRAND, now=now, description="x" * 5000)
    with pytest.raises(embeds.EmbedTooLargeError, match="description"):
        embeds.validate(embed)


def test_too_many_fields_raises(now: datetime) -> None:
    embed = embeds.base("List", "Q", embeds.Color.BRAND, now=now)
    for i in range(26):
        embed.add_field(name=str(i), value="v")
    with pytest.raises(embeds.EmbedTooLargeError, match="field count"):
        embeds.validate(embed)


def test_total_size_limit(now: datetime) -> None:
    embed = embeds.base("List", "Q", embeds.Color.BRAND, now=now)
    for i in range(7):
        embed.add_field(name=f"f{i}", value="y" * 1000)
    with pytest.raises(embeds.EmbedTooLargeError, match="total size"):
        embeds.validate(embed)


def test_masked_link_escapes_brackets() -> None:
    assert embeds.masked_link("PR [#42]", "https://x") == "[PR (#42)](https://x)"


def test_timestamp_format(now: datetime) -> None:
    assert embeds.timestamp(now) == f"<t:{int(now.timestamp())}:R>"
    assert embeds.timestamp(now, "D").endswith(":D>")


def test_chunk_and_page_footer() -> None:
    assert embeds.chunk([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]
    assert embeds.chunk([], 5) == [[]]
    assert embeds.page_footer(1, 3, "7 decisions") == "Page 1/3 · 7 decisions"


def test_no_embed_pings() -> None:
    # Embeds can't ping, but the bot-wide default must stay "nobody".
    from charon.bot.client import CharonBot

    assert CharonBot.__init__.__code__.co_names.count("AllowedMentions") == 1
    assert discord.AllowedMentions.none().everyone is False


# --- Phase 2: channels and privacy -------------------------------------------------

from charon.services.channels import ChannelInfo  # noqa: E402


def test_channels_list(now: datetime, golden: object) -> None:
    pages = embeds.channels_pages(
        [
            ChannelInfo(1, "announcements", 900, True, 1243),
            ChannelInfo(2, "project-stack", None, False, 1),
        ],
        now=now,
    )
    assert len(pages) == 1
    golden("channels_list", pages[0].to_dict())  # type: ignore[operator]
    assert "1 message ·" in (pages[0].description or "")


def test_channels_list_paginates(now: datetime) -> None:
    channels = [ChannelInfo(i, f"c{i}", None, True, 0) for i in range(23)]
    pages = embeds.channels_pages(channels, now=now)
    assert len(pages) == 3
    assert pages[0].footer.text is not None and pages[0].footer.text.startswith("Page 1/3")


def test_channels_list_empty(now: datetime, golden: object) -> None:
    [page] = embeds.channels_pages([], now=now)
    golden("channels_empty", page.to_dict())  # type: ignore[operator]
    assert page.colour == embeds.Color.WARN


def test_optout_confirm(now: datetime, golden: object) -> None:
    embed = embeds.optout_confirm(37, now=now)
    golden("optout_confirm", embed.to_dict())  # type: ignore[operator]
    assert "37 indexed messages" in (embed.description or "")


def test_optout_done_singular(now: datetime) -> None:
    assert "1 indexed message." in (embeds.optout_done(1, now=now).description or "")


def test_channel_added_and_removed(now: datetime, golden: object) -> None:
    golden("channel_added", embeds.channel_added(5, already=False, now=now).to_dict())  # type: ignore[operator]
    removed = embeds.channel_removed(5, 120, now=now)
    assert "<#5>" in (removed.description or "")
    assert "120 indexed messages" in (removed.description or "")


# --- Phase 4: /ask ---------------------------------------------------------------

from charon.services.ask import NotFound, ProseAnswer, SourceRef  # noqa: E402
from charon.services.facts import FactAnswer, FactLine  # noqa: E402


def test_ask_answer(now: datetime, golden: object) -> None:
    answer = ProseAnswer(
        text="Reminders are stored in the jobs table and sent one hour before start.",
        sources=[
            SourceRef("charon PR #57: durable reminders", "https://github.com/x/charon/pull/57",
                      "github_pr", now),
            SourceRef("#decisions · Khushi", "https://discord.com/channels/1/2/3",
                      "discord_message", None),
        ],
        provider="gemini",
    )  # fmt: skip
    embed = embeds.ask_answer("How do reminders work?", answer, asker="Likhith", now=now)
    golden("ask_answer", embed.to_dict())  # type: ignore[operator]
    assert embed.footer.text == "2 sources · asked by Likhith"


def test_ask_answer_marks_fallback_and_keyword_mode(now: datetime) -> None:
    answer = ProseAnswer("A.", [], provider="groq", keyword_only=True)
    embed = embeds.ask_answer("Q?", answer, asker="V", now=now)
    assert embed.footer.text == "0 sources · asked by V · via Groq · keyword search only"


def test_ask_facts(now: datetime, golden: object) -> None:
    facts = FactAnswer(
        title="Open pull requests in gitpilot",
        summary="2 open pull requests in gitpilot.",
        lines=[
            FactLine("#14 Add webhook", "https://github.com/v/gitpilot/pull/14", now),
            FactLine("#12 Fix [rate] limit", "https://github.com/v/gitpilot/pull/12", now),
        ],
        url="https://github.com/v/gitpilot",
    )
    embed = embeds.ask_facts("list open PRs in gitpilot", facts, asker="V", now=now)
    golden("ask_facts", embed.to_dict())  # type: ignore[operator]
    assert "[#12 Fix (rate) limit]" in (embed.fields[0].value or "")


def test_ask_not_found(now: datetime, golden: object) -> None:
    result = NotFound(["Name the repo, or pick one with the `repo` option."])
    embed = embeds.ask_not_found("Weather in Paris?", result, asker="V", now=now)
    golden("ask_not_found", embed.to_dict())  # type: ignore[operator]
    assert embed.colour == embeds.Color.WARN
