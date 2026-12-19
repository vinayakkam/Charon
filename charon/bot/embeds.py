"""Every embed Charon sends is built here. Cogs pass data in; they never build embeds.

Design rules (PLAN.md §4):
- Author line names the feature ("Charon · Status"), title names the subject.
- Colour comes from `Color` tokens only.
- Masked links, Discord timestamps, footer carries context.
- Discord limits are checked here. Titles may be shortened with "…"; anything else
  that doesn't fit raises, so the caller paginates instead of losing content.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

import discord

from charon.services.ask import NotFound, ProseAnswer
from charon.services.channels import ChannelInfo
from charon.services.facts import FactAnswer
from charon.services.status import StatusReport, format_duration

BRAND_NAME = "Charon"


class Color:
    BRAND = discord.Colour(0x7C6CF2)
    SUCCESS = discord.Colour(0x2EA043)
    WARN = discord.Colour(0xD29922)
    ERROR = discord.Colour(0xCF222E)
    PR_OPEN = discord.Colour(0x2DA44E)
    PR_MERGED = discord.Colour(0x8250DF)
    PR_CLOSED = discord.Colour(0xCF222E)
    PR_REVIEW = discord.Colour(0xBF8700)
    MEETING = discord.Colour(0x0969DA)
    DIGEST = discord.Colour(0x1F6FEB)


class Limit:
    TITLE = 256
    DESCRIPTION = 4096
    FIELDS = 25
    FIELD_NAME = 256
    FIELD_VALUE = 1024
    FOOTER = 2048
    AUTHOR = 256
    TOTAL = 6000


class EmbedTooLargeError(ValueError):
    """Content doesn't fit one embed. Split it into pages instead."""


def shorten(text: str, limit: int) -> str:
    """Cut at a word boundary and mark it, for titles and labels only."""
    if len(text) <= limit:
        return text
    cut = text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,.;:")
    return (cut or text[: limit - 1]) + "…"


def masked_link(label: str, url: str) -> str:
    # Square brackets inside the label break Discord's link syntax.
    safe = label.replace("[", "(").replace("]", ")")
    return f"[{safe}]({url})"


def timestamp(moment: datetime, style: str = "R") -> str:
    """Discord renders this in each reader's own timezone. Styles: R relative, D date, f full."""
    return f"<t:{int(moment.timestamp())}:{style}>"


def _total_length(embed: discord.Embed) -> int:
    total = len(embed.title or "") + len(embed.description or "")
    total += len(embed.footer.text or "") + len(embed.author.name or "")
    for field in embed.fields:
        total += len(field.name or "") + len(field.value or "")
    return total


def validate(embed: discord.Embed) -> discord.Embed:
    problems = []
    if len(embed.description or "") > Limit.DESCRIPTION:
        problems.append("description")
    if len(embed.fields) > Limit.FIELDS:
        problems.append("field count")
    for field in embed.fields:
        if len(field.name or "") > Limit.FIELD_NAME or len(field.value or "") > Limit.FIELD_VALUE:
            problems.append(f"field {field.name!r}")
    if len(embed.footer.text or "") > Limit.FOOTER:
        problems.append("footer")
    if _total_length(embed) > Limit.TOTAL:
        problems.append("total size")
    if problems:
        raise EmbedTooLargeError("Embed over Discord limits: " + ", ".join(problems))
    return embed


def base(
    feature: str,
    title: str | None,
    color: discord.Colour,
    *,
    now: datetime,
    icon_url: str | None = None,
    description: str | None = None,
    url: str | None = None,
) -> discord.Embed:
    embed = discord.Embed(
        title=shorten(title, Limit.TITLE) if title else None,
        description=description,
        color=color,
        url=url,
        timestamp=now,
    )
    embed.set_author(name=f"{BRAND_NAME} · {feature}", icon_url=icon_url)
    return embed


# --- generic -----------------------------------------------------------------


