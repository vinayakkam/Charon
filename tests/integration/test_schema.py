"""Needs the local database: docker compose up -d db && uv run alembic upgrade head."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from charon.db.session import alembic_head, check_db, create_engine, ensure_schema_current
from charon.settings import DatabaseSettings

pytestmark = pytest.mark.integration


async def _engine_or_skip():  # type: ignore[no-untyped-def]
    engine = create_engine(DatabaseSettings().database_url)
    health = await check_db(engine)
    if not health.ok:
        await engine.dispose()
        pytest.skip("database not reachable")
    return engine


async def test_schema_is_at_head() -> None:
    engine = await _engine_or_skip()
    try:
        assert await ensure_schema_current(engine) == alembic_head()
    finally:
        await engine.dispose()


async def test_pgvector_installed() -> None:
    engine = await _engine_or_skip()
    try:
        async with engine.connect() as conn:
            installed = await conn.scalar(
                text("SELECT count(*) FROM pg_extension WHERE extname = 'vector'")
            )
        assert installed == 1
    finally:
        await engine.dispose()
