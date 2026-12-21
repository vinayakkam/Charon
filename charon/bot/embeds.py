"""Every embed Charon sends is built here. Cogs pass data in; they never build embeds.

House style (keep every card consistent with these):
- Author line names the section ("Answer", "Meeting"). The bot's own name is already
  shown by Discord, so it isn't repeated.
- Title names the subject. Description carries the main content.
- Short related facts sit side by side in inline fields (three per row); lists and
  sentences get full-width fields.
- Real markdown lists ("- ") for bullets. Item IDs in `code`. Key numbers in **bold**.
- No emoji or decorative symbols. State is said in words ("Connected", "Overdue").
- " · " joins metadata in footers only; inside content, "—" separates an item from its
  details.
- Footer: who asked or what it's from, plus the page. Never a repeat of the title.
- Colour only from `Color`. Links are masked. Times are Discord timestamps, so each
  reader sees their own timezone.
- Discord limits are enforced here. Titles may be shortened with "…"; anything else
  that doesn't fit raises, so callers paginate instead of silently cutting content.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import discord

from charon.services.ask import NotFound, ProseAnswer
from charon.services.channels import ChannelInfo
from charon.services.digest import DigestReport, Item
from charon.services.facts import FactAnswer
from charon.services.overview import RepoOverview
from charon.services.pr_feed import PrEvent
from charon.services.status import StatusReport, format_duration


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


# --- primitives ---------------------------------------------------------------------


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


_IST = ZoneInfo("Asia/Kolkata")


def day_stamp(day: date, style: str = "D") -> str:
    """A calendar day as a Discord timestamp (noon IST, so no timezone shifts the day)."""
    return timestamp(datetime.combine(day, time(12), _IST), style)


def _plural(n: int, word: str, plural: str | None = None) -> str:
    return f"{n:,} {word if n == 1 else plural or word + 's'}"


def _bullets(lines: Sequence[str]) -> str:
    return "\n".join(f"- {line}" for line in lines)


def _footer(*parts: str | None) -> str:
    return " · ".join(p for p in parts if p)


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
    section: str,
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
    embed.set_author(name=section, icon_url=icon_url)
    return embed


def page_footer(page: int, pages: int, extra: str | None = None) -> str:
    return _footer(extra, f"Page {page} of {pages}" if pages > 1 else None)


def chunk[T](items: Sequence[T], size: int) -> list[list[T]]:
    if size <= 0:
        raise ValueError("size must be positive")
    return [list(items[i : i + size]) for i in range(0, len(items), size)] or [[]]


# --- generic ------------------------------------------------------------------------


def error(what_happened: str, what_to_do: str, *, now: datetime) -> discord.Embed:
    """Red, one sentence each. Always sent ephemeral."""
    return validate(
        base(
            "Something went wrong",
            None,
            Color.ERROR,
            now=now,
            description=f"{what_happened}\n{what_to_do}",
        )
    )


def success(title: str, detail: str | None, *, now: datetime) -> discord.Embed:
    return validate(base("Done", title, Color.SUCCESS, now=now, description=detail))


def alert(title: str, detail: str, *, severity: str, now: datetime) -> discord.Embed:
    """Posted to the alerts channel. Repeats of the same alert are muted for a while."""
    embed = base(
        "Alert",
        title,
        Color.ERROR if severity == "error" else Color.WARN,
        now=now,
        description=detail,
    )
    embed.set_footer(text="Repeats of this alert are muted for 6 hours")
    return validate(embed)


# --- /help --------------------------------------------------------------------------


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
        "What Charon can do",
        Color.BRAND,
        now=now,
        icon_url=icon_url,
        description="Answers come only from DevNation's GitHub, Discord and meetings, "
        "and link to where they came from.",
    )
    if member:
        embed.add_field(
            name="Commands",
            value="\n".join(f"`{e.usage}`\n{e.description}" for e in member),
            inline=False,
        )
    if admin:
        embed.add_field(
            name="Admin",
            value="\n".join(f"`{e.usage}`\n{e.description}" for e in admin),
            inline=False,
        )
    embed.set_footer(text="Arguments in [brackets] are optional")
    return validate(embed)


# --- /admin status ------------------------------------------------------------------


def status(report: StatusReport, *, now: datetime, icon_url: str | None = None) -> discord.Embed:
    color = Color.SUCCESS if report.healthy else Color.WARN
    embed = base(
        "Status",
        "All systems running" if report.healthy else "Needs attention",
        color,
        now=now,
        icon_url=icon_url,
    )

    latency = (
        f"{report.gateway_latency_ms:.0f} ms" if report.gateway_latency_ms is not None else "—"
    )
    embed.add_field(
        name="Bot",
        value=f"**Online**\nUp {format_duration(report.uptime)}\nGateway {latency}",
        inline=True,
    )

    if not report.db_ok:
        db_value = f"**Unreachable**\n{report.db_error}"
    elif not report.db_current:
        db_value = (
            f"**Out of date**\nAt {report.db_revision or 'none'}, "
            f"expected {report.db_expected_revision}"
        )
    else:
        db_value = f"**Connected**\n{report.db_latency_ms:.0f} ms\nRevision {report.db_revision}"
    embed.add_field(name="Database", value=db_value, inline=True)

    embed.add_field(
        name="Scheduler",
        value=f"**{'Running' if report.scheduler_running else 'Stopped'}**\n"
        f"{_plural(report.scheduled_jobs, 'job')}",
        inline=True,
    )

    if not report.ai_key_configured:
        ai_state = "**No key**"
    elif report.ai_paused_until is not None:
        ai_state = f"**Embeddings paused**\nResumes {timestamp(report.ai_paused_until)}"
    else:
        ai_state = "**Ready**"
    ai_value = f"{ai_state}\nAnswers: {report.ai_chat_chain}\nMeetings: {report.ai_meeting_chain}"
    if report.ai_fallbacks:
        ai_value += f"\n{_plural(report.ai_fallbacks, 'fallback answer')}"
    embed.add_field(name="AI", value=ai_value, inline=True)

    if report.github_auth == "off":
        github_value = "**Off**\nNeeds GEMINI_API_KEY"
    else:
        if report.github_running:
            sync = "**Syncing now**"
        elif report.github_last_sync:
            sync = f"**Synced** {timestamp(report.github_last_sync)}"
        else:
            sync = "**Not synced yet**"
        lines = [sync, _plural(report.github_repos, "repo")]
        if report.github_auth != "token":
            lines.append("No token (60 requests/h)")
        elif report.github_rate_remaining is not None and report.github_rate_limit:
            lines.append(
                f"{report.github_rate_remaining:,} of {report.github_rate_limit:,} requests left"
            )
        github_value = "\n".join(lines)
    embed.add_field(name="GitHub", value=github_value, inline=True)

    embed.add_field(
        name="Index",
        value=f"**{report.index_sources:,}** sources\n**{report.index_chunks:,}** chunks",
        inline=True,
    )
    embed.add_field(
        name="Models",
        value=f"Chat `{report.ai_chat_model}`\nEmbeddings `{report.ai_embedding_model}`",
        inline=False,
    )
    embed.set_footer(
        text=_footer(
            f"v{report.version}",
            report.environment,
            report.guild_name,
            _plural(report.command_count, "command"),
        )
    )
    return validate(embed)


# --- /admin channels ----------------------------------------------------------------


def channels_pages(
    channels: Sequence[ChannelInfo], *, now: datetime, icon_url: str | None = None
) -> list[discord.Embed]:
    if not channels:
        return [
            validate(
                base(
                    "Channels",
                    "No channels indexed yet",
                    Color.WARN,
                    now=now,
                    icon_url=icon_url,
                    description="Add one with `/admin channels add`.",
                )
            )
        ]

    total = sum(c.indexed_messages for c in channels)
    groups = chunk(channels, 10)
    pages: list[discord.Embed] = []
    for number, group in enumerate(groups, start=1):
        lines = [
            f"<#{c.channel_id}> — {_plural(c.indexed_messages, 'message')}"
            + ("" if c.backfill_done else ", reading history")
            for c in group
        ]
        embed = base(
            "Channels",
            f"Indexed channels ({len(channels)})",
            Color.BRAND,
            now=now,
            icon_url=icon_url,
            description="\n".join(lines),
        )
        embed.set_footer(text=page_footer(number, len(groups), f"{total:,} messages indexed"))
        pages.append(validate(embed))
    return pages


def channel_added(channel_id: int, *, already: bool, now: datetime) -> discord.Embed:
    if already:
        return success("Already indexed", f"Charon already reads <#{channel_id}>.", now=now)
    return success(
        "Channel added",
        f"Charon now reads <#{channel_id}>. Past messages are indexed in the background, "
        "new ones as they're posted.",
        now=now,
    )


def channel_removed(channel_id: int, removed: int, *, now: datetime) -> discord.Embed:
    return success(
        "Channel removed",
        f"Charon stopped reading <#{channel_id}> and deleted "
        f"{_plural(removed, 'indexed message')}.",
        now=now,
    )


# --- /optout /optin -----------------------------------------------------------------


def optout_confirm(indexed: int, *, now: datetime) -> discord.Embed:
    return validate(
        base(
            "Privacy",
            "Opt out of indexing?",
            Color.WARN,
            now=now,
            description=f"Charon will delete {_plural(indexed, 'indexed message')} of yours and "
            "stop reading new ones.\nYou can opt back in with `/optin`; deleted history isn't "
            "restored.",
        )
    )


def optout_done(removed: int, *, now: datetime) -> discord.Embed:
    return success(
        "Opted out",
        f"Deleted {_plural(removed, 'indexed message')}. Charon won't index your messages "
        "from now on.",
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
        "Charon will index your new messages. History deleted when you opted out isn't restored.",
        now=now,
    )


# --- /ask ---------------------------------------------------------------------------

_KIND_LABEL = {
    "github_pr": "Pull request",
    "github_issue": "Issue",
    "github_commit": "Commit",
    "github_readme": "README",
    "github_doc": "Docs",
    "github_file": "Code",
    "discord_message": "Discord",
    "meeting_transcript": "Meeting",
    "decision": "Decision",
}
_PROVIDER_LABEL = {"gemini": "Gemini", "groq": "Groq", "openrouter": "OpenRouter"}


def _asked_by(asker: str) -> str:
    return f"Asked by {asker}"


def ask_answer(
    question: str, answer: ProseAnswer, *, asker: str, now: datetime, icon_url: str | None = None
) -> discord.Embed:
    embed = base(
        "Answer", question, Color.BRAND, now=now, icon_url=icon_url, description=answer.text
    )
    if answer.sources:
        lines = []
        for number, ref in enumerate(answer.sources, start=1):
            meta = _KIND_LABEL.get(ref.kind, "Source")
            if ref.when:
                meta += f", {timestamp(ref.when, 'D')}"
            lines.append(f"{number}. {masked_link(shorten(ref.label, 80), ref.url)} — {meta}")
        embed.add_field(name="Sources", value="\n".join(lines), inline=False)
    embed.set_footer(
        text=_footer(
            _asked_by(asker),
            f"Answered by {_PROVIDER_LABEL.get(answer.provider, answer.provider)}"
            if answer.provider != "gemini"
            else None,
            "Keyword search only" if answer.keyword_only else None,
        )
    )
    return validate(embed)


def ask_facts(
    question: str, facts: FactAnswer, *, asker: str, now: datetime, icon_url: str | None = None
) -> discord.Embed:
    rows = []
    for line in facts.lines:
        text = masked_link(shorten(line.text, 90), line.url) if line.url else line.text
        rows.append(f"{text} — {timestamp(line.when)}" if line.when else text)
    body = facts.summary
    if rows:
        listing = _bullets(rows)
        while len(body) + len(listing) + 2 > Limit.DESCRIPTION and rows:
            rows.pop()  # very long titles: show fewer rows rather than break the card
            listing = _bullets(rows)
        body += "\n\n" + listing
    embed = base(
        "Answer",
        facts.title,
        Color.BRAND,
        now=now,
        icon_url=icon_url,
        url=facts.url,
        description=body,
    )
    embed.set_footer(text=_footer(_asked_by(asker), "From GitHub data"))
    return validate(embed)


def ask_not_found(
    question: str, result: NotFound, *, asker: str, now: datetime, icon_url: str | None = None
) -> discord.Embed:
    embed = base(
        "Answer",
        "Not in DevNation's records",
        Color.WARN,
        now=now,
        icon_url=icon_url,
        description=f"Nothing indexed answers “{shorten(question, 200)}”.",
    )
    if result.suggestions:
        embed.add_field(name="Try", value=_bullets(result.suggestions), inline=False)
    embed.set_footer(text=_asked_by(asker))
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


BANNER_FILENAME = "banner.png"


def repo_overview(
    overview: RepoOverview,
    *,
    asker: str,
    now: datetime,
    icon_url: str | None = None,
    has_banner: bool = False,
) -> discord.Embed:
    """The banner image carries name, languages and headline numbers; the fields add
    what an image can't: prose, linked people and commits, and where it came from."""
    from charon.bot.banner import language_color  # keep Pillow out of plain imports

    main_language = overview.languages[0][0] if overview.languages else None
    description = overview.what or "No description or README yet."
    if overview.topics:
        description += "\n\n" + " ".join(f"`{topic}`" for topic in overview.topics)
    embed = base(
        "Repository",
        overview.full_name,
        discord.Colour(int(language_color(main_language).lstrip("#"), 16)),
        now=now,
        icon_url=icon_url,
        url=overview.url,
        description=description,
    )
    if overview.avatar_url:
        embed.set_thumbnail(url=overview.avatar_url)
    if has_banner:
        embed.set_image(url=f"attachment://{BANNER_FILENAME}")

    if overview.how_built:
        embed.add_field(name="How it's built", value=overview.how_built, inline=False)

    stats = overview.stats
    if not has_banner:  # without the image, the numbers it shows go in fields instead
        languages = "\n".join(f"{lang} {pct}%" for lang, pct in overview.languages) or "Unknown"
        embed.add_field(name="Languages", value=languages, inline=True)

    built_with = "\n".join(overview.frameworks[:8])
    if overview.other_packages:
        built_with += f"\n+{_plural(overview.other_packages, 'more package')}"
    embed.add_field(name="Built with", value=built_with.strip() or "No manifest found", inline=True)

    if stats.contributors:
        people = [
            masked_link(c.login, f"https://github.com/{c.login}")
            + f" — {_plural(c.commits, 'commit')}"
            for c in stats.contributors
        ]
        extra = stats.contributor_total - len(stats.contributors)
        if extra > 0:
            people.append(f"and {_plural(extra, 'other')}")
        embed.add_field(name="Contributors", value="\n".join(people), inline=True)

    work = [f"**{stats.open_prs}** open PRs", f"**{stats.open_issues}** open issues"]
    if not has_banner:
        work += [f"**{stats.merged_prs}** merged PRs", f"**{stats.commits:,}** commits"]
    if overview.release:
        when = f", {timestamp(overview.release.when, 'D')}" if overview.release.when else ""
        work.append(f"Release {masked_link(overview.release.tag, overview.release.url)}{when}")
    embed.add_field(name="Open work", value="\n".join(work), inline=True)

    if overview.recent_commits:
        lines = []
        for commit in overview.recent_commits:
            details = ", ".join(
                part
                for part in (commit.author, timestamp(commit.when) if commit.when else None)
                if part
            )
            lines.append(f"{masked_link(shorten(commit.title, 72), commit.url)} — {details}")
        embed.add_field(name="Recent commits", value="\n".join(lines), inline=False)
    elif overview.pushed_at:
        embed.add_field(
            name="Recent activity", value=f"Last push {timestamp(overview.pushed_at)}", inline=False
        )

    if overview.sources:
        embed.add_field(
            name="Read from",
            value=" · ".join(masked_link(label, url) for label, url in overview.sources),
            inline=False,
        )
    provider = overview.prose_provider
    embed.set_footer(
        text=_footer(
            overview.license,
            f"Since {overview.created_at:%b %Y}" if overview.created_at else None,
            f"Summary by {_PROVIDER_LABEL.get(provider, provider)}"
            if provider and provider != "gemini"
            else None,
            _asked_by(asker),
        )
    )
    return validate(embed)


