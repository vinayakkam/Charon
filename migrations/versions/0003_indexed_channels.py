"""Channel allowlist with a resumable read cursor.

`cursor_message_id` is the newest message id indexed in the channel (by backfill or
live intake), so a restart catches up from there instead of rereading history.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "indexed_channels",
        sa.Column("channel_id", sa.BigInteger, primary_key=True),
        sa.Column("guild_id", sa.BigInteger, nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("added_by", sa.BigInteger),
        sa.Column(
            "added_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("cursor_message_id", sa.BigInteger),
        sa.Column("backfill_done", sa.Boolean, nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_table("indexed_channels")
