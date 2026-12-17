"""merge printstack and upstream main heads

Revision ID: 0e527260c2cb
Revises: 4ce520595d5f, 363452e00e52
Create Date: 2026-12-16 19:22:29.247622

"""
from typing import Sequence, Union

from alembic import op
from app.db import spoolman_target_contract

# revision identifiers, used by Alembic.
revision: str = '0e527260c2cb'
down_revision: Union[str, Sequence[str], None] = ('4ce520595d5f', '363452e00e52')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Reinstall the Spoolman target trigger.

    The PancakeSlicer migrations rebuild ``system_config`` on SQLite, which drops
    its triggers. When they run after the upstream migration that installed this
    one, an upgraded database would be left without it.
    """
    spoolman_target_contract.install(op.get_bind())


def downgrade() -> None:
    """Nothing to undo: each parent owns its own schema."""
