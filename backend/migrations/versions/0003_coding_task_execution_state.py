"""Persist coding-agent execution state and cloud-context consent.

Revision ID: 0003_coding_execution_state
Revises: 0002_coding_tasks
Create Date: 2026-12-01
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0003_coding_execution_state"
down_revision: Union[str, None] = "0002_coding_tasks"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("coding_tasks")}
    if "execution_state" not in columns:
        op.add_column(
            "coding_tasks",
            sa.Column("execution_state", sa.Text(), nullable=False, server_default="{}"),
        )
    if "cloud_context_consent" not in columns:
        op.add_column(
            "coding_tasks",
            sa.Column("cloud_context_consent", sa.Boolean(), nullable=False, server_default=sa.false()),
        )


def downgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("coding_tasks")}
    if "cloud_context_consent" in columns:
        op.drop_column("coding_tasks", "cloud_context_consent")
    if "execution_state" in columns:
        op.drop_column("coding_tasks", "execution_state")
