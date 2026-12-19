"""/ask: route the question, gather evidence, answer only from it.

1. Facts (counts, lists, latest, languages, contributors) → SQL, no LLM.
2. Otherwise: exact lookups for "#123" references + hybrid search.
3. Evidence gate: weak matches never reach the model; no evidence → "not found".
4. The model answers from numbered sources and cites them as [n]. Markers are
   removed from the text; the cited sources become the links shown. A link can only
   ever come from a retrieved source.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from charon.integrations.llm import ChatRequest, ChatUnavailableError, FallbackChat
from charon.services.clean import clean_answer
from charon.services.facts import FactAnswer, FactsService, NeedsRepo, match_intent
from charon.services.overview import OverviewService, RepoOverview, is_overview_question
from charon.services.retrieval import Retriever, SearchFilters, SearchHit

log = logging.getLogger(__name__)

SOURCE_KINDS: dict[str, tuple[str, ...]] = {
    "github": (
        "github_readme",
        "github_doc",
        "github_file",
        "github_issue",
        "github_pr",
        "github_commit",
    ),
    "discord": ("discord_message",),
    "meetings": ("meeting_transcript", "decision"),
}
NO_ANSWER = "NO_ANSWER"
_REF = re.compile(r"(?<![\w&])#(\d{1,6})\b")
_CITATION = re.compile(r"\s*\[(\d{1,2}(?:\s*,\s*\d{1,2})*)\]")

SYSTEM_PROMPT = f"""You answer questions about DevNation's projects for its Discord server.

Use ONLY the numbered sources. If they don't contain the answer, reply exactly {NO_ANSWER}.