def error(what_happened: str, what_to_do: str, *, now: datetime) -> discord.Embed:
    """Red, one sentence each. Always sent ephemeral."""
    embed = base("Error", None, Color.ERROR, now=now, description=f"{what_happened}\n{what_to_do}")
    return validate(embed)


def success(title: str, detail: str | None, *, now: datetime) -> discord.Embed:
    return validate(base("Done", title, Color.SUCCESS, now=now, description=detail))


# --- /help -------------------------------------------------------------------


@dataclass(frozen=True)
class HelpEntry:
    usage: str  # "/admin status" or "/ask question [repo]"
    description: str
    admin_only: bool = False


def help_menu(
    entries: Sequence[HelpEntry], *, now: datetime, icon_url: str | None = None
) -> discord.Embed:
    member = [e for e in entries if not e.admin_only]
    admin = [e for e in entries if e.admin_only]

    embed = base(
        "Help",
        "Commands",
        Color.BRAND,
        now=now,
        icon_url=icon_url,
        description="Answers come only from DevNation's GitHub, Discord and meetings, "
        "with a link to each source.",
    )
    for entry in member:
        embed.add_field(name=f"`{entry.usage}`", value=entry.description, inline=False)
    if admin:
        lines = "\n".join(f"`{e.usage}`: {e.description}" for e in admin)
        embed.add_field(name="Admin", value=lines, inline=False)

    count = len(member) + len(admin)
    embed.set_footer(text=f"{count} command{'s' if count != 1 else ''} · [optional] arguments")
    return validate(embed)


# --- /admin status -----------------------------------------------------------


def _dot(ok: bool) -> str:
    return "🟢" if ok else "🔴"


def status(report: StatusReport, *, now: datetime, icon_url: str | None = None) -> discord.Embed:
    color = Color.SUCCESS if report.healthy else Color.WARN
    embed = base(
        "Status", "Operational" if report.healthy else "Degraded", color, now=now, icon_url=icon_url
    )

    latency = (
        f"{report.gateway_latency_ms:.0f} ms" if report.gateway_latency_ms is not None else "—"
    )
    embed.add_field(
        name="Bot",
        value=f"Uptime {format_duration(report.uptime)}\nGateway {latency}\n"
        f"{report.command_count} commands in {report.guild_name}",
        inline=True,
    )

    if not report.db_ok:
        db_value = f"{_dot(False)} Unreachable ({report.db_error})"
    elif not report.db_current:
        db_value = (
            f"{_dot(False)} Revision {report.db_revision or 'none'}, "
            f"expected {report.db_expected_revision}"
        )
    else:
        db_value = f"{_dot(True)} {report.db_latency_ms:.0f} ms\nRevision {report.db_revision}"
    embed.add_field(name="Database", value=db_value, inline=True)

    embed.add_field(
        name="Scheduler",
        value=f"{_dot(report.scheduler_running)} "
        f"{'Running' if report.scheduler_running else 'Stopped'}\n"
        f"{report.scheduled_jobs} job{'s' if report.scheduled_jobs != 1 else ''}",
        inline=True,
    )

    key_state = "key set" if report.ai_key_configured else "no key"
    paused = report.ai_paused_until is not None
    ai_value = (
        f"{_dot(report.ai_key_configured and not paused)} {report.ai_provider.title()} · "
        f"{key_state}\nChat `{report.ai_chat_model}`\nEmbeddings `{report.ai_embedding_model}`"
        f"\nAnswers via {report.ai_chat_chain}"
    )
    if report.ai_fallbacks:
        ai_value += f" · {_plural(report.ai_fallbacks, 'fallback')} so far"
    if report.ai_paused_until is not None:
        ai_value += f"\nDaily embedding quota used up · resumes {timestamp(report.ai_paused_until)}"
    embed.add_field(name="AI", value=ai_value, inline=False)

    if report.github_auth == "off":
        github_value = "Off (needs GEMINI_API_KEY)"
    else:
        auth = "token" if report.github_auth == "token" else "no token, 60 req/h"
        state = (
            "syncing now"
            if report.github_running
            else (
                f"last sync {timestamp(report.github_last_sync)}"
                if report.github_last_sync
                else "not synced yet"
            )
        )
        rate = (
            f"\nAPI {report.github_rate_remaining:,}/{report.github_rate_limit:,} left"
            if report.github_rate_remaining is not None and report.github_rate_limit
            else ""
        )
        github_value = f"{report.github_repos} repos · {auth}\n{state}{rate}"
    embed.add_field(name="GitHub", value=github_value, inline=False)

    embed.add_field(
        name="Index",
        value=f"{report.index_sources:,} sources · {report.index_chunks:,} chunks",
        inline=False,
    )

    embed.set_footer(text=f"v{report.version} · {report.environment}")
    return validate(embed)


