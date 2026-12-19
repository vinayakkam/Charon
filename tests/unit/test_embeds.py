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
    assert embed.title == "All systems running"
    assert "🟢" not in str(embed.to_dict())  # no emoji status dots


def test_status_degraded_when_schema_behind(now: datetime, golden: object) -> None:
    embed = embeds.status(make_report(db_revision=None, ai_key_configured=False), now=now)
    golden("status_degraded", embed.to_dict())  # type: ignore[operator]
    assert embed.colour == embeds.Color.WARN
    assert "**Out of date**" in (embed.fields[1].value or "")
    assert "expected 0001" in (embed.fields[1].value or "")


def test_status_db_unreachable(now: datetime) -> None:
    embed = embeds.status(
        make_report(
            db_ok=False, db_latency_ms=None, db_revision=None, db_error="ConnectionRefused"
        ),
        now=now,
    )
    assert (embed.fields[1].value or "") == "**Unreachable**\nConnectionRefused"


def test_error_is_red_two_sentences(now: datetime, golden: object) -> None:
    embed = embeds.error("Nothing indexed matches.", "Add a repo name and try again.", now=now)
    golden("error", embed.to_dict())  # type: ignore[operator]
    assert embed.colour == embeds.Color.ERROR
    assert embed.description == "Nothing indexed matches.\nAdd a repo name and try again."


def test_author_line_names_feature(now: datetime) -> None:
    embed = embeds.base("Answer", "Q", embeds.Color.BRAND, now=now)
    assert embed.author.name == "Answer"  # Discord already shows the bot's name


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
    assert embeds.page_footer(1, 3, "7 decisions") == "7 decisions · Page 1 of 3"
    assert embeds.page_footer(1, 1, "7 decisions") == "7 decisions"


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
    assert "<#2> — 1 message, reading history" in (pages[0].description or "")


def test_channels_list_paginates(now: datetime) -> None:
    channels = [ChannelInfo(i, f"c{i}", None, True, 0) for i in range(23)]
    pages = embeds.channels_pages(channels, now=now)
    assert len(pages) == 3
    assert pages[0].footer.text == "0 messages indexed · Page 1 of 3"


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
    assert embed.footer.text == "Asked by Likhith"
    assert "1. [charon PR #57: durable reminders]" in (embed.fields[0].value or "")


def test_ask_answer_marks_fallback_and_keyword_mode(now: datetime) -> None:
    answer = ProseAnswer("A.", [], provider="groq", keyword_only=True)
    embed = embeds.ask_answer("Q?", answer, asker="V", now=now)
    assert embed.footer.text == "Asked by V · Answered by Groq · Keyword search only"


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
    assert "- [#12 Fix (rate) limit]" in (embed.description or "")
    assert embed.fields == []  # no blank-named spacer fields


def test_ask_not_found(now: datetime, golden: object) -> None:
    result = NotFound(["Name the repo, or pick one with the `repo` option."])
    embed = embeds.ask_not_found("Weather in Paris?", result, asker="V", now=now)
    golden("ask_not_found", embed.to_dict())  # type: ignore[operator]
    assert embed.colour == embeds.Color.WARN


# --- Phase 5: meetings ------------------------------------------------------------

from datetime import date as _date  # noqa: E402
from types import SimpleNamespace  # noqa: E402


def _meeting(**kw: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "id": 7, "title": "Sprint sync", "held_on": _date(2026, 12, 16), "status": "done",
        "summary": ["Hybrid retrieval merged in charon.", "Website launch moves to 22 Dec."],
        "decisions": ["Use Neon for the production DB."], "error": None,
        "uploaded_by_name": "Khushi", "transcript_provider": "gemini", "guild_id": 1,
        "posted_channel_id": 2, "posted_message_id": 3,
    }  # fmt: skip
    values.update(kw)
    return SimpleNamespace(**values)


def _action(i: int, **kw: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "id": i, "task": f"Task {i}", "owner_discord_id": None, "owner_name": None,
        "due_on": None, "due_text": None, "status": "open",
    }  # fmt: skip
    values.update(kw)
    return SimpleNamespace(**values)