# --- /decisions ---------------------------------------------------------------------

_DECISION_SOURCE = {"discord": "#decisions", "meeting": "Meeting", "github": "GitHub"}


def decision_meta(decision: Any) -> str:
    """`#12` `database` — 14 Dec 2026, #decisions, by Khushi"""
    tag = f" `{decision.topic}`" if decision.topic else ""
    source = masked_link(_DECISION_SOURCE.get(decision.source_kind, "Source"), decision.url)
    by = f", by {decision.author_name}" if decision.author_name else ""
    if decision.source_kind == "meeting":
        by = f", {shorten(decision.author_name or '', 60)}".replace("Meeting: ", "")
    return f"`#{decision.id}`{tag} — {day_stamp(decision.decided_on)}, {source}{by}"


def decisions_pages(
    topic: str | None,
    decisions: Sequence[Any],
    replaced_by: dict[int, Any],
    *,
    asker: str,
    now: datetime,
    icon_url: str | None = None,
) -> list[discord.Embed]:
    title = f"Decisions about “{shorten(topic, 80)}”" if topic else "Recent decisions"
    if not decisions:
        embed = base(
            "Decisions",
            title,
            Color.WARN,
            now=now,
            icon_url=icon_url,
            description="No decision on record matches this yet.",
        )
        embed.add_field(
            name="Where decisions come from",
            value=_bullets(
                [
                    "Messages in the decisions channel",
                    "Meetings uploaded with `/meeting upload`",
                    "GitHub issues and PRs labelled `decision`",
                ]
            ),
            inline=False,
        )
        embed.set_footer(text=_asked_by(asker))
        return [validate(embed)]

    active = sum(1 for d in decisions if d.superseded_by is None)
    summary = _footer(_plural(len(decisions), "decision"), f"{active} in effect", "newest first")
    groups = chunk(decisions, 5)
    pages = []
    for number, group in enumerate(groups, start=1):
        embed = base("Decisions", title, Color.BRAND, now=now, icon_url=icon_url)
        for decision in group:
            value = decision_meta(decision)
            newer = replaced_by.get(decision.superseded_by) if decision.superseded_by else None
            if newer is not None:
                value = (
                    f"**Superseded** by `#{newer.id}` on {day_stamp(newer.decided_on)}\n" + value
                )
            embed.add_field(name=shorten(decision.statement, 250), value=value, inline=False)
        embed.set_footer(text=page_footer(number, len(groups), _footer(summary, _asked_by(asker))))
        pages.append(validate(embed))
    return pages


