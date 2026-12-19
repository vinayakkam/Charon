"""Meetings, action items, and the durable job queue.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MEETING_STATUSES = ("queued", "transcribing", "summarizing", "done", "needs_review", "failed")


def upgrade() -> None:
    statuses = ", ".join(f"'{s}'" for s in MEETING_STATUSES)
    op.create_table(
        "meetings",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("guild_id", sa.BigInteger, nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("held_on", sa.Date, nullable=False),
        sa.Column("uploaded_by", sa.BigInteger, nullable=False),
        sa.Column("uploaded_by_name", sa.String(100), nullable=False),
        sa.Column("upload_channel_id", sa.BigInteger),
        sa.Column("source_filename", sa.String(255), nullable=False),
        sa.Column("source_kind", sa.String(8), nullable=False),  # audio | text
        sa.Column("status", sa.String(16), nullable=False, server_default="queued"),
        sa.Column("error", sa.Text),
        sa.Column("transcript", sa.Text),
        sa.Column("transcript_provider", sa.String(32)),
        sa.Column("summary", postgresql.JSONB, nullable=False, server_default="[]"),
        sa.Column("decisions", postgresql.JSONB, nullable=False, server_default="[]"),
        sa.Column("summary_provider", sa.String(32)),
        sa.Column("posted_channel_id", sa.BigInteger),
        sa.Column("posted_message_id", sa.BigInteger),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(f"status IN ({statuses})", name="ck_meetings_status"),
        sa.CheckConstraint("source_kind IN ('audio', 'text')", name="ck_meetings_source_kind"),
    )
    op.create_index("ix_meetings_held_on", "meetings", ["held_on"])

    op.create_table(
        "action_items",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "meeting_id",
            sa.Integer,
            sa.ForeignKey("meetings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("task", sa.Text, nullable=False),
        sa.Column("owner_discord_id", sa.BigInteger),
        sa.Column("owner_name", sa.String(100)),  # as said in the meeting
        sa.Column("due_on", sa.Date),
        sa.Column("due_text", sa.String(100)),  # as said, e.g. "next Friday"
        sa.Column("quote", sa.Text),
        sa.Column("status", sa.String(8), nullable=False, server_default="open"),
        sa.Column("done_at", sa.DateTime(timezone=True)),
        sa.Column("done_by", sa.BigInteger),
        sa.CheckConstraint("status IN ('open', 'done')", name="ck_action_items_status"),
    )
    op.create_index("ix_action_items_owner", "action_items", ["owner_discord_id", "status"])
    op.create_index("ix_action_items_meeting", "action_items", ["meeting_id"])

    op.create_table(
        "jobs",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("kind", sa.String(64), nullable=False),
        sa.Column("payload", postgresql.JSONB, nullable=False, server_default="{}"),
        sa.Column("status", sa.String(16), nullable=False, server_default="queued"),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer, nullable=False, server_default="3"),
        sa.Column(
            "run_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("locked_until", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.Text),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'done', 'failed')", name="ck_jobs_status"
        ),
    )
    op.create_index("ix_jobs_due", "jobs", ["status", "run_at"])


def downgrade() -> None:
    op.drop_table("jobs")
    op.drop_table("action_items")
    op.drop_table("meetings")
