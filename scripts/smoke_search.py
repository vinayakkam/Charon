"""Live check of the search stack with real Gemini embeddings.

    uv run python -m scripts.smoke_search

Indexes a few sample texts (kind "smoke"), asks questions, prints the top match,
then deletes the samples. Uses about 3 Gemini requests.
"""

from __future__ import annotations

import asyncio
import sys

from sqlalchemy import delete

from charon.db.models import Source
from charon.db.session import create_engine, create_sessionmaker
from charon.services.indexer import SourceDocument
from charon.services.retrieval import SearchFilters
from charon.services.search import build_search
from charon.settings import SettingsError, load_settings

SAMPLES = [
    SourceDocument(
        kind="smoke",
        external_id="smoke:reminders",
        url="https://example.test/reminders",
        title="Reminder design",
        text="Meeting reminders are stored in a jobs table and posted one hour before "
        "the meeting starts, so they survive restarts.",
    ),
    SourceDocument(
        kind="smoke",
        external_id="smoke:digest",
        url="https://example.test/digest",
        title="Digest schedule",
        text="The weekly digest is posted every Monday at 10:00 IST and lists merged "
        "pull requests, new issues, decisions and meetings.",
    ),
    SourceDocument(
        kind="smoke",
        external_id="smoke:database",
        url="https://example.test/database",
        title="Database decision",
        text="The team picked Neon Postgres with the pgvector extension to store search data.",
    ),
]

QUESTIONS = [
    ("What happens before a meeting?", "https://example.test/reminders"),
    ("Which database do we use for search?", "https://example.test/database"),
]


async def main() -> int:
    try:
        settings = load_settings()
    except SettingsError as exc:
        print(exc, file=sys.stderr)
        return 2

    engine = create_engine(settings.database_url)
    sessions = create_sessionmaker(engine)
    search = build_search(settings, sessions)
    if search is None:
        print("GEMINI_API_KEY is not set.", file=sys.stderr)
        return 2

    failures = 0
    try:
        result = await search.indexer.index(SAMPLES)
        print(
            f"Indexed: {result.added} added, {result.unchanged} unchanged, "
            f"{result.chunks_written} chunks"
        )
        for question, expected in QUESTIONS:
            hits = await search.retriever.search(question, SearchFilters(kinds=["smoke"]), limit=3)
            top = hits[0] if hits else None
            ok = top is not None and top.url == expected
            failures += 0 if ok else 1
            similarity = f"{top.similarity:.3f}" if top and top.similarity is not None else "-"
            print(f"{'PASS' if ok else 'FAIL'}  {question}")
            print(
                f"      top: {top.title if top else 'nothing'}  similarity {similarity}  "
                f"via {', '.join(sorted(top.matched_by)) if top else '-'}"
            )
    finally:
        async with sessions() as session, session.begin():
            await session.execute(delete(Source).where(Source.kind == "smoke"))
        await engine.dispose()
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
