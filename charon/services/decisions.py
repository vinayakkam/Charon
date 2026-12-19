"""The decision log: what DevNation decided, when, where, and what it replaced.

Each candidate (a #decisions message, a decision from a meeting, a GitHub issue or
PR labelled `decision`) is turned into a short topic and one plain sentence. Earlier
decisions on the same subject are found by search and the model says which ones the
new decision replaces; those are marked superseded and point at it.

If no chat provider can answer, the decision is still stored (as written, without
topic or superseding) rather than lost.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import delete, desc, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import Decision, Source
from charon.integrations.embeddings import EmbeddingError
from charon.integrations.llm import ChatRequest, ChatUnavailableError, FallbackChat
from charon.services.clean import clean_answer
from charon.services.indexer import Indexer, SourceDocument
from charon.services.retrieval import Retriever, SearchFilters

log = logging.getLogger(__name__)

# Earlier decisions shown to the model as possibly-replaced. Generous on purpose: the
# model makes the call, this only has to avoid missing the right one.
CANDIDATE_SIMILARITY = 0.55
MAX_CANDIDATES = 5
RESULTS = 25
JOB_KIND = "decision.ingest"

PROMPT = """You keep DevNation's decision log. Reply with JSON.

You get a NEW piece of text and EARLIER decisions that might be on the same subject.
is_decision: false if the new text is not a decision (a question, chatter, a status update
  or an announcement with no choice made).
topic: 1 to 3 lowercase words naming the subject, e.g. "database", "deploy target".
statement: the decision as one plain sentence, e.g. "Use Neon Postgres for production data."
supersedes: ids of EARLIER decisions that the new one replaces or reverses: the same
  subject with a different choice. [] if none. Never list a decision that merely agrees.
