"""Store the filament-to-toolhead map chosen for a print job.

Revision ID: c085c65812ce
Revises: 607732bccdaa
Create Date: 2026-12-07 16:48:14.192837

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c085c65812ce"
down_revision: Union[str, Sequence[str], None] = "607732bccdaa"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # A table rebuild would break the analytics triggers on print_jobs.
    with op.batch_alter_table("print_jobs", schema=None, recreate="never") as batch_op:
        batch_op.add_column(
            sa.Column("tool_map", sa.JSON(none_as_null=True), nullable=True)
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("print_jobs", schema=None, recreate="never") as batch_op:
        batch_op.drop_column("tool_map")
