from importlib import import_module
from unittest.mock import patch

import pytest

from config.settings import DEFAULT_MAX_REFLECTION_ATTEMPTS
from framework.database.migration_models import Agent

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


def test_orm_reflection_defaults_match_runtime_contract() -> None:
    table = Agent.__table__

    assert table.c.max_reflection_attempts.default.arg == DEFAULT_MAX_REFLECTION_ATTEMPTS
    # reflection_model is inheritable: NULL means "inherit the tenant/global
    # default", so the column carries no concrete default and is nullable.
    assert table.c.reflection_model.nullable is True
    assert table.c.reflection_model.default is None


def test_reflection_model_migration_adds_a_rolling_safe_column() -> None:
    migration = import_module("migrations.versions.0172_agent_reflection_model")

    with patch.object(migration.op, "add_column") as add_column:
        migration.upgrade()

    table_name, column = add_column.call_args.args
    assert table_name == "agents"
    assert column.name == "reflection_model"
    assert column.nullable is False


def test_reflection_config_migration_makes_model_inheritable() -> None:
    migration = import_module("migrations.versions.0179_reflection_config")

    assert migration.revision == "0179_reflection_config"
    assert migration.down_revision == "0178_neutralize_llm_key_source"

    with (
        patch.object(migration.op, "add_column"),
        patch.object(migration.op, "alter_column") as alter_column,
    ):
        migration.upgrade()

    table_name, column_name = alter_column.call_args.args
    kwargs = alter_column.call_args.kwargs
    assert table_name == "agents"
    assert column_name == "reflection_model"
    assert kwargs["nullable"] is True
    assert kwargs["server_default"] is None
