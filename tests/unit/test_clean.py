from __future__ import annotations

import pytest

from charon.services.clean import banned_phrases, clean_answer, strip_unknown_links

SOURCE = "https://github.com/Ajiet-DevNation/charon/pull/42"


@pytest.mark.parametrize(
    "raw",
    [
        "Great question! Reminders run one hour before the meeting.",
        "Sure! Based on the provided context, reminders run one hour before the meeting.",
        "Certainly. According to the sources, reminders run one hour before the meeting.",
        "Reminders run one hour before the meeting. I hope this helps!",
        "Reminders run one hour before the meeting. Let me know if you need more.",
        "## Answer\nReminders run one hour before the meeting.",
    ],
)
def test_filler_is_removed(raw: str) -> None:
    assert clean_answer(raw) == "Reminders run one hour before the meeting."


def test_in_summary_sentence_dropped() -> None:
    raw = "PR #42 added hybrid search. In summary, search is better now."
    assert clean_answer(raw) == "PR #42 added hybrid search."


def test_invented_links_are_removed_but_known_kept() -> None:
    raw = f"See [the PR]({SOURCE}) and [docs](https://made.up/page) or https://fake.example/x."
    cleaned = clean_answer(raw, allowed_urls=[SOURCE])
    assert SOURCE in cleaned
    assert "made.up" not in cleaned
    assert "fake.example" not in cleaned
    assert "docs" in cleaned  # link text survives


def test_known_url_with_trailing_slash_or_dot_still_matches() -> None:
    text = f"Merged in {SOURCE}/."
    assert SOURCE in strip_unknown_links(text, [SOURCE])


def test_sentence_cap() -> None:
    raw = "One. Two. Three. Four. Five."
    assert clean_answer(raw, max_sentences=3) == "One. Two. Three."


def test_char_cap_cuts_at_sentence() -> None:
    raw = "Short first sentence. " + "A much longer second sentence that goes on. " * 3
    cleaned = clean_answer(raw, max_chars=40)
    assert cleaned == "Short first sentence."


def test_single_overlong_sentence_cut_on_word_with_marker() -> None:
    cleaned = clean_answer("word " * 200, max_chars=50)
    assert len(cleaned) <= 50
    assert cleaned.endswith("…")


def test_lowercase_start_after_opener_is_capitalised() -> None:
    assert clean_answer("Sure, the digest posts on Monday.") == "The digest posts on Monday."


def test_only_filler_becomes_empty() -> None:
    assert clean_answer("Great question! I hope this helps!") == ""


def test_banned_phrase_detector() -> None:
    assert banned_phrases("Great question, I hope this helps") == [
        "great question",
        "i hope this helps",
        "hope this helps",
    ]
    assert banned_phrases("Merged PR #42 on 14 Dec.") == []
