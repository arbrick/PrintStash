"""add pancake process setting

Revision ID: b3c9bf5811e3
Revises: 81e0f55c3615
Create Date: 2026-12-12 18:17:42.179752

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op
from app.db import (
    config_edit_contracts_v6,
    notification_edit_contracts_v1,
    search_edit_contracts_v1,
    spoolman_edit_contracts_v1,
)

# revision identifiers, used by Alembic.
revision: str = "b3c9bf5811e3"
down_revision: Union[str, Sequence[str], None] = "81e0f55c3615"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _restore_edit_triggers() -> None:
    # SQLite batch mode replaces the table and drops its triggers.
    connection = op.get_bind()
    config_edit_contracts_v6.install(connection)
    notification_edit_contracts_v1.install(connection)
    search_edit_contracts_v1.install(connection)
    spoolman_edit_contracts_v1.install(connection)


def upgrade() -> None:
    with op.batch_alter_table("system_config", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("pancake_process", sa.String(length=255), nullable=True)
        )
    _restore_edit_triggers()


def downgrade() -> None:
    with op.batch_alter_table("system_config", schema=None) as batch_op:
        batch_op.drop_column("pancake_process")
    _restore_edit_triggers()
