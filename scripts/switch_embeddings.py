"""Switch the embedding model: check the new one works, clear the index, re-index.

    uv run python -m scripts.switch_embeddings          (shows what would happen)
    uv run python -m scripts.switch_embeddings --yes    (does it)

Set EMBEDDING_PROVIDER (and its keys) in .env first. Only the search index is cleared;
meetings, decisions, action items and GitHub facts are kept and re-indexed when Charon
next starts. Stop Charon before running this.
"""

from __future__ import annotations

import asyncio
import sys

from charon.db.session import create_engine, create_sessionmaker
from charon.integrations.embeddings import EmbeddingError
from charon.services import embedding_guard
from charon.services.search import build_search
from charon.settings import SettingsError, load_settings


async def main(confirmed: bool) -> int:
    try:
        settings = load_settings()
    except SettingsError as exc:
        print(exc, file=sys.stderr)
        return 2
    engine = create_engine(settings.database_url)
    sessions = create_sessionmaker(engine)
    try:
        search = build_search(settings, sessions)
        if search is None:
            print("No embedding provider is configured (check EMBEDDING_PROVIDER and its keys).")
            return 2
        print(f"New model: {settings.embedding_model_id}")
        try:
            vector = await search.embeddings.embed_query("test: does this model answer?")
        except EmbeddingError as exc:
            print(f"The new model didn't answer: {exc}\nNothing was changed.")
            return 1
        print(f"It works ({len(vector)} dimensions).")
        if not confirmed:
            print("Run again with --yes to clear the search index and re-index with it.")
            return 0
        counts = await embedding_guard.switch(sessions, settings)
        print(
            f"Cleared {counts['sources']} sources ({counts['chunks']} chunks); "
            f"{counts['repos']} repos and {counts['channels']} channels will re-sync.\n"
            "Start Charon: GitHub re-indexes within a minute, channels on start, decisions and "
            "meeting transcripts within 30 minutes."
        )
        return 0
    finally:
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main("--yes" in sys.argv)))
