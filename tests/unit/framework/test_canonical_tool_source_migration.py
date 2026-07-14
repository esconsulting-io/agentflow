from __future__ import annotations

import importlib
from typing import Any

from sqlalchemy import CheckConstraint

from framework.database.migration_models import ToolModel


def _record_migration_actions(direction: str) -> list[tuple[str, Any]]:
    module = importlib.reload(importlib.import_module("migrations.versions.0130_canonical_tool_source"))
    actions: list[tuple[str, Any]] = []

    class _FakeOp:
        def add_column(self, table: str, column: Any) -> None:
            actions.append(("add_column", (table, column)))

        def execute(self, statement: object) -> None:
            actions.append(("execute", str(statement)))

        def alter_column(self, table: str, column: str, **kwargs: Any) -> None:
            actions.append(("alter_column", (table, column, kwargs)))

        def create_check_constraint(self, name: str, table: str, condition: str) -> None:
            actions.append(("create_check_constraint", (name, table, condition)))

        def create_index(self, name: str, table: str, columns: list[str]) -> None:
            actions.append(("create_index", (name, table, columns)))

        def drop_index(self, name: str, **kwargs: Any) -> None:
            actions.append(("drop_index", (name, kwargs)))

        def drop_column(self, table: str, column: str) -> None:
            actions.append(("drop_column", (table, column)))

        def drop_constraint(self, name: str, table: str, **kwargs: Any) -> None:
            actions.append(("drop_constraint", (name, table, kwargs)))

    original_op = module.op
    module.op = _FakeOp()  # type: ignore[assignment]
    try:
        getattr(module, direction)()
    finally:
        module.op = original_op

    assert module.revision == "0130_canonical_tool_source"
    assert module.down_revision == "0129_mark_website_kbs_for_html_reindex"
    return actions


def test_canonical_tool_source_migration_and_model_contract() -> None:
    actions = _record_migration_actions("upgrade")

    sql = "\n".join(payload for action, payload in actions if action == "execute")
    assert "WHEN is_system_tool = true THEN 'system'" in sql
    assert "WHEN tool_type = 'mcp' THEN 'mcp_server'" in sql
    assert "THEN 'toolkit'" in sql
    assert "jsonb_typeof(configuration) = 'object'" in sql
    assert "jsonb_build_object('timeline_source'" in sql
    assert "jsonb_typeof(extra_metadata) = 'object'" in sql
    assert "jsonb_build_object('module_name', extra_metadata->'toolkit_id')" in sql
    assert "- 'toolkit_id' - 'toolkit_sha256' - 'toolkit_s3_key'" in sql
    assert "WHERE (jsonb_typeof(configuration) = 'object' AND configuration ? 'source_type')" in sql
    assert ("drop_column", ("tools", "is_system_tool")) in actions
    assert ("drop_column", ("tools", "tool_type")) in actions

    source_column = ToolModel.__table__.c.source
    constraints = {
        constraint.name: str(constraint.sqltext)
        for constraint in ToolModel.__table__.constraints
        if isinstance(constraint, CheckConstraint)
    }
    assert source_column.nullable is False
    assert constraints["check_tools_source"] == "source IN ('system', 'mcp_server', 'toolkit', 'custom')"


def test_canonical_tool_source_downgrade_restores_prior_contract() -> None:
    actions = _record_migration_actions("downgrade")

    added_columns = {(payload[0], payload[1].name) for action, payload in actions if action == "add_column"}
    assert ("tools", "tool_type") in added_columns
    assert ("tools", "is_system_tool") in added_columns

    sql = "\n".join(payload for action, payload in actions if action == "execute")
    assert "is_system_tool = (source = 'system')" in sql
    assert "WHEN 'mcp_server' THEN 'mcp'" in sql
    assert "WHEN 'toolkit' THEN 'customer_toolkit'" in sql
    assert "jsonb_build_object('source_type'" in sql
    assert "'toolkit_id', extra_metadata->'module_name'" in sql
    assert "- 'module_name' - 'module_sha256' - 'module_s3_key'" in sql
    assert ("drop_column", ("tools", "source")) in actions
