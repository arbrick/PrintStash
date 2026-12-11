"""Add nullable PancakeSlicer integration overrides to system_config.

Revision ID: 81e0f55c3615
Revises: 607732bccdaa
Create Date: 2026-12-07 19:17:26.518940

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
revision: str = "81e0f55c3615"
down_revision: Union[str, Sequence[str], None] = "607732bccdaa"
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
            sa.Column(
                "pancake_edit_version",
                sa.BigInteger(),
                server_default="1",
                nullable=False,
            )
        )
        batch_op.add_column(
            sa.Column("pancake_url", sa.String(length=2048), nullable=True)
        )
        # EncryptedText persists ciphertext in a regular TEXT column.
        batch_op.add_column(sa.Column("pancake_token", sa.Text(), nullable=True))
        batch_op.add_column(
            sa.Column("pancake_printer", sa.String(length=255), nullable=True)
        )
        batch_op.add_column(sa.Column("pancake_import_mode", sa.Text(), nullable=True))
        batch_op.create_check_constraint(
            batch_op.f("ck_system_config_pancake_import_mode_values"),
            "pancake_import_mode IN ('ask', 'objects', 'settings')",
        )
    _restore_edit_triggers()


def downgrade() -> None:
    with op.batch_alter_table("system_config", schema=None) as batch_op:
        batch_op.drop_constraint(
            batch_op.f("ck_system_config_pancake_import_mode_values"), type_="check"
        )
        batch_op.drop_column("pancake_import_mode")
        batch_op.drop_column("pancake_printer")
        batch_op.drop_column("pancake_token")
        batch_op.drop_column("pancake_url")
        batch_op.drop_column("pancake_edit_version")
    _restore_edit_triggers()
