from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from charon.integrations.llm import ChatRequest, ChatResult, ChatUnavailableError
from charon.services.ask import (
    AskService,
    NotFound,
    ProseAnswer,
    Unavailable,
    extract_citations,
    format_sources,
)
from charon.services.facts import FactAnswer, Intent, match_intent
from charon.services.retrieval import SearchFilters, SearchHit

# --- intent routing ------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "intent"),
    [
        ("How many PRs does gitpilot have?", Intent("count", "pr", "any")),
        ("how many open issues are there", Intent("count", "issue", "open")),
        ("How many merged pull requests in TwilightOS?", Intent("count", "pr", "merged")),
        ("List open issues in gitpilot", Intent("list", "issue", "open")),
        ("show me the PRs", Intent("list", "pr", "open")),
        ("which issues are still open?", Intent("list", "issue", "open")),
        ("What was the latest merged PR?", Intent("latest_pr")),
        ("last commit in DropLink", Intent("latest_commit")),
        ("What is the tech stack of Quotient?", Intent("languages")),
        ("Which languages is gitpilot written in?", Intent("languages")),
        ("Who contributed to Project-Nexus?", Intent("contributors")),
        ("list all repos", Intent("repos")),
    ],
)
def test_fact_questions_are_routed_to_sql(question: str, intent: Intent) -> None:
    assert match_intent(question) == intent


@pytest.mark.parametrize(
    "question",
    [
        "How does gitpilot find the right commit?",
        "What is TwilightOS?",
        "Why did we pick Neon?",
        "Explain the upload flow in DropLink",
    ],
)
def test_prose_questions_go_to_search(question: str) -> None:
    assert match_intent(question) is None


# --- citations and context -------------------------------------------------------


def test_extract_citations() -> None:
    text, cited = extract_citations("Reminders run hourly [2]. They retry [1, 3]. Bad [9].", 3)
    assert text == "Reminders run hourly. They retry. Bad."
    assert cited == [1, 0, 2]


def hit(
    n: int, *, similarity: float | None = 0.8, text: str = "body", matched=("vector",), **kw: Any
) -> SearchHit:  # type: ignore[no-untyped-def]
    values: dict[str, Any] = {
        "chunk_id": n, "source_id": n, "text": text, "kind": "github_pr",
        "url": f"https://github.com/vinayakkam/gitpilot/pull/{n}",
        "title": f"gitpilot PR #{n}: thing {n}",
        "repo": "vinayakkam/gitpilot", "channel_id": None, "author_name": "vinayakkam",
        "created_at": datetime(2026, 12, n, tzinfo=UTC), "score": 1.0 / n,
        "similarity": similarity, "matched_by": frozenset(matched),
    }  # fmt: skip
    values.update(kw)
    return SearchHit(**values)


def test_format_sources_numbers_and_labels() -> None:
    block = format_sources([hit(1, text="Adds RRF merge.")])
    assert block.startswith("[1] (github pr · gitpilot · 2026-12-01) gitpilot PR #1: thing 1")
    assert "Adds RRF merge." in block


# --- AskService with fakes ------------------------------------------------------------


class FakeRetriever:
    def __init__(self, hits: list[SearchHit], exact: list[SearchHit] | None = None) -> None:
        self.hits = hits
        self.exact = exact or []
        self.searches: list[tuple[str, SearchFilters]] = []
        self.exact_requests: list[list[str]] = []

    async def search(self, question: str, filters: SearchFilters, *, limit: int) -> list[SearchHit]:
        self.searches.append((question, filters))
        return self.hits

    async def get_sources(self, ids: list[str]) -> list[SearchHit]:
        self.exact_requests.append(list(ids))
        return self.exact


class FakeChat:
    def __init__(self, reply: str = "", *, fail: bool = False, provider: str = "gemini") -> None:
        self.reply = reply
        self.fail = fail
        self.provider = provider
        self.requests: list[ChatRequest] = []

    async def complete(self, request: ChatRequest) -> ChatResult:
        self.requests.append(request)
        if self.fail:
            raise ChatUnavailableError("all down")
        return ChatResult(self.reply, self.provider, "m")


class FakeRepo:
    def __init__(self, name: str = "gitpilot", description: str | None = None) -> None:
        self.name = name
        self.description = description
        self.full_name = f"vinayakkam/{name}"
        self.html_url = f"https://github.com/{self.full_name}"


class FakeFacts:
    def __init__(self, repo: FakeRepo | None = None) -> None:
        self.repo = repo
        self.answered: list[Intent] = []

    async def resolve_repo(self, question: str, explicit: str | None) -> FakeRepo | None:
        return self.repo

    async def answer(self, intent: Intent, repo: Any) -> FactAnswer:
        self.answered.append(intent)
        return FactAnswer(title="PRs in gitpilot", summary="4 pull requests in gitpilot.")


def service(retriever: FakeRetriever, chat: FakeChat, facts: FakeFacts | None = None) -> AskService:
    return AskService(retriever=retriever, chat=chat, facts=facts or FakeFacts(),  # type: ignore[arg-type]
                      min_similarity=0.55)  # fmt: skip


async def test_fact_question_never_calls_search_or_llm() -> None:
    retriever, chat = FakeRetriever([]), FakeChat()
    outcome = await service(retriever, chat).ask("How many PRs does gitpilot have?")
    assert isinstance(outcome, FactAnswer)
    assert retriever.searches == [] and chat.requests == []