Rules:
- At most 3 sentences. Plain statements with names, numbers and dates.
- Cite the sources you used after the sentence they support, like [1] or [2, 3].
- No greeting, no preamble, no sign-off, no headings, no URLs.
- Never guess or add general knowledge. If sources disagree, say so and cite both.
"""


@dataclass(frozen=True)
class SourceRef:
    label: str
    url: str
    kind: str
    when: datetime | None


@dataclass(frozen=True)
class ProseAnswer:
    text: str
    sources: list[SourceRef]
    provider: str
    keyword_only: bool = False


@dataclass(frozen=True)
class NotFound:
    suggestions: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Unavailable:
    reason: str


AskOutcome = FactAnswer | NeedsRepo | ProseAnswer | NotFound | Unavailable | RepoOverview


def source_label(hit: SearchHit) -> str:
    title = (hit.title or hit.kind).strip()
    return title if len(title) <= 90 else title[:89].rsplit(" ", 1)[0] + "…"


def format_sources(hits: Sequence[SearchHit]) -> str:
    blocks = []
    for number, hit in enumerate(hits, start=1):
        meta = [hit.kind.replace("_", " ")]
        if hit.repo:
            meta.append(hit.repo.split("/")[-1])
        if hit.created_at:
            meta.append(hit.created_at.date().isoformat())
        blocks.append(f"[{number}] ({' · '.join(meta)}) {hit.title or ''}\n{hit.text}")
    return "\n\n".join(blocks)


def extract_citations(text: str, count: int) -> tuple[str, list[int]]:
    """Strip [n] markers; return text and the cited 0-based indexes, in order."""
    cited: list[int] = []
    for match in _CITATION.finditer(text):
        for part in match.group(1).split(","):
            index = int(part) - 1
            if 0 <= index < count and index not in cited:
                cited.append(index)
    return _CITATION.sub("", text).strip(), cited


@dataclass
class _CacheEntry:
    outcome: AskOutcome
    expires: float


class AskService:
    def __init__(
        self,
        *,
        retriever: Retriever | None,
        chat: FallbackChat | None,
        facts: FactsService,
        overview: OverviewService | None = None,
        min_similarity: float = 0.55,
        max_sentences: int = 3,
        max_chars: int = 600,
        max_sources: int = 3,
        cache_seconds: int = 600,
        context_hits: int = 8,
    ) -> None:
        self._retriever = retriever
        self._chat = chat
        self._facts = facts
        self._overview = overview
        self.min_similarity = min_similarity
        self._max_sentences = max_sentences
        self._max_chars = max_chars
        self._max_sources = max_sources
        self._cache_seconds = cache_seconds
        self._context_hits = context_hits
        self._cache: dict[tuple[str, str | None, str | None], _CacheEntry] = {}

    async def ask(
        self, question: str, *, repo: str | None = None, source: str | None = None
    ) -> AskOutcome:
        key = (" ".join(question.lower().split()), repo, source)
        cached = self._cache.get(key)
        if cached and cached.expires > time.monotonic():
            return cached.outcome
        outcome = await self._answer(question, repo, source)
        if isinstance(outcome, FactAnswer | ProseAnswer | NotFound | RepoOverview):  # not outages
            self._cache[key] = _CacheEntry(outcome, time.monotonic() + self._cache_seconds)
        return outcome

    async def _answer(
        self, question: str, repo_option: str | None, source: str | None
    ) -> AskOutcome:
        repo = await self._facts.resolve_repo(question, repo_option)

        intent = match_intent(question) if source in (None, "github") else None
        if intent is not None:
            return await self._facts.answer(intent, repo)

        # "Tell me about gitpilot": the full picture, not one search result.
        if (
            repo is not None
            and self._overview is not None
            and source in (None, "github")
            and is_overview_question(question, repo.name)
        ):
            return await self._overview.build(repo)

        if self._retriever is None or self._chat is None:
            return Unavailable("Search isn't set up: GEMINI_API_KEY is missing.")

        filters = SearchFilters(
            kinds=SOURCE_KINDS.get(source or "", ()),
            repo=repo.full_name if repo else None,
        )
        exact_ids = [f"{repo.full_name}#{n}" for n in _REF.findall(question)] if repo else []
        exact = await self._retriever.get_sources(exact_ids)
        if exact_ids and not exact:
            return NotFound([f"#{n} isn't indexed in {repo.name}." for n in _REF.findall(question)]  # type: ignore[union-attr]
                            + ["Check the number, or ask without it."])  # fmt: skip
        hits = await self._retriever.search(question, filters, limit=self._context_hits)

        evidence = self._gate(exact, hits)
        if not evidence:
            # A named repo with nothing indexed that answers: show what's known about it.
            if repo is not None and self._overview is not None and not exact_ids:
                return await self._overview.build(repo)
            return NotFound(self._suggestions(repo_option, source, repo is not None))

        request = ChatRequest(
            system=SYSTEM_PROMPT,
            user=f"Question: {question}\n\nSources:\n{format_sources(evidence)}",
            temperature=0.1,
            max_tokens=350,
        )
        try:
            result = await self._chat.complete(request)
        except ChatUnavailableError as exc:
            log.warning("/ask had evidence but no chat provider answered: %s", exc)
            return Unavailable("Every AI provider is busy or over its limit right now.")

        if NO_ANSWER in result.text.upper().replace(" ", "_"):
            return NotFound(self._suggestions(repo_option, source, repo is not None))

        text, cited = extract_citations(result.text, len(evidence))
        allowed = [hit.url for hit in evidence]
        text = clean_answer(
            text, allowed_urls=allowed, max_sentences=self._max_sentences, max_chars=self._max_chars
        )
        if not text:
            return NotFound(self._suggestions(repo_option, source, repo is not None))

        chosen = cited or list(range(min(len(evidence), self._max_sources)))
        refs: list[SourceRef] = []
        for index in chosen:
            hit = evidence[index]
            if any(ref.url == hit.url for ref in refs):
                continue
            refs.append(SourceRef(source_label(hit), hit.url, hit.kind, hit.created_at))
            if len(refs) >= self._max_sources:
                break
        keyword_only = all(h.similarity is None for h in hits) and not exact
        return ProseAnswer(text=text, sources=refs, provider=result.provider,
                           keyword_only=keyword_only)  # fmt: skip

    def _gate(self, exact: list[SearchHit], hits: list[SearchHit]) -> list[SearchHit]:
        """Only evidence that plausibly answers the question reaches the model."""
        vector_hits = [h for h in hits if h.similarity is not None]
        if vector_hits:
            near = self.min_similarity - 0.1
            kept = [
                h
                for h in hits
                if h.similarity is not None
                and (
                    h.similarity >= self.min_similarity
                    or ("text" in h.matched_by and h.similarity >= near)
                )
            ]
        else:
            # Keyword-only (embeddings paused): full-text matches are all we have; the
            # model's NO_ANSWER rule is the remaining guard.
            kept = [h for h in hits if "text" in h.matched_by][:5]
        seen = {h.source_id for h in exact}
        return exact + [h for h in kept if h.source_id not in seen]

    @staticmethod
    def _suggestions(repo_option: str | None, source: str | None, repo_known: bool) -> list[str]:
        tips = []
        if not repo_known and not repo_option:
            tips.append("Name the repo, or pick one with the `repo` option.")
        if source:
            tips.append(f"Remove the `source:{source}` filter to search everything.")
        tips.append("Use the words the team uses: feature, file or PR names.")
        return tips[:3]
