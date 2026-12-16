"""merge printstack and v0.17.1 heads

Revision ID: 4ce520595d5f
Revises: b3c9bf5811e3, be5cd8cdd20b
Create Date: 2026-12-16 14:37:37.855610

"""
from typing import Sequence, Union

from alembic import op
from app.db import (
    config_edit_contracts_v6,
    config_edit_contracts_v7,
    notification_edit_contracts_v1,
    search_edit_contracts_v1,
    spoolman_edit_contracts_v1,
)

# revision identifiers, used by Alembic.
revision: str = '4ce520595d5f'
down_revision: Union[str, Sequence[str], None] = ('b3c9bf5811e3', 'be5cd8cdd20b')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Leave one set of edit triggers, whichever branch ran last.

    The PancakeSlicer migrations were released on top of 0.16 and reinstall the v6
    vault-configuration trigger after rebuilding ``system_config``; 0.17 replaced it
    with v7. Depending on the order the two branches are applied in, v6 would be
    left beside v7 or instead of it.
    """
    connection = op.get_bind()
    config_edit_contracts_v6.uninstall(connection)
    config_edit_contracts_v7.install(connection)
    notification_edit_contracts_v1.install(connection)
    search_edit_contracts_v1.install(connection)
    spoolman_edit_contracts_v1.install(connection)


def downgrade() -> None:
    """Nothing to undo: each parent owns its own schema."""