# --- PR feed -----------------------------------------------------------------------

_PR_COLOR = {
    "opened": Color.PR_OPEN,
    "ready": Color.PR_OPEN,
    "reopened": Color.PR_OPEN,
    "merged": Color.PR_MERGED,
    "closed": Color.PR_CLOSED,
    "review": Color.PR_REVIEW,
}
_PR_VERB = {
    "opened": "opened a pull request",
    "ready": "marked a pull request ready for review",
    "merged": "merged a pull request",
    "closed": "closed a pull request",
    "reopened": "reopened a pull request",
    "review": "requested a review",
}
_PR_LABEL = {
    "opened": "Opened",
    "ready": "Ready for review",
    "merged": "Merged",
    "closed": "Closed",
    "reopened": "Reopened",
    "review": "Review requested",
}


def pr_card(event: PrEvent, *, compact: bool = False) -> discord.Embed:
    """A full card for a PR's first appearance; a compact one for later events, which is
    sent as a reply to the first card so a PR reads as one thread."""
    who = event.actor if event.kind in ("merged", "closed", "reopened", "review") else event.author
    embed = discord.Embed(
        title=shorten(f"#{event.number} {event.title}", Limit.TITLE),
        url=event.url,
        color=_PR_COLOR[event.kind],
        timestamp=event.when,
    )
    embed.set_author(
        name=f"{who or event.author or 'Someone'} {_PR_VERB[event.kind]}",
        icon_url=event.author_avatar if who in (None, event.author) else None,
        url=event.author_url if who in (None, event.author) else None,
    )
    repo_name = event.repo.split("/", 1)[-1]
    repo_link = masked_link(repo_name, f"https://github.com/{event.repo}")

    if compact:
        detail = {
            "merged": f"Merged into `{event.base}`" if event.base else "Merged",
            "closed": "Closed without merging",
            "reopened": "Reopened",
            "ready": "No longer a draft",
            "review": "Review requested from " + ", ".join(event.reviewers)
            if event.reviewers
            else "Review requested",
            "opened": "Opened",
        }[event.kind]
        embed.description = f"{detail} in {repo_link}."
        embed.set_footer(text=_PR_LABEL[event.kind])
        return validate(embed)

    if event.body:
        embed.description = event.body
    embed.add_field(name="Repository", value=repo_link, inline=True)
    if event.head and event.base:
        embed.add_field(name="Branch", value=f"`{event.head}` → `{event.base}`", inline=True)
    if event.additions is not None and event.deletions is not None:
        files = f"\n{_plural(event.changed_files, 'file')}" if event.changed_files else ""
        minus = "\u2212"  # a true minus sign, as GitHub shows deletions
        changes = f"+{event.additions:,} {minus}{event.deletions:,}{files}"
        embed.add_field(name="Changes", value=changes, inline=True)
    if event.reviewers:
        embed.add_field(name="Reviewers", value=", ".join(event.reviewers), inline=False)
    embed.set_footer(text=_footer(_PR_LABEL[event.kind], event.repo))
    return validate(embed)


