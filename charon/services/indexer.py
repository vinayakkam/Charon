"""Write side of search: store sources, chunk them, embed the chunks.

- Unchanged content (same hash) is never re-embedded.
- Opted-out authors are skipped here, and filtered again at query time.
- Work is committed in small groups, so an interrupted run (rate limit, restart)
  keeps everything finished so far and the next run picks up the rest.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import delete, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import Chunk, OptOut, Source
from charon.integrations.embeddings import DocumentText, EmbeddingProvider
from charon.services.chunking import Strategy, chunk_text

log = logging.getLogger(__name__)

# Documents embedded per round. Large enough that Gemini requests go out full
# (EMBED_BATCH_SIZE texts each) to stretch the daily request quota; small enough that
# an interrupted run loses little.
GROUP_SIZE = 100


@dataclass(frozen=True)
class SourceDocument:
    kind: str
    external_id: str
    url: str
    text: str
    title: str | None = None
    author_id: str | None = None
    author_name: str | None = None
    channel_id: int | None = None
    repo: str | None = None
    created_at: datetime | None = None
    strategy: Strategy = "prose"
    path: str | None = None  # file path, for code chunks
    upstream_version: str | None = None  # blob sha / updated_at: skip refetching if unchanged

    @property
    def content_hash(self) -> str:
        digest = hashlib.sha256()
        for part in (self.strategy, self.path or "", self.title or "", self.text):
            digest.update(part.encode("utf-8"))
            digest.update(b"\x00")
        return digest.hexdigest()


@dataclass
class IndexResult:
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped_optout: int = 0
    empty: int = 0
    chunks_written: int = 0
    failed: list[str] = field(default_factory=list)

    def merge(self, other: IndexResult) -> None:
        self.added += other.added
        self.updated += other.updated
        self.unchanged += other.unchanged
        self.skipped_optout += other.skipped_optout
        self.empty += other.empty
        self.chunks_written += other.chunks_written
        self.failed.extend(other.failed)


class Indexer:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], embeddings: EmbeddingProvider
    ) -> None:
        self._sessions = sessions
        self._embeddings = embeddings

    async def _opted_out(self, session: AsyncSession, author_ids: set[str]) -> set[str]:
        if not author_ids:
            return set()
        rows = await session.scalars(select(OptOut.user_id).where(OptOut.user_id.in_(author_ids)))
        return set(rows)

    async def _existing_hashes(
        self, session: AsyncSession, docs: Sequence[SourceDocument]
    ) -> dict[tuple[str, str], str]:
        keys = [(d.kind, d.external_id) for d in docs]
        rows = await session.execute(
            select(Source.kind, Source.external_id, Source.content_hash).where(
                tuple_(Source.kind, Source.external_id).in_(keys)
            )
        )
        return {(kind, ext): digest for kind, ext, digest in rows}

    async def index(self, documents: Sequence[SourceDocument]) -> IndexResult:
        total = IndexResult()
        for start in range(0, len(documents), GROUP_SIZE):
            total.merge(await self._index_group(documents[start : start + GROUP_SIZE]))
        return total

    async def _index_group(self, docs: Sequence[SourceDocument]) -> IndexResult:
        result = IndexResult()
        async with self._sessions() as session:
            authors = {d.author_id for d in docs if d.author_id}
            blocked = await self._opted_out(session, authors)
            existing = await self._existing_hashes(session, docs)

        todo: list[tuple[SourceDocument, list[str], bool]] = []
        for doc in docs:
            if doc.author_id in blocked:
                result.skipped_optout += 1
                continue
            known = existing.get((doc.kind, doc.external_id))
            if known == doc.content_hash:
                result.unchanged += 1
                continue
            pieces = chunk_text(doc.text, doc.strategy, path=doc.path)
            if not pieces:
                result.empty += 1
                continue
            todo.append((doc, pieces, known is not None))

        if not todo:
            return result

        # Embed outside any transaction: never hold a DB transaction open across
        # a network call that can wait on rate limits.
        texts = [DocumentText(text=p, title=doc.title) for doc, pieces, _ in todo for p in pieces]
        vectors = await self._embeddings.embed_documents(texts)

        async with self._sessions() as session, session.begin():
            cursor = 0
            for doc, pieces, is_update in todo:
                source_id = await self._upsert_source(session, doc)
                await session.execute(delete(Chunk).where(Chunk.source_id == source_id))
                session.add_all(
                    Chunk(
                        source_id=source_id,
                        ordinal=i,
                        text=piece,
                        embedding=vectors[cursor + i],
                        kind=doc.kind,
                        repo=doc.repo,
                        channel_id=doc.channel_id,
                        author_id=doc.author_id,
                        created_at=doc.created_at,
                    )
                    for i, piece in enumerate(pieces)
                )
                cursor += len(pieces)
                result.chunks_written += len(pieces)
                if is_update:
                    result.updated += 1
                else:
                    result.added += 1
        return result

    async def _upsert_source(self, session: AsyncSession, doc: SourceDocument) -> int:
        values = {
            "kind": doc.kind,
            "external_id": doc.external_id,
            "url": doc.url,
            "title": doc.title,
            "author_id": doc.author_id,
            "author_name": doc.author_name,
            "channel_id": doc.channel_id,
            "repo": doc.repo,
            "created_at": doc.created_at,
            "content_hash": doc.content_hash,
            "upstream_version": doc.upstream_version,
        }
        upsert = insert(Source).values(**values)
        upsert = upsert.on_conflict_do_update(
            constraint="uq_sources_kind_external_id",
            set_={k: upsert.excluded[k] for k in values if k not in ("kind", "external_id")},
        )
        source_id = await session.scalar(upsert.returning(Source.id))
        assert source_id is not None
        return int(source_id)

    async def known_versions(
        self, kinds: Sequence[str], external_ids: Sequence[str]
    ) -> dict[str, str]:
        """external_id → stored upstream_version, so callers skip unchanged downloads."""
        if not external_ids:
            return {}
        result: dict[str, str] = {}
        async with self._sessions() as session:
            for start in range(0, len(external_ids), 1000):
                rows = await session.execute(
                    select(Source.external_id, Source.upstream_version).where(
                        Source.kind.in_(list(kinds)),
                        Source.external_id.in_(list(external_ids[start : start + 1000])),
                        Source.upstream_version.is_not(None),
                    )
                )
                result.update({ext: version for ext, version in rows if version})
        return result

    async def delete_missing(self, *, repo: str, kinds: Sequence[str], keep: set[str]) -> int:
        """Remove sources of these kinds in a repo that are no longer upstream."""
        async with self._sessions() as session, session.begin():
            existing = await session.execute(
                select(Source.id, Source.external_id).where(
                    Source.repo == repo, Source.kind.in_(list(kinds))
                )
            )
            stale = [sid for sid, ext in existing if ext not in keep]
            if stale:
                await session.execute(delete(Source).where(Source.id.in_(stale)))
        return len(stale)

    async def delete(self, kind: str, external_id: str) -> bool:
        async with self._sessions() as session, session.begin():
            deleted = await session.scalar(
                delete(Source)
                .where(Source.kind == kind, Source.external_id == external_id)
                .returning(Source.id)
            )
        return deleted is not None

    async def purge_author(self, author_id: str) -> int:
        """Remove everything an author wrote (used by /optout). Returns sources removed."""
        async with self._sessions() as session, session.begin():
            rows = await session.scalars(
                delete(Source).where(Source.author_id == author_id).returning(Source.id)
            )
            return len(list(rows))
