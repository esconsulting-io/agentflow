"""Migration 0350 leaves a tenant that used the retired direct Claude 4 routes valid against the current catalog."""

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

from app.endpoints.shared import AgentRuntimeOverrides
from framework.llm.llm_config import LLMGenerationConfig
from framework.llm.model_registry import get_model_spec
from framework.models.agent_models import AgentConfig
from framework.services.tenant_llm_service import TenantLLMService
from tests.fixtures.session_database import record_provisioned_database

pytestmark = [pytest.mark.integration, pytest.mark.database]

_BEFORE = "0349_tenant_web_search_provider"
_REVISION = "0350_retire_claude_4_direct_models"
OPUS_4 = "anthropic/claude-opus-4-20250522"
OPUS_41 = "anthropic/claude-opus-4-1-20250805"
SONNET_4 = "anthropic/claude-sonnet-4-20250514"
OPUS_48 = "anthropic/claude-opus-4-8"
SONNET_55 = "anthropic/claude-sonnet-5-5"
BEDROCK_SONNET_4 = "bedrock/anthropic.claude-sonnet-4-20250514-v1:0"
RETAINED = "openai/gpt-5.4"
HAIKU_45 = "anthropic/claude-haiku-4-5-20251001"
_FIXED_TIME = "2026-01-01T00:00:00"

_AGENTS = {
    "sonnet-sampled": (
        {
            "model": SONNET_4,
            "temperature": 0.3,
            "top_p": 0.9,
            "frequency_penalty": 0.1,
            "presence_penalty": 0.2,
            "max_tokens": 8000,
            "reasoning": {"mode": "disabled"},
        },
        None,
    ),
    "sonnet-effort": ({"model": SONNET_4, "reasoning": {"mode": "effort", "effort": "high"}}, SONNET_4),
    "opus-budget": ({"model": OPUS_4, "reasoning": {"mode": "budget", "reasoning_budget_tokens": 4096}}, None),
    "opus41-disabled": ({"model": OPUS_41, "reasoning": {"mode": "disabled"}, "temperature": 0.5}, OPUS_41),
    "bedrock-sonnet-4": ({"model": BEDROCK_SONNET_4, "temperature": 0.5}, None),
    "unrelated": ({"model": RETAINED, "max_tokens": 4096}, None),
    "inherits": ({}, None),
}
_LAB_SESSION = {
    "agent_lab": {
        "candidates": [
            {
                "id": "candidate-1",
                "runtime_defaults": {"model": SONNET_4, "temperature": 0.2, "reasoning": {"mode": "disabled"}},
                "runtime_overrides": {"model": OPUS_41, "top_p": 0.5, "max_tokens": 2000},
            },
            {"id": "candidate-2", "runtime_defaults": {"model": RETAINED}},
        ],
        "source_seed": {"source_agent_id": "unrelated", "source_runtime_defaults": {"model": SONNET_4}},
        "evaluation_source": {
            "judge_model_id": SONNET_4,
            "runtime_overrides": {"model": OPUS_4, "reasoning": {"mode": "budget", "reasoning_budget_tokens": 2048}},
        },
    }
}
_EXPECTED_LAB_SESSION = {
    "agent_lab": {
        "candidates": [
            {
                "id": "candidate-1",
                "runtime_defaults": {"model": SONNET_55},
                "runtime_overrides": {"model": OPUS_48, "max_tokens": 2000},
            },
            {"id": "candidate-2", "runtime_defaults": {"model": RETAINED}},
        ],
        "source_seed": {"source_agent_id": "unrelated", "source_runtime_defaults": {"model": SONNET_55}},
        "evaluation_source": {"judge_model_id": SONNET_4, "runtime_overrides": {"model": OPUS_48}},
    }
}
_EXPECTED_AGENTS = {
    "sonnet-sampled": ({"model": SONNET_55, "max_tokens": 8000}, None),
    "sonnet-effort": ({"model": SONNET_55, "reasoning": {"mode": "effort", "effort": "high"}}, SONNET_55),
    "opus-budget": ({"model": OPUS_48}, None),
    "opus41-disabled": ({"model": OPUS_48, "reasoning": {"mode": "disabled"}}, OPUS_48),
    "bedrock-sonnet-4": _AGENTS["bedrock-sonnet-4"],
    "unrelated": _AGENTS["unrelated"],
    "inherits": _AGENTS["inherits"],
}