# --- /digest ------------------------------------------------------------------------

DIGEST_CHART_FILENAME = "digest.png"


EN_DASH = "\u2013"  # date ranges use an en dash, with spaces: "7 – 13 Dec 2026"


def digest_range(report: DigestReport, tz: ZoneInfo) -> str:
    """'7 – 13 Dec 2026', '28 Nov – 4 Dec 2026', or '28 Dec 2026 – 3 Jan 2027'."""
    first = report.start.astimezone(tz).date()
    last = (report.end - timedelta(microseconds=1)).astimezone(tz).date()

    def day(d: date, *, month: bool = True, year: bool = True) -> str:
        return " ".join(
            [str(d.day), *([f"{d:%b}"] if month else []), *([str(d.year)] if year else [])]
        )

    if first == last:
        return day(first)
    if first.year != last.year:
        return f"{day(first)} {EN_DASH} {day(last)}"
    if first.month != last.month:
        return f"{day(first, year=False)} {EN_DASH} {day(last)}"
    return f"{day(first, month=False, year=False)} {EN_DASH} {day(last)}"


def _item_lines(items: Sequence[Item], total: int, *, with_repo: bool = True) -> str:
    lines = []
    for item in items:
        label = (
            masked_link(shorten(item.text, 70), item.url) if item.url else shorten(item.text, 70)
        )
        lines.append(f"- {label}" + (f" — {item.repo}" if with_repo and item.repo else ""))
    if total > len(items):
        lines.append(f"and {total - len(items)} more")
    return "\n".join(lines)


