"""Pin the tool metadata object-bag contract migration."""

from __future__ import annotations

import importlib
from typing import Any

from sqlalchemy import CheckConstraint

from framework.database.migration_models import ToolModel


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0086_tool_metadata_object_contract"))


def test_tool_metadata_object_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0086_tool_metadata_object_contract"
    assert module.down_revision == "0085_tenant_llm_model_availability"


def test_tool_metadata_object_migration_normalizes_before_constraint() -> None:
    module = _load_migration_module()
    actions: list[tuple[str, Any]] = []

    class _FakeOp:
        def execute(self, statement: object) -> None:
            actions.append(("execute", str(statement)))

        def alter_column(self, table: str, column: str, **kwargs: Any) -> None:
            actions.append(("alter_column", (table, column, kwargs)))

        def create_check_constraint(self, name: str, table: str, condition: str) -> None:
            actions.append(("create_check_constraint", (name, table, condition)))

    module.op = _FakeOp()  # type: ignore[assignment]

    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[assignment]

    update_sql = actions[0][1]
    assert "UPDATE tools" in update_sql
    assert "extra_metadata IS NULL" in update_sql
    assert "jsonb_typeof(extra_metadata) <> 'object'" in update_sql

    alter_table, alter_column, alter_kwargs = actions[1][1]
    assert (alter_table, alter_column) == ("tools", "extra_metadata")
    assert alter_kwargs["nullable"] is False
    assert str(alter_kwargs["server_default"]) == "'{}'::jsonb"

    constraint_name, constraint_table, constraint_condition = actions[2][1]
    assert constraint_name == "check_tools_extra_metadata_object"
    assert constraint_table == "tools"
    assert constraint_condition == "jsonb_typeof(extra_metadata) = 'object'"


def test_tool_metadata_model_matches_object_contract() -> None:
    column = ToolModel.__table__.c.extra_metadata
    constraints = {
        constraint.name: str(constraint.sqltext)
        for constraint in ToolModel.__table__.constraints
        if isinstance(constraint, CheckConstraint)
    }

    assert column.nullable is False
    assert str(column.server_default.arg) == "'{}'::jsonb"
    assert constraints["check_tools_extra_metadata_object"] == "jsonb_typeof(extra_metadata) = 'object'"
