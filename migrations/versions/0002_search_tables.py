"""Search tables: sources, chunks, optouts.

Filter columns (kind, repo, channel, author, date) are copied onto chunks so every
filter runs inside the same index scan as the vector/full-text search, instead of
being applied afterwards to a truncated result.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EMBEDDING_DIMENSIONS = 768  # must match EMBEDDING_DIMENSIONS; checked at startup
KINDS = (
    "github_readme",
    "github_doc",
    "github_issue",
    "github_pr",
    "github_commit",
    "github_file",
    "discord_message",
    "meeting_transcript",
    "decision",
    "smoke",
)


def upgrade() -> None:
    kinds_sql = ", ".join(f"'{k}'" for k in KINDS)

    op.create_table(
        "sources",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("url", sa.Text, nullable=False),
        sa.Column("title", sa.Text),
        sa.Column("author_id", sa.String(64)),
        sa.Column("author_name", sa.String(255)),
        sa.Column("channel_id", sa.BigInteger),
        sa.Column("repo", sa.String(255)),
        sa.Column("created_at", sa.DateTime(timezone=True)),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column(
            "indexed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("kind", "external_id", name="uq_sources_kind_external_id"),
        sa.CheckConstraint(f"kind IN ({kinds_sql})", name="ck_sources_kind"),
    )
    op.create_index("ix_sources_author_id", "sources", ["author_id"])
    op.create_index("ix_sources_repo", "sources", ["repo"])
    op.create_index("ix_sources_channel_id", "sources", ["channel_id"])

    op.create_table(
        "chunks",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column(
            "source_id",
            sa.BigInteger,
            sa.ForeignKey("sources.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("ordinal", sa.Integer, nullable=False),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("embedding", Vector(EMBEDDING_DIMENSIONS), nullable=False),
        sa.Column(
            "tsv",
            postgresql.TSVECTOR,
            sa.Computed("to_tsvector('english', text)", persisted=True),
        ),
        # Copied from sources so filters stay inside the index scan.
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("repo", sa.String(255)),
        sa.Column("channel_id", sa.BigInteger),
        sa.Column("author_id", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("source_id", "ordinal", name="uq_chunks_source_ordinal"),
    )
    op.create_index(
        "ix_chunks_embedding_hnsw",
        "chunks",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )
    op.create_index("ix_chunks_tsv", "chunks", ["tsv"], postgresql_using="gin")
    op.create_index("ix_chunks_kind", "chunks", ["kind"])
    op.create_index("ix_chunks_repo", "chunks", ["repo"])
    op.create_index("ix_chunks_channel_id", "chunks", ["channel_id"])
    op.create_index("ix_chunks_author_id", "chunks", ["author_id"])
    op.create_index("ix_chunks_created_at", "chunks", ["created_at"])

    op.create_table(
        "optouts",
        sa.Column("user_id", sa.String(64), primary_key=True),
        sa.Column(
            "opted_out_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )


def downgrade() -> None:
    op.drop_table("optouts")
    op.drop_table("chunks")
    op.drop_table("sources")