def digest(
    report: DigestReport,
    *,
    title: str,
    weekly: bool,
    context: str,
    now: datetime,
    icon_url: str | None = None,
    has_chart: bool = False,
) -> discord.Embed:
    section = "Weekly digest" if weekly else "Digest"
    if report.quiet:
        embed = base(
            section,
            title,
            Color.DIGEST,
            now=now,
            icon_url=icon_url,
            description="A quiet stretch: no merged pull requests, issues, commits, "
            "decisions or meetings were recorded.",
        )
        embed.set_footer(text=context)
        return validate(embed)

    description = (
        _bullets([masked_link(h.text, h.url) for h in report.highlights])
        if report.highlights
        else None
    )
    embed = base(section, title, Color.DIGEST, now=now, icon_url=icon_url, description=description)
    if has_chart:
        embed.set_image(url=f"attachment://{DIGEST_CHART_FILENAME}")

    sections = [
        ("Shipped", report.merged, report.merged_total, True),
        ("In review", report.in_review, report.in_review_total, True),
        ("New issues", report.issues, report.issues_total, True),
        ("Decisions", report.decisions, len(report.decisions), False),
        ("Meetings", report.meetings, len(report.meetings), False),
    ]
    for name, items, total, with_repo in sections:
        if items:
            embed.add_field(
                name=f"{name} ({total})",
                value=_item_lines(items, total, with_repo=with_repo),
                inline=False,
            )
    if report.conversations:
        embed.add_field(
            name="Most active",
            value="\n".join(
                f"- {masked_link(c.label, c.url)} — {_plural(c.messages, 'message')}"
                for c in report.conversations
            ),
            inline=False,
        )
    if not has_chart:
        embed.add_field(name="Commits", value=f"**{report.commits_total:,}**", inline=True)
    provider = report.highlights_provider
    embed.set_footer(
        text=_footer(
            context,
            f"Highlights by {_PROVIDER_LABEL.get(provider, provider)}"
            if provider and provider != "gemini" and report.highlights
            else None,
        )
    )
    return validate(embed)


