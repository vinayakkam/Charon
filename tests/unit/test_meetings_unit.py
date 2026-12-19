from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest

from charon.integrations.transcribe import (
    FallbackTranscriber,
    GroqWhisperTranscriber,
    TranscriptionError,
    clean_text_transcript,
    kind_of,
)
from charon.services.dates import parse_due
from charon.services.meetings import Member, MemberDirectory, _clean_lines

WED = date(2026, 12, 16)  # a Wednesday


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("today", WED),
        ("tomorrow", date(2026, 12, 17)),
        ("by Friday", date(2026, 12, 18)),
        ("this Friday", date(2026, 12, 18)),
        ("next Friday", date(2026, 12, 25)),
        ("Wednesday", date(2026, 12, 23)),  # said on a Wednesday: the next one
        ("end of week", date(2026, 12, 18)),
        ("next week", date(2026, 12, 21)),
        ("in 3 days", date(2026, 12, 19)),
        ("in two weeks", date(2026, 12, 30)),
        ("end of the month", date(2026, 12, 31)),
        ("20 Dec", date(2026, 12, 20)),
        ("December 22nd", date(2026, 12, 22)),
        ("5th of January", date(2027, 1, 5)),
        ("2026-12-28", date(2026, 12, 28)),
        ("24/12", date(2026, 12, 24)),
        ("before Monday EOD", date(2026, 12, 21)),
    ],
)
def test_due_dates(said: str, expected: date) -> None:
    assert parse_due(said, WED) == expected


@pytest.mark.parametrize("said", ["", None, "soon", "ASAP", "when possible", "31 Feb", "13/13"])
def test_unclear_due_dates_stay_empty(said: str | None) -> None:
    assert parse_due(said, WED) is None


DIRECTORY = MemberDirectory(
    members=[
        Member(1, ("Likhith R", "likhith_r", "likhith")),
        Member(2, ("Pragathi", "pragathi.s")),
        Member(3, ("Rahul K", "rahulk")),
        Member(4, ("Rahul M", "rahulm")),
    ],
    aliases={"Khushi": 9},
)


@pytest.mark.parametrize(
    ("spoken", "member_id"),
    [
        ("Likhith", 1),  # unique first name
        ("@pragathi.s", 2),  # username with @
        ("Rahul K", 3),  # exact display name
        ("khushi", 9),  # alias table wins
        ("Rahul", None),  # ambiguous: never guess
        ("Speaker 2", None),
        ("Vinayak", None),  # unknown
    ],
)
def test_owner_matching(spoken: str, member_id: int | None) -> None:
    assert DIRECTORY.resolve(spoken) == member_id


def test_vtt_transcript_is_cleaned() -> None:
    vtt = """WEBVTT

1
00:00:01.000 --> 00:00:04.000
<v Khushi>Let's ship the digest on Monday.

2
00:00:04.500 --> 00:00:06.000
<v Likhith>I'll wire the webhook by Friday.
"""
    assert clean_text_transcript(vtt, "call.vtt") == (
        "Khushi: Let's ship the digest on Monday.\nLikhith: I'll wire the webhook by Friday."
    )


def test_srt_drops_numbers_timings_and_repeats() -> None:
    srt = (
        "1\n00:00:01,000 --> 00:00:02,000\nHello all\n\n"
        "2\n00:00:02,000 --> 00:00:03,000\nHello all\n"
    )
    assert clean_text_transcript(srt, "a.srt") == "Hello all"


def test_plain_text_kept() -> None:
    assert (
        clean_text_transcript("Khushi: hi\r\nRahul: hey\n", "notes.txt") == "Khushi: hi\nRahul: hey"
    )


@pytest.mark.parametrize(
    ("name", "kind"),
    [("call.MP3", "audio"), ("x.m4a", "audio"), ("notes.vtt", "text"), ("a.md", "text"),
     ("deck.pdf", None), ("video.mkv", None)],
)  # fmt: skip
def test_file_kinds(name: str, kind: str | None) -> None:
    assert kind_of(name) == kind


def test_summary_lines_are_cleaned_and_deduped() -> None:
    lines = _clean_lines(
        ["- Great question! Digest moves to Monday.", "Digest moves to Monday.",
         "I hope this helps", "  ", "Neon is the production DB."],
        limit=5,
    )  # fmt: skip
    assert lines == ["Digest moves to Monday.", "Neon is the production DB."]


# --- transcription providers -----------------------------------------------------------


async def test_groq_whisper_sends_multipart_and_returns_text(tmp_path: Path) -> None:
    audio = tmp_path / "call.mp3"
    audio.write_bytes(b"ID3fake")
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["type"] = request.headers["content-type"]
        seen["body"] = request.content
        return httpx.Response(200, text="Khushi: ship it Monday.\n")

    whisper = GroqWhisperTranscriber(
        api_key="k", model="whisper-large-v3-turbo", transport=httpx.MockTransport(handler)
    )
    assert await whisper.transcribe(audio) == "Khushi: ship it Monday."
    assert str(seen["type"]).startswith("multipart/form-data")
    assert b"whisper-large-v3-turbo" in seen["body"]  # type: ignore[operator]
    await whisper.aclose()


async def test_groq_rejects_files_over_25mb(tmp_path: Path) -> None:
    audio = tmp_path / "long.mp3"
    audio.write_bytes(b"0" * (25 * 1024 * 1024 + 1))
    whisper = GroqWhisperTranscriber(api_key="k", model="m")
    with pytest.raises(TranscriptionError, match="25 MB"):
        await whisper.transcribe(audio)
    await whisper.aclose()


class _Fake:
    def __init__(self, name: str, result: str | None) -> None:
        self.name = name
        self.result = result

    async def transcribe(self, path: Path) -> str:
        if self.result is None:
            raise TranscriptionError("down")
        return self.result


async def test_transcriber_falls_back(tmp_path: Path) -> None:
    chain = FallbackTranscriber([_Fake("gemini", None), _Fake("groq", "text")])
    result = await chain.transcribe(tmp_path / "x.mp3")
    assert (result.text, result.provider) == ("text", "groq")


async def test_all_transcribers_down(tmp_path: Path) -> None:
    chain = FallbackTranscriber([_Fake("gemini", None), _Fake("groq", None)])
    with pytest.raises(TranscriptionError, match="gemini: down; groq: down"):
        await chain.transcribe(tmp_path / "x.mp3")


def test_decision_candidate_round_trips_through_a_job_payload() -> None:
    from charon.services.decisions import Candidate, _clean_topic

    original = Candidate("meeting", "meeting:7:0", "Use Neon.", "https://x", date(2026, 12, 16),
                         None, "Meeting: Sprint sync")  # fmt: skip
    assert Candidate.from_payload(original.payload()) == original
    assert _clean_topic("  Deploy Target! ") == "deploy target"