# --- /admin channels ---------------------------------------------------------


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def channels_pages(
    channels: Sequence[ChannelInfo], *, now: datetime, icon_url: str | None = None
) -> list[discord.Embed]:
    if not channels:
        embed = base(
            "Channels",
            "No channels indexed",
            Color.WARN,
            now=now,
            icon_url=icon_url,
            description="Charon isn't reading any channel yet.\n"
            "Add one with `/admin channels add`.",
        )
        return [validate(embed)]

    pages: list[discord.Embed] = []
    groups = chunk(channels, 10)
    total = sum(c.indexed_messages for c in channels)
    for number, group in enumerate(groups, start=1):
        lines = []
        for channel in group:
            state = "up to date" if channel.backfill_done else "reading history"
            count = _plural(channel.indexed_messages, "message")
            lines.append(f"<#{channel.channel_id}> · {count} · {state}")
        embed = base(
            "Channels",
            f"Indexed channels ({len(channels)})",
            Color.BRAND,
            now=now,
            icon_url=icon_url,
            description="\n".join(lines),
        )
        embed.set_footer(
            text=page_footer(number, len(groups), f"{_plural(total, 'message')} indexed")
            if len(groups) > 1
            else f"{_plural(total, 'message')} indexed"
        )
        pages.append(validate(embed))
    return pages


def channel_added(channel_id: int, *, already: bool, now: datetime) -> discord.Embed:
    if already:
        return success(
            "Already indexed",
            f"Charon is already reading <#{channel_id}>.",
            now=now,
        )
    return success(
        "Channel added",
        f"Charon now reads <#{channel_id}>.\n"
        "Past messages are indexed in the background; new ones as they're posted.",
        now=now,
    )


def channel_removed(channel_id: int, removed: int, *, now: datetime) -> discord.Embed:
    return success(
        "Channel removed",
        f"Charon stopped reading <#{channel_id}> and deleted "
        f"{_plural(removed, 'indexed message')}.",
        now=now,
    )


# --- /optout /optin -------------------------------------------------------------


def optout_confirm(indexed: int, *, now: datetime) -> discord.Embed:
    embed = base(
        "Privacy",
        "Opt out of indexing?",
        Color.WARN,
        now=now,
        description=f"Charon will delete {_plural(indexed, 'indexed message')} of yours "
        "and stop reading new ones.\n"
        "You can opt back in with `/optin`, but deleted history isn't restored.",
    )
    return validate(embed)


def optout_done(removed: int, *, now: datetime) -> discord.Embed:
    return success(
        "Opted out",
        f"Deleted {_plural(removed, 'indexed message')}. "
        "Charon won't index your messages from now on.",
        now=now,
    )


def optout_already(*, now: datetime) -> discord.Embed:
    return success(
        "Already opted out",
        "Charon isn't indexing your messages. `/optin` turns it back on.",
        now=now,
    )


def optout_cancelled(*, now: datetime) -> discord.Embed:
    return validate(
        base("Privacy", "Cancelled", Color.BRAND, now=now, description="Nothing changed.")
    )


def optin_done(*, was_opted_out: bool, now: datetime) -> discord.Embed:
    if not was_opted_out:
        return success("Nothing to change", "Your messages are already indexed.", now=now)
    return success(
        "Opted in",
        "Charon will index your new messages in indexed channels. "
        "History deleted when you opted out isn't restored.",
        now=now,
    )


