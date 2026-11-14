"""project memory

Adds the project_memory table used by repository intelligence and project
memory.

A database written by the Phase 1 release before Alembic existed may already
contain this table, because that release created tables with
Base.metadata.create_all. Creation is therefore skipped when the table is
already present, and the downgrade only removes it when it exists.

Revision ID: 0002_project_memory
Revises: 0001_initial
Create Date: 2026-11-14
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0002_project_memory"
down_revision: Union[str, None] = "0001_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_exists(name: str) -> bool:
    return name in sa.inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    if _table_exists("project_memory"):
        return
    op.create_table(
        "project_memory",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("project_key", sa.String(length=160), nullable=False),
        sa.Column("project_name", sa.String(length=255), nullable=False),
        sa.Column("architecture_brief", sa.Text(), nullable=False),
        sa.Column("conventions", sa.Text(), nullable=False),
        sa.Column("decisions", sa.Text(), nullable=False),
        sa.Column("known_issues", sa.Text(), nullable=False),
        sa.Column("index_json", sa.Text(), nullable=False),
        sa.Column("file_count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_project_memory_id", "project_memory", ["id"])
    op.create_index("ix_project_memory_project_key", "project_memory", ["project_key"], unique=True)


def downgrade() -> None:
    if not _table_exists("project_memory"):
        return
    op.drop_index("ix_project_memory_project_key", table_name="project_memory")
    op.drop_index("ix_project_memory_id", table_name="project_memory")
    op.drop_table("project_memory")