def test_meeting_summary(now: datetime, golden: object) -> None:
    actions = [
        _action(14, task="Wire the GitHub webhook", owner_discord_id=42,
                due_on=_date(2026, 12, 20)),
        _action(15, task="Update the README", owner_name="Rahul", due_text="soon"),
        _action(16, task="Book the room"),
    ]  # fmt: skip
    embed = embeds.meeting_summary(_meeting(), actions, now=now)
    golden("meeting_summary", embed.to_dict())  # type: ignore[operator]
    value = embed.fields[1].value or ""
    assert "`#14` Wire the GitHub webhook — <@42>, due <t:" in value
    assert "`#15` Update the README — Rahul (not matched to a member), due “soon”" in value
    assert "`#16` Book the room — no owner" in value
    assert (embed.description or "").startswith("Held <t:")


def test_meeting_summary_overflow_says_how_many_more(now: datetime) -> None:
    actions = [_action(i, task="A long task description " * 4) for i in range(40)]
    embed = embeds.meeting_summary(_meeting(), actions, now=now)
    assert any("more in `/meeting summary meeting:7`" in (f.value or "") for f in embed.fields)


def test_needs_review_card(now: datetime) -> None:
    embed = embeds.meeting_summary(
        _meeting(status="needs_review", error="every provider busy"), [], now=now
    )
    assert embed.colour == embeds.Color.WARN
    assert "searchable with `/ask`" in (embed.description or "")


def test_actions_grouping(now: datetime, golden: object) -> None:
    today = _date(2026, 12, 16)
    m = _meeting()
    items = [
        (_action(1, due_on=_date(2026, 12, 14)), m),  # overdue
        (_action(2, due_on=_date(2026, 12, 18)), m),  # this week
        (_action(3, due_on=_date(2027, 1, 5)), m),  # later
        (_action(4), m),  # no date
    ]
    [page] = embeds.actions_pages("Likhith", items, today=today, status="open", now=now)
    golden("actions_page", page.to_dict())  # type: ignore[operator]
    assert [f.name for f in page.fields] == ["Overdue", "Due this week", "Later", "No due date"]
    assert page.footer.text == "4 open · 1 overdue"
    assert page.colour == embeds.Color.WARN  # overdue work tints the card


def test_no_actions(now: datetime) -> None:
    [page] = embeds.actions_pages("Likhith", [], today=_date(2026, 12, 16), status="open", now=now)
    assert page.title == "No open action items for Likhith"


def test_done_items_are_struck_through() -> None:
    line = embeds.action_line(_action(9, task="Ship it", status="done"), with_owner=False)
    assert line == "`#9` ~~Ship it~~"


# --- repo overview ---------------------------------------------------------------

from charon.services.overview import (  # noqa: E402
    Contributor,
    RecentCommit,
    Release,
    RepoOverview,
    RepoStats,
)


def _overview(**kw: object) -> RepoOverview:
    values: dict[str, object] = {
        "name": "gitpilot", "full_name": "vinayakkam/gitpilot",
        "url": "https://github.com/vinayakkam/gitpilot",
        "what": "A desktop Git manager that explains each step.",
        "how_built": "A Tauri 2 app: React and TypeScript UI over a Rust core.",
        "languages": [("TypeScript", 53), ("Rust", 45), ("CSS", 1)],
        "frameworks": ["Tauri", "React", "Vite"], "other_packages": 29,
        "stats": RepoStats(open_prs=0, merged_prs=31, open_issues=0, commits=412,
                           contributors=[Contributor("vinayakkam", 400), Contributor("pal", 9)],
                           contributor_total=3,
                           latest_commit=("a" * 40, "Add hunk staging", "https://x/c",
                                          now_fixed())),
        "pushed_at": now_fixed(),
        "sources": [("README.md", "https://x/readme"), ("src-tauri/Cargo.toml", "https://x/cargo")],
        "prose_provider": "groq", "stars": 12, "forks": 3, "license": "MIT",
        "topics": ["git", "tauri", "desktop"], "created_at": now_fixed(),
        "avatar_url": "https://avatars.githubusercontent.com/u/1",
        "release": Release("v0.4.0", "https://x/releases/v0.4.0", now_fixed()),
        "recent_commits": [RecentCommit("a" * 40, "Add hunk staging", "vinayakkam", "https://x/c",
                                        now_fixed())],
        "weekly_commits": [2, 5, 9, 0, 14, 22],
        "readme_url": "https://x/readme",
    }  # fmt: skip
    values.update(kw)
    return RepoOverview(**values)  # type: ignore[arg-type]


