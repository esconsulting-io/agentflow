"""Migration 0369 seeds each tenant's default council models from the previous pool, filtered to its enabled models."""

import importlib
import json
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]

_OPUS = "anthropic/claude-opus-4-6"
_GPT = "openai/gpt-5.5"
_GROK = "xai/grok-4"
_GEMINI = "gemini/gemini-3.1-pro-preview"
_SONNET = "anthropic/claude-sonnet-4-5-20250929"
_POOL = [_OPUS, _GPT, _GROK, _GEMINI, _SONNET]


@pytest.mark.parametrize(
    ("mode", "disabled_providers", "disabled_models", "enabled_models", "byo_configs", "seeded"),
    [
        ("platform", [], [], _POOL, [], _POOL),
        ("platform", ["google"], [_OPUS], [_SONNET, _GEMINI, _GPT, _OPUS], [], [_GPT, _SONNET]),
        ("platform", [], [], [_GROK, "openai/gpt-5.4"], [], [_GROK]),
        ("platform", [], [], ["openai/gpt-5.4"], [], []),
        (
            "byo",
            [],
            [],
            _POOL,
            [
                {"allowed": [_GROK, _OPUS], "active": True, "deleted": False, "source": "tenant"},
                {"allowed": [_GPT], "active": True, "deleted": True, "source": "tenant"},
                {"allowed": [_SONNET], "active": False, "deleted": False, "source": "tenant"},
                {"allowed": [_GEMINI], "active": True, "deleted": False, "source": "platform"},
            ],
            [_OPUS, _GROK],
        ),
    ],
)
def test_seed_keeps_the_previous_pool_order_filtered_to_the_tenants_enabled_models(
    monkeypatch, mode, disabled_providers, disabled_models, enabled_models, byo_configs, seeded
):
    """Fails when the seed reorders the pool, keeps a model the tenant's model settings do not enable (disabled
    provider or model, not in the selection, or not allowed by an active BYO tenant key), or pads a short list."""
    migration = importlib.import_module("agentflow_core.migrations.versions.0369_default_council_models")
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE tenant_config (id uuid PRIMARY KEY, llm_key_mode text, "
                    "llm_disabled_providers jsonb, llm_disabled_models jsonb, llm_enabled_models jsonb)"
                )
            )
            connection.execute(
                sa.text(
                    "INSERT INTO tenant_config VALUES ('00000000-0000-0000-0000-000000000001', :mode, "
                    "CAST(:providers AS jsonb), CAST(:disabled AS jsonb), CAST(:enabled AS jsonb))"
                ),
                {
                    "mode": mode,
                    "providers": json.dumps(disabled_providers),
                    "disabled": json.dumps(disabled_models),
                    "enabled": json.dumps(enabled_models),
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
                connection.execute(sa.text("SELECT default_council_models FROM tenant_config")).scalar_one() == seeded
            )
    finally:
        engine.dispose()
