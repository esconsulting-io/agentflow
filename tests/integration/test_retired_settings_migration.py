from __future__ import annotations

import importlib
import json
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required")
def test_upgrade_removes_only_the_retired_detected_timezone_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = importlib.import_module("migrations.versions.0239_remove_retired_detected_timezone")
    engine = sa.create_engine(_sync_url())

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
                VALUES
                    ('legacy', CAST(:legacy AS JSONB)),
                    ('clean', CAST(:clean AS JSONB)),
                    ('unrelated', CAST(:unrelated AS JSONB))
                """
            ),
            {
                "legacy": json.dumps(
                    {
                        "personalization": {
                            "aboutUser": "Operations lead",
                            "detectedTimezone": "America/New_York",
                        },
                        "model": {"selectedChatAgentId": "agent-1"},
                    }
                ),
                "clean": json.dumps({"personalization": {"aboutUser": "Operations lead"}}),
                "unrelated": json.dumps({"detectedTimezone": "America/New_York"}),
            },
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()

        rows = dict(connection.execute(sa.text("SELECT id, settings FROM user_settings")).all())

    engine.dispose()

    assert rows["legacy"] == {
        "personalization": {"aboutUser": "Operations lead"},
        "model": {"selectedChatAgentId": "agent-1"},
    }
    assert rows["clean"] == {"personalization": {"aboutUser": "Operations lead"}}
    assert rows["unrelated"] == {"detectedTimezone": "America/New_York"}
