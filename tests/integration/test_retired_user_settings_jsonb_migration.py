from __future__ import annotations

import importlib
import json
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url
from framework.services.settings_service import SettingsService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


def test_remove_retired_user_settings_preserves_current_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0151_remove_retired_user_settings"))
    engine = sa.create_engine(_sync_url())
    legacy_settings = {
        "personalization": {
            "aboutUser": "Operations lead",
            "voice": "friendly",
            "style": "balanced",
            "verbosity": "high",
            "customInstructions": "Prefer examples.",
            "baseStyleTone": "warm",
        },
        "capabilities": {
            "enablePlanning": False,
            "enableReflection": True,
            "archivalAutoRecall": True,
        },
        "appearance": {"chatBackgroundCss": "linear-gradient(#fff, #eee)"},
    }
    current_settings = {
        "personalization": {"aboutUser": "Current user"},
        "capabilities": {"enableReflection": False},
    }

    with engine.begin() as connection:
        connection.execute(
            sa.text(
                """
                CREATE TEMP TABLE user_settings (
                    id TEXT PRIMARY KEY,
                    settings JSONB NOT NULL
                ) ON COMMIT DROP
                """
            )
        )
        connection.execute(
            sa.text(
                """
                INSERT INTO user_settings (id, settings)
                VALUES (:id, CAST(:settings AS JSONB))
                """
            ),
            [
                {"id": "legacy", "settings": json.dumps(legacy_settings)},
                {"id": "current", "settings": json.dumps(current_settings)},
            ],
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        migrated = dict(connection.execute(sa.text("SELECT id, settings FROM user_settings ORDER BY id")).all())

    engine.dispose()

    expected_legacy = {
        "personalization": {"aboutUser": "Operations lead"},
        "capabilities": {"enableReflection": True, "archivalAutoRecall": True},
        "appearance": {"chatBackgroundCss": "linear-gradient(#fff, #eee)"},
    }
    assert migrated == {"current": current_settings, "legacy": expected_legacy}
    assert SettingsService._validate_stored_settings(migrated["legacy"]) == expected_legacy
