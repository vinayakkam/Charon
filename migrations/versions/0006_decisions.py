"""Decision log.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "decisions",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("topic", sa.String(60), nullable=False, server_default=""),
        sa.Column("statement", sa.Text, nullable=False),
        sa.Column("decided_on", sa.Date, nullable=False),
        sa.Column("source_kind", sa.String(16), nullable=False),  # discord | meeting | github
        sa.Column("source_ref", sa.String(255), nullable=False),
        sa.Column("url", sa.Text, nullable=False),
        sa.Column("author_id", sa.String(64)),  # Discord id or "gh:login", for opt-out
        sa.Column("author_name", sa.String(100)),
        sa.Column(
            "superseded_by",
            sa.Integer,
            sa.ForeignKey("decisions.id", ondelete="SET NULL"),
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("source_kind", "source_ref", name="uq_decisions_source"),
        sa.CheckConstraint(
            "source_kind IN ('discord', 'meeting', 'github')", name="ck_decisions_source_kind"
        ),
    )
    op.create_index("ix_decisions_decided_on", "decisions", ["decided_on"])
    op.create_index("ix_decisions_topic_lower", "decisions", [sa.text("lower(topic)")])
    op.create_index("ix_decisions_author", "decisions", ["author_id"])


def downgrade() -> None:
    op.drop_table("decisions")