Use only what the text says."""

SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "is_decision": {"type": "boolean"},
        "topic": {"type": "string"},
        "statement": {"type": "string"},
        "supersedes": {"type": "array", "items": {"type": "integer"}},
    },
    "required": ["is_decision", "topic", "statement", "supersedes"],
    "additionalProperties": False,
}


class _Normalized(BaseModel):
    is_decision: bool
    topic: str = Field(max_length=200)
    statement: str
    supersedes: list[int]


@dataclass(frozen=True)
class Candidate:
    """Raw material for a decision, from any source."""

    source_kind: str  # discord | meeting | github
    source_ref: str
    text: str
    url: str
    decided_on: date
    author_id: str | None = None
    author_name: str | None = None

    def payload(self) -> dict[str, Any]:
        return {
            "source_kind": self.source_kind,
            "source_ref": self.source_ref,
            "text": self.text,
            "url": self.url,
            "decided_on": self.decided_on.isoformat(),
            "author_id": self.author_id,
            "author_name": self.author_name,
        }

    @classmethod
    def from_payload(cls, data: dict[str, Any]) -> Candidate:
        return cls(**{**data, "decided_on": date.fromisoformat(data["decided_on"])})


@dataclass(frozen=True)
class IngestResult:
    decision: Decision | None
    superseded: list[int]
    skipped_reason: str | None = None


def _clean_topic(topic: str) -> str:
    return re.sub(r"[^a-z0-9 +#./-]", "", topic.lower()).strip()[:60]


class DecisionService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        chat: FallbackChat | None,
        retriever: Retriever | None,
        indexer: Indexer | None,
    ) -> None:
        self._sessions = sessions
        self._chat = chat
        self._retriever = retriever
        self._indexer = indexer

    # --- ingest -----------------------------------------------------------------

    async def ingest(self, candidate: Candidate) -> IngestResult:
        text = candidate.text.strip()
        if not text:
            return IngestResult(None, [], "empty")
        existing = await self._by_source(candidate.source_kind, candidate.source_ref)
        earlier = await self._candidates(text, exclude=existing.id if existing else None)

        topic, statement, supersedes = "", clean_answer(text, max_sentences=2, max_chars=300), []
        normalized = await self._normalize(text, earlier)
        if normalized is not None:
            if not normalized.is_decision:
                if existing:  # edited into something that's no longer a decision
                    await self.remove(candidate.source_kind, candidate.source_ref)
                return IngestResult(None, [], "not a decision")
            topic = _clean_topic(normalized.topic)
            statement = (
                clean_answer(normalized.statement, max_sentences=2, max_chars=300) or statement
            )
            allowed = {d.id for d in earlier}
            supersedes = [i for i in normalized.supersedes if i in allowed]

        decision = await self._upsert(candidate, topic, statement)
        if supersedes:
            async with self._sessions() as session, session.begin():
                await session.execute(
                    update(Decision)
                    .where(Decision.id.in_(supersedes), Decision.decided_on <= decision.decided_on)
                    .values(superseded_by=decision.id)
                )
        await self.index(decision)
        return IngestResult(decision, supersedes)

    async def _normalize(self, text: str, earlier: Sequence[Decision]) -> _Normalized | None:
        if self._chat is None:
            return None
        listing = (
            "\n".join(f"- id {d.id} ({d.decided_on:%Y-%m-%d}): {d.statement}" for d in earlier)
            or "(none)"
        )
        request = ChatRequest(
            system=PROMPT,
            user=f"NEW:\n{text[:4000]}\n\nEARLIER:\n{listing}",
            temperature=0,
            max_tokens=300,
            json_schema=SCHEMA,
            schema_name="decision",
        )
        try:
            result = await self._chat.complete(request)
            return _Normalized.model_validate(json.loads(result.text))
        except (ChatUnavailableError, json.JSONDecodeError, ValidationError) as exc:
            log.warning("Decision normalisation skipped (%s); storing as written", exc)
            return None

    async def _candidates(self, text: str, *, exclude: int | None) -> list[Decision]:
        """Earlier, still-active decisions that look like the same subject."""
        if self._retriever is None:
            return []
        hits = await self._retriever.search(text, SearchFilters(kinds=["decision"]), limit=10)
        ids = []
        for hit in hits:
            close = (
                hit.similarity is None
                or hit.similarity >= CANDIDATE_SIMILARITY
                or "text" in hit.matched_by
            )
            if close and hit.source_id:
                ids.append(hit.source_id)
        if not ids:
            return []
        async with self._sessions() as session:
            refs = await session.scalars(select(Source.external_id).where(Source.id.in_(ids)))
            decision_ids = [int(r.split(":", 1)[1]) for r in refs if r.startswith("decision:")]
            rows = await session.scalars(
                select(Decision).where(
                    Decision.id.in_(decision_ids),
                    Decision.superseded_by.is_(None),
                    Decision.id != (exclude or -1),
                )
            )
            return list(rows)[:MAX_CANDIDATES]

    async def _by_source(self, kind: str, ref: str) -> Decision | None:
        async with self._sessions() as session:
            return await session.scalar(
                select(Decision).where(Decision.source_kind == kind, Decision.source_ref == ref)
            )

    async def _upsert(self, c: Candidate, topic: str, statement: str) -> Decision:
        values = {
            "topic": topic,
            "statement": statement,
            "decided_on": c.decided_on,
            "source_kind": c.source_kind,
            "source_ref": c.source_ref,
            "url": c.url,
            "author_id": c.author_id,
            "author_name": c.author_name,
        }
        upsert = insert(Decision).values(**values)
        upsert = upsert.on_conflict_do_update(
            constraint="uq_decisions_source",
            set_={k: upsert.excluded[k] for k in ("topic", "statement", "url", "decided_on")},
        )
        async with self._sessions() as session, session.begin():
            decision_id = await session.scalar(upsert.returning(Decision.id))
        decision = await self.get(int(decision_id or 0))
        assert decision is not None
        return decision

    async def index(self, decision: Decision) -> None:
        """Searchable for /decisions and /ask. Skipped (and retried later) if embeddings
        are paused; the decision itself is already saved."""
        if self._indexer is None:
            return
        try:
            await self._indexer.index(
                [
                    SourceDocument(
                        kind="decision",
                        external_id=f"decision:{decision.id}",
                        url=decision.url,
                        title=f"Decision · {decision.topic or 'general'}",
                        text=decision.statement,
                        author_id=decision.author_id,
                        author_name=decision.author_name,
                        created_at=datetime.combine(decision.decided_on, datetime.min.time(), UTC),
                        strategy="message",
                    )
                ]
            )
        except EmbeddingError as exc:
            log.info("Decision %s saved but not indexed yet: %s", decision.id, exc)

    async def index_missing(self) -> int:
        """Index decisions saved while embeddings were paused."""
        async with self._sessions() as session:
            indexed = set(
                await session.scalars(select(Source.external_id).where(Source.kind == "decision"))
            )
            decisions = (await session.scalars(select(Decision))).all()
        missing = [d for d in decisions if f"decision:{d.id}" not in indexed]
        for decision in missing:
            await self.index(decision)
        return len(missing)

    async def remove(self, kind: str, ref: str) -> bool:
        async with self._sessions() as session, session.begin():
            removed = await session.scalar(
                delete(Decision)
                .where(Decision.source_kind == kind, Decision.source_ref == ref)
                .returning(Decision.id)
            )
            if removed is not None:
                await session.execute(
                    delete(Source).where(Source.external_id == f"decision:{removed}")
                )
        return removed is not None

    # --- queries ----------------------------------------------------------------

    async def get(self, decision_id: int) -> Decision | None:
        async with self._sessions() as session:
            return await session.get(Decision, decision_id)

    async def known_refs(self, kind: str) -> set[str]:
        async with self._sessions() as session:
            return set(
                await session.scalars(
                    select(Decision.source_ref).where(Decision.source_kind == kind)
                )
            )

    async def search(self, topic: str | None, *, since: date | None = None) -> list[Decision]:
        """Newest first. Matches by meaning (search index) and by words in topic/statement."""
        ids: set[int] = set()
        query = select(Decision)
        if topic:
            words = [w for w in re.findall(r"[\w+#.-]{3,}", topic.lower())] or [topic.lower()]
            word_match = or_(
                *(
                    or_(
                        func.lower(Decision.topic).contains(w),
                        func.lower(Decision.statement).contains(w),
                    )
                    for w in words
                )
            )
            if self._retriever is not None:
                hits = await self._retriever.search(
                    topic, SearchFilters(kinds=["decision"]), limit=RESULTS
                )
                async with self._sessions() as session:
                    refs = await session.scalars(
                        select(Source.external_id).where(
                            Source.id.in_(
                                [
                                    h.source_id
                                    for h in hits
                                    if h.similarity is None or h.similarity >= 0.5
                                ]
                            )
                        )
                    )
                    ids = {int(r.split(":", 1)[1]) for r in refs if r.startswith("decision:")}
            query = query.where(or_(word_match, Decision.id.in_(ids)) if ids else word_match)
        if since:
            query = query.where(Decision.decided_on >= since)
        async with self._sessions() as session:
            rows = await session.scalars(
                query.order_by(desc(Decision.decided_on), desc(Decision.id)).limit(RESULTS)
            )
            return list(rows)

    async def by_ids(self, ids: Sequence[int]) -> dict[int, Decision]:
        if not ids:
            return {}
        async with self._sessions() as session:
            rows = await session.scalars(select(Decision).where(Decision.id.in_(list(ids))))
            return {d.id: d for d in rows}

    async def purge_author(self, author_id: str) -> int:
        async with self._sessions() as session, session.begin():
            rows = await session.scalars(
                delete(Decision).where(Decision.author_id == author_id).returning(Decision.id)
            )
            return len(list(rows))
