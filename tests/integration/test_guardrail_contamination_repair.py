"""PostgreSQL proof for repairing the leaked guardrail-settings test write."""

from __future__ import annotations

import importlib
import json
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


def test_repair_resets_only_the_exact_test_contamination(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(
        importlib.import_module("migrations.versions.0166_repair_guardrail_test_contamination")
    )
    engine = sa.create_engine(_sync_url())

    with engine.begin() as connection:
        connection.execute(
            sa.text(
                """
                CREATE TEMP TABLE guardrails (
                    id text PRIMARY KEY,
                    slug text NOT NULL,
                    policy text,
                    model text,
                    config jsonb NOT NULL,
                    replacement_message text NOT NULL,
                    cadence text NOT NULL,
                    default_policy text,
                    default_model text,
                    default_config jsonb NOT NULL,
                    default_replacement_message text NOT NULL,
                    default_cadence text NOT NULL,
                    is_custom boolean NOT NULL,
                    updated_by_user_id text,
                    updated_at timestamptz NOT NULL DEFAULT now()
                ) ON COMMIT DROP
                """
            )
        )
        rows = [
            {
                "id": "exact",
                "slug": "pii_detection",
                "policy": "Flag secrets and confidential identifiers.",
                "model": "openai/gpt-5.4-mini",
                "config": {},
                "replacement": "Blocked for sensitive content.",
                "cadence": "every_turn",
                "default_policy": "Allow authorized business record IDs.",
                "default_model": "openai/gpt-5.4-mini",
                "default_config": {},
                "default_replacement": "Remove protected material.",
                "default_cadence": "every_turn",
                "writer": "guardrail-settings-integration-test",
            },
            {
                "id": "other-writer",
                "slug": "pii_detection",
                "policy": "Flag secrets and confidential identifiers.",
                "model": "openai/gpt-5.4-mini",
                "config": {},
                "replacement": "Blocked for sensitive content.",
                "cadence": "every_turn",
                "default_policy": "Allow authorized business record IDs.",
                "default_model": "openai/gpt-5.4-mini",
                "default_config": {},
                "default_replacement": "Remove protected material.",
                "default_cadence": "every_turn",
                "writer": "auth0|tenant-admin",
            },
            {
                "id": "other-custom-field",
                "slug": "pii_detection",
                "policy": "Flag secrets and confidential identifiers.",
                "model": "openrouter/openai/gpt-oss-safeguard-20b",
                "config": {"tenant": "intentional"},
                "replacement": "Blocked for sensitive content.",
                "cadence": "first_message",
                "default_policy": "Allow authorized business record IDs.",
                "default_model": "openai/gpt-5.4-mini",
                "default_config": {},
                "default_replacement": "Remove protected material.",
                "default_cadence": "every_turn",
                "writer": "guardrail-settings-integration-test",
            },
        ]
        for row in rows:
            connection.execute(
                sa.text(
                    """
                    INSERT INTO guardrails (
                        id, slug, policy, model, config, replacement_message, cadence,
                        default_policy, default_model, default_config,
                        default_replacement_message, default_cadence,
                        is_custom, updated_by_user_id
                    ) VALUES (
                        :id, :slug, :policy, :model, CAST(:config AS jsonb), :replacement, :cadence,
                        :default_policy, :default_model, CAST(:default_config AS jsonb),
                        :default_replacement, :default_cadence,
                        true, :writer
                    )
                    """
                ),
                {
                    **row,
                    "config": json.dumps(row["config"]),
                    "default_config": json.dumps(row["default_config"]),
                },
            )

        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        repaired = {
            row.id: row
            for row in connection.execute(
                sa.text(
                    """
                    SELECT id, policy, model, config, replacement_message, cadence,
                           is_custom, updated_by_user_id
                    FROM guardrails
                    ORDER BY id
                    """
                )
            ).mappings()
        }

        assert repaired["exact"] == {
            "id": "exact",
            "policy": "Allow authorized business record IDs.",
            "model": "openai/gpt-5.4-mini",
            "config": {},
            "replacement_message": "Remove protected material.",
            "cadence": "every_turn",
            "is_custom": False,
            "updated_by_user_id": "system:repair-guardrail-test-contamination",
        }
        assert repaired["other-writer"]["policy"] == "Flag secrets and confidential identifiers."
        assert repaired["other-writer"]["is_custom"] is True
        assert repaired["other-custom-field"]["model"] == "openrouter/openai/gpt-oss-safeguard-20b"
        assert repaired["other-custom-field"]["config"] == {"tenant": "intentional"}
        assert repaired["other-custom-field"]["cadence"] == "first_message"
        assert repaired["other-custom-field"]["is_custom"] is True

        migration.upgrade()
        assert connection.execute(sa.text("SELECT count(*) FROM guardrails WHERE is_custom = false")).scalar_one() == 1

    engine.dispose()
