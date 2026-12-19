"""Async engine, sessions, and the startup schema check."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from charon.settings import PROJECT_ROOT


def create_engine(database_url: str) -> AsyncEngine:
    # pool_pre_ping: Neon drops idle connections; detect that before handing one out.
    return create_async_engine(database_url, pool_pre_ping=True, pool_size=5, max_overflow=5)


def create_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


class SchemaError(RuntimeError):
    """Database is reachable but not migrated to the code's revision."""


def alembic_head(root: Path = PROJECT_ROOT) -> str | None:
    config = AlembicConfig(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    return ScriptDirectory.from_config(config).get_current_head()


async def current_revision(engine: AsyncEngine) -> str | None:
    async with engine.connect() as conn:
        exists = await conn.scalar(text("SELECT to_regclass('public.alembic_version') IS NOT NULL"))
        if not exists:
            return None
        revision = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        return str(revision) if revision is not None else None


async def ensure_schema_current(engine: AsyncEngine) -> str:
    """Refuse to run against an unmigrated or out-of-date database."""
    head = alembic_head()
    current = await current_revision(engine)
    if current != head:
        raise SchemaError(
            f"Database is at revision {current or 'none'}, code expects {head}. "
            "Run: uv run alembic upgrade head"
        )
    assert head is not None
    return head


async def ensure_vector_dimensions(engine: AsyncEngine, expected: int) -> None:
    """EMBEDDING_DIMENSIONS must match the chunks.embedding column, or inserts fail."""
    async with engine.connect() as conn:
        actual = await conn.scalar(
            text(
                "SELECT atttypmod FROM pg_attribute "
                "WHERE attrelid = 'chunks'::regclass AND attname = 'embedding'"
            )
        )
    if actual != expected:
        raise SchemaError(
            f"EMBEDDING_DIMENSIONS is {expected} but the database stores {actual}-dim vectors. "
            "Changing it needs a new migration and a full re-index."
        )


@dataclass(frozen=True)
class DbHealth:
    ok: bool
    latency_ms: float | None
    revision: str | None
    error: str | None = None


async def check_db(engine: AsyncEngine) -> DbHealth:
    start = time.perf_counter()
    try:
        revision = await current_revision(engine)
    except Exception as exc:  # health check reports, never raises
        return DbHealth(ok=False, latency_ms=None, revision=None, error=type(exc).__name__)
    latency = (time.perf_counter() - start) * 1000
    return DbHealth(ok=True, latency_ms=round(latency, 1), revision=revision)
