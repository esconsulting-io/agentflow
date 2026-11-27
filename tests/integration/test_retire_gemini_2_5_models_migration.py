"""Migration 0351 leaves a tenant that used Gemini 2.5 Pro or 2.5 Flash valid against the current catalog.

The migration runs the shared ``migrations/model_retirement.py`` steps, so these tests also cover every retirement
revision built on them.
"""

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
from framework.tools.tool_manager import ToolManager
from tests.fixtures.argument_lock_probes import argument_lock_probes  # noqa: F401 - registers the probe tools
from tests.fixtures.session_database import record_provisioned_database

pytestmark = [pytest.mark.integration, pytest.mark.database]

_BEFORE = "0350_retire_claude_4_direct_models"
_REVISION = "0351_retire_gemini_2_5_models"
PRO_25 = "gemini/gemini-2.5-pro"
FLASH_25 = "gemini/gemini-2.5-flash"
FLASH_38 = "gemini/gemini-3.8-flash"
FLASH_LITE_35 = "gemini/gemini-3.5-flash-lite"
FLASH_LITE_25 = "gemini/gemini-2.5-flash-lite"
RETAINED = "openai/gpt-5.4"
_FIXED_TIME = "2026-01-01T00:00:00"

_AGENTS = {
    "flash-sampled": (
        {
            "model": FLASH_25,
            "temperature": 0.3,
            "top_p": 0.9,
            "frequency_penalty": 0.1,
            "presence_penalty": 0.2,
            "max_tokens": 8000,
            "reasoning": {"mode": "disabled"},
        },
        None,
    ),
    "flash-effort": ({"model": FLASH_25, "reasoning": {"mode": "effort", "effort": "high"}}, FLASH_25),
    "pro-disabled": ({"model": PRO_25, "reasoning": {"mode": "disabled"}}, None),
    "pro-enabled": ({"model": PRO_25, "reasoning": {"mode": "enabled"}, "temperature": 0.5}, PRO_25),
    "flash-lite-25": ({"model": FLASH_LITE_25, "temperature": 0.5}, None),
    "unrelated": ({"model": RETAINED, "max_tokens": 4096}, None),
    "inherits": ({}, None),
}
_LAB_SESSION = {
    "agent_lab": {
        "candidates": [
            {
                "id": "candidate-1",
                "runtime_defaults": {"model": FLASH_25, "temperature": 0.2, "reasoning": {"mode": "disabled"}},
                "runtime_overrides": {"model": PRO_25, "top_p": 0.5, "max_tokens": 2000},
            },
            {"id": "candidate-2", "runtime_defaults": {"model": RETAINED}},
        ],
        "source_seed": {"source_agent_id": "unrelated", "source_runtime_defaults": {"model": FLASH_25}},
        "evaluation_source": {
            "judge_model_id": PRO_25,
            "runtime_overrides": {"model": PRO_25, "reasoning": {"mode": "effort", "effort": "medium"}},
        },
    }
}
_EXPECTED_LAB_SESSION = {
    "agent_lab": {
        "candidates": [
            {
                "id": "candidate-1",
                "runtime_defaults": {"model": FLASH_LITE_35},
                "runtime_overrides": {"model": FLASH_38, "max_tokens": 2000},
            },
            {"id": "candidate-2", "runtime_defaults": {"model": RETAINED}},
        ],
        "source_seed": {"source_agent_id": "unrelated", "source_runtime_defaults": {"model": FLASH_LITE_35}},
        "evaluation_source": {
            "judge_model_id": PRO_25,
            "runtime_overrides": {"model": FLASH_38, "reasoning": {"mode": "effort", "effort": "medium"}},
        },
    }
}
_EXPECTED_AGENTS = {
    "flash-sampled": ({"model": FLASH_LITE_35, "max_tokens": 8000}, None),
    "flash-effort": ({"model": FLASH_LITE_35, "reasoning": {"mode": "effort", "effort": "high"}}, FLASH_LITE_35),
    "pro-disabled": ({"model": FLASH_38}, None),
    "pro-enabled": ({"model": FLASH_38, "reasoning": {"mode": "enabled"}}, FLASH_38),
    "flash-lite-25": _AGENTS["flash-lite-25"],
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
            "enabled": json.dumps([FLASH_25, PRO_25, FLASH_LITE_25, RETAINED]),
            "default_model": FLASH_25,
            "reflection_model": PRO_25,
            "helpers": json.dumps({"conversation_title": FLASH_25, "autocomplete": RETAINED, "welcome_intro": None}),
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
            "model": PRO_25,
            "allowed": json.dumps([PRO_25, RETAINED]),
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
            "model": FLASH_25,
            "allowed": json.dumps([FLASH_25, RETAINED]),
        },
    )
    connection.execute(
        sa.text(
            """
            INSERT INTO llm_configurations (uuid, provider, key_source, allowed_models, created_by_user_id,
                                            updated_by_user_id)
            VALUES (:uuid, 'google', 'tenant', CAST(:allowed AS jsonb), 'user', 'user')
            """
        ),
        {"uuid": "byo-unreferenced", "allowed": json.dumps([FLASH_LITE_25])},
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
    name = f"retire_gemini_25_{uuid4().hex}"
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
    for retired in (PRO_25, FLASH_25):
        assert get_model_spec(retired) is None
    with _database_before_revision() as (config, engine):
        with engine.begin() as connection:
            _insert_fixture(connection)
        # Before the migration the retired ids no longer hydrate.
        with pytest.raises(ValueError, match="Unsupported llm_config.model"):
            AgentConfig(name="Saved Gemini 2.5 Flash agent", llm_config=_AGENTS["flash-effort"][0])
        migrated = _upgrade_twice(config, engine, _state)

    assert migrated["enabled"] == [FLASH_LITE_25, RETAINED, FLASH_38, FLASH_LITE_35]
    assert migrated["default_model"] == FLASH_LITE_35
    assert migrated["default_reflection_model"] == FLASH_38
    assert migrated["helpers"] == {"conversation_title": FLASH_LITE_35, "autocomplete": RETAINED, "welcome_intro": None}
    assert migrated["agents"] == _EXPECTED_AGENTS
    moved = {"flash-sampled", "flash-effort", "pro-disabled", "pro-enabled"}
    assert {agent_id for agent_id, at in migrated["agent_updated_at"].items() if str(at) != "2026-01-01 00:00:00"} == (
        moved
    )
    assert migrated["guardrail"] == (FLASH_38, [RETAINED])
    assert migrated["agent_guardrail"] == (FLASH_LITE_35, [RETAINED])
    # Moved choices do not widen a BYO allowlist that never named a retired id.
    assert migrated["byo_allowed"] == {"byo-unreferenced": [FLASH_LITE_25]}
    lab_metadata, lab_updated_at = migrated["lab_session"]
    assert lab_metadata == _EXPECTED_LAB_SESSION
    assert str(lab_updated_at) == "2026-01-01 00:00:00"
    for retired in (PRO_25, FLASH_25):
        assert f'"{retired}"' not in migrated["enabled_default"]
    assert f'"{FLASH_LITE_25}"' in migrated["enabled_default"]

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
                {"enabled": json.dumps([PRO_25])},
            )
            connection.execute(
                sa.text(
                    """
                    INSERT INTO llm_configurations (uuid, provider, key_source, allowed_models, created_by_user_id,
                                                    updated_by_user_id)
                    VALUES ('byo', 'google', 'tenant', CAST(:allowed AS jsonb), 'user', 'user')
                    """
                ),
                {"allowed": json.dumps([PRO_25, FLASH_25, FLASH_38])},
            )
        migrated = _upgrade_twice(config, engine, state)

    # Each retired id in a saved selection gains its replacement once.
    assert migrated == {"enabled": [FLASH_38], "byo_allowed": [FLASH_38, FLASH_LITE_35]}
    TenantLLMService._validate_enabled_model_ids(migrated["enabled"])