# --- meetings -----------------------------------------------------------------------


def action_line(item: Any, *, with_owner: bool = True) -> str:
    """`#14` Wire the GitHub webhook — @Likhith, due 20 Dec"""
    details: list[str] = []
    if with_owner:
        if item.owner_discord_id:
            details.append(f"<@{item.owner_discord_id}>")
        elif item.owner_name:
            details.append(f"{item.owner_name} (not matched to a member)")
        else:
            details.append("no owner")
    if item.due_on:
        details.append(f"due {day_stamp(item.due_on)}")
    elif item.due_text:
        details.append(f"due “{item.due_text}”")
    task = f"~~{item.task}~~" if item.status == "done" else item.task
    return f"`#{item.id}` {task}" + (f" — {', '.join(details)}" if details else "")


def _fields_from_lines(embed: discord.Embed, name: str, lines: list[str], *, budget: int) -> int:
    """Add lines as one or more fields within `budget` characters. Returns lines shown."""
    shown, used, first = 0, 0, True
    current: list[str] = []
    for line in lines:
        if used + len(line) + 1 > budget:
            break
        if sum(len(x) + 1 for x in current) + len(line) > Limit.FIELD_VALUE:
            embed.add_field(
                name=name if first else f"{name}, continued", value="\n".join(current), inline=False
            )
            first, current = False, []
        current.append(line)
        used += len(line) + 1
        shown += 1
    if current:
        embed.add_field(
            name=name if first else f"{name}, continued", value="\n".join(current), inline=False
        )
    return shown


