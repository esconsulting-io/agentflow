from importlib import import_module
from unittest.mock import patch

import pytest

from config.settings import DEFAULT_MAX_REFLECTION_ATTEMPTS, DEFAULT_REFLECTION_LLM_MODEL
from framework.database.migration_models import Agent

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


def test_orm_reflection_defaults_match_runtime_contract() -> None:
    table = Agent.__table__

    assert table.c.max_reflection_attempts.default.arg == DEFAULT_MAX_REFLECTION_ATTEMPTS
    assert table.c.reflection_model.default.arg == DEFAULT_REFLECTION_LLM_MODEL


def test_reflection_model_migration_adds_a_rolling_safe_column() -> None:
    migration = import_module("migrations.versions.0172_agent_reflection_model")

    with patch.object(migration.op, "add_column") as add_column:
        migration.upgrade()

    table_name, column = add_column.call_args.args
    assert table_name == "agents"
    assert column.name == "reflection_model"
    assert column.nullable is False
    assert column.server_default.arg == DEFAULT_REFLECTION_LLM_MODEL
