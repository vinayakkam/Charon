"""GitHub facts tables and sources.upstream_version.

Facts (repos, issues/PRs, commits) answer counts and lists in SQL; the LLM never
counts. `upstream_version` (a blob sha or updated_at) lets the sync skip downloading
anything that hasn't changed upstream.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("sources", sa.Column("upstream_version", sa.String(64)))

    op.create_table(
        "gh_repos",
        sa.Column("id", sa.BigInteger, primary_key=True),  # GitHub repo id
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("full_name", sa.String(255), nullable=False, unique=True),
        sa.Column("description", sa.Text),
        sa.Column("html_url", sa.Text, nullable=False),
        sa.Column("default_branch", sa.String(255), nullable=False),
        sa.Column("is_fork", sa.Boolean, nullable=False),
        sa.Column("is_archived", sa.Boolean, nullable=False),
        sa.Column("languages", postgresql.JSONB, nullable=False, server_default="{}"),
        sa.Column("stars", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True)),
        sa.Column("pushed_at", sa.DateTime(timezone=True)),
        sa.Column("synced_at", sa.DateTime(timezone=True)),  # issues/commits cursor
        sa.Column("files_synced_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_gh_repos_name_lower", "gh_repos", [sa.text("lower(name)")])

    op.create_table(
        "gh_issues",
        sa.Column(
            "repo_id", sa.BigInteger, sa.ForeignKey("gh_repos.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("number", sa.Integer, primary_key=True),
        sa.Column("is_pr", sa.Boolean, nullable=False),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("author_login", sa.String(255)),
        sa.Column("author_is_bot", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("labels", postgresql.JSONB, nullable=False, server_default="[]"),
        sa.Column("comments", sa.Integer, nullable=False, server_default="0"),
        sa.Column("html_url", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.Column("merged_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_gh_issues_state", "gh_issues", ["repo_id", "is_pr", "state"])
    op.create_index("ix_gh_issues_created", "gh_issues", ["created_at"])
    op.create_index("ix_gh_issues_merged", "gh_issues", ["merged_at"])

    op.create_table(
        "gh_commits",
        sa.Column(
            "repo_id", sa.BigInteger, sa.ForeignKey("gh_repos.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("sha", sa.String(40), primary_key=True),
        sa.Column("author_login", sa.String(255)),
        sa.Column("author_name", sa.String(255)),
        sa.Column("message_title", sa.Text, nullable=False),
        sa.Column("html_url", sa.Text, nullable=False),
        sa.Column("committed_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_gh_commits_committed", "gh_commits", ["committed_at"])
    op.create_index("ix_gh_commits_author", "gh_commits", ["author_login"])


def downgrade() -> None:
    op.drop_table("gh_commits")
    op.drop_table("gh_issues")
    op.drop_table("gh_repos")
    op.drop_column("sources", "upstream_version")