def meeting_processing(
    meeting_id: int, title: str, *, audio: bool, post_channel_id: int | None, now: datetime
) -> discord.Embed:
    where = f"<#{post_channel_id}>" if post_channel_id else "this channel"
    step = "Transcribing the recording, then writing" if audio else "Writing"
    embed = base(
        "Meeting",
        title,
        Color.MEETING,
        now=now,
        description=f"{step} the summary and action items. They'll be posted in "
        f"{where}, usually within a few minutes.",
    )
    embed.set_footer(text=f"Meeting #{meeting_id}")
    return validate(embed)


def meeting_summary(
    meeting: Any, actions: Sequence[Any], *, now: datetime, icon_url: str | None = None
) -> discord.Embed:
    title = meeting.title
    footer = _footer(f"Meeting #{meeting.id}", f"Uploaded by {meeting.uploaded_by_name}")
    if meeting.status == "needs_review":
        embed = base(
            "Meeting",
            title,
            Color.WARN,
            now=now,
            icon_url=icon_url,
            description=f"Held {day_stamp(meeting.held_on)}.\n\nThe transcript is saved and "
            "searchable with `/ask`, but a summary couldn't be written.\n"
            f"Reason: {shorten(meeting.error or 'unknown', 300)}",
        )
        embed.set_footer(text=footer)
        return validate(embed)

    body = f"Held {day_stamp(meeting.held_on)}\n\n" + (
        _bullets(meeting.summary) if meeting.summary else "No summary points."
    )
    embed = base("Meeting", title, Color.MEETING, now=now, icon_url=icon_url, description=body)
    if meeting.decisions:
        _fields_from_lines(embed, "Decisions", [f"- {d}" for d in meeting.decisions], budget=1500)
    if actions:
        lines = [action_line(a) for a in actions]
        shown = _fields_from_lines(embed, f"Action items ({len(actions)})", lines, budget=2500)
        if shown < len(lines):
            embed.add_field(
                name="More",
                value=f"{len(lines) - shown} more in `/meeting summary meeting:{meeting.id}`",
                inline=False,
            )
    via = meeting.transcript_provider
    embed.set_footer(
        text=_footer(
            footer,
            f"Transcribed by {_PROVIDER_LABEL.get(via, via)}"
            if via not in (None, "upload")
            else None,
        )
    )
    return validate(embed)


