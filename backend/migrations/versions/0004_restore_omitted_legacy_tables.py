"""Create base tables omitted by the earliest desktop database.

Revision ID: 0004_restore_omitted_legacy_tables
Revises: 0003_coding_execution_state
Create Date: 2026-12-02
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0004_restore_omitted_legacy_tables"
down_revision: Union[str, None] = "0003_coding_execution_state"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_exists(name: str) -> bool:
    return name in sa.inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    # The original desktop schema already has the other four base tables.
    # Add only tables that are missing so user conversations and documents stay intact.
    if not _table_exists("document_chunks"):
        op.create_table(
            "document_chunks",
            sa.Column("id", sa.Integer(), primary_key=True, index=True, nullable=False),
            sa.Column("document_id", sa.Integer(), nullable=False, index=True),
            sa.Column("chunk_index", sa.Integer(), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("embedding", sa.Text(), nullable=False),
            sa.Column("embedding_model", sa.String(length=160), nullable=False),
            sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        )

    if not _table_exists("agent_runs"):
        op.create_table(
            "agent_runs",
            sa.Column("id", sa.Integer(), primary_key=True, index=True, nullable=False),
            sa.Column("task", sa.Text(), nullable=False),
            sa.Column("project_name", sa.String(length=255), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False),
            sa.Column("events", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )


def downgrade() -> None:
    # These tables may have existed before this revision. A downgrade must not
    # delete any persisted rows, so this compatibility revision is intentionally
    # irreversible.
    pass