def now_fixed() -> datetime:
    from tests.conftest import FIXED_NOW

    return FIXED_NOW


def test_repo_overview_with_banner(now: datetime, golden: object) -> None:
    embed = embeds.repo_overview(_overview(), asker="Vinayak", now=now, has_banner=True)
    golden("repo_overview", embed.to_dict())  # type: ignore[operator]
    assert embed.image.url == "attachment://banner.png"
    assert embed.thumbnail.url == "https://avatars.githubusercontent.com/u/1"
    assert embed.colour == discord.Colour(0x3178C6)  # TypeScript blue: the main language
    assert "`git` `tauri` `desktop`" in (embed.description or "")
    names = [f.name for f in embed.fields]
    # The banner already shows languages and headline numbers, so no fields repeat them.
    assert names == ["How it's built", "Built with", "Contributors", "Open work",
                     "Recent commits", "Read from"]  # fmt: skip
    assert [f.inline for f in embed.fields][1:4] == [True, True, True]
    assert "Release [v0.4.0]" in (embed.fields[3].value or "")
    assert embed.footer.text == "MIT · Since Dec 2026 · Summary by Groq · Asked by Vinayak"


def test_repo_overview_without_banner_shows_numbers(now: datetime) -> None:
    embed = embeds.repo_overview(_overview(), asker="V", now=now, has_banner=False)
    names = [f.name for f in embed.fields]
    assert "Languages" in names
    assert "**412** commits" in (embed.fields[names.index("Open work")].value or "")
    assert not embed.image.url


def test_repo_overview_sparse(now: datetime) -> None:
    embed = embeds.repo_overview(
        _overview(what="", how_built="", frameworks=[], other_packages=0, sources=[], topics=[],
                  recent_commits=[], release=None, license=None),
        asker="V", now=now,
    )  # fmt: skip
    assert embed.description == "No description or README yet."
    assert "No manifest found" in [f.value for f in embed.fields]
    assert "Recent activity" in [f.name for f in embed.fields]


def test_banner_renders_png() -> None:
    from charon.bot.banner import HEIGHT, WIDTH, render_repo_banner

    png = render_repo_banner(_overview())
    assert png.startswith(b"\x89PNG")
    from io import BytesIO

    from PIL import Image

    with Image.open(BytesIO(png)) as image:
        assert image.size == (WIDTH, HEIGHT)


def test_banner_handles_missing_data() -> None:
    from charon.bot.banner import render_repo_banner

    sparse = _overview(languages=[], weekly_commits=[], what="", full_name="a/" + "x" * 80)
    assert render_repo_banner(sparse).startswith(b"\x89PNG")


# --- Phase 6: decisions ----------------------------------------------------------


def _decision(i: int, **kw: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "id": i, "topic": "database", "statement": "Use Neon Postgres for production data.",
        "decided_on": _date(2026, 11, 2), "source_kind": "discord",
        "url": f"https://discord.com/channels/1/2/{i}", "author_name": "Khushi",
        "superseded_by": None,
    }  # fmt: skip
    values.update(kw)
    return SimpleNamespace(**values)


def test_decisions_page(now: datetime, golden: object) -> None:
    newer = _decision(
        15, statement="Use Supabase Postgres for production data.", decided_on=_date(2026, 12, 14)
    )
    older = _decision(12, superseded_by=15)
    meeting = _decision(9, topic="", source_kind="meeting", author_name="Meeting: Sprint sync",
                        statement="Post the digest every Monday at 10:00.")  # fmt: skip
    [page] = embeds.decisions_pages("database", [newer, older, meeting], {15: newer},
                                    asker="Vinayak", now=now)  # fmt: skip
    golden("decisions_page", page.to_dict())  # type: ignore[operator]
    assert page.title == "Decisions about “database”"
    assert (page.fields[1].value or "").startswith("**Superseded** by `#15` on <t:")
    assert "`#9` — <t:" in (page.fields[2].value or "")  # no topic tag when there isn't one
    assert ", Sprint sync" in (page.fields[2].value or "")
    assert page.footer.text == "3 decisions · 2 in effect · newest first · Asked by Vinayak"


def test_decisions_empty(now: datetime) -> None:
    [page] = embeds.decisions_pages(None, [], {}, asker="V", now=now)
    assert page.title == "Recent decisions"
    assert page.colour == embeds.Color.WARN
    assert page.fields[0].name == "Where decisions come from"
