"""Migration 0358 keeps stored guardrail catalog rows and agent instances working.

Instances lose the columns they copied from the catalog and read them through ``guardrail_id``; their own settings
and assignment state are unchanged under the renamed columns. Catalog rows gain stored defaults for every setting and
keep their ``customized`` value. A downgrade restores the previous columns from the catalog.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
import os
from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.database.migration_models import AgentGuardrails, GuardrailModel
from migrations.model_retirement import ModelRetirement, retire_models
from tests.fixtures.session_database import record_provisioned_database

pytestmark = [pytest.mark.integration, pytest.mark.database]

_BEFORE = "0357_finish_inflight_kb_creations"
_REVISION = "0358_guardrail_catalog_columns"
_WORKSPACE_SLUG = "custom_" + "a" * 32
_AT = "2026-01-01T00:00:00"


@contextmanager
def _database_before_revision() -> Iterator[tuple[Config, sa.Engine]]:
    admin_url = sa.make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+psycopg")
    name = f"guardrail_instances_{uuid4().hex}"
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


def _insert_fixture(connection: sa.Connection) -> dict[str, str]:
    """A response guardrail held by three agents: an edited user instance, a bootstrap default and an inactive one."""
    guardrail_id = str(uuid4())
    connection.execute(
        sa.text(
            """
            INSERT INTO guardrails (id, slug, label, description, stage, execution_mode, evaluator_type, policy,
                                    model, allowed_models, replacement_message, cadence, cadence_count,
                                    response_violation_action, is_custom, default_policy, default_model,
                                    default_replacement_message, default_cadence, created_at, updated_at, is_active)
            VALUES (:id, 'stored_check', 'Stored check', 'A stored guardrail', 'response', 'blocking', 'llm',
                    'Tenant policy', 'openai/gpt-5.4-mini', '["openai/gpt-5.4-mini"]'::jsonb, 'Blocked.',
                    'every_turn', 1, 'correct', true, 'Shipped policy', 'openai/gpt-5.4-mini', 'Blocked.',
                    'every_turn', :at, :at, true)
            """
        ),
        {"id": guardrail_id, "at": _AT},
    )
    # A workspace guardrail created with a cadence count and violation action and never edited: not customized.
    connection.execute(
        sa.text(
            """
            INSERT INTO guardrails (id, slug, label, description, stage, execution_mode, evaluator_type, policy,
                                    model, replacement_message, cadence, cadence_count, response_violation_action,
                                    is_custom, default_policy, default_model, default_replacement_message,
                                    default_cadence, created_at, updated_at, is_active)
            VALUES (:id, :slug, 'Workspace', '', 'response', 'blocking', 'llm', 'Workspace policy',
                    'openai/gpt-5.4-mini', 'Outside the policy.', 'every_turn', 2, 'replace', false,
                    'Workspace policy', 'openai/gpt-5.4-mini', 'Outside the policy.', 'every_turn', :at, :at, true)
            """
        ),
        {"id": str(uuid4()), "slug": _WORKSPACE_SLUG, "at": _AT},
    )
    instances = {
        "edited": ("user", True, "Agent policy", 3, "replace", "first_message"),
        "bootstrap": ("system_default", True, "Shipped policy", 1, "correct", "every_turn"),
        "removed": ("user", False, "Old policy", 1, "correct", "every_turn"),
    }
    instance_ids: dict[str, str] = {}
    for agent_id, (source, active, policy, count, action, cadence) in instances.items():
        connection.execute(
            sa.text(
                """
                INSERT INTO agents (id, name, llm_config, is_system_agent, sub_agent_count, voice, style, verbosity,
                                    enable_reflection, max_reflection_attempts, keep_messages, is_active,
                                    created_at, updated_at)
                VALUES (:id, :id, '{}'::json, false, 0, 'default', 'default', 'medium', false, 1, 5, true, :at, :at)
                """
            ),
            {"id": agent_id, "at": _AT},
        )
        instance_ids[agent_id] = str(uuid4())
        connection.execute(
            sa.text(
                """
                INSERT INTO agent_guardrails (agent_id, guardrail_id, instance_id, guardrail_slug, label, description,
                                              stage, execution_mode, evaluator_type, policy, model, allowed_models,
                                              config, replacement_message, cadence, cadence_count,
                                              response_violation_action, is_active, assignment_source)
                VALUES (:agent_id, :guardrail_id, :instance_id, 'stored_check', 'Stored check', 'A stored guardrail',
                        'response', 'blocking', 'llm', :policy, 'openai/gpt-5.4-mini', '[]'::jsonb,
                        CAST(:config AS jsonb), 'Agent blocked.', :cadence, :count, :action, :active, :source)
                """
            ),
            {
                "agent_id": agent_id,
                "guardrail_id": guardrail_id,
                "instance_id": instance_ids[agent_id],
                "policy": policy,
                "config": json.dumps({}),
                "cadence": cadence,
                "count": count,
                "action": action,
                "active": active,
                "source": source,
            },
        )
    return instance_ids


def _instances(connection: sa.Connection, *, migrated: bool) -> dict[str, tuple[object, ...]]:
    """Each instance as runtime reads it: catalog-owned fields through ``guardrail_id``, settings from the instance."""
    count, action = ("check_every_n_messages", "on_violation") if migrated else _OLD_SETTINGS
    rows = connection.execute(
        sa.text(
            f"""
            SELECT a.agent_id, a.instance_id::text AS instance_id, g.slug, g.stage, g.execution_mode,
                   g.evaluator_type, a.policy, a.model, a.config, a.replacement_message, a.cadence,
                   a.{count}, a.{action}, a.is_active, a.assignment_source
            FROM agent_guardrails a JOIN guardrails g ON g.id = a.guardrail_id
            """
        )
    ).mappings()
    return {row["agent_id"]: tuple(value for key, value in row.items() if key != "agent_id") for row in rows}


_OLD_SETTINGS = ("cadence_count", "response_violation_action")


def _catalog(connection: sa.Connection) -> dict[str, tuple[object, ...]]:
    """Each catalog row's customized flag and its count and action settings with their stored defaults."""
    rows = connection.execute(
        sa.text(
            """
            SELECT slug, customized, check_every_n_messages, default_check_every_n_messages, on_violation,
                   default_on_violation
            FROM guardrails
            WHERE slug IN ('stored_check', :workspace)
            """
        ),
        {"workspace": _WORKSPACE_SLUG},
    )
    return {row.slug: tuple(row)[1:] for row in rows}


