"""Migration 0388 moves saved choices off the end-of-life Bedrock Claude routes onto Bedrock Claude Sonnet 5.5."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
import os
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
import sqlalchemy as sa

from framework.llm.llm_config import LLMGenerationConfig
from framework.llm.model_registry import get_model_spec
from framework.models.agent_models import AgentConfig
from framework.services.tenant_llm_service import TenantLLMService
from tests.fixtures.session_database import record_provisioned_database

pytestmark = [pytest.mark.integration, pytest.mark.database]

_BEFORE = "0386_grant_podcast_artifact_from_retired_tool"
_REVISION = "0388_retire_bedrock_claude_eol_models"
HAIKU_35 = "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"
SONNET_37 = "bedrock/anthropic.claude-3-7-sonnet-20250219-v1:0"
SONNET_4 = "bedrock/anthropic.claude-sonnet-4-20250514-v1:0"
SONNET_55 = "bedrock/anthropic.claude-sonnet-5-5"
RETAINED = "openai/gpt-5.4"
_FIXED_TIME = "2026-01-01T00:00:00"

_AGENTS = {
    "haiku-sampled": (
        {"model": HAIKU_35, "temperature": 0.3, "max_tokens": 4000},
        {"model": SONNET_55, "max_tokens": 4000},
    ),
    "sonnet-37-budget": (
        {"model": SONNET_37, "reasoning": {"mode": "budget", "reasoning_budget_tokens": 4096}},
        {"model": SONNET_55},
    ),
    "sonnet-4-effort": (
        {"model": SONNET_4, "reasoning": {"mode": "effort", "effort": "high"}},
        {"model": SONNET_55, "reasoning": {"mode": "effort", "effort": "high"}},
    ),
    "sonnet-4-disabled": ({"model": SONNET_4, "reasoning": {"mode": "disabled"}}, {"model": SONNET_55}),
    "unrelated": ({"model": RETAINED, "max_tokens": 4096}, {"model": RETAINED, "max_tokens": 4096}),
}


def _insert_fixture(connection: sa.Connection) -> None:
    connection.execute(
        sa.text(
            """
            INSERT INTO tenant_config (id, llm_enabled_models, default_model, llm_helper_models)
            VALUES ('00000000-0000-0000-0000-000000000001', CAST(:enabled AS jsonb), :default_model,
                    CAST(:helpers AS jsonb))
            ON CONFLICT (id) DO UPDATE SET
                llm_enabled_models = EXCLUDED.llm_enabled_models,
                default_model = EXCLUDED.default_model,
                llm_helper_models = EXCLUDED.llm_helper_models
            """
        ),
        {
            "enabled": json.dumps([HAIKU_35, SONNET_4, RETAINED]),
            "default_model": SONNET_4,
            "helpers": json.dumps({"conversation_title": HAIKU_35, "autocomplete": RETAINED, "welcome_intro": None}),
        },
    )
    for agent_id, (llm_config, _expected) in _AGENTS.items():
        connection.execute(
            sa.text(
                """
                INSERT INTO agents (id, name, llm_config, is_system_agent, sub_agent_count, voice, style, verbosity,
                                    keep_messages, is_active, created_at, updated_at)
                VALUES (:id, :id, CAST(:llm_config AS json), false, 0, 'default', 'default', 'medium', 5, true,
                        :at, :at)
                """
            ),
            {"id": agent_id, "llm_config": json.dumps(llm_config), "at": _FIXED_TIME},
        )
    connection.execute(
        sa.text(
            """
            INSERT INTO llm_configurations (uuid, provider, key_source, allowed_models, created_by_user_id,
                                            updated_by_user_id)
            VALUES (:uuid, 'bedrock', 'tenant', CAST(:allowed AS jsonb), 'user', 'user')
            """
        ),
        {"uuid": "byo-bedrock", "allowed": json.dumps([SONNET_37])},
    )


def _state(connection: sa.Connection) -> dict[str, object]:
    tenant = connection.execute(
        sa.text(
            "SELECT llm_enabled_models, default_model, llm_helper_models FROM tenant_config "
            "WHERE id = '00000000-0000-0000-0000-000000000001'"
        )
    ).one()
    return {
        "enabled": tenant.llm_enabled_models,
        "default_model": tenant.default_model,
        "helpers": tenant.llm_helper_models,
        "agents": dict(
            connection.execute(
                sa.text("SELECT id, llm_config FROM agents WHERE id = ANY(:ids)"), {"ids": list(_AGENTS)}
            )
            .tuples()
            .all()
        ),
        "byo_allowed": dict(
            connection.execute(sa.text("SELECT uuid, allowed_models FROM llm_configurations")).tuples().all()
        ),
        "fresh_tenant_enabled": connection.execute(
            sa.text(
                "INSERT INTO tenant_config (id) VALUES ('00000000-0000-0000-0000-000000000002') "
                "ON CONFLICT (id) DO UPDATE SET id = EXCLUDED.id RETURNING llm_enabled_models"
            )
        ).scalar_one(),
        "enabled_default": connection.execute(
            sa.text(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_name = 'tenant_config' AND column_name = 'llm_enabled_models'"
            )
        ).scalar_one(),
    }


@contextmanager
def _database_before_revision() -> Iterator[tuple[Config, sa.Engine]]:
    admin_url = sa.make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+psycopg")
    name = f"retire_bedrock_eol_{uuid4().hex}"
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    engine = sa.create_engine(admin_url.set(database=name))
    config = Config("alembic.ini")
    config.attributes["database_url"] = admin_url.set(database=name).render_as_string(hide_password=False)
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
        record_provisioned_database(name)
        command.upgrade(config, _BEFORE)
        yield config, engine
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.dispose()


def test_upgrade_moves_saved_choices_to_bedrock_sonnet_5_5() -> None:
    for retired in (HAIKU_35, SONNET_37, SONNET_4):
        assert get_model_spec(retired) is None
    assert get_model_spec(SONNET_55) is not None
    with _database_before_revision() as (config, engine):
        with engine.begin() as connection:
            _insert_fixture(connection)
        command.upgrade(config, _REVISION)
        with engine.connect() as connection:
            migrated = _state(connection)
        command.downgrade(config, _BEFORE)
        command.upgrade(config, _REVISION)
        with engine.connect() as connection:
            assert _state(connection) == migrated

    assert migrated["enabled"] == [RETAINED, SONNET_55]
    assert migrated["default_model"] == SONNET_55
    assert migrated["helpers"] == {"conversation_title": SONNET_55, "autocomplete": RETAINED, "welcome_intro": None}
    assert migrated["agents"] == {agent_id: expected for agent_id, (_saved, expected) in _AGENTS.items()}
    assert migrated["byo_allowed"] == {"byo-bedrock": [SONNET_55]}
    for retired in (HAIKU_35, SONNET_37, SONNET_4):
        assert f'"{retired}"' not in migrated["enabled_default"]
    assert migrated["enabled_default"].count(f'"{SONNET_55}"') == 1
    # A tenant created after the upgrade gets the replacement from the column default.
    assert SONNET_55 in migrated["fresh_tenant_enabled"]
    TenantLLMService._validate_enabled_model_ids(migrated["fresh_tenant_enabled"])

    for agent_id, llm_config in migrated["agents"].items():
        LLMGenerationConfig.model_validate(AgentConfig(name=agent_id, llm_config=llm_config).llm_config)
    TenantLLMService._validate_enabled_model_ids(migrated["enabled"])
    TenantLLMService._validate_helper_models(migrated["helpers"])
