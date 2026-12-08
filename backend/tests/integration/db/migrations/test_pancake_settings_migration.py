"""Upgrade existing settings to the Pancake override columns.

SQLite rebuilds ``system_config`` here, which silently drops its edit triggers;
these tests go red if an upgraded install stops versioning other settings.
"""

from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlmodel import create_engine

from alembic import command
from app.db.migrate import _alembic_config
from app.db.url import normalize_database_url

PREVIOUS = "c085c65812ce"
REVISION = "81e0f55c3615"


@pytest.fixture
def upgraded(tmp_path: Path):
    url = f"sqlite:///{tmp_path / 'pancake.sqlite'}"
    config = _alembic_config(url)
    command.upgrade(config, PREVIOUS)
    engine = create_engine(normalize_database_url(url))
    with engine.begin() as connection:
        connection.execute(
            text("""
            INSERT INTO system_config (
                id, currency, auto_mark_known_good, external_libraries_enabled,
                notifications_enabled, spoolman_enabled, spoolman_write_enabled,
                spoolman_write_force, created_at, updated_at
            ) VALUES (
                1, 'EUR', true, false, false, false, false, false,
                CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
            )
        """)
        )
    command.upgrade(config, REVISION)
    try:
        yield config, engine
    finally:
        engine.dispose()


class TestPancakeSettingsMigration:
    def test_existing_settings_start_without_overrides(self, upgraded) -> None:
        _, engine = upgraded
        with engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT currency, pancake_url, pancake_token, pancake_import_mode, "
                    "pancake_edit_version FROM system_config WHERE id=1"
                )
            ).one()

        assert tuple(row) == ("EUR", None, None, None, 1)

    def test_rejects_an_unknown_import_mode(self, upgraded) -> None:
        _, engine = upgraded
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(
                text("UPDATE system_config SET pancake_import_mode='everything'")
            )

    @pytest.mark.parametrize("downgraded", [False, True], ids=["upgrade", "downgrade"])
    def test_other_settings_keep_their_edit_triggers(
        self, upgraded, downgraded
    ) -> None:
        config, engine = upgraded
        if downgraded:
            command.downgrade(config, PREVIOUS)

        with engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE system_config SET currency='GBP', spoolman_enabled=true, "
                    "notifications_enabled=true, ai_search_settings_json='{}'"
                )
            )
            versions = connection.execute(
                text(
                    "SELECT vault_edit_version, spoolman_edit_version, "
                    "notification_edit_version, search_edit_version FROM system_config"
                )
            ).one()

        assert tuple(versions) == (2, 2, 2, 2)