def _columns(connection: sa.Connection, table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(connection).get_columns(table)}


def _checks(connection: sa.Connection, table: str) -> set[str]:
    return {check["name"] for check in sa.inspect(connection).get_check_constraints(table)}


def _model_checks(model: type) -> set[str]:
    return {
        constraint.name
        for constraint in model.__table__.constraints  # type: ignore[attr-defined]
        if isinstance(constraint, sa.CheckConstraint)
    }


def test_upgrade_keeps_every_stored_instance_and_downgrade_restores_the_copied_columns() -> None:
    with _database_before_revision() as (config, engine):
        with engine.begin() as connection:
            instance_ids = _insert_fixture(connection)
            before = _instances(connection, migrated=False)
        assert {agent_id: row[0] for agent_id, row in before.items()} == instance_ids

        command.upgrade(config, _REVISION)
        with engine.connect() as connection:
            assert _instances(connection, migrated=True) == before
            # The customized built-in was compared against 1 and "correct"; the untouched workspace guardrail's
            # creation values are its defaults. Both keep their customized flag.
            assert _catalog(connection) == {
                "stored_check": (True, 1, 1, "correct", "correct"),
                _WORKSPACE_SLUG: (False, 2, 2, "replace", "replace"),
            }
            dropped = {"guardrail_slug", "label", "description", "stage", "execution_mode", "evaluator_type"}
            assert not dropped & _columns(connection, "agent_guardrails")
            assert "allowed_models" not in _columns(connection, "agent_guardrails")
            assert "allowed_models" not in _columns(connection, "guardrails")
            # The migrated schema is the one the ORM declares, less columns later revisions add (0491: the
            # instance's archived_at lifecycle column; 0492: the catalog guardrail's).
            later = {"agent_guardrails": {"archived_at"}, "guardrails": {"archived_at"}}
            for model in (GuardrailModel, AgentGuardrails):
                table = model.__tablename__
                expected = set(model.__table__.columns.keys()) - later.get(table, set())
                assert _columns(connection, table) == expected, table
                assert _checks(connection, table) == _model_checks(model), table

        command.downgrade(config, _BEFORE)
        with engine.connect() as connection:
            assert _instances(connection, migrated=False) == before
            assert {"is_custom", *_OLD_SETTINGS} <= _columns(connection, "guardrails")
            restored = connection.execute(
                sa.text("SELECT DISTINCT guardrail_slug, label, stage, execution_mode FROM agent_guardrails")
            ).all()
            assert [tuple(row) for row in restored] == [("stored_check", "Stored check", "response", "blocking")]

        command.upgrade(config, _REVISION)
        with engine.connect() as connection:
            assert _instances(connection, migrated=True) == before


def test_upgrade_refuses_an_active_instance_that_would_change_how_it_runs() -> None:
    with _database_before_revision() as (config, engine):
        with engine.begin() as connection:
            _insert_fixture(connection)
            # The bootstrap instance copied a stage the catalog no longer has; the removed one is inactive.
            connection.execute(
                sa.text("UPDATE agent_guardrails SET stage = 'prompt' WHERE agent_id IN ('bootstrap', 'removed')")
            )
        with pytest.raises(RuntimeError, match=r"1 active agent guardrail instances.*agent bootstrap") as refused:
            command.upgrade(config, _REVISION)
        assert "stage prompt->response" in str(refused.value)
        assert "agent removed" not in str(refused.value)
        with engine.connect() as connection:
            assert "guardrail_slug" in _columns(connection, "agent_guardrails")


def test_a_model_retirement_after_the_upgrade_moves_guardrail_models() -> None:
    retirement = ModelRetirement(
        replacements={"openai/gpt-5.4-mini": "openai/gpt-5.4"},
        accepted_reasoning_modes={"openai/gpt-5.4": ()},
        supported_efforts={"openai/gpt-5.4": ()},
        provider="openai",
    )
    with _database_before_revision() as (config, engine):
        with engine.begin() as connection:
            _insert_fixture(connection)
        command.upgrade(config, _REVISION)
        with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            retire_models(retirement)
        with engine.connect() as connection:
            models = {
                row.model
                for row in connection.execute(
                    sa.text("SELECT model FROM guardrails UNION SELECT model FROM agent_guardrails")
                )
                if row.model is not None
            }
        assert "openai/gpt-5.4-mini" not in models
        assert "openai/gpt-5.4" in models
