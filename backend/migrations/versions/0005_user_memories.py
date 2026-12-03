"""Add persistent user memories shared across conversations."""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0005_user_memories"
down_revision: Union[str, None] = "0004_restore_omitted_legacy_tables"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if "user_memories" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "user_memories",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_user_memories_id", "user_memories", ["id"])


def downgrade() -> None:
    if "user_memories" not in sa.inspect(op.get_bind()).get_table_names():
        return
    op.drop_index("ix_user_memories_id", table_name="user_memories")
    op.drop_table("user_memories")