def _insert_fixture(connection: sa.Connection) -> None:
    connection.execute(
        sa.text(
            """
            INSERT INTO tenant_config (id, llm_enabled_models, default_model, default_reflection_model,
                                       llm_helper_models)
            VALUES ('00000000-0000-0000-0000-000000000001', CAST(:enabled AS jsonb), :default_model,
                    :reflection_model, CAST(:helpers AS jsonb))
            ON CONFLICT (id) DO UPDATE SET
                llm_enabled_models = EXCLUDED.llm_enabled_models,
                default_model = EXCLUDED.default_model,
                default_reflection_model = EXCLUDED.default_reflection_model,
                llm_helper_models = EXCLUDED.llm_helper_models
            """
        ),
        {
            "enabled": json.dumps([SONNET_4, OPUS_4, OPUS_41, BEDROCK_SONNET_4, RETAINED]),
            "default_model": SONNET_4,
            "reflection_model": OPUS_41,
            "helpers": json.dumps({"conversation_title": SONNET_4, "autocomplete": RETAINED, "welcome_intro": None}),
        },
    )
    for agent_id, (llm_config, reflection_model) in _AGENTS.items():
        connection.execute(
            sa.text(
                """
                INSERT INTO agents (id, name, llm_config, reflection_model, is_system_agent, sub_agent_count,
                                    voice, style, verbosity, enable_reflection, max_reflection_attempts,
                                    keep_messages, is_active, created_at, updated_at)
                VALUES (:id, :id, CAST(:llm_config AS json), :reflection_model, false, 0, 'default', 'default',
                        'medium', false, 1, 5, true, :at, :at)
                """
            ),
            {
                "id": agent_id,
                "llm_config": json.dumps(llm_config),
                "reflection_model": reflection_model,
                "at": _FIXED_TIME,
            },
        )
    guardrail_id = uuid4()
    connection.execute(
        sa.text(
            """
            INSERT INTO guardrails (id, slug, label, evaluator_type, policy, model, allowed_models,
                                    replacement_message, cadence, default_policy, default_model,
                                    default_replacement_message, default_cadence, created_at, updated_at, is_active)
            VALUES (:id, 'retired_model_check', 'Check', 'llm', 'Policy', :model, CAST(:allowed AS jsonb),
                    'Blocked.', 'every_turn', 'Policy', :default_model, 'Blocked.', 'every_turn', :at, :at, true)
            """
        ),
        {
            "id": guardrail_id,
            "model": OPUS_4,
            "allowed": json.dumps([OPUS_4, RETAINED]),
            "default_model": RETAINED,
            "at": _FIXED_TIME,
        },
    )
    connection.execute(
        sa.text(
            """
            INSERT INTO agent_guardrails (agent_id, guardrail_id, instance_id, guardrail_slug, label, description,
                                          stage, execution_mode, evaluator_type, policy, model, allowed_models,
                                          config, replacement_message, cadence)
            VALUES ('unrelated', :guardrail_id, :instance_id, 'retired_model_check', 'Check', '', 'prompt',
                    'background', 'llm', 'Policy', :model, CAST(:allowed AS jsonb), '{}'::jsonb, 'Blocked.',
                    'every_turn')
            """
        ),
        {
            "guardrail_id": guardrail_id,
            "instance_id": uuid4(),
            "model": SONNET_4,
            "allowed": json.dumps([SONNET_4, RETAINED]),
        },
    )
    connection.execute(
        sa.text(
            """
            INSERT INTO llm_configurations (uuid, provider, key_source, allowed_models, created_by_user_id,
                                            updated_by_user_id)
            VALUES (:uuid, 'anthropic', 'tenant', CAST(:allowed AS jsonb), 'user', 'user')
            """
        ),
        {"uuid": "byo-unreferenced", "allowed": json.dumps([HAIKU_45])},
    )
    connection.execute(
        sa.text(
            """
            INSERT INTO conversations (id, title, origin_type, extra_metadata, created_at, updated_at)
            VALUES ('lab-session', 'Lab', 'agent_lab', CAST(:metadata AS jsonb), :at, :at)
            """
        ),
        {"metadata": json.dumps(_LAB_SESSION), "at": _FIXED_TIME},
    )


