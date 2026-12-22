"""Add personal_tasks table for the AI personal assistant."""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0006_personal_tasks"
down_revision: Union[str, None] = "0005_user_memories"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if "personal_tasks" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "personal_tasks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("title", sa.String(length=240), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False, server_default=""),
        sa.Column("due_date", sa.String(length=40), nullable=True),
        sa.Column("priority", sa.String(length=16), nullable=False, server_default="medium"),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="open"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_personal_tasks_id", "personal_tasks", ["id"])


def downgrade() -> None:
    if "personal_tasks" not in sa.inspect(op.get_bind()).get_table_names():
        return
    op.drop_index("ix_personal_tasks_id", table_name="personal_tasks")
    op.drop_table("personal_tasks")
