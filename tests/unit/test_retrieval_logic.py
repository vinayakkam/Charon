from __future__ import annotations

from charon.services.retrieval import fts_query_text, rrf_merge


def test_fts_query_is_or_of_terms() -> None:
    assert fts_query_text("How do reminders get scheduled?") == (
        "how or do or reminders or get or scheduled"
    )


def test_fts_query_strips_negation_and_operator_words() -> None:
    query = fts_query_text('-secret "phrase" or not dn-orbit and C++ v2.1')
    assert query == "secret or phrase or dn-orbit or c++ or v2.1"
    assert " -" not in query


def test_fts_query_dedupes_and_caps() -> None:
    query = fts_query_text(" ".join(f"term{i}" for i in range(50)) + " term1")
    assert query.count(" or ") == 31


def test_fts_query_empty_for_punctuation() -> None:
    assert fts_query_text("?? !!") == ""


def test_rrf_rewards_items_in_both_rankings() -> None:
    merged = rrf_merge([1, 2, 3], [3, 4])
    ids = [item for item, _ in merged]
    assert ids[0] == 3  # 3rd in one, 1st in other beats 1st in only one
    assert set(ids) == {1, 2, 3, 4}


def test_rrf_handles_empty_rankings() -> None:
    assert rrf_merge([], []) == []
    assert [i for i, _ in rrf_merge([5, 6], [])] == [5, 6]