def _state(connection: sa.Connection) -> dict[str, object]:
    tenant = connection.execute(
        sa.text(
            "SELECT llm_enabled_models, default_model, default_reflection_model, llm_helper_models FROM tenant_config"
        )
    ).one()
    return {
        "enabled": tenant.llm_enabled_models,
        "default_model": tenant.default_model,
        "default_reflection_model": tenant.default_reflection_model,
        "helpers": tenant.llm_helper_models,
        "agents": {
            row.id: (row.llm_config, row.reflection_model)
            for row in connection.execute(
                sa.text("SELECT id, llm_config, reflection_model FROM agents WHERE id = ANY(:ids)"),
                {"ids": list(_AGENTS)},
            )
        },
        "agent_updated_at": dict(
            connection.execute(
                sa.text("SELECT id, updated_at FROM agents WHERE id = ANY(:ids)"), {"ids": list(_AGENTS)}
            )
            .tuples()
            .all()
        ),
        "guardrail": tuple(
            connection.execute(
                sa.text("SELECT model, allowed_models FROM guardrails WHERE slug = 'retired_model_check'")
            ).one()
        ),
        "agent_guardrail": tuple(
            connection.execute(sa.text("SELECT model, allowed_models FROM agent_guardrails")).one()
        ),
        "byo_allowed": dict(
            connection.execute(sa.text("SELECT uuid, allowed_models FROM llm_configurations")).tuples().all()
        ),
        "lab_session": tuple(
            connection.execute(
                sa.text("SELECT extra_metadata, updated_at FROM conversations WHERE id = 'lab-session'")
            ).one()
        ),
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
    name = f"retire_claude_4_{uuid4().hex}"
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


def _upgrade_twice(config: Config, engine: sa.Engine, state) -> dict[str, object]:
    command.upgrade(config, _REVISION)
    with engine.connect() as connection:
        migrated = state(connection)
    # A second run changes nothing: the data matches a tenant that never had the retired ids.
    command.downgrade(config, _BEFORE)
    command.upgrade(config, _REVISION)
    with engine.connect() as connection:
        assert state(connection) == migrated
    return migrated


def test_upgrade_moves_saved_choices_and_drops_retired_selections() -> None:
    for retired in (OPUS_4, OPUS_41, SONNET_4):
        assert get_model_spec(retired) is None
    with _database_before_revision() as (config, engine):
        with engine.begin() as connection:
            _insert_fixture(connection)
        # Before the migration the retired ids no longer hydrate.
        with pytest.raises(ValueError, match="Unsupported llm_config.model"):
            AgentConfig(name="Saved Sonnet 4 agent", llm_config=_AGENTS["sonnet-effort"][0])
        migrated = _upgrade_twice(config, engine, _state)

    assert migrated["enabled"] == [BEDROCK_SONNET_4, RETAINED, OPUS_48, SONNET_55]
    assert migrated["default_model"] == SONNET_55
    assert migrated["default_reflection_model"] == OPUS_48
    assert migrated["helpers"] == {"conversation_title": SONNET_55, "autocomplete": RETAINED, "welcome_intro": None}
    assert migrated["agents"] == _EXPECTED_AGENTS
    moved = {"sonnet-sampled", "sonnet-effort", "opus-budget", "opus41-disabled"}
    assert {agent_id for agent_id, at in migrated["agent_updated_at"].items() if str(at) != "2026-01-01 00:00:00"} == (
        moved
    )
    assert migrated["guardrail"] == (OPUS_48, [RETAINED])
    assert migrated["agent_guardrail"] == (SONNET_55, [RETAINED])
    # Moved choices do not widen a BYO allowlist that never named a retired id.
    assert migrated["byo_allowed"] == {"byo-unreferenced": [HAIKU_45]}
    lab_metadata, lab_updated_at = migrated["lab_session"]
    assert lab_metadata == _EXPECTED_LAB_SESSION
    assert str(lab_updated_at) == "2026-01-01 00:00:00"
    for retired in (OPUS_4, OPUS_41, SONNET_4):
        assert retired not in migrated["enabled_default"]
    assert BEDROCK_SONNET_4 in migrated["enabled_default"]

    # Every moved choice hydrates and validates against its replacement's capabilities.
    for agent_id in moved:
        llm_config, reflection_model = migrated["agents"][agent_id]
        agent = AgentConfig(name=agent_id, llm_config=llm_config, reflection_model=reflection_model)
        LLMGenerationConfig.model_validate(agent.llm_config)
    TenantLLMService._validate_enabled_model_ids(migrated["enabled"])
    TenantLLMService._validate_helper_models(migrated["helpers"])
    for candidate in lab_metadata["agent_lab"]["candidates"]:
        for key in ("runtime_defaults", "runtime_overrides"):
            if key in candidate:
                AgentRuntimeOverrides.model_validate(candidate[key])
    AgentRuntimeOverrides.model_validate(lab_metadata["agent_lab"]["evaluation_source"]["runtime_overrides"])


def test_enabled_retired_model_is_replaced_without_any_saved_choice() -> None:
    def state(connection: sa.Connection) -> dict[str, object]:
        return {
            "enabled": connection.execute(sa.text("SELECT llm_enabled_models FROM tenant_config")).scalar_one(),
            "byo_allowed": connection.execute(sa.text("SELECT allowed_models FROM llm_configurations")).scalar_one(),
        }

    with _database_before_revision() as (config, engine):
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    INSERT INTO tenant_config (id, llm_enabled_models)
                    VALUES ('00000000-0000-0000-0000-000000000001', CAST(:enabled AS jsonb))
                    ON CONFLICT (id) DO UPDATE SET llm_enabled_models = EXCLUDED.llm_enabled_models
                    """
                ),
                {"enabled": json.dumps([OPUS_41])},
            )
            connection.execute(
                sa.text(
                    """
                    INSERT INTO llm_configurations (uuid, provider, key_source, allowed_models, created_by_user_id,
                                                    updated_by_user_id)
                    VALUES ('byo', 'anthropic', 'tenant', CAST(:allowed AS jsonb), 'user', 'user')
                    """
                ),
                {"allowed": json.dumps([OPUS_4, SONNET_4, OPUS_48])},
            )
        migrated = _upgrade_twice(config, engine, state)

    # Each retired id in a saved selection gains its replacement once.
    assert migrated == {"enabled": [OPUS_48], "byo_allowed": [OPUS_48, SONNET_55]}
    TenantLLMService._validate_enabled_model_ids(migrated["enabled"])
