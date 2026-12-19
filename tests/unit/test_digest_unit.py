from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from charon.bot import embeds
from charon.integrations.llm import ChatRequest, ChatResult, FallbackChat
from charon.services.digest import (
    Conversation,
    DigestReport,
    DigestService,
    Highlight,
    Item,
    rolling_bounds,
    week_bounds,
)

IST = ZoneInfo("Asia/Kolkata")


def report(**kw: Any) -> DigestReport:
    values: dict[str, Any] = {
        "start": datetime(2026, 12, 7, tzinfo=IST), "end": datetime(2026, 12, 14, tzinfo=IST),
        "merged": [Item("#42 Add hybrid retrieval", "https://g/42", "charon")], "merged_total": 5,
        "in_review": [Item("#44 Webhook support", "https://g/44", "charon")], "in_review_total": 1,
        "issues": [], "issues_total": 0,
        "commits_by_day": [(date(2026, 12, 7 + i), n) for i, n in enumerate([4, 0, 9, 2, 0, 0, 1])],
        "decisions": [Item("Use Neon for production data.", "https://d/1")],
        "meetings": [Item("Sprint sync, 2 open actions", "https://m/7")],
        "conversations": [Conversation("#project-stack > Auth flow", 14, "https://msg/1")],
        "messages_total": 40,
        "highlights": [Highlight("Hybrid retrieval shipped in charon.", "https://g/42")],
        "highlights_provider": "gemini",
    }  # fmt: skip
    values.update(kw)
    return DigestReport(**values)


def test_week_bounds_are_previous_monday_to_monday() -> None:
    start, end = week_bounds(date(2026, 12, 16), IST)  # a Wednesday
    assert (start, end) == (datetime(2026, 12, 7, tzinfo=IST), datetime(2026, 12, 14, tzinfo=IST))
    start, end = week_bounds(date(2026, 12, 14), IST)  # on the Monday itself
    assert start == datetime(2026, 12, 7, tzinfo=IST)


def test_rolling_bounds_start_at_local_midnight() -> None:
    now = datetime(2026, 12, 19, 4, 0, tzinfo=UTC)  # 09:30 IST
    start, end = rolling_bounds(now, 7, IST)
    assert start == datetime(2026, 12, 13, tzinfo=IST) and end == now


def test_date_range_wording() -> None:
    assert embeds.digest_range(report(), IST) == "7 – 13 Dec 2026"
    across = report(start=datetime(2026, 11, 28, tzinfo=IST), end=datetime(2026, 12, 5, tzinfo=IST))
    assert embeds.digest_range(across, IST) == "28 Nov – 4 Dec 2026"
    years = report(start=datetime(2026, 12, 28, tzinfo=IST), end=datetime(2027, 1, 4, tzinfo=IST))
    assert embeds.digest_range(years, IST) == "28 Dec 2026 – 3 Jan 2027"


def test_digest_card(now: datetime, golden: Any) -> None:
    embed = embeds.digest(report(), title="7 – 13 Dec 2026", weekly=True,
                          context="Week 50, 2026", now=now, has_chart=True)  # fmt: skip
    golden("digest_weekly", embed.to_dict())
    assert embed.author.name == "Weekly digest"
    assert embed.description == "- [Hybrid retrieval shipped in charon.](https://g/42)"
    assert [f.name for f in embed.fields] == [
        "Shipped (5)", "In review (1)", "Decisions (1)", "Meetings (1)", "Most active"]  # fmt: skip
    assert "and 4 more" in (embed.fields[0].value or "")  # 5 merged, 1 listed
    assert embed.image.url == "attachment://digest.png"
    assert embed.footer.text == "Week 50, 2026"


def test_quiet_digest_has_no_filler(now: datetime) -> None:
    quiet = report(merged=[], merged_total=0, in_review=[], in_review_total=0, decisions=[],
                   meetings=[], conversations=[], messages_total=0, highlights=[],
                   commits_by_day=[(date(2026, 12, 7), 0)])  # fmt: skip
    assert quiet.quiet
    embed = embeds.digest(quiet, title="t", weekly=True, context="Week 50", now=now)
    assert embed.fields == [] and embed.description is not None
    assert "quiet" in embed.description.lower()


def test_chart_renders() -> None:
    from charon.bot.banner import render_digest_chart

    assert render_digest_chart(report(), title="7 – 13 Dec 2026").startswith(b"\x89PNG")
    long_window = report(commits_by_day=[(date(2026, 11, 20), i % 5) for i in range(30)])
    assert render_digest_chart(long_window, title="Last 30 days").startswith(b"\x89PNG")


class _PickChat:
    name, model = "gemini", "m"

    def __init__(self, picks: list[dict[str, Any]]) -> None:
        self.picks = picks
        self.prompt = ""

    @property
    def available(self) -> bool:
        return True

    async def complete(self, request: ChatRequest) -> ChatResult:
        self.prompt = request.user
        return ChatResult(json.dumps({"highlights": self.picks}), "gemini", "m")


async def test_highlights_link_only_to_listed_items() -> None:
    chat = _PickChat([
        {"item": 1, "text": "Great question! Hybrid retrieval shipped in charon."},
        {"item": 99, "text": "Made-up item."},  # not on the list: dropped
        {"item": 1, "text": "Duplicate of item 1."},  # same item twice: dropped
        {"item": 2, "text": "The team chose Neon for production data."},
    ])  # fmt: skip
    service = DigestService(None, chat=FallbackChat([chat]), tz=IST)  # type: ignore[arg-type]
    highlights, provider = await service._highlights(report(highlights=[]))
    assert [(h.text, h.url) for h in highlights] == [
        ("Hybrid retrieval shipped in charon.", "https://g/42"),
        ("The team chose Neon for production data.", "https://d/1"),
    ]
    assert provider == "gemini"
    assert "1. Merged in charon: #42 Add hybrid retrieval" in chat.prompt
