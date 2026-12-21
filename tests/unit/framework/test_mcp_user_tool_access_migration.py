from __future__ import annotations

import importlib
from typing import Any

from sqlalchemy import CheckConstraint


def test_mcp_user_tool_access_revision_chain() -> None:
    module = importlib.import_module("agentflow_core.migrations.versions.0189_mcp_user_tool_access")

    assert module.revision == "0189_mcp_user_tool_access"
    assert module.down_revision == "0188_mcp_auth_method_ownership"


def test_mcp_user_tool_access_upgrade_contract() -> None:
    module = importlib.reload(importlib.import_module("agentflow_core.migrations.versions.0189_mcp_user_tool_access"))
    actions: list[tuple[str, Any]] = []

    class _FakeOp:
        def add_column(self, table: str, column: Any) -> None:
            actions.append(("add_column", (table, column)))

        def execute(self, statement: Any) -> None:
            actions.append(("execute", str(statement)))

        def drop_constraint(self, name: str, table: str, **kwargs: Any) -> None:
            actions.append(("drop_constraint", (name, table, kwargs)))

        def create_check_constraint(self, name: str, table: str, condition: str) -> None:
            actions.append(("create_check_constraint", (name, table, condition)))

        def create_table(self, name: str, *columns: Any, **kwargs: Any) -> None:
            actions.append(("create_table", (name, columns, kwargs)))

        def create_index(self, name: str, table: str, columns: list[str], **kwargs: Any) -> None:
            actions.append(("create_index", (name, table, columns, kwargs)))

    module.op = _FakeOp()  # type: ignore[assignment]
    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[assignment]

    table_action = next(payload for action, payload in actions if action == "create_table")
    table_name, columns, _kwargs = table_action
    assert table_name == "mcp_user_tool_access"
    assert {column.name for column in columns if hasattr(column, "name")} >= {
        "server_id",
        "user_id",
        "remote_tool_name",
        "tool_digest",
        "credential_grant_id",
        "discovered_at",
    }
    credential_column = next(payload for action, payload in actions if action == "add_column")
    assert credential_column[0] == "mcp_credentials"
    assert credential_column[1].name == "oauth_grant_id"
    backfill_sql = next(payload for action, payload in actions if action == "execute")
    assert "SET oauth_grant_id = gen_random_uuid()" in backfill_sql
    assert "SET status = 'needs_reauth'" not in backfill_sql
    assert "oauth_grant_id IS NULL" in backfill_sql
    constraints = {
        constraint.name: str(constraint.sqltext) for constraint in columns if isinstance(constraint, CheckConstraint)
    }
    assert "btrim(user_id)" in constraints["check_mcp_user_tool_access_user_id"]
    assert "tool_digest" in constraints["check_mcp_user_tool_access_digest"]