def test_locked_model_moves_to_replacement_and_tool_stays_with_its_agent(argument_lock_probes) -> None:  # noqa: F811
    """Fails when a workspace lock on a retired model is left in place (the tool would leave every agent), when
    the lock moves anywhere but the retirement's replacement, when the replacement is not enabled for the tenant,
    or when other locks and configuration change."""
    canvas = argument_lock_probes.probe
    motion = argument_lock_probes.second
    configurations = {
        canvas.name: {
            "locked_arguments": {"model": FLASH_25, "reasoning_effort": "high"},
            "require_approval": True,
            "approval_timeout": 120,
        },
        motion.name: {"locked_arguments": {"model": RETAINED, "aspect_ratio": "9:16"}},
    }

    def tool_rows(connection: sa.Connection) -> list[sa.Row]:
        return connection.execute(
            sa.text("SELECT name, configuration FROM tools WHERE name = ANY(:names) ORDER BY name"),
            {"names": list(configurations)},
        ).all()

    def state(connection: sa.Connection) -> dict[str, object]:
        return {
            "configurations": {row.name: row.configuration for row in tool_rows(connection)},
            "updated_at": dict(
                connection.execute(
                    sa.text("SELECT name, updated_at FROM tools WHERE name = ANY(:names)"),
                    {"names": list(configurations)},
                )
                .tuples()
                .all()
            ),
            "enabled": connection.execute(sa.text("SELECT llm_enabled_models FROM tenant_config")).scalar_one(),
        }

    def agent_tools(rows: list[sa.Row]) -> ToolManager:
        manager = ToolManager("MainAgent")
        manager.register_tool(canvas)
        manager.register_tool(motion)
        manager.apply_catalog_policies("MainAgent", rows)
        return manager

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
                {"enabled": json.dumps([RETAINED])},
            )
            for name, configuration in configurations.items():
                connection.execute(
                    sa.text(
                        """
                        INSERT INTO tools (id, name, configuration, source, created_at, updated_at)
                        VALUES (:id, :name, CAST(:configuration AS jsonb), 'system', :at, :at)
                        ON CONFLICT (name) DO UPDATE SET configuration = EXCLUDED.configuration,
                                                         updated_at = EXCLUDED.updated_at
                        """
                    ),
                    {"id": uuid4(), "name": name, "configuration": json.dumps(configuration), "at": _FIXED_TIME},
                )
            # Before the migration the retired lock no longer validates, so the agent loses the tool.
            assert agent_tools(tool_rows(connection)).get_tool(canvas.name) is None
        migrated = _upgrade_twice(config, engine, state)
        with engine.connect() as connection:
            manager = agent_tools(tool_rows(connection))

    assert migrated["configurations"] == {
        canvas.name: {
            "locked_arguments": {"model": FLASH_LITE_35, "reasoning_effort": "high"},
            "require_approval": True,
            "approval_timeout": 120,
        },
        motion.name: configurations[motion.name],
    }
    assert {name for name, at in migrated["updated_at"].items() if str(at) != "2026-01-01 00:00:00"} == {canvas.name}
    assert migrated["enabled"] == [RETAINED, FLASH_LITE_35]
    assert manager.get_tool(canvas.name) is canvas
    assert manager.get_locked_arguments(canvas.name) == {"model": FLASH_LITE_35, "reasoning_effort": "high"}
    assert manager.get_locked_arguments(motion.name) == configurations[motion.name]["locked_arguments"]
