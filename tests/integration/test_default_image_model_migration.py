"""Migration 0370 seeds each tenant's unset default image model with the first image model its settings enable."""

import importlib
import json
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]

_GEMINI = "gemini/gemini-3.1-flash-image"
_OPENAI = "openai/gpt-image-1.5"
_CHAT = "openai/gpt-5.4"


@pytest.mark.parametrize(
    ("mode", "disabled_providers", "disabled_models", "enabled_models", "byo_configs", "stored", "seeded"),
    [
        ("platform", [], [], [_CHAT, _OPENAI, _GEMINI], [], None, _GEMINI),
        ("platform", ["google"], [], [_CHAT, _GEMINI, _OPENAI], [], None, _OPENAI),
        ("platform", [], [_GEMINI], [_CHAT, _GEMINI, _OPENAI], [], None, _OPENAI),
        ("platform", [], [], [_CHAT, _OPENAI], [], None, _OPENAI),
        ("platform", [], [], [_CHAT], [], None, None),
        ("platform", [], [], [_CHAT, _GEMINI], [], _OPENAI, _OPENAI),
        (
            "byo",
            [],
            [],
            [_CHAT, _GEMINI],
            [
                {"allowed": [_GEMINI], "active": True, "deleted": True, "source": "tenant"},
                {"allowed": [_GEMINI], "active": False, "deleted": False, "source": "tenant"},
                {"allowed": [_GEMINI], "active": True, "deleted": False, "source": "platform"},
                {"allowed": [_CHAT, _OPENAI], "active": True, "deleted": False, "source": "tenant"},
            ],
            None,
            _OPENAI,
        ),
        ("byo", [], [], [_CHAT, _GEMINI, _OPENAI], [], None, None),
    ],
)
def test_seed_stores_the_first_enabled_image_model_and_keeps_a_chosen_default(
    monkeypatch, mode, disabled_providers, disabled_models, enabled_models, byo_configs, stored, seeded
):
    """Fails when the seed picks an image model out of catalog order, one the tenant's model settings do not enable
    (disabled provider or model, not in the platform selection, or not allowed by an active BYO tenant key), invents a
    default for a tenant with no enabled image model, or overwrites a default an admin chose."""
    migration = importlib.import_module("agentflow_core.migrations.versions.0370_seed_default_image_model")
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE tenant_config (id uuid PRIMARY KEY, llm_key_mode text, "
                    "llm_disabled_providers jsonb, llm_disabled_models jsonb, llm_enabled_models jsonb, "
                    "default_image_generation_model varchar(255))"
                )
            )
            connection.execute(
                sa.text(
                    "INSERT INTO tenant_config VALUES ('00000000-0000-0000-0000-000000000001', :mode, "
                    "CAST(:providers AS jsonb), CAST(:disabled AS jsonb), CAST(:enabled AS jsonb), :stored)"
                ),
                {
                    "mode": mode,
                    "providers": json.dumps(disabled_providers),
                    "disabled": json.dumps(disabled_models),
                    "enabled": json.dumps(enabled_models),
                    "stored": stored,
                },
            )
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE llm_configurations (allowed_models jsonb, is_active boolean, "
                    "deleted_at timestamp, key_source text)"
                )
            )
            for config in byo_configs:
                connection.execute(
                    sa.text(
                        "INSERT INTO llm_configurations VALUES (CAST(:allowed AS jsonb), :active, "
                        "CASE WHEN :deleted THEN NOW() END, :source)"
                    ),
                    {
                        "allowed": json.dumps(config["allowed"]),
                        "active": config["active"],
                        "deleted": config["deleted"],
                        "source": config["source"],
                    },
                )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            migration.upgrade()

            assert (
                connection.execute(sa.text("SELECT default_image_generation_model FROM tenant_config")).scalar_one()
                == seeded
            )
    finally:
        engine.dispose()
