"""coding agent tasks and checkpoints

Revision ID: 0002_coding_tasks
Revises: 0002_project_memory
Create Date: 2026-11-14
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0002_coding_tasks"
down_revision: Union[str, None] = "0002_project_memory"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_exists(name: str) -> bool:
    return name in sa.inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    if not _table_exists("coding_tasks"):
        op.create_table(
            "coding_tasks",
            sa.Column("id", sa.Integer(), primary_key=True, index=True, nullable=False),
            sa.Column("task", sa.Text(), nullable=False),
            sa.Column("project_name", sa.String(length=255), nullable=False),
            sa.Column("workspace_path", sa.Text(), nullable=False),
            sa.Column("status", sa.String(length=40), nullable=False),
            sa.Column("plan", sa.Text(), nullable=False),
            sa.Column("proposals", sa.Text(), nullable=False),
            sa.Column("proposal_set_id", sa.String(length=64), nullable=True),
            sa.Column("summary", sa.Text(), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
    if not _table_exists("coding_task_events"):
        op.create_table(
            "coding_task_events",
            sa.Column("id", sa.Integer(), primary_key=True, index=True, nullable=False),
            sa.Column("task_id", sa.Integer(), nullable=False),
            sa.Column("iteration", sa.Integer(), nullable=False),
            sa.Column("agent_role", sa.String(length=40), nullable=False),
            sa.Column("event_type", sa.String(length=40), nullable=False),
            sa.Column("tool_name", sa.String(length=60), nullable=True),
            sa.Column("tool_input", sa.Text(), nullable=True),
            sa.Column("tool_output", sa.Text(), nullable=True),
            sa.Column("message", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["task_id"], ["coding_tasks.id"], ondelete="CASCADE"),
        )
        op.create_index("ix_coding_task_events_task_id", "coding_task_events", ["task_id"])

    if not _table_exists("checkpoints"):
        op.create_table(
            "checkpoints",
            sa.Column("id", sa.String(length=64), primary_key=True, index=True, nullable=False),
            sa.Column("task_id", sa.Integer(), nullable=False),
            sa.Column("project_name", sa.String(length=255), nullable=False),
            sa.Column("proposal_set_id", sa.String(length=64), nullable=False),
            sa.Column("files_manifest", sa.Text(), nullable=False),
            sa.Column("status", sa.String(length=40), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["task_id"], ["coding_tasks.id"], ondelete="CASCADE"),
        )
        op.create_index("ix_checkpoints_task_id", "checkpoints", ["task_id"])


def downgrade() -> None:
    if _table_exists("checkpoints"):
        op.drop_index("ix_checkpoints_task_id", table_name="checkpoints")
        op.drop_table("checkpoints")
    if _table_exists("coding_task_events"):
        op.drop_index("ix_coding_task_events_task_id", table_name="coding_task_events")
        op.drop_table("coding_task_events")
    if _table_exists("coding_tasks"):
        op.drop_table("coding_tasks")
