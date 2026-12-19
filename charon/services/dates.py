"""Turn due dates as people say them into calendar dates, relative to the meeting day.

Deterministic on purpose: an LLM asked for a date will happily invent one. Anything
this doesn't understand stays undated (the original words are kept), never guessed.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_MONTHS = {
    m: i + 1
    for i, names in enumerate(
        [("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"),
         ("may",), ("jun", "june"), ("jul", "july"), ("aug", "august"),
         ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"),
         ("dec", "december")]
    )
    for m in names
}  # fmt: skip
_NUM_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
              "six": 6, "seven": 7, "ten": 10, "fourteen": 14}  # fmt: skip


def _weekday_date(anchor: date, weekday: int, *, next_week: bool) -> date:
    """'Friday' / 'this Friday': the next Friday after the meeting.
    'next Friday': the Friday of the following calendar week."""
    if next_week:
        following_monday = anchor + timedelta(days=7 - anchor.weekday())
        return following_monday + timedelta(days=weekday)
    days = (weekday - anchor.weekday()) % 7 or 7
    return anchor + timedelta(days=days)


def _month_day(month: int, day: int, anchor: date) -> date | None:
    try:
        candidate = date(anchor.year, month, day)
    except ValueError:
        return None
    # A date earlier than the meeting means next year ("5 Jan" said in December).
    if candidate < anchor - timedelta(days=7):
        try:
            candidate = date(anchor.year + 1, month, day)
        except ValueError:
            return None
    return candidate


def parse_due(text: str | None, meeting_day: date) -> date | None:
    if not text:
        return None
    t = " ".join(text.lower().replace(",", " ").split())
    t = re.sub(r"^(by|before|on|until|due|till)\s+", "", t)
    t = re.sub(r"\b(eod|end of day)\b", "", t).strip()

    if t in ("today", "tonight"):
        return meeting_day
    if t == "tomorrow":
        return meeting_day + timedelta(days=1)
    if t in ("day after tomorrow",):
        return meeting_day + timedelta(days=2)
    if t in ("end of the week", "end of week", "this week", "eow"):
        return meeting_day + timedelta(days=(4 - meeting_day.weekday()) % 7)  # Friday
    if t in ("next week",):
        return meeting_day + timedelta(days=7 - meeting_day.weekday())  # next Monday
    if t in ("end of the month", "end of month", "this month"):
        first_next = (meeting_day.replace(day=1) + timedelta(days=32)).replace(day=1)
        return first_next - timedelta(days=1)

    if m := re.fullmatch(r"(?:in\s+)?(\w+)\s+(day|days|week|weeks)(?:\s+from now)?", t):
        count = int(m.group(1)) if m.group(1).isdigit() else _NUM_WORDS.get(m.group(1))
        if count is not None:
            return meeting_day + timedelta(days=count * (7 if m.group(2).startswith("week") else 1))

    if m := re.fullmatch(r"(next|this|coming)?\s*(" + "|".join(_WEEKDAYS) + r")", t):
        weekday = _WEEKDAYS.index(m.group(2))
        return _weekday_date(meeting_day, weekday, next_week=m.group(1) == "next")

    if m := re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", t):
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    if m := re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([a-z]+)(?:\s+\d{4})?", t):
        month = _MONTHS.get(m.group(2))
        return _month_day(month, int(m.group(1)), meeting_day) if month else None
    if m := re.fullmatch(r"([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?(?:\s+\d{4})?", t):
        month = _MONTHS.get(m.group(1))
        return _month_day(month, int(m.group(2)), meeting_day) if month else None
    if m := re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})", t):  # Indian day/month order
        return _month_day(int(m.group(2)), int(m.group(1)), meeting_day)
    return None