async def test_grounded_answer_with_cited_sources_only() -> None:
    hits = [hit(1), hit(2), hit(3)]
    chat = FakeChat("Sure! gitpilot ranks commits with RRF [2]. Ties go to recency [2, 3].")
    outcome = await service(FakeRetriever(hits), chat).ask("How does ranking work?")
    assert isinstance(outcome, ProseAnswer)
    assert outcome.text == "Gitpilot ranks commits with RRF. Ties go to recency."
    assert [s.url for s in outcome.sources] == [hits[1].url, hits[2].url]
    assert (
        "[1]" in chat.requests[0].user
        and "Question: How does ranking work?" in chat.requests[0].user
    )


async def test_invented_link_is_removed() -> None:
    chat = FakeChat("See https://made.up/docs for details [1].")
    outcome = await service(FakeRetriever([hit(1)]), chat).ask("Where are docs?")
    assert isinstance(outcome, ProseAnswer)
    assert "made.up" not in outcome.text


async def test_weak_evidence_never_reaches_the_model() -> None:
    chat = FakeChat("should not be called")
    outcome = await service(FakeRetriever([hit(1, similarity=0.30)]), chat).ask("Weather in Paris?")
    assert isinstance(outcome, NotFound)
    assert chat.requests == []


async def test_near_threshold_kept_only_with_keyword_match() -> None:
    hits = [hit(1, similarity=0.50, matched=("vector", "text")), hit(2, similarity=0.50)]
    chat = FakeChat("Answer [1].")
    outcome = await service(FakeRetriever(hits), chat).ask("q")
    assert isinstance(outcome, ProseAnswer)
    assert "[2]" not in chat.requests[0].user  # 0.50 without keyword match was dropped


async def test_model_saying_no_answer_becomes_not_found() -> None:
    outcome = await service(FakeRetriever([hit(1)]), FakeChat("NO_ANSWER")).ask("q")
    assert isinstance(outcome, NotFound)


async def test_all_providers_down_is_unavailable_not_cached() -> None:
    chat = FakeChat(fail=True)
    svc = service(FakeRetriever([hit(1)]), chat)
    assert isinstance(await svc.ask("q"), Unavailable)
    chat.fail, chat.reply = False, "Fine now [1]."
    assert isinstance(await svc.ask("q"), ProseAnswer)


async def test_repeat_question_is_served_from_cache() -> None:
    chat = FakeChat("Answer [1].")
    svc = service(FakeRetriever([hit(1)]), chat)
    await svc.ask("How does X work?")
    await svc.ask("how does  x work?")
    assert len(chat.requests) == 1


async def test_exact_reference_is_looked_up_and_ranked_first() -> None:
    exact = hit(12, similarity=1.0, matched=("exact",))
    retriever = FakeRetriever([hit(1)], exact=[exact])
    chat = FakeChat("PR #12 adds caching [1].")
    outcome = await service(retriever, chat, FakeFacts(FakeRepo())).ask("What does #12 change?")
    assert retriever.exact_requests == [["vinayakkam/gitpilot#12"]]
    assert isinstance(outcome, ProseAnswer)
    assert outcome.sources[0].url == exact.url


async def test_missing_exact_reference_says_so() -> None:
    retriever = FakeRetriever([hit(1)], exact=[])
    outcome = await service(retriever, FakeChat(), FakeFacts(FakeRepo())).ask("Explain #999")
    assert isinstance(outcome, NotFound)
    assert "#999 isn't indexed in gitpilot." in outcome.suggestions


async def test_source_and_repo_filters_reach_search() -> None:
    retriever = FakeRetriever([hit(1)])
    await service(retriever, FakeChat("A [1]."), FakeFacts(FakeRepo())).ask(
        "How is it deployed?", source="discord"
    )
    _, filters = retriever.searches[0]
    assert filters.kinds == ("discord_message",)
    assert filters.repo == "vinayakkam/gitpilot"


async def test_keyword_only_mode_is_flagged() -> None:
    hits = [hit(1, similarity=None, matched=("text",))]
    outcome = await service(FakeRetriever(hits), FakeChat("A [1].")).ask("q")
    assert isinstance(outcome, ProseAnswer) and outcome.keyword_only


async def test_no_search_backend_is_unavailable() -> None:
    svc = AskService(retriever=None, chat=None, facts=FakeFacts())  # type: ignore[arg-type]
    assert isinstance(await svc.ask("How does it work?"), Unavailable)


def test_hit_helper_is_valid() -> None:
    assert replace(hit(1), similarity=None).similarity is None


async def test_overview_question_goes_to_overview() -> None:
    class FakeOverview:
        def __init__(self) -> None:
            self.built: list[str] = []

        async def build(self, repo: FakeRepo) -> str:
            self.built.append(repo.name)
            return "overview"

    overview = FakeOverview()
    svc = AskService(
        retriever=FakeRetriever([]),
        chat=FakeChat(),  # type: ignore[arg-type]
        facts=FakeFacts(FakeRepo()),
        overview=overview,
    )  # type: ignore[arg-type]
    assert await svc.ask("tell me about it", repo="gitpilot") == "overview"
    assert await svc.ask("Explain the upload flow") == "overview"  # nothing indexed: overview
    assert overview.built == ["gitpilot", "gitpilot"]


async def test_fact_question_beats_overview() -> None:
    facts = FakeFacts(FakeRepo())
    svc = AskService(retriever=FakeRetriever([]), chat=FakeChat(), facts=facts)  # type: ignore[arg-type]
    assert isinstance(await svc.ask("What is the tech stack of gitpilot?"), FactAnswer)