# --- /ask -------------------------------------------------------------------------

_KIND_LABEL = {
    "github_pr": "PR", "github_issue": "Issue", "github_commit": "Commit",
    "github_readme": "README", "github_doc": "Doc", "github_file": "File",
    "discord_message": "Discord", "meeting_transcript": "Meeting", "decision": "Decision",
}  # fmt: skip
_PROVIDER_LABEL = {"gemini": "Gemini", "groq": "Groq", "openrouter": "OpenRouter"}


def _asked_by(asker: str) -> str:
    return f"asked by {asker}"


def ask_answer(
    question: str, answer: ProseAnswer, *, asker: str, now: datetime, icon_url: str | None = None
) -> discord.Embed:
    embed = base(
        "Answer", question, Color.BRAND, now=now, icon_url=icon_url, description=answer.text
    )
    if answer.sources:
        lines = []
        for number, ref in enumerate(answer.sources, start=1):
            kind = _KIND_LABEL.get(ref.kind, "Source")
            when = f" · {timestamp(ref.when, 'D')}" if ref.when else ""
            lines.append(f"{number}. {kind} · {masked_link(ref.label, ref.url)}{when}")
        embed.add_field(name="Sources", value="\n".join(lines), inline=False)

    footer = [_plural(len(answer.sources), "source"), _asked_by(asker)]
    if answer.provider != "gemini":
        footer.append(f"via {_PROVIDER_LABEL.get(answer.provider, answer.provider)}")
    if answer.keyword_only:
        footer.append("keyword search only")
    embed.set_footer(text=" · ".join(footer))
    return validate(embed)


def ask_facts(
    question: str, facts: FactAnswer, *, asker: str, now: datetime, icon_url: str | None = None
) -> discord.Embed:
    embed = base(
        "Answer", facts.title, Color.BRAND, now=now, icon_url=icon_url, url=facts.url,
        description=facts.summary,
    )  # fmt: skip
    if facts.lines:
        rows = []
        for line in facts.lines:
            text = masked_link(shorten(line.text, 90), line.url) if line.url else line.text
            when = f" · {timestamp(line.when)}" if line.when else ""
            rows.append(f"• {text}{when}")
        value = "\n".join(rows)
        while len(value) > Limit.FIELD_VALUE and rows:  # long titles: show fewer rows
            rows.pop()
            value = "\n".join(rows)
        embed.add_field(name="\u200b", value=value, inline=False)
    embed.set_footer(text=f"From GitHub data · {_asked_by(asker)} · {shorten(question, 80)}")
    return validate(embed)


def ask_not_found(
    question: str, result: NotFound, *, asker: str, now: datetime, icon_url: str | None = None
) -> discord.Embed:
    embed = base(
        "Answer", "Not in DevNation's records", Color.WARN, now=now, icon_url=icon_url,
        description="Nothing indexed answers this question.",
    )  # fmt: skip
    if result.suggestions:
        embed.add_field(
            name="Try", value="\n".join(f"• {tip}" for tip in result.suggestions), inline=False
        )
    embed.set_footer(text=f"{_asked_by(asker)} · {shorten(question, 120)}")
    return validate(embed)


def ask_needs_repo(kind: str, *, now: datetime) -> discord.Embed:
    what = {"languages": "a repo's languages", "contributors": "a repo's contributors"}.get(
        kind, "this"
    )
    return error(
        f"To answer {what}, Charon needs to know which repo.",
        "Name it in the question, or pick it with the `repo` option.",
        now=now,
    )


# --- pagination helpers ------------------------------------------------------


def page_footer(page: int, pages: int, extra: str | None = None) -> str:
    text = f"Page {page}/{pages}"
    return f"{text} · {extra}" if extra else text


def chunk[T](items: Sequence[T], size: int) -> list[list[T]]:
    if size <= 0:
        raise ValueError("size must be positive")
    return [list(items[i : i + size]) for i in range(0, len(items), size)] or [[]]