def meeting_failed(meeting: Any, *, now: datetime) -> discord.Embed:
    return error(
        f"“{shorten(meeting.title, 80)}” couldn't be processed "
        f"({shorten(meeting.error or 'unknown error', 200)}).",
        "Check that the file plays and is under the size limit, then upload it again.",
        now=now,
    )


def meetings_pages(
    rows: Sequence[tuple[Any, int, int]], *, now: datetime, icon_url: str | None = None
) -> list[discord.Embed]:
    if not rows:
        return [
            validate(
                base(
                    "Meeting",
                    "No meetings yet",
                    Color.WARN,
                    now=now,
                    icon_url=icon_url,
                    description="Upload one with `/meeting upload`.",
                )
            )
        ]
    state_label = {"needs_review": "transcript only", "failed": "failed"}
    groups = chunk(rows, 10)
    pages = []
    for number, group in enumerate(groups, start=1):
        lines = []
        for meeting, open_count, total in group:
            details = [day_stamp(meeting.held_on)]
            if meeting.status in state_label:
                details.append(state_label[meeting.status])
            elif meeting.status != "done":
                details.append("processing")
            if total:
                details.append(f"{open_count} of {total} actions open")
            lines.append(f"`#{meeting.id}` **{shorten(meeting.title, 60)}**\n{', '.join(details)}")
        embed = base(
            "Meeting",
            "Meetings",
            Color.MEETING,
            now=now,
            icon_url=icon_url,
            description="\n".join(lines),
        )
        embed.set_footer(text=page_footer(number, len(groups), _plural(len(rows), "meeting")))
        pages.append(validate(embed))
    return pages


def actions_pages(
    owner_name: str,
    items: Sequence[tuple[Any, Any]],
    *,
    today: date,
    status: str,
    now: datetime,
    icon_url: str | None = None,
) -> list[discord.Embed]:
    if not items:
        word = {"open": "open ", "done": "completed "}.get(status, "")
        return [
            validate(
                base(
                    "Action items",
                    f"No {word}action items for {owner_name}",
                    Color.SUCCESS,
                    now=now,
                    icon_url=icon_url,
                )
            )
        ]

    def meeting_link(meeting: Any) -> str:
        label = shorten(meeting.title, 40)
        if meeting.posted_channel_id and meeting.posted_message_id:
            url = (
                f"https://discord.com/channels/{meeting.guild_id}/"
                f"{meeting.posted_channel_id}/{meeting.posted_message_id}"
            )
            return masked_link(label, url)
        return label

    week_end = today.toordinal() + (6 - today.weekday())
    groups: dict[str, list[str]] = {
        name: [] for name in ("Overdue", "Due this week", "Later", "No due date", "Done")
    }
    for item, meeting in items:
        line = f"{action_line(item, with_owner=False)}\nfrom {meeting_link(meeting)}"
        if item.status == "done":
            groups["Done"].append(line)
        elif item.due_on is None:
            groups["No due date"].append(line)
        elif item.due_on < today:
            groups["Overdue"].append(line)
        elif item.due_on.toordinal() <= week_end:
            groups["Due this week"].append(line)
        else:
            groups["Later"].append(line)

    flat = [(name, line) for name, lines in groups.items() for line in lines]
    open_count = sum(1 for i, _ in items if i.status == "open")
    overdue = len(groups["Overdue"])
    summary = _footer(f"{open_count} open", f"{overdue} overdue" if overdue else None)
    page_chunks = chunk(flat, 8)
    pages = []
    for number, page_items in enumerate(page_chunks, start=1):
        embed = base(
            "Action items",
            owner_name,
            Color.WARN if overdue else Color.MEETING,
            now=now,
            icon_url=icon_url,
        )
        for name in groups:
            lines = [line for group, line in page_items if group == name]
            if lines:
                embed.add_field(
                    name=name, value="\n".join(lines)[: Limit.FIELD_VALUE], inline=False
                )
        embed.set_footer(text=page_footer(number, len(page_chunks), summary))
        pages.append(validate(embed))
    return pages
